import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from blackboard_mcp.__main__ import main
from blackboard_mcp.browser import LoginError, _browser_options


def test_browser_options_prefer_path_and_skip_aliases(tmp_path, monkeypatch):
    override = tmp_path / "custom-chrome"
    override.touch()
    alias = tmp_path / "google-chrome"
    realpath = os.path.realpath
    monkeypatch.setattr("os.path.realpath", lambda path: realpath(override if path == str(alias) else path))
    names = (
        "google-chrome-stable", "google-chrome", "chromium", "chromium-browser",
        "brave", "brave-browser", "microsoft-edge",
    )
    found = {name: str(tmp_path / name) for name in names}
    looked_up = []

    def which(name):
        looked_up.append(name)
        return found[name]

    monkeypatch.setattr("shutil.which", which)
    monkeypatch.setenv("BLACKBOARD_BROWSER_PATH", str(override))
    monkeypatch.setenv("BLACKBOARD_BROWSER_CHANNEL", "chrome-beta")
    paths = [str(override), *(found[name] for name in names if name != alias.name)]
    assert _browser_options() == [
        *((path, {"executable_path": path}) for path in paths),
        ("chrome-beta", {"channel": "chrome-beta"}),
        ("chrome", {"channel": "chrome"}),
        ("msedge", {"channel": "msedge"}),
        ("Playwright's Chromium", {}),
    ]
    assert looked_up == list(names)


@pytest.mark.parametrize(
    ("display", "install_fails"),
    [("DISPLAY", True), ("WAYLAND_DISPLAY", False), (None, False)],
)
def test_cli_explains_browser_failures_and_suggests_next_step(
    tmp_path, monkeypatch, capsys, display, install_fails,
):
    attempts = []

    async def fail_launch(profile, **kwargs):
        label = kwargs.get("channel") or ("bundled Chromium" if len(attempts) == 1 else "installed Chromium")
        attempts.append(label)
        raise RuntimeError(f"{label} failed\n{label} startup diagnostic")

    async def install():
        if install_fails:
            raise LoginError("download failed")

    @asynccontextmanager
    async def playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=fail_launch))

    monkeypatch.setenv("BLACKBOARD_MCP_HOME", str(tmp_path))
    monkeypatch.setattr("blackboard_mcp.browser.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    if display:
        monkeypatch.setenv(display, "test-display")
    monkeypatch.setattr("blackboard_mcp.browser._browser_options", lambda: [("chrome", {"channel": "chrome"}), ("Chromium", {})])
    monkeypatch.setattr("blackboard_mcp.browser._install_chromium", install)
    monkeypatch.setattr("playwright.async_api.async_playwright", playwright)

    assert main(["login", "--domain", "example.blackboard.com"]) == 1
    error = capsys.readouterr().err
    assert "chrome: chrome failed\nchrome startup diagnostic" in error
    assert "Chromium: bundled Chromium failed" in error
    assert ("Chromium install: download failed" if install_fails else "installed Chromium failed") in error
    assert ("--cookie" in error) == (display is None)
    assert ("BLACKBOARD_BROWSER_PATH" in error) == (display is not None)
