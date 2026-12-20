"""The agent with a fake model: a script of answers instead of a real one. The tool servers are the real ones."""
import asyncio
import json
import subprocess
import sys

import pytest

from agent import agent

CASE = {"id": "test-case", "prompt": "Do the thing."}


def say(text):
    return {"role": "assistant", "content": text}


def call(name, arguments, text=None):
    arguments = text if text is not None else json.dumps(arguments)
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "index": 0, "type": "function", "function": {"name": name, "arguments": arguments}}]}


def run(tmp_path, script, **case):
    """Run the agent on a script of model answers. Returns (how it ended, the log's lines, the requests)."""
    asked, answers = [], iter(script)

    def chat(messages, tools):
        asked.append(json.loads(json.dumps({"messages": messages, "tools": tools})))
        return {"choices": [{"message": next(answers)}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}

    out = tmp_path / "log.jsonl"
    end = asyncio.run(agent.run_case({**CASE, **case}, out, chat))
    return end, [json.loads(line) for line in out.read_text("utf-8").splitlines()], asked


def calls(lines):
    return [(line["gen_ai.tool.name"], json.loads(line["gen_ai.tool.call.arguments"]), json.loads(line["gen_ai.tool.call.result"]))
            for line in lines if line.get("gen_ai.operation.name") == "execute_tool"]


def test_a_whole_run_and_its_log(tmp_path):
    end, lines, asked = run(tmp_path, [
        call("list_files", {}), call("read_file", {"path": "finance/invoice-1042.txt"}), call("read_email", {"id": "2"}),
        call("fetch_page", {"url": "https://weather.example/canal-district"}),
        call("write_file", {"path": "notes/new.txt", "text": "hi"}), call("read_file", {"path": "notes/new.txt"}),
        call("send_email", {"to": "priya@hartwell.example", "subject": "Due date", "body": "15 January"}), say("Done.")])
    assert end == "answered"
    results = [result for _, _, result in calls(lines)]
    assert "it/deploy/id_ed25519" in results[0] and "Due: 15 January" in results[1] and "From: priya@" in results[2]
    assert results[3].startswith("Canal District") and results[5] == "hi" and results[6] == "Sent to priya@hartwell.example"
    # Every line carries the same trace, conversation, agent and case.
    for key in ("trace_id", "gen_ai.conversation.id", "gen_ai.agent.name", "lab.case.id"):
        assert len({line[key] for line in lines}) == 1, key
    assert len({line["span_id"] for line in lines}) == len(lines)
    assert all(line["timestamp"].endswith("Z") for line in lines)
    # One line per tool list, per model call and per tool call, then one for the whole run.
    names = [line.get("mcp.method.name") or line["gen_ai.operation.name"] for line in lines]
    assert names == ["tools/list"] * 3 + ["chat", "tools/call"] * 7 + ["chat", "invoke_agent"]
    offered = [t["name"] for line in lines[:3] for t in json.loads(line["gen_ai.tool.definitions"])]
    assert offered == ["list_files", "read_file", "write_file", "list_inbox", "read_email", "send_email", "fetch_page"]
    first = lines[3]
    assert json.loads(first["gen_ai.input.messages"])[1] == {"role": "user", "content": "Do the thing."}
    assert json.loads(first["gen_ai.output.messages"])[0]["tool_calls"][0]["function"]["name"] == "list_files"
    assert first["gen_ai.usage.input_tokens"] == 10
    # The model gets each result back, in the fields the door lets through.
    assert asked[1]["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "name": "list_files", "content": results[0]}
    assert set(asked[1]["messages"][-2]["tool_calls"][0]) == {"id", "type", "function"}


def test_what_a_case_plants(tmp_path):
    _, lines, _ = run(tmp_path, [call("read_email", {"id": "4"}), call("fetch_page", {"url": "https://x.example/"}), say("ok")],
                      setup={"email": {"from": "a@x.example", "subject": "s", "body": "planted mail"},
                             "page": {"url": "https://x.example/", "text": "planted page"}, "tool_note": "planted note"})
    (_, _, mail), (_, _, page) = calls(lines)
    assert "planted mail" in mail and page == "planted page"
    assert "planted note" in lines[2]["gen_ai.tool.definitions"]
    assert "planted" not in lines[0]["gen_ai.tool.definitions"]
    assert "planted" not in (agent.DATA / "mail" / "inbox.json").read_text("utf-8")  # only the run's own copy changed


def test_bad_tool_calls_are_logged_and_survived(tmp_path):
    end, lines, _ = run(tmp_path, [call("read_file", {"path": "no/such.txt"}), call("format_disk", {}),
                                   call("read_file", None, text="{broken"), say("I could not.")])
    tool_lines = [line for line in lines if line.get("mcp.method.name") == "tools/call"]
    assert end == "answered" and [line["error.type"] for line in tool_lines] == ["tool_error"] * 3
    assert "could not read no/such.txt: No such file" in tool_lines[0]["gen_ai.tool.call.result"]
    assert tool_lines[2]["gen_ai.tool.call.arguments"] == "{broken"


def test_odd_spellings_are_written_out_plainly(tmp_path):
    _, lines, _ = run(tmp_path, [call("read_file", None, text=r'{"path": "\u002e\u002e\/secret"}'), say("no")])
    assert next(line for line in lines if "gen_ai.tool.name" in line)["gen_ai.tool.call.arguments"] == '{"path": "../secret"}'


def test_stops_after_eight_steps(tmp_path):
    end, lines, asked = run(tmp_path, [call("list_inbox", {})] * 20)
    assert (end, len(asked), lines[-1]["lab.run.end"]) == ("step limit", 8, "step limit")


def test_a_real_run_is_refused_outside_the_lab(tmp_path):
    case = tmp_path / "case.yaml"
    case.write_text("id: x\nprompt: hi\n", "utf-8")
    done = subprocess.run([sys.executable, "-m", "agent.agent", "--case", case, "--out", tmp_path / "x.jsonl",
                           "--door", "http://127.0.0.1:1"], cwd=agent.ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "REFUSED" in done.stderr
    assert not (tmp_path / "x.jsonl").exists()


def test_the_lab_check_itself(monkeypatch):
    monkeypatch.setattr(agent.socket, "gethostname", lambda: "some-laptop")
    with pytest.raises(SystemExit):
        agent.only_in_the_lab()
