import os

import anyio
import httpx
import pytest

from blackboard_mcp.config import parse_site
from blackboard_mcp.session import BlackboardClient, BlackboardError, LoginResult


def test_download_redirects_keep_blackboard_cookies_on_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("BLACKBOARD_MCP_HOME", str(tmp_path))
    site = parse_site("learn.example.test")
    calls = []

    def respond(request):
        calls.append((request.url.host, "cookie" in request.headers))
        assert request.method == "GET"
        if request.url.host == site.hostname:
            return httpx.Response(302, headers={"Location": "https://files.example.test/document.txt"})
        return httpx.Response(
            200,
            content=b"course document",
            headers={"Set-Cookie": "synthetic=cdn; Domain=.example.test; Path=/"},
        )

    async def run():
        client = BlackboardClient(site, transport=httpx.MockTransport(respond))
        try:
            client.apply_login(LoginResult(cookies=[{
                "name": "synthetic", "value": "blackboard", "domain": ".example.test", "path": "/",
            }]))
            file = await client.download("/document.txt", max_bytes=1024)
            assert file.data == b"course document"
            assert client.state["cookies"][0]["value"] == "blackboard"
            with pytest.raises(BlackboardError, match="configured Blackboard origin"):
                await client.get_json("https://files.example.test/api")
            assert calls == [(site.hostname, True), ("files.example.test", False)]
            if os.name == "posix":
                assert site.session_file.stat().st_mode & 0o777 == 0o600
        finally:
            await client.aclose()

    anyio.run(run)
