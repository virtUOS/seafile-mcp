"""Entrypoint: transport selection, startup capability probe, and the HTTP guard."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import httpx
from pydantic import ValidationError
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import ocr
from ._http import close_http_client, get_http_client
from .config import Settings, get_settings
from .models import TokenMode
from .safety import install_redaction
from .server import build_server

logger = logging.getLogger("seafile_mcp")


async def probe_search_support() -> bool:
    """Detect whether this Seafile instance has the search API at all.

    Seafile file search is a Professional-edition feature; Community Edition does
    not route ``/api2/search/`` at all. We probe *unauthenticated* on purpose:
    URL routing happens before authentication, so a missing feature answers 404
    while a present one answers 401/403. That lets us tell "not installed" from
    "needs a token" without holding any credential of our own.
    """
    settings = get_settings()
    try:
        resp = await get_http_client().get(f"{settings.server_url}/api2/search/")
    except httpx.HTTPError as exc:
        logger.warning(
            "Could not reach Seafile to probe for search support (%s). "
            "Disabling seafile_search; set SEAFILE_MCP_ENABLE_SEARCH=true to force it.",
            exc.__class__.__name__,
        )
        return False
    if resp.status_code in (401, 403):
        return True
    if resp.status_code == 404:
        logger.info(
            "Seafile has no /api2/search/ endpoint (Community Edition); "
            "seafile_search will not be registered."
        )
        return False
    logger.warning(
        "Unexpected status %s probing /api2/search/; disabling seafile_search.",
        resp.status_code,
    )
    return False


class RequireCredential:
    """Reject unauthenticated MCP requests at the edge.

    Deny by default: there is no anonymous path into any tool. The token itself
    is validated against Seafile later; this only ensures one was supplied.
    """

    def __init__(self, app: ASGIApp, mcp_path: str) -> None:
        self.app = app
        self.mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith(self.mcp_path):
            headers = {k.decode().lower(): v for k, v in scope.get("headers", [])}
            if not headers.get("authorization") and not headers.get("x-seafile-token"):
                response = JSONResponse(
                    {
                        "error": "missing_credential",
                        "detail": (
                            "Supply your Seafile API token as this server's API key. "
                            "Create one in Seafile under library -> Advanced -> API Token."
                        ),
                    },
                    status_code=401,
                    headers={"WWW-Authenticate": 'Token realm="seafile-mcp"'},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


#: Libraries whose own INFO/DEBUG lines are kept out of the log. httpx writes
#: every request's full URL at INFO — a search query in plain text, and the
#: download and upload links Seafile hands out, whose path is an access token.
#: Pinned to WARNING whatever --log-level says; SEAFILE_MCP_DEBUG=client traces
#: requests by endpoint instead.
_QUIET_LIBRARIES = ("httpx", "httpcore")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    install_redaction()
    for name in _QUIET_LIBRARIES:
        logging.getLogger(name).setLevel(logging.WARNING)


def _describe_config_errors(exc: ValidationError) -> str:
    """Which settings were refused and why — never the values.

    pydantic's own message repeats each rejected input, and a refused setting
    may be exactly the one carrying a secret, such as an OCR URL with a
    password in it.
    """
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'settings'}: {error['msg']}"
        for error in exc.errors(include_input=False, include_url=False)
    )


async def _startup_probe(force: str | None) -> bool:
    if force is not None:
        return force.strip().lower() in ("1", "true", "yes")
    try:
        return await probe_search_support()
    finally:
        await close_http_client()


def _configure_debug(settings: Settings) -> None:
    """Raise the areas named in SEAFILE_MCP_DEBUG to DEBUG, and say so.

    Only this server's own loggers (``seafile_mcp.<area>``, or the
    ``seafile_mcp`` parent for "all"): the HTTP libraries' DEBUG output is a
    flood and carries URLs. Announced at INFO, so debug left on in production
    shows up in the very first lines of the log.
    """
    if not settings.debug:
        return
    if "all" in settings.debug:
        logging.getLogger("seafile_mcp").setLevel(logging.DEBUG)
    else:
        for area in settings.debug:
            logging.getLogger(f"seafile_mcp.{area}").setLevel(logging.DEBUG)
    logger.info(
        "Debug logging on for: %s. Decisions, counts, sizes, timings and paths "
        "only; leave SEAFILE_MCP_DEBUG empty in production.",
        ", ".join(settings.debug),
    )
    if settings.ocr_enabled and {"all", "ocr"} & set(settings.debug):
        logging.getLogger("seafile_mcp.ocr").debug(
            "OCR configuration: model=%s endpoint=%s max_edge=%d max_pages=%d "
            "concurrency=%d timeout=%.0fs max_tokens=%d temperature=%s prompt=%s "
            "extra_body_keys=%s api_key=%s skip_blank=%s",
            settings.ocr_model,
            settings.ocr_url,
            settings.ocr_max_edge_px,
            settings.ocr_max_pages,
            settings.ocr_concurrency,
            settings.ocr_timeout_s,
            settings.ocr_max_tokens,
            settings.ocr_temperature,
            f"{len(settings.ocr_prompt)} chars" if settings.ocr_prompt else "none",
            sorted(settings.ocr_extra_body) or "none",
            "set" if settings.ocr_api_key is not None else "unset",
            settings.ocr_skip_blank_pages,
        )


def _ocr_startup_probe(settings: Settings) -> str:
    """Log whether the OCR service is ready. Never decides registration.

    Runs in its own short-lived loop, before uvicorn's exists, so the client it
    opened is closed again here: a pooled connection bound to a finished loop
    would break the first real OCR call.
    """

    async def run() -> str:
        try:
            return await ocr.probe_service(settings)
        finally:
            await ocr.close_ocr_client()

    return asyncio.run(run())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="seafile-mcp")
    parser.add_argument(
        "--transport",
        choices=("http", "stdio"),
        default="http",
        help="http for a shared multi-user deployment, stdio for a local single user",
    )
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    _configure_logging(args.log_level)

    try:
        settings = get_settings()
    except ValidationError as exc:
        logger.error("Configuration error: %s", _describe_config_errors(exc))
        return 2
    except Exception as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    import os

    search_enabled = asyncio.run(_startup_probe(os.environ.get("SEAFILE_MCP_ENABLE_SEARCH")))
    _configure_debug(settings)
    if settings.ocr_enabled:
        _ocr_startup_probe(settings)

    mcp = build_server(search_enabled=search_enabled, settings=settings)
    logger.info(
        "seafile-mcp starting: upstream=%s mode=%s tokens=%s search=%s ocr=%s "
        "transport=%s",
        settings.server_url,
        settings.mode.value,
        ",".join(m.value for m in settings.token_modes),
        # build_server leaves search out where only library tokens are accepted.
        "on" if search_enabled and settings.accepts(TokenMode.account) else "off",
        f"on({settings.ocr_model})" if settings.ocr_enabled else "off",
        args.transport,
    )

    if args.transport == "stdio":
        if not settings.api_token:
            logger.warning(
                "No SEAFILE_API_TOKEN set; stdio transport has no other way to "
                "obtain a credential and every call will fail."
            )
        mcp.run(transport="stdio")
        return 0

    import uvicorn

    app = mcp.http_app(
        path=settings.http_path,
        middleware=[Middleware(RequireCredential, mcp_path=settings.http_path)],
    )
    uvicorn.run(
        app,
        host=args.host or settings.http_host,
        port=args.port or settings.http_port,
        log_level=args.log_level.lower(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
