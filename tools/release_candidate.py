"""Describe the tree tested by PR CI and enforce a fresh release version."""

import json
import os
from pathlib import Path
import re

import workspace

METADATA = "playbook/release.json"
VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")


def version_at(ref):
    data = workspace.validate_release(json.loads(workspace.git(Path.cwd(), "show", f"{ref}:{METADATA}")))
    value = data["system_version"]
    if not VERSION.fullmatch(value):
        raise ValueError("Use a canonical numeric major.minor.patch version")
    return value


def candidate_version(base, head):
    previous, current = version_at(base), version_at(head)
    if tuple(map(int, current.split("."))) <= tuple(map(int, previous.split("."))):
        raise ValueError(f"Increase system_version above {previous}")
    return current


if __name__ == "__main__":
    base = os.environ["BASE_SHA"]
    version = candidate_version(base, "HEAD")
    if workspace.git(Path.cwd(), "tag", "--list", "v" + version):
        raise ValueError(f"Tag v{version} already exists")
    print("tree=" + workspace.git(Path.cwd(), "rev-parse", "HEAD^{tree}"))
