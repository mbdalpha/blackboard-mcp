"""Drives a real Chromium through the fake SSO flow. Needs a browser and a display (xvfb-run).

Run with: BLACKBOARD_BROWSER_TESTS=1 xvfb-run -a uv run pytest tests/test_browser_login.py -s
"""

from __future__ import annotations

import asyncio
import os

import pytest

from blackboard_mcp.browser import interactive_login
from blackboard_mcp.config import parse_site
from blackboard_mcp.session import BlackboardClient
from fake_blackboard import start

pytestmark = pytest.mark.skipif(not os.environ.get("BLACKBOARD_BROWSER_TESTS"), reason="needs a real browser")


def test_sign_in_then_silent_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("BLACKBOARD_MCP_HOME", str(tmp_path))
    base, fake, server = start()
    site = parse_site(base)

    async def run() -> None:
        result = await interactive_login(site, timeout=90)
        assert result.user and result.user["userName"] == "student1"
        assert any(c["name"] == "BbRouter" and c["value"] in ("tok-1", "tok-2") for c in result.cookies)
        assert result.sso_entry == f"{base}/auth-saml/saml/login?apId=_1_1", result.sso_entry
        assert result.user_agent and "Headless" not in result.user_agent

        client = BlackboardClient(site)
        client.apply_login(result)
        assert (await client.get_json("/learn/api/public/v1/users/me"))["id"] == "_42_1"

        # Blackboard session expires; the identity provider still remembers the user.
        fake.good, fake.issue = {"tok-3"}, "tok-3"
        me = await client.get_json("/learn/api/public/v1/users/me")  # 401 -> silent refresh -> retry
        assert me["userName"] == "student1"
        assert any(c["value"] == "tok-3" for c in client.state["cookies"])
        assert "tok-3" in (site.session_file.read_text())
        await client.aclose()

    try:
        asyncio.run(run())
    finally:
        server.should_exit = True
