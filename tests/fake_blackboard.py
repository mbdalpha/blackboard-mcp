"""A small stand-in for Blackboard Learn's REST API, shaped like the real responses."""

from __future__ import annotations

import io
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

API = "/learn/api/public"
GOOD = {"tok-1", "tok-2"}
NOW = datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def make_pdf(pages: list[str]) -> bytes:
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {5 + 2 * i} 0 R >>".encode()
        )
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for n, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def make_docx(paragraphs: list[str]) -> bytes:
    import docx

    d = docx.Document()
    d.add_heading("Lab handout", level=1)
    for p in paragraphs:
        d.add_paragraph(p)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def make_pptx(slides: list[str]) -> bytes:
    from pptx import Presentation

    prs = Presentation()
    for text in slides:
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = text
        slide.notes_slide.notes_text_frame.text = "Remember to mention " + text.lower()
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


FILES = {
    "xid-400_1": ("Legacy.doc", "application/msword", b"legacy Office file"),
    "xid-100_1": ("Lecture 5 - Linear Algebra.pdf", "application/pdf",
                  make_pdf(["Week five covers matrices and determinants in detail.",
                            "Eigenvalues are the scalars lambda where A v equals lambda v."])),
    "xid-200_1": ("lab3.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                  make_docx(["Submit the lab through Gradescope.", "The quokka dataset is in the shared folder."])),
    "xid-300_1": ("Slides.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                  make_pptx(["Gradient descent", "Backpropagation"])),
}  # fmt: skip

COURSES = {
    "_1_1": {"id": "_1_1", "courseId": "CSU33012-A-SEM1-202627", "name": "Software Engineering", "termId": "_10_1",
             "ultraStatus": "Ultra", "availability": {"available": "Yes", "duration": {"type": "Term"}},
             "externalAccessUrl": "/ultra/courses/_1_1/outline"},
    "_2_1": {"id": "_2_1", "courseId": "MAU22101-202627", "name": "Group Theory", "termId": "_10_1",
             "ultraStatus": "Ultra", "availability": {"available": "Yes", "duration": {"type": "Continuous"}}},
    "_3_1": {"id": "_3_1", "courseId": "CSU11001-202324", "name": "Intro Programming", "termId": "_9_1",
             "ultraStatus": "Classic", "availability": {"available": "Yes", "duration": {"type": "Term"}}},
}  # fmt: skip
TERMS = {
    "_10_1": {"id": "_10_1", "name": "2026-27", "availability": {"available": "Yes", "duration": {
        "type": "DateRange", "start": iso(NOW - timedelta(days=60)), "end": iso(NOW + timedelta(days=200))}}},
    "_9_1": {"id": "_9_1", "name": "2023-24", "availability": {"available": "Yes", "duration": {
        "type": "DateRange", "start": iso(NOW - timedelta(days=1000)), "end": iso(NOW - timedelta(days=700))}}},
}  # fmt: skip


def content(id_, parent, title, handler, pos, body=None, **extra):
    item = {"id": id_, "parentId": parent, "title": title, "position": pos, "created": iso(NOW),
            "modified": "2026-11-01T10:00:00.000Z", "contentHandler": {"id": handler},
            "hasChildren": handler in ("resource/x-bb-folder", "resource/x-bb-lesson"),
            "links": [{"href": f"/ultra/courses/_1_1/outline/edit/document/{id_}", "rel": "alternate"}]}  # fmt: skip
    if body:
        item["body"] = body
    item.update(extra)
    return item


CONTENTS = {
    "_1_1": [
        content("_100_1", "_99_1", "Week 5", "resource/x-bb-folder", 0),
        content("_101_1", "_100_1", "Lecture 5 slides", "resource/x-bb-file", 0),
        content("_102_1", "_100_1", "Lab 3 instructions", "resource/x-bb-document", 1,
                body='<p>Read the <a href="@X@EmbeddedFile.requestUrlStub@X@bbcswebdav/pid-102-dt-content-rid-200_1/xid-200_1">lab3.docx</a> before Thursday.</p>'
                     '<p>Recording: <a href="https://tcd.cloud.panopto.eu/x">Panopto</a></p><img src="data:image/png;base64,AAAA">'),
        content("_103_1", "_100_1", "Project spec", "resource/x-bb-asmt-test-link", 2, hasGradebookColumns=True,
                body="<p>Build a <strong>GitHub</strong> metrics dashboard.</p>"),
        content("_104_1", "_99_1", "Week 6", "resource/x-bb-lesson", 1),
        content("_105_1", "_104_1", "Optimisation slides", "resource/x-bb-file", 0),
        content("_106_1", "_104_1", "Course website", "resource/x-bb-externallink", 1),
    ],
    "_2_1": [
        content("_200_1", "_98_1", "Notes", "resource/x-bb-folder", 0),
        content("_201_1", "_200_1", "Sylow theorems", "resource/x-bb-document", 0, body="<p>The Sylow theorems describe p-subgroups.</p>"),
    ],
}  # fmt: skip
CONTENTS["_1_1"][6]["contentHandler"]["url"] = "https://example.org/se"
ATTACHMENTS = {
    "_101_1": [{"id": "_501_1", "fileName": "Lecture 5 - Linear Algebra.pdf", "mimeType": "application/pdf", "xid": "xid-100_1"}],
    "_105_1": [{"id": "_502_1", "fileName": "Slides.pptx", "mimeType": FILES["xid-300_1"][1], "xid": "xid-300_1"}],
}  # fmt: skip


class Fake:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.issued_rotation = False
        self.good = set(GOOD)
        self.issue = "tok-1"  # what the SSO callback hands out

    def authed(self, request: Request) -> bool:
        return request.cookies.get("BbRouter") in self.good

    def sso(self, request: Request, path: str) -> Response | None:
        """Blackboard login page -> SAML start -> identity provider on another host -> callback."""
        port = request.url.port
        auto = '<script>setTimeout(() => document.getElementById("go").click(), 300)</script>'
        if path == "/":
            return RedirectResponse("/ultra/course" if self.authed(request) else "/webapps/login/", status_code=302)
        if path.startswith("/webapps/login"):
            return html('<a id="go" href="/auth-saml/saml/login?apId=_1_1">Sign in with Fake University</a>' + auto)
        if path == "/auth-saml/saml/login":
            return RedirectResponse(f"http://localhost:{port}/idp/login", status_code=302)
        if path == "/idp/login":
            if request.cookies.get("idp") == "remembered":
                return RedirectResponse(f"http://127.0.0.1:{port}/auth-saml/callback", status_code=302)
            return html('<form method="post" action="/idp/do-login"><button id="go">Sign in</button></form>' + auto)
        if path == "/idp/do-login":
            resp = RedirectResponse(f"http://127.0.0.1:{port}/auth-saml/callback", status_code=303)
            resp.set_cookie("idp", "remembered", max_age=30 * 86400)  # "stay signed in"
            return resp
        if path == "/auth-saml/callback":
            resp = RedirectResponse("/ultra/course", status_code=302)
            resp.set_cookie("BbRouter", self.issue, path="/", httponly=True)
            return resp
        if path.startswith("/ultra"):
            return html("Ultra home") if self.authed(request) else RedirectResponse("/", status_code=302)
        return None

    def page(self, request: Request, results: list, size: int = 2) -> JSONResponse:
        offset = int(request.query_params.get("offset", 0))
        chunk = results[offset : offset + size]
        body: dict = {"results": chunk}
        if offset + size < len(results):
            q = dict(request.query_params)
            q["offset"] = str(offset + size)
            body["paging"] = {"nextPage": request.url.path + "?" + "&".join(f"{k}={v}" for k, v in q.items())}
        return JSONResponse(body)

    async def dispatch(self, request: Request) -> Response:
        path = request.url.path
        self.calls.append(path + ("?" + str(request.url.query) if request.url.query else ""))
        if path.startswith("/bbcswebdav/"):
            if not self.authed(request):
                return RedirectResponse("/webapps/login/?action=relogin", status_code=302)
            name, mime, data = FILES[path.rsplit("/", 1)[-1]]
            return Response(data, media_type=mime, headers={"Content-Disposition": f'inline; filename="{name}"'})
        if (page := self.sso(request, path)) is not None:
            return page
        if not self.authed(request):
            return JSONResponse({"status": 401, "message": "API request is not authenticated."}, status_code=401)
        resp = self.route(request, path)
        if path.endswith("/users/me") and not self.issued_rotation:
            self.issued_rotation = True  # Blackboard slides the session by re-issuing BbRouter
            resp.set_cookie("BbRouter", "tok-2", path="/", httponly=True)
        return resp

    def route(self, request: Request, path: str) -> Response:
        p = path.removeprefix(API)
        parts = p.strip("/").split("/")
        if p == "/v1/users/me":
            return JSONResponse({"id": "_42_1", "userName": "student1", "name": {"given": "Sam", "family": "Student"}})
        if p == "/v1/users/_42_1/courses":
            ms = [{"id": f"m{i}", "userId": "_42_1", "courseId": cid, "courseRoleId": "Student",
                   "availability": {"available": "Yes"}, "lastAccessed": iso(NOW - timedelta(days=i)),
                   **({"course": c} if request.query_params.get("expand") == "course" and cid != "_2_1" else {})}
                  for i, (cid, c) in enumerate(COURSES.items())]  # fmt: skip
            return self.page(request, ms)
        if parts[:2] == ["v3", "courses"] and len(parts) == 3:
            return JSONResponse(COURSES[parts[2]])
        if parts[:2] == ["v1", "terms"]:
            return JSONResponse(TERMS[parts[2]])
        if parts[:2] == ["v1", "courses"] and len(parts) >= 4 and parts[3] == "contents":
            cid = parts[2]
            items = CONTENTS.get(cid, [])
            if len(parts) == 4:
                if cid == "_2_1" and request.query_params.get("recursive"):
                    return JSONResponse({"status": 400, "message": "recursive not supported"}, status_code=400)
                if request.query_params.get("recursive") == "true":
                    return self.page(request, items, size=4)
                top = {i["parentId"] for i in items} - {i["id"] for i in items}
                return self.page(request, [i for i in items if i["parentId"] in top])
            content_id = parts[4]
            if len(parts) == 5:
                found = [i for i in items if i["id"] == content_id]
                return JSONResponse(found[0]) if found else JSONResponse({"status": 404, "message": "nope"}, status_code=404)
            if parts[5] == "children":
                return self.page(request, [i for i in items if i["parentId"] == content_id])
            if parts[5] == "attachments" and len(parts) == 6:
                atts = [{k: v for k, v in a.items() if k != "xid"} for a in ATTACHMENTS.get(content_id, [])]
                return self.page(request, atts)
            if parts[5] == "attachments" and parts[-1] == "download":
                att = next(a for a in ATTACHMENTS[content_id] if a["id"] == parts[6])
                return RedirectResponse(f"/bbcswebdav/pid-{content_id}/{att['xid']}", status_code=302)
        if parts[:2] == ["v1", "courses"] and parts[-1] == "announcements":
            if int(request.query_params.get("limit", 0)) > 50:  # endpoints have different page-size caps
                return JSONResponse({"status": 400, "message": "Invalid limit"}, status_code=400)
            anns = [
                {"id": "_7_1", "title": "Exam venue moved", "body": "<p>The exam is now in the <b>Exam Hall</b>.</p>",
                 "created": iso(NOW - timedelta(days=2)), "modified": iso(NOW - timedelta(days=2))},
                {"id": "_8_1", "title": "Old news", "body": "<p>Welcome to the module.</p>",
                 "created": iso(NOW - timedelta(days=90))},
            ]  # fmt: skip
            return self.page(request, anns if parts[2] == "_1_1" else [])
        if p == "/v1/calendars/items":
            items = [
                {"id": "_c1", "type": "GradebookColumn", "calendarId": "_1_1", "calendarName": "SE",
                 "title": "Project spec", "start": iso(NOW + timedelta(days=3)), "end": iso(NOW + timedelta(days=3)),
                 "dynamicCalendarItemProps": {"eventType": "Assignment"}},
                {"id": "_c2", "type": "Course", "calendarId": "_2_1", "calendarName": "Group Theory",
                 "title": "Tutorial", "start": iso(NOW + timedelta(days=1)), "end": iso(NOW + timedelta(days=1, hours=1)),
                 "location": "LB01"},
            ]  # fmt: skip
            return self.page(request, items)
        if p == "/v2/courses/_1_1/gradebook/columns":
            cols = [
                {"id": "_g1", "name": "Project spec", "score": {"possible": 100}, "grading": {"due": iso(NOW + timedelta(days=3))}},
                {"id": "_g2", "name": "Lab 1", "score": {"possible": 20}},
            ]  # fmt: skip
            if request.query_params.get("contentId"):
                cols = cols[:1]
            return self.page(request, cols)
        if p == "/v2/courses/_1_1/gradebook/columns/_g1/attempts":
            return self.page(request, [{"id": "_a1", "status": "InProgress", "created": iso(NOW - timedelta(days=1))}])
        if p == "/v2/courses/_1_1/gradebook/users/_42_1":
            return self.page(request, [{"columnId": "_g2", "score": 18, "text": "18", "status": "Graded",
                                        "feedback": "<p>Nice work</p>"}])  # fmt: skip
        return JSONResponse({"status": 404, "message": f"no route {path}"}, status_code=404)


def html(body: str) -> Response:
    return Response(f"<html><body>{body}</body></html>", media_type="text/html")


def start() -> tuple[str, Fake, uvicorn.Server]:
    fake = Fake()
    app = Starlette(routes=[Route("/{path:path}", fake.dispatch, methods=["GET", "POST"])])
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    return f"http://127.0.0.1:{port}", fake, server
