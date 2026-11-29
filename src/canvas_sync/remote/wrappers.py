"""Wrapper pages for ``stable_link`` files (SPEC.md "Replacing files without breaking
links", step 5; CONTRACTS.md sections 8 and 9).

A wrapper page is an ordinary Canvas page whose body links to the file. Pages are updated
in place, so the page URL stays the same when the file is replaced (a new ``canvas_id``).
The operations arrive through ``remote/files.py`` (their key is a ``Kind.FILE`` key ending
in ``#page``), after the file's own operation, so the file's id is read from ``ctx.ids``
at run time. Only page endpoints that ``remote/allowlist.py`` already allows are used.
"""

from __future__ import annotations

from html import escape
from typing import Any
from urllib.parse import quote

from canvas_sync.errors import CanvasSyncError
from canvas_sync.model.base import CanvasObject, Kind, ObjectKey
from canvas_sync.plan.files import WrapperPage
from canvas_sync.remote.context import ApplyContext
from canvas_sync.remote.http import CanvasClient


def is_wrapper(obj: CanvasObject | None) -> bool:
    return isinstance(obj, WrapperPage)


def _page(obj: CanvasObject) -> WrapperPage:
    if not isinstance(obj, WrapperPage):
        raise TypeError(f"expected a WrapperPage, got {type(obj).__name__}")
    return obj


def body_html(course_id: int, file_id: int, name: str) -> str:
    """Page body: a Canvas file link with inline preview."""
    n = escape(name, quote=True)
    return (
        f'<p><a class="instructure_file_link instructure_scribd_file" title="{n}" '
        f'href="/courses/{course_id}/files/{file_id}?wrap=1" target="_blank" '
        f'data-api-endpoint="/api/v1/courses/{course_id}/files/{file_id}" '
        f'data-api-returntype="File">{n}</a></p>'
    )


def _body(ctx: ApplyContext, page: WrapperPage) -> str:
    fid = ctx.ids.get(ObjectKey(Kind.FILE, page.file_path))
    if not isinstance(fid, int) or isinstance(fid, bool):
        raise CanvasSyncError(f"{page.file_path}: file has no Canvas id; no link page written")
    return body_html(ctx.config.course_id, fid, page.title)


def _url(ctx: ApplyContext, slug: str) -> str:
    return f"/courses/{ctx.config.course_id}/pages/{quote(slug, safe='')}"


def create(client: CanvasClient, obj: CanvasObject, ctx: ApplyContext) -> int | str:
    """POST the page; returns its url slug."""
    page = _page(obj)
    row = client.post(
        f"/courses/{ctx.config.course_id}/pages",
        json={
            "wiki_page": {
                "title": page.title,
                "body": _body(ctx, page),
                "published": page.published,
            }
        },
    )
    slug = str(row["url"])
    ctx.ids[ObjectKey(Kind.FILE, page.file_path + "#page")] = slug
    return slug


def update(
    client: CanvasClient, before: CanvasObject, after: CanvasObject, ctx: ApplyContext
) -> None:
    """Point the existing page at the file's current id and match its published state.
    The title is never sent (Canvas would change the page's url with it). A no-op for an
    unmanaged page (``stable_link`` turned off)."""
    new = _page(after)
    if not new.managed:
        return
    slug = new.canvas_id
    if not isinstance(slug, str) or not slug:
        raise CanvasSyncError(f"{new.file_path}: link page has no url")
    live: Any = client.get_one(_url(ctx, slug))
    row: dict[str, Any] = live if isinstance(live, dict) else {}  # pyright: ignore[reportUnknownVariableType]
    fields: dict[str, Any] = {}
    body = _body(ctx, new)
    if row.get("body") != body:
        fields["body"] = body
    if bool(row.get("published")) != new.published:
        fields["published"] = new.published
    if fields:
        client.put(_url(ctx, slug), json={"wiki_page": fields})
    ctx.ids[ObjectKey(Kind.FILE, new.file_path + "#page")] = slug
