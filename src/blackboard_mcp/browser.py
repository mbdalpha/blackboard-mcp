"""Browser sign-in through Playwright.

University Blackboard sites sign in through SSO (Microsoft, Shibboleth, CAS...), so the
only portable way in is a real browser. We keep a dedicated browser profile per site.
If the user ticked "stay signed in" at their identity provider, an expired Blackboard
session can later be renewed headlessly without asking them again.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
from typing import Any
from urllib.parse import urlsplit

from .config import Site
from .session import ME_PATHS, LoginResult

log = logging.getLogger("blackboard_mcp")


class LoginError(Exception):
    pass


def _browser_options() -> list[tuple[str, dict[str, Any]]]:
    """Browsers to try, in order. Prefer one the user already has, so nothing big gets downloaded."""
    options: list[tuple[str, dict[str, Any]]] = []
    executables = (
        "google-chrome-stable", "google-chrome", "chromium", "chromium-browser",
        "brave", "brave-browser", "microsoft-edge",
    )
    paths = [os.environ.get("BLACKBOARD_BROWSER_PATH"), *(shutil.which(name) for name in executables)]
    seen = set()
    for path in filter(None, paths):
        resolved = os.path.normcase(os.path.realpath(path))
        if resolved not in seen:
            seen.add(resolved)
            options.append((path, {"executable_path": path}))
    channels = [os.environ.get("BLACKBOARD_BROWSER_CHANNEL"), "chrome", "msedge"]
    for channel in dict.fromkeys(c for c in channels if c):
        options.append((channel, {"channel": channel}))
    options.append(("Playwright's Chromium", {}))
    return options


async def _install_chromium() -> None:
    log.info("No Chrome or Edge found; downloading Playwright's Chromium (one time, a few hundred MB)...")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "playwright",
        "install",
        "chromium",
        stdout=asyncio.subprocess.PIPE,  # never let it write to stdout: that is the MCP channel
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        tail = out.decode(errors="replace")[-800:]
        raise LoginError(f"Couldn't install a browser for sign-in (`playwright install chromium` failed):\n{tail}")


async def _launch(p: Any, site: Site, *, headless: bool, allow_install: bool) -> Any:
    site.profile_dir.mkdir(parents=True, exist_ok=True)
    errors = []
    kwargs: dict[str, Any] = {"headless": headless, "args": ["--no-first-run", "--no-default-browser-check"]}
    if not headless:
        kwargs["no_viewport"] = True

    async def launch(label: str, choice: dict[str, Any]) -> Any:
        try:
            return await p.chromium.launch_persistent_context(str(site.profile_dir), **kwargs, **choice)
        except Exception as exc:  # noqa: BLE001 - Playwright raises plain Error for "not installed"
            errors.append(f"{label}: {str(exc).strip() or type(exc).__name__}")
            return None

    for label, choice in _browser_options():
        if (ctx := await launch(label, choice)) is not None:
            return ctx
    if allow_install:
        try:
            await _install_chromium()
        except (LoginError, OSError) as exc:
            errors.append(f"Chromium install: {exc}")
        else:
            if (ctx := await launch("Playwright's Chromium after install", {})) is not None:
                return ctx
    raise LoginError("No usable browser:\n" + "\n".join(errors))


async def _signed_in_user(ctx: Any, site: Site) -> dict[str, Any] | None:
    for path in ME_PATHS:
        try:
            r = await ctx.request.get(site.base_url + path, fail_on_status_code=False, max_redirects=0, timeout=15000)
        except Exception:  # noqa: BLE001
            return None
        if r.status == 200:
            try:
                return await r.json()
            except Exception:  # noqa: BLE001
                return None
        if r.status != 404:
            return None
    return None


class _SsoTracker:
    """Remember the last Blackboard URL before the browser left for the identity provider.

    Opening that URL again later restarts the same SSO flow, which is what a silent
    refresh needs. A login page with a "Sign in with X" button would otherwise stop it.
    """

    def __init__(self, site: Site):
        self.site = site
        self.last_on_site: str | None = None
        self.entry: str | None = None

    def on_request(self, request: Any) -> None:
        try:
            if not request.is_navigation_request():
                return
            host = (urlsplit(request.url).hostname or "").lower()
        except Exception:  # noqa: BLE001
            return
        if host == self.site.hostname:
            self.last_on_site = request.url if request.method == "GET" else None
        elif self.last_on_site and self.entry is None:
            self.entry = self.last_on_site


async def _collect(ctx: Any, site: Site, user: dict[str, Any], tracker: _SsoTracker | None) -> LoginResult:
    await asyncio.sleep(1.0)  # let Ultra finish setting its cookies
    cookies = await ctx.cookies(site.base_url)
    user_agent = None
    for page in ctx.pages:
        try:
            user_agent = await page.evaluate("navigator.userAgent")
            break
        except Exception:  # noqa: BLE001
            continue
    return LoginResult(cookies=cookies, user_agent=user_agent, sso_entry=tracker.entry if tracker else None, user=user)


async def interactive_login(site: Site, *, timeout: float = 600) -> LoginResult:
    """Open a visible browser at the site and wait until the user has signed in."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover
        raise LoginError("Playwright isn't installed, so browser sign-in is unavailable.") from exc

    async with async_playwright() as p:
        try:
            ctx = await _launch(p, site, headless=False, allow_install=True)
        except (LoginError, OSError) as exc:
            if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                hint = (
                    "No display detected. Sign in on a machine with a desktop, then run "
                    f"blackboard-mcp login --domain {site.host} --cookie and paste the cookie at the hidden prompt."
                )
            else:
                hint = "Set BLACKBOARD_BROWSER_PATH to the full path of a working browser executable."
            raise LoginError(f"Couldn't open a browser window. {exc}\n{hint}") from exc
        try:
            tracker = _SsoTracker(site)
            ctx.on("request", tracker.on_request)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            try:
                await page.goto(site.base_url + "/", wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:  # noqa: BLE001
                log.info("Initial navigation: %s", str(exc).splitlines()[0])
            try:
                await page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                user = await _signed_in_user(ctx, site)
                if user:
                    return await _collect(ctx, site, user, tracker)
                if not ctx.pages:
                    raise LoginError("The sign-in window was closed before sign-in finished.")
                if loop.time() > deadline:
                    raise LoginError(f"Gave up waiting for sign-in after {int(timeout)} seconds.")
                await asyncio.sleep(2)
        finally:
            try:
                await ctx.close()
            except Exception:  # noqa: BLE001
                pass


async def silent_refresh(site: Site, sso_entry: str | None, *, timeout: float = 40) -> LoginResult | None:
    """Renew the session in a hidden browser. Returns None if the user has to sign in again."""
    if not site.profile_dir.exists():
        return None
    try:
        from playwright.async_api import async_playwright
    except ImportError:  # pragma: no cover
        return None
    try:
        async with async_playwright() as p:
            ctx = await _launch(p, site, headless=True, allow_install=False)
            try:
                user = await _signed_in_user(ctx, site)
                if not user:
                    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    target = sso_entry if sso_entry and site.owns(sso_entry) else site.base_url + "/"
                    try:
                        await page.goto(target, wait_until="domcontentloaded", timeout=30000)
                    except Exception:  # noqa: BLE001
                        pass
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + timeout
                    while not user and loop.time() < deadline:
                        await asyncio.sleep(1.5)
                        user = await _signed_in_user(ctx, site)
                if not user:
                    log.info("Silent refresh didn't get a session; the user needs to sign in again.")
                    return None
                log.info("Renewed the Blackboard session in the background.")
                return await _collect(ctx, site, user, None)
            finally:
                await ctx.close()
    except Exception as exc:  # noqa: BLE001
        log.info("Silent refresh failed: %s", str(exc).strip() or type(exc).__name__)
        return None
