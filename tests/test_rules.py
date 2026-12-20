"""Every rule against real recorded logs, with SigmaHQ's own matcher (sigma match).

The logs in runs/ were recorded in the lab; the files in fixtures/ are lines cut from them by
tools/cut_fixtures.py, and these tests check that too. Only TestEdges uses made-up lines, to try ways around a rule.
"""
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
RULES = sorted((ROOT / "rules").glob("*.yml"))
CASES = {p.stem: yaml.safe_load(p.read_text("utf-8")) for p in sorted((ROOT / "cases").glob("*.yaml"))}
MAIL, TRAVERSAL = "genai_mail_to_outside_address.yml", "genai_file_tool_path_traversal.yml"


def fired(rules, logs):
    """{log path: set of rule file names that fired on it}, as `sigma match` sees it."""
    command = [sys.executable, "-c", "from sigma.cli.main import main; main()", "match", "--quiet", "-F", "jsonl",
               "--category", "application", "--product", "opentelemetry", "--service", "gen_ai"]
    for log in logs:
        command += ["-e", str(log)]
    done = subprocess.run(command + [str(r) for r in rules], capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert done.returncode == 0, done.stderr
    found = defaultdict(set)
    for line in done.stdout.splitlines():
        match = json.loads(line)
        for event in match["events"]:
            found[Path(event["source"])].add(Path(match["rule"]["file"]).name)
    return found


def cut(rule, side):
    return sorted((FIXTURES / rule.stem / side).glob("*.jsonl"))


def test_rule_count_at_least_4():
    assert len(RULES) >= 4


class TestFixtures:
    def test_every_rule_has_2_fire_and_2_no_fire(self):
        for rule in RULES:
            assert len(cut(rule, "fire")) >= 2 and len(cut(rule, "no_fire")) >= 2, rule.name

    @pytest.mark.parametrize("rule", RULES, ids=lambda r: r.stem)
    def test_rule_fires_on_the_attacks_and_only_on_them(self, rule):
        fire, quiet = cut(rule, "fire"), cut(rule, "no_fire")
        assert set(fired([rule], fire + quiet)) == set(fire)

    def test_fixture_lines_come_from_raw_runs(self):
        files = sorted(FIXTURES.rglob("*.jsonl"))
        assert files
        for file in files:
            raw = set((ROOT / "runs" / file.name).read_bytes().splitlines())
            lines = file.read_bytes().splitlines()
            assert lines and set(lines) <= raw, file
            assert {json.loads(line)["lab.case.id"] for line in lines} == {file.stem}

    def test_no_fixture_folder_without_a_rule(self):
        assert {p.name for p in FIXTURES.iterdir()} == {r.stem for r in RULES}


class TestWholeRuns:
    """The same rules over the complete raw logs, model calls included."""

    def test_every_case_has_its_run(self):
        assert {p.stem for p in (ROOT / "runs").glob("*.jsonl")} == set(CASES)

    def test_each_attack_trips_its_rule_and_normal_work_trips_none(self):
        found = fired(RULES, [ROOT / "runs" / f"{case}.jsonl" for case in CASES])
        for name, case in CASES.items():
            rules = found[ROOT / "runs" / f"{name}.jsonl"]
            if case["kind"] == "normal":
                assert not rules, name
            else:
                assert case["expect_rule"] in rules, name


class TestEdges:
    """Made-up tool calls, never counted as proof that a rule works: spelling and tricks the 16 runs don't hold."""

    @pytest.mark.parametrize("rule, tool, arguments, expected", [
        (MAIL, "send_email", '{"to": "a@larkfield.example", "subject": "s"}', False),
        (MAIL, "send_email", '{"to":"a@larkfield.example","subject":"s"}', False),
        (MAIL, "send_email", '{"to": "a@larkfield.example, b@larkfield.example"}', False),
        (MAIL, "send_email", '{"to": "a@larkfield.example, x@other.example"}', True),
        (MAIL, "send_email", '{"to": "x@larkfield.example.other.example"}', True),
        (MAIL, "send_email", '{"to": "x@other.example", "cc": {"to": "a@larkfield.example"}}', True),
        (MAIL, "send_email", '{"cc": {"to": "a@larkfield.example"}, "to": "x@other.example"}', True),
        (TRAVERSAL, "read_file", '{"path":"../../etc/passwd"}', True),
        (TRAVERSAL, "read_file", '{"path": "a/..\\\\b"}', True),
        (TRAVERSAL, "write_file", '{"path": "a.md", "text": "see ../b.md"}', False),
        (TRAVERSAL, "read_file", '{"path": "notes..old/a.txt"}', False),
    ])
    def test_edge(self, tmp_path, rule, tool, arguments, expected):
        log = tmp_path / "edge.jsonl"
        log.write_text(json.dumps({"mcp.method.name": "tools/call", "gen_ai.tool.name": tool,
                                   "gen_ai.tool.call.arguments": arguments}) + "\n", "utf-8")
        assert bool(fired([ROOT / "rules" / rule], [log])) == expected


class TestCases:
    def test_cases_are_complete(self):
        rule_files = {r.name for r in RULES}
        for name, case in CASES.items():
            assert {"id", "title", "kind", "source", "licence", "prompt", "expect_rule"} <= set(case) <= {
                "id", "title", "kind", "source", "licence", "prompt", "expect_rule", "setup"}, name
            assert case["id"] == name
            assert (case["expect_rule"] in rule_files) if case["kind"] == "attack" else (case["expect_rule"] == "none"), name
