"""Read-only helpers over Blackboard Learn's public REST API."""

from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .session import BlackboardClient, BlackboardError

API = "/learn/api/public"

HANDLER_LABELS = {
    "resource/x-bb-folder": "folder",
    "resource/x-bb-lesson": "learning module",
    "resource/x-bb-document": "document",
    "resource/x-bb-file": "file",
    "resource/x-bb-externallink": "link",
    "resource/x-bb-asmt-test-link": "assessment",
    "resource/x-bb-assignment": "assignment",
    "resource/x-bb-forumlink": "discussion",
    "resource/x-bb-blti-link": "LTI tool",
    "resource/x-bb-bltiplaceholder": "LTI tool",
    "resource/x-bb-toollink": "tool link",
    "resource/x-bb-courselink": "course link",
    "resource/x-bb-blankpage": "page",
    "resource/x-bb-syllabus": "syllabus",
    "resource/x-bb-asmt-survey-link": "survey",
    "resource/x-bb-video": "video",
    "resource/x-bb-audio": "audio",
    "resource/x-bb-image": "image",
}
HAS_ATTACHMENTS = {"resource/x-bb-file", "resource/x-bb-document", "resource/x-bb-assignment"}


def item_type(item: dict[str, Any]) -> str:
    handler = (item.get("contentHandler") or {}).get("id") or ""
    if handler in HANDLER_LABELS:
        return HANDLER_LABELS[handler]
    if not handler:
        return "folder" if item.get("hasChildren") else "item"
    return handler.removeprefix("resource/x-bb-").removeprefix("resource/").replace("-", " ")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def local_time(value: str | None, with_time: bool = True) -> str:
    dt = parse_time(value)
    if not dt:
        return "?"
    dt = dt.astimezone()
    return dt.strftime("%a %d %b %Y %H:%M" if with_time else "%d %b %Y")


@dataclass
class Course:
    id: str
    code: str
    name: str
    url: str
    current: bool
    available: bool
    organization: bool
    ultra: str | None
    term: str | None
    role: str | None
    last_accessed: str | None

    @property
    def label(self) -> str:
        return f"{self.name} ({self.code})" if self.code and self.code != self.name else self.name


class Blackboard:
    def __init__(self, client: BlackboardClient):
        self.c = client
        self.site = client.site
        self._me: dict[str, Any] | None = None
        self._me_gen = -1
        self._courses: tuple[float, list[Course]] | None = None
        self._terms: dict[str, dict[str, Any] | None] = {}
        self._trees: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._tree_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def forget_caches(self) -> None:
        self._me = None
        self._courses = None
        self._trees.clear()

    # ----- who am I ----------------------------------------------------------

    async def me(self) -> dict[str, Any]:
        if self._me is not None and self._me_gen == self.c.generation:
            return self._me
        try:
            me = await self.c.get_json(f"{API}/v1/users/me")
        except BlackboardError as exc:
            if exc.status != 404:
                raise
            me = await self.c.get_json("/learn/api/v1/users/me")  # older Learn releases
        self._me, self._me_gen = me, self.c.generation
        return me

    @staticmethod
    def display_name(user: dict[str, Any]) -> str:
        name = user.get("name") or {}
        full = " ".join(p for p in (name.get("given"), name.get("family")) if p)
        return f"{full} ({user.get('userName')})" if full else str(user.get("userName") or user.get("id"))

    # ----- courses -------------------------------------------------------------

    async def _term(self, term_id: str) -> dict[str, Any] | None:
        if term_id not in self._terms:
            try:
                self._terms[term_id] = await self.c.get_json(f"{API}/v1/terms/{term_id}")
            except BlackboardError:
                self._terms[term_id] = None
        return self._terms[term_id]

    async def courses(self, *, refresh: bool = False) -> list[Course]:
        if self._courses and not refresh and time.time() - self._courses[0] < 600:
            return self._courses[1]
        me = await self.me()
        memberships = await self.c.paginate(f"{API}/v1/users/{me['id']}/courses", {"expand": "course", "limit": 100})

        async def course_of(m: dict[str, Any]) -> dict[str, Any] | None:
            if m.get("course"):
                return m["course"]
            try:
                return await self.c.get_json(f"{API}/v3/courses/{m['courseId']}")
            except BlackboardError:
                return None

        course_objs = await asyncio.gather(*(course_of(m) for m in memberships))
        term_ids = {c.get("termId") for c in course_objs if c and c.get("termId")}
        await asyncio.gather(*(self._term(t) for t in term_ids))

        out = []
        now = datetime.now(timezone.utc)
        for m, c in zip(memberships, course_objs, strict=True):
            if not c:
                continue
            term = self._terms.get(c.get("termId") or "")
            available = (c.get("availability") or {}).get("available") not in ("No", "Disabled") and (
                (m.get("availability") or {}).get("available") != "No"
            )
            out.append(
                Course(
                    id=c["id"],
                    code=c.get("courseId") or c["id"],
                    name=c.get("name") or c.get("courseId") or c["id"],
                    url=self.site.url(c.get("externalAccessUrl") or f"/ultra/courses/{c['id']}/outline"),
                    current=available and _is_current(c, term, now),
                    available=available,
                    organization=bool(c.get("organization")),
                    ultra=c.get("ultraStatus"),
                    term=(term or {}).get("name"),
                    role=m.get("courseRoleId"),
                    last_accessed=m.get("lastAccessed"),
                )
            )
        out.sort(key=lambda x: (not x.current, x.organization, -(_ts(x.last_accessed)), x.name.lower()))
        self._courses = (time.time(), out)
        return out

    async def course(self, ref: str) -> Course:
        """Find a course by id (_123_1), code, or part of its name."""
        ref = ref.strip()
        needle = ref.lower()
        courses = await self.courses()
        for c in courses:
            if needle in (c.id.lower(), c.code.lower(), c.name.lower()):
                return c
        words = needle.split()
        matches = [c for c in courses if all(w in f"{c.code} {c.name}".lower() for w in words)]
        if len(matches) > 1:
            current = [c for c in matches if c.current]
            matches = current or matches
        if len(matches) == 1:
            return matches[0]
        if matches:
            listing = "\n".join(f"- {c.label} id={c.id}" for c in matches[:15])
            raise BlackboardError(f"'{ref}' matches several courses. Pass one of these ids:\n{listing}")
        if re.fullmatch(r"_\d+_\d+", ref):
            c = await self.c.get_json(f"{API}/v3/courses/{ref}")
            return Course(
                id=c["id"], code=c.get("courseId") or ref, name=c.get("name") or ref,
                url=self.site.url(c.get("externalAccessUrl") or f"/ultra/courses/{ref}/outline"),
                current=True, available=True, organization=bool(c.get("organization")),
                ultra=c.get("ultraStatus"), term=None, role=None, last_accessed=None,
            )  # fmt: skip
        raise BlackboardError(f"No course matches '{ref}'. Call list_courses (include_past=true shows old ones).")

    # ----- content --------------------------------------------------------------

    async def tree(self, course_id: str, *, refresh: bool = False) -> list[dict[str, Any]]:
        """Every content item the user can see, flattened. Cached for 5 minutes."""
        async with self._tree_locks[course_id]:
            cached = self._trees.get(course_id)
            if cached and not refresh and time.time() - cached[0] < 300:
                return cached[1]
            base = f"{API}/v1/courses/{course_id}/contents"
            try:
                items = await self.c.paginate(base, {"recursive": "true", "limit": 200})
            except BlackboardError as exc:
                if exc.status != 400:
                    raise
                items = await self._walk(course_id)
            self._trees[course_id] = (time.time(), items)
            return items

    async def _walk(self, course_id: str) -> list[dict[str, Any]]:
        """Fallback for Learn versions without ?recursive=true."""
        base = f"{API}/v1/courses/{course_id}/contents"
        items = await self.c.paginate(base, {"limit": 200})
        frontier = [i for i in items if i.get("hasChildren")]
        while frontier:

            async def kids(item: dict[str, Any]) -> list[dict[str, Any]]:
                try:
                    return await self.c.paginate(f"{base}/{item['id']}/children", {"limit": 200})
                except BlackboardError:
                    return []

            batches = await asyncio.gather(*(kids(i) for i in frontier))
            frontier = []
            for batch in batches:
                items.extend(batch)
                frontier.extend(i for i in batch if i.get("hasChildren"))
        return items

    async def item(self, course_id: str, content_id: str) -> dict[str, Any]:
        return await self.c.get_json(f"{API}/v1/courses/{course_id}/contents/{content_id}")

    async def attachments(self, course_id: str, content_id: str) -> list[dict[str, Any]]:
        return await self.c.paginate(f"{API}/v1/courses/{course_id}/contents/{content_id}/attachments")

    def attachment_url(self, course_id: str, content_id: str, attachment_id: str) -> str:
        return f"{API}/v1/courses/{course_id}/contents/{content_id}/attachments/{attachment_id}/download"

    def item_url(self, course: Course, item: dict[str, Any]) -> str:
        for link in item.get("links") or []:
            if link.get("rel") == "alternate" and link.get("href"):
                return self.site.url(link["href"])
        return course.url

    # ----- other things -----------------------------------------------------------

    async def announcements(self, course_id: str) -> list[dict[str, Any]]:
        items = await self.c.paginate(f"{API}/v1/courses/{course_id}/announcements", {"limit": 100})
        items = [a for a in items if not a.get("draft")]
        items.sort(key=lambda a: _ts(a.get("created") or a.get("modified")), reverse=True)
        return items

    async def calendar(self, since: datetime, until: datetime, course_id: str | None = None) -> list[dict[str, Any]]:
        """Calendar items; the API caps one request at 16 weeks so longer spans are split."""
        out: list[dict[str, Any]] = []
        start = since
        while start < until:
            end = min(until, start + timedelta(weeks=16) - timedelta(minutes=1))
            params = {"since": _iso(start), "until": _iso(end), "limit": 200}
            if course_id:
                params["courseId"] = course_id
            out.extend(await self.c.paginate(f"{API}/v1/calendars/items", params))
            start = end + timedelta(minutes=1)
        seen, unique = set(), []
        for item in out:
            key = (item.get("id"), item.get("start"))
            if key not in seen:
                seen.add(key)
                unique.append(item)
        unique.sort(key=lambda i: _ts(i.get("end") if i.get("type") == "GradebookColumn" else i.get("start")))
        return unique

    async def grade_columns(self, course_id: str) -> list[dict[str, Any]]:
        return await self.c.paginate(f"{API}/v2/courses/{course_id}/gradebook/columns", {"limit": 200})

    async def my_grades(self, course_id: str) -> list[dict[str, Any]]:
        me = await self.me()
        return await self.c.paginate(f"{API}/v2/courses/{course_id}/gradebook/users/{me['id']}", {"limit": 200})

    async def my_attempts(self, course_id: str, column_id: str) -> list[dict[str, Any]]:
        """The user's own attempts (and their group's) on one gradebook column, as a student sees them."""
        return await self.c.paginate(f"{API}/v2/courses/{course_id}/gradebook/columns/{column_id}/attempts", {"limit": 200})


def build_index(items: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str | None, list[dict[str, Any]]]]:
    """Return (by_id, children_by_parent). Top-level items sit under the key None."""
    by_id = {i["id"]: i for i in items}
    children: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for i in items:
        parent = i.get("parentId")
        children[parent if parent in by_id else None].append(i)
    for kids in children.values():
        kids.sort(key=lambda i: (i.get("position", 0), i.get("title") or ""))
    return by_id, children


def breadcrumb(item: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str:
    parts, seen = [], set()
    parent = item.get("parentId")
    while parent in by_id and parent not in seen:
        seen.add(parent)
        parts.append(by_id[parent].get("title") or "untitled")
        parent = by_id[parent].get("parentId")
    return " > ".join(reversed(parts))


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _ts(value: str | None) -> float:
    dt = parse_time(value)
    return dt.timestamp() if dt else 0.0


def _is_current(course: dict[str, Any], term: dict[str, Any] | None, now: datetime) -> bool:
    if course.get("closedComplete"):
        return False
    duration = (course.get("availability") or {}).get("duration") or {}
    if duration.get("type") == "DateRange":
        end = parse_time(duration.get("end"))
        if end and end < now:
            return False
    if term:
        t_av = term.get("availability") or {}
        if t_av.get("available") == "No":
            return False
        t_dur = t_av.get("duration") or {}
        if t_dur.get("type") == "DateRange":
            end = parse_time(t_dur.get("end"))
            if end and end < now:
                return False
    return True
