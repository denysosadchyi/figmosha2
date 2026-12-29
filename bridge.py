#!/usr/bin/env python3
"""Figmosha 2.0 bridge: HTTP -> WS -> Figma plugin -> back.

HTTP API (clients like curl / figmosha CLI talk here):
    POST /exec     {"code": "...", "timeout": 60} -> {ok, result, value, logs, elapsed_ms}
    GET  /status                                  -> {plugin_connected, pending}

WebSocket (the Figma plugin connects here once it's opened in Figma Desktop):
    WS   /plugin

Run:
    python bridge.py                 # default 127.0.0.1:8787
    python bridge.py --port 9000
    python bridge.py --host 0.0.0.0  # expose on LAN (not recommended)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web, WSMsgType

import chat


PENDING: dict = {}        # rid -> {"future", "logs", "t0", "conn"}
PLUGINS: dict = {}        # conn_id -> {"ws", "fileKey", "name", "docSig"}
SLOT_PROBE_TIMEOUT = 1.0  # how long an incumbent connection has to answer a ping
LOCKS: dict = {}          # conn_id -> asyncio.Lock — one exec at a time per file
ABANDONED: dict = {}      # rid -> {"conn", "t0", "timeout"} — timed out, may still be running
QUEUE: dict = {}          # conn_id -> {"waiting": [{agent, since}], "running": {agent, since} | None}

# Host: values accepted in the Host header. Populated in main() from the bind
# address. Empty set means "don't check" — chosen when the user binds a
# non-loopback address on purpose (--host 0.0.0.0).
ALLOWED_HOSTS: set = set()

# ─── version checks ───────────────────────────────────────────────────────
# A running plugin keeps the code it started with, and a running bridge keeps
# the bridge.py it started with. After a `git pull` both can be stale without
# any sign of it, so compare what is running against what is on disk.

HERE = Path(__file__).resolve().parent
PLUGIN_CODE = HERE / "plugin" / "code.js"
_VERSION_RE = re.compile(r'PLUGIN_VERSION\s*=\s*"([^"]+)"')


def _file_digest(path: Path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


BRIDGE_DIGEST = _file_digest(Path(__file__).resolve())


def expected_plugin_version():
    """PLUGIN_VERSION as written in plugin/code.js right now, or None."""
    try:
        m = _VERSION_RE.search(PLUGIN_CODE.read_text(encoding="utf-8"))
    except OSError:
        return None
    return m.group(1) if m else None


def plugin_outdated(info) -> bool:
    """True when this connection runs older plugin code than plugin/code.js.

    A plugin from before version reporting sends nothing — that is outdated too.
    """
    expected = expected_plugin_version()
    return expected is not None and info.get("pluginVersion") != expected


def bridge_outdated() -> bool:
    """True when bridge.py on disk differs from the one this process loaded."""
    return _file_digest(Path(__file__).resolve()) != BRIDGE_DIGEST


# ─── update check against GitHub releases ─────────────────────────────────
# The checks above catch code that is older than this checkout. This one asks
# whether a newer Figmosha has been RELEASED — a `vX.Y.Z` tag on GitHub — so
# the plugin bar can offer an Update button. Releases, not commits: a README
# typo pushed to master is not a new version. It never blocks anything and
# stays silent on any failure. Set FIGMOSHA_NO_UPDATE_CHECK=1 to turn it off.
# FIGMOSHA_FAKE_LATEST=9.9.9 pretends that version is released, without asking
# GitHub: a live test of the bar and the chat card.
#
# Releasing (see AGENTS.md → Releasing): bump VERSION here, move CHANGELOG's
# "Unreleased" under the new version, tag vX.Y.Z and push the tag.

VERSION = "2.13.0"
REPO = "denysosadchyi/figmosha2"
UPDATE_EVERY = 6 * 60 * 60   # seconds between checks
UPDATE_MIN_GAP = 10 * 60     # seconds: a plugin start checks again only after this long
UPDATE_FIRST_DELAY = 5       # seconds: let the plugins reconnect first
UPDATE: dict | None = None   # {"latest", "current", "url"} once a newer release exists
_UPDATE_WAKE: asyncio.Event | None = None   # set -> the update loop checks now
_UPDATE_CHECKED = 0.0        # time.monotonic() of the last check
_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def parse_version(tag):
    """'v2.3.0' / '2.3.0' -> (2, 3, 0); anything else (pre-releases too) -> None."""
    m = _SEMVER.match(str(tag).strip())
    return tuple(int(x) for x in m.groups()) if m else None


def newest_release(tags):
    """The highest x.y.z among GitHub tag names, as its string, or None."""
    versions = [(v, t) for t in tags if (v := parse_version(t))]
    return max(versions)[1].lstrip("v") if versions else None


def release_url(version):
    return f"https://github.com/{REPO}/releases/tag/v{version}"


# One line per release for the banners in the chat, in the designer's words and
# in each interface language: {"2.11.0": {"uk": "...", "en": "..."}}.
NEWS_FILE = HERE / "NEWS.json"
NEWS_MAX = 160               # characters: the banner is small


def news_line(raw, version):
    """{"uk", "en"} for `version` from the text of NEWS.json, or None."""
    try:
        entry = json.loads(raw)[version]
        line = {k: v.strip()[:NEWS_MAX] for k, v in entry.items()
                if k in ("uk", "en") and isinstance(v, str) and v.strip()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return line or None


def own_news():
    """The news line of the version that runs now."""
    try:
        return news_line(NEWS_FILE.read_text(encoding="utf-8"), VERSION)
    except (OSError, UnicodeDecodeError):
        return None


async def fetch_news(version):
    """The news line of a release that is not installed here, or None."""
    url = f"https://raw.githubusercontent.com/{REPO}/v{version}/NEWS.json"
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers={"User-Agent": "figmosha-bridge"}) as r:
                return news_line(await r.text(), version) if r.status == 200 else None
    except Exception:
        return None


async def check_for_update():
    """The newest released version on GitHub, or None if it can't be told."""
    url = f"https://api.github.com/repos/{REPO}/tags?per_page=100"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "figmosha-bridge"}
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as r:
                if r.status != 200:
                    return None
                return newest_release(t.get("name") for t in await r.json())
    except Exception:
        return None


async def set_update(latest, news=None):
    """Record the newest release and tell every plugin when it changes."""
    global UPDATE
    newer = latest and parse_version(latest) and parse_version(latest) > parse_version(VERSION)
    new = ({"latest": latest, "current": VERSION, "url": release_url(latest)}
           if newer else None)
    if new and not news and UPDATE and UPDATE["latest"] == latest:
        news = UPDATE.get("news")   # this check could not read it, an earlier one did
    if new and news:
        new["news"] = news
    if new == UPDATE:
        return
    UPDATE = new
    if new:
        print(f"[update] Figmosha {latest} is released (this is {VERSION}) — "
              f"git pull, restart the bridge, re-run the plugin")
    for _, info in _live_plugins():
        # latest None withdraws an offer the plugin already shows.
        await _send_update(info["ws"], clear=True)


async def _send_update(ws, clear=False):
    if not UPDATE and not clear:
        return
    body = {"type": "update", **UPDATE} if UPDATE else {"type": "update", "latest": None}
    try:
        await ws.send_str(json.dumps(body))
    except Exception:
        pass


# ─── auto update ──────────────────────────────────────────────────────────
# Designers never type git. An agent installed Figmosha with `git clone`, so a
# newer release installs itself: fetch the release tag, fast-forward master,
# wait until nothing runs, restart the bridge in place. The plugins get no
# offer then; when plugin files changed, the existing outdated card asks for
# one re-run of the plugin. A developer working copy (tracked edits, or a
# branch other than master) is never touched and keeps the old offer.
# FIGMOSHA_NO_AUTO_UPDATE=1 turns installing off; FIGMOSHA_FAKE_LATEST never
# installs.

AUTO_UPDATE_DIR = HERE
AUTO_RESTART_POLL = 2        # seconds between idle checks before the restart
AUTO_UPDATE: dict | None = None   # {"version", "state": installing|installed|failed}
_WINDOWS = os.name == "nt"


def _git(*args):
    """Run git in AUTO_UPDATE_DIR -> (returncode, output). Never raises."""
    try:
        # No prompt for a password: a designer cannot answer it, and it would hang.
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        out = subprocess.run(["git", *args], cwd=str(AUTO_UPDATE_DIR), capture_output=True,
                             text=True, timeout=60, stdin=subprocess.DEVNULL, env=env)
    except Exception as e:
        return 1, str(e)
    return out.returncode, (out.stdout if out.returncode == 0 else (out.stderr or out.stdout))


def update_method():
    """Return git for a clean clone on master, else None (the reason is logged)."""
    if not (Path(AUTO_UPDATE_DIR) / ".git").exists():
        print("[update] not a git clone: new releases are offered, not installed")
        return None
    code, branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        print(f"[update] git does not run here, so no auto update: {branch.strip()[:200]}")
        return None
    if branch.strip() != "master":
        print(f"[update] on branch {branch.strip()}, not master: no auto update")
        return None
    code, dirty = _git("status", "--porcelain", "--untracked-files=no")
    if code != 0 or dirty.strip():
        print("[update] local edits in tracked files: no auto update, your work stays")
        return None
    return "git"


def apply_update(version) -> bool:
    """Fast-forward this clone to tag v<version>. Blocking, never raises."""
    try:
        tag = f"v{version}"
        code, before = _git("rev-parse", "HEAD")
        if code != 0:
            print(f"[update] cannot install {version}: {before.strip()[:200]}")
            return False
        code, out = _git("fetch", "--quiet", "--no-tags", "origin", "tag", tag)
        if code != 0:
            print(f"[update] cannot fetch {tag}: {out.strip()[:200]}")
            return False
        code, out = _git("merge", "--ff-only", "--quiet", tag)
        if code != 0:
            print(f"[update] cannot fast-forward to {tag}: {out.strip()[:200]}")
            return False
        code, changed = _git("diff", "--name-only", before.strip(), "HEAD", "--",
                             "requirements.txt")
        note = ""
        if code == 0 and changed.strip():
            note = _pip_install()
            if note.startswith("pip install failed"):
                # New code without its packages would not start: go back, try at the next check.
                _git("reset", "--hard", "--quiet", before.strip())
                print(f"[update] {note}; stayed on the old version")
                return False
            note = "; " + note
        print(f"[update] installed Figmosha {version}{note}")
        return True
    except Exception as e:
        print(f"[update] cannot install {version}: {e}")
        return False


def _pip_install():
    """Install requirements.txt with this Python. Returns a short note for the log."""
    try:
        out = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r",
                              "requirements.txt"], cwd=str(AUTO_UPDATE_DIR),
                             capture_output=True, text=True, timeout=600)
    except Exception as e:
        return f"pip install failed: {e}"
    if out.returncode != 0:
        return f"pip install failed: {(out.stderr or out.stdout or '').strip()[-300:]}"
    return "requirements installed"


def bridge_idle() -> bool:
    """True when no exec is in flight, no file is held and no chat is busy."""
    if PENDING:
        return False
    if any((q or {}).get("running") for q in QUEUE.values()):
        return False
    if getattr(chat, "SENDING", 0):     # a message is being stored, not yet busy
        return False
    return not any(getattr(s, "busy", False) for s in chat.SESSIONS.values())


def restart_bridge():
    """Replace this process with a fresh bridge on the same command line."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os.environ["FIGMOSHA_RESTARTED"] = "1"
    args = [sys.executable] + sys.argv
    if _WINDOWS:   # Windows execv joins the args with spaces and does not quote them
        args = [subprocess.list2cmdline([a]) for a in args]
    os.execv(sys.executable, args)


def _auto_install_on():
    return not os.environ.get("FIGMOSHA_NO_AUTO_UPDATE")


def _is_newer(latest):
    v = parse_version(latest)
    return bool(v) and v > parse_version(VERSION)


async def _auto_update(version) -> bool:
    """Install `version`, then restart once idle. False when the install failed."""
    global AUTO_UPDATE
    AUTO_UPDATE = {"version": version, "state": "installing"}
    await set_update(None)       # withdraw an offer shown before, if any
    ok = await asyncio.to_thread(apply_update, version)
    if not ok:
        AUTO_UPDATE = {"version": version, "state": "failed"}
        print(f"[update] Figmosha {version} did not install; trying again at the next check")
        return False
    AUTO_UPDATE = {"version": version, "state": "installed"}
    while not bridge_idle():
        await asyncio.sleep(AUTO_RESTART_POLL)
    print(f"[update] restarting the bridge on Figmosha {version}")
    # The next process skips this version if its code still says an older one,
    # so a wrong release tag cannot restart the bridge at every start.
    os.environ["FIGMOSHA_UPDATED_TO"] = version
    try:
        restart_bridge()
    except Exception as e:
        os.environ.pop("FIGMOSHA_UPDATED_TO", None)
        AUTO_UPDATE = {"version": version, "state": "failed"}
        print(f"[update] cannot restart the bridge ({e}); trying again at the next check")
        return False
    return True


def check_update_soon():
    """A plugin started: look for a release now, not at the next 6-hour check.

    Plugins also reconnect by themselves, and each open file is a connection of
    its own, so a check younger than UPDATE_MIN_GAP is enough.
    """
    if _UPDATE_WAKE is not None and time.monotonic() - _UPDATE_CHECKED >= UPDATE_MIN_GAP:
        _UPDATE_WAKE.set()


async def _update_loop(app):
    global AUTO_UPDATE, _UPDATE_WAKE, _UPDATE_CHECKED
    await asyncio.sleep(UPDATE_FIRST_DELAY)
    wake = _UPDATE_WAKE = asyncio.Event()
    while True:
        wake.clear()
        _UPDATE_CHECKED = time.monotonic()
        fake = os.environ.get("FIGMOSHA_FAKE_LATEST")
        latest = fake or await check_for_update()
        if latest is not None and not fake and _is_newer(latest) \
                and latest == os.environ.get("FIGMOSHA_UPDATED_TO"):
            if AUTO_UPDATE != {"version": latest, "state": "failed"}:
                print(f"[update] restarted for Figmosha {latest}, but the code still says "
                      f"{VERSION}: not installing it again")
            AUTO_UPDATE = {"version": latest, "state": "failed"}
        elif latest is not None:
            if (not fake and _is_newer(latest) and _auto_install_on()
                    and await asyncio.to_thread(update_method) is not None):
                if await _auto_update(latest):
                    return
            else:
                news = None
                if fake:
                    news = own_news()   # sample text: the fake release has none
                elif _is_newer(latest):
                    news = await fetch_news(latest)
                await set_update(latest, news)
        try:
            await asyncio.wait_for(wake.wait(), UPDATE_EVERY)
        except asyncio.TimeoutError:
            pass


async def _start_update_checks(app):
    app["update_task"] = asyncio.get_running_loop().create_task(_update_loop(app))


async def _stop_update_checks(app):
    task = app.get("update_task")
    if task:
        task.cancel()


def install_update_checks(app):
    """Check GitHub for releases while the app runs, unless turned off."""
    if os.environ.get("FIGMOSHA_NO_UPDATE_CHECK"):
        return
    app.on_startup.append(_start_update_checks)
    app.on_cleanup.append(_stop_update_checks)


def _doc_key(conn_id):
    """What the queue is keyed by: the document, not the connection.

    One file open in two tabs is two connections over ONE document, so a lock per
    connection would let two writers into the same file at once. The plugin's
    document id (docSig) names the document; a plugin too old to send one falls
    back to its connection.
    """
    info = PLUGINS.get(conn_id) or {}
    sig = info.get("docSig")
    return f"doc:{sig}" if sig else conn_id


def _lock_for(key):
    """One lock per document (see _doc_key).

    The Figma plugin sandbox runs a single-threaded async message handler, so two
    concurrent execs interleave at every `await` inside them — over one shared
    document and one shared undo stack. Serializing per document is what makes
    concurrent callers (orchestrator + agents) safe on the same file.
    """
    lock = LOCKS.get(key)
    if lock is None:
        lock = LOCKS[key] = asyncio.Lock()
    return lock


def _guard(request: web.Request, *, allow_null_origin: bool = False):
    """Reject browser-driven requests. Returns an error Response, or None if OK.

    The bridge executes arbitrary JS inside the user's Figma file, so any web
    page the user happens to have open is part of the threat model — binding to
    127.0.0.1 only keeps other machines out, not other tabs.

    Two checks:
      * Origin — local clients (curl, the figmosha CLI) never send this header.
        A browser always does on cross-origin requests, so its mere presence
        means the request came from a page. This blocks CSRF, including the
        "simple request" trick of posting JSON as text/plain to dodge preflight.
      * Host — a page whose DNS is re-pointed at 127.0.0.1 (DNS rebinding)
        becomes same-origin with the bridge and could then read responses.
        Pinning Host to the loopback names we actually serve closes that.
    """
    if ALLOWED_HOSTS:
        host = (request.headers.get("Host") or "").lower()
        if host not in ALLOWED_HOSTS:
            return web.json_response(
                {"ok": False, "error": f"unexpected Host header: {host!r}"}, status=403,
            )

    origin = request.headers.get("Origin")
    if origin is not None:
        # The Figma plugin UI runs in a sandboxed iframe, which reports "null".
        if not (allow_null_origin and origin == "null"):
            return web.json_response(
                {"ok": False,
                 "error": "cross-origin requests are not allowed",
                 "hint": "the bridge only accepts local clients (curl, figmosha CLI) "
                         "and the Figma plugin"},
                status=403,
            )
    return None


# Origin "null" is not proof of the plugin: any web page can get it from a sandboxed
# iframe, and a page that passes as a plugin can send chat tasks to an agent that
# runs with permissions bypassed. A page cannot change its User-Agent, and Figma
# Desktop has Figma/<version> in its own, so on /plugin the two go together.
# FIGMOSHA_ANY_PLUGIN_CLIENT=1 turns this off, for an unofficial Figma client.
_FIGMA_UA = re.compile(r"\bfigma[\w-]*/\d", re.I)


def _guard_plugin(request: web.Request):
    """_guard for the /plugin socket: Origin "null" passes only from Figma Desktop."""
    blocked = _guard(request, allow_null_origin=True)
    if blocked is not None:
        return blocked
    if (request.headers.get("Origin") is not None
            and not _FIGMA_UA.search(request.headers.get("User-Agent") or "")
            and os.environ.get("FIGMOSHA_ANY_PLUGIN_CLIENT") != "1"):
        return web.json_response(
            {"ok": False,
             "error": "only Figma Desktop can connect as a plugin",
             "hint": "for an unofficial Figma client, start the bridge with "
                     "FIGMOSHA_ANY_PLUGIN_CLIENT=1"},
            status=403,
        )
    return None


ERROR_HINTS = [
    ("fills and strokes variable bindings must be set on paints directly",
     "use h.bF(node, idx, varId) to bind a fill paint to a variable"),
    ("strokes variable bindings must be set on paints directly",
     "use h.bS(node, idx, varId) to bind a stroke paint to a variable"),
    ("Cannot assign to read only property",
     "node.fills/strokes is frozen — copy via JSON.parse(JSON.stringify(...)) before mutating, or use h.bF()/h.bS()"),
    ("permission not specified in manifest",
     "manifest.json missing a permission — edit plugin/manifest.json (the file Figma loads directly), then re-import the plugin in Figma"),
    ("unloaded font",
     "use h.setText(node, text) or h.withFonts(root, fn) — they autoload fonts. Or manually: await figma.loadFontAsync(node.fontName)"),
    ("font has not been loaded",
     "use h.setText(node, text) or h.withFonts(root, fn) — they autoload fonts"),
    ("Cannot find font",
     "fontName may be missing or mixed — check node.fontName before loading"),
    ("New parent is an instance or is inside of an instance",
     "an instance takes new children only in a slot: run await h.slot(frame) on that frame in the main component (ask first if the component was there before), then append to the slot in the instance"),
    ("Slot property cannot be applied",
     "only a frame inside a main component can be a slot (not a group, a grid frame or an instance): await h.slot(frame)"),
    ("appendChild",
     "create node, then parent.appendChild(node) BEFORE setting layoutMode/resize/itemSpacing/padding"),
    ("Unable to find a variant",
     "no variant matches those property values — check available: const v = await h.variantsOf(instance); return v.groups"),
    ("Invalid property name",
     "check available variants: const v = await h.variantsOf(instance); return v.groups"),
    ("Invalid value",
     "check variant values: const v = await h.variantsOf(instance); return v.groups"),
    ("setProperties",
     "if 'Unable to find variant' — check available values via h.variantsOf(instance)"),
    ("not a function",
     "API may be deprecated or renamed — check figma.* available methods, or use Async variants"),
]


def find_hint(error_text):
    if not error_text:
        return None
    low = error_text.lower()
    for needle, hint in ERROR_HINTS:
        if needle.lower() in low:
            return hint
    return None


async def _still_alive(info, timeout: float = SLOT_PROBE_TIMEOUT) -> bool:
    """Ping one plugin connection and wait for its pong.

    An open socket is not a live plugin: a laptop that slept, or a Figma tab that
    was closed uncleanly, leaves a socket the OS has not torn down yet. Only an
    answered ping distinguishes that from a plugin that is simply idle — which
    matters because the same file legitimately open in two tabs also produces two
    live registrations, and those must NOT evict each other.
    """
    ws = info["ws"]
    if ws.closed:
        return False
    fut = asyncio.get_event_loop().create_future()
    info["pong"] = fut
    try:
        await ws.send_str(json.dumps({"type": "ping"}))
    except Exception:
        info.pop("pong", None)
        return False
    try:
        await asyncio.wait_for(fut, timeout)
        return True
    except (asyncio.TimeoutError, asyncio.CancelledError):
        return False
    finally:
        info.pop("pong", None)


def _label(conn_id: str) -> str:
    info = PLUGINS.get(conn_id) or {}
    return info.get("name") or f"({conn_id[:8]})"


async def _broadcast_peers():
    """Tell every connected plugin its position and the total, for the "1/2" badge.

    Only connections that have said `hello` count: one that just opened is not a
    file yet, and counting it made the badge flash "1/3" during a reconnect.
    """
    live = [(cid, i) for cid, i in _live_plugins() if i.get("hello")]
    for idx, (_, info) in enumerate(live, 1):
        try:
            await info["ws"].send_str(json.dumps(
                {"type": "peers", "index": idx, "total": len(live)}))
        except Exception:
            pass


async def plugin_ws_handler(request: web.Request):
    # CSRF/rebinding guard (upstream): the plugin UI iframe reports Origin "null".
    blocked = _guard_plugin(request)
    if blocked is not None:
        print(f"[plugin] refused connection from {request.remote} "
              f"(origin={request.headers.get('Origin')!r}, "
              f"user-agent={(request.headers.get('User-Agent') or '')[:200]!r})")
        return blocked

    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=16 * 1024 * 1024)
    await ws.prepare(request)

    # Each plugin (one per open Figma file) gets its own registry slot. Identity
    # (fileKey / file name) arrives in the `hello` message a moment after connect.
    # Reconnects never lock out: a stale same-file connection is replaced at
    # `hello` time, so no incumbent check is needed in the multi-file model.
    conn_id = str(uuid.uuid4())
    PLUGINS[conn_id] = {"ws": ws, "fileKey": None, "name": None, "docSig": None}
    print(f"[plugin] connected {conn_id[:8]} from {request.remote}")

    try:
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                print(f"[plugin] ws error: {ws.exception()}")
                break
            if msg.type != WSMsgType.TEXT:
                continue

            try:
                m = json.loads(msg.data)
            except json.JSONDecodeError:
                print(f"[plugin] bad json: {msg.data[:200]!r}")
                continue

            mtype = m.get("type")

            if mtype == "hello":
                file_key = m.get("fileKey")
                name = m.get("name")
                doc_sig = m.get("docSig")
                # Drop an older registration for the same file ONLY if its socket
                # is already dead (plugin re-Run without a clean close).
                #
                # Evicting a LIVE one is what the previous build did, and with the
                # same file open in two tabs/windows it looped forever: each side
                # kicked the other out, the loser reconnected 2s later and kicked
                # back. Two live views of one document are legitimate — keep both
                # and let resolve_target pick (they edit the same file either way).
                for cid, info in list(PLUGINS.items()):
                    if cid == conn_id:
                        continue
                    same = (file_key and info.get("fileKey") == file_key) or (
                        name and info.get("fileKey") is None and info.get("name") == name
                    )
                    if not same:
                        continue
                    # Two live views of one document (same file in two tabs or
                    # windows) — both stay; resolve_target routes by docSig.
                    if (doc_sig is not None
                            and info.get("docSig") == doc_sig
                            and not info["ws"].closed):
                        continue
                    if await _still_alive(info):
                        continue
                    print(f"[plugin] dropping dead connection for {name!r}")
                    try:
                        await info["ws"].close(code=1000, message=b"superseded")
                    except Exception:
                        pass
                    PLUGINS.pop(cid, None)
                PLUGINS[conn_id]["fileKey"] = file_key
                PLUGINS[conn_id]["name"] = name
                PLUGINS[conn_id]["docSig"] = doc_sig
                PLUGINS[conn_id]["hello"] = True
                PLUGINS[conn_id]["pluginVersion"] = m.get("plugin")
                print(f"[plugin] hello v{m.get('version', '?')} "
                      f"file={name!r} key={file_key} sig={doc_sig} "
                      f"plugin={m.get('plugin')}")
                if plugin_outdated(PLUGINS[conn_id]):
                    # The plugin bar turns purple and asks for a re-Run.
                    try:
                        await ws.send_str(json.dumps({
                            "type": "outdated",
                            "running": m.get("plugin"),
                            "expected": expected_plugin_version(),
                            "version": VERSION,
                            "news": own_news(),
                        }))
                    except Exception:
                        pass
                else:
                    # The plugin shows "updated to X" once, when X is new to this user.
                    try:
                        await ws.send_str(json.dumps({
                            "type": "release", "version": VERSION,
                            "url": release_url(VERSION), "news": own_news()}))
                    except Exception:
                        pass
                await _send_update(ws)
                await _broadcast_peers()
                check_update_soon()
                continue
            if mtype in chat.TYPES or mtype in chat.SETTINGS_TYPES:
                await _chat_from_plugin(ws, conn_id, m)
                continue
            if mtype == "pong":
                # Answer to a liveness probe: this slot is defended, so a new
                # connection for the same file will not take it over.
                fut = PLUGINS.get(conn_id, {}).pop("pong", None)
                if fut is not None and not fut.done():
                    fut.set_result(True)
                continue

            rid = m.get("id")
            if not isinstance(rid, str):
                continue
            if mtype in ("result", "error"):
                # The script has ended, so any interlock it holds lifts — whether
                # the reply is late (client got a 504 long ago) or lands in the same
                # tick as the timeout, while the request is still being torn down.
                # Only a final reply counts: an orphan's `log` lines mean it is
                # still running, and lifting the interlock on those let the next
                # caller write alongside it.
                orphan = ABANDONED.pop(rid, None)
                if orphan is not None:
                    late = time.time() - orphan["t0"]
                    print(f"[orphan] {rid[:8]} finished after {late:.0f}s "
                          f"({mtype}) — client already received a 504")
            entry = PENDING.get(rid)
            if not entry:
                continue

            if mtype == "log":
                # Batched `lines` from current plugins; one `text` from older ones.
                if isinstance(m.get("lines"), list):
                    entry["logs"].extend(str(x) for x in m["lines"])
                else:
                    entry["logs"].append(m.get("text", ""))
            elif mtype in ("result", "error"):
                # Remember the script ended even if nobody is waiting any more:
                # the timeout may have cancelled the future a moment ago, and the
                # request is about to be marked abandoned (see _abandon).
                entry["finished"] = True
                if not entry["future"].done():
                    entry["future"].set_result(m)
    finally:
        key = _doc_key(conn_id)
        PLUGINS.pop(conn_id, None)
        # The lock belongs to the document: keep it while another tab on the same
        # document is still connected or someone is holding / waiting for it.
        if not any(_doc_key(c) == key for c in PLUGINS):
            q = QUEUE.get(key)
            lock = LOCKS.get(key)
            if not (q and (q["waiting"] or q["running"])) and not (lock and lock.locked()):
                LOCKS.pop(key, None)
                QUEUE.pop(key, None)
        print(f"[plugin] disconnected {conn_id[:8]}")
        # Fail in-flight requests routed to THIS connection so clients don't hang.
        for rid, entry in list(PENDING.items()):
            if entry.get("conn") == conn_id and not entry["future"].done():
                entry["future"].set_result({
                    "id": rid, "type": "error", "text": "plugin disconnected mid-request",
                })
        # The sandbox died with the connection, so nothing can still be mutating
        # through it — drop its interlock instead of wedging the next reconnect.
        for rid, orphan in list(ABANDONED.items()):
            if orphan.get("conn") == conn_id:
                ABANDONED.pop(rid, None)
        await _broadcast_peers()
    return ws


def _live_plugins():
    """Connected, non-closed plugin slots as a list of (conn_id, info)."""
    return [(cid, i) for cid, i in PLUGINS.items() if not i["ws"].closed]


def resolve_target(target):
    """Map a target string (connection id, file name, fileKey, or substring) to a connection.

    Returns (conn_id, info) on success, or (None, reason) where reason is a
    human-readable string explaining the miss for the error response.
    """
    live = _live_plugins()
    if not live:
        return None, "plugin not connected — open Figmosha in Figma"

    if target is None or target == "":
        if len(live) == 1:
            return live[0]
        # Several tabs on ONE document are still one file — no target needed.
        if len({_doc_key(c) for c, _ in live}) == 1 and live[0][1].get("docSig"):
            return live[-1]
        names = ", ".join(repr(i.get("name") or f"({c[:8]})") for c, i in live)
        return None, (f"{len(live)} files connected — specify a target. "
                      f"Connected: {names}")

    t = target.lower()
    # 0. a document id (stable: stored in the file) or a connection id (changes
    #    on every reconnect), 6+ characters — the way to pick one of two
    #    different files that share a name.
    if len(t) >= 6:
        by_doc = [(cid, i) for cid, i in live if (i.get("docSig") or "").lower().startswith(t)]
        if by_doc and len({i.get("docSig") for _, i in by_doc}) == 1:
            return by_doc[-1]  # one document; newest view if open in several tabs
        by_conn = [(cid, i) for cid, i in live if cid.startswith(t)]
        if len(by_conn) == 1:
            return by_conn[0]
    # 1. exact name (case-insensitive) — must be unique, or the caller cannot know
    #    which of two same-named windows it just wrote to.
    exact = [(cid, i) for cid, i in live if i.get("name") and i["name"].lower() == t]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        # Same name, same document signature = one file open in several tabs or
        # windows. Both views edit the same document, so routing to the newest
        # live one is safe; the caller cannot end up in "the other copy".
        sigs = {i.get("docSig") for _, i in exact}
        if len(sigs) == 1 and None not in sigs:
            return exact[-1]
        # Same name, different documents (or a plugin build too old to report a
        # signature) — genuinely ambiguous, and a write would land in a file the
        # caller did not choose.
        conns = ", ".join(c[:8] for c, _ in exact)
        return None, (f"{len(exact)} connected files are named {target!r} "
                      f"(conns: {conns}) — different documents sharing a name. "
                      f"Pick one by its document id from `figmosha targets`, e.g. "
                      f"-T {exact[0][1].get('docSig') or exact[0][0][:8]}, or rename one of the files")
    # 2. exact fileKey
    for cid, i in live:
        if i.get("fileKey") == target:
            return cid, i
    # 3. unambiguous substring of the name
    subs = [(cid, i) for cid, i in live if i.get("name") and t in i["name"].lower()]
    if len(subs) == 1:
        return subs[0]

    names = ", ".join(repr(i.get("name") or f"({c[:8]})") for c, i in live)
    if len(subs) > 1:
        return None, f"target {target!r} matches multiple files: {names}"
    return None, f"no connected file matches {target!r}. Connected: {names}"


async def exec_handler(request: web.Request) -> web.Response:
    blocked = _guard(request)
    if blocked is not None:
        return blocked

    def bad(msg):
        return web.json_response({"ok": False, "error": msg}, status=400)

    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return bad("invalid JSON body")
    # Agents send all sorts of things; anything malformed is a 400 that says
    # what is wrong, never a 500 from inside the bridge.
    if not isinstance(body, dict):
        return bad("body must be a JSON object: {\"code\": \"...\"}")

    code = body.get("code")
    if not isinstance(code, str) or not code.strip():
        return bad("missing or empty 'code'")

    target = body.get("target")
    if target is not None and not isinstance(target, str):
        return bad("'target' must be a string: a file name or doc id")

    try:
        timeout = _seconds(body.get("timeout", 60), "timeout")
        # How long this caller is willing to wait in the file's queue before
        # giving up. Defaults to its own timeout, so the total stays bounded.
        queue_timeout = _seconds(body.get("queue_timeout", timeout), "queue_timeout")
    except ValueError as e:
        return bad(str(e))
    parallel = body.get("parallel", False) is True
    force = body.get("force", False) is True
    agent = body.get("agent")
    agent = agent.strip()[:40] or None if isinstance(agent, str) else None

    conn_id, info = resolve_target(target)
    if conn_id is None:
        # info holds the human-readable reason. 503 if nothing connected at all.
        no_plugins = not _live_plugins()
        return web.json_response({"ok": False, "error": info},
                                 status=503 if no_plugins else 409)
    target_ws = info["ws"]

    # Reads are safe to fan out; anything that mutates must take the file's lock.
    if parallel:
        return await _dispatch(target_ws, conn_id, code, timeout, force)

    key = _doc_key(conn_id)
    lock = _lock_for(key)
    q = QUEUE.setdefault(key, {"waiting": [], "running": None})
    me = {"agent": agent, "since": time.time()}
    q["waiting"].append(me)
    try:
        got = await _acquire(lock, queue_timeout)
    finally:
        q["waiting"].remove(me)
    queued_ms = int((time.time() - me["since"]) * 1000)

    if not got:
        # Busy for longer than the caller agreed to wait. Nothing was sent to
        # the plugin, so retrying later is safe — unlike after a 504.
        holder = q["running"] or {}
        who = holder.get("agent") or "another caller"
        held = int(time.time() - holder["since"]) if holder else 0
        return web.json_response({
            "ok": False,
            "error": (f"file busy: {who} has been running for {held}s and "
                      f"{len(q['waiting'])} more are waiting — gave up after "
                      f"{queue_timeout:g}s in the queue. Nothing was run; retry later "
                      f"or raise queue_timeout."),
            "busy": {"running": holder.get("agent"), "running_s": held,
                     "waiting": len(q["waiting"])},
            "queued_ms": queued_ms,
        }, status=503)

    try:
        transport = request.transport
        if transport is None or transport.is_closing():
            # The caller hung up while it waited (its own socket timeout). Running
            # the script now would apply a change nobody is waiting for — and the
            # caller, seeing a failure, may well retry it. Skip it.
            print(f"[queue] caller left after {queued_ms}ms in the queue — not running")
            return web.json_response({"ok": False, "error": "caller disconnected"},
                                     status=499)
        q["running"] = {"agent": agent, "since": time.time()}
        return await _dispatch(target_ws, conn_id, code, timeout, force,
                               meta={"queued_ms": queued_ms})
    finally:
        q["running"] = None
        lock.release()


MAX_SECONDS = 3600  # one hour; a longer exec is a bug, not a plan


def _seconds(value, name) -> float:
    """A timeout from the request body: a number in (0, MAX_SECONDS]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{name}' must be a number of seconds")
    if not 0 < value <= MAX_SECONDS:
        raise ValueError(f"'{name}' must be between 0 and {MAX_SECONDS} seconds")
    return float(value)


async def _acquire(lock, timeout) -> bool:
    """lock.acquire() with a deadline, without ever leaking the lock.

    asyncio.wait_for(lock.acquire()) can time out in the same tick the lock is
    granted and leave it held forever on older Pythons; this cannot.
    """
    task = asyncio.ensure_future(lock.acquire())
    try:
        done, _ = await asyncio.wait({task}, timeout=max(timeout, 0))
    except asyncio.CancelledError:
        # The caller's handler was cancelled (it hung up) while queued. The inner
        # acquire would otherwise live on, take the lock later and never give it
        # back — the file would stay locked until the bridge restarts.
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            lock.release()
        raise
    if done:
        return True
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return False
    lock.release()  # granted while we were cancelling — hand it back
    return False


async def _send_abort(target_ws, rid):
    try:
        await target_ws.send_str(json.dumps({"id": rid, "type": "abort"}))
    except Exception:
        pass


def _abandon(rid, conn_id, timeout, target_ws):
    """Mark a request as abandoned-but-possibly-still-running.

    Nothing can kill a script already executing in the sandbox, so the next caller
    on this file is blocked (409) rather than left racing an invisible writer.
    Cancellation is requested cooperatively; scripts opt in by calling h.ck().
    """
    entry = PENDING.get(rid, {})
    if entry.get("finished"):
        # Its reply landed between the timeout firing and this call — the
        # script is over. Interlocking now would wait for a reply that already
        # came, and keep the file locked until someone POSTs /clear.
        return
    # "doc": the interlock covers the document, like the lock — the next caller
    # may be routed through another tab on the same file.
    ABANDONED[rid] = {"conn": conn_id,
                      "doc": _doc_key(conn_id),
                      "t0": entry.get("t0", time.time()),
                      "timeout": timeout}
    asyncio.get_running_loop().create_task(_send_abort(target_ws, rid))


async def _dispatch(target_ws, conn_id, code, timeout, force, meta=None) -> web.Response:
    """Send one exec to a plugin and await its reply. Caller holds the lock."""
    # Per document, not per connection: a timed-out script in one tab still
    # runs in the document a caller routed through another tab would write to.
    doc = _doc_key(conn_id)
    stale = [r for r, o in ABANDONED.items() if o.get("doc", o.get("conn")) == doc]
    if stale and not force:
        return web.json_response({
            "ok": False,
            "error": (f"a previous script on this file timed out and may still be running "
                      f"(rid {stale[0][:8]}) — its mutations were not rolled back. Wait for "
                      f"it to finish, POST /clear to drop the interlock, or resend with "
                      f"\"force\": true."),
            "abandoned": [r[:8] for r in stale],
        }, status=409)

    rid = str(uuid.uuid4())
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    PENDING[rid] = {"future": fut, "logs": [], "t0": time.time(), "conn": conn_id}

    try:
        try:
            # The timeout travels with the script so h.ck() can enforce it from
            # the plugin's own clock — see code.js: a tight loop never lets the
            # `abort` message in.
            #
            # Shielded: if the caller hangs up while this frame is being written,
            # cancelling the write midway leaves it unknown whether the plugin got
            # the script — and the lock would be released while it may be running,
            # letting the next caller in alongside it (seen on Linux, where the
            # write awaits the socket). So the send always completes, and a caller
            # cancelled here is treated like any caller that left mid-run.
            send = asyncio.ensure_future(target_ws.send_str(json.dumps(
                {"id": rid, "type": "exec", "code": code, "timeout": timeout})))
            try:
                await asyncio.shield(send)
            except asyncio.CancelledError:
                try:
                    await send
                    delivered = True
                except Exception:
                    delivered = False  # the send itself failed: nothing to wait for
                if delivered:
                    _abandon(rid, conn_id, timeout, target_ws)
                raise
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return web.json_response(
                {"ok": False, "error": f"send to plugin failed: {e}"}, status=500)

        try:
            result = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.CancelledError:
            # Client vanished mid-request (aiohttp cancels the handler). If the
            # script is still running, the file stays interlocked until it ends;
            # _abandon skips that when its reply already landed (entry
            # "finished"). Not `fut.done()`: cancelling wait_for cancels fut
            # too, so it is always done here — which released the lock while
            # the script ran on, and let the next caller in alongside it.
            _abandon(rid, conn_id, timeout, target_ws)
            raise
        except asyncio.TimeoutError:
            entry = PENDING.get(rid, {})
            _abandon(rid, conn_id, timeout, target_ws)
            return web.json_response({
                "ok": False,
                "error": f"timeout after {timeout:.0f}s",
                "warning": ("the script was NOT cancelled — it may still be running and "
                            "mutating the document, and anything it already applied is "
                            "not rolled back. Re-read the nodes before trusting them."),
                "rid": rid[:8],
                "logs": list(entry.get("logs", [])),
            }, status=504)

        return _reply(PENDING[rid], result, meta)
    finally:
        # Always reap, including on client disconnect / task cancellation —
        # otherwise /status `pending` inflates permanently.
        PENDING.pop(rid, None)


def _result_text(result) -> str:
    """The human-readable `result`: sent by the plugin only when the value can't
    carry it (older plugins always send it); otherwise derived from the value,
    so the plugin ships each result once instead of twice."""
    text = result.get("text")
    if text is not None:
        return text
    value = result.get("value")
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    compact = json.dumps(value, ensure_ascii=False)
    # Indented output uses Python's pure-Python encoder (~6x slower than the C
    # one): ~120 ms on a 3 MB result. Past 1 MB nobody reads it by eye anyway.
    if len(compact) > 1_000_000:
        return compact
    return json.dumps(value, indent=2, ensure_ascii=False)


def _reply(entry, result, meta=None) -> web.Response:
    elapsed_ms = int((time.time() - entry["t0"]) * 1000)

    if result.get("type") == "error":
        error_text = result.get("text", "unknown error")
        body = {
            "ok": False,
            "error": error_text,
            "hint": find_hint(error_text),
            "stack": result.get("stack"),
            "logs": entry["logs"],
            "elapsed_ms": elapsed_ms,
        }
        status = 500
    else:
        body = {
            "ok": True,
            "result": _result_text(result),
            "value": result.get("value"),
            "logs": entry["logs"],
            "elapsed_ms": elapsed_ms,
        }
        status = 200

    # Agents read responses, not the plugin bar — so say it here too.
    notice = _version_notice(PLUGINS.get(entry.get("conn")) or {})
    if notice:
        body["notice"] = notice
    body.update(meta or {})
    return web.json_response(body, status=status)


def _version_notice(info):
    """One line asking for a re-Run / restart when running code is stale."""
    parts = []
    if info and plugin_outdated(info):
        parts.append(f"the plugin in «{info.get('name') or '?'}» runs an older build "
                     f"({info.get('pluginVersion') or 'unversioned'}, current "
                     f"{expected_plugin_version()}) — re-run it in Figma: "
                     f"Plugins → Development → Figmosha")
    if UPDATE:
        parts.append(f"Figmosha {UPDATE['latest']} is released (this is {VERSION}) — "
                     f"git pull, then restart the bridge and re-run the plugin")
    if bridge_outdated():
        parts.append("bridge.py changed since the bridge started — restart it "
                     "(bash start-bridge.sh, or .\\start-bridge.ps1 -Restart)")
    return "; ".join(parts) or None


def _files_payload():
    live = _live_plugins()
    seen = {}
    out = []
    for cid, i in live:
        key = (i.get("name"), i.get("docSig"))
        entry = {"name": i.get("name"), "fileKey": i.get("fileKey"), "conn": cid[:8],
                 "doc": i.get("docSig"),
                 "plugin": i.get("pluginVersion"), "outdated": plugin_outdated(i)}
        q = QUEUE.get(_doc_key(cid)) or {}
        running = q.get("running")
        entry["queue"] = {
            "running": ({"agent": running["agent"],
                         "for_s": int(time.time() - running["since"])} if running else None),
            "waiting": [w["agent"] or "?" for w in q.get("waiting", [])],
        }
        chat_state = chat.status_of(i.get("docSig")) if i.get("docSig") else None
        if chat_state is not None:
            entry["chat"] = chat_state
        if i.get("docSig") is not None and key in seen:
            # Another tab/window on the same document. Harmless — flagged so the
            # count in `files` is not read as "two different files".
            entry["sameDocAs"] = seen[key]
        else:
            seen[key] = cid[:8]
        out.append(entry)
    return out


async def status_handler(request: web.Request) -> web.Response:
    blocked = _guard(request)
    if blocked is not None:
        return blocked

    files = _files_payload()
    return web.json_response({
        "version": VERSION,
        "plugin_connected": len(files) > 0,
        "plugin_version": expected_plugin_version(),
        "bridge_outdated": bridge_outdated(),
        "update": UPDATE,
        "auto_update": AUTO_UPDATE,
        "files": files,
        "pending": len(PENDING),
        "abandoned": [
            {"rid": r[:8], "conn": o["conn"][:8], "age_s": int(time.time() - o["t0"])}
            for r, o in ABANDONED.items()
        ],
    })


async def clear_handler(request: web.Request) -> web.Response:
    """Drop the abandoned-script interlock for one file, after a 504."""
    blocked = _guard(request)
    if blocked is not None:
        return blocked

    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = {}
    target = body.get("target") if isinstance(body, dict) else None
    if target is not None and not isinstance(target, str):
        return web.json_response(
            {"ok": False, "error": "'target' must be a string: a file name or doc id"}, status=400)

    conn_id, info = resolve_target(target)
    if conn_id is None:
        no_plugins = not _live_plugins()
        return web.json_response({"ok": False, "error": info},
                                 status=503 if no_plugins else 409)

    doc = _doc_key(conn_id)
    dropped = [r for r, o in list(ABANDONED.items()) if o.get("doc", o.get("conn")) == doc]
    for r in dropped:
        ABANDONED.pop(r, None)
    return web.json_response({"ok": True, "cleared": [r[:8] for r in dropped],
                              "file": info.get("name")})


async def targets_handler(request: web.Request) -> web.Response:
    blocked = _guard(request)
    if blocked is not None:
        return blocked

    return web.json_response({"files": _files_payload()})


async def root_handler(request: web.Request) -> web.Response:
    blocked = _guard(request)
    if blocked is not None:
        return blocked

    return web.json_response({
        "service": "figmosha-bridge",
        "version": VERSION,
        "endpoints": {
            "POST /exec": ("{code, target?, timeout?, parallel?, force?} -> "
                           "{ok, result, value, logs, elapsed_ms}. Serialized per file "
                           "unless parallel:true (reads only)."),
            "GET /status": "{plugin_connected, files, pending, abandoned}",
            "GET /targets": "{files: [{name, fileKey, conn}]}",
            "POST /clear": "{target} -> drop a file's abandoned-script interlock after a 504",
            "WS /plugin": "Figma plugin connects here (one per open file)",
            "GET /chat?doc=&tab=": ("a chat tab of a file (no tab: the first): {tabs, messages, busy, activity, session, commands, "
                               "providers, settings, models}"),
            "POST /chat/send": ("{doc, tab?, text, images?, quote?, selection?, answer?, lang?} -> {ok, id}, "
                                "or 409 if no plugin is open on doc"),
            "POST /chat/stop": "{doc, tab?} -> interrupt the agent in that chat",
            "GET /chat/settings": "{ok, providers, settings: {provider, model, effort}, models}",
            "POST /chat/settings": "{provider?, model?, effort?} -> the same shape, or 400",
            "POST /chat/recheck": "look for the agents again -> the same shape",
        },
    })


def _chat_peers(doc):
    """Plugin windows open on this document, for chat events: [(ws, file name)]."""
    return [(i["ws"], i.get("name")) for _, i in _live_plugins() if i.get("docSig") == doc]


def _chat_tabs():
    """Every plugin window with a file id, for the chat settings: [(ws, docSig)]."""
    return [(i["ws"], i["docSig"]) for _, i in _live_plugins() if chat.valid_doc(i.get("docSig"))]


async def _chat_from_plugin(ws, conn_id, m):
    """Chat requests over the plugin socket (the UI iframe has no CORS for fetch)."""
    doc = (PLUGINS.get(conn_id) or {}).get("docSig")

    if m["type"] in chat.SETTINGS_TYPES:
        try:
            await chat.from_plugin(ws, doc, m)
        except Exception as e:
            print(f"[chat] {m['type']} failed: {e!r}")
        return
    try:
        if chat.valid_doc(doc):
            await chat.chat_from_plugin(ws, doc, m)
        elif m["type"] == "chat-send":
            await chat.refuse(ws, doc, m["type"], None, "this window has no file id yet", 400)
    except Exception as e:   # a chat failure must not drop the plugin socket
        print(f"[chat] {m['type']} failed: {e!r}")
        if m["type"] == "chat-send":
            await chat.refuse(ws, doc, m["type"], m.get("tab"), str(e))


def build_app() -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app.router.add_get("/", root_handler)
    app.router.add_get("/status", status_handler)
    app.router.add_get("/targets", targets_handler)
    app.router.add_post("/exec", exec_handler)
    app.router.add_post("/clear", clear_handler)
    app.router.add_get("/plugin", plugin_ws_handler)
    chat.setup(app, guard=_guard, peers=_chat_peers, tabs=_chat_tabs)
    return app


def main():
    global ALLOWED_HOSTS

    # File names are routinely Cyrillic, CJK or emoji. With stdout redirected to
    # a log on Windows, Python falls back to the ANSI code page and a `hello`
    # print would raise UnicodeEncodeError inside the plugin handler.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="Figmosha 2.0 bridge server")
    ap.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8787, help="bind port (default 8787)")
    args = ap.parse_args()

    if args.host in ("127.0.0.1", "localhost", "::1"):
        ALLOWED_HOSTS = {
            f"localhost:{args.port}",
            f"127.0.0.1:{args.port}",
            f"[::1]:{args.port}",
        }
    else:
        # Binding beyond loopback is a deliberate choice, and the reachable
        # hostnames are unknowable from here — skip the Host check and say so.
        print(f"[bridge] WARNING: bound to {args.host} — Host check disabled, "
              f"anyone who can reach this port can run code in your Figma file")

    hosts = _bind_hosts(args.host, args.port)
    print(f"[bridge] listening on http://{args.host}:{args.port}"
          + (" (and [::1], so 'localhost' is fast)" if "::1" in hosts else ""))
    print(f"[bridge] plugin should connect to ws://localhost:{args.port}/plugin")
    print(f"[bridge] try: curl -X POST http://localhost:{args.port}/exec "
          f"-H 'Content-Type: application/json' "
          f"-d '{{\"code\":\"return figma.currentPage.name\"}}'")

    # After an auto update restart the old process can hold the port for a
    # moment (Windows above all), so a restarted bridge tries again a while.
    tries = PORT_RETRIES if os.environ.get("FIGMOSHA_RESTARTED") else 1
    for attempt in range(tries):
        loop = asyncio.new_event_loop()
        loop.set_exception_handler(_quiet_connection_resets)
        app = build_app()
        install_update_checks(app)
        try:
            web.run_app(app, host=hosts, port=args.port, print=None, loop=loop)
            return
        except OSError as e:
            if not loop.is_closed():
                loop.close()
            if attempt + 1 >= tries:
                raise
            print(f"[bridge] port {args.port} not free yet after the restart ({e}), retrying")
            time.sleep(PORT_RETRY_WAIT)


PORT_RETRIES = 20
PORT_RETRY_WAIT = 0.5


def _bind_hosts(host, port):
    """Where to listen. For the default loopback, both 127.0.0.1 and ::1.

    `localhost` resolves to ::1 first on Windows (and on many Linux setups).
    With only 127.0.0.1 bound, every client that says `localhost` — the CLI,
    curl, an agent's own script — waits ~2 s for the IPv6 attempt to be refused
    before falling back, on EVERY request. Listening on ::1 too removes that.
    Skipped quietly where IPv6 is unavailable.
    """
    if host != "127.0.0.1":
        return [host]
    import socket
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", port))
    except OSError:
        return [host]
    return [host, "::1"]


def _quiet_connection_resets(loop, context):
    """Drop the Proactor traceback Windows logs when a Figma tab closes its socket.

    asyncio's Proactor loop reports WinError 10054 from inside its own transport
    callback, after aiohttp has already handled the disconnect — so it is pure
    noise, and it filled bridge.err.log with tracebacks on every closed tab.
    """
    if isinstance(context.get("exception"), ConnectionResetError):
        return
    loop.default_exception_handler(context)


if __name__ == "__main__":
    main()
