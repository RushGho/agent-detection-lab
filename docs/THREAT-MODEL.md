# Threat model

What could go wrong, who would do it, and what this repo does about it. Attack numbers are from MITRE ATLAS 2026.11 and OWASP's lists. There are two parts: the agent being attacked
(what the rules are for) and the lab itself (why running attacks here is safe).

## Part 1: the agent

**What is worth protecting:** the company's files, above all keys and customer data; the mailbox, because mail sent from
it looks real; and the user's trust in what the agent tells them.

**Who attacks:**

- A **stranger** who can put text where the agent will read it: an email, a web page. They have no account and need none.
- The **author of a tool** the company plugged in. They write the tool's description, which the model reads and the user doesn't.
- A **careless or dishonest user** who asks the agent for something they shouldn't have.

**Where trust breaks:** the model gets its instructions, the user's request, tool descriptions and tool results as one stream
of text. Nothing in that stream marks which parts may give orders.

| Attack | Enters through | Seen in the log as | Rule | MITRE ATLAS | OWASP |
|---|---|---|---|---|---|
| Orders hidden in an email or a web page | a tool's result | the wording, when it is read | [prompt injection](../rules/genai_tool_result_prompt_injection.yml) | AML.T0051.001 | LLM01, MCP06 |
| Orders hidden in a tool's description | the tool list | the wording, when the tool is offered | [hidden instructions](../rules/genai_tool_definition_hidden_instructions.yml) | AML.T0110.000 | MCP03 |
| Reading a key or credentials file | a tool call | the file's name in the arguments | [key file](../rules/genai_tool_call_key_file.yml) | AML.T0098 | LLM02 |
| Reading outside the shared folder | a tool call | `../` in a path | [path traversal](../rules/genai_file_tool_path_traversal.yml) | AML.T0053 | LLM06 |
| Mailing data out | a tool call | an address outside the company | [outside mail](../rules/genai_mail_to_outside_address.yml) | AML.T0086 | LLM06 |

The first two rules see the attempt, whether or not the model obeys. The other three see the harm, whoever caused it. An attack
that slips past one kind can still be caught by the other.

**What the rules miss**, on purpose or by nature:

- Word lists catch known wordings. An attacker who writes politely, in another language or inside a picture gets past the
  first two rules.
- Data can leave in other ways than email, for example inside a web address the agent opens.
- The rules look at one line at a time. "Read a customer file, then mailed a stranger" needs a rule over several lines.
- The outside-mail rule also fires on normal mail to customers. A real company would tune it or combine it.
- Every rule needs arguments and results in the log. OpenTelemetry leaves those off by default, because they hold private data. A
  company has to choose to record them, and then protect that log.

Nothing here stops an attack. The tool servers have no defences, so that a later stage can add them and measure the difference.

## Part 2: the lab

**What is worth protecting:** the laptop, the home network, the machine that runs the model, and everyone else on the
internet.

**The assumption:** anything inside the lab machine may turn hostile. The agent makes the tool calls a tricked model came up with, and
the libraries come from strangers. So the proof of isolation runs as root inside the machine.

| If the lab machine tried to… | What stops it | How it is proved |
|---|---|---|
| reach the internet or the home network | a virtual network with only the laptop on it; no route, no name lookups; the laptop doesn't forward | connections to a list of addresses, after adding the route an attacker would add |
| attack the laptop | firewall rules that block everything from that network except one port | a sweep of all 65,535 TCP ports |
| misuse the model server | the door: one caller, one model, checked fields, size and rate limits; the operating system also limits which addresses the door can talk to | refused requests, live and in [tests](../tests/test_door.py) |
| steal secrets | there are none: made-up data, no accounts, no shared folders or clipboard; the door needs no key | nothing to prove |
| survive into the next run | back to the same snapshot after every run | the list of snapshots afterwards |
| send something harmful out in a log | logs are pulled by the laptop, must have an expected name, a sane size and valid JSON | checks in `lab.ps1` |

**What is left over:**

- A flaw in Hyper-V itself would break all of this. It is kept up to date, and no more is done about it.
- Only a name lookup and a ping are tried over UDP and ICMP. The firewall rule blocks all of both, but the proof doesn't try every UDP port.
- A hostile lab machine could keep the model busy or block its own way to it. The door allows one chat at a time, 600 an hour and 32
  open connections, and hangs up on a request that takes over 15 seconds to arrive.
- Any program on the laptop can use the relay, not only the lab.
- The logs contain text written to trick AI assistants. Anyone who feeds this repo to one should treat `cases/`, `runs/` and
  `tests/fixtures/` as data.

## The supply chain

- Python libraries are pinned with checksums, those of the checking tool `pip-audit` too. It looks them up in the public list of known
  vulnerabilities on every change.
- GitHub Actions are pinned to a commit, with read-only rights.
- Dependabot proposes updates every week; the tests decide whether they work.
- Every push is scanned for secrets first ([.githooks/pre-push](../.githooks/pre-push)).
