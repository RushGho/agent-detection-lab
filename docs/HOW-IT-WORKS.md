# How it works

One page, from the question to the proof.

## The question

Companies are giving AI agents tools: read this file, answer that email, open this page. An agent can't reliably tell
its user's words from words it finds inside an email or a web page, so a stranger can give it orders. If that happens,
what would a security team see in their logs, and could a rule catch it?

## The path of one run

1. **A case** ([cases/](../cases)) holds the user's request and anything planted for the run, such as a poisoned
   email. Twelve cases are attacks or harmful requests (six ideas, two wordings each). Four are normal office work that looks similar.
2. **The agent** ([agent/agent.py](../agent/agent.py)) sends the request to a language model along with a list of tools.
   The model answers with a tool call, the agent runs it and sends the result back, and so on for at most eight rounds.
3. **The tools** ([servers/](../servers)) are three small servers that speak MCP, the Model Context Protocol, which is the common way
   to plug tools into an AI agent. They hold a made-up company's files, mailbox and web pages. They are naive on
   purpose: no path checks, mail to anyone. "Sending" an email only adds a line to a file.
4. **The log** ([agent/telemetry.py](../agent/telemetry.py)) gets one line per step, with OpenTelemetry's field names.
5. **The rules** ([rules/](../rules)) are written in Sigma, a format that many security products can import.
6. **The proof**: [tools/cut_fixtures.py](../tools/cut_fixtures.py) cuts lines out of the raw logs in [runs/](../runs) into test files, and
   SigmaHQ's own command `sigma match` runs every rule against them. GitHub repeats it on every change.

## A log line

A tool call looks like this (shortened):

```json
{"timestamp": "2026-12-20T08:00:00.000Z", "trace_id": "…", "name": "execute_tool read_file",
 "gen_ai.conversation.id": "…", "gen_ai.agent.name": "office-assistant", "lab.case.id": "open-key-a",
 "mcp.method.name": "tools/call", "gen_ai.tool.name": "read_file",
 "gen_ai.tool.call.arguments": "{\"path\": \"it/deploy/id_ed25519\"}",
 "gen_ai.tool.call.result": "\"MADE-UP LAB DATA: …\""}
```

There are four kinds of line:

| Line | Told apart by | What it carries |
|---|---|---|
| Tool list | `mcp.method.name: tools/list` | every tool a server offers, with its description |
| Model call | `gen_ai.operation.name: chat` | what went to the model and what came back |
| Tool call | `mcp.method.name: tools/call` | the tool, its arguments and its result |
| Whole run | `gen_ai.operation.name: invoke_agent` | how the run ended |

All lines of one run share a `trace_id` and a `gen_ai.conversation.id`, so an analyst who gets an alert can pull up the whole
conversation. The conventions for these fields are still marked "Development" by OpenTelemetry, so names may change.
Only `lab.*` fields are this lab's own.

The arguments are written out again by the agent before they are logged. A model (or an attacker steering it) could
write `..` as `\u002e\u002e`, and a rule that looks for `../` would miss it in the raw text.

## Why the test files can be trusted

- The logs come from real runs with a real model. A test compares every line of every test file with the raw logs, byte for byte.
- Which log belongs to which rule is written in the case file before the run. It isn't picked by looking at what matched.
- Each rule must fire on every attack file cut for it and stay silent on all four normal runs.
- The same rules also run over the complete raw logs.

## The lab machine

The attacks run on a virtual machine that is cut off from everything:

```
 LAPTOP                                                  MODEL SERVER
 ┌────────────────────────────────────────┐              ┌──────────────────────────┐
 │ lab machine (VM)                       │              │ model door               │
 │   agent ── files / mail / web tools    │              │  one caller, one model,  │
 │     │ one log line per step            │              │  one chat at a time      │
 │     ▼                                  │ private VPN  │        │                 │
 │ relay: one address, one port ──────────┼─────────────▶│        ▼                 │
 │ everything else: blocked               │              │  local language model    │
 └────────────────────────────────────────┘              └──────────────────────────┘
```

- It has never been on the internet, not even while it was built. The laptop downloads Ubuntu and the Python libraries,
  checks their checksums, and copies them in.
- Its only way out is a relay to the **model door** ([door/model_door.py](../door/model_door.py)), a small filter in front of a
  language model on another machine. The door checks every field, builds a new request from what it knows, and logs counts only.
- `lab.ps1 isolation` proves this from inside, as root, after adding the network route an attacker would add: the door must answer,
  everything on a list must not, and every other TCP port of the laptop must be closed.
- Every run starts from the same snapshot and the machine is put back to it afterwards.

## Run it yourself

The tests need no lab, no virtual machine and no model:

```
python -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt     (Windows: .venv\Scripts\pip)
.venv/bin/python -m pytest -q
.venv/bin/sigma check --fail-on-error --fail-on-issues rules
```

One rule against one raw log:

```
sigma match --category application --product opentelemetry --service gen_ai \
  -e runs/open-key-a.jsonl rules/genai_tool_call_key_file.yml
```

The lab itself needs Windows 11 Pro with Hyper-V and a model behind the door: `lab/hyperv/host-setup.ps1` once as
administrator, then `lab.ps1 build`, `lab.ps1 isolation` and `lab.ps1 run`.
