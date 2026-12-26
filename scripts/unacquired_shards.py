"""Name the shards of this workflow run that no hosted runner ever picked up.

GitHub cancels a job that waited too long for a runner. No test ran in it, so its shard may
run once more in the same run, before the required check judges and the merge queue drops the
pull request. A shard that a runner did pick up is never offered again: with one such shard
among the failures the output is empty and the first result stands.

    python3 scripts/unacquired_shards.py -c test-macos -g "$GITHUB_OUTPUT"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

MESSAGE = "was not acquired by Runner"

Fetch = Callable[[str], Any]


def fetch_json(path: str) -> Any:
    """GET one GitHub API path of this repository with the job's token."""
    base = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/"
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"}
    with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers), timeout=30) as answer:
        return json.load(answer)


def unacquired(check: str, jobs: Sequence[dict[str, Any]], fetch: Fetch) -> list[str]:
    """The shards to run again, or none when any shard failed for another reason."""
    name = re.compile(rf"{re.escape(check)} \(shard (\d+/\d+)\)")
    found = []
    for job in jobs:
        match = name.fullmatch(job["name"])
        if match is None or job["conclusion"] in ("success", "skipped"):
            continue
        if job["conclusion"] != "cancelled" or job.get("runner_id") or job.get("steps"):
            return []
        if not any(MESSAGE in (note.get("message") or "") for note in fetch(f"check-runs/{job['id']}/annotations")):
            return []
        found.append(match.group(1))
    return sorted(found, key=lambda shard: int(shard.split("/")[0]))


def main(argv: Sequence[str] | None = None, fetch: Fetch = fetch_json) -> int:
    parser = argparse.ArgumentParser(description="list the shards that never got a hosted runner")
    parser.add_argument("-c", "--check", required=True, help="the required check whose shards to read")
    parser.add_argument("-g", "--github-output", required=True, type=Path, help="append the shards output here")
    args = parser.parse_args(argv)
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    jobs = fetch(f"actions/runs/{run}/attempts/{attempt}/jobs?per_page=100")["jobs"]
    shards = unacquired(args.check, jobs, fetch)
    with args.github_output.open("a", encoding="utf-8") as out:
        out.write(f"shards={json.dumps(shards) if shards else ''}\n")
    print(f"never got a runner: {', '.join(shards)}" if shards else "no shard to run again")
    return 0


if __name__ == "__main__":
    sys.exit(main())
