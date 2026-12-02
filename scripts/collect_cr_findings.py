#!/usr/bin/env python3
"""Collect CodeRabbit's newer split review findings.

CodeRabbit now posts a review body with severity totals ("Major comments: 26",
"Minor comments: 82", "Nitpick comments: 1") and moves the overflow into issue
comments titled "Review comments that did not fit the review summary for <sha>
(part k/n)".  This is additive to the older inline / outside-diff / additional
formats; keep using prstate.py and audit_prs.py for those.

Usage:
    python collect_cr_findings.py --repo OWNER/NAME --pr 1234
    python collect_cr_findings.py --repo OWNER/NAME --pr 1234 --json
"""
import argparse
import json
import re
import subprocess
import sys

SEV = r"(?:Critical|Major|Minor|Nitpick)"
COUNT = re.compile(rf"{SEV} comments(?: \(continued\))?:?\s*(\d+)")
SEV_HEAD = re.compile(rf"({SEV}) comments(?: \(continued\))?:?\s*(\d+)")
BODY_SEV = re.compile(rf'<summary>.*?alt="({SEV})".*?>\s*(\d+)</summary>', re.S)
PATH_HEAD = re.compile(r"<summary>([^<]+):\s*\d+</summary>")
LI = re.compile(r"<li>.*?<a href=\"([^\"]+)\">(.*?)</a>", re.S)
CR_ID = re.compile(r"<!-- cr-comment:v1:([0-9a-f]+) -->")
LINE = re.compile(r"`([0-9]+(?:-[0-9]+)?)`")


def gh(*args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True)
    if p.returncode:
        sys.exit(p.stderr.strip() or f"gh {' '.join(args)} failed")
    return p.stdout


def api_items(path):
    out = gh("api", "--paginate", path, "--jq", ".[]")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--head", help="head SHA to collect (default: PR head)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    repo, pr = a.repo, a.pr
    head = a.head or gh("api", f"repos/{repo}/pulls/{pr}", "--jq", ".head.sha").strip()

    reviews = [r for r in api_items(f"repos/{repo}/pulls/{pr}/reviews?per_page=100")
               if (r.get("user") or {}).get("login") in ("coderabbitai", "coderabbitai[bot]")]
    comments = [c for c in api_items(f"repos/{repo}/issues/{pr}/comments?per_page=100")
                if "did not fit the review summary" in (c.get("body") or "")
                or "coderabbit-collapsed-overflow" in (c.get("body") or "")]

    findings = []

    # New review body: severity summary with inline entries.
    for r in reviews:
        body = r.get("body") or ""
        if r.get("commit_id") not in (None, "", head):
            continue
        for sev, n in BODY_SEV.findall(body):
            if not n.isdigit():
                continue
        for m in re.finditer(rf'<summary>.*?alt="({SEV})".*?>\s*(\d+)</summary>(.*?)(?=<summary>|\Z)', body, re.S):
            sev, _n, seg = m.group(1), m.group(2), m.group(3)
            for url, title in LI.findall(seg):
                line = LINE.search(seg)
                findings.append({
                    "severity": sev, "title": re.sub(r"<[^>]+>", "", title).strip(),
                    "path": "", "line": line.group(1) if line else "", "url": url,
                    "source": "review-summary",
                })
            if not LI.search(seg):
                # Nitpick entries are div/strong blocks with the path and line inline.
                for tm in re.finditer(r"<li>.*?<strong>(.+?)</strong>.*?<code>([^<]+)</code>.*?lines?\s*<code>([^<]+)</code>", seg, re.S):
                    findings.append({
                        "severity": sev, "title": re.sub(r"<[^>]+>", "", tm.group(1)).strip(),
                        "path": tm.group(2).strip(), "line": tm.group(3).strip(),
                        "url": "", "source": "review-summary",
                    })

    # Follow-up issue comments for this head.
    for c in comments:
        body = c.get("body") or ""
        if head not in body and f"coderabbit-collapsed-overflow:v1:{head}" not in body:
            continue
        sev = None
        # Walk severity headers and path sections in order.
        events = [(m.start(), "sev", m.group(1)) for m in SEV_HEAD.finditer(body)]
        events += [(m.start(), "path", m.group(1).strip()) for m in PATH_HEAD.finditer(body)]
        events.sort()
        # Split by path sections, keeping the nearest preceding severity.
        path_hits = list(PATH_HEAD.finditer(body))
        for i, pm in enumerate(path_hits):
            current_path = pm.group(1).strip()
            start = pm.end()
            end = path_hits[i + 1].start() if i + 1 < len(path_hits) else len(body)
            seg = body[start:end]
            preceding = [m for m in SEV_HEAD.finditer(body[: pm.start()])]
            sev = preceding[-1].group(1) if preceding else "Major"
            parts = CR_ID.split(seg)
            # parts: block, id, block, id, ... -- the id closes the block before it.
            for j in range(0, len(parts), 2):
                block = parts[j]
                cid = parts[j + 1] if j + 1 < len(parts) else ""
                severity = re.search(rf"alt=\"({SEV})\"", block)
                line = LINE.search(block)
                title = re.search(r"·\s*\*\*[^*\n]+\*\*\s*\n+\s*\*\*(.+?)\*\*", block, re.S)
                if not title:
                    title = re.search(r"<strong>(.+?)</strong>", block, re.S)
                if not title:
                    title = re.search(r"\*\*(.+?)\*\*", block, re.S)
                body_text = block.split("<!-- ai-agent-prompt:start -->")[0]
                findings.append({
                    "severity": (severity.group(1) if severity else sev),
                    "title": re.sub(r"<[^>]+>", "", title.group(1)).strip() if title else "",
                    "path": current_path, "line": line.group(1) if line else "",
                    "url": c.get("html_url", ""), "source": "overflow",
                    "cr_comment": cid, "body": re.sub(r"<[^>]+>", "", body_text).strip()[:4000],
                })

    # Deduplicate by cr id, else path+line+title.
    seen, unique = set(), []
    for f in findings:
        key = f.get("cr_comment") or (f.get("path"), f.get("line"), f.get("title"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(f)

    counts = {}
    for f in unique:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    out = {"repo": repo, "pr": pr, "head": head, "counts": counts, "findings": unique}
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"{repo}#{pr} head {head[:8]}: {len(unique)} new-format findings {counts}")
        for f in unique:
            loc = f"{f.get('path','')}:{f.get('line','')}".strip(":")
            print(f"- [{f['severity']}] {loc} {f['title']}  {f.get('url','')}")


if __name__ == "__main__":
    main()
