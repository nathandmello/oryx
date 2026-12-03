"""Check browser impact and the Claude review for a release candidate."""

import json
import os
import re
import sys
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BROWSER_WORKFLOW_FILES = {
    ".agents/skills/manage-initiative-work/SKILL.md",
    ".agents/skills/prioritize-roadmap/SKILL.md",
    "playbook/initiative-approvals.md",
    "playbook/initiative-views.md",
    "playbook/initiative-work.md",
    "templates/launch-checklist.json",
    "templates/prioritization.md",
    "templates/views/roadmap.json",
    "tools/customizations.py",
    "playbook/customization-defaults.json",
    "tools/initiative_events.py",
    "tools/initiative_store.py",
    "tools/initiative_views.py",
    "tools/initiative_work.py",
    "tools/initiatives_cli.py",
    "tools/layout.py",
    "tools/local_ui.py",
    "tools/pm.py",
    "tools/roadmap_edit.py",
}


# The review job waits this long for Claude to finish reviewing.
REVIEW_WAIT = 25 * 60


class RetryPublication(ValueError):
    """GitHub has not finished reporting the candidate or publication."""


def github(path, method="GET", data=None):
    if path == "graphql":
        url = os.environ["GITHUB_GRAPHQL_URL"]
    else:
        url = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    request = Request(url, method=method, data=json.dumps(data).encode() if data is not None else None,
                      headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                               "Accept": "application/vnd.github+json", "Content-Type": "application/json"})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


CLAUDE_REVIEW = "claude-code-review.yml"
THREADS = """query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(first: 100, after: $after) { nodes { isResolved path } pageInfo { hasNextPage endCursor } } } } }"""


def unresolved_threads(pr, api):
    """Return review threads nobody has resolved. Review findings arrive as threads."""
    owner, name = pr["base"]["repo"]["full_name"].split("/")
    found, after = [], None
    while True:
        variables = {"owner": owner, "name": name, "number": pr["number"], "after": after}
        threads = api("graphql", "POST", {"query": THREADS, "variables": variables})
        threads = threads["data"]["repository"]["pullRequest"]["reviewThreads"]
        found += [thread for thread in threads["nodes"] if not thread["isResolved"]]
        if not threads["pageInfo"]["hasNextPage"]:
            return found
        after = threads["pageInfo"]["endCursor"]


def browser_impact(pr, api):
    count = pr["changed_files"]
    if type(count) is not int or not 0 <= count <= 3000:
        raise ValueError("Cannot verify all changed paths for this release")
    files = {}
    for page in range(1, (count + 99) // 100 + 1):
        for changed in api(f"pulls/{pr['number']}/files?per_page=100&page={page}"):
            files[changed["filename"]] = changed
    if len(files) != count:
        raise ValueError("Could not verify all changed paths for the browser impact check")
    paths = files.keys() | {item["previous_filename"] for item in files.values() if item.get("previous_filename")}
    if not (paths & BROWSER_WORKFLOW_FILES or any(path.startswith("tools/local_ui/") for path in paths)):
        return

    body = (pr.get("body") or "").replace("\r\n", "\n")
    sections = re.findall(r"^## Browser impact[ \t]*\n(.*?)(?=^## |\Z)", body, re.M | re.S)
    if len(sections) != 1 or "<!--" in sections[0]:
        raise ValueError("Add one Browser impact section for the affected workflow")
    impact = re.match(r"^(Changed|Unchanged):[ \t]+\S", sections[0].strip())
    if not impact:
        raise ValueError("Start Browser impact with Changed: or Unchanged: and explain the result")
    if impact[1] == "Changed" and not any(
        path.startswith("tests/browser/") and path.endswith(".spec.js") and item["additions"] > 0
        for path, item in files.items()
    ):
        raise ValueError("Add or update a Playwright scenario for the changed browser behavior")


def review(pr, api):
    body = (pr.get("body") or "").replace("\r\n", "\n")
    for title in ("Consumer impact and recovery", "Verification limits"):
        sections = re.findall(r"^## " + title + r"[ \t]*\n(.*?)(?=^## |\Z)", body, re.M | re.S)
        if len(sections) != 1 or not sections[0].strip() or "<!--" in sections[0]:
            raise ValueError(f"Complete the {title} section")

    # Claude reviews a pull request when it is marked ready. A later push needs a fresh review.
    successful_run(pr, CLAUDE_REVIEW, api, wait_for_start=True)
    unresolved = unresolved_threads(pr, api)
    if unresolved:
        paths = ", ".join(sorted({thread.get("path") or "conversation" for thread in unresolved}))
        raise ValueError(f"Resolve {len(unresolved)} open review thread(s) before release: {paths}")


def detached_pr_runs(pr, runs, api):
    head = pr["head"]
    repo = head.get("repo")
    branch = head.get("ref")
    opened_at = pr.get("created_at")
    if not repo or not branch or not opened_at:
        return []

    # GitHub can clear run associations after merge. Use the exact source
    # identity only when that branch has served exactly one pull request.
    candidates = [
        run for run in runs
        if not run["pull_requests"] and run.get("event") == "pull_request"
        and run.get("head_sha") == head["sha"] and run.get("head_branch") == branch
        and (run.get("head_repository") or {}).get("id") == repo["id"]
        and (run.get("created_at") or "") >= opened_at
    ]
    if not candidates:
        return []
    source = repo["owner"]["login"] + ":" + branch
    query = urlencode({"state": "all", "head": source, "per_page": 100})
    pulls = api("pulls?" + query)
    if len(pulls) != 1 or pulls[0]["number"] != pr["number"] or pulls[0]["head"]["sha"] != head["sha"]:
        raise ValueError("Cannot uniquely associate the reviewed head with this pull request")
    return candidates


def successful_run(pr, workflow, api, *, wait_for_start=False):
    query = urlencode({"head_sha": pr["head"]["sha"], "event": "pull_request", "per_page": 100})
    runs = api(f"actions/workflows/{workflow}/runs?" + query)["workflow_runs"]
    matching = [run for run in runs if any(p["number"] == pr["number"] for p in run["pull_requests"])]
    matching.extend(detached_pr_runs(pr, runs, api))
    # A push to a draft starts skipped runs. They are not evidence, even with a higher run number.
    matching = [run for run in matching if run.get("conclusion") != "skipped"]
    if not matching and wait_for_start:
        raise RetryPublication(f"Waiting for {workflow} to review the current PR commit")
    latest = max(matching, key=lambda run: (run["run_number"], run["run_attempt"]), default={})
    if latest and latest.get("conclusion") is None:
        raise RetryPublication(f"Waiting for the successful {workflow} run to finish")
    if latest.get("conclusion") != "success":
        raise ValueError(f"The reviewed pull request needs a successful {workflow} run")

    return latest


def publication(pr, branch, sha, api):
    review(pr, api)
    if not (pr["merged"] and pr["base"]["ref"] == branch and pr["merge_commit_sha"] == sha):
        raise ValueError("Select the merged pull request for this commit and default branch")
    tree = api("git/commits/" + sha)["tree"]["sha"]
    if api("git/commits/" + pr["head"]["sha"])["tree"]["sha"] != tree:
        raise ValueError("The merged tree differs from the reviewed tree")
    evidence = successful_run(pr, "review.yml", api)
    review_jobs = api(f"actions/runs/{evidence['id']}/jobs?filter=latest&per_page=100")["jobs"]
    if not any(job["name"] == "review" and job["conclusion"] == "success" for job in review_jobs):
        raise ValueError("Missing successful review job for this PR")
    run = successful_run(pr, "check.yml", api)
    jobs = api(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
    if not any(job["name"] == "check" and job["conclusion"] == "success"
               and any(step["name"] == "Tested tree " + tree and step["conclusion"] == "success"
                       for step in job["steps"]) for job in jobs):
        raise ValueError("Missing successful CI evidence for the merged tree")


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        submitted = json.load(stream)["pull_request"]
    endpoint = f"pulls/{submitted['number']}"
    current = github(endpoint)
    for ref in ("base", "head"):
        if current[ref]["sha"] != submitted[ref]["sha"]:
            raise ValueError("The pull request commits changed. Run review on the current pull request")
    browser_impact(current, github)
    deadline = time.monotonic() + REVIEW_WAIT
    while True:
        try:
            review(current, github)
            break
        except RetryPublication:
            if time.monotonic() > deadline:
                raise
            time.sleep(30)
    latest = github(endpoint)
    if (latest["head"]["sha"], latest["base"]["sha"], latest["body"]) != (
        current["head"]["sha"], current["base"]["sha"], current["body"]
    ):
        raise ValueError("The pull request changed during review. Run review again")
    print("oryx release review passed.")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError) as exc:
        sys.exit(f"Release review failed: {exc}")
