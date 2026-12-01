# blackboard-mcp

An MCP server that lets AI agents (Claude Code, Claude Desktop, Cursor, Codex and so on) read and search your Blackboard Learn Ultra courses. You choose the Blackboard site, for example `tcd.blackboard.com`.

It signs in as you, through the same university login you use in the browser, and only reads. It never posts, submits or changes anything.

## What agents can do with it

| Tool | What it does |
| --- | --- |
| `login` | Opens a browser window so you can sign in (SSO and MFA work as normal) |
| `status` | Shows who is signed in and what the search index holds |
| `list_courses` | Your courses with ids, current ones first |
| `course_outline` | The content tree of a course: folders, modules, files, links, assignments |
| `read_content` | One item's text, due date, attached files and the links in its body |
| `read_file` | Text of a PDF (page by page), Word, PowerPoint (slide by slide, with speaker notes), Excel, HTML or code file |
| `save_file` | Saves the original course file locally and returns its path. Keeps existing files |
| `search` | Keyword search across course content and announcements. With `include_files=true` it also searches inside the files |
| `sync_index` | Rebuilds the search index now, file text included |
| `announcements` | Recent announcements across your courses |
| `upcoming` | Due dates and calendar events |
| `grades` | Your own grades and feedback in a course |
| `api_get` | Raw read-only GET against the Blackboard REST API, for anything else |

Course arguments take a course id (`_12345_1`), a course code, or part of the name, so an agent can say `course="software eng"`.

## Setup

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). The first run installs everything else into the project folder.

Put this folder somewhere permanent, then sign in once:

```sh
uv run --directory /path/to/blackboard-mcp blackboard-mcp login --domain tcd.blackboard.com
```

A browser window opens at your Blackboard site. Sign in as usual and it closes by itself. If you tick "stay signed in" at your university's login page, the server can renew an expired Blackboard session later without asking you again.

Login tries `BLACKBOARD_BROWSER_PATH` first, then looks for Chrome, Chromium, Brave and Edge on `PATH`. It then tries Playwright's browser channels and downloads Playwright's Chromium as a last resort. On NixOS, use a browser installed by Nix, such as `google-chrome-stable`. If detection fails, set `BLACKBOARD_BROWSER_PATH` to the full executable path.

You can skip this step. If an agent hits a tool while you're signed out, it gets told to call `login`, which opens the same window.

### Claude Code

```sh
claude mcp add --scope user blackboard -- uv run --directory /path/to/blackboard-mcp blackboard-mcp --domain tcd.blackboard.com
```

### Claude Desktop, Cursor and other JSON configs

Add this to `claude_desktop_config.json` (Claude Desktop) or `~/.cursor/mcp.json` (Cursor):

```json
{
  "mcpServers": {
    "blackboard": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/blackboard-mcp", "blackboard-mcp", "--domain", "tcd.blackboard.com"]
    }
  }
}
```

If the app can't find `uv`, put its full path in `command` (`which uv` on macOS and Linux, `where uv` on Windows).

### Codex

In `~/.codex/config.toml`:

```toml
[mcp_servers.blackboard]
command = "uv"
args = ["run", "--directory", "/path/to/blackboard-mcp", "blackboard-mcp", "--domain", "tcd.blackboard.com"]
```

### More than one Blackboard site

Add the server once per site with a different name and `--domain`. Each site keeps its own session and index.

## Signing in on a machine without a screen

The browser window needs a desktop. On a headless server or devbox, sign in to Blackboard in your normal browser on another computer and copy your cookies over:

1. Open your Blackboard site and sign in.
2. Open the developer tools (F12), go to the Network tab and reload the page.
3. Click the first request to your Blackboard site and find `Cookie` under Request Headers. Copy its whole value.
4. On the server, run this and paste the value at the hidden prompt:

```sh
uv run --directory /path/to/blackboard-mcp blackboard-mcp login --domain tcd.blackboard.com --cookie
```

A session made this way can't be renewed automatically. It lasts until Blackboard's idle timeout, often a few hours. Blackboard usually extends it while the server is in use. When it runs out, repeat the steps.

## Searching

Blackboard has no search API for students, so `search` builds a local index the first time you use it. It covers titles, page text and announcements in your current courses, and takes a few seconds per course. The index refreshes itself when it is older than 12 hours.

Searching inside files is opt-in, because the first run downloads every PDF, slide deck and document in the course. Ask the agent to search with `include_files=true`, or to run `sync_index`. Later runs only download files that changed. Long jobs keep going in the background, and the tool tells the agent to check back.

Search results say which call opens each hit. For files, that includes the page or slide and a character offset, so the agent can read the right part of a 200-page PDF.

## Commands

```sh
blackboard-mcp --domain SITE           # run the MCP server over stdio (what your agent app runs)
blackboard-mcp login --domain SITE     # sign in through a browser window
blackboard-mcp login --cookie          # sign in with copied cookies (see above)
blackboard-mcp status                  # who is signed in
blackboard-mcp logout [--all]          # forget the session; --all also deletes the index and downloads
```

`--domain` can be left out when you have only one saved site, or when `BLACKBOARD_DOMAIN` is set.

## Settings

All optional, set as environment variables in your MCP config.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BLACKBOARD_DOMAIN` | | The site, if you don't pass `--domain` |
| `BLACKBOARD_MCP_HOME` | `~/.blackboard-mcp` | Where sessions, the index and downloads live |
| `BLACKBOARD_DOWNLOAD_DIR` | `<home>/<site>/downloads` | Where `save_file` puts files |
| `BLACKBOARD_MAX_FILE_MB` | `50` | Files bigger than this aren't read (saving allows 4x) |
| `BLACKBOARD_INDEX_MAX_AGE_HOURS` | `12` | When `search` refreshes the index |
| `BLACKBOARD_AUTO_INDEX_COURSES` | `15` | How many current courses `search` covers when no course is given |
| `BLACKBOARD_CONCURRENCY` | `6` | Parallel requests to Blackboard |
| `BLACKBOARD_BROWSER_PATH` | | A specific browser for sign-in, such as Brave or a distro Chromium |
| `BLACKBOARD_BROWSER_CHANNEL` | | A Playwright channel to try after installed executables, such as `chrome-beta` |
| `BLACKBOARD_SILENT_REFRESH` | `1` | Set to `0` to never renew sessions in a hidden browser |

## How it works, and what to keep in mind

Blackboard's REST API accepts the same session cookies the Ultra web app uses. A signed-in student can read through it without an API key or admin approval, and it only returns what your account can already see. The same approach is used by [BlackboardSync](https://github.com/sanjacob/BlackboardSync), which lists Trinity College Dublin among its working sites.

- `~/.blackboard-mcp/<site>/session.json` holds your Blackboard cookies. Anyone with that file can act as you on Blackboard until the session ends, so the server creates it with owner-only permissions on POSIX. `logout` deletes it.
- Session cookies stay on the configured Blackboard origin. HTTPS download redirects to a CDN use a separate HTTP client.
- `<site>/browser-profile` is a separate browser profile used only for sign-in. It holds your university login cookie if you chose "stay signed in".
- Every request is a GET. There is no code path that writes to Blackboard.
- Your university's IT rules may say something about automated access. The server reads only what your account can see, but check if you're unsure.

## Limits

- Hidden or not-yet-released content, other students' data and instructor-only pages are out of reach, same as in the browser.
- Panopto, Turnitin, Gradescope and other tools embedded via LTI show up as links. Their content lives on other sites.
- Scanned PDFs without a text layer come back nearly empty. Pre-2007 `.doc` and `.ppt` files can't be read as text, but `save_file` still downloads the originals.

## Development

```sh
uv run pytest                    # runs the server over stdio against a fake Blackboard
BLACKBOARD_BROWSER_TESTS=1 xvfb-run -a uv run pytest tests/test_browser_login.py   # real Chromium through a fake SSO flow
```
