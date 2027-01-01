#!/usr/bin/env python3
"""Compact live state for one pull request.

Reports the things the loop actually gates on, and nothing that needs interpretation:

  * CodeRabbit counts, aggregated across every review posted on the *current head* (an empty stub
    review posted after a real one must not hide its findings);
  * unresolved review threads with their GraphQL ids (needed to resolve them) — paginated across
    every page, so a PR with more than 100 threads still reports its true unresolved count;
  * human reviews and comments (excluding bots and yourself);
  * CI failures and pending checks on the head;
  * mergeability (as information — conflicts are expected when the base moves fast), the GitHub review
    decision, and whether CI actually ran on this fork PR.

Anything that blocks a maintainer's approval is collected in `blockers`, so the loop can gate on a
short list instead of re-deriving it from counts.

Usage:
    python prstate.py <PR> [--repo OWNER/NAME]

Repo resolution: --repo, else $PR_REPO, else the repository of the current directory.
Requires `gh` authenticated for the host you are targeting.
"""
import datetime
import json
import os
import re
import subprocess
import sys

BOTS = ("coderabbitai", "coderabbitai[bot]")


def gh(*args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    return p.stdout if p.returncode == 0 else ""


def ghj(*args):
    try:
        return json.loads(gh(*args) or "{}")
    except Exception:
        return {}


def paginated(url):
    out = gh("api", "--paginate", url)
    if not out:
        return []
    dec, res, i = json.JSONDecoder(), [], 0
    while i < len(out):
        while i < len(out) and out[i] in " \r\n\t":
            i += 1
        if i >= len(out):
            break
        obj, i = dec.raw_decode(out, i)
        res.extend(obj if isinstance(obj, list) else [obj])
    return res


def resolve_repo(flag):
    if flag:
        return flag
    if os.environ.get("PR_REPO"):
        return os.environ["PR_REPO"]
    return gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()


def count(patterns, bodies):
    best = 0
    for body in bodies:
        for pat in patterns:
            for m in re.finditer(pat, body):
                best = max(best, int(m.group(1)))
    return best


FIELDS = """headRefOid mergeable mergeStateStatus reviewDecision
reviews(last:50){nodes{author{login} state body submittedAt commit{oid}}}"""


def all_threads(owner, name, pr):
    """Every review thread, paginated — a single first:100 page hides the rest.

    A PR with >100 threads (routine after a long CodeRabbit loop) otherwise reports
    `unresolved_threads: 0` while the extra threads sit unresolved on later pages.
    """
    query = (
        'query($owner:String!,$name:String!,$pr:Int!,$cursor:String){'
        'repository(owner:$owner,name:$name){pullRequest(number:$pr){'
        'reviewThreads(first:100,after:$cursor){pageInfo{hasNextPage endCursor}'
        'nodes{id isResolved isOutdated path line comments(first:40){nodes{id author{login}'
        ' path line body createdAt url}}}}}}}'
    )
    out, cursor = [], None
    while True:
        args = ["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}",
                "-f", f"name={name}", "-F", f"pr={pr}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        d = ghj(*args)
        rt = (((((d.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
               .get("reviewThreads")) or {})
        out.extend(rt.get("nodes") or [])
        pi = rt.get("pageInfo") or {}
        if not pi.get("hasNextPage") or not pi.get("endCursor"):
            break
        cursor = pi.get("endCursor")
    return out


def gather(repo, pr, me=None):
    """The state dict for one PR. Importable: audit tools build on this, not on argv."""
    if me is None:
        me = gh("api", "user", "-q", ".login").strip()
    skip = set(BOTS) | ({me} if me else set())

    pull = ghj("api", f"repos/{repo}/pulls/{pr}")
    if not pull:
        return {"pr": pr, "repo": repo, "error": "not found"}
    sha = pull["head"]["sha"]
    owner, name = repo.split("/")

    q = (
        'query{repository(owner:"%s",name:"%s"){pullRequest(number:%d){%s}}}'
        % (owner, name, pr, FIELDS)
    )
    g = ghj("api", "graphql", "-f", f"query={q}")
    g = ((g.get("data") or {}).get("repository") or {}).get("pullRequest") or {}

    runs = (ghj("api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100") or {}).get("check_runs", [])
    suites = (ghj("api", f"repos/{repo}/commits/{sha}/check-suites") or {}).get("check_suites", [])
    statuses = ghj("api", f"repos/{repo}/commits/{sha}/status") or {}
    wf_runs = (ghj("api", f"repos/{repo}/actions/runs?head_sha={sha}&per_page=50") or {}).get("workflow_runs", [])
    reviews = [r for r in (g.get("reviews", {}).get("nodes") or [])
               if (r.get("author") or {}).get("login") in BOTS]
    on_head = [r for r in reviews if (r.get("commit") or {}).get("oid") == sha]
    bodies = [r.get("body") or "" for r in on_head]
    newest = max(reviews, key=lambda r: r.get("submittedAt") or "") if reviews else None

    cr_runs = [c for c in runs if c.get("name", "").lower().startswith("coderabbit")]
    bad = re.compile(r"rate limit|paused|skipped|already reviewed", re.I)
    cr_final = bool(cr_runs) and all(
        c.get("status") == "completed"
        and c.get("conclusion") == "success"
        and not bad.search(((c.get("output") or {}).get("title") or "")
                           + ((c.get("output") or {}).get("summary") or ""))
        for c in cr_runs
    )

    # A paused review series stalls every PR in the stack: CodeRabbit says "reviews paused" at the
    # top of its summary and its check run reads "Review paused" / "Skipped". Only
    # `@coderabbitai resume` restarts it.
    # "paused" is a series-level state the bot announces; "skipped"/"rate limited" just mean no review
    # is possible right now (quota or nothing new), and a fresh head with no run yet is neither. Only
    # the explicit pause needs `@coderabbitai resume`; everything else needs a review request.
    pause_re = re.compile(r"\bpaused\b|reviews (?:are )?paused", re.I)
    run_paused = any(pause_re.search(((c.get("output") or {}).get("title") or "")
                                     + ((c.get("output") or {}).get("summary") or ""))
                     for c in cr_runs if c.get("status") == "completed")
    cr_issues = [c for c in paginated(f"repos/{repo}/issues/{pr}/comments?per_page=100")
                 if (c.get("user") or {}).get("login") in BOTS]
    comment_paused = any(pause_re.search(c.get("body") or "") for c in cr_issues[-6:]) if cr_issues else False
    # States that are not verdicts and each need their own recovery action:
    #  * "Rate Limit Exceeded": the bot answers that it did not process the command and will not
    #    retry it, so the command has to be re-posted after the reset — a rate-limited reply is not
    #    a review and not a clean PR.
    #  * paused by the reviewed-commit limit ("automatic reviews for this PR after reaching the
    #    reviewed commit limit"): same recovery as any pause — `@coderabbitai resume`, then a
    #    `full review` once the bot confirms.
    #  * a failed / timed-out CodeRabbit check run: the review itself errored; read the run output
    #    and re-trigger with `@coderabbitai full review`.
    limit_re = re.compile(r"reviewed commit limit", re.I)
    rate_re = re.compile(r"rate limit exceeded", re.I)
    not_processed_re = re.compile(r"did(?:n't| not) process this message", re.I)
    cr_recent = cr_issues[-6:] if cr_issues else []
    rate_limited = any(
        rate_re.search(c.get("body") or "") and not_processed_re.search(c.get("body") or "")
        for c in cr_recent
    ) or any(rate_re.search(((c.get("output") or {}).get("title") or "")
                             + ((c.get("output") or {}).get("summary") or ""))
             for c in cr_runs)
    commit_limit_paused = any(
        limit_re.search(((c.get("output") or {}).get("title") or "")
                        + ((c.get("output") or {}).get("summary") or ""))
        for c in cr_runs
    ) or any(limit_re.search(c.get("body") or "") for c in cr_recent)
    cr_failed = [c for c in cr_runs
                 if c.get("conclusion") in ("failure", "timed_out", "cancelled")]
    in_progress = any(c.get("status") != "completed" for c in cr_runs)
    # A CodeRabbit check-run stays "completed/success" from an EARLIER review of the same
    # head. After a fix push we ask for a new review; the bot creates a NEW run a few
    # seconds later. A poll that lands in that window still sees the stale success and
    # would report "final" — the loop then closes and the next review opens new work.
    # Require the verdict to be newer than the request: compare the run/review timestamps
    # against OMP_CR_REVIEW_SINCE (set by the caller when it asks for a review).
    since = (os.environ.get("OMP_CR_REVIEW_SINCE") or "").strip()
    verdict_after = None
    if since:
        try:
            since_ts = datetime.datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            since_ts = None
        if since_ts is not None:
            ts = since_ts.timestamp()
            run_ts = max([(c.get("completed_at") or c.get("started_at") or "") for c in cr_runs] or [""])
            review_ts = max([(r.get("submittedAt") or "") for r in reviews] or [""])
            candidates = []
            for raw in (run_ts, review_ts):
                if not raw:
                    continue
                try:
                    candidates.append(datetime.datetime.fromisoformat(
                        raw.replace("Z", "+00:00")).timestamp())
                except ValueError:
                    pass
            verdict_after = bool(candidates) and max(candidates) > ts
            if candidates and not verdict_after:
                # The only verdict we can see predates the request: it is stale.
                cr_final = False
    review_state = ("final" if cr_final else
                    "in_progress" if in_progress else
                    "paused" if (run_paused or comment_paused) else "none")
    if not bodies and review_state == "none" and newest:
        bodies = [newest.get("body") or ""]

    actionable = count([r"Actionable comments posted:\s*(\d+)"], bodies)
    outside = count([r"Outside diff range comments \((\d+)\)"], bodies)
    nitpicks = count([r"(?:Nitpick comments|Nitpicks):\s*(\d+)"], bodies)
    additional = count([r"Additional comments:\s*(\d+)"], bodies)
    # "Out of Scope Changes" is a review-body section of findings that carry no thread, so no count
    # and no thread list can see it. It is work.
    oos_blob = "\n".join(bodies)
    out_of_scope = count([r"Out of Scope Changes\s*\((\d+)\)"], bodies) or len(
        re.findall(r"Out of Scope Changes", oos_blob, re.I))

    threads = []
    for t in all_threads(owner, name, pr):
        cs = t["comments"]["nodes"]
        if not cs:
            continue
        logins = {(c.get("author") or {}).get("login") for c in cs}
        if not (logins & set(BOTS)) and not (logins - skip):
            continue
        threads.append({
            "id": t["id"], "resolved": t["isResolved"], "outdated": t["isOutdated"],
            "path": t.get("path"), "line": t.get("line"),
            "authors": sorted(x for x in logins if x),
            "last": (cs[-1].get("body") or "")[:1500], "url": cs[-1].get("url"),
        })

    human_reviews = []
    for r in (g.get("reviews", {}).get("nodes") or []):
        login = (r.get("author") or {}).get("login")
        if login in skip:
            continue
        human_reviews.append({"author": login, "state": r.get("state"), "at": r.get("submittedAt"),
                              "on_head": (r.get("commit") or {}).get("oid") == sha,
                              "body": (r.get("body") or "")[:4000]})

    human = []
    for c in paginated(f"repos/{repo}/issues/{pr}/comments?per_page=100"):
        login = (c.get("user") or {}).get("login")
        if login in skip:
            continue
        human.append({"kind": "issue", "author": login, "at": c.get("created_at"),
                      "url": c.get("html_url"), "body": (c.get("body") or "")[:1500]})
    for c in paginated(f"repos/{repo}/pulls/{pr}/comments?per_page=100"):
        login = (c.get("user") or {}).get("login")
        if login in skip:
            continue
        human.append({"kind": "review", "author": login, "at": c.get("created_at"),
                      "url": c.get("html_url"), "path": c.get("path"),
                      "body": (c.get("body") or "")[:1500]})

    # Other review bots (e.g. autocraft-bot) post reviews or issue comments too. They are not
    # CodeRabbit and not a human reviewer, but their findings are work: detect any non-housekeeping
    # account whose login looks like a bot and report it so the loop reads and addresses it.
    housekeeping = {"coderabbitai", "coderabbitai[bot]", "dependabot", "dependabot[bot]",
                    "github-actions", "github-actions[bot]", "sonarcloud", "codecov",
                    "renovate", "renovate[bot]", "allcontributors", "allcontributors[bot]",
                    "sonarcloud[bot]", "codecov[bot]"}
    bot_re = re.compile(r"\[bot\]$|bot$", re.I)
    other_bots = {}

    def _note_bot(login, on_head_flag=False):
        if not login or login == me or login.lower() in housekeeping:
            return
        if not bot_re.search(login):
            return
        d = other_bots.setdefault(login, {"reviews": 0, "on_head": False, "comments": 0,
                                          "threads": 0})
        if on_head_flag:
            d["on_head"] = True

    for r in (g.get("reviews", {}).get("nodes") or []):
        login = (r.get("author") or {}).get("login")
        if login and login.lower() not in housekeeping and bot_re.search(login):
            _note_bot(login, (r.get("commit") or {}).get("oid") == sha)
            other_bots[login]["reviews"] += 1
    for c in paginated(f"repos/{repo}/issues/{pr}/comments?per_page=100"):
        login = (c.get("user") or {}).get("login")
        if login and login.lower() not in housekeeping and bot_re.search(login):
            _note_bot(login)
            other_bots[login]["comments"] += 1
    for c in paginated(f"repos/{repo}/pulls/{pr}/comments?per_page=100"):
        login = (c.get("user") or {}).get("login")
        if login and login.lower() not in housekeeping and bot_re.search(login):
            _note_bot(login)
            other_bots[login]["comments"] += 1

    body = pull.get("body") or ""
    checklist = {
        "total": len(re.findall(r"^- \[ \]", body, re.M)) + len(re.findall(r"^- \[x\]", body, re.M | re.I)),
        "unchecked": len(re.findall(r"^- \[ \]", body, re.M)),
    }

    review_decision = (g.get("reviewDecision") or "").strip()
    # Only the *latest* review per author counts: an earlier CHANGES_REQUESTED is superseded by a
    # later APPROVED (or by the same reviewer re-reviewing the new head).
    latest_by_author = {}
    for r in sorted(human_reviews, key=lambda r: r.get("at") or ""):
        latest_by_author[(r.get("author") or "").lower()] = r
    blocking_reviews = [r for r in latest_by_author.values()
                        if (r.get("state") or "").upper() == "CHANGES_REQUESTED"]
    repo_checks = [c for c in runs if not c.get("name", "").lower().startswith("coderabbit")]
    wf_planned = [w for w in wf_runs if (w.get("conclusion") or "") == "action_required"]
    ci_absent = not repo_checks and (not wf_runs or len(wf_planned) == len(wf_runs))

    cross = [{"number": (e.get("source") or {}).get("issue", {}).get("number"),
              "title": (e.get("source") or {}).get("issue", {}).get("title"),
              "state": (e.get("source") or {}).get("issue", {}).get("state")}
             for e in paginated(f"repos/{repo}/issues/{pr}/timeline?per_page=100")
             if e.get("event") == "cross-referenced"]

    out = {
        "pr": pr, "repo": repo, "head": sha, "branch": pull["head"]["ref"],
        "mergeable": pull.get("mergeable"), "merge_state": pull.get("mergeable_state"),
        "cr": {
            "review_state": review_state,
            "paused": review_state == "paused",
            "on_head": bool(on_head) or cr_final,
            "run_final": cr_final,
            "verdict_after": verdict_after,
            "newest_review_at": (newest or {}).get("submittedAt"),
            "actionable": actionable, "outside_diff": outside,
            "nitpicks": nitpicks, "additional": additional,
            "out_of_scope": out_of_scope,
            "rate_limited": rate_limited,
            "commit_limit_paused": commit_limit_paused,
            "cr_failed": [c.get("name") for c in cr_failed],
        },
        "unresolved_threads": [t for t in threads if not t["resolved"]],
        "resolved_threads": len([t for t in threads if t["resolved"]]),
        "human_reviews": human_reviews,
        "human_comments": human,
        "other_bots": other_bots,
        "cross_refs": [c for c in cross if c.get("number")],
        "review": {
            "decision": review_decision or ("CHANGES_REQUESTED" if blocking_reviews else None),
            "blocking_reviews": [{"author": r["author"], "at": r["at"]} for r in blocking_reviews],
        },
        "checklist": checklist,
        "ci_absent": ci_absent,
        "blockers": [],
        "ci": {
            "total": len(runs),
            "skipped": [c["name"] for c in runs if c.get("conclusion") == "skipped"],
            "failed": [{"name": c["name"], "url": c["html_url"]} for c in runs
                       if c.get("conclusion") in ("failure", "timed_out", "cancelled", "action_required")],
            "pending": [c["name"] for c in runs if c.get("status") != "completed"],
        },
    }
    b = out["blockers"]
    if actionable or outside or additional:
        b.append(f"coderabbit: {actionable} actionable / {outside} outside-diff / {additional} additional")
    if out["cr"]["paused"]:
        b.append("coderabbit: reviews paused on this head (post '@coderabbitai resume')")
    if out["cr"]["commit_limit_paused"]:
        b.append("coderabbit: series paused by the reviewed-commit limit (post '@coderabbitai resume', "
                 "then '@coderabbitai full review' once it confirms)")
    if out["cr"]["rate_limited"]:
        b.append("coderabbit: rate limited on this head — the bot did not process the command; "
                 "re-post '@coderabbitai full review' after the reset")
    if out["cr"]["cr_failed"]:
        b.append("coderabbit: check run failed (" + ", ".join(out["cr"]["cr_failed"])
                 + ") — read the run output and re-trigger with '@coderabbitai full review'")
    if out["cr"]["out_of_scope"]:
        b.append(f"coderabbit: {out['cr']['out_of_scope']} 'Out of Scope Changes' section(s) in the "
                 "review body — enumerate and close each by name")
    if out["unresolved_threads"]:
        b.append(f"threads: {len(out['unresolved_threads'])} unresolved")
    if blocking_reviews:
        b.append("review: CHANGES_REQUESTED by " + ", ".join(r["author"] for r in blocking_reviews))
    for login, d in out["other_bots"].items():
        if d["on_head"]:
            b.append(f"review bot {login}: {d['reviews']} review(s), {d['comments']} comment(s) — "
                     "read and address its findings, then re-request its review on the new head")
    if out["ci"]["failed"]:
        b.append("ci: " + ", ".join(c["name"] for c in out["ci"]["failed"]))
    if out["ci"]["pending"]:
        b.append("ci: still running — " + ", ".join(out["ci"]["pending"]))
    if ci_absent:
        b.append("ci: no workflow ran on this head (action_required / empty status)")
    # Conflicts are ambient in a fast-moving repository: the base can move within hours, so a dirty
    # branch is expected state, not a blocker. `mergeable` stays in the output as information.
    if checklist["unchecked"]:
        b.append(f"checklist: {checklist['unchecked']} unchecked item(s) in the PR body")

    return out


def main():
    argv = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not argv:
        print(__doc__)
        return 2
    pr = int(argv[0])
    repo = resolve_repo(None)
    if "--repo" in sys.argv:
        repo = sys.argv[sys.argv.index("--repo") + 1]
    if not repo:
        print(json.dumps({"pr": pr, "error": "no repo (pass --repo or PR_REPO)"}))
        return 2
    out = gather(repo, pr)
    print(json.dumps(out, indent=1))
    return 0 if "error" not in out else 1


if __name__ == "__main__":
    sys.exit(main())
