"""The only module that talks HTTP (CONTRACTS.md section 7).

Every call is checked against ``remote/allowlist.py`` (and the client mode)
before any I/O. The path that is checked is the path that is sent.
"""

from __future__ import annotations

import io
import re
import time
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import SplitResult, parse_qsl, quote, urljoin, urlsplit

import httpx

from canvas_sync.errors import CanvasAPIError, ForbiddenEndpoint
from canvas_sync.remote.allowlist import (
    assert_allowed,
    assert_download_allowed,
    normalize_path,
)

API_PREFIX = "/api/v1"
RATE_LIMIT_LOW_WATER = 50.0
RATE_LIMIT_PAUSE = 1.0
MAX_RETRIES = 5
RETRY_AFTER_CAP = 60.0
_FILE_RE = re.compile(r"/files/([0-9]+)")
_FOLDER_RE = re.compile(r"/folders/([0-9]+)(/.*)?")
BACKOFF_BASE = 1.0
MAX_PAGES = 10_000
MAX_REDIRECTS = 5
_BODY_LIMIT = 500
_SAFE = "/:@!$&'()*+,=-._~"


class _Reader(io.BytesIO):
    """``bytes`` as a file object that reports newly read bytes (high-water mark, so a
    rewind for a retry does not count twice); lets httpx stream a multipart body."""

    def __init__(self, data: bytes, on_chunk: Callable[[int], None]) -> None:
        super().__init__(data)
        self._on_chunk = on_chunk
        self._high = 0

    def read(self, size: int | None = -1) -> bytes:
        out = super().read(size)
        pos = self.tell()
        if pos > self._high:
            self._on_chunk(pos - self._high)
            self._high = pos
        return out


def _split(url: str) -> SplitResult:
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018  (validates the port)
    except ValueError:
        raise ForbiddenEndpoint("refusing malformed URL") from None
    return parts


def _origin(url: str) -> tuple[str, str, int]:
    parts = _split(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _has_method_override(obj: Any) -> bool:
    """True if a ``_method`` key (any case) appears anywhere in a request payload."""
    if isinstance(obj, dict):
        return any(
            (isinstance(k, str) and k.lower() == "_method") or _has_method_override(v)
            for k, v in obj.items()  # pyright: ignore[reportUnknownVariableType]
        )
    if isinstance(obj, (list, tuple)):
        return any(_has_method_override(v) for v in obj)  # pyright: ignore[reportUnknownVariableType]
    return False


class CanvasClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        course_id: int,
        mode: Literal["read", "write"],
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        root = base_url.rstrip("/")
        if root.endswith(API_PREFIX):
            root = root[: -len(API_PREFIX)]
        try:
            parts = _split(root)
        except ForbiddenEndpoint:
            raise ValueError("base_url is malformed") from None
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
            raise ValueError("base_url must be an http(s) URL without credentials")
        if mode not in ("read", "write"):
            raise ValueError(f"unknown mode {mode!r}")
        self.base_url = root
        self.course_id = int(course_id)
        self.mode = mode
        self._token = token
        self._origin = _origin(root)
        self._sleep = sleep
        self._http = httpx.Client(transport=transport, follow_redirects=False, timeout=60.0)

    def __repr__(self) -> str:  # never include the token
        return f"CanvasClient({self.base_url!r}, course_id={self.course_id}, mode={self.mode!r})"

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> CanvasClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- public JSON API -------------------------------------------------

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """JSON; follows Link pagination, returns the full list."""
        url = self._resolve("GET", path)
        merged: dict[str, Any] = {"per_page": 100}
        merged.update(params or {})
        resp = self._api("GET", url, params=merged)
        body = self._json(resp)
        if not isinstance(body, list):
            return body
        items: list[Any] = list(body)  # pyright: ignore[reportUnknownArgumentType]
        seen = {url}
        for _ in range(MAX_PAGES):
            nxt = resp.links.get("next", {}).get("url")
            if not nxt:
                return items
            # The next link comes from the server: re-check it like any other call.
            nxt_url = self._resolve("GET", nxt)
            if nxt_url in seen:
                raise CanvasAPIError(0, "pagination loop detected")
            seen.add(nxt_url)
            resp = self._api("GET", nxt_url)
            page = self._json(resp)
            if not isinstance(page, list):
                raise CanvasAPIError(resp.status_code, "unexpected non-list page")
            items.extend(page)  # pyright: ignore[reportUnknownArgumentType]
        raise CanvasAPIError(0, "too many pages")

    def get_one(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._json(self._api("GET", self._resolve("GET", path), params=params))

    def post(self, path: str, data: Any = None, json: Any = None) -> Any:
        return self._write("POST", path, data, json)

    def put(self, path: str, data: Any = None, json: Any = None) -> Any:
        return self._write("PUT", path, data, json)

    def delete(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = self._resolve("DELETE", path)
        self._scope_check(url)
        return self._json(self._api("DELETE", url, params=params))

    def _write(self, method: str, path: str, data: Any, json: Any) -> Any:
        url = self._resolve(method, path)
        self._scope_check(url)
        return self._json(self._api(method, url, data=data, json=json))

    def _scope_check(self, url: str) -> None:
        """Course lock for global ids: a write to /files/N or under /folders/N is allowed
        only if the folder's context is this course (never a user's submission files)."""
        path = urlsplit(url).path[len(API_PREFIX) :]
        m = _FILE_RE.fullmatch(path)
        if m:
            file: Any = self.get_one(f"/files/{m.group(1)}")
            fdict: dict[str, Any] = file if isinstance(file, dict) else {}  # pyright: ignore[reportUnknownVariableType]
            folder_id = fdict.get("folder_id")
            if not isinstance(folder_id, int) or isinstance(folder_id, bool):
                raise ForbiddenEndpoint(f"refusing write to file {m.group(1)}: folder unknown")
            self._assert_course_folder(folder_id)
            return
        m = _FOLDER_RE.fullmatch(path)
        if m:
            self._assert_course_folder(int(m.group(1)))

    def _assert_course_folder(self, folder_id: int) -> None:
        folder: Any = self.get_one(f"/folders/{folder_id}")
        ok = False
        if isinstance(folder, dict):
            info: dict[str, Any] = folder  # pyright: ignore[reportUnknownVariableType]
            ok = info.get("context_type") == "Course" and str(info.get("context_id")) == str(
                self.course_id
            )
        if not ok:
            raise ForbiddenEndpoint(
                f"refusing write: folder {folder_id} does not belong to course {self.course_id}"
            )

    # ---- files -----------------------------------------------------------

    def upload_file(
        self,
        folder_path: str,
        name: str,
        content: bytes,
        on_duplicate: Literal["overwrite"] = "overwrite",
        on_chunk: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """Canvas 3-step upload; returns the file JSON.

        ``on_chunk(n)`` (observation only) is told about each ``n`` new bytes of ``content``
        as step 2 sends them; a retry never reports the same bytes twice.

        1. POST ``/courses/{c}/files`` (allowlisted, authenticated) -> ``upload_url``.
        2. POST multipart to ``upload_url`` (often another host) with NO credentials,
           no redirect following. Must be https (or this Canvas origin).
        3. If step 2 answers with a redirect, GET its Location (authenticated). It
           must be on the Canvas origin and match the allowlist
           (``GET /files/\\d+/create_success``). A 201 JSON answer ends the flow.
        """
        info = self.post(
            f"/courses/{self.course_id}/files",
            data={
                "name": name,
                "size": len(content),
                "parent_folder_path": folder_path,
                "on_duplicate": on_duplicate,
            },
        )
        info_d: dict[str, Any] = info if isinstance(info, dict) else {}  # pyright: ignore[reportUnknownVariableType]
        upload_url = info_d.get("upload_url")
        params = info_d.get("upload_params")
        if not isinstance(upload_url, str) or not isinstance(params, dict):
            raise CanvasAPIError(0, "upload step 1 returned no upload_url")
        self._check_external(upload_url)
        resp = self._send(
            "POST",
            upload_url,
            auth=False,
            data={k: str(v) for k, v in params.items()},  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            files={"file": (name, _Reader(content, on_chunk) if on_chunk else content)},
        )
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            if not location:
                raise CanvasAPIError(resp.status_code, "upload step 2 redirect without Location")
            confirm = self._resolve("GET", urljoin(upload_url, location))
            return self._json(self._api("GET", confirm))
        result = self._json(resp)
        if not isinstance(result, dict):
            raise CanvasAPIError(resp.status_code, "upload returned no file JSON")
        return result  # pyright: ignore[reportUnknownVariableType]

    def download(self, url: str, on_chunk: Callable[[int], None] | None = None) -> bytes:
        """GET a file's content URL.

        ``on_chunk(n)`` (observation only) is called with the size of each piece of the
        final response body as it arrives; the returned bytes are the same with or without it.

        On the Canvas host only ``/files/<id>/download`` (this course or
        course-less) is allowed, with credentials. Any other host (signed CDN
        URLs) must be https and never receives the token. Redirects are followed
        manually (max 5) and every hop is re-checked.
        """
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            parts = _split(current)
            if parts.username or parts.password or parts.scheme not in ("http", "https"):
                raise ForbiddenEndpoint("refusing download URL with credentials or odd scheme")
            if _origin(current) == self._origin:
                path = normalize_path(parts.path, strip_api_prefix=False)
                assert_download_allowed(path, self.course_id)
                target = self._origin_url(path, parts.query)
                auth = True
            else:
                if parts.scheme != "https" or not parts.hostname:
                    raise ForbiddenEndpoint("refusing non-https download from another host")
                target = current
                auth = False
            resp = self._send("GET", target, auth=auth, on_chunk=on_chunk)
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise CanvasAPIError(resp.status_code, "redirect without Location")
                current = urljoin(target, location)
                continue
            return resp.content
        raise CanvasAPIError(0, "too many redirects")

    # ---- internals -------------------------------------------------------

    def _request_chunked(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        on_chunk: Callable[[int], None],
        kwargs: dict[str, Any],
    ) -> httpx.Response:
        with self._http.stream(method, url, headers=headers, **kwargs) as r:
            if not 200 <= r.status_code < 300:
                r.read()
                return r
            parts: list[bytes] = []
            for chunk in r.iter_bytes():
                parts.append(chunk)
                if chunk:
                    on_chunk(len(chunk))
            # iter_bytes() has already decoded the body: drop the headers describing the wire form.
            hdrs = [
                (k, v)
                for k, v in r.headers.multi_items()
                if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
            ]
            return httpx.Response(
                r.status_code, headers=hdrs, content=b"".join(parts), request=r.request
            )

    def _origin_url(self, path: str, query: str = "") -> str:
        url = f"{self.base_url}{quote(path, safe=_SAFE)}"
        return f"{url}?{query}" if query else url

    def _resolve(self, method: str, target: str) -> str:
        """Check mode + allowlist and return the URL to send. No I/O."""
        method = method.upper()
        if method not in ("GET", "POST", "PUT", "DELETE"):
            raise ForbiddenEndpoint(f"method {method} is not supported")
        if self.mode == "read" and method != "GET":
            raise ForbiddenEndpoint(f"{method} refused: client is in read mode")
        query = ""
        if target.startswith("/") and not target.startswith("//"):
            raw_path = target
        else:
            parts = _split(target)
            if (
                _origin(target) != self._origin
                or parts.username
                or parts.password
                or parts.fragment
                or not parts.path.startswith(API_PREFIX + "/")
            ):
                raise ForbiddenEndpoint("refusing URL outside this Canvas API")
            raw_path, query = parts.path, parts.query
        if _has_method_override(dict(parse_qsl(query, keep_blank_values=True))):
            raise ForbiddenEndpoint("refusing _method override in query")
        path = normalize_path(raw_path)
        assert_allowed(method, path, self.course_id)
        return self._origin_url(API_PREFIX + path, query)

    def _check_external(self, url: str) -> None:
        parts = _split(url)
        if parts.username or parts.password or not parts.hostname or parts.fragment:
            raise ForbiddenEndpoint("refusing upload URL with credentials")
        if _origin(url) == self._origin:
            raise ForbiddenEndpoint("refusing upload URL on the Canvas origin")
        if _has_method_override(dict(parse_qsl(parts.query, keep_blank_values=True))):
            raise ForbiddenEndpoint("refusing _method override in upload URL")
        if parts.scheme != "https":
            raise ForbiddenEndpoint("refusing non-https upload URL")

    def _json(self, resp: httpx.Response) -> Any:
        if not resp.content.strip():
            return None
        try:
            return resp.json()
        except ValueError:
            raise CanvasAPIError(resp.status_code, "response was not JSON") from None

    def _api(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        resp = self._send(method, url, auth=True, **kwargs)
        if resp.status_code >= 300:
            raise CanvasAPIError(resp.status_code, "unexpected redirect")
        return resp

    def _send(
        self,
        method: str,
        url: str,
        *,
        auth: bool,
        on_chunk: Callable[[int], None] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """One logical request with rate-limit pauses and retry/backoff.

        Returns responses with status < 400 (3xx included; callers decide). With
        ``on_chunk`` the body of a 2xx response is read in pieces and each piece's size
        reported; the request and the returned content are unchanged.
        """
        if any(_has_method_override(kwargs.get(k)) for k in ("data", "json", "params")):
            raise ForbiddenEndpoint("refusing _method override in request payload")
        headers = {"Authorization": f"Bearer {self._token}"} if auth else {}
        # Only idempotent methods are retried on 5xx / network errors; a POST or PUT is
        # retried only when Canvas says it was throttled (the request was not processed).
        idempotent = method in ("GET", "DELETE")
        for attempt in range(MAX_RETRIES + 1):
            delay = BACKOFF_BASE * 2**attempt
            try:
                if on_chunk is None:
                    resp = self._http.request(method, url, headers=headers, **kwargs)
                else:
                    resp = self._request_chunked(method, url, headers, on_chunk, kwargs)
            except httpx.HTTPError as exc:
                # Not chained: the exception text must never carry request headers.
                if idempotent and attempt < MAX_RETRIES:
                    self._sleep(delay)
                    continue
                raise CanvasAPIError(0, f"network error: {type(exc).__name__}") from None
            body = resp.text[:_BODY_LIMIT] if resp.status_code >= 400 else ""
            throttled = resp.status_code == 429 or (
                resp.status_code == 403 and "rate limit exceeded" in body.lower()
            )
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(float(retry_after), RETRY_AFTER_CAP)
            retryable = throttled or (idempotent and resp.status_code >= 500)
            if retryable and attempt < MAX_RETRIES:
                self._sleep(delay)
                continue
            if resp.status_code >= 400:
                raise CanvasAPIError(resp.status_code, body)
            remaining = resp.headers.get("X-Rate-Limit-Remaining")
            try:
                if remaining is not None and float(remaining) < RATE_LIMIT_LOW_WATER:
                    self._sleep(RATE_LIMIT_PAUSE)
            except ValueError:
                pass
            return resp
        raise AssertionError("unreachable")  # pragma: no cover
