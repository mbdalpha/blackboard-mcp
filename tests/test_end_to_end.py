"""Runs the real MCP server over stdio against the fake Blackboard and calls every tool."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anyio
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from fake_blackboard import start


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

            text = await ok("pptx", "read_file", course="_1_1", content_id="_105_1", save_to_disk=True)
            assert "--- slide 2 ---" in text and "Speaker notes" in text
            saved = Path(text.split("Saved to: ", 1)[1].splitlines()[0])
            assert saved.read_bytes().startswith(b"PK")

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
    assert oct(session_file.stat().st_mode & 0o777) == "0o600"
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
