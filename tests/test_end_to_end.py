"""Runs the real MCP server over stdio against the fake Blackboard and calls every tool."""

from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path

import anyio
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from blackboard_mcp.config import parse_site
from blackboard_mcp.server import build_server
from fake_blackboard import FILES, start


@pytest.fixture(scope="module")
def fake():
    base, fake, server = start()
    yield base, fake
    server.should_exit = True


def write_session(home: Path, base: str, token: str) -> Path:
    site_dir = home / base.split("://", 1)[1].replace(":", "_")
    site_dir.mkdir(parents=True)
    path = site_dir / "session.json"
    path.write_text(json.dumps({
        "base_url": base,
        "cookies": [{"name": "BbRouter", "value": token, "domain": "127.0.0.1", "path": "/"}],
        "updated_at": 1,
    }))  # fmt: skip
    return path


def params(home: Path, base: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "blackboard_mcp", "--domain", base],
        env={"BLACKBOARD_MCP_HOME": str(home), "BLACKBOARD_SILENT_REFRESH": "0", "PATH": os.environ["PATH"]},
    )


async def call(client: Client, name: str, **args) -> tuple[str, bool]:
    result = await client.call_tool(name, args)
    text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
    return text, bool(result.is_error)


def test_all_tools(fake, tmp_path):
    base, server = fake
    session_file = write_session(tmp_path, base, "tok-1")
    out: dict[str, str] = {}

    async def run() -> None:
        async with Client(params(tmp_path, base)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert {"login", "search", "read_file", "course_outline", "upcoming", "grades"} <= names

            async def ok(key: str, name: str, **args) -> str:
                text, err = await call(client, name, **args)
                assert not err, f"{name} failed: {text}"
                out[key] = text
                return text

            text = await ok("status", "status")
            assert "Sam Student (student1)" in text

            text = await ok("courses", "list_courses")
            assert "Software Engineering" in text and "Group Theory" in text
            assert "Intro Programming" not in text and "1 past or unavailable hidden" in text
            assert "Intro Programming" in await ok("courses_all", "list_courses", include_past=True)

            text = await ok("outline", "course_outline", course="software eng")
            assert "- [folder] Week 5 (id=_100_1)" in text
            assert "  - [file] Lecture 5 slides (id=_101_1)" in text
            assert "[learning module] Week 6" in text and "-> https://example.org/se" in text

            text = await ok("outline_walk", "course_outline", course="MAU22101")  # no ?recursive support
            assert "Sylow theorems" in text

            text = await ok("doc", "read_content", course="_1_1", content_id="_102_1")
            assert f"{base}/bbcswebdav/pid-102-dt-content-rid-200_1/xid-200_1" in text
            assert "Location: Week 5" in text and "data:image" not in text

            text = await ok("assignment", "read_content", course="_1_1", content_id="_103_1")
            assert "**GitHub**" in text and "out of 100" in text

            text = await ok("pdf", "read_file", course="software", content_id="_101_1")
            assert "--- page 2 ---" in text and "Eigenvalues are the scalars" in text

            text = await ok("docx_via_item", "read_file", course="_1_1", content_id="_102_1")
            assert "quokka" in text and "# Lab handout" in text

            text = await ok("pptx", "read_file", course="_1_1", content_id="_105_1")
            assert "--- slide 2 ---" in text and "Speaker notes" in text
            text = await ok("pptx_save", "save_file", course="_1_1", content_id="_105_1")
            saved = Path(text.removeprefix("Saved to: "))
            assert saved.read_bytes() == FILES["xid-300_1"][2]
            text = await ok("docx_save", "save_file", course="_1_1", content_id="_102_1")
            assert Path(text.removeprefix("Saved to: ")).read_bytes() == FILES["xid-200_1"][2]

            text, err = await call(client, "read_file", url="https://evil.example.com/x.pdf")
            assert err and "isn't on 127.0.0.1" in text

            text = await ok("search_nofiles", "search", query="eigenvalues")
            assert "No matches" in text and "include_files=true" in text

            text = await ok("search_files", "search", query="eigenvalues", include_files=True)
            assert "Lecture 5 - Linear Algebra.pdf" in text and "(match on page 2)" in text
            assert 'attachment_id="_501_1"' in text

            text = await ok("search_embedded", "search", query="quokka dataset")
            assert 'read_file(url="' in text

            text = await ok("search_ann", "search", query="exam hall")
            assert "[announcement] Exam venue moved" in text

            text = await ok("search_any", "search", query="sylow zebra")
            assert "matched any word" in text and "Sylow theorems" in text

            text = await ok("anns", "announcements")
            assert "Exam venue moved" in text and "Old news" not in text

            text = await ok("upcoming", "upcoming")
            assert "DUE" in text and "Project spec" in text and "@ LB01" in text

            text = await ok("grades", "grades", course="software")
            assert "Lab 1: 18/20" in text and "Feedback: Nice work" in text and "Project spec: no grade yet" in text
            assert "DRAFT IN PROGRESS, NOT SUBMITTED" in text and "Lab 1: 18/20\n" in text

            text = await ok("api", "api_get", path="/learn/api/public/v1/users/me")
            assert '"userName": "student1"' in text

            text, err = await call(client, "grades", course="zzz")
            assert err and "No course matches" in text

            text = await ok("sync", "sync_index", course="software")
            assert "up to date" in text and "read 3 files" in text

    anyio.run(run)
    saved_cookies = json.loads(session_file.read_text())["cookies"]
    routers = [c["value"] for c in saved_cookies if c["name"] == "BbRouter"]
    assert routers == ["tok-2"], f"rotated BbRouter cookie should replace the old one, got {routers}"
    if os.name == "posix":
        assert session_file.stat().st_mode & 0o777 == 0o600
    for key, text in out.items():
        print(f"\n===== {key} =====\n{text}")


def test_expired_session_tells_agent_to_login(fake, tmp_path):
    base, _ = fake
    write_session(tmp_path, base, "expired")

    async def run() -> None:
        async with Client(params(tmp_path, base)) as client:
            text, err = await call(client, "list_courses")
            assert err and "Call the `login` tool" in text
            text, err = await call(client, "status")
            assert not err and "Session expired" in text

    anyio.run(run)


def test_read_and_save_file_have_separate_permissions_and_limits(fake, tmp_path):
    base, _ = fake
    write_session(tmp_path, base, "tok-1")
    connection = params(tmp_path, base)
    downloads = tmp_path / "custom-downloads"
    connection.env.update(BLACKBOARD_DOWNLOAD_DIR=str(downloads), BLACKBOARD_MAX_FILE_MB="0.00001")

    async def run() -> None:
        async with Client(connection) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert tools["read_file"].annotations.read_only_hint is True
            assert set(tools["read_file"].input_schema["properties"]) == {
                "course", "content_id", "attachment_id", "url", "offset", "max_chars",
            }
            assert tools["save_file"].annotations.read_only_hint is False
            assert tools["save_file"].annotations.destructive_hint is False

            url = f"{base}/bbcswebdav/xid-400_1"
            text, err = await call(client, "read_file", url=url)
            assert err and "MB limit" in text
            text, err = await call(client, "save_file", url=f"{base}/bbcswebdav/xid-100_1")
            assert err and "MB limit" in text
            assert not downloads.exists()

            text, err = await call(client, "save_file", url=url)
            assert not err
            saved = downloads / "files" / "Legacy.doc"
            assert text == f"Saved to: {saved}"
            assert saved.read_bytes() == FILES["xid-400_1"][2]
            saved.write_bytes(b"keep this")
            text, err = await call(client, "save_file", url=url)
            assert err and "already exists" in text
            assert saved.read_bytes() == b"keep this"
            assert list(saved.parent.iterdir()) == [saved]

    anyio.run(run)

    connection.env["BLACKBOARD_MAX_FILE_MB"] = "1"

    async def read_legacy_file() -> None:
        async with Client(connection) as client:
            text, err = await call(client, "read_file", url=f"{base}/bbcswebdav/xid-400_1")
            assert err and "old Office format" in text and "Use save_file" in text

    anyio.run(read_legacy_file)


@pytest.mark.parametrize(
    ("link_errno", "winerror"),
    [(errno.EOPNOTSUPP, None), (errno.EINVAL, 1)],
    ids=["unsupported-operation", "windows-invalid-function"],
)
def test_save_file_when_hard_links_are_unavailable(fake, tmp_path, monkeypatch, link_errno, winerror):
    base, _ = fake
    write_session(tmp_path, base, "tok-1")
    monkeypatch.setenv("BLACKBOARD_MCP_HOME", str(tmp_path))
    downloads = tmp_path / "custom-downloads"
    monkeypatch.setenv("BLACKBOARD_DOWNLOAD_DIR", str(downloads))
    site = parse_site(base)

    def unsupported(*args):
        error = OSError(link_errno, "Hard links are unavailable")
        if winerror is not None:
            error.winerror = winerror
        raise error

    monkeypatch.setattr("blackboard_mcp.server.os.link", unsupported)

    async def run() -> None:
        async with Client(build_server(site)) as client:
            url = f"{base}/bbcswebdav/xid-400_1"
            saved = downloads / "files" / "Legacy.doc"
            text, err = await call(client, "save_file", url=url)
            assert not err and text == f"Saved to: {saved}"
            assert saved.read_bytes() == FILES["xid-400_1"][2]
            saved.write_bytes(b"keep this")
            text, err = await call(client, "save_file", url=url)
            assert err and "already exists" in text
            assert saved.read_bytes() == b"keep this"
            assert list(saved.parent.iterdir()) == [saved]

    anyio.run(run)


def test_api_get_validates_paths_before_sending_requests(fake, tmp_path):
    base, server = fake
    write_session(tmp_path, base, "tok-1")

    async def run() -> None:
        async with Client(params(tmp_path, base)) as client:
            start = len(server.calls)
            invalid_paths = {
                f"{base}/learn/api/public/v1/users/me",
                "//example.test/learn/api/public/v1/users/me",
                "/learn/api//users/me",
                "/learn/api/./users/me",
                "/learn/api/../../outside",
                "/learn/api/%2e%2e/outside",
                "/learn/api/%252e%252e/outside",
                "/learn/api/..;param/outside",
                r"/learn/api/\users/me",
                "/learn/api/%5cusers/me",
                "/learn/api/%2fusers/me",
                "/learn/api%2Fpublic/v1/users/me",
                "/learn/api/public/%zz",
                "/learn/api/public/v1/users/me?limit=1",
                "/learn/api/public/v1/users/me%3Flimit=1",
                "/learn/api/public/v1/users/me#fragment",
                "/learn/other/v1/users/me",
            }
            for path in sorted(invalid_paths):
                text, err = await call(client, "api_get", path=path)
                assert err, (path, text)
            assert server.calls[start:] == []

            text, err = await call(
                client, "api_get", path="/learn/api/public/v1/users/%6de", params={"limit": 1, "expand": True},
            )
            assert not err and '"userName": "student1"' in text
            assert server.calls[start:] == ["/learn/api/public/v1/users/me?limit=1&expand=true"]

    anyio.run(run)
