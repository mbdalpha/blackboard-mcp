"""blackboard-mcp command line: run the MCP server, sign in, check status, sign out."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys

from .config import Site, resolve_site

USAGE_EXAMPLES = """examples:
  blackboard-mcp login --domain tcd.blackboard.com     sign in through a browser window
  blackboard-mcp --domain tcd.blackboard.com           run the MCP server (stdio)
  blackboard-mcp status                                 who is signed in
"""


def main(argv: list[str] | None = None) -> int:
    domain_help = "Your Blackboard site, e.g. tcd.blackboard.com (or set BLACKBOARD_DOMAIN)."
    parser = argparse.ArgumentParser(
        prog="blackboard-mcp",
        description="MCP server that lets AI agents read your Blackboard Learn (Ultra) courses.",
        epilog=USAGE_EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--domain", help=domain_help)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--domain", default=argparse.SUPPRESS, help=domain_help)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", parents=[common], help="Run the MCP server over stdio (the default).")
    p_login = sub.add_parser("login", parents=[common], help="Sign in and save the session.")
    p_login.add_argument(
        "--cookie",
        nargs="?",
        const="",
        metavar="VALUE",
        help="Skip the browser window and use cookies copied from a browser where you're signed in: the whole "
        "Cookie request header, or just the BbRouter cookie's value. Leave VALUE out to paste it at a hidden prompt.",
    )
    p_login.add_argument("--timeout", type=int, default=600, help="Seconds to wait for sign-in (default 600).")
    sub.add_parser("status", parents=[common], help="Show the saved session and who it belongs to.")
    p_logout = sub.add_parser("logout", parents=[common], help="Delete the saved session and browser profile.")
    p_logout.add_argument("--all", action="store_true", help="Also delete the search index and downloads.")
    args = parser.parse_args(argv)

    logging.basicConfig(
        stream=sys.stderr,  # stdout carries the MCP protocol
        level=os.environ.get("BLACKBOARD_LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("pypdf").setLevel(logging.ERROR)

    try:
        site = resolve_site(getattr(args, "domain", None))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    command = args.command or "serve"
    if command == "serve":
        from .server import build_server

        build_server(site).run("stdio")
        return 0
    if command == "login":
        return asyncio.run(_login(site, args.cookie, args.timeout))
    if command == "status":
        return asyncio.run(_status(site))
    if command == "logout":
        return _logout(site, args.all)
    parser.error(f"unknown command {command}")
    return 2


async def _login(site: Site, cookie: str | None, timeout: int) -> int:
    from .api import Blackboard
    from .browser import LoginError, interactive_login
    from .session import BlackboardClient, LoginResult, cookies_from_header

    client = BlackboardClient(site)
    try:
        if cookie is not None:
            if not cookie:
                import getpass

                cookie = getpass.getpass("Paste the Cookie header (or the BbRouter value), then press Enter: ")
            try:
                result = LoginResult(cookies=cookies_from_header(cookie, site))
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            client.apply_login(result)
            user = await client.probe()
            if not user:
                client.forget()
                print(f"Those cookies don't give a working session on {site.base_url}.", file=sys.stderr)
                return 1
        else:
            print(f"Opening a browser window at {site.base_url}. Sign in there; this finishes by itself.")
            try:
                result = await interactive_login(site, timeout=timeout)
            except LoginError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            client.apply_login(result)
            user = result.user or await client.probe() or {}
        print(f"Signed in to {site.base_url} as {Blackboard.display_name(user)}.")
        print(f"Session saved in {site.session_file}")
        return 0
    finally:
        await client.aclose()


async def _status(site: Site) -> int:
    from .api import Blackboard
    from .session import BlackboardClient

    client = BlackboardClient(site)
    try:
        print(f"Site: {site.base_url}")
        print(f"Data folder: {site.dir}")
        if not client.has_session:
            print(f"Not signed in. Run: blackboard-mcp login --domain {site.host}")
            return 1
        user = await client.probe()
        if not user:
            print(f"The saved session has expired. Run: blackboard-mcp login --domain {site.host}")
            return 1
        print(f"Signed in as {Blackboard.display_name(user)}")
        return 0
    finally:
        await client.aclose()


def _logout(site: Site, everything: bool) -> int:
    site.session_file.unlink(missing_ok=True)
    shutil.rmtree(site.profile_dir, ignore_errors=True)
    if everything:
        shutil.rmtree(site.dir, ignore_errors=True)
    print(f"Signed out of {site.base_url}" + (" and deleted the index and downloads." if everything else "."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
