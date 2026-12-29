"""Chat with an agent inside the Figma plugin: one session per chat tab and provider.

The agent is Claude Code, Codex or Antigravity, picked on the plugin settings page with the
model and the effort (DATA_DIR/settings.json, one for the whole bridge).

A Figma file (the plugin's docSig) has 1 to MAX_TABS chat tabs. They run in parallel.
Claude Code runs headless, one long-lived process per tab, and talks stream-json:

    claude -p --input-format stream-json --output-format stream-json \
           --verbose --include-partial-messages --model <model> --effort <effort> \
           --dangerously-skip-permissions [--resume <session_id>]

Codex runs one process per turn and prints JSON lines:

    codex exec [resume] [-i <photo>]... --json --skip-git-repo-check \
          --dangerously-bypass-approvals-and-sandbox -m <model> \
          -c model_reasoning_effort=<effort> -c developer_instructions=<str> [<thread_id>] -

Antigravity also runs one process per turn, with JSON lines both ways:

    agy --input-format stream-json --output-format stream-json --no-server \
        --dangerously-skip-permissions --disable-slash-commands \
        [--model <model>-<effort>] [--conversation <id>]

The plugin window is only a view of that session. Messages, the session id and
pasted images live in DATA_DIR, so a bridge restart resumes the same session.
The contract (routes, events, message fields) is in docs/CHAT.md.
"""

import asyncio
import base64
import binascii
import json
import os
import sys
import re
import shutil
import time
import uuid
import weakref
from pathlib import Path

from aiohttp import web

HERE = Path(__file__).resolve().parent

# Settings. Tests override these.
DATA_DIR = Path(os.environ.get("FIGMOSHA_CHAT_DIR") or (Path.home() / ".figmosha" / "chat"))
CLAUDE_CMD = (os.environ.get("FIGMOSHA_CLAUDE") or "claude").split()
CODEX_CMD = (os.environ.get("FIGMOSHA_CODEX") or "codex").split()
AGY_CMD = (os.environ.get("FIGMOSHA_AGY") or "agy").split()
WORKDIR = HERE
STOP_GRACE = 5.0       # seconds an interrupted turn gets before the process is killed
HISTORY_LIMIT = 500    # messages kept per tab
ACTIVITY_LIMIT = 30
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 10 * 1024 * 1024

MAX_TABS = 8
TITLE_LIMIT = 60       # characters in a tab title
FIRST_TAB = "main"     # the tab that holds a file's chat from before tabs existed

SESSIONS = {}          # Session.key -> Session
TABS = {}              # doc -> [{"id", "title", "renamed"}], in the order of the panel
CLOSING = set()        # sessions of closed tabs whose agent has not ended yet
_TABBED = weakref.WeakSet()   # plugin sockets that know chat tabs (said so in chat-load)
_FOUND = None          # detect_providers() result, kept until a recheck or reset()
_MODELS = {}           # provider id -> [model item], read with _FOUND

# Hooks the bridge fills in (setup): who to push events to, and the guard.
_peers = lambda doc: []          # noqa: E731  doc -> [(ws, file name)]
_tabs = lambda: []               # noqa: E731  every plugin tab with a file id: [(ws, doc)]
_guard = None

TAB_RE = re.compile(r"^[a-z0-9]{1,16}$")
DOC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
UPLOAD_RE = re.compile(r"^[a-f0-9]{32}\.(png|jpg|gif|webp)$")
DATA_URL_RE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp);base64,([A-Za-z0-9+/=\s]+)$")
BLOCK_RE = re.compile(r"```(actions|choice|questions)[ \t]*\r?\n(.*?)```[ \t]*", re.S)
SLASH_RE = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_:.-]*)(?=\s|$)")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.-]*$")

# Slash commands. Claude Code runs most of them in -p mode too; these are
# the exceptions. /clear is done by the bridge (a new session for the file),
# the terminal ones only print "isn't available in this environment".
CLEAR_COMMANDS = {"clear", "reset", "new"}
TERMINAL_COMMANDS = {
    "help", "exit", "quit", "resume", "continue", "login", "logout", "ide", "terminal-setup",
    "vim", "theme", "permissions", "allowed-tools", "statusline", "keybindings", "status",
    "memory", "add-dir", "hooks", "export", "plugin", "plugins", "bug", "feedback",
    "release-notes", "upgrade", "privacy-settings", "tasks", "copy", "rewind", "agents-ui",
}
# The model and the effort come from the plugin settings, so these are refused.
LOCKED_COMMANDS = {"model", "effort", "fast"}
# Codex and Antigravity take no slash commands here: the bridge does /clear, the rest is refused.
CLEAR_ONLY = [{"name": "clear", "description": "", "hint": "", "aliases": ["reset", "new"]}]
# Shown before Claude has started once and told us its list (system/init).
FALLBACK_COMMANDS = [
    {"name": "clear", "aliases": ["reset", "new"]},
    {"name": "compact", "hint": "<optional custom summarization instructions>"},
    {"name": "context"}, {"name": "usage", "aliases": ["cost", "stats"]},
    {"name": "init"}, {"name": "rename", "hint": "[name]"},
    {"name": "recap"}, {"name": "code-review", "aliases": ["review"]}, {"name": "security-review"},
    {"name": "simplify"}, {"name": "mcp"}, {"name": "config", "hint": "key=value"},
]

SYSTEM_PROMPT = """\
You are talking to a designer through a chat panel inside Figma (the Figmosha plugin).
The Figma file of this chat is "{name}". figmosha.py already targets it
(FIGMOSHA_TARGET is set), so do not pass -T unless you mean another file.
Use figmosha.py to read and change the file. {reply}
Keep replies short and plain: the panel is narrow.
A message can start with the layers selected in Figma when it was sent (id, type, name).
"This", "here" or "the frame" means them. Use these ids, not sel: the designer may have
selected something else since. They are context, so ignore them when the message is
clearly about something else.
When it helps, end a reply with up to 4 next steps, first one recommended, as a
fenced block. The designer can tick several, so each step must work on its own:
```actions
First step
Second step
```
The steps disappear once the designer answers. So after you do some of them, offer
the ones left in a new block, if they still make sense.
When only one option can be true (blue or green), use a ```choice block instead,
in the same format. Never put both blocks in one reply.
Open questions you need answered go in a ```questions block, one per line.
Repeated instances of one component in a frame of a main component (select, dropdown,
menu, list, carousel) should be a slot, so that instances can take more or fewer items.
In a component you build, do it at once with await h.slot(frame). In a component that
was there before, do not convert it unasked: offer it as a next step and name the frame.
Skip it when the count is fixed by meaning (5 stars, 7 week days).
For a carousel or a long list you build, also set scroll: h.scroll(frame, {{h: 400}}).
In one that was there before, offer it.
Change only what was asked. Do not hide, delete, move or restructure other layers, and do
not reset properties, defaults or overrides. If you think something else should change,
offer it as a next step.
"Fill with data" means: replace texts, images and property values that match the source,
and keep every block as it is, visible or hidden. A block with no data in the source stays
untouched: name it in the reply. Never invent data: if a page does not give it, say so.
A new state in a component set is made with h.addVariant(source, {{State: "Disabled"}}),
never with clone(), which cuts the links to the component properties. Before you change a
set, read componentPropertyDefinitions and the componentPropertyReferences of every variant.
After it, check that every variant has the same links, new variants too, and that instances
kept their settings. Keep existing properties: do not delete and create them again.
"""

# The chat language, from the plugin settings: Claude's replies and the bridge's own notes.
# A message without lang keeps the file's last one (uk at first).
LANGS = ("uk", "en")
TEXTS = {
    "uk": {
        "reply": "Reply in Ukrainian.",
        "lang_switched": "(Мову чату змінено на українську. Reply in Ukrainian from this message on, "
                         "even if the talk so far was in another language. Відповідай українською.)",
        "disk": "Не можу зберегти історію чату на диск. Перевір місце на диску і права на папку.",
        "died": "Claude Code зупинився (код {code}). {tail}",
        "compacting": "Стискаю розмову",
        "compacted": "Розмову стиснуто. Далі Claude працює з її коротким підсумком.",
        "cleared": "Почав нову розмову. {agent} не бачить попередні повідомлення.",
        "no_claude": "Не знайшов Claude Code ({cmd}). Встанови claude і увійди в нього в терміналі.",
        "no_start": "Не вдалося запустити Claude Code: {e}",
        "broken": "Щось пішло не так у чаті. {e}",
        "lost": "Стару розмову не знайдено. Почав нову.",
        "bridge_down": "Міст зупинився, поки Claude працював. Відповідь перервано. "
                       "Надішли повідомлення ще раз.",
        "photo_dropped": "Фото не додано. Файл завеликий або пошкоджений.",
        "photos_dropped": "Фото не додано: {n}. Файли завеликі або пошкоджені.",
        "terminal": "Команда /{cmd} працює лише в терміналі. Тут її не запустити.",
        "locked": "Команда /{cmd} тут вимкнена. Модель і зусилля вибери в налаштуваннях.",
        "switched": "Тепер відповідає {provider}. Модель {model}.",
        "no_provider": "Не знайшов Claude Code, Codex чи Antigravity на комп'ютері з мостом. "
                       "Встанови один із них і увійди в нього в терміналі.",
        "agent_refused": "Команда /{cmd} працює лише з Claude Code. У {agent} її немає.",
        "agent_died": "{agent} зупинився (код {code}). {tail}",
        "agent_error": "{agent} повернув помилку.",
        "agy_login": "Antigravity не увійшов в акаунт. Відкрий термінал на комп'ютері з мостом "
                     "і виконай agy login. Потім надішли повідомлення ще раз.",
        "agy_photos": "Фото від дизайнера лежать у файлах. Відкрий їх інструментом перегляду файлів:",
        "agent_no_start": "Не вдалося запустити {agent}: {e}",
        "unknown": "Команди /{cmd} немає. Набери / і вибери команду зі списку.",
        "question": "Питання {n}. {q}",
        "answer_to": "[Відповідь на твоє питання: {q}]\n",
        "quoted": "[Цитата з чату]\n{q}\n\n",
        "selected": "[Виділено у Figma, сторінка {page}]\n{q}\n\n",
        "selected_more": "і ще {n}",
    },
    "en": {
        "reply": "Reply in English.",
        "lang_switched": "(The chat language is now English. Reply in English from this message on, "
                         "even if the talk so far was in another language.)",
        "disk": "Cannot save the chat history to disk. Check the free space and the folder rights.",
        "died": "Claude Code stopped (code {code}). {tail}",
        "compacting": "Compacting the conversation",
        "compacted": "The conversation is compacted. Claude now works from its short summary.",
        "cleared": "Started a new conversation. {agent} does not see the earlier messages.",
        "no_claude": "Claude Code ({cmd}) is not found. Install claude and log in to it in a terminal.",
        "no_start": "Could not start Claude Code: {e}",
        "broken": "Something went wrong in the chat. {e}",
        "lost": "The old conversation is not found. Started a new one.",
        "bridge_down": "The bridge stopped while Claude was working. The reply is cut off. "
                       "Send the message again.",
        "photo_dropped": "The photo is not added. The file is too big or broken.",
        "photos_dropped": "Photos not added: {n}. The files are too big or broken.",
        "terminal": "The /{cmd} command only works in the terminal. You cannot run it here.",
        "locked": "The /{cmd} command is off here. Pick the model and the effort in the settings.",
        "switched": "Now {provider} answers. The model is {model}.",
        "no_provider": "Claude Code, Codex or Antigravity is not found on the bridge computer. "
                       "Install one of them and log in to it in a terminal.",
        "agent_refused": "The /{cmd} command only works with Claude Code. {agent} does not have it.",
        "agent_died": "{agent} stopped (code {code}). {tail}",
        "agent_error": "{agent} returned an error.",
        "agy_login": "Antigravity is not logged in. Open a terminal on the bridge computer "
                     "and run agy login. Then send the message again.",
        "agy_photos": "The designer's photos are in files. Open them with your file viewing tool:",
        "agent_no_start": "Could not start {agent}: {e}",
        "unknown": "There is no /{cmd} command. Type / and pick a command from the list.",
        "question": "Question {n}. {q}",
        "answer_to": "[Answer to your question: {q}]\n",
        "quoted": "[Quote from the chat]\n{q}\n\n",
        "selected": "[Selected in Figma, page {page}]\n{q}\n\n",
        "selected_more": "and {n} more",
    },
}


def tr(lang, key, **kw):
    """A bridge text in the chat language (uk when unknown)."""
    return TEXTS.get(lang, TEXTS["uk"])[key].format(**kw)


def reset():
    """Forget all in-memory state. DATA_DIR stays (a restart keeps the history)."""
    global _FOUND
    SESSIONS.clear()
    TABS.clear()
    CLOSING.clear()
    _FOUND = None
    _MODELS.clear()


def valid_doc(doc):
    return isinstance(doc, str) and bool(DOC_RE.match(doc))


# ─── pure helpers ─────────────────────────────────────────────────────────

def parse_reply(text):
    """Take ```actions / ```choice / ```questions blocks out of a reply.

    Returns (clean_text, actions, questions, pick). One item per line, at most 4 actions.
    pick is "one" when the actions are a choice (either-or), else None: next steps, any
    number of them. With both blocks the choice wins, as the steps depend on it.
    """
    found = {"actions": [], "choice": [], "questions": []}

    def take(m):
        items = [x.strip() for x in m.group(2).splitlines() if x.strip()]
        found[m.group(1)].extend(items)
        return ""

    clean = BLOCK_RE.sub(take, text or "")
    actions, questions = found["choice"] or found["actions"], found["questions"]
    if not actions and not questions:
        return text, [], [], None
    return clean.strip(), actions[:4], questions[:10], "one" if found["choice"] else None


# What Claude Code reports, in words the designer understands (uk, en). Matched first by the
# error kind (the assistant event's `error`, or the result subtype), then by the text.
ERRORS = [
    ("authentication_failed", r"log ?in|api key|oauth|authenticat",
     "Claude Code не увійшов в акаунт. Відкрий термінал на комп'ютері з мостом. "
     "Запусти claude і виконай /login.",
     "Claude Code is not logged in. Open a terminal on the bridge computer. "
     "Run claude and type /login."),
    ("rate_limit", r"limit", "Ліміт підписки Claude вичерпано. Спробуй пізніше.",
     "The Claude subscription limit is used up. Try again later."),
    ("billing_error", r"credit|billing", "Проблема з оплатою Claude. Перевір підписку в акаунті.",
     "There is a Claude billing problem. Check the subscription in your account."),
    ("server_error", r"overloaded|api error: 5\d\d",
     "Сервер Claude зараз не відповідає. Спробуй ще раз за хвилину.",
     "The Claude server does not answer now. Try again in a minute."),
    ("invalid_request", r"prompt is too long", "Claude не прийняв запит.",
     "Claude did not accept the request."),
    ("error_max_turns", None, "Claude зробив забагато кроків і зупинився. Напиши, щоб він продовжив.",
     "Claude took too many steps and stopped. Ask it to go on."),
]
GENERIC_ERROR = "Claude Code повернув помилку."
GENERIC_ERROR_EN = "Claude Code returned an error."
LOST_SESSION = "No conversation found"


def error_text(kind, raw, lang="uk"):
    """A line for a Claude Code error in the chat language, with the original text as the detail line."""
    raw = (raw or "").strip()
    i = 3 if lang == "en" else 2
    line = next((e[i] for e in ERRORS if kind and e[0] == kind), None)
    if line is None:
        line = next((e[i] for e in ERRORS if e[1] and raw and re.search(e[1], raw, re.I)),
                    GENERIC_ERROR_EN if lang == "en" else GENERIC_ERROR)
    return f"{line}\n{raw}" if raw else line


def _basename(p):
    return re.split(r"[\\/]", str(p).rstrip("\\/"))[-1] if p else ""


def activity_line(block):
    """One short line for a tool call, for the activity strip."""
    name = str(block.get("name") or "tool")
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    if name == "Bash":
        line = inp.get("description") or f"Bash: {inp.get('command', '')}"
    elif inp.get("file_path") or inp.get("notebook_path"):
        line = f"{name} {_basename(inp.get('file_path') or inp.get('notebook_path'))}"
    else:
        line = name
    line = " ".join(line.split())
    return line if len(line) <= 120 else line[:119] + "…"


# ─── storage ──────────────────────────────────────────────────────────────

def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _sessions_file(provider="claude"):
    """claude keeps the old sessions.json; the others use sessions-<provider>.json."""
    return DATA_DIR / ("sessions.json" if provider == "claude" else f"sessions-{provider}.json")


def _sessions(provider="claude"):
    data = _read_json(_sessions_file(provider), {})
    return data if isinstance(data, dict) else {}


def _save_session_id(key, sid, provider="claude"):
    data = _sessions(provider)
    if data.get(key) != sid:
        if sid is None:
            data.pop(key, None)
        else:
            data[key] = sid
        try:
            _write_json(_sessions_file(provider), data)
        except OSError as e:     # the chat goes on; only a restart forgets the session
            print(f"[chat] cannot save {_sessions_file(provider).name}: {e!r}", file=sys.stderr, flush=True)


def _uploads():
    return DATA_DIR / "uploads"


def _commands_file():
    return DATA_DIR / "commands.json"


def _command(c):
    return {"name": c["name"], "description": str(c.get("description") or ""),
            "hint": str(c.get("hint") or c.get("argumentHint") or ""),
            "aliases": [a for a in (c.get("aliases") or []) if isinstance(a, str) and NAME_RE.match(a)]}


def known_commands():
    """Claude's own list from its last start, or None if it never ran here."""
    data = _read_json(_commands_file(), None)
    if not isinstance(data, dict) or not isinstance(data.get("commands"), list):
        return None
    return [c for c in data["commands"] if isinstance(c, dict) and isinstance(c.get("name"), str)]


def commands():
    """Slash commands for the popup: [{name, description, hint, aliases}]."""
    listed = known_commands() or [_command(c) for c in FALLBACK_COMMANDS]
    return [c for c in listed if c["name"] not in LOCKED_COMMANDS]


def _merge_commands(listed):
    """Store Claude's list. listed: names (init) or {name, description, ...} (commands_changed).

    Returns True when the stored list changed."""
    old = known_commands() or []
    by_name = {c["name"]: c for c in old}
    new = []
    for item in listed or []:
        c = item if isinstance(item, dict) else {"name": item}
        name = c.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            continue
        if isinstance(item, dict):
            new.append(_command(c))
        else:
            new.append(by_name.get(name) or _command(c))
    if not new or new == old:
        return False
    _write_json(_commands_file(), {"commands": new})
    return True


def slash_command(text):
    """'/name args' -> 'name' (lower case), anything else -> None."""
    m = SLASH_RE.match(text or "")
    return m.group(1).lower() if m else None


def _is_known(name, cmds):
    return any(name == c["name"].lower() or name in [a.lower() for a in c.get("aliases") or []]
               for c in cmds)


# ─── providers: Claude Code, Codex, Antigravity ───────────────────────────

PROVIDER_NAMES = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
PROVIDER_IDS = ("claude", "codex", "antigravity")
CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
CLAUDE_MODELS = [
    {"id": "opus", "name": "Opus", "efforts": CLAUDE_EFFORTS, "default_effort": "medium"},
    {"id": "sonnet", "name": "Sonnet", "efforts": CLAUDE_EFFORTS, "default_effort": "medium"},
    {"id": "haiku", "name": "Haiku", "efforts": ["low", "medium", "high"], "default_effort": "medium"},
]
DEFAULT_EFFORT = "medium"
LOST_THREAD = "no rollout found"     # codex exec resume with a thread it does not have
AGY_LOST = re.compile(r"conversation .*not found", re.I)      # agy --conversation, the same
AGY_LOGIN = re.compile(r"authentication (failed|required)|not signed in|please sign in|agy login", re.I)
AGY_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
# What agy sets for the commands it runs. A bridge started from Antigravity must not pass them on.
AGY_MARKERS = ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_TRAJECTORY_ID",
               "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_LS_VERSION", "ANTIGRAVITY_CSRF_TOKEN",
               "ANTIGRAVITY_SOURCE_METADATA", "ANTIGRAVITY_AGENTAPI_EXE")


def _which(cmd, env):
    # env None: the bridge's own PATH (a one-argument call, which tests may stub).
    return shutil.which(cmd) if env is None else shutil.which(cmd, path=env.get("PATH") or "")


def _given(cmd, env):
    """A command set by FIGMOSHA_CLAUDE / FIGMOSHA_CODEX / FIGMOSHA_AGY (or a test): used as is, or None."""
    if cmd and (_which(cmd[0], env) or Path(cmd[0]).is_file()):
        return list(cmd)
    return None


def _version_key(name):
    try:
        return tuple(int(x) for x in name.split("."))
    except ValueError:
        return None


# Homebrew on Apple Silicon and on Intel. A Mac bridge started from launchd or a Figma-launched
# shell has only /usr/bin:/bin:/usr/sbin:/sbin on PATH, so these are looked at by hand.
BREW_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def _file(p):
    return str(p) if p.is_file() else None


def _home_claude(cmd, home=None):
    """The native installer puts claude in ~/.local/bin, which a service's PATH may lack."""
    names = (cmd,) if cmd == "codex" else (cmd + ".exe", cmd)
    for name in names:
        found = _file((home or Path.home()) / ".local" / "bin" / name)
        if found:
            return found
    return None


def _newest(paths, version):
    """The newest of paths that are files, by the numeric version version(path) gives."""
    best = None
    for p in paths:
        key = _version_key(version(p))
        if key is not None and p.is_file() and (best is None or key > best[0]):
            best = (key, p)
    return str(best[1]) if best else None


def _extra_dirs(home=None):
    """Folders a minimal PATH misses: Homebrew, then the npm folders in the home."""
    home = home or Path.home()
    dirs = [Path(d) for d in BREW_DIRS] + [home / ".npm-global" / "bin", home / ".volta" / "bin"]
    return dirs, home / ".nvm" / "versions" / "node"


def _extra_agent(cmd, home=None):
    """cmd in Homebrew, ~/.npm-global/bin, ~/.volta/bin, then the newest nvm node, or None."""
    dirs, nvm = _extra_dirs(home)
    for d in dirs:
        found = _file(d / cmd)
        if found:
            return found
    return _newest(nvm.glob("v*/bin/" + cmd), lambda p: p.parent.parent.name[1:])


def _app_claude(env, home=None):
    """The copy of claude inside the Claude desktop app, newest version first.
    Windows: under LOCALAPPDATA. macOS: under ~/Library/Application Support/Claude."""
    local = env.get("LOCALAPPDATA")
    if local:
        found = _newest(Path(local).glob("Claude-Data/claude_*/claude-code/*/*/claude.exe"),
                        lambda p: p.parent.parent.name)
        if found:
            return found
    mac = (home or Path.home()) / "Library" / "Application Support" / "Claude" / "claude-code"
    copies = [(p, p.parents[3].name) for p in mac.glob("*/claude.app/Contents/MacOS/claude")]
    copies += [(p, p.parent.name) for p in mac.glob("*/claude")]
    ver = dict((str(p), v) for p, v in copies)
    return _newest([p for p, _ in copies], lambda p: ver[str(p)])


def _path_with(env, exe):
    """A copy of env with the agent's folder at the end of PATH, so a script it runs
    (an npm codex: #!/usr/bin/env node) finds what sits next to it. Windows: unchanged."""
    out = dict(env)
    if os.name == "nt":
        return out
    folder = str(Path(exe).parent)
    parts = [x for x in (out.get("PATH") or "").split(os.pathsep) if x]
    if folder not in parts:
        out["PATH"] = os.pathsep.join(parts + [folder])
    return out


def find_claude(env=None, home=None):
    """The argv that runs Claude Code here, or None when it is not found."""
    cmd = list(CLAUDE_CMD)
    if not cmd or cmd[0] != "claude":
        return _given(cmd, env)
    e = os.environ if env is None else env
    exe = (_which("claude", env) or _home_claude("claude", home) or _extra_agent("claude", home)
           or _app_claude(e, home))
    return [exe] + cmd[1:] if exe else None


def find_codex(env=None, home=None):
    """The argv that runs Codex here, or None. npm on Windows: the native exe, node, then the .cmd."""
    cmd = list(CODEX_CMD)
    if not cmd or cmd[0] != "codex":
        return _given(cmd, env)
    e = os.environ if env is None else env
    exe = _which("codex", env)
    if exe and Path(exe).suffix.lower() in (".cmd", ".bat", ".ps1"):
        # The npm shim on Windows PATH. A batch file gets its arguments through cmd.exe,
        # which breaks the quotes in developer_instructions, and a stop cannot reach the
        # native child. So run what the shim runs, from the npm folder it sits in.
        return _npm_codex(Path(exe).parent, e, env) or [exe] + cmd[1:]
    exe = exe or _home_claude("codex", home) or _extra_agent("codex", home)
    if exe:
        return [exe] + cmd[1:]
    if e.get("APPDATA"):
        return _npm_codex(Path(e["APPDATA"]) / "npm", e, env, shim=True)
    return None


def _npm_codex(npm, e, env, shim=False):
    """Codex in an npm global folder: the native exe, else node codex.js, else (shim) cmd /c codex.cmd."""
    extra = list(CODEX_CMD)[1:]
    pkg = npm / "node_modules" / "@openai" / "codex"
    native = sorted(p for p in pkg.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe")
                    if p.is_file())
    if native:
        return [str(native[0])] + extra
    js, node = pkg / "bin" / "codex.js", _which("node", env)
    if js.is_file() and node:
        return [node, str(js)] + extra
    if shim and (npm / "codex.cmd").is_file():
        return [e.get("COMSPEC") or "cmd.exe", "/c", str(npm / "codex.cmd")] + extra
    return None


def find_agy(env=None, home=None):
    """The argv that runs the Antigravity CLI here, or None."""
    cmd = list(AGY_CMD)
    if not cmd or cmd[0] != "agy":
        return _given(cmd, env)
    e = os.environ if env is None else env
    exe = _which("agy", env) or _home_claude("agy", home) or _extra_agent("agy", home)
    if not exe and e.get("LOCALAPPDATA"):       # the Windows installer's folder
        exe = _file(Path(e["LOCALAPPDATA"]) / "agy" / "bin" / "agy.exe")
    return [exe] + cmd[1:] if exe else None


def detect_providers(env=None, home=None):
    """The agents found on this computer: [{id, name, path}], Claude Code first."""
    out = []
    for pid, find in (("claude", find_claude), ("codex", find_codex), ("antigravity", find_agy)):
        argv = find(env=env, home=home)
        if argv:
            out.append({"id": pid, "name": PROVIDER_NAMES[pid], "path": argv[0]})
    return out


def _codex_home():
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))


def _codex_config_model():
    """`model = "..."` at the top of the Codex config.toml, or None."""
    try:
        text = (_codex_home() / "config.toml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):        # a table: the top-level keys are over
            return None
        m = re.match(r"""^model\s*=\s*["']([^"']+)["']""", line)
        if m:
            return m.group(1)
    return None


def _codex_items(data):
    models = data.get("models") if isinstance(data, dict) else None
    out = []
    for m in models if isinstance(models, list) else []:
        if not isinstance(m, dict) or m.get("visibility") != "list" or not isinstance(m.get("slug"), str):
            continue
        levels = m.get("supported_reasoning_levels") or []
        efforts = [x.get("effort") for x in levels if isinstance(x, dict) and isinstance(x.get("effort"), str)]
        if not efforts:
            continue
        prio = m.get("priority") if isinstance(m.get("priority"), (int, float)) else 1e9
        default = m.get("default_reasoning_level")
        out.append((prio, {"id": m["slug"], "name": str(m.get("display_name") or m["slug"]),
                           "efforts": efforts,
                           "default_effort": default if default in efforts else efforts[0]}))
    out.sort(key=lambda x: x[0])
    return [m for _, m in out]


def _codex_models(argv):
    """`codex debug models`, else ~/.codex/models_cache.json, else the config model alone."""
    import subprocess
    items = []
    try:
        r = subprocess.run(argv + ["debug", "models"], capture_output=True, timeout=20,
                           cwd=str(WORKDIR), env=_agent_env())
        items = _codex_items(json.loads(r.stdout.decode("utf-8", "replace")))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    if not items:
        items = _codex_items(_read_json(_codex_home() / "models_cache.json", None))
    if not items:
        model = _codex_config_model()
        if model:
            items = [{"id": model, "name": model, "efforts": ["low", "medium", "high"],
                      "default_effort": DEFAULT_EFFORT}]
    return items


def _agy_items(text):
    """`agy models` lines, "<slug>\\t<Name> (<Effort>)", one model item for all efforts of a name.
    The effort is the end of the slug. A slug without one gives a model with no efforts."""
    items = {}
    for line in text.splitlines():
        slug, tab, name = line.partition("\t")
        slug, name = slug.strip(), name.strip()
        if not tab or not NAME_RE.match(slug):
            continue
        base, _, effort = slug.rpartition("-")
        if not base or effort not in AGY_EFFORTS:
            base, effort = slug, None
        else:
            name = re.sub(r"\s*\([^()]*\)$", "", name)
        item = items.setdefault(base, {"id": base, "name": name or base, "efforts": []})
        if effort and effort not in item["efforts"]:
            item["efforts"].append(effort)
    for m in items.values():
        m["efforts"].sort(key=AGY_EFFORTS.index)
        m["default_effort"] = (DEFAULT_EFFORT if DEFAULT_EFFORT in m["efforts"] or not m["efforts"]
                               else m["efforts"][0])
    return list(items.values())


def _agy_models(argv):
    """`agy models` (it asks the server), else the list from the last time it worked.
    Empty before the first login."""
    import subprocess
    cache = DATA_DIR / "models-antigravity.json"
    items = []
    try:
        r = subprocess.run(argv + ["models"], capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
                           cwd=str(WORKDIR), env=_agent_env())
        items = _agy_items(r.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError):
        pass
    if items:
        try:
            _write_json(cache, items)
        except OSError:
            pass
        return items
    old = _read_json(cache, [])
    return old if isinstance(old, list) else []


def providers():
    """The bridge's copy of detect_providers(): found at first use, again on recheck()."""
    global _FOUND
    if _FOUND is None:
        found = detect_providers()
        models = {}
        for p in found:
            models[p["id"]] = ([dict(m) for m in CLAUDE_MODELS] if p["id"] == "claude"
                               else _codex_models(find_codex() or list(CODEX_CMD)) if p["id"] == "codex"
                               else _agy_models(find_agy() or list(AGY_CMD)))
        _FOUND = found
        _MODELS.clear()
        _MODELS.update(models)
    return _FOUND


def recheck():
    """Look for the agents again (the plugin's Check again button)."""
    global _FOUND
    _FOUND = None
    providers()
    return settings_state()


def models_of(provider):
    providers()
    return _MODELS.get(provider) or []


def _model(provider, model):
    return next((m for m in models_of(provider) if m["id"] == model), None)


def _model_efforts(provider, model):
    return (_model(provider, model) or {}).get("efforts") or []


def model_name(provider, model):
    m = _model(provider, model)
    return m["name"] if m else str(model)


def _default_model(provider):
    if provider == "claude":
        return "opus"
    listed = [m["id"] for m in models_of(provider)]
    want = _codex_config_model() if provider == "codex" else None
    return want if want in listed else (listed[0] if listed else None)


def _effort_for(provider, model, want=DEFAULT_EFFORT):
    m = _model(provider, model)
    efforts = m["efforts"] if m else []
    if want in efforts:
        return want
    if DEFAULT_EFFORT in efforts:
        return DEFAULT_EFFORT
    return (m or {}).get("default_effort") or (efforts[0] if efforts else DEFAULT_EFFORT)


def _settings_file():
    return DATA_DIR / "settings.json"


def _first_pick(ids):
    """No settings yet: the agent that installed Figmosha, when both are found."""
    if len(ids) == 1:
        return ids[0]
    if os.environ.get("CODEX_THREAD_ID") and "codex" in ids:
        return "codex"
    if os.environ.get("ANTIGRAVITY_AGENT") and "antigravity" in ids:
        return "antigravity"
    return "claude" if "claude" in ids else ids[0]


def _save_settings(cfg, raw):
    data = dict(raw) if isinstance(raw, dict) else {}
    data.update(cfg)
    if data == raw:
        return
    try:
        _write_json(_settings_file(), data)
    except OSError as e:
        print(f"[chat] cannot save settings.json: {e!r}", file=sys.stderr, flush=True)


def settings():
    """{provider, model, effort} for the next turn of every file.

    A missing file gets the default (and is written once an agent is found). A saved
    provider that is gone falls back to the first found one, with its default model."""
    ids = [p["id"] for p in providers()]
    raw = _read_json(_settings_file(), None)
    raw = raw if isinstance(raw, dict) else None
    if not ids:
        return {"provider": "claude", "model": "opus", "effort": DEFAULT_EFFORT}
    if raw is not None and raw.get("provider") in ids:
        prov = raw["provider"]
        model = raw.get("model") if _model(prov, raw.get("model")) else _default_model(prov)
        effort = _effort_for(prov, model, raw.get("effort"))
    else:
        prov = _first_pick(ids) if raw is None or "provider" not in raw else ids[0]
        model = _default_model(prov)
        effort = _effort_for(prov, model)
    cfg = {"provider": prov, "model": model, "effort": effort}
    if raw is None or raw.get("provider") in ids or "provider" not in raw:
        _save_settings(cfg, raw)      # a saved agent that is gone for now keeps its file entry
    return cfg


def settings_state():
    """What the settings page needs: {ok, providers, settings, models} (found providers only)."""
    found = providers()
    cfg = settings()
    return {"ok": True, "settings": cfg,
            "providers": [dict(p, model=_default_model(p["id"]), models=models_of(p["id"])) for p in found],
            "models": {p["id"]: models_of(p["id"]) for p in found}}


def set_settings(body):
    """Change the provider, model or effort. Returns (status, json); nothing changes on 400."""
    if not isinstance(body, dict):
        body = {}
    for k in ("provider", "model", "effort"):
        if body.get(k) is not None and not isinstance(body[k], str):
            return 400, {"ok": False, "error": f"'{k}' must be a string"}
    ids = [p["id"] for p in providers()]
    cur = settings()
    prov = body.get("provider") or cur["provider"]
    if prov not in ids:
        return 400, {"ok": False, "error": f"provider {prov!r} is not found on this computer"}
    changed = prov != cur["provider"]
    if body.get("model") is not None:
        if not _model(prov, body["model"]):
            return 400, {"ok": False, "error": f"{PROVIDER_NAMES[prov]} has no model {body['model']!r}"}
        model = body["model"]
    else:
        model = _default_model(prov) if changed else cur["model"]
    if body.get("effort") is not None:
        if body["effort"] not in (_model(prov, model) or {"efforts": []})["efforts"]:
            return 400, {"ok": False, "error": f"model {model!r} has no effort {body['effort']!r}"}
        effort = body["effort"]
    else:
        effort = _effort_for(prov, model, DEFAULT_EFFORT if changed else cur["effort"])
    raw = _read_json(_settings_file(), None)
    _save_settings({"provider": prov, "model": model, "effort": effort},
                   raw if isinstance(raw, dict) else None)
    return 200, settings_state()


def commands_for(provider):
    return [dict(c) for c in CLEAR_ONLY] if provider != "claude" else commands()


def _agent_env(name="", doc=None, agent="chat"):
    """The bridge env for an agent: no markers of an agent the bridge itself runs in."""
    env = dict(os.environ)
    for k in ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_CI") + AGY_MARKERS:
        env.pop(k, None)
    if doc is not None:
        env.update({"FIGMOSHA_TARGET": doc, "FIGMOSHA_AGENT": agent,
                    "FIGMOSHA_FILE": name, "PYTHONIOENCODING": "utf-8"})
    return env


# ─── session ──────────────────────────────────────────────────────────────

class Session:
    """The agent and the history of one chat tab."""

    def __init__(self, doc, tab=FIRST_TAB):
        self.doc = doc              # the Figma file: the agent's target, and whose windows see the events
        self.tab = tab
        self.key = tab_key(doc, tab)    # the name of this tab's data on disk
        self.closed = False         # the tab was closed: nothing is stored or sent any more
        self.proc = None
        self.busy = False
        self.stopping = False
        self.activity = []
        self.inbox = asyncio.Queue()
        self.worker = None
        self.reader = None
        self.turn = None            # future: the running turn has ended
        self.sent = False           # the turn's message reached Claude
        self.stderr = []
        self.api_error = None       # kind of the API error Claude Code reported in this turn
        self.lost = False           # --resume found no such session
        self.disk_warned = False
        self.session_id = _sessions().get(self.key)            # Claude Code's session
        self.thread_id = _sessions("codex").get(self.key)      # Codex's thread
        self.agy_id = _sessions("antigravity").get(self.key)   # Antigravity's conversation
        self.cproc = None           # the running codex or agy process (one per turn)
        self.running = None         # the provider of the running turn
        self.want = None            # (model, effort) for Claude, from the settings
        self.proc_key = None        # (lang, model, effort) the claude process was started with
        self.agent_error = None     # the last error event codex printed in this turn
        self.picked = False         # the worker took a message and has not finished it
        h = _read_json(self._history_file(), {})
        h = h if isinstance(h, dict) else {}
        msgs = h.get("messages") if isinstance(h.get("messages"), list) else []
        self.messages = [m for m in msgs if isinstance(m, dict) and type(m.get("id")) is int]
        top = max((m["id"] for m in self.messages), default=0) + 1
        nid = h.get("next_id")
        self.next_id = max(nid, top) if type(nid) is int else top
        self.lang = h.get("lang") if h.get("lang") in LANGS else "uk"
        # The language changed after the agent spoke: the next message tells it once (see send).
        self.lang_note = h.get("lang_note") is True
        # (provider, model) of the file's last turn, for the switch note. Older files: Claude on Opus.
        agent = h.get("agent")
        if isinstance(agent, list) and len(agent) == 2 and all(isinstance(x, str) for x in agent):
            self.last_agent = tuple(agent)
        elif any(m.get("from") == "claude" for m in self.messages):
            self.last_agent = ("claude", "opus")
        else:
            self.last_agent = None

    def _history_file(self):
        return DATA_DIR / "history" / f"{self.key}.json"

    def agent_name(self):
        """The name in the file's exec queue, so parallel tabs can be told apart."""
        title = (_tab(self.doc, self.tab) or {}).get("title")
        return f"chat: {title}" if title else "chat"

    def _remember(self, sid, provider="claude"):
        if not self.closed:
            _save_session_id(self.key, sid, provider)

    def save(self):
        if self.closed:
            return True
        try:
            data = {"next_id": self.next_id, "messages": self.messages, "lang": self.lang}
            if self.lang_note:
                data["lang_note"] = True
            if self.last_agent:
                data["agent"] = list(self.last_agent)
            _write_json(self._history_file(), data)
            return True
        except OSError as e:
            print(f"[chat] cannot save history of {self.key}: {e!r}", file=sys.stderr, flush=True)
            return False

    def state(self):
        st = settings_state()
        prov = st["settings"]["provider"]
        return {"ok": True, "doc": self.doc, "tab": self.tab, "messages": self.messages, "busy": self.busy,
                "activity": self.activity,
                "session": self._thread(prov),
                "commands": commands_for(prov), "lang": self.lang,
                "providers": st["providers"], "settings": st["settings"], "models": st["models"]}

    def _thread(self, provider):
        return {"codex": self.thread_id, "antigravity": self.agy_id}.get(provider, self.session_id)

    def _set_thread(self, provider, tid):
        """Keep (or with None drop) the codex thread or the agy conversation of this file."""
        if provider == "codex":
            self.thread_id = tid
        else:
            self.agy_id = tid
        self._remember(tid, provider)

    def set_lang(self, lang):
        """The plugin's language setting. Anything but uk or en is ignored."""
        if lang in LANGS and lang != self.lang:
            self.lang = lang
            # --resume keeps the old talk, and the agent follows its language more than
            # the system prompt. A chat with no agent reply yet needs no note.
            self.lang_note = any(m.get("from") not in ("me", "system") for m in self.messages)
            self.save()

    def t(self, key, **kw):
        return tr(self.lang, key, **kw)

    def find(self, mid):
        return next((m for m in self.messages if m["id"] == mid), None)

    async def push(self, event):
        if self.closed:
            return
        first = tab_list(self.doc)[0]["id"] == self.tab
        for ws, _ in _peers(self.doc):
            if first or ws in _TABBED:      # an older plugin has one chat: the first tab
                await _send_event(ws, self.doc, event, self.tab)

    async def add(self, frm, text, **extra):
        m = {"id": self.next_id, "from": frm, "text": text, "t": int(time.time())}
        m.update({k: v for k, v in extra.items() if v not in (None, [], "")})
        self.next_id += 1
        self.messages.append(m)
        if len(self.messages) > HISTORY_LIMIT:
            del self.messages[:-HISTORY_LIMIT]
        saved = self.save()
        await self.push({"kind": "message", "message": m})
        if not saved:
            await self.warn_disk()
        return m

    async def warn_disk(self):
        if not self.disk_warned:      # once: the chat still works, from memory
            self.disk_warned = True
            await self.add("system", self.t("disk"), error=True)

    async def set_busy(self, busy):
        if self.busy == busy:
            return
        self.busy = busy
        if not busy:
            self.activity = []
        await self.push({"kind": "busy", "busy": busy})
        if not self.closed:
            await broadcast_tabs(self.doc)

    # ── process ──

    def _argv(self):
        name = next((n for _, n in _peers(self.doc) if n), "") or ""
        argv = list(CLAUDE_CMD) + [
            "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--include-partial-messages", "--dangerously-skip-permissions",
            "--model", self._claude_want()[0], "--effort", self._claude_want()[1],
            "--append-system-prompt", SYSTEM_PROMPT.format(name=name or self.doc, reply=self.t("reply")),
        ]
        if self.session_id:
            argv += ["--resume", self.session_id]
        found = find_claude()
        if found:       # the found exe with the given extra args; else the bare name (FileNotFoundError)
            argv = found + argv[len(CLAUDE_CMD):]
        exe = argv[0]
        env = dict(os.environ)
        env.pop("CLAUDECODE", None)      # the bridge may itself run inside Claude Code
        env.update({"FIGMOSHA_TARGET": self.doc, "FIGMOSHA_AGENT": self.agent_name(),
                    "FIGMOSHA_FILE": name, "PYTHONIOENCODING": "utf-8"})
        return [exe] + argv[1:], _path_with(env, exe)

    def _claude_want(self):
        return self.want or ("opus", DEFAULT_EFFORT)

    def _claude_key(self):
        return (self.lang,) + tuple(self._claude_want())

    async def _start(self):
        argv, env = self._argv()
        self.stderr = []
        self.proc_key = self._claude_key()
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(WORKDIR), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024)
        self.reader = asyncio.create_task(self._read(self.proc))

    async def _write(self, obj):
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    def _end_turn(self, error=None):
        if self.turn is not None and not self.turn.done():
            self.turn.set_result(error)

    async def _read_stderr(self, proc):
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            self.stderr.append(line.decode("utf-8", "replace").rstrip())
            del self.stderr[:-20]

    async def _read(self, proc):
        err_task = asyncio.create_task(self._read_stderr(proc))
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:       # a line over the limit: skip it
                    continue
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                try:
                    await self._on_event(ev)
                except Exception as e:   # an odd event must not stop the reader
                    print(f"[chat] skipped event: {e!r}", file=sys.stderr, flush=True)
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            code = await proc.wait()
            try:
                await asyncio.wait_for(err_task, 2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            if self.proc is proc:
                self.proc = None
            if self.turn is not None and not self.turn.done():
                tail = "\n".join(self.stderr[-5:])
                if LOST_SESSION in tail:
                    self.lost = True
                self._end_turn(None if self.stopping
                               else self.t("died", code=code, tail=tail).strip())

    async def _on_event(self, ev):
        sid = ev.get("session_id")
        if sid and sid != self.session_id:
            self.session_id = sid
            self._remember(sid)
        t = ev.get("type")
        if t == "system":
            await self._on_system(ev)
        elif t == "stream_event":
            e = ev.get("event") or {}
            d = e.get("delta") or {}
            if e.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                await self.push({"kind": "delta", "text": d.get("text", "")})
        elif t == "assistant":
            if ev.get("is_api_error_message") or ev.get("error"):
                # Not logged in, limits, overload: the CLI's own English line. The
                # result that follows carries it; the designer gets it in Ukrainian.
                self.api_error = str(ev.get("error") or "") or None
                return
            for b in (ev.get("message") or {}).get("content") or []:
                if b.get("type") == "text" and b.get("text", "").strip():
                    clean, actions, questions, pick = parse_reply(b["text"])
                    await self.add("claude", clean, actions=actions, questions=questions, pick=pick)
                elif b.get("type") == "tool_use":
                    line = activity_line(b)
                    self.activity.append({"text": line, "t": int(time.time())})
                    del self.activity[:-ACTIVITY_LIMIT]
                    await self.push({"kind": "activity", "text": line})
        elif t == "result":
            err = None
            if ev.get("is_error") and not self.stopping:
                errs = ev.get("errors") if isinstance(ev.get("errors"), list) else []
                raw = ev.get("result") if isinstance(ev.get("result"), str) else ""
                raw = raw or "\n".join(str(x) for x in errs if x)
                if LOST_SESSION in raw:
                    self.lost = True
                sub = ev.get("subtype")
                kind = self.api_error or (sub if sub not in ("success", "error_during_execution") else None)
                err = error_text(kind, raw, self.lang)
            self.api_error = None
            self._end_turn(err)

    async def _on_system(self, ev):
        sub = ev.get("subtype")
        listed = (ev.get("slash_commands") if sub == "init"
                  else ev.get("commands") if sub == "commands_changed" else None)
        if isinstance(listed, list) and _merge_commands(listed):
            await self.push({"kind": "commands", "commands": commands()})
        elif sub == "status" and ev.get("status") == "compacting":
            line = self.t("compacting")
            self.activity.append({"text": line, "t": int(time.time())})
            await self.push({"kind": "activity", "text": line})
        elif sub == "compact_boundary":
            await self.add("system", self.t("compacted"))

    async def _new_session(self, provider="claude"):
        """/clear: forget that provider's session (and end Claude). The chat history stays."""
        if provider != "claude":
            self._set_thread(provider, None)
        else:
            await self._close_proc()
            self.session_id = None
            self._remember(None)
        await self.add("system", self.t("cleared", agent="Claude" if provider == "claude" else PROVIDER_NAMES[provider]))

    async def _close_proc(self):
        """End the process gently and wait for its reader. The session id stays."""
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if self.reader is not None:     # its last events must not bring the old id back
            try:
                await asyncio.wait_for(asyncio.shield(self.reader), 3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        self.proc = None

    async def _turn(self, content):
        """One turn: start Claude if needed, send, wait for the end. Returns the error or None."""
        if self.proc is not None and self.proc.returncode is None and self.proc_key != self._claude_key():
            # The language (system prompt), model and effort are fixed at start: restart, --resume keeps the talk.
            await self._close_proc()
        self.turn = asyncio.get_running_loop().create_future()
        self.sent = False
        self.lost = False
        self.api_error = None
        started = False
        try:
            if self.proc is None or self.proc.returncode is not None:
                await self._start()
            started = True
            if self.stopping:         # Stop can land while Claude is starting
                return None
            await self._write({"type": "user", "session_id": self.session_id or "",
                               "message": {"role": "user", "content": content},
                               "parent_tool_use_id": None})
            self.sent = True
            return await self.turn
        except FileNotFoundError as e:
            print(f"[chat] claude not found: {e!r} argv0={self._argv()[0][0]!r} cwd={WORKDIR}", file=sys.stderr, flush=True)
            return self.t("no_claude", cmd=CLAUDE_CMD[0])
        except (OSError, ConnectionError) as e:
            if started:   # it died under the write: its own result or stderr says more
                try:
                    return await asyncio.wait_for(asyncio.shield(self.turn), 5)
                except asyncio.TimeoutError:
                    pass
            return self.t("no_start", e=e)
        except Exception as e:        # never leave the chat busy
            print(f"[chat] turn failed: {e!r}", file=sys.stderr, flush=True)
            return self.t("broken", e=e)
        finally:
            self.turn = None

    async def _forget_session(self):
        """--resume found nothing: end that process and start the next one fresh."""
        if self.running != "claude":
            self._set_thread(self.running, None)
            return
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        if self.reader:
            try:
                await asyncio.wait_for(asyncio.shield(self.reader), 5)
            except asyncio.TimeoutError:
                pass
        self.proc = None
        self.session_id = None
        self._remember(None)

    async def _agent_turn(self, job, cfg):
        """One turn on the provider of the settings at the time the turn starts."""
        prov, model = cfg["provider"], cfg["model"]
        self.running = prov
        if prov != "claude":
            if self.proc is not None:      # Claude waits idle; --resume brings it back later
                await self._close_proc()
            return await self._one_shot_turn(job, model, cfg["effort"])
        self.want = (model, cfg["effort"])
        return await self._turn(job.content)

    async def _turn_settings(self):
        """settings() for the turn that starts. Antigravity lists its models only after a login:
        with none known, ask again. Still none: None (say how to log in)."""
        cfg = settings()
        if cfg["provider"] != "antigravity" or cfg["model"]:
            return cfg
        items = await asyncio.to_thread(_agy_models, find_agy() or list(AGY_CMD))
        if not items:
            return None
        _MODELS["antigravity"] = items
        await broadcast_settings()
        return settings()

    async def _note_switch(self, cfg):
        now = (cfg["provider"], cfg["model"])
        if self.last_agent == now:
            return
        was, self.last_agent = self.last_agent, now
        if was is None:               # a file's first turn: nothing to compare with
            self.save()
            return
        await self.add("system", self.t("switched", provider=PROVIDER_NAMES[now[0]],
                                         model=model_name(*now)))

    async def _run(self):
        while True:
            job = await self.inbox.get()
            self.picked = True
            if isinstance(job, _Clear):
                if not self.stopping:
                    await self._new_session(job.provider)
                self.picked = False
                self.stopping = False
                if self.inbox.empty():
                    await self.set_busy(False)
                continue
            if not providers():
                error = self.t("no_provider")
            else:
                cfg = await self._turn_settings()
                error = None
                if cfg is None:
                    error = self.t("agy_login")
                elif not self.stopping:
                    await self._note_switch(cfg)
                    if not self.stopping:
                        error = await self._agent_turn(job, cfg)
                if self.lost and not self.stopping:
                    await self._forget_session()
                    await self.add("system", self.t("lost"))
                    error = await self._agent_turn(job, cfg)
            self.running = None
            self.picked = False
            if error:
                await self.add("system", error, error=True)
            self.stopping = False     # stop() emptied the inbox: what is there now came after it
            if self.inbox.empty():
                await self.set_busy(False)
            else:
                self.activity = []

    def ensure_worker(self):
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run())

    async def stop(self):
        if not self.busy:
            return
        self.stopping = True
        while not self.inbox.empty():   # Esc: queued messages are not sent either
            self.inbox.get_nowait()
        turn = self.turn
        if turn is None and not self.picked:   # nothing picked up yet: just go idle
            self.stopping = False
            await self.set_busy(False)
            return
        if turn is None:              # picked up, not started: the worker skips it
            return
        if turn.done() or not self.sent:   # not sent yet: the worker skips it
            return
        if self.running != "claude":       # one process per turn: end it
            await self._stop_one_shot(turn)
            return
        try:
            await self._write({"type": "control_request", "request_id": uuid.uuid4().hex,
                               "request": {"subtype": "interrupt"}})
        except Exception:
            pass
        try:
            await asyncio.wait_for(asyncio.shield(turn), STOP_GRACE)
        except asyncio.TimeoutError:
            proc = self.proc
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(asyncio.shield(turn), 5)
            except asyncio.TimeoutError:
                self._end_turn(None)

    # ── codex and antigravity: one process per turn ──

    def _codex_argv(self, job, model, effort):
        name = next((n for _, n in _peers(self.doc) if n), "") or ""
        prompt = SYSTEM_PROMPT.format(name=name or self.doc, reply=self.t("reply"))
        base = find_codex() or list(CODEX_CMD)
        argv = base + ["exec"] + (["resume"] if self.thread_id else [])
        for path in job.files:        # first: -i takes several values, so it must not touch the thread id
            argv += ["-i", path]
        argv += ["--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
                 "-m", model, "-c", f"model_reasoning_effort={effort}",
                 "-c", "developer_instructions=" + json.dumps(prompt)]
        if self.thread_id:
            argv.append(self.thread_id)
        argv.append("-")
        return argv, _path_with(_agent_env(name, self.doc, self.agent_name()), argv[0]), job.prompt

    def _agy_argv(self, job, model, effort):
        """--no-server: a shared agy server would run the commands with its own env, not FIGMOSHA_*."""
        name = next((n for _, n in _peers(self.doc) if n), "") or ""
        argv = (find_agy() or list(AGY_CMD)) + [
            "--input-format", "stream-json", "--output-format", "stream-json", "--no-server",
            "--dangerously-skip-permissions", "--disable-slash-commands",
            "--model", f"{model}-{effort}" if effort in _model_efforts("antigravity", model) else model]
        text = job.prompt
        if job.files:       # agy takes text only: it opens the photos itself
            text = "\n".join([text, "", self.t("agy_photos")] + job.files).strip()
        if self.agy_id:
            argv += ["--conversation", self.agy_id]
        else:               # no system prompt flag: the rules open the conversation
            rules = SYSTEM_PROMPT.format(name=name or self.doc, reply=self.t("reply"))
            text = f"<chat_rules>\n{rules}</chat_rules>\n\n{text}"
        line = json.dumps({"event": "user", "message": {"content": text}}, ensure_ascii=False) + "\n"
        return argv, _path_with(_agent_env(name, self.doc, self.agent_name()), argv[0]), line

    async def _one_shot_turn(self, job, model, effort):
        """Start codex or agy for one message, wait for the end. Returns the error or None."""
        self.turn = asyncio.get_running_loop().create_future()
        self.sent = False
        self.lost = False
        self.agent_error = None
        self.stderr = []
        agent = PROVIDER_NAMES[self.running]
        try:
            build = self._codex_argv if self.running == "codex" else self._agy_argv
            argv, env, stdin = build(job, model, effort)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, cwd=str(WORKDIR), env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024,
                    **_GROUP)
            except OSError as e:
                print(f"[chat] {agent} did not start: {e!r} argv0={argv[0]!r}", file=sys.stderr, flush=True)
                return self.t("agent_no_start", agent=agent, e=e)
            self.cproc = proc
            self.reader = asyncio.create_task(self._read_one_shot(proc))
            if self.stopping:         # Stop landed while it was starting
                await self._stop_one_shot(self.turn)
                return None
            self.sent = True          # from here a Stop ends the process (no gap during drain)
            try:
                proc.stdin.write(stdin.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
            except (OSError, ConnectionError):
                pass                  # it died at once: the reader reports the stderr
            return await self.turn
        except Exception as e:        # never leave the chat busy
            print(f"[chat] {agent} turn failed: {e!r}", file=sys.stderr, flush=True)
            return self.t("broken", e=e)
        finally:
            if self.reader is not None and self.cproc is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self.reader), 5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            self.cproc = None
            self.turn = None

    async def _stop_one_shot(self, turn):
        """Terminate the turn's process; kill it after STOP_GRACE. The turn ends with no line."""
        proc = self.cproc
        if proc is not None and proc.returncode is None:
            _signal_tree(proc, kill=False)
        try:
            await asyncio.wait_for(asyncio.shield(turn), STOP_GRACE)
            return
        except asyncio.TimeoutError:
            pass
        if proc is not None:          # the wrapper may be gone while its child still runs
            _signal_tree(proc, kill=True)
        try:
            await asyncio.wait_for(asyncio.shield(turn), 5)
        except asyncio.TimeoutError:
            self._end_turn(None)

    async def _read_one_shot(self, proc):
        agent = PROVIDER_NAMES[self.running]
        on_event = self._on_codex_event if self.running == "codex" else self._on_agy_event
        err_task = asyncio.create_task(self._read_stderr(proc))
        shown = {}                  # codex: item ids shown; agy: step -> its text so far
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:
                    continue
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                try:
                    await on_event(ev, shown)
                except Exception as e:
                    print(f"[chat] skipped {agent} event: {e!r}", file=sys.stderr, flush=True)
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            code = await proc.wait()
            try:
                await asyncio.wait_for(err_task, 2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            if self.turn is not None and not self.turn.done():
                tail = "\n".join(self.stderr[-5:])
                if LOST_THREAD in tail.lower() and self.thread_id:
                    self.lost = True
                if self.stopping or self.lost:
                    self._end_turn(None)
                elif self.agent_error:
                    self._end_turn(self.agent_error)
                else:
                    self._end_turn(self.t("agy_login") if agent == "Antigravity" and AGY_LOGIN.search(tail)
                                   else self.t("agent_died", agent=agent, code=code, tail=tail).strip())

    def _codex_error_text(self, raw):
        """The error line, with the API error code and message from codex's JSON when it has one."""
        raw = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        detail = raw.strip()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            e = data.get("error") if isinstance(data.get("error"), dict) else data
            parts = [str(e.get(k)) for k in ("code", "message") if e.get(k)]
            if parts:
                detail = ": ".join(parts)
        line = self.t("agent_error", agent="Codex")
        return f"{line}\n{detail}" if detail else line

    async def _show_activity(self, line):
        line = " ".join(str(line).split())
        line = line if len(line) <= 120 else line[:119] + "…"
        self.activity.append({"text": line, "t": int(time.time())})
        del self.activity[:-ACTIVITY_LIMIT]
        await self.push({"kind": "activity", "text": line})

    async def _on_codex_event(self, ev, shown):
        t = ev.get("type")
        if t == "thread.started":
            tid = ev.get("thread_id")
            if isinstance(tid, str) and tid and tid != self.thread_id:
                self._set_thread("codex", tid)
        elif t in ("item.started", "item.completed", "item.updated"):
            item = ev.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                return
            kind, iid = item["type"], item.get("id")
            if t == "item.completed" and kind == "agent_message":
                clean, actions, questions, pick = parse_reply(str(item.get("text") or ""))
                if clean.strip() or actions or questions:
                    await self.add("claude", clean, actions=actions, questions=questions, pick=pick, agent="codex")
            elif kind in ("agent_message", "error") or t == "item.updated":
                return                # a warning, or a part of a message: nothing to show
            elif iid is None or iid not in shown:
                if iid is not None:
                    shown[iid] = True
                await self._show_activity(codex_command(item.get("command"))
                                          if kind == "command_execution" else kind)
        elif t == "error":
            self.agent_error = self._codex_error_text(ev.get("message") or "")
        elif t == "turn.failed":
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            msg = err.get("message") or self.agent_error or ""
            self._end_turn(None if self.stopping else
                           (self._codex_error_text(msg) if msg else self.t("agent_error", agent="Codex")))
        elif t == "turn.completed":
            self._end_turn(None)

    async def discard(self):
        """The tab was closed: end the agent. Its last events are not stored or shown."""
        self.closed = True
        await self.stop()
        end = time.monotonic() + STOP_GRACE
        while self.busy and time.monotonic() < end:   # a process that is starting now must not be left behind
            await asyncio.sleep(0.02)
        await self.close()

    async def _on_agy_event(self, ev, steps):
        """init, step_update (a piece of text or a tool) and one result at the end."""
        kind = ev.get("event")
        body = ev.get(kind) if isinstance(kind, str) and isinstance(ev.get(kind), dict) else {}
        if kind == "init":
            cid = ev.get("conversation_id") or body.get("conversation_id")
            if isinstance(cid, str) and cid and cid != self.agy_id:
                self._set_thread("antigravity", cid)
        elif kind == "step_update":
            step, done = body.get("step_index"), body.get("state") == "DONE"
            if body.get("step_type") == "agent_response":
                piece = body.get("text_delta")
                if isinstance(piece, str) and piece:
                    steps[step] = steps.get(step, "") + piece
                    await self.push({"kind": "delta", "text": piece})
                if done:
                    await self._agy_message(steps.pop(step, ""), steps)
            elif body.get("step_type") == "tool" and step not in steps:
                steps[step] = ""
                await self._show_activity(agy_tool_line(body))
        elif kind == "result":
            status = body.get("status")
            if status == "SUCCESS":
                if not steps.get("said"):      # no text step came: the whole reply is here
                    await self._agy_message(str(body.get("response") or ""), steps)
                self._end_turn(None)
                return
            raw = str(body.get("error") or "").strip()
            if self.stopping:
                self._end_turn(None)
            elif self.agy_id and AGY_LOST.search(raw):
                self.lost = True
                self._end_turn(None)
            elif AGY_LOGIN.search(raw):
                self._end_turn(self.t("agy_login"))
            else:
                line = self.t("agent_error", agent="Antigravity")
                detail = raw or str(status or "")
                self._end_turn(f"{line}\n{detail[:300]}" if detail else line)

    async def _agy_message(self, text, steps):
        clean, actions, questions, pick = parse_reply(text.strip())
        if clean.strip() or actions or questions:
            steps["said"] = True
            await self.add("claude", clean, actions=actions, questions=questions, pick=pick, agent="antigravity")

    async def close(self):
        was_busy = self.busy
        for task in (self.worker,):
            if task:
                task.cancel()
        cproc = self.cproc
        if cproc is not None:
            if cproc.returncode is None:
                _signal_tree(cproc, kill=False)
                try:
                    await asyncio.wait_for(cproc.wait(), 2)
                except asyncio.TimeoutError:
                    pass
            _signal_tree(cproc, kill=True)
            await cproc.wait()
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if self.reader:
            try:
                await asyncio.wait_for(self.reader, 2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        if was_busy:          # the next bridge starts idle: say why the answer is missing
            self.busy = False
            await self.add("system", self.t("bridge_down"), error=True)


# Codex from npm is a wrapper (node codex.js, or codex.cmd) that runs the native binary as a
# child. A kill of the wrapper alone leaves that child running, with the stdout pipe open.
# So codex starts in its own process group (POSIX) and a stop signals the whole tree.
_GROUP = {"start_new_session": True} if os.name != "nt" else {}


def _signal_tree(proc, kill):
    """SIGTERM (or SIGKILL) to the process and its children. Windows: taskkill /T."""
    if os.name == "nt":
        if proc.returncode is not None and not kill:
            return
        import subprocess
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T"] + (["/F"] if kill else []),
                           capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        if kill and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        return
    import signal
    try:
        os.killpg(proc.pid, signal.SIGKILL if kill else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        if proc.returncode is None:
            try:
                proc.kill() if kill else proc.terminate()
            except ProcessLookupError:
                pass


class _Clear:
    """Inbox marker: start a new session of that provider (/clear)."""

    def __init__(self, provider):
        self.provider = provider


class _Job:
    """One message: Claude's content blocks, and the prompt and photo files for the others."""

    def __init__(self, content, prompt, files):
        self.content, self.prompt, self.files = content, prompt, files


def agy_tool_line(step):
    """One short line for an agy tool step: the command, or the tool and its file."""
    info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    args = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
    name = str(step.get("tool_name") or info.get("name") or "tool")
    if args.get("CommandLine"):
        return codex_command(args["CommandLine"])
    path = args.get("Path")
    return f"{name} {_basename(path)}" if isinstance(path, str) and path else name


def codex_command(cmd):
    """A codex shell command for the activity strip, without the shell wrapper."""
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    cmd = str(cmd or "command")
    m = re.match(r"""^\S*?(?:bash|zsh|sh|pwsh|powershell)(?:\.exe)?\s+(?:-\w+\s+)*?-\w*c\w*\s+(['"]?)(.*)\1$""",
                 cmd.strip(), re.S | re.I)
    return m.group(2) if m and m.group(2).strip() else cmd


# ─── tabs ─────────────────────────────────────────────────────────────────

def tab_key(doc, tab):
    """A doc has no dot, so the keys of two files never meet."""
    return doc if tab == FIRST_TAB else f"{doc}.{tab}"


def _clean_title(text):
    """One line, no control characters, at most TITLE_LIMIT characters."""
    text = text.encode("utf-8", "ignore").decode("utf-8") if isinstance(text, str) else ""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= TITLE_LIMIT else text[:TITLE_LIMIT - 1].rstrip() + "…"


def _auto_title(messages):
    """The first thing the designer wrote. A photo or a slash command is not a name."""
    for m in messages:
        text = m.get("text")
        if m.get("from") == "me" and isinstance(text, str) and not slash_command(text):
            title = _clean_title(text)
            if title:
                return title
    return ""


def _tabs_file(doc):
    return DATA_DIR / "tabs" / f"{doc}.json"


def _read_tabs(doc):
    """The saved list. Missing or damaged: the first tab and every tab with a history on disk."""
    out, seen = [], set()
    data = _read_json(_tabs_file(doc), None)
    for t in data if isinstance(data, list) else []:
        tid = t.get("id") if isinstance(t, dict) else None
        if isinstance(tid, str) and TAB_RE.match(tid) and tid not in seen:
            seen.add(tid)
            title = _clean_title(t.get("title"))
            out.append({"id": tid, "title": title, "renamed": bool(title) and t.get("renamed") is True})
    if out:
        return out
    found = sorted((DATA_DIR / "history").glob(f"{doc}.*.json"))
    ids = [FIRST_TAB] + [x for x in (f.name[len(doc) + 1:-5] for f in found) if TAB_RE.match(x) and x != FIRST_TAB]
    return [{"id": x, "title": "", "renamed": False} for x in ids]


def tab_list(doc):
    tabs = TABS.get(doc)
    if tabs is None:
        tabs = TABS[doc] = _read_tabs(doc)
        for t in tabs:
            if not t["title"]:
                t["title"] = _auto_title(session(doc, t["id"]).messages)
    return tabs


def _tab(doc, tab):
    return next((t for t in tab_list(doc) if t["id"] == tab), None)


def _save_tabs(doc):
    try:
        _write_json(_tabs_file(doc), TABS[doc])
        return True
    except OSError as e:
        print(f"[chat] cannot save the tabs of {doc}: {e!r}", file=sys.stderr, flush=True)
        return False


def session(doc, tab=None):
    """The session of a tab (no tab: the first one). None when the file has no such tab."""
    if tab is None:
        tab = tab_list(doc)[0]["id"]
    elif _tab(doc, tab) is None:
        return None
    key = tab_key(doc, tab)
    s = SESSIONS.get(key)
    if s is None:
        s = SESSIONS[key] = Session(doc, tab)
    return s


def tabs_state(doc):
    out = []
    for t in tab_list(doc):
        s = session(doc, t["id"])
        out.append({**t, "busy": s.busy, "empty": not s.messages})
    return out


def tabs_event(doc):
    return {"kind": "tabs", "tabs": tabs_state(doc), "max": MAX_TABS}


async def broadcast_tabs(doc):
    """The list changed: every window of the file that knows tabs gets all of it."""
    ev = tabs_event(doc)
    for ws, _ in _peers(doc):
        if ws in _TABBED:
            await _send_event(ws, doc, ev)


NO_TAB = "this chat tab is closed"


async def new_tab(doc, lang=None):
    """Add an empty tab at the end. Returns (status, json)."""
    tabs = tab_list(doc)
    if len(tabs) >= MAX_TABS:
        return 409, {"ok": False, "error": f"a file has at most {MAX_TABS} chat tabs"}
    tab = _add_tab(doc)
    s = session(doc, tab)
    s.set_lang(lang)
    if not _save_tabs(doc):
        await s.warn_disk()
    await broadcast_tabs(doc)
    return 200, {"ok": True, "tab": tab}


def _add_tab(doc):
    tab = uuid.uuid4().hex[:12]     # random: the id of a closed tab never comes back
    TABS[doc].append({"id": tab, "title": "", "renamed": False})
    return tab


async def rename_tab(doc, tab, title):
    """A title by hand. An empty one brings the automatic title back."""
    t = _tab(doc, tab)
    if t is None:
        return 404, {"ok": False, "error": NO_TAB}
    s = session(doc, tab)
    title = _clean_title(title)
    t["title"], t["renamed"] = title or _auto_title(s.messages), bool(title)
    if not _save_tabs(doc):
        await s.warn_disk()
    await broadcast_tabs(doc)
    return 200, {"ok": True}


async def close_tab(doc, tab):
    """Close a tab and delete its conversation. The last tab is replaced by an empty one."""
    global SENDING
    t = _tab(doc, tab)
    if t is None:
        return 404, {"ok": False, "error": NO_TAB}
    s = session(doc, tab)
    s.closed = True
    TABS[doc].remove(t)
    SESSIONS.pop(s.key, None)
    if not TABS[doc]:
        session(doc, _add_tab(doc)).set_lang(s.lang)
    CLOSING.add(s)
    SENDING += 1                    # the bridge does not restart before the agent has ended
    try:
        if not _save_tabs(doc):
            await session(doc).warn_disk()
        await broadcast_tabs(doc)
        await s.discard()
        _delete_data(s)
    finally:
        SENDING -= 1
        CLOSING.discard(s)
    return 200, {"ok": True}


def _delete_data(s):
    for provider in PROVIDER_IDS:
        _save_session_id(s.key, None, provider)
    photos = {u.rsplit("/", 1)[-1] for m in s.messages for u in m.get("images") or [] if isinstance(u, str)}
    try:
        s._history_file().unlink(missing_ok=True)
        photos = {p for p in photos if UPLOAD_RE.match(p)}
        for f in (DATA_DIR / "history").glob("*.json") if photos else ():
            text = f.read_text(encoding="utf-8", errors="replace")
            photos = {p for p in photos if p not in text}     # another chat shows it too
        for p in photos:
            (_uploads() / p).unlink(missing_ok=True)
    except OSError as e:
        print(f"[chat] cannot delete the data of {s.key}: {e!r}", file=sys.stderr, flush=True)


async def shutdown(app=None):
    for s in list(SESSIONS.values()) + list(CLOSING):
        await s.close()


# ─── sending ──────────────────────────────────────────────────────────────

def _save_images(images):
    """Valid image data URLs -> [(url, media_type, base64)]. Anything else is dropped."""
    out = []
    if not isinstance(images, list):
        return out
    for img in images[:MAX_IMAGES]:
        if not isinstance(img, str):
            continue
        m = DATA_URL_RE.match(img)
        if not m:
            continue
        kind, b64 = m.group(1), re.sub(r"\s", "", m.group(2))
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            continue
        if not raw or len(raw) > MAX_IMAGE_BYTES:
            continue
        ext = "jpg" if kind in ("jpeg", "jpg") else kind
        media = "image/jpeg" if ext == "jpg" else f"image/{kind}"
        name = f"{uuid.uuid4().hex}.{ext}"
        try:
            _uploads().mkdir(parents=True, exist_ok=True)
            (_uploads() / name).write_bytes(raw)
        except OSError as e:
            print(f"[chat] cannot save a photo: {e!r}", file=sys.stderr, flush=True)
            continue
        out.append((f"/chat/uploads/{name}", media, b64))
    return out


SEL_MAX = 20
SEL_ID_RE = re.compile(r"[0-9A-Za-z:;_-]{1,200}")


def _clean_selection(v):
    """The selected layers from the plugin -> {page, total, items: [{id, name, type}]} or None.

    Names are the designer's text: one line each, so they cannot break the list.
    """
    def line(x):
        return " ".join(x.split())[:80] if isinstance(x, str) else ""

    items = []
    for x in (v.get("items") if isinstance(v, dict) and isinstance(v.get("items"), list) else [])[:SEL_MAX]:
        if isinstance(x, dict) and isinstance(x.get("id"), str) and SEL_ID_RE.fullmatch(x["id"]):
            items.append({"id": x["id"], "name": line(x.get("name")), "type": line(x.get("type"))})
    if not items:
        return None
    total = v.get("total")
    total = total if isinstance(total, int) and not isinstance(total, bool) else 0
    return {"page": line(v.get("page")), "total": max(total, len(items)), "items": items}


def _selection_text(s, sel):
    rows = [f"- {x['id']} {x['type']} {x['name']}" for x in sel["items"]]
    if sel["total"] > len(rows):
        rows.append("- " + s.t("selected_more", n=sel["total"] - len(rows)))
    return s.t("selected", page=sel["page"], q="\n".join(rows))


SENDING = 0     # chat.send and close_tab calls in flight: the bridge does not restart under them


async def send(doc, body):
    """Store the designer's message and queue it for Claude. Returns (status, json)."""
    global SENDING
    SENDING += 1
    try:
        return await _send(doc, body)
    finally:
        SENDING -= 1


async def _send(doc, body):
    if not valid_doc(doc):
        return 400, {"ok": False, "error": "'doc' must be the file's doc id"}
    if not _peers(doc):     # issue #2: only a file that is open in Figma right now
        return 409, {"ok": False, "error": NO_PLUGIN}
    s = session(doc, body.get("tab"))
    if s is None:
        return 404, {"ok": False, "error": NO_TAB}
    text = body.get("text") if isinstance(body.get("text"), str) else ""
    text = text.strip()
    images = _save_images(body.get("images"))
    if not text and not images:
        return 400, {"ok": False, "error": "empty message"}

    s.set_lang(body.get("lang"))
    quote = answer = None
    q_id, ans = body.get("quote"), body.get("answer")
    if isinstance(ans, dict) and isinstance(ans.get("msg"), int) and isinstance(ans.get("i"), int) \
            and not isinstance(ans.get("msg"), bool) and not isinstance(ans.get("i"), bool):
        target = s.find(ans["msg"])
        qs = (target or {}).get("questions") or []
        if 0 <= ans["i"] < len(qs):
            answer = {"msg": ans["msg"], "i": ans["i"]}
            quote = {"id": target["id"], "from": target["from"], **({"agent": target["agent"]} if target.get("agent") else {}),
                     "text": s.t("question", n=ans["i"] + 1, q=qs[ans["i"]])}
    if quote is None and isinstance(q_id, int) and not isinstance(q_id, bool):
        target = s.find(q_id)
        if target:
            quote = {"id": target["id"], "from": target["from"], **({"agent": target["agent"]} if target.get("agent") else {}), "text": target["text"]}

    cmd = slash_command(text) if not images and not answer else None
    selection = None if cmd else _clean_selection(body.get("selection"))    # a command goes as typed
    m = await s.add("me", text, images=[u for u, _, _ in images], quote=quote, answer=answer,
                    selection=selection)
    tab = _tab(doc, s.tab)
    untitled = tab is not None and not tab["title"]
    if untitled:
        tab["title"] = _auto_title(s.messages)
        if tab["title"] and not _save_tabs(doc):
            await s.warn_disk()
    if untitled or len(s.messages) == 1:
        await broadcast_tabs(doc)
    dropped = len(body["images"]) - len(images) if isinstance(body.get("images"), list) else 0
    if dropped > 0:
        await s.add("system", s.t("photo_dropped") if dropped == 1
                    else s.t("photos_dropped", n=dropped), error=True)

    if not providers():                 # no agent on this computer: say how to get one
        await s.add("system", s.t("no_provider"), error=True)
        return 200, {"ok": True, "id": m["id"]}
    provider = settings()["provider"]
    if cmd in CLEAR_COMMANDS:
        await s.set_busy(True)
        if s.closed:
            return 404, {"ok": False, "error": NO_TAB}
        s.inbox.put_nowait(_Clear(provider))   # in order: after the turns queued before it
        s.ensure_worker()
        return 200, {"ok": True, "id": m["id"]}
    if cmd in TERMINAL_COMMANDS:
        await s.add("system", s.t("terminal", cmd=cmd))
        return 200, {"ok": True, "id": m["id"]}
    if cmd in LOCKED_COMMANDS:
        await s.add("system", s.t("locked", cmd=cmd))
        return 200, {"ok": True, "id": m["id"]}
    if cmd and provider != "claude":    # codex exec and agy have no slash commands here
        await s.add("system", s.t("agent_refused", cmd=cmd, agent=PROVIDER_NAMES[provider]))
        return 200, {"ok": True, "id": m["id"]}
    known = known_commands()
    if cmd and known is not None and not _is_known(cmd, known):
        await s.add("system", s.t("unknown", cmd=cmd))
        return 200, {"ok": True, "id": m["id"]}
    if cmd:
        quote = None            # Claude must see the command first, as typed

    prefix = ""
    if answer:
        prefix = s.t("answer_to", q=quote["text"])
    elif quote:
        prefix = s.t("quoted", q="\n".join("> " + x for x in quote["text"].splitlines()))
    if selection:
        prefix = _selection_text(s, selection) + prefix
    if images:
        content = [{"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}}
                   for _, media, b64 in images]
        if prefix:
            content.append({"type": "text", "text": prefix.rstrip()})
        if text:
            content.append({"type": "text", "text": text})
    else:
        content = prefix + text
    prompt = prefix + text
    if s.lang_note:     # a separate last block: the message itself still comes first
        note = s.t("lang_switched")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        content.append({"type": "text", "text": note})
        prompt += "\n\n" + note
        s.lang_note = False
        s.save()
    files = [str(_uploads() / u.rsplit("/", 1)[-1]) for u, _, _ in images]

    await s.set_busy(True)
    if s.closed:                    # closed while the message was being stored
        return 404, {"ok": False, "error": NO_TAB}
    s.inbox.put_nowait(_Job(content, prompt, files))
    s.ensure_worker()
    return 200, {"ok": True, "id": m["id"]}


async def stop(doc, tab=None):
    """Interrupt one tab's agent. False when there is no such tab."""
    s = session(doc, tab)
    if s is None:
        return False
    await s.stop()
    return True


def state(doc, lang=None, tab=None):
    """A tab with its history, or None. The language is one for all tabs of the file."""
    s = session(doc, tab)
    if s is None:
        return None
    if lang in LANGS:
        for t in tab_list(doc):
            session(doc, t["id"]).set_lang(lang)
    return s.state()


def history_event(st, **extra):
    return {"kind": "history", **{k: st[k] for k in ("messages", "busy", "activity", "commands", "lang",
                                                     "providers", "settings", "models")}, **extra}


def status_of(doc):
    """Busy when any tab of the file is."""
    mine = [s for s in SESSIONS.values() if s.doc == doc]
    return {"busy": any(s.busy for s in mine)} if mine else None


# ─── HTTP ─────────────────────────────────────────────────────────────────

NO_PLUGIN = "no plugin is connected for this file"


def _blocked(request):
    # Origin: null is refused here. The plugin talks chat over the /plugin socket,
    # and its <img> loads from /chat/uploads/ send no Origin (issue #2).
    return _guard(request) if _guard else None


async def _body(request):
    try:
        b = await request.json()
    except (ValueError, UnicodeDecodeError):
        b = None
    return b if isinstance(b, dict) else {}


async def history_handler(request):
    blocked = _blocked(request)
    if blocked is not None:
        return blocked
    doc = request.query.get("doc")
    if not valid_doc(doc):
        return web.json_response({"ok": False, "error": "'doc' must be the file's doc id"},
                                 status=400)
    st = state(doc, tab=request.query.get("tab"))
    if st is None:
        return web.json_response({"ok": False, "error": NO_TAB}, status=404)
    return web.json_response({**st, "tabs": tabs_state(doc)})


async def send_handler(request):
    blocked = _blocked(request)
    if blocked is not None:
        return blocked
    body = await _body(request)
    status, out = await send(body.get("doc"), body)
    return web.json_response(out, status=status)


async def stop_handler(request):
    blocked = _blocked(request)
    if blocked is not None:
        return blocked
    body = await _body(request)
    doc = body.get("doc")
    if not valid_doc(doc):
        return web.json_response({"ok": False, "error": "'doc' must be the file's doc id"},
                                 status=400)
    if not await stop(doc, body.get("tab")):
        return web.json_response({"ok": False, "error": NO_TAB}, status=404)
    return web.json_response({"ok": True})


async def upload_handler(request):
    blocked = _blocked(request)
    if blocked is not None:
        return blocked
    name = request.match_info.get("name", "")
    if not UPLOAD_RE.match(name):
        return web.json_response({"ok": False, "error": "bad file name"}, status=404)
    path = _uploads() / name
    if not path.is_file():
        return web.json_response({"ok": False, "error": "not found"}, status=404)
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})


async def settings_handler(request):
    blocked = _blocked(request)
    if blocked is not None:
        return blocked
    if request.method == "GET":
        return web.json_response(settings_state())
    status, out = set_settings(await _body(request))
    if status == 200:
        await broadcast_settings()
    return web.json_response(out, status=status)


async def recheck_handler(request):
    blocked = _blocked(request)
    if blocked is not None:
        return blocked
    if not _tabs():         # recheck may run an agent binary: only with a plugin open
        return web.json_response({"ok": False, "error": "no plugin is connected"}, status=409)
    out = recheck()
    await broadcast_settings()
    return web.json_response(out)


def settings_event(st=None, error=None):
    st = st or settings_state()
    ev = {"kind": "settings", "providers": st["providers"], "settings": st["settings"],
          "models": st["models"], "commands": commands_for(st["settings"]["provider"])}
    if error:
        ev["error"] = error
    return ev


async def _send_event(ws, doc, event, tab=None):
    msg = {"type": "chat", "doc": doc, **({"tab": tab} if tab else {}), "event": event}
    try:
        await ws.send_str(json.dumps(msg, ensure_ascii=False))
    except Exception:
        pass


async def broadcast_settings():
    """A settings change or a recheck: every open plugin tab gets the new settings event."""
    ev = settings_event()
    for ws, doc in _tabs():
        await _send_event(ws, doc, ev)


TYPES = ("chat-load", "chat-send", "chat-stop", "chat-tab-new", "chat-tab-rename", "chat-tab-close")
_TASKS = set()


async def _aside(coro):
    """Run a slow request next to the socket loop. That loop also carries the exec replies the
    agents of the other tabs wait for. The first step runs now, so a later message comes after it."""
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    await asyncio.sleep(0)


async def chat_from_plugin(ws, doc, m):
    """A chat request over the plugin socket, for a file with a valid doc id."""
    t, tab = m["type"], m.get("tab")
    status, out = 200, {}
    if t == "chat-send":
        status, out = await send(doc, m)
    elif t == "chat-stop":
        if session(doc, tab) is None:
            status, out = 404, {"error": NO_TAB}
        else:
            await _aside(stop(doc, tab))
    elif t == "chat-tab-new":
        status, out = await new_tab(doc, m.get("lang"))
        if status == 200:           # open: this window goes to the new tab, the others stay
            await _send_event(ws, doc, history_event(state(doc, tab=out["tab"]), open=True), out["tab"])
    elif t == "chat-tab-rename":
        status, out = await rename_tab(doc, tab, m.get("title"))
    elif t == "chat-tab-close":
        if tab is None or _tab(doc, tab) is None:
            status, out = 404, {"error": NO_TAB}
        else:
            await _aside(close_tab(doc, tab))
    else:
        if m.get("tabs") is True:
            _TABBED.add(ws)
            await _send_event(ws, doc, tabs_event(doc))
        st = state(doc, m.get("lang"), tab)
        if st is not None:          # a closed tab: the list above says so
            await _send_event(ws, doc, history_event(st), st["tab"])
    if status != 200:
        await refuse(ws, doc, t, tab, out.get("error"), status)


async def refuse(ws, doc, request, tab, error, status=500):
    """The UI shows a toast and puts the text back: a send is never silently lost."""
    if status == 404 and ws in _TABBED:     # first: the window leaves the closed tab
        await _send_event(ws, doc, tabs_event(doc))
    await _send_event(ws, doc, {"kind": "refused", "error": error, "status": status, "request": request},
                      tab if isinstance(tab, str) else None)


SETTINGS_TYPES = ("chat-settings", "chat-settings-set", "chat-recheck", "chat-detect")


async def from_plugin(ws, doc, m):
    """The settings over the plugin socket. chat-settings with a field is a set, like chat-settings-set."""
    t = m.get("type")
    if t in ("chat-recheck", "chat-detect"):
        recheck()
        await broadcast_settings()
    elif t == "chat-settings-set" or any(k in m for k in ("provider", "model", "effort")):
        status, out = set_settings({k: m[k] for k in ("provider", "model", "effort") if k in m})
        if status == 200:
            await broadcast_settings()
        elif valid_doc(doc):
            await _send_event(ws, doc, settings_event(error=out.get("error")))
    elif valid_doc(doc):
        await _send_event(ws, doc, settings_event())


def setup(app, *, guard, peers, tabs=None):
    """Add the chat routes to the bridge app. guard/peers/tabs come from bridge.py."""
    global _guard, _peers, _tabs
    _guard, _peers = guard, peers
    if tabs is not None:
        _tabs = tabs
    app.router.add_get("/chat", history_handler)
    app.router.add_get("/chat/settings", settings_handler)
    app.router.add_post("/chat/settings", settings_handler)
    app.router.add_post("/chat/recheck", recheck_handler)
    app.router.add_post("/chat/send", send_handler)
    app.router.add_post("/chat/stop", stop_handler)
    app.router.add_get("/chat/uploads/{name}", upload_handler)
    app.on_cleanup.append(shutdown)
