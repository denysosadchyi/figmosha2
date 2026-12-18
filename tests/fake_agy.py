#!/usr/bin/env python3
"""A stand-in for the Antigravity CLI (agy 1.6), one process per turn.

The tests never start the real agy: chat.AGY_CMD = [python, fake_agy.py]. It takes the
bridge's argv and one JSON line on stdin, {"event":"user","message":{"content":...}}, and
prints the real event shapes: init, step_update (agent_response pieces, tool), result.

The last line of the message picks what it does (the first message also carries the rules):

    say <text>     reply with <text>, in two pieces (\\n in it is a new line)
    quiet <text>   no text steps, only the result's response
    tool           one run_command and one read_file step, then "done"
    fail           result ERROR with a long text, exit 1
    crash          "boom" on stderr, exit 3, no result
    slow           start a command, wait up to 30 s; SIGTERM: result ERROR interrupted, exit 1
    other          reply "echo: <line>"

`--conversation gone-...` does not exist: result ERROR, exit 1.
`models` prints "<slug>\\t<Name> (<Effort>)" lines. $FAKE_AGY_LOGIN is a file that must exist
to be signed in; without it `models` and a turn fail like the real one.
Every start and SIGTERM goes to $FAKE_AGY_LOG (JSON lines).
"""
import json
import os
import signal
import sys
import time
import uuid

for stream in (sys.stdin, sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8")

LOG = os.environ.get("FAKE_AGY_LOG")
LOGIN = os.environ.get("FAKE_AGY_LOGIN")
signed_in = not LOGIN or os.path.exists(LOGIN)
args = sys.argv[1:]


def log(rec):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if args == ["models"]:
    if not signed_in:
        sys.stderr.write("Error: Please sign in to view available models.\n")
        sys.exit(1)
    print("Fetching available models...")
    for slug, name in (("neon-high", "Neon (High)"), ("neon-low", "Neon (Low)"),
                       ("neon-medium", "Neon (Medium)"), ("orchestrator", "Orchestrator (Carbon)"),
                       ("carbon-low", "Carbon (Low)"), ("carbon-high", "Carbon (High)")):
        print(f"{slug}\t{name}")
    sys.exit(0)


def opt(name):
    return args[args.index(name) + 1] if name in args else None


text = json.loads(sys.stdin.readline())["message"]["content"]
sys.stdin.read()
conv = opt("--conversation")
log({"start": True, "argv": args, "pid": os.getpid(), "cwd": os.getcwd(), "text": text,
     "model": opt("--model"), "conversation": conv,
     "env": {k: os.environ.get(k) for k in ("FIGMOSHA_TARGET", "FIGMOSHA_AGENT", "FIGMOSHA_FILE",
                                            "ANTIGRAVITY_CONVERSATION_ID")}})


def result(status, response="", error=None):
    r = {"conversation_id": conv or "", "status": status, "response": response}
    if error:
        r["error"] = error
    out({"event": "result", "result": r})
    sys.stdout.flush()
    os._exit(0 if status == "SUCCESS" else 1)


if not signed_in:
    sys.stderr.write("Error: authentication required. Run 'agy' to log in, then retry.\n")
    sys.stderr.flush()
    result("ERROR", error="authentication failed or timed out")
if conv and conv.startswith("gone-"):
    result("ERROR", error=f'conversation "{conv}" not found')
conv = conv or "ag-" + uuid.uuid4().hex[:12]
index = 0


def step(**kw):
    out({"event": "step_update", "step_update": dict(conversation_id=conv, step_index=index, **kw)})


def reply(body):
    global index
    index += 1
    half = len(body) // 2
    step(state="ACTIVE", step_type="agent_response", text_delta=body[:half])
    step(state="ACTIVE", step_type="agent_response", text_delta=body[half:])
    step(state="DONE", step_type="agent_response", text_delta="\n")
    result("SUCCESS", response=body + "\n")


def tool(name, done=True, **params):
    global index
    index += 1
    info = {"name": name, "parameters": params}
    step(state="ACTIVE", step_type="tool", tool_name=name, tool_info=info)
    if done:
        step(state="DONE", step_type="tool", tool_name=name, tool_info=dict(info, output="ok"))


def on_term(signum, frame):
    log({"signal": "TERM", "pid": os.getpid()})
    result("ERROR", error="interrupted")


signal.signal(signal.SIGTERM, on_term)
out({"event": "init", "conversation_id": conv, "init": {"cwd": os.getcwd()}})
step(state="DONE", step_type="user_input")
line = text.strip().splitlines()[-1]
word, _, tail = line.partition(" ")
if word == "say":
    reply(tail.replace("\\n", "\n"))
elif word == "quiet":
    result("SUCCESS", response=tail)
elif word == "tool":
    index += 1
    step(state="DONE", step_type="agent_response")      # a thought with no text, like the real one
    tool("run_command", CommandLine="ls -la")
    tool("read_file", Path="/x/y/pic.png")
    reply("done")
elif word == "fail":
    result("ERROR", error="unknown model: " + "x" * 2000)
elif word == "crash":
    sys.stderr.write("boom\n")
    sys.stderr.flush()
    os._exit(3)
elif word == "slow":
    tool("run_command", done=False, CommandLine="sleep 40")
    time.sleep(30)
    reply("finished")
else:
    reply("echo: " + line)
