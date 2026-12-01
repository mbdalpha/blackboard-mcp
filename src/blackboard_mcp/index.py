"""Local full-text index of course content, announcements and (optionally) file text.

Blackboard has no search API for students, so we crawl what the user can see and keep
it in SQLite FTS5. Extracted file text is cached by item version, so re-indexing only
downloads files that changed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .api import HAS_ATTACHMENTS, Blackboard, Course, breadcrumb, build_index
from .extract import UnsupportedFile, extract_links, extract_text, html_to_markdown, is_blackboard_file_url
from .session import AuthRequired, BlackboardError

log = logging.getLogger("blackboard_mcp")

SKIP_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".svg", ".webp", ".heic",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".exe", ".dmg", ".iso", ".jar", ".class", ".mat", ".sav",
}  # fmt: skip
STOPWORDS = set(
    "a an and are as at be by can do does for from has have how i in is it its me my of on or our "
    "the their there this to was we what when where which who why will with you your".split()
)


def max_file_bytes() -> int:
    return int(float(os.environ.get("BLACKBOARD_MAX_FILE_MB", "50")) * 1_000_000)


@dataclass
class Doc:
    kind: str  # content | announcement | file
    content_id: str
    title: str
    location: str
    url: str
    modified: str
    body: str
    attachment_id: str = ""


@dataclass
class Hit:
    course_id: str
    course_name: str
    kind: str
    content_id: str
    attachment_id: str
    title: str
    location: str
    url: str
    modified: str
    snippet: str
    offset: int | None
    page: str | None


class Index:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS courses(
                course_id TEXT PRIMARY KEY, name TEXT, indexed_at REAL, with_files INTEGER, docs INTEGER);
            CREATE TABLE IF NOT EXISTS file_text(
                key TEXT PRIMARY KEY, version TEXT, text TEXT, note TEXT, fetched_at REAL);
            """
        )
        try:
            self.db.execute(
                """CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(
                    course_id UNINDEXED, course_name, kind UNINDEXED, content_id UNINDEXED,
                    attachment_id UNINDEXED, title, location, url UNINDEXED, modified UNINDEXED, body,
                    tokenize = 'porter unicode61 remove_diacritics 2')"""
            )
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                "This Python's SQLite lacks FTS5, which search needs. Run the server with a uv-managed Python."
            ) from exc

    # ----- writes ----------------------------------------------------------

    def replace(self, course: Course, docs: list[Doc], kinds: tuple[str, ...]) -> None:
        marks = ",".join("?" * len(kinds))
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute(f"DELETE FROM docs WHERE course_id = ? AND kind IN ({marks})", (course.id, *kinds))
            self.db.executemany(
                "INSERT INTO docs VALUES (?,?,?,?,?,?,?,?,?,?)", [self._row(course, d) for d in docs]
            )

    def add(self, course: Course, doc: Doc) -> None:
        self.db.execute("INSERT INTO docs VALUES (?,?,?,?,?,?,?,?,?,?)", self._row(course, doc))

    @staticmethod
    def _row(course: Course, d: Doc) -> tuple:
        return (course.id, course.label, d.kind, d.content_id, d.attachment_id, d.title, d.location, d.url,
                d.modified, d.body)  # fmt: skip

    def mark(self, course: Course, with_files: bool) -> None:
        count = self.db.execute("SELECT count(*) FROM docs WHERE course_id = ?", (course.id,)).fetchone()[0]
        self.db.execute(
            "INSERT OR REPLACE INTO courses VALUES (?,?,?,?,?)",
            (course.id, course.label, time.time(), int(with_files), count),
        )

    def file_text(self, key: str, version: str | None, max_age: float | None = None) -> str | None:
        row = self.db.execute("SELECT version, text, fetched_at FROM file_text WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        if version is not None and row[0] != version:
            return None
        if max_age is not None and time.time() - row[2] > max_age:
            return None
        return row[1]

    def put_file_text(self, key: str, version: str | None, text: str, note: str = "") -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO file_text VALUES (?,?,?,?,?)", (key, version, text, note, time.time())
        )

    # ----- reads -------------------------------------------------------------

    def status(self) -> dict[str, dict[str, Any]]:
        rows = self.db.execute("SELECT course_id, name, indexed_at, with_files, docs FROM courses").fetchall()
        return {r[0]: {"name": r[1], "indexed_at": r[2], "with_files": bool(r[3]), "docs": r[4]} for r in rows}

    def search(self, query: str, course_ids: list[str] | None, kinds: list[str] | None, limit: int) -> tuple[str, list[Hit]]:
        terms = _terms(query)
        if not terms:
            return "none", []
        meaningful = [t for t in terms if t.strip('"*').lower() not in STOPWORDS] or terms
        attempts = [("all words", " ".join(meaningful))]
        if len(meaningful) > 1 or len(terms) > len(meaningful):
            attempts.append(("any word", " OR ".join(terms)))
        for mode, match in attempts:
            sql = (
                "SELECT course_id, course_name, kind, content_id, attachment_id, title, location, url, modified, "
                "snippet(docs, -1, char(1), char(2), ' ... ', 24), body "
                "FROM docs WHERE docs MATCH ?"
            )
            args: list[Any] = [match]
            if course_ids:
                sql += f" AND course_id IN ({','.join('?' * len(course_ids))})"
                args.extend(course_ids)
            if kinds:
                sql += f" AND kind IN ({','.join('?' * len(kinds))})"
                args.extend(kinds)
            sql += " ORDER BY bm25(docs, 0, 1.0, 0, 0, 0, 8.0, 2.0, 0, 0, 1.0) LIMIT ?"
            args.append(limit)
            try:
                rows = self.db.execute(sql, args).fetchall()
            except sqlite3.OperationalError as exc:
                log.info("FTS query %r failed: %s", match, exc)
                rows = []
            if rows:
                finder = _finder(terms)
                hits = []
                for r in rows:
                    offset, page = _locate(r[10], finder) if r[2] == "file" else (None, None)
                    hits.append(Hit(*r[:9], snippet=_clean_snippet(r[9]), offset=offset, page=page))
                return mode, hits
        return attempts[-1][0], []


def _clean_snippet(text: str) -> str:
    text = re.sub(r"\*\*|__", "", text)
    text = re.sub(r"\x01\s*\x02", "", text).replace("\x01", "**").replace("\x02", "**")
    text = re.sub(r"\*\*(\s*)\*\*", r"\1", text)  # merge neighbouring highlights
    return " ".join(text.split())


def _terms(query: str) -> list[str]:
    terms = []
    for phrase in re.findall(r'"([^"]+)"', query):
        words = re.findall(r"\w+", phrase)
        if words:
            terms.append('"' + " ".join(words) + '"')
    for word in re.findall(r"\w+\*?", re.sub(r'"[^"]*"', " ", query)):
        terms.append(f'"{word[:-1]}"*' if word.endswith("*") else f'"{word}"')
    return terms


def _finder(terms: list[str]) -> re.Pattern[str]:
    stems = []
    for t in terms:
        for w in re.findall(r"\w+", t):
            if w.lower() not in STOPWORDS:
                stems.append(re.escape(w[: max(4, len(w) - 2)]))
    return re.compile("|".join(stems) or r"(?!)", re.I)


def _locate(body: str, finder: re.Pattern[str]) -> tuple[int | None, str | None]:
    """Where in the file text the first match is, so read_file can jump there."""
    m = finder.search(body)
    if not m:
        return None, None
    head = body[: m.start()]
    marker = max(head.rfind("--- page "), head.rfind("--- slide "))
    page = None
    if marker >= 0:
        page = head[marker + 4 :].split(" ---", 1)[0]
    start = marker if marker >= 0 and m.start() - marker < 3000 else max(0, m.start() - 400)
    return start, page


# ----- crawling ------------------------------------------------------------------


@dataclass
class FileTarget:
    key: str
    version: str
    url: str
    title: str
    content_id: str
    attachment_id: str
    location: str


class Indexer:
    def __init__(self, bb: Blackboard, index: Index):
        self.bb = bb
        self.index = index
        self.jobs: dict[str, asyncio.Task] = {}
        self.progress: dict[str, dict[str, Any]] = {}

    def needs(self, course: Course, with_files: bool, max_age: float) -> bool:
        row = self.index.status().get(course.id)
        if not row:
            return True
        if with_files and not row["with_files"]:
            return True
        return time.time() - row["indexed_at"] > max_age

    def start(self, course: Course, with_files: bool) -> asyncio.Task:
        running = self.jobs.get(course.id)
        if running and not running.done():
            if not with_files or self.progress[course.id]["with_files"]:
                return running
            task = asyncio.create_task(self._after(running, course, with_files))
        else:
            task = asyncio.create_task(self._run(course, with_files))
        self.progress[course.id] = _new_progress(course, with_files)
        self.jobs[course.id] = task
        task.add_done_callback(self._finished)
        return task

    async def _after(self, previous: asyncio.Task, course: Course, with_files: bool) -> None:
        try:
            await previous
        except Exception:  # noqa: BLE001 - the earlier job's failure is reported on its own
            pass
        await self._run(course, with_files)

    def _finished(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            log.info("Index job failed: %s", task.exception())

    async def _run(self, course: Course, with_files: bool) -> None:
        prog = self.progress[course.id] = _new_progress(course, with_files)
        try:
            await self._crawl(course, with_files, prog)
        except Exception as exc:
            prog["failed"] = str(exc)
            raise
        finally:
            prog["finished"] = True

    async def _crawl(self, course: Course, with_files: bool, prog: dict[str, Any]) -> None:
        base = self.bb.site.base_url
        prog["phase"] = "listing content"
        items = await self.bb.tree(course.id, refresh=True)
        by_id, _ = build_index(items)
        docs = []
        for it in items:
            handler = it.get("contentHandler") or {}
            extra = []
            if handler.get("url"):
                extra.append(f"Link: {handler['url']}")
            if (handler.get("file") or {}).get("fileName"):
                extra.append(f"File: {handler['file']['fileName']}")
            body = "\n\n".join(p for p in (it.get("description"), html_to_markdown(it.get("body"), base), *extra) if p)
            docs.append(
                Doc("content", it["id"], it.get("title") or "untitled", breadcrumb(it, by_id),
                    self.bb.item_url(course, it), it.get("modified") or "", body)
            )  # fmt: skip
        prog["phase"] = "announcements"
        try:
            for a in await self.bb.announcements(course.id):
                docs.append(
                    Doc("announcement", a["id"], a.get("title") or "announcement", "Announcements", course.url,
                        a.get("created") or a.get("modified") or "", html_to_markdown(a.get("body"), base))
                )  # fmt: skip
        except AuthRequired:
            raise
        except BlackboardError as exc:
            prog["errors"].append(f"announcements: {exc}")
        self.index.replace(course, docs, ("content", "announcement"))

        if with_files:
            self.index.replace(course, [], ("file",))
            prog["phase"] = "listing attachments"
            targets = await self._file_targets(course, items, by_id, prog)
            prog["phase"], prog["total"] = "reading files", len(targets)
            gate = asyncio.Semaphore(4)

            async def one(t: FileTarget) -> None:
                async with gate:
                    try:
                        text = await self._file_text(t)
                    except AuthRequired:
                        raise
                    except BlackboardError as exc:
                        prog["errors"].append(f"{t.title}: {exc}")
                        text = None
                    if text:
                        self.index.add(course, Doc("file", t.content_id, t.title, t.location, t.url, t.version,
                                                   text, t.attachment_id))  # fmt: skip
                    prog["done"] += 1

            await asyncio.gather(*(one(t) for t in targets))
        self.index.mark(course, with_files)
        prog["phase"] = "done"

    async def _file_targets(self, course: Course, items: list[dict[str, Any]], by_id: dict, prog: dict) -> list[FileTarget]:
        hostname = self.bb.site.hostname
        targets: dict[str, FileTarget] = {}

        def where(it: dict[str, Any]) -> str:
            crumb = breadcrumb(it, by_id)
            return f"{crumb} > {it.get('title')}" if crumb else str(it.get("title"))

        async def list_atts(it: dict[str, Any]) -> None:
            try:
                atts = await self.bb.attachments(course.id, it["id"])
            except AuthRequired:
                raise
            except BlackboardError as exc:
                prog["errors"].append(f"attachments of {it.get('title')}: {exc}")
                return
            for att in atts:
                name = att.get("fileName") or "file"
                mime = att.get("mimeType") or ""
                if _skip(name, mime):
                    continue
                key = f"att:{course.id}:{it['id']}:{att['id']}"
                targets[key] = FileTarget(key, it.get("modified") or "", self.bb.attachment_url(course.id, it["id"], att["id"]),
                                          name, it["id"], att["id"], where(it))  # fmt: skip

        with_atts = [it for it in items if (it.get("contentHandler") or {}).get("id") in HAS_ATTACHMENTS]
        await asyncio.gather(*(list_atts(it) for it in with_atts))
        for it in items:
            for text, url in extract_links(it.get("body"), self.bb.site.base_url):
                if "/bbcswebdav/" in url and is_blackboard_file_url(url, hostname):
                    name = text if "." in text else url.rsplit("/", 1)[-1]
                    if _skip(name, "") or _skip(url.split("?")[0], ""):
                        continue
                    key = f"url:{url}"
                    targets.setdefault(key, FileTarget(key, it.get("modified") or "", url, name, it["id"], "", where(it)))
        return list(targets.values())

    async def _file_text(self, t: FileTarget) -> str:
        cached = self.index.file_text(t.key, t.version)
        if cached is not None:
            return cached
        dl = await self.bb.c.download(t.url, max_bytes=max_file_bytes(), fallback_name=t.title)
        try:
            text = await asyncio.to_thread(extract_text, dl.data, dl.filename or t.title, dl.content_type, self.bb.site.base_url)
            self.index.put_file_text(t.key, t.version, text)
        except UnsupportedFile as exc:
            self.index.put_file_text(t.key, t.version, "", str(exc))
            text = ""
        except Exception as exc:  # noqa: BLE001 - a corrupt file shouldn't stop the crawl
            raise BlackboardError(f"couldn't read file: {type(exc).__name__}: {exc}") from exc
        return text

    async def wait(self, tasks: list[asyncio.Task], seconds: float, report=None) -> bool:  # noqa: ANN001
        """Wait up to `seconds` for tasks; return True if all finished."""
        pending = {t for t in tasks if not t.done()}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while pending:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            _, pending = await asyncio.wait(pending, timeout=min(5.0, remaining))
            if report:
                await report()
        return True

    def describe(self, course_ids: list[str] | None = None) -> str:
        lines = []
        for cid, p in self.progress.items():
            if course_ids and cid not in course_ids:
                continue
            if p["failed"]:
                state = f"failed: {p['failed']}"
            elif p["finished"]:
                state = "done" + (f", read {p['done']} files" if p["with_files"] else "")
            elif p["phase"] == "reading files":
                state = f"reading files {p['done']}/{p['total']}"
            else:
                state = p["phase"] + "..."
            lines.append(f"- {p['course']}: {state}")
            for err in p["errors"][:5]:
                lines.append(f"    ! {err}")
            if len(p["errors"]) > 5:
                lines.append(f"    ! ...and {len(p['errors']) - 5} more problems")
        return "\n".join(lines)


def _new_progress(course: Course, with_files: bool) -> dict[str, Any]:
    return {
        "course": course.label, "with_files": with_files, "phase": "waiting",
        "done": 0, "total": 0, "errors": [], "finished": False, "failed": None,
    }  # fmt: skip


def _skip(name: str, mime: str) -> bool:
    ext = os.path.splitext(name.lower())[1]
    return ext in SKIP_EXTENSIONS or mime.startswith(("video/", "audio/", "image/"))
