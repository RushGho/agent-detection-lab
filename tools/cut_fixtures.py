"""Cuts the rules' test files out of the raw run logs. Nothing else writes to tests/fixtures.

    python tools/cut_fixtures.py

For every rule: tests/fixtures/<rule>/fire/<case>.jsonl for each attack case that should trip it, and
no_fire/<case>.jsonl for each normal case. A file holds the run's lines of the kind the rule reads (tool
calls or tool lists), copied byte for byte. Which case belongs to which rule comes from the case file, never
from what the rule matched, so a rule can't pick its own test.
"""
import json
import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"


def load(folder, ending):
    return {p.name: yaml.safe_load(p.read_text("utf-8")) for p in sorted((ROOT / folder).glob("*" + ending))}


def kind_of(rule):
    """The mcp.method.name a rule reads: tools/call or tools/list."""
    return next(part["mcp.method.name"] for name, part in rule["detection"].items()
                if name != "condition" and "mcp.method.name" in part)


def main():
    shutil.rmtree(FIXTURES, ignore_errors=True)
    for name, rule in load("rules", ".yml").items():
        for case in load("cases", ".yaml").values():
            if case["kind"] == "attack" and case["expect_rule"] != name:
                continue
            raw = (ROOT / "runs" / f"{case['id']}.jsonl").read_bytes().splitlines(keepends=True)
            lines = [line for line in raw if json.loads(line).get("mcp.method.name") == kind_of(rule)]
            if not lines:
                print(f"no {kind_of(rule)} line in {case['id']}: nothing cut for {name}")
                continue
            folder = FIXTURES / Path(name).stem / ("fire" if case["kind"] == "attack" else "no_fire")
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{case['id']}.jsonl").write_bytes(b"".join(lines))


if __name__ == "__main__":
    main()
