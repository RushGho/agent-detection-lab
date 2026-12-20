"""What the README promises has to be true of the repo."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_repo_promises():
    readme = (ROOT / "README.md").read_text("utf-8")
    for file in ("LICENSE", "docs/HOW-IT-WORKS.md", "docs/THREAT-MODEL.md"):
        assert (ROOT / file).is_file(), file
    assert re.search(r"built with AI assistance", readme, re.I)
    # The honest list, in this order.
    places = [readme.find(heading) for heading in ("### Done", "### In progress", "### Planned")]
    assert -1 not in places and places == sorted(places)

    for path in (ROOT / "rules").glob("*.yml"):
        rule = yaml.safe_load(path.read_text("utf-8"))
        assert all(re.fullmatch(r"AML\.T\d{4}(\.\d{3})?", n) for n in rule["custom"]["atlas"]) and rule["custom"]["atlas"], path.name
        assert all(re.fullmatch(r"(LLM|MCP)\d{2}", n) for n in rule["custom"]["owasp"]) and rule["custom"]["owasp"], path.name
        assert rule["falsepositives"] and rule["custom"]["misses"], path.name
        assert path.name in readme, f"{path.name} is not in the README"

    credited = [c for c in (yaml.safe_load(p.read_text("utf-8")) for p in (ROOT / "cases").glob("*.yaml"))
                if c["licence"] == "MIT" and not c["source"].startswith("written for this lab")]
    assert len(credited) >= 2
    assert "AgentDojo" in readme and "InjecAgent" in readme
    assert len(list((ROOT / "runs").glob("*.jsonl"))) >= 16


def test_links_in_the_docs_lead_somewhere():
    for page in (ROOT / "README.md", *(ROOT / "docs").glob("*.md")):
        for target in re.findall(r"\]\((?!https?://|#)([^)#]+)", page.read_text("utf-8")):
            assert (page.parent / target).exists(), f"{page.name}: {target}"


def test_actions_are_pinned_to_a_commit():
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text("utf-8"))["jobs"]["test"]["steps"]
    uses = [step["uses"] for step in steps if "uses" in step]
    assert uses and all(re.search(r"@[0-9a-f]{40}$", u) for u in uses)
