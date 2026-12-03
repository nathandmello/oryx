"""Feed the masked company fixture through the pm.py commands into a fresh Studio.

The fixture describes a fictional company. Its source documents are in
fixtures/masked-company/sources. Each file in fixtures/masked-company/steps holds an
ordered list of steps. A step names pm.py arguments and an optional JSON payload for
standard input, as a consumer's agent sends them.

The driver adds the current revision to each walkthrough or onboarding change. It
supplies the inspected text of a cited source file, fills a new record's sections when
a step gives them, and keeps the record IDs that a step names from pm.py catalog.
Some fixture dates fall after today. The driver caps dates that oryx requires on or
before today at today. The {today} placeholder gives the run date to the PM's decisions.
"""

from datetime import date
import json
from pathlib import Path
import re
import subprocess
import sys

FIXTURE = Path(__file__).resolve().parent / "fixtures/masked-company"
REVISIONED = ("onboarding", "company-onboarding", "pm-onboarding", "product-onboarding")
PAST = ("date", "checked_on", "observed_on", "on")


def pm(root, args, payload=None):
    result = subprocess.run([sys.executable, str(root / "tools/pm.py"), *args], cwd=root / "studio",
                            input="" if payload is None else json.dumps(payload),
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"pm.py {' '.join(args)} failed:\n{result.stdout}{result.stderr}")
    return json.loads(result.stdout) if result.stdout.lstrip()[:1] in ("{", "[") else result.stdout


def prepare(value, names, today):
    """Resolve {name} placeholders, cap past-only dates and attach cited source text."""
    if isinstance(value, list):
        return [prepare(item, names, today) for item in value]
    if isinstance(value, str):
        return re.sub(r"\{(\w+)\}", lambda m: names[m[1]], value)
    if not isinstance(value, dict):
        return value
    result = {key: prepare(item, names, today) for key, item in value.items() if key != "text_file"}
    for key in PAST:
        if re.fullmatch(r"\d{4}-\d\d-\d\d", str(result.get(key, ""))):
            result[key] = min(result[key], today)
    if "text_file" in value:
        result["text"] = (FIXTURE / "sources" / value["text_file"]).read_text(encoding="utf-8")
    return result


def fill(path, sections):
    """Write the agreed section text into a new record, as the PM's agent would."""
    text = path.read_text(encoding="utf-8")
    for heading, body in sections.items():
        text = re.sub(rf"(^## {re.escape(heading)}\n\n)(?:(?!^## ).)*", lambda m: m[1] + body + "\n\n",
                      text, count=1, flags=re.M | re.S)
    path.write_text(text.replace("| State | draft |", "| State | complete |")
                    .replace("{{one concrete step}}", "None"), encoding="utf-8")


def seed(root):
    """Onboard the fixture company, then add its metrics, initiatives and roadmap."""
    root = Path(root).resolve()
    today = date.today().isoformat()
    # A started walkthrough or capture plan has a revision. Never replace a PM's progress.
    # Product capture needs a selected product, which advances the walkthrough first.
    started = any(pm(root, [command, "status"]).get("revision") for command in REVISIONED[:3])
    if started or (root / "studio/context/company/overview.md").exists():
        raise ValueError("Seed only a fresh Studio")
    revisions, names = {}, {"today": today}
    for path in sorted((FIXTURE / "steps").glob("*.json")):
        for step in json.loads(path.read_text(encoding="utf-8")):
            args = prepare(step["args"], names, today)
            payload = prepare(step.get("payload"), names, today)
            if args[0] in REVISIONED and isinstance(payload, dict):
                if args[0] not in revisions:
                    revisions[args[0]] = pm(root, [args[0], "status"])["revision"]
                payload["revision"] = revisions[args[0]]
            result = pm(root, args, payload)
            if args[0] in REVISIONED and isinstance(result, dict) and "revision" in result:
                revisions[args[0]] = result["revision"]
            if args[:2] == ["initiative", "propose"]:
                confirm = [flag for name in result.get("intake_reviews", {}) for flag in ("--confirm-distinct", name)]
                pm(root, ["initiative", "apply", args[2], "--approve", result["revision"], *confirm], result)
            if "sections" in step:
                fill(root / "studio" / args[-1], prepare(step["sections"], names, today))
            for name, record in step.get("names", {}).items():
                names[name] = next(row["id"] for row in result if row["record"] == record)
    return names
