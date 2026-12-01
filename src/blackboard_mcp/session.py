"""HTTP access to Blackboard using the cookies of a signed-in browser session.

Blackboard's REST API accepts the same session cookies the Ultra web app uses, so a
student can use it without an API key. Only GET requests are made.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .config import Site

log = logging.getLogger("blackboard_mcp")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ME_PATHS = ("/learn/api/public/v1/users/me", "/learn/api/v1/users/me")
_LOGIN_URL_RE = re.compile(r"/webapps/login|/ultra/login|/auth-saml|/auth-oidc|/saml|/sso|/cas/|login\.", re.I)


class BlackboardError(ToolError):
    """An error the agent should see verbatim."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class AuthRequired(BlackboardError):
    pass


def login_hint(site: Site, window_open: bool = False) -> str:
    if window_open:
        return (
            f"A Blackboard sign-in window is open on the user's screen ({site.base_url}). Ask the user to finish "
            "signing in there, then try again. Calling `login` waits for it."
        )
    return (
        f"Not signed in to {site.base_url}, or the session expired. Call the `login` tool. It opens a "
        "browser window where the user signs in with their normal university login. From a terminal "
        f"the user can run instead: blackboard-mcp login --domain {site.host}"
    )


@dataclass
class LoginResult:
    cookies: list[dict[str, Any]]
    user_agent: str | None = None
    sso_entry: str | None = None
    user: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Download:
    data: bytes
    filename: str
    content_type: str
    final_url: str


class SessionStore:
    """session.json holds the cookies. It is a password-equivalent, so it is written 0600."""

    def __init__(self, site: Site):
        self.site = site
        self.path: Path = site.session_file

    def load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable %s: %s", self.path, exc)
            return {}

    def save(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fh = tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False)
        tmp = Path(fh.name)
        try:
            with fh:
                json.dump(state, fh, indent=1)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def cookies_from_header(header: str, site: Site) -> list[dict[str, Any]]:
    """Accept either a full Cookie header (`a=1; b=2`) or a bare BbRouter value."""
    header = header.strip()
    if header.lower().startswith("cookie:"):
        header = header[7:].strip()
    if "=" not in header.split(",")[0] and "expires:" in header:
        header = "BbRouter=" + header
    cookies = []
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            cookies.append({"name": name.strip(), "value": value.strip(), "domain": site.hostname, "path": "/"})
    if not any(c["name"] == "BbRouter" for c in cookies):
        raise ValueError("No BbRouter cookie found. Copy the whole Cookie header, or just the BbRouter value.")
    return cookies


def _site_cookies(records: list[dict[str, Any]], site: Site) -> list[dict[str, Any]]:
    """Keep only cookies that the browser would send to the Blackboard host."""
    keep = []
    for c in records:
        domain = (c.get("domain") or site.hostname).lstrip(".").lower()
        if site.hostname == domain or site.hostname.endswith("." + domain):
            keep.append(
                {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain") or site.hostname,
                    "path": c.get("path") or "/",
                    "expires": c.get("expires") if (c.get("expires") or -1) > 0 else None,
                }
            )
    return keep


def _jar(records: list[dict[str, Any]]) -> httpx.Cookies:
    jar = httpx.Cookies()
    now = time.time()
    for c in records:
        if c.get("expires") and c["expires"] < now:
            continue
        jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path") or "/")
    return jar


def _records(jar: httpx.Cookies) -> list[dict[str, Any]]:
    return [
        {"name": c.name, "value": c.value or "", "domain": c.domain, "path": c.path, "expires": c.expires}
        for c in jar.jar
    ]


def _filename_from_disposition(value: str) -> str | None:
    m = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", value, re.I)
    if m:
        return unquote(m.group(2).strip().strip('"'), encoding=m.group(1) or "utf-8", errors="replace")
    m = re.search(r'filename\s*=\s*"([^"]+)"', value, re.I) or re.search(r"filename\s*=\s*([^;]+)", value, re.I)
    return m.group(1).strip() if m else None


def _error_message(r: httpx.Response) -> str:
    try:
        body = r.json()
        if isinstance(body, dict) and body.get("message"):
            return str(body["message"])
    except ValueError:
        pass
    return r.reason_phrase or ""


class BlackboardClient:
    def __init__(self, site: Site, *, transport: httpx.AsyncBaseTransport | None = None):
        self.site = site
        self.store = SessionStore(site)
        self.state: dict[str, Any] = self.store.load()
        self._transport = transport
        self._client = httpx.AsyncClient(
            base_url=site.base_url,
            cookies=_jar(self.state.get("cookies", [])),
            headers={
                "User-Agent": self.state.get("user_agent") or DEFAULT_UA,
                "Accept": "application/json, */*;q=0.5",
            },
            timeout=httpx.Timeout(45.0, connect=15.0),
            follow_redirects=False,
            transport=transport,
        )
        self._sem = asyncio.Semaphore(int(os.environ.get("BLACKBOARD_CONCURRENCY", "6")))
        self._refresh_lock = asyncio.Lock()
        self._generation = 0
        self._cookie_sig = self._signature()
        self.login_task: asyncio.Task | None = None  # set while a sign-in window is open

    # ----- session state -------------------------------------------------

    @property
    def generation(self) -> int:
        """Bumped whenever the cookies are replaced by a new sign-in."""
        return self._generation

    @property
    def login_open(self) -> bool:
        return self.login_task is not None and not self.login_task.done()

    @property
    def has_session(self) -> bool:
        return bool(self.state.get("cookies"))

    def _signature(self) -> tuple:
        return tuple(sorted((c.name, c.value, c.domain, c.path) for c in self._client.cookies.jar))

    def _persist_cookies(self) -> None:
        """Blackboard re-issues BbRouter as the session slides forward. Save the new value."""
        sig = self._signature()
        if sig == self._cookie_sig:
            return
        self._cookie_sig = sig
        self.state["cookies"] = _records(self._client.cookies)
        self.state["updated_at"] = time.time()
        try:
            self.store.save(self.state)
        except OSError as exc:
            log.warning("Could not save session: %s", exc)

    def apply_login(self, result: LoginResult) -> None:
        cookies = _site_cookies(result.cookies, self.site)
        if not cookies:
            raise BlackboardError("Sign-in finished but no Blackboard cookies were captured.")
        self.state.update(
            base_url=self.site.base_url,
            cookies=cookies,
            updated_at=time.time(),
        )
        if result.user_agent and "headless" not in result.user_agent.lower():
            self.state["user_agent"] = result.user_agent
            self._client.headers["User-Agent"] = result.user_agent
        if result.sso_entry:
            self.state["sso_entry"] = result.sso_entry
        if result.user:
            self.state["user"] = {k: result.user.get(k) for k in ("id", "userName", "name")}
        self.store.save(self.state)
        self._client.cookies = _jar(cookies)
        self._cookie_sig = self._signature()
        self._generation += 1

    def forget(self) -> None:
        self.state = {}
        self.store.clear()
        self._client.cookies = httpx.Cookies()
        self._generation += 1

    async def probe(self) -> dict[str, Any] | None:
        for path in ME_PATHS:
            try:
                r = await self._client.get(path)
            except httpx.HTTPError:
                return None
            if r.status_code == 200:
                self._persist_cookies()
                return r.json()
            if r.status_code != 404:
                return None
        return None

    async def _recover(self, generation: int) -> bool:
        """Try to get a working session back without bothering the user."""
        async with self._refresh_lock:
            if generation != self._generation:
                return True  # another request already refreshed it
            # The user may have run `blackboard-mcp login` in a terminal since we loaded.
            disk = self.store.load()
            if disk.get("cookies") and disk.get("updated_at", 0) > self.state.get("updated_at", 0):
                self.state = disk
                self._client.cookies = _jar(disk["cookies"])
                self._cookie_sig = self._signature()
                if await self.probe():
                    self._generation += 1
                    return True
            if self.login_task is not None and not self.login_task.done():
                return False  # the browser profile is in use by the sign-in window
            if os.environ.get("BLACKBOARD_SILENT_REFRESH", "1") == "0":
                return False
            from .browser import silent_refresh

            result = await silent_refresh(self.site, self.state.get("sso_entry"))
            if result is None:
                return False
            self.apply_login(result)
            return True

    # ----- requests --------------------------------------------------------

    @staticmethod
    def _looks_like_login(r: httpx.Response) -> bool:
        if r.status_code == 401:
            return True
        if r.is_redirect:
            return True  # the JSON API never redirects a signed-in user
        ctype = r.headers.get("content-type", "")
        return "text/html" in ctype and bool(_LOGIN_URL_RE.search(str(r.url)))

    def _same_origin(self, url: httpx.URL) -> bool:
        origin = self._client.base_url
        return (url.scheme, url.host, url.port) == (origin.scheme, origin.host, origin.port)

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not self.has_session:
            raise AuthRequired(login_hint(self.site, self.login_open))
        url = self._client.base_url.join(path)
        if not self._same_origin(url):
            raise BlackboardError("The API request must stay on the configured Blackboard origin.")
        recovered = False
        for attempt in range(4):
            generation = self._generation
            async with self._sem:
                try:
                    r = await self._client.get(url, params=params)
                except httpx.TimeoutException:
                    raise BlackboardError(f"Blackboard took too long to answer GET {path}. Try again.") from None
                except httpx.HTTPError as exc:
                    raise BlackboardError(f"Network error talking to {self.site.base_url}: {exc}") from None
            self._persist_cookies()
            if self._looks_like_login(r):
                if not recovered and await self._recover(generation):
                    recovered = True
                    continue
                raise AuthRequired(login_hint(self.site, self.login_open))
            if r.status_code in (429, 502, 503, 504) and attempt < 3:
                await asyncio.sleep(min(float(r.headers.get("retry-after", 2 * (attempt + 1))), 15))
                continue
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    raise BlackboardError(f"Blackboard sent something other than JSON for {path}.") from None
            raise self._http_error(r, path)
        raise BlackboardError(f"Blackboard kept failing for {path}.")

    def _http_error(self, r: httpx.Response, path: str) -> BlackboardError:
        msg = _error_message(r)
        if r.status_code == 403:
            text = (
                f"Blackboard denied access (403) to {path}: {msg}. Students can't read everything through "
                "the API, for example hidden items or instructor-only data."
            )
        elif r.status_code == 404:
            text = f"Not found (404): {path}: {msg}"
        else:
            text = f"Blackboard returned HTTP {r.status_code} for {path}: {msg}"
        return BlackboardError(text, r.status_code)

    async def paginate(self, path: str, params: dict[str, Any] | None = None, *, max_items: int = 5000) -> list[Any]:
        results: list[Any] = []
        next_path: str | None = path
        next_params = dict(params or {})
        while next_path and len(results) < max_items:
            try:
                page = await self.get_json(next_path, next_params or None)
            except BlackboardError as exc:
                # Endpoints differ in their maximum page size; fall back to the server default.
                if exc.status != 400 or "limit" not in next_params:
                    raise
                next_params = {k: v for k, v in next_params.items() if k != "limit"}
                page = await self.get_json(next_path, next_params or None)
            results.extend(page.get("results", []))
            next_path = (page.get("paging") or {}).get("nextPage")
            next_params = {}  # nextPage already carries the query string
        return results

    @asynccontextmanager
    async def _download_response(self, url: httpx.URL) -> AsyncIterator[httpx.Response]:
        async with AsyncExitStack() as stack:
            external = None
            for _ in range(self._client.max_redirects + 1):
                if self._same_origin(url):
                    client = self._client
                else:
                    if url.scheme != "https":
                        raise BlackboardError("Blackboard redirected a download to an insecure URL.")
                    if external is None:
                        external = await stack.enter_async_context(
                            httpx.AsyncClient(timeout=self._client.timeout, transport=self._transport)
                        )
                    client = external
                async with client.stream("GET", url) as response:
                    if response.next_request is None:
                        yield response
                        return
                    url = response.next_request.url
        raise BlackboardError("Blackboard returned too many download redirects.")

    async def download(self, url: str, *, max_bytes: int, fallback_name: str = "file") -> Download:
        """Fetch a file. Cookies go only to the Blackboard host; redirects to a CDN get none."""
        if not self.has_session:
            raise AuthRequired(login_hint(self.site, self.login_open))
        target = self._client.base_url.join(url)
        if not self._same_origin(target):
            raise BlackboardError(
                f"{url} is not on {self.site.hostname}. Only Blackboard files can be fetched here; "
                "open other links with your normal web tools."
            )
        recovered = False
        while True:
            generation = self._generation
            async with self._sem:
                try:
                    async with self._download_response(target) as r:
                        if self._looks_like_login(r):
                            auth_failed = True
                        else:
                            auth_failed = False
                            if r.status_code != 200:
                                await r.aread()
                                raise self._http_error(r, url)
                            size = int(r.headers.get("content-length") or 0)
                            if size > max_bytes:
                                raise BlackboardError(_too_big(size, max_bytes))
                            chunks, total = [], 0
                            async for chunk in r.aiter_bytes():
                                total += len(chunk)
                                if total > max_bytes:
                                    raise BlackboardError(_too_big(total, max_bytes))
                                chunks.append(chunk)
                            name = _filename_from_disposition(r.headers.get("content-disposition", ""))
                            if not name:
                                tail = unquote(r.url.path.rstrip("/").rsplit("/", 1)[-1])
                                name = tail if "." in tail else fallback_name
                            result = Download(
                                data=b"".join(chunks),
                                filename=name,
                                content_type=r.headers.get("content-type", ""),
                                final_url=str(r.url),
                            )
                except httpx.TimeoutException:
                    raise BlackboardError(f"Download timed out: {url}") from None
                except httpx.HTTPError as exc:
                    raise BlackboardError(f"Network error downloading {url}: {exc}") from None
            self._persist_cookies()
            if not auth_failed:
                return result
            if recovered or not await self._recover(generation):
                raise AuthRequired(login_hint(self.site, self.login_open))
            recovered = True

    async def aclose(self) -> None:
        await self._client.aclose()


def _too_big(size: int, limit: int) -> str:
    return (
        f"File is {size / 1e6:.1f} MB, over the {limit / 1e6:.0f} MB limit. "
        "Set BLACKBOARD_MAX_FILE_MB higher if you really need it."
    )
