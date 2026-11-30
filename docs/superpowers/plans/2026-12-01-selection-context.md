# Selection Context Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every chat message carries the page and selection the designer had when sending, as a
pointer for the agent, never as a limit.

**Architecture:** `code.js` posts a `context` message to the UI on start, on selection change and on
page change. `ui.html` shows it as a chip above the composer and adds it to every `chat-send`.
`chat.py` validates it, stores it on the message, and prefixes the agent's text with one
`[Designer's view: …]` line.

**Tech Stack:** Figma plugin JS, plain HTML/JS UI, Python aiohttp bridge. Tests: node + jsdom, pytest.

**Spec:** `docs/superpowers/specs/2026-12-01-selection-context-design.md`

## Global Constraints

- Caps: `sel` holds at most 20 nodes, `more` counts the rest, `in` holds at most 5 containers. Names
  are cut to 80 characters and ids to 40.
- Context is a pointer, not a limit. `SYSTEM_PROMPT` says the agent may change anything else.
- Slash commands get no prefix and store no context.
- Tests follow `AGENTS.md` → Testing: no copied UI strings (use `tr`), no real sleeps over 100 ms.
- Commits follow `GIT_CONVENTION.md`, with no trailers.

## Review Focus

- Nodes with no `SECTION` or `FRAME` ancestor on the page, such as a loose text or a page-level
  group: `in` is empty, with no crash.
- A context arriving before identity or before the socket opens: the chip still shows, and the next
  send carries it.
- A hostile or malformed `context` in `chat-send` (a string, wrong types, 1000 nodes): the bridge
  drops or caps it and still sends the text.
- A selected node that is the section itself: `in` does not list the node as its own container.
- A huge selection (500 nodes) on `selectionchange`: posting stays cheap (we slice before mapping).

---

### Task 1: code.js posts the context

**Files:**
- Modify: `plugin/code.js`. Add a `postContext()` near `postIdentity`, and register it at start next
  to the `close` handler.
- Test: `tests/chat_ui.test.js`. Add `contextTests`. The fake figma gets `on(ev, fn)` storing
  handlers in `calls.on`, and `currentPage` gets `id`.

**Interfaces:**
- Produces: the UI message `{type: "context", context: {page: {id, name}, sel: [{id, name, type}],
  more: number, in: [{id, name, type}]}}`.
- `in`: for each selected node, walk `parent` up to the PAGE. Keep the nearest SECTION, else the
  top-level FRAME (parent is the PAGE). Skip the node itself, dedupe by id, cap at 5.

- [ ] Test: posts on start, with page and empty sel.
- [ ] Test: posts again after the `selectionchange` handler, with a frame inside a section → `in` is
  the section.
- [ ] Test: posts again after `currentpagechange`.
- [ ] Test: 25 selected → `sel` has 20 and `more` is 5. A top-level frame selected → `in` is empty.
- [ ] Implement, then run `node tests/chat_ui.test.js` until everything passes.

### Task 2: the UI chip and chat-send

**Files:**
- Modify: `plugin/ui.html`.
  - A `.ctx` chip `#cCtx` with a text span and an ✕ button `#cCtxX`, placed after `#cQbar`.
  - `window.onmessage` handles `context`.
  - `chatSend(body)` adds `body.context` when a context exists, the chip is not dismissed, and the
    text is not a slash command.
  - `rowHtml` shows `m.context` as a small `.mctx` line in my bubbles.
  - I18N keys `ctxPage`, `ctxMany`, `ctxOff` in uk and en.
- Test: `tests/chat_dom.test.js`. Add `selectionContext` to the runner list.

**Interfaces:**
- Consumes: the Task 1 message.
- Produces: the `chat-send` field `context`, the same shape as received.

- [ ] Tests:
  - no context message, then the send equals the old body (existing tests stay green);
  - after a `pm({type: "context", …})` the chip is visible and the send carries `context`;
  - ✕ hides the chip and the next send has no context;
  - a new context shows it again;
  - a `/clear` send has no context;
  - a history message with `context` renders `.mctx`;
  - no script errors.
- [ ] Implement, then run `node tests/chat_dom.test.js`.

### Task 3: the bridge prefix and the prompt

**Files:**
- Modify: `chat.py`.
  - `clean_context(raw) -> dict | None`.
  - `context_line(ctx) -> str`.
  - `_send` stores `context=` on the message and prefixes `content` and `prompt` (and puts a text
    block first when images are attached).
  - `SYSTEM_PROMPT` gets the spec's sentence.
- Test: `tests/test_chat.py`.

**Interfaces:**
- `clean_context` returns None for non-dicts, and for a missing or invalid page with no sel. It keeps
  only the id, name and type strings, cut to the caps.
- `context_line(ctx)` example:
  `[Designer's view: page "Logbook" (1:2). Selected: "Header" FRAME 45:6, in "Home" SECTION 40:1]`.
  - Several nodes are joined by `; `, and `+N more` is added when `more`.
  - With no sel: `[Designer's view: page "Logbook" (1:2). Nothing selected]`.

- [ ] Tests:
  - the context prefix lands in `user_contents()[-1]` before the text;
  - the stored message has the cleaned context;
  - a malformed context (`"x"`, `{"sel": "x"}`, 1000 nodes) still sends, and is dropped or capped;
  - a slash command with a context goes as is;
  - the system prompt contains "not a limit".
- [ ] Implement, then run `./venv/bin/python -m pytest tests/test_chat.py -q`.

### Task 4: docs, version, release prep

- [ ] `docs/CHAT.md`: a "Selection context" section with the message shapes.
- [ ] `CHANGELOG.md` Unreleased: an Added entry.
- [ ] `PLUGIN_VERSION` bump (`tools/bump_plugin.py`).
- [ ] Full `pytest -q` green.
- [ ] Commit per task. The PR and the 2.7.0 release happen once the user has tried it in Figma.
