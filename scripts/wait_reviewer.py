#!/usr/bin/env python3
"""Wait for a human reviewer to submit a new review on the current head.

The loop posts `@<reviewer> ready` after fixing their findings. A human can take
hours or a day, so the loop must not spin an agent or declare the PR done while
waiting. Run this outside the agent:

    python scripts/wait_reviewer.py --repo storytold/gridcraft \
        --pr 3409 --pr 3410 --pr 3411 --reviewer FredApps

Default budget: 24 hours, polling every 5 minutes (300 s). Exit 0 = every PR has
a review by the reviewer whose commit is the current head and whose submittedAt
is newer than this waiter's start (or --after). Exit 2 = the 24 h budget ran
out; a timeout is not an approval. Exit 1 = bad arguments / API failure.

The DAX slice PRs are the motivating case: FredApps re-reviews after all findings
are addressed, and waiting for that is part of the loop, not a reason to keep a
subagent alive.
"""
import argparse
import datetime as dt
import json
import subprocess
import sys
import time

QUERY = """
query($owner:String!,$name:String!,$n:Int!){
  repository(owner:$owner,name:$name){
    pullRequest(number:$n){
      headRefOid
      reviews(last:20){nodes{author{login} submittedAt state commit{oid} body}}
    }
  }
}
"""


def gh_graphql(owner, name, pr):
    p = subprocess.run(
        ["gh", "api", "graphql", "-f", f"query={QUERY}", "-F", "owner=" + owner,
         "-F", "name=" + name, "-F", f"n={pr}"],
        capture_output=True, text=True, encoding="utf-8")
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "gh api graphql failed")
    return json.loads(p.stdout)["data"]["repository"]["pullRequest"]


def parse_time(value):
    # GitHub returns 2026-12-03T04:49:51Z.
    return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, help="OWNER/NAME")
    ap.add_argument("--pr", action="append", required=True,
                    help="PR number (repeatable or comma list)")
    ap.add_argument("--reviewer", default="FredApps", help="GitHub login (default FredApps)")
    ap.add_argument("--interval", type=int, default=300, help="seconds between polls (default 300)")
    ap.add_argument("--hours", type=float, default=24.0, help="wait budget in hours (default 24)")
    ap.add_argument("--after", help="ISO time; default: waiter start (UTC)")
    ap.add_argument("--once", action="store_true", help="one snapshot, then exit")
    a = ap.parse_args(argv)

    owner, name = a.repo.split("/", 1)
    prs = [int(n) for chunk in a.pr for n in chunk.split(",") if n]
    if not prs:
        ap.error("no PR numbers")
    start = parse_time(a.after) if a.after else dt.datetime.now(dt.timezone.utc)
    iterations = max(1, int((a.hours * 3600) / a.interval))
    print(f"watching {a.repo} {prs} for a new {a.reviewer} review on the current head "
          f"after {start.isoformat()} every {a.interval}s for {a.hours}h", flush=True)

    reported = set()
    for i in range(1, iterations + 1):
        pending = []
        for pr in prs:
            try:
                data = gh_graphql(owner, name, pr)
            except Exception as e:  # noqa: BLE001 - report and retry
                print(f"{a.repo}#{pr}: API error: {e}", file=sys.stderr, flush=True)
                pending.append(pr)
                continue
            head = data["headRefOid"]
            newest = None
            for review in data["reviews"]["nodes"]:
                if (review.get("author") or {}).get("login") != a.reviewer:
                    continue
                commit = (review.get("commit") or {}).get("oid")
                at = parse_time(review["submittedAt"])
                if commit == head and at > start:
                    if newest is None or at > newest[0]:
                        newest = (at, review)
            if newest:
                at, review = newest
                if pr not in reported:
                    body = (review.get("body") or "").replace("\n", " ")
                    print(f"{a.repo}#{pr}: NEW {review['state']} at {at.isoformat()} "
                          f"head={head[:8]} body={body[:300]}", flush=True)
                    reported.add(pr)
            else:
                pending.append(pr)
                print(f"{a.repo}#{pr}: waiting (head={head[:8]})", flush=True)

        if not pending:
            print("all requested reviews landed", flush=True)
            return 0
        if a.once:
            print(f"still waiting: {pending}", file=sys.stderr, flush=True)
            return 2
        if i < iterations:
            time.sleep(a.interval)

    print(f"timeout after {a.hours}h waiting for {a.reviewer} on {pending}", file=sys.stderr, flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())
