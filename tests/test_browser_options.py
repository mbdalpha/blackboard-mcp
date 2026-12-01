from blackboard_mcp.browser import _browser_options


def test_browser_options_prefer_path_and_skip_aliases(tmp_path, monkeypatch):
    override = tmp_path / "custom-chrome"
    override.touch()
    alias = tmp_path / "google-chrome"
    alias.symlink_to(override)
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
