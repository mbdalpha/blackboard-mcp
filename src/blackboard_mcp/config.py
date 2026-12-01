"""Where things live on disk, and how a domain string becomes a site."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

LOCAL_HOSTS = {"localhost", "127.0.0.1"}
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


def app_home() -> Path:
    custom = os.environ.get("BLACKBOARD_MCP_HOME")
    return Path(custom).expanduser() if custom else Path.home() / ".blackboard-mcp"


@dataclass(frozen=True)
class Site:
    base_url: str  # https://tcd.blackboard.com
    host: str  # tcd.blackboard.com, plus :port when one was given
    hostname: str  # tcd.blackboard.com

    @property
    def dir(self) -> Path:
        return app_home() / self.host.replace(":", "_")

    @property
    def session_file(self) -> Path:
        return self.dir / "session.json"

    @property
    def profile_dir(self) -> Path:
        return self.dir / "browser-profile"

    @property
    def index_file(self) -> Path:
        return self.dir / "index.sqlite"

    @property
    def downloads_dir(self) -> Path:
        custom = os.environ.get("BLACKBOARD_DOWNLOAD_DIR")
        return Path(custom).expanduser() if custom else self.dir / "downloads"

    def url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return self.base_url + ("" if path.startswith("/") else "/") + path

    def owns(self, url: str) -> bool:
        """True when a URL points at this Blackboard site (so it is safe to send cookies)."""
        parts = urlsplit(url)
        if not parts.scheme and not parts.netloc:
            return True  # relative path
        return (parts.hostname or "").lower() == self.hostname


def parse_site(value: str) -> Site:
    raw = value.strip().rstrip("/")
    if not raw:
        raise ValueError("The Blackboard domain is empty.")
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    hostname = (parts.hostname or "").lower()
    if not hostname or not _HOST_RE.fullmatch(hostname):
        raise ValueError(f"{value!r} doesn't look like a domain. Use something like tcd.blackboard.com")
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme in {value!r}")
    # Plain http is only allowed for local test servers.
    if scheme == "http" and hostname not in LOCAL_HOSTS:
        scheme = "https"
    host = hostname if parts.port is None else f"{hostname}:{parts.port}"
    return Site(base_url=f"{scheme}://{host}", host=host, hostname=hostname)


def resolve_site(domain: str | None) -> Site:
    """--domain wins, then BLACKBOARD_DOMAIN, then the only saved session if there is exactly one."""
    value = domain or os.environ.get("BLACKBOARD_DOMAIN") or os.environ.get("BLACKBOARD_URL")
    if value:
        return parse_site(value)
    home = app_home()
    saved = sorted(home.glob("*/session.json")) if home.exists() else []
    if len(saved) == 1:
        try:
            return parse_site(json.loads(saved[0].read_text())["base_url"])
        except (OSError, ValueError, KeyError):
            pass
    hint = "" if not saved else f" Saved sessions: {', '.join(p.parent.name for p in saved)}."
    raise ValueError(
        "No Blackboard domain given. Pass --domain (for example --domain tcd.blackboard.com) "
        "or set BLACKBOARD_DOMAIN." + hint
    )
