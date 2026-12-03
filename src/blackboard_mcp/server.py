"""The MCP tools."""

import asyncio
import errno
import functools
import json
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .api import (
    HAS_ATTACHMENTS,
    Blackboard,
    Course,
    breadcrumb,
    build_index,
    item_type,
    local_time,
    parse_time,
)
from .browser import LoginError, interactive_login
from .config import Site
from .extract import UnsupportedFile, extract_links, extract_text, html_to_markdown, is_blackboard_file_url
from .index import Index, Indexer, max_file_bytes
from .session import AuthRequired, BlackboardClient, BlackboardError

log = logging.getLogger("blackboard_mcp")

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
CourseRef = Annotated[
    str,
    Field(description="Course id like _12345_1, the course code, or part of the course name (e.g. 'software eng')."),
]


FileCourse = Annotated[str | None, Field(description="Course id/code/name. Needed unless url is given.")]
FileContent = Annotated[str | None, Field(description="The item the file is attached to.")]
FileAttachment = Annotated[str | None, Field(description="Which attachment, if the item has several.")]
FileUrl = Annotated[str | None, Field(description="A Blackboard file URL from an item's body (…/bbcswebdav/…).")]


@dataclass(frozen=True)
class FileSource:
    url: str
    name: str
    key: str
    version: str | None = None
    location: str = ""
    folder: str = "files"


def _guard(fn):  # noqa: ANN001, ANN202
    """Turn unexpected exceptions into messages the agent can read instead of a bare failure."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:
            log.exception("Tool %s failed", fn.__name__)
            raise ToolError(f"{fn.__name__} failed: {type(exc).__name__}: {exc}") from exc

    return wrapper


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + f"\n\n[... cut at {limit} characters]"


def _safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" .")
    return name[:150] or "file"


def _publish_download(staging: Path, saved: Path) -> None:
    try:
        os.link(staging, saved)
    except OSError as exc:
        unsupported = exc.errno in (errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP)
        invalid_function = getattr(exc, "winerror", None) == 1  # ERROR_INVALID_FUNCTION
        if not (unsupported or invalid_function):
            raise
    else:
        return

    # Reserve the name exclusively before replacing it on filesystems without hard links.
    saved.touch(mode=0o600, exist_ok=False)
    try:
        staging.replace(saved)
    except OSError:
        saved.unlink(missing_ok=True)
        raise


def _validate_api_path(path: str) -> None:
    if re.search(r"%(?![0-9a-f]{2})|%2f", path, re.IGNORECASE):
        raise ToolError("Use valid percent escapes and literal path separators.")
    decoded = unquote(path)
    for candidate in (path, decoded):
        if "?" in candidate:
            raise ToolError("Put query parameters in params, not in path.")
        if (
            any(token in candidate for token in ("//", "\\", "#"))
            or any(ord(char) < 32 or ord(char) == 127 for char in candidate)
            or any(segment.partition(";")[0] in (".", "..") for segment in candidate.split("/"))
        ):
            raise ToolError("Use a Blackboard API path without ambiguous separators, fragments or dot segments.")
    if unquote(decoded) != decoded:
        raise ToolError("Percent-encode the path only once.")
    if not path.startswith("/learn/api/") or not decoded.startswith("/learn/api/"):
        raise ToolError("path must start with /learn/api/")


def build_server(site: Site, *, transport: httpx.AsyncBaseTransport | None = None) -> MCPServer:
    client = BlackboardClient(site, transport=transport)
    bb = Blackboard(client)
    state: dict[str, Any] = {"index": None, "indexer": None, "login_error": None}
    text_cache: OrderedDict[str, str] = OrderedDict()
    max_age = float(os.environ.get("BLACKBOARD_INDEX_MAX_AGE_HOURS", "12")) * 3600
    auto_limit = int(os.environ.get("BLACKBOARD_AUTO_INDEX_COURSES", "15"))

    def indexer() -> Indexer:
        if state["indexer"] is None:
            state["index"] = Index(site.index_file)
            state["indexer"] = Indexer(bb, state["index"])
        return state["indexer"]

    mcp = MCPServer(
        name="blackboard",
        title=f"Blackboard ({site.host})",
        instructions=(
            f"Read-only access to the user's Blackboard Learn site at {site.base_url}. "
            "Start with list_courses. Every `course` argument takes a course id (_123_1), a course code, or part "
            "of the course name. Use search to find things by keyword across courses; pass include_files=true to "
            "also search inside PDFs, Word and PowerPoint files (the first run downloads them and takes a while). "
            "Browse with course_outline, open items with read_content, and read attachments with read_file. "
            "Use save_file to save an original file locally. "
            "upcoming lists due dates and calendar events; announcements and grades do what they say. "
            "If a tool reports that the user isn't signed in, call login."
        ),
    )
    tool = functools.partial(mcp.tool, structured_output=False, annotations=READ_ONLY)

    async def current_courses(limit: int | None = None) -> list[Course]:
        courses = [c for c in await bb.courses() if c.current]
        return courses[:limit] if limit else courses

    # ----- auth -----------------------------------------------------------------

    @mcp.tool(structured_output=False, annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True))
    @_guard
    async def login(
        ctx: Context,
        wait_seconds: Annotated[int, Field(description="How long to wait for the user before returning.", ge=5, le=900)] = 50,
    ) -> str:
        """Sign the user in to Blackboard. Opens a browser window on the user's screen at the Blackboard site,
        where they sign in as usual (university SSO, MFA). Tell the user to look for the window. If this returns
        before they finish, call it again; it keeps waiting on the same window. The session is picked up as soon
        as they finish, even between calls."""
        if not client.login_open:
            if client.has_session and (user := await client.probe()):
                bb.forget_caches()
                return f"Already signed in to {site.base_url} as {bb.display_name(user)}."
            task = asyncio.create_task(interactive_login(site))

            def finished(t: asyncio.Task) -> None:
                if t.cancelled() or t.exception() is not None:
                    return
                try:
                    client.apply_login(t.result())
                    bb.forget_caches()
                except Exception as exc:  # noqa: BLE001 - reported by the next login call
                    log.warning("Couldn't store the new session: %s", exc)
                    state["login_error"] = str(exc)

            state["login_error"] = None
            task.add_done_callback(finished)
            client.login_task = task
        task = client.login_task
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while not task.done() and loop.time() < deadline:
            await asyncio.wait({task}, timeout=min(10, max(0.1, deadline - loop.time())))
            if not task.done():
                await ctx.report_progress(0, None, "Waiting for the user to sign in in the browser window...")
        if not task.done():
            return (
                f"A browser window is open at {site.base_url}. Ask the user to finish signing in there, "
                "then call login again."
            )
        try:
            result = task.result()
        except LoginError as exc:
            raise ToolError(f"Sign-in didn't complete: {exc}") from exc
        await asyncio.sleep(0)  # let the done-callback store the session
        if state["login_error"]:
            raise ToolError(f"Sign-in finished but the session couldn't be saved: {state['login_error']}")
        return f"Signed in to {site.base_url} as {bb.display_name(result.user or {})}. The session is saved."

    @tool()
    @_guard
    async def status() -> str:
        """Show which Blackboard site this is, who is signed in, and what the local search index holds."""
        lines = [f"Blackboard site: {site.base_url}"]
        if not client.has_session:
            lines.append("Signed in: no. Call login.")
        else:
            user = await client.probe()
            lines.append(f"Signed in as: {bb.display_name(user)}" if user else "Session expired. Call login.")
        lines.append(f"Data folder: {site.dir}")
        if site.index_file.exists():
            idx = indexer().index.status()
            lines.append(f"Search index: {len(idx)} courses")
            for row in sorted(idx.values(), key=lambda r: r["name"].lower()):
                age = (time.time() - row["indexed_at"]) / 3600
                files = "with file text" if row["with_files"] else "no file text"
                lines.append(f"- {row['name']}: {row['docs']} entries, {files}, {age:.1f} h old")
            if running := indexer().describe():
                lines.append("Index jobs:\n" + running)
        else:
            lines.append("Search index: empty (search builds it on first use)")
        return "\n".join(lines)

    # ----- courses and content ------------------------------------------------------

    @tool()
    @_guard
    async def list_courses(
        query: Annotated[str | None, Field(description="Only courses whose name or code contains this text.")] = None,
        include_past: Annotated[bool, Field(description="Also list past, closed or unavailable courses.")] = False,
    ) -> str:
        """List the user's Blackboard courses and organisations with their ids. Current courses come first."""
        courses = await bb.courses(refresh=True)
        shown = [c for c in courses if include_past or c.current]
        if query:
            words = query.lower().split()
            shown = [c for c in shown if all(w in f"{c.code} {c.name}".lower() for w in words)]
        hidden = len(courses) - len([c for c in courses if c.current])
        head = f"{len(shown)} course(s) on {site.host}"
        if not include_past and hidden:
            head += f" ({hidden} past or unavailable hidden; pass include_past=true to see them)"
        lines = [head + ":"]
        for c in shown:
            bits = [f"id={c.id}"]
            if c.organization:
                bits.append("organisation")
            if c.ultra:
                bits.append(c.ultra)
            if c.term:
                bits.append(f"term {c.term}")
            if c.role and c.role != "Student":
                bits.append(f"role {c.role}")
            if c.last_accessed:
                bits.append(f"last opened {local_time(c.last_accessed, False)}")
            if not c.current:
                bits.append("past" if c.available else "unavailable")
            lines.append(f"- {c.label} | " + " | ".join(bits))
        return "\n".join(lines)

    @tool()
    @_guard
    async def course_outline(
        course: CourseRef,
        folder_id: Annotated[str | None, Field(description="Show only what's inside this folder or module.")] = None,
        max_depth: Annotated[int, Field(ge=1, le=20)] = 8,
        max_lines: Annotated[int, Field(ge=20, le=3000)] = 500,
    ) -> str:
        """Show a course's content tree (folders, modules, documents, files, links, assignments) with item ids."""
        c = await bb.course(course)
        items = await bb.tree(c.id)
        by_id, children = build_index(items)
        start = folder_id
        if folder_id and folder_id not in by_id:
            raise ToolError(f"No item {folder_id} in {c.label}. Call course_outline without folder_id first.")
        title = by_id[folder_id].get("title") if folder_id else None
        lines = [f"{c.label} id={c.id} {c.url}"]
        if folder_id:
            crumb = breadcrumb(by_id[folder_id], by_id)
            lines.append(f"Inside: {crumb + ' > ' if crumb else ''}{title}")
        if not children.get(start):
            lines.append("(nothing here that your account can see)")
            return "\n".join(lines)

        def count(parent: str) -> int:
            return sum(1 + count(k["id"]) for k in children.get(parent, []))

        cut = False

        def walk(parent: str | None, depth: int) -> None:
            nonlocal cut
            for it in children.get(parent, []):
                if len(lines) >= max_lines:
                    cut = True
                    return
                handler = it.get("contentHandler") or {}
                extra = ""
                if handler.get("url"):
                    extra = f" -> {handler['url']}"
                elif (handler.get("file") or {}).get("fileName"):
                    extra = f" [{handler['file']['fileName']}]"
                pad = "  " * depth
                lines.append(f"{pad}- [{item_type(it)}] {it.get('title') or 'untitled'} (id={it['id']}){extra}")
                if it["id"] in children:
                    if depth + 1 < max_depth:
                        walk(it["id"], depth + 1)
                    else:
                        lines.append(f"{pad}  ... {count(it['id'])} more items, use folder_id={it['id']}")

        walk(start, 0)
        if cut:
            lines.append(f"[stopped at {max_lines} lines; pass folder_id to look inside one folder]")
        return "\n".join(lines)

    @tool()
    @_guard
    async def read_content(
        course: CourseRef,
        content_id: Annotated[str, Field(description="Item id from course_outline or search, like _987654_1.")],
        max_chars: Annotated[int, Field(ge=1000, le=200000)] = 30000,
    ) -> str:
        """Open one content item: its text, link, attached files, links in the body, due date and what's inside
        it if it is a folder. Use read_file to read the attached files."""
        c = await bb.course(course)
        it = await bb.item(c.id, content_id)
        try:
            by_id, children = build_index(await bb.tree(c.id))
        except BlackboardError:
            by_id, children = {}, {}
        handler = it.get("contentHandler") or {}
        lines = [f"# {it.get('title') or 'untitled'}", f"Type: {item_type(it)} | Course: {c.label}"]
        if crumb := breadcrumb(it, by_id):
            lines.append(f"Location: {crumb}")
        lines.append(f"Modified: {local_time(it.get('modified'))} | Open in browser: {bb.item_url(c, it)}")
        if handler.get("url"):
            lines.append(f"Link target: {handler['url']}")
        av = (it.get("availability") or {}).get("adaptiveRelease") or {}
        if av.get("end"):
            lines.append(f"Visible until: {local_time(av['end'])}")
        if it.get("hasGradebookColumns"):
            try:
                cols = await bb.c.paginate(f"/learn/api/public/v2/courses/{c.id}/gradebook/columns", {"contentId": it["id"]})
                for col in cols:
                    due = (col.get("grading") or {}).get("due")
                    pts = (col.get("score") or {}).get("possible")
                    lines.append(
                        f"Graded: {col.get('displayName') or col.get('name')}"
                        + (f" | due {local_time(due)}" if due else "")
                        + (f" | out of {pts:g}" if isinstance(pts, (int, float)) else "")
                    )
            except BlackboardError:
                pass
        if it.get("description"):
            lines += ["", "## Description", it["description"]]
        body = html_to_markdown(it.get("body"), site.base_url)
        if body:
            lines += ["", "## Body", body]
        if handler.get("id") in HAS_ATTACHMENTS:
            try:
                atts = await bb.attachments(c.id, it["id"])
            except BlackboardError as exc:
                atts, lines = [], lines + ["", f"(couldn't list attachments: {exc})"]
            if atts:
                lines += ["", "## Attached files"]
                for a in atts:
                    lines.append(
                        f"- {a.get('fileName')} ({a.get('mimeType') or 'unknown type'}): "
                        f'read_file(course="{c.id}", content_id="{it["id"]}", attachment_id="{a["id"]}")'
                    )
        links = extract_links(it.get("body"), site.base_url)
        if links:
            lines += ["", "## Links in the body"]
            for text, url in links:
                tag = " (Blackboard file: read_file(url=...))" if is_blackboard_file_url(url, site.hostname) else ""
                lines.append(f"- {text}: {url}{tag}")
        if kids := children.get(it["id"]):
            lines += ["", "## Contains"]
            for k in kids:
                lines.append(f"- [{item_type(k)}] {k.get('title') or 'untitled'} (id={k['id']})")
        return _clip("\n".join(lines), max_chars)

    def file_from_url(url: str) -> FileSource:
        url = site.url(url) if url.startswith("/") else url
        if not site.owns(url):
            raise ToolError(f"{url} isn't on {site.hostname}. Fetch outside links with your normal web tools.")
        name = url.split("?")[0].rsplit("/", 1)[-1] or "file"
        return FileSource(url, name, f"url:{url}")

    async def resolve_file(
        course: str | None, content_id: str | None, attachment_id: str | None, url: str | None,
    ) -> FileSource:
        if url:
            return file_from_url(url)
        if not (course and content_id):
            raise ToolError("Pass course and content_id (plus attachment_id if there are several files), or url.")
        course_obj = await bb.course(course)
        it = await bb.item(course_obj.id, content_id)
        atts: list[dict[str, Any]] = []
        if (it.get("contentHandler") or {}).get("id") in HAS_ATTACHMENTS:
            atts = await bb.attachments(course_obj.id, content_id)
        if attachment_id is None:
            if len(atts) == 1:
                attachment_id = atts[0]["id"]
            elif len(atts) > 1:
                listing = "\n".join(f"- {a.get('fileName')}: attachment_id={a['id']}" for a in atts)
                raise ToolError(f"'{it.get('title')}' has {len(atts)} files. Pick one:\n{listing}")
            else:
                files = [u for _, u in extract_links(it.get("body"), site.base_url) if is_blackboard_file_url(u, site.hostname)]
                if len(files) == 1:
                    return file_from_url(files[0])
                hint = "\n".join(f"- {u}" for u in files)
                raise ToolError(
                    f"'{it.get('title')}' has no attached file."
                    + (f" Files linked in its body (pass one as url):\n{hint}" if files else " Try read_content.")
                )
        name = next((a.get("fileName") for a in atts if a["id"] == attachment_id), None) or "file"
        return FileSource(
            url=bb.attachment_url(course_obj.id, content_id, attachment_id),
            name=name,
            key=f"att:{course_obj.id}:{content_id}:{attachment_id}",
            version=it.get("modified") or "",
            location=f"{course_obj.label} > {it.get('title')}",
            folder=course_obj.code,
        )

    @tool()
    @_guard
    async def read_file(
        course: FileCourse = None,
        content_id: FileContent = None,
        attachment_id: FileAttachment = None,
        url: FileUrl = None,
        offset: Annotated[int, Field(ge=0, description="Character offset to start from, for long files.")] = 0,
        max_chars: Annotated[int, Field(ge=1000, le=200000)] = 25000,
    ) -> str:
        """Read a course file as text: PDF (page by page), Word, PowerPoint (slide by slide, with notes), Excel,
        HTML, and plain text or code. Long files come back in chunks; follow the offset hint for more."""
        source = await resolve_file(course, content_id, attachment_id, url)
        key, version, name = source.key, source.version, source.name
        idx = indexer().index
        text = text_cache.get(key)
        if text is None:
            text = idx.file_text(key, version, max_age=None if version is not None else 6 * 3600)
        if not text:
            dl = await client.download(source.url, max_bytes=max_file_bytes(), fallback_name=name)
            name = dl.filename or name
            try:
                text = await asyncio.to_thread(extract_text, dl.data, name, dl.content_type, site.base_url)
            except UnsupportedFile as exc:
                raise ToolError(f"{exc} Use save_file with the same file arguments to get the original.") from exc
            idx.put_file_text(key, version, text)
        text_cache[key] = text
        text_cache.move_to_end(key)
        while len(text_cache) > 12:
            text_cache.popitem(last=False)

        total = len(text)
        chunk = text[offset : offset + max_chars]
        end = offset + len(chunk)
        head = [f"File: {name}" + (f" ({source.location})" if source.location else "")]
        if total == 0:
            head.append("(the file contains no extractable text)")
        elif offset >= total:
            head.append(f"Offset {offset} is past the end ({total} characters).")
        elif offset or end < total:
            more = f" Call read_file again with offset={end} for more." if end < total else ""
            head.append(f"Characters {offset}-{end} of {total}.{more}")
        return "\n".join(head) + "\n\n" + chunk

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    @_guard
    async def save_file(
        course: FileCourse = None,
        content_id: FileContent = None,
        attachment_id: FileAttachment = None,
        url: FileUrl = None,
    ) -> str:
        """Save the original course file locally and return the path."""
        source = await resolve_file(course, content_id, attachment_id, url)
        dl = await client.download(source.url, max_bytes=max_file_bytes() * 4, fallback_name=source.name)
        folder = site.downloads_dir / _safe_name(source.folder)
        folder.mkdir(parents=True, exist_ok=True)
        saved = folder / _safe_name(dl.filename or source.name)
        file = tempfile.NamedTemporaryFile(dir=folder, delete=False)
        staging = Path(file.name)
        try:
            with file:
                file.write(dl.data)
            _publish_download(staging, saved)
        except FileExistsError:
            raise ToolError(f"A file already exists at {saved}.") from None
        finally:
            staging.unlink(missing_ok=True)
        return f"Saved to: {saved}"

    # ----- search ------------------------------------------------------------------

    async def _targets(course: str | None, include_past: bool = False) -> tuple[list[Course], str]:
        if course:
            return [await bb.course(course)], ""
        if include_past:
            return await bb.courses(), ""
        current = await current_courses()
        note = ""
        if len(current) > auto_limit:
            note = (
                f"Only the {auto_limit} most recently opened current courses were included; "
                "pass course=... to search another one."
            )
        return current[:auto_limit], note

    def _progress_reporter(ctx: Context, ix: Indexer, ids: list[str]):  # noqa: ANN202
        async def report() -> None:
            done = sum(1 for i in ids if ix.progress.get(i, {}).get("finished"))
            await ctx.report_progress(done, len(ids), "Indexing Blackboard courses")

        return report

    @tool()
    @_guard
    async def search(
        ctx: Context,
        query: Annotated[str, Field(description='Keywords. All words must match first, then any word. Use "quotes" for a phrase and word* for a prefix.')],
        course: Annotated[str | None, Field(description="Limit to one course. Default: all current courses.")] = None,
        include_files: Annotated[bool, Field(description="Also search inside attached PDFs, slides and documents. The first run per course downloads them.")] = False,
        kinds: Annotated[list[str] | None, Field(description="Limit to some of: content, file, announcement.")] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 15,
        wait_seconds: Annotated[int, Field(ge=0, le=600, description="How long to wait for indexing before answering with what's ready.")] = 50,
    ) -> str:
        """Find things across courses by keyword: content titles and text, announcements and, with
        include_files=true, the text of PDFs, Word and PowerPoint files. Builds a local index on first use and
        refreshes it when it is older than 12 hours. Each hit says which tool call opens it."""
        targets, note = await _targets(course)
        if kinds:
            kinds = [k.strip().lower().rstrip("s") for k in kinds]
        ix = indexer()
        tasks = [ix.start(c, include_files) for c in targets if ix.needs(c, include_files, max_age)]
        ids = [c.id for c in targets]
        finished = await ix.wait(tasks, wait_seconds, _progress_reporter(ctx, ix, ids)) if tasks else True
        failures = [t.exception() for t in tasks if t.done() and not t.cancelled() and t.exception()]
        if any(isinstance(e, AuthRequired) for e in failures):
            raise next(e for e in failures if isinstance(e, AuthRequired))

        mode, hits = ix.index.search(query, ids, kinds, limit)
        lines = []
        if not finished:
            lines.append(
                "Indexing is still running, so results may be incomplete. Call search again in a minute.\n"
                + ix.describe(ids)
            )
        elif failures:
            lines.append("Some courses couldn't be indexed:\n" + ix.describe(ids))
        if note:
            lines.append(note)
        if not hits:
            tip = "" if include_files else " Try include_files=true to search inside files too,"
            lines.append(f"No matches for {query!r} in {len(targets)} course(s).{tip} or browse with course_outline.")
            return "\n".join(lines)
        lines.append(f"{len(hits)} result(s) for {query!r} (matched {mode}):")
        for n, h in enumerate(hits, 1):
            where = f"{h.course_name}" + (f" > {h.location}" if h.location else "")
            lines.append(f"{n}. [{h.kind}] {h.title} | {where}")
            lines.append(f"   {h.snippet}")
            if h.kind == "file" and h.attachment_id:
                at = f", offset={h.offset}" if h.offset else ""
                page = f" (match on {h.page})" if h.page else ""
                lines.append(f'   open: read_file(course="{h.course_id}", content_id="{h.content_id}", attachment_id="{h.attachment_id}"{at}){page}')
            elif h.kind == "file":
                at = f", offset={h.offset}" if h.offset else ""
                lines.append(f'   open: read_file(url="{h.url}"{at})')
            elif h.kind == "announcement":
                lines.append(f'   posted {local_time(h.modified)}; full text: announcements(course="{h.course_id}")')
            else:
                lines.append(f'   open: read_content(course="{h.course_id}", content_id="{h.content_id}")')
        return "\n".join(lines)

    @tool()
    @_guard
    async def sync_index(
        ctx: Context,
        course: Annotated[str | None, Field(description="One course. Default: all current courses.")] = None,
        include_files: Annotated[bool, Field(description="Download and index file text too.")] = True,
        include_past: Annotated[bool, Field(description="Index past courses too (only when course isn't given).")] = False,
        wait_seconds: Annotated[int, Field(ge=0, le=600)] = 50,
    ) -> str:
        """Rebuild the local search index now, including the text of course files by default. Runs in the
        background; if it isn't done when this returns, call it again (or status) to check progress."""
        targets, note = await _targets(course, include_past)
        ix = indexer()
        tasks = [ix.start(c, include_files) for c in targets]
        ids = [c.id for c in targets]
        finished = await ix.wait(tasks, wait_seconds, _progress_reporter(ctx, ix, ids))
        head = "Index is up to date." if finished else "Still indexing in the background. Call sync_index or status again to check."
        return "\n".join(p for p in (head, note, ix.describe(ids)) if p)

    # ----- announcements, calendar, grades -------------------------------------------

    @tool()
    @_guard
    async def announcements(
        course: Annotated[str | None, Field(description="One course. Default: all current courses.")] = None,
        days: Annotated[int, Field(ge=1, le=3650, description="Only announcements from the last N days.")] = 30,
        limit: Annotated[int, Field(ge=1, le=200)] = 25,
        max_chars_each: Annotated[int, Field(ge=100, le=50000)] = 3000,
    ) -> str:
        """Course announcements, newest first."""
        targets = [await bb.course(course)] if course else await current_courses()
        since = datetime.now(timezone.utc) - timedelta(days=days)

        async def fetch(c: Course) -> tuple[Course, list[dict[str, Any]] | str]:
            try:
                return c, await bb.announcements(c.id)
            except AuthRequired:
                raise
            except BlackboardError as exc:
                return c, str(exc)

        results = await asyncio.gather(*(fetch(c) for c in targets))
        rows, problems = [], []
        for c, anns in results:
            if isinstance(anns, str):
                problems.append(f"- {c.label}: {anns}")
                continue
            for a in anns:
                when = parse_time(a.get("created") or a.get("modified"))
                if when and when >= since:
                    rows.append((when, c, a))
        rows.sort(key=lambda r: r[0], reverse=True)
        out = [f"{min(len(rows), limit)} of {len(rows)} announcement(s) from the last {days} days:"]
        for when, c, a in rows[:limit]:
            body = _clip(html_to_markdown(a.get("body"), site.base_url), max_chars_each)
            out += ["", f"## {a.get('title') or 'Announcement'}", f"{c.label} | {local_time(when.isoformat())}", body]
        if problems:
            out += ["", "Couldn't read announcements for:", *problems]
        return "\n".join(out)

    @tool()
    @_guard
    async def upcoming(
        days_ahead: Annotated[int, Field(ge=0, le=365)] = 21,
        days_back: Annotated[int, Field(ge=0, le=365, description="Also show the last N days.")] = 0,
        course: Annotated[str | None, Field(description="Only this course.")] = None,
        only_due: Annotated[bool, Field(description="Only gradable items (assignment and test due dates).")] = False,
    ) -> str:
        """Due dates and calendar events from the Blackboard calendar, in the computer's local time zone."""
        now = datetime.now(timezone.utc)
        c = await bb.course(course) if course else None
        items = await bb.calendar(now - timedelta(days=days_back), now + timedelta(days=days_ahead), c.id if c else None)
        names = {x.id: x.label for x in await bb.courses()}
        if only_due:
            items = [i for i in items if i.get("type") == "GradebookColumn"]
        tz = datetime.now().astimezone().strftime("%Z %z")
        out = [f"{len(items)} item(s) from {days_back} days ago to {days_ahead} days ahead (times in {tz}):"]
        for i in items:
            where = names.get(i.get("calendarId"), i.get("calendarName") or i.get("type"))
            extra = (i.get("dynamicCalendarItemProps") or {}).get("eventType")
            if i.get("type") == "GradebookColumn":
                line = f"- DUE {local_time(i.get('end') or i.get('start'))} | {where} | {i.get('title')}"
            else:
                end = parse_time(i.get("end"))
                line = f"- {local_time(i.get('start'))}" + (f"-{end.astimezone():%H:%M}" if end else "")
                line += f" | {where} | {i.get('title')}"
            if extra:
                line += f" ({extra})"
            if i.get("location"):
                line += f" @ {i['location']}"
            out.append(line)
            if i.get("description"):
                out.append("    " + _clip(" ".join(html_to_markdown(i["description"], site.base_url).split()), 300))
        if not items:
            out.append("(nothing on the calendar)")
        return "\n".join(out)

    @tool()
    @_guard
    async def grades(course: CourseRef) -> str:
        """The user's own grades, feedback and due dates in one course, as Blackboard shows them to the student.
        For items with a due date or awaiting grading, also checks the user's attempts and reports whether the
        work was actually submitted, is only a saved draft, or has no submission."""
        c = await bb.course(course)
        problems = []
        try:
            columns = await bb.grade_columns(c.id)
        except AuthRequired:
            raise
        except BlackboardError as exc:
            columns, problems = [], [f"grade columns: {exc}"]
        try:
            mine = {g["columnId"]: g for g in await bb.my_grades(c.id)}
        except AuthRequired:
            raise
        except BlackboardError as exc:
            mine, problems = {}, problems + [f"grades: {exc}"]
        check = [col for col in columns
                 if (col.get("grading") or {}).get("due") or mine.get(col["id"], {}).get("status") == "NeedsGrading"]  # fmt: skip

        async def attempts(col_id: str) -> list[dict[str, Any]] | None:
            try:
                return await bb.my_attempts(c.id, col_id)
            except AuthRequired:
                raise
            except BlackboardError:
                return None

        found = dict(zip([col["id"] for col in check], await asyncio.gather(*(attempts(col["id"]) for col in check))))
        out = [f"Grades in {c.label}:"]
        seen = set()
        for col in columns:
            seen.add(col["id"])
            g = mine.get(col["id"], {})
            possible = (col.get("score") or {}).get("possible")
            due = (col.get("grading") or {}).get("due")
            out.append(f"- {col.get('displayName') or col.get('name')}: {_grade_text(g, possible)}"
                       + (f" | due {local_time(due)}" if due else "")
                       + (f" | {_submission_text(found[col['id']], g)}" if found.get(col["id"]) is not None else ""))  # fmt: skip
            if g.get("feedback"):
                out.append("    Feedback: " + " ".join(html_to_markdown(g["feedback"], site.base_url).split()))
        for cid, g in mine.items():
            if cid not in seen:
                out.append(f"- column {cid}: {_grade_text(g, None)}")
        if len(out) == 1:
            out.append("(no grade items visible)")
        if problems:
            out += ["", "Blackboard refused part of this:", *problems]
        return "\n".join(out)

    @tool()
    @_guard
    async def api_get(
        path: Annotated[str, Field(description="Path starting with /learn/api/, e.g. /learn/api/public/v1/courses/_1_1/contents")],
        params: Annotated[dict[str, str | int | bool] | None, Field(description="Query parameters.")] = None,
        max_chars: Annotated[int, Field(ge=1000, le=200000)] = 40000,
    ) -> str:
        """Raw GET against the Blackboard Learn REST API with the user's session, for anything the other tools
        don't cover. Read-only. API reference: https://developer.anthology.com/portal/displayApi"""
        _validate_api_path(path)
        clean = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in (params or {}).items()}
        data = await client.get_json(path, clean or None)
        return _clip(json.dumps(data, indent=1, ensure_ascii=False), max_chars)

    mcp.bb = bb  # type: ignore[attr-defined]  # handy for tests
    return mcp


_SUBMITTED = {"NeedsGrading", "Completed", "NeedsMoreGrading", "InMoreProgress"}
_DRAFT = {"InProgress", "Suspended"}


def _submission_text(attempts: list[dict[str, Any]], g: dict[str, Any]) -> str:
    """Say plainly whether the user submitted, based on attempt statuses rather than the grade column's flag."""

    def when(a: dict[str, Any]) -> str:
        return a.get("attemptDate") or a.get("created") or ""

    done = sorted((a for a in attempts if a.get("status") in _SUBMITTED), key=when)
    drafts = sorted((a for a in attempts if a.get("status") in _DRAFT), key=when)
    if done:
        last = done[-1]
        text = "SUBMITTED" + (f" {local_time(when(last))}" if when(last) else "")
        if drafts and when(drafts[-1]) > when(last):
            text += ", plus a newer draft that is NOT submitted"
        return text
    if drafts:
        return "DRAFT IN PROGRESS, NOT SUBMITTED" + (f" (started {local_time(when(drafts[-1]))})" if when(drafts[-1]) else "")
    if g.get("status") == "NeedsGrading":
        return "no attempt visible to you, though the column awaits grading (maybe a groupmate submitted)"
    return "NOT SUBMITTED"


def _grade_text(g: dict[str, Any], possible: float | None) -> str:
    if not g:
        return "no grade yet"
    if g.get("exempt"):
        return "exempt"
    score = g.get("score")
    text = g.get("text")
    out = text or (f"{score:g}" if isinstance(score, (int, float)) else "")
    if isinstance(score, (int, float)) and isinstance(possible, (int, float)) and possible:
        out = f"{score:g}/{possible:g}" + (f" ({text})" if text and text not in (f"{score:g}", str(score)) else "")
    status = g.get("status")
    if status and status != "Graded":
        out = f"{out} [{status}]" if out else f"[{status}]"
    return out or "no grade yet"
