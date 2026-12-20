"""Seafile Web API client.

Seafile exposes two disjoint API families and which one applies depends entirely
on the *kind* of token supplied:

``account`` mode -> ``/api2/...`` and ``/api/v2.1/...``
    Everything, across every library the account can see.

``repo`` mode -> ``/api/v2.1/via-repo-token/...``
    One library. Every Seafile version has: list a directory, create a directory,
    rename a folder, get an upload link, get a download link, read repo info.
    Seafile 11 added renaming a file, move, copy and delete; on an older server
    those raise :class:`UnsupportedOperation`. Seafile publishes **no** search
    endpoint for library tokens, so search always raises it rather than being
    faked.

An account token may additionally be *pinned* to one library (see
:func:`seafile_mcp.auth.split_pin`). The pin is enforced here rather than per tool:
everything that names a library resolves it through :meth:`SeafileClient._pin_or`,
so a pinned credential stays confined even through tools written later.

API reference: https://seafile-api.readme.io/ and
https://plus.seafile.com/published/web-api/v2.1/library-api-tokens.md
"""

from __future__ import annotations

import logging
import posixpath
import time
from typing import Any
from urllib.parse import quote

import httpx

from . import documents
from ._http import assert_same_host, get_http_client
from .config import get_settings
from .models import (
    Credentials,
    DirEntry,
    Download,
    FileInfo,
    LibraryInfo,
    SafetyError,
    SeafileAPIError,
    TokenMode,
    UnsupportedOperation,
)


def normalize_path(path: str | None) -> str:
    """Normalise a library-relative path and reject traversal.

    Seafile paths are absolute within a library. ``..`` is rejected outright on
    the *raw* input rather than normalised away: ``posixpath.normpath`` silently
    collapses a leading ``..`` at the root (``/../../etc`` becomes ``/etc``), so
    normalising first would quietly rewrite the caller's path instead of
    refusing it. No legitimate Seafile path contains ``..``.
    """
    raw = (path or "/").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    if ".." in raw.split("/"):
        raise ValueError(f"Invalid path {path!r}: path traversal is not allowed.")
    normalized = posixpath.normpath(raw)
    return "/" if normalized == "." else normalized


def is_library_root(path: str) -> bool:
    return normalize_path(path) == "/"


#: Debug trail (SEAFILE_MCP_DEBUG=client): one line per Seafile request, by
#: endpoint path and status. Never a header, never a query value, never the
#: upload or download link Seafile hands out — its path carries an access
#: token — and never the bytes that went either way.
logger = logging.getLogger(__name__)


class SeafileClient:
    """One instance per request, bound to that request's credentials."""

    def __init__(self, creds: Credentials) -> None:
        self._creds = creds
        self._settings = get_settings()
        self._http = get_http_client()

    # ------------------------------------------------------------------ #
    # plumbing
    # ------------------------------------------------------------------ #

    @property
    def mode(self) -> TokenMode:
        return self._creds.mode

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Token {self._creds.token}"}

    def _url(self, path: str) -> str:
        return f"{self._settings.server_url}{path}"

    def _require_account(self, operation: str) -> None:
        if self._creds.mode is not TokenMode.account:
            # Only where account tokens are accepted is there anything to suggest.
            hint = (
                " Use an account token if you need this operation."
                if self._settings.accepts(TokenMode.account)
                else ""
            )
            raise UnsupportedOperation(
                f"{operation} is not available with a library API token — Seafile "
                f"provides no via-repo-token endpoint for it.{hint}"
            )

    def _pin_or(self, repo_id: str | None) -> str | None:
        """Resolve a requested library against a repo-pinned credential.

        Every operation that names a library goes through here, so a pinned
        credential is confined no matter which tool is called — including tools
        added later. A mismatch is refused rather than quietly redirected: the
        alternative hands the caller one library's file while it believes it asked
        for another's.
        """
        pinned = self._creds.pinned_repo_id
        if pinned is None:
            return repo_id
        if repo_id and repo_id != pinned:
            raise UnsupportedOperation(
                f"This credential is confined to library {pinned!r}; it cannot be "
                f"used with library {repo_id!r}."
            )
        return pinned

    def _require_repo_id(self, repo_id: str | None) -> str:
        repo_id = self._pin_or(repo_id)
        if self._creds.mode is TokenMode.account and not repo_id:
            raise ValueError(
                "repo_id is required when using an account token. Call "
                "seafile_list_libraries first to find the library id."
            )
        return repo_id or ""

    def _endpoint(self, url: str) -> str:
        """The API path of a URL this client built: what the debug trail shows."""
        base = self._settings.server_url
        return url[len(base) :] if url.startswith(base) else httpx.URL(url).path

    async def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        headers = {**self._headers(), **kw.pop("headers", {})}
        started = time.monotonic()
        try:
            resp = await self._http.request(method, url, headers=headers, **kw)
        except httpx.HTTPError as exc:
            logger.debug(
                "%s %s -> %s after %.2fs",
                method,
                self._endpoint(url),
                exc.__class__.__name__,
                time.monotonic() - started,
            )
            raise
        logger.debug(
            "%s %s -> %d in %.2fs",
            method,
            self._endpoint(url),
            resp.status_code,
            time.monotonic() - started,
        )
        if resp.is_redirect:
            raise SeafileAPIError(
                resp.status_code,
                "Seafile returned a redirect; refusing to follow it with credentials "
                "attached.",
            )
        if resp.status_code >= 400:
            raise SeafileAPIError(resp.status_code, _short_body(resp))
        return resp

    async def _get_json(self, url: str, **kw: Any) -> Any:
        resp = await self._request("GET", url, **kw)
        return resp.json()

    async def _via_repo_token(
        self, operation: str, method: str, endpoint: str, **kw: Any
    ) -> httpx.Response:
        """Call a library-token endpoint that only Seafile 11 and later have.

        On an older server the route does not exist, and Seafile answers 404 with
        its HTML error page. A missing file or folder is a 404 too, but that one
        comes as JSON with an ``error_msg``, so the body tells the two apart.
        """
        try:
            return await self._request(
                method, self._url(f"/api/v2.1/via-repo-token/{endpoint}"), **kw
            )
        except SeafileAPIError as exc:
            if exc.status in (404, 405) and "error_msg" not in exc.detail:
                raise UnsupportedOperation(
                    f"{operation} is not available with a library API token on "
                    f"this Seafile server: it needs Seafile 11 or later."
                ) from None
            raise

    async def _require_read_write(self, operation: str, path: str) -> None:
        """Refuse a change through a read-only library token.

        Seafile 11 and 12 check only that a library token has *some* permission
        before they move or copy, so a read-only token would get through
        (Seafile 13 checks for read-write). The listing of ``path`` carries the
        token's permission as ``user_perm``; it also confirms that the folder
        exists.
        """
        data = await self._get_json(
            self._url("/api/v2.1/via-repo-token/dir/"), params={"path": path}
        )
        perm = data.get("user_perm") if isinstance(data, dict) else None
        if perm != "rw":
            raise SafetyError(
                f"{operation} needs a read-write library API token, and this one "
                f"is read-only."
            )

    # ------------------------------------------------------------------ #
    # libraries
    # ------------------------------------------------------------------ #

    async def list_libraries(self) -> list[LibraryInfo]:
        # A pinned credential sees only its own library, exactly as a library token
        # does. Without this the account-wide listing would keep handing back every
        # other library's id and name, which is most of what the pin exists to stop.
        if self._creds.mode is TokenMode.repo or self._creds.pinned_repo_id:
            return [await self.get_library_info(None)]
        data = await self._get_json(self._url("/api2/repos/"))
        return [
            LibraryInfo(
                id=item["id"],
                name=item.get("name", ""),
                permission=item.get("permission"),
                size=item.get("size"),
                modified=str(item.get("mtime") or item.get("last_modified") or ""),
                encrypted=item.get("encrypted"),
            )
            for item in data
        ]

    async def get_library_info(self, repo_id: str | None) -> LibraryInfo:
        if self._creds.mode is TokenMode.repo:
            data = await self._get_json(
                self._url("/api/v2.1/via-repo-token/repo-info/")
            )
            return LibraryInfo(
                id=data.get("repo_id", ""),
                name=data.get("repo_name", ""),
                permission=data.get("permission"),
                size=data.get("size"),
            )
        rid = self._require_repo_id(repo_id)
        data = await self._get_json(self._url(f"/api2/repos/{rid}/"))
        return LibraryInfo(
            id=data.get("id", rid),
            name=data.get("name", ""),
            permission=data.get("permission"),
            size=data.get("size"),
            modified=str(data.get("mtime") or ""),
            encrypted=data.get("encrypted"),
        )

    # ------------------------------------------------------------------ #
    # browsing
    # ------------------------------------------------------------------ #

    async def list_directory(self, repo_id: str | None, path: str) -> list[DirEntry]:
        p = normalize_path(path)
        if self._creds.mode is TokenMode.repo:
            data = await self._get_json(
                self._url("/api/v2.1/via-repo-token/dir/"),
                params={"path": p},
            )
            items = data.get("dirent_list", data) if isinstance(data, dict) else data
        else:
            rid = self._require_repo_id(repo_id)
            items = await self._get_json(
                self._url(f"/api2/repos/{rid}/dir/"), params={"p": p}
            )

        entries: list[DirEntry] = []
        for item in items:
            name = item.get("name", "")
            kind = item.get("type", "")
            kind = "dir" if kind in ("dir", "folder") else "file"
            entries.append(
                DirEntry(
                    name=name,
                    path=posixpath.join(p, name),
                    type=kind,
                    size=item.get("size"),
                    modified=str(item.get("mtime") or item.get("last_modified") or ""),
                )
            )
        return entries

    async def get_file_info(self, repo_id: str | None, path: str) -> FileInfo:
        p = normalize_path(path)
        if self._creds.mode is TokenMode.repo:
            # No dedicated detail endpoint for library tokens; derive it from the
            # parent directory listing instead of pretending one exists.
            parent = posixpath.dirname(p) or "/"
            target = posixpath.basename(p)
            for entry in await self.list_directory(repo_id, parent):
                if entry.name == target:
                    return FileInfo(
                        name=entry.name,
                        path=p,
                        size=entry.size,
                        modified=entry.modified,
                    )
            raise SeafileAPIError(404, f"No such file: {p}")

        rid = self._require_repo_id(repo_id)
        data = await self._get_json(
            self._url(f"/api2/repos/{rid}/file/detail/"), params={"p": p}
        )
        return FileInfo(
            name=data.get("name", posixpath.basename(p)),
            path=p,
            size=data.get("size"),
            modified=str(data.get("mtime") or ""),
            id=data.get("id"),
        )

    async def get_download_link(self, repo_id: str | None, path: str) -> str:
        p = normalize_path(path)
        if self._creds.mode is TokenMode.repo:
            url = await self._get_json(
                self._url("/api/v2.1/via-repo-token/download-link/"),
                params={"path": p},
            )
        else:
            rid = self._require_repo_id(repo_id)
            url = await self._get_json(
                self._url(f"/api2/repos/{rid}/file/"), params={"p": p}
            )
        if isinstance(url, dict):
            url = url.get("download_link") or url.get("url") or ""
        return assert_same_host(str(url))

    async def read_file_bytes(self, repo_id: str | None, path: str) -> Download:
        """Download a file, bounded by ``Settings.max_download_mb``.

        Streamed rather than read in one go, and bounded by a running byte
        count rather than by the size Seafile reports, because that size is
        sometimes absent and always someone else's claim. This process is
        shared by every user, so an unbounded read is an availability problem
        rather than a slow call.

        A file over the limit is not discarded outright. As soon as enough
        bytes have arrived to recognise the format, one of two things happens:

        - the format needs its whole file to parse (PDF, OOXML, OLE2, and any
          image), so we stop immediately and raise. Returning a prefix would only produce a
          parse error later, and this way a 2 GB PDF costs one chunk rather
          than the full limit.
        - anything else is text, where a prefix *is* usable, so we fill up to
          the limit and return it flagged ``partial``.
        """
        settings = get_settings()
        max_bytes = settings.max_download_mb * 1024 * 1024
        link = await self.get_download_link(repo_id, path)

        chunks: list[bytes] = []
        total = 0
        partial = False
        decided = False
        started = time.monotonic()

        async with self._http.stream("GET", link) as resp:
            await _raise_for_download(resp)

            # Content-Length is the transfer's own account of its size, which
            # beats the metadata endpoint's: it describes this response.
            declared = _content_length(resp)

            async for chunk in resp.aiter_bytes():
                chunks.append(chunk)
                total += len(chunk)

                if not decided and total >= documents.SNIFF_BYTES:
                    decided = True
                    oversized = declared is not None and declared > max_bytes
                    if oversized and documents.requires_complete_file(b"".join(chunks)):
                        logger.debug(
                            "download: refused after %d bytes, declared %d over "
                            "the %d MB cap",
                            total,
                            declared,
                            settings.max_download_mb,
                        )
                        raise SafetyError(
                            f"{normalize_path(path)} is "
                            f"{declared / (1024 * 1024):.1f} MB, over this "
                            f"server's {settings.max_download_mb} MB limit, and "
                            f"its format cannot be read from part of a file — a "
                            f"PDF, Office document or image needs all of its "
                            f"bytes to open. Nothing was downloaded. Use "
                            f"seafile_get_download_link to fetch it directly."
                        )

                if total > max_bytes:
                    # Strictly greater, deliberately: reaching the cap exactly
                    # means the file ends there, not that there is more after
                    # it. With >=, a file of precisely max_download_mb was
                    # flagged partial although it had downloaded whole — which
                    # refused a complete PDF outright and told a text caller
                    # there was content this server could not reach when there
                    # was none. The cost is buffering one chunk past the cap
                    # before slicing, which is bounded by the chunk size.
                    partial = True
                    break

        data = b"".join(chunks)[:max_bytes]
        logger.debug(
            "download: %d bytes in %.2fs (declared %s)%s",
            len(data),
            time.monotonic() - started,
            declared if declared is not None else "unknown",
            ", cut at the size cap" if partial else "",
        )

        # The size may have been unknown or wrong, so the same decision has to
        # hold once the cap has actually been reached.
        if partial and documents.requires_complete_file(data):
            raise SafetyError(
                f"{normalize_path(path)} is larger than this server's "
                f"{settings.max_download_mb} MB limit, and its format cannot be "
                f"read from part of a file — a PDF, Office document or image "
                f"needs all of its bytes to open. Use seafile_get_download_link "
                f"to fetch it directly."
            )

        # Not `declared or None`: a genuinely empty file declares 0, and that
        # is a size, not a missing one. _content_length already returns None
        # when the header is absent or unparseable.
        return Download(data=data, partial=partial, total_size=declared)

    async def fetch_file_bytes(
        self, repo_id: str | None, path: str, max_bytes: int
    ) -> bytes:
        """Download a file whole, or not at all.

        The counterpart of :meth:`read_file_bytes` for a caller that passes the
        file on instead of reading it. A prefix is of no use to it whatever the
        format, so there is no ``partial`` here: a file over ``max_bytes`` is
        refused, from its declared size before any of the body is read where
        there is one, and from the running count where there is not.
        """
        limit_mb = max_bytes / (1024 * 1024)
        link = await self.get_download_link(repo_id, path)

        chunks: list[bytes] = []
        total = 0
        started = time.monotonic()

        async with self._http.stream("GET", link) as resp:
            await _raise_for_download(resp)

            declared = _content_length(resp)
            if declared is not None and declared > max_bytes:
                logger.debug(
                    "fetch: refused, declared %d over the %d byte limit",
                    declared,
                    max_bytes,
                )
                raise SafetyError(
                    f"{normalize_path(path)} is {declared / (1024 * 1024):.1f} MB, "
                    f"over this server's {limit_mb:g} MB limit for handing a "
                    f"file over. Nothing was downloaded. Use "
                    f"seafile_get_download_link to fetch it directly."
                )

            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                # Strictly greater, as in read_file_bytes: a file of exactly
                # the limit is a whole file, not an oversized one.
                if total > max_bytes:
                    logger.debug(
                        "fetch: refused after %d bytes, over the %d byte limit",
                        total,
                        max_bytes,
                    )
                    raise SafetyError(
                        f"{normalize_path(path)} is larger than this server's "
                        f"{limit_mb:g} MB limit for handing a file over. "
                        f"Nothing was handed over. Use "
                        f"seafile_get_download_link to fetch it directly."
                    )
                chunks.append(chunk)

        data = b"".join(chunks)
        logger.debug(
            "fetch: %d bytes in %.2fs (declared %s)",
            len(data),
            time.monotonic() - started,
            declared if declared is not None else "unknown",
        )
        return data

    # ------------------------------------------------------------------ #
    # writing
    # ------------------------------------------------------------------ #

    async def get_upload_link(self, repo_id: str | None, parent_dir: str = "/") -> str:
        p = normalize_path(parent_dir)
        if self._creds.mode is TokenMode.repo:
            # Unlike every other via-repo-token endpoint (dir, download-link),
            # Seahub's ViaRepoUploadLinkView reads the query param as "path",
            # not "p" — sending "p" here is silently ignored and Seahub mints
            # the token for "/" instead, which then 403s at actual-upload time.
            url = await self._get_json(
                self._url("/api/v2.1/via-repo-token/upload-link/"), params={"path": p}
            )
        else:
            rid = self._require_repo_id(repo_id)
            url = await self._get_json(
                self._url(f"/api2/repos/{rid}/upload-link/"), params={"p": p}
            )
        if isinstance(url, dict):
            url = url.get("upload_link") or url.get("url") or ""
        return assert_same_host(str(url))

    async def upload_bytes(
        self,
        repo_id: str | None,
        parent_dir: str,
        filename: str,
        data: bytes,
        replace: bool = True,
    ) -> None:
        p = normalize_path(parent_dir)
        link = await self.get_upload_link(repo_id, p)
        form = {
            "parent_dir": p,
            "replace": "1" if replace else "0",
        }
        files = {"file": (filename, data)}
        started = time.monotonic()
        resp = await self._http.post(
            link, data=form, files=files, headers=self._headers()
        )
        logger.debug(
            "upload: %d bytes -> %d in %.2fs",
            len(data),
            resp.status_code,
            time.monotonic() - started,
        )
        if resp.status_code >= 400:
            raise SeafileAPIError(resp.status_code, _short_body(resp))

    async def create_directory(self, repo_id: str | None, path: str) -> None:
        p = normalize_path(path)
        if self._creds.mode is TokenMode.repo:
            await self._request(
                "POST",
                self._url("/api/v2.1/via-repo-token/dir/"),
                params={"path": p},
                data={"operation": "mkdir"},
            )
            return
        rid = self._require_repo_id(repo_id)
        await self._request(
            "POST",
            self._url(f"/api2/repos/{rid}/dir/"),
            params={"p": p},
            data={"operation": "mkdir"},
        )

    async def rename(self, repo_id: str | None, path: str, new_name: str) -> str:
        p = normalize_path(path)
        if "/" in new_name:
            raise ValueError("new_name must be a bare name, not a path.")
        if self._creds.mode is TokenMode.repo:
            # Files and folders have separate endpoints here too: a file sent to
            # dir/ comes back as 404 "Folder … not found".
            kind = await self._entry_kind(repo_id, p)
            resp = await self._via_repo_token(
                "Renaming a file" if kind == "file" else "Renaming a folder",
                "POST",
                f"{kind}/",
                params={"path": p},
                data={"operation": "rename", "newname": new_name},
            )
            # On a name clash Seafile picks a free name ("a (1).md") and reports
            # the one it used.
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and body.get("obj_name"):
                new_name = str(body["obj_name"])
        else:
            rid = self._require_repo_id(repo_id)
            entry = await self._entry_kind(repo_id, p)
            endpoint = "dir" if entry == "dir" else "file"
            await self._request(
                "POST",
                self._url(f"/api2/repos/{rid}/{endpoint}/"),
                params={"p": p},
                data={"operation": "rename", "newname": new_name},
            )
        return posixpath.join(posixpath.dirname(p) or "/", new_name)

    async def move(
        self,
        repo_id: str | None,
        path: str,
        dst_dir: str,
        dst_repo_id: str | None = None,
    ) -> str:
        if self._creds.mode is TokenMode.repo:
            return await self._repo_transfer("move", path, dst_dir, dst_repo_id)
        return await self._transfer("move", repo_id, path, dst_dir, dst_repo_id)

    async def copy(
        self,
        repo_id: str | None,
        path: str,
        dst_dir: str,
        dst_repo_id: str | None = None,
    ) -> str:
        if self._creds.mode is TokenMode.repo:
            return await self._repo_transfer("copy", path, dst_dir, dst_repo_id)
        return await self._transfer("copy", repo_id, path, dst_dir, dst_repo_id)

    async def _transfer(
        self,
        operation: str,
        repo_id: str | None,
        path: str,
        dst_dir: str,
        dst_repo_id: str | None,
    ) -> str:
        rid = self._require_repo_id(repo_id)
        # The destination needs the same check as the source: copying *into* another
        # library never requires reading it, so leaving this unpinned would be a way
        # out of the pinned library.
        dst_repo = self._pin_or(dst_repo_id) or rid
        p = normalize_path(path)
        dst = normalize_path(dst_dir)
        kind = await self._entry_kind(repo_id, p)
        endpoint = "dir" if kind == "dir" else "file"
        await self._request(
            "POST",
            self._url(f"/api2/repos/{rid}/{endpoint}/"),
            params={"p": p},
            data={
                "operation": operation,
                "dst_repo": dst_repo,
                "dst_dir": dst,
            },
        )
        return posixpath.join(dst, posixpath.basename(p))

    async def _repo_transfer(
        self,
        operation: str,
        path: str,
        dst_dir: str,
        dst_repo_id: str | None,
    ) -> str:
        """Move or copy within the library of a library token (Seafile 11+)."""
        if dst_repo_id:
            own = (await self.get_library_info(None)).id
            if dst_repo_id != own:
                raise UnsupportedOperation(
                    f"A library API token reaches only its own library, so it "
                    f"cannot {operation} into library {dst_repo_id!r}."
                )
        p = normalize_path(path)
        dst = normalize_path(dst_dir)
        # The batch endpoint checks the source folder but not the item in it.
        await self._entry_kind(None, p)
        await self._require_read_write(operation.capitalize(), dst)
        name = posixpath.basename(p)
        await self._via_repo_token(
            operation.capitalize(),
            "POST",
            f"sync-batch-{operation}-item/",
            json={
                "src_parent_dir": posixpath.dirname(p) or "/",
                "src_dirents": [name],
                "dst_parent_dir": dst,
            },
        )
        return posixpath.join(dst, name)

    async def delete(self, repo_id: str | None, path: str) -> None:
        p = normalize_path(path)
        if self._creds.mode is TokenMode.repo:
            # One item through its own endpoint, which checks for read-write
            # itself, unlike batch-delete-item before Seafile 13.
            kind = await self._entry_kind(repo_id, p)
            await self._via_repo_token(
                "Delete", "DELETE", f"{kind}/", params={"path": p}
            )
            return
        rid = self._require_repo_id(repo_id)
        kind = await self._entry_kind(repo_id, p)
        endpoint = "dir" if kind == "dir" else "file"
        await self._request(
            "DELETE", self._url(f"/api2/repos/{rid}/{endpoint}/"), params={"p": p}
        )

    # ------------------------------------------------------------------ #
    # search
    # ------------------------------------------------------------------ #

    async def search(
        self, query: str, repo_id: str | None = None, limit: int = 25
    ) -> list[FileInfo]:
        self._require_account("search")
        # repo_id is optional here, so this never reaches _require_repo_id.
        repo_id = self._pin_or(repo_id)
        params: dict[str, Any] = {"q": query, "per_page": limit}
        if repo_id:
            params["search_repo"] = repo_id
        data = await self._get_json(self._url("/api2/search/"), params=params)
        results = data.get("results", []) if isinstance(data, dict) else data
        return [
            FileInfo(
                name=item.get("name", ""),
                path=item.get("fullpath") or item.get("path", ""),
                size=item.get("size"),
                modified=str(item.get("last_modified") or ""),
                id=item.get("repo_id"),
            )
            for item in results[:limit]
        ]

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #

    async def _entry_kind(self, repo_id: str | None, path: str) -> str:
        """'dir' or 'file' — Seafile uses different endpoints for each."""
        p = normalize_path(path)
        if p == "/":
            return "dir"
        parent = posixpath.dirname(p) or "/"
        target = posixpath.basename(p)
        for entry in await self.list_directory(repo_id, parent):
            if entry.name == target:
                return entry.type
        raise SeafileAPIError(404, f"No such file or directory: {p}")

    async def count_items(self, repo_id: str | None, path: str) -> tuple[int, bool]:
        """Return (item count, is_directory), counting recursively.

        Used to refuse oversized deletes before issuing them.
        """
        kind = await self._entry_kind(repo_id, path)
        if kind != "dir":
            return 1, False

        total = 0
        stack = [normalize_path(path)]
        while stack:
            current = stack.pop()
            for entry in await self.list_directory(repo_id, current):
                total += 1
                if entry.type == "dir":
                    stack.append(entry.path)
                if total > get_settings().max_delete_items * 4:
                    # Far past any threshold we would accept; stop walking.
                    return total, True
        return total, True


async def _raise_for_download(resp: httpx.Response) -> None:
    """Refuse a download response that is not the file.

    Mirrors _request: the shared client has follow_redirects=False, so a 3xx
    arrives here as a response and must be refused rather than chased with the
    download token in the URL.
    """
    if resp.is_redirect:
        raise SeafileAPIError(
            resp.status_code,
            "Seafile returned a redirect; refusing to follow it with "
            "credentials attached.",
        )
    if resp.status_code >= 400:
        await resp.aread()
        raise SeafileAPIError(resp.status_code, _short_body(resp))


def _content_length(resp: httpx.Response) -> int | None:
    """The response's declared body size, if it declared one honestly."""
    raw = resp.headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _short_body(resp: httpx.Response) -> str:
    try:
        text = resp.text
    except Exception:  # pragma: no cover - defensive
        return "<unreadable body>"
    text = " ".join(text.split())
    return text[:300] if text else resp.reason_phrase


__all__ = ["SeafileClient", "normalize_path", "is_library_root", "quote"]
