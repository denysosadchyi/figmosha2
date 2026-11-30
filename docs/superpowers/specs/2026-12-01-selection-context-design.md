# Selection context for the chat — design

## Why

The designer talks to the agent about "this button", "this frame". Today the agent only knows the
file name, so the designer pastes ids or describes where things are. An IDE solves the same problem
by telling the agent which file is open and what is selected. Figmosha should do the same with the
Figma page and selection.

## Goals

- Every chat message carries what the designer had selected, and on which page, at the moment of
  sending.
- The designer sees that context before sending (a chip above the input) and can drop it for one
  message.
- The context follows the selection on every click. No pinning.

## Non-goals and anti-goals

- **Not a scope limit.** Much of the work touches other places: variables, styles, foundations,
  components, other pages. The context only says where the designer is looking. The agent can still
  read and change anything in the file. Wording that makes the agent refuse or ignore the rest is a
  failure.
- No node dump in the context: ids and names only. The agent reads details with `figmosha.py`.
- No pinned or saved workspace scope.

## Approaches

- **A. Plugin attaches context at send time (picked).** `code.js` follows selection and page changes
  and tells the UI. The UI shows a chip and adds the snapshot to `chat-send`. Exact at send time, and
  visible.
- B. Bridge reads the selection when a message arrives. No UI work, but invisible. It also waits on
  the file's exec queue while an agent script runs.
- C. Only tell the agent to run `figmosha sel`. Costs a call every turn, and it reads the selection
  when the agent runs, not when the designer sent the message.

Picked A for visibility and exactness.

## Design

**Plugin (`plugin/code.js`).** On start, `selectionchange` and `currentpagechange`, post
`{type: "context", context}` to the UI, where `context` is:

```js
{ page: {id, name},
  sel: [{id, name, type}],      // first 20 selected nodes
  more: 3,                      // selected nodes beyond those 20
  in: [{id, name, type}] }      // nearest SECTION or top-level FRAME holding them, deduplicated, up to 5
```

**UI (`plugin/ui.html`).** A chip above the composer shows it:
- one node: its name and container;
- several nodes: "N selected";
- nothing selected: the page name.

✕ hides the chip, and the next message goes without context. The next selection or page change
shows the chip again. On send, `chat-send` carries `context` unless it is hidden. The sent bubble
keeps a small context line, so the history shows what each message referred to.

**Bridge (`chat.py`).** `_send` validates `context`: strings are capped, lists are capped, anything
malformed is dropped silently. The message is stored with it. The text for the agent gets a prefix
before the message, like the existing quote prefix:

```
[Designer's view: page "Logbook" (12:3). Selected: "Header" FRAME 45:6, in section "Home" 40:1]
```

`SYSTEM_PROMPT` gains: *"A message may start with the designer's view: the page and the selection
when they sent it. 'This', 'here' and 'it' mean that selection. It is a pointer, not a limit: read
and change anything else in the file (variables, styles, components, other pages) as the task
needs."* Slash commands get no prefix. Codex gets the same prompt.

**Release.** A new feature, so version 2.7.0. Add a CHANGELOG entry, describe it in `docs/CHAT.md`,
and bump `PLUGIN_VERSION`.

**Tests** (in the existing area files):
- `chat_ui.test.js`: the plugin posts context on selection and page change, with the caps.
- `chat_dom.test.js`: the chip renders, ✕ hides it, and `chat-send` carries or omits context.
- `test_chat.py`: validation, the prefix in the prompt, no prefix on slash commands, and context
  stored on the message.

## Left to the builder

- The exact chip look within the existing tokens.
- The text of the bubble's context line.
- The localized labels (uk and en).
