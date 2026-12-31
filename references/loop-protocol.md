# Loop protocol (full text)

This is the operational version of the loop. It assumes `gh` is authenticated as the PR author and
that the author may be read-only on the upstream repository.

## Cadence and accounting

- Interval: 300 s between iterations. Wait budget: **20,000 iterations**
  (`scripts/wait_verdict.py`), a runaway stop rather than a target.
- `in_progress`, `pending`, `none`, and `paused` are wait states, not outcomes. The loop does not end
  and a PR is not "clean" until CodeRabbit reports `final` on the current head.
- A subagent request cap (~200) is a hand-off trigger, never a reason to report done. Hand the wait to
  `scripts/wait_verdict.py` outside the agent and wake an agent only when the verdict lands or a check
  fails.
- Budgets are safety caps, not goals. When the user raises the cap (2400 → 24000), the loop simply
  continues.
- An iteration that only waits on a speed-limited CodeRabbit does **not** count; time spent waiting
  on quota is free. Use it for the non-CR work: local gates, replay items, registry rows, CI logs.
- Never end a loop because of a model/request cap. Write the hand-off into the log and leave the
  branch in a state the next agent can pick up without archaeology.

## Per-iteration order

1. **State.** `python prstate.py <PR>` (with `PR_REPO=<owner>/<repo>` when not the default). Read
   `cr.actionable`, `cr.outside_diff`, `cr.additional`, `unresolved_threads`, `ci.failed`,
   `ci.pending`, `mergeable`.
2. **Conflicts only when they block you.** Both code and docs move every few hours here, so a dirty
   branch is expected — do not chase it. Merge (`git fetch origin main && git merge origin/main`) only
   when a push is rejected, when CI cannot run without it, or when a maintainer asks; resolve keeping
   both intents, regenerate generated files inside the worktree, run the gate, push fast-forward.
3. **CodeRabbit.** Fix findings; reply with the fixing commit; resolve the thread. Body-only
   findings (outside-diff, additional, unverified) have no thread — record the fix in a PR comment.
4. **Make CI pass.** After every push, wait for the runs on that exact SHA and treat every failed or
   pending check as an open finding. Read `gh run view <id> --log-failed`, reproduce the failing gate
   step locally, fix it, push, and repeat. Never weaken a test. Do not finish while anything is
   queued/in-progress/failed; `action_required` means CI never ran (fork PR) — run the full repo gate
   locally and attach the transcript, but do not call it green.

   Triage by the failed step: `fmt` → run the formatter; `clippy` → exact `-D warnings` fixes;
   `test`/`doctest` → run the named test, fix code or a genuinely stale test, never delete the
   assertion; generated gates (`assets`/`layers`/`parity`/`keytips`) → regenerate and commit;
   dependency/lock → fix the manifest/lock; missing wasm target → environment-blocked with the
   `E0463` evidence, not green; runner-only failure → compare base and rerun only if provably
   unrelated. Never edit CI to make a red step disappear.
5. **Humans.** Implement each review point; reply bullet-by-bullet; `@<login> ready`.
6. **CodeRabbit liveness.** If the head has no completed successful run and no run is in progress:
   post `@coderabbitai full review` (once per head SHA per quota window) and, when the bot reports
   paused, `@coderabbitai resume`. `@coderabbitai review` is ignored in the skipped/paused state.
7. **Sleep 300 s.**

## Commands

```bash
# state
python prstate.py 1234                     # default repo
PR_REPO=owner/repo python prstate.py 1234

# wait outside the agent (never report done at in_progress)
python wait_verdict.py --repo OWNER/REPO --pr 1234              # final verdict on head
python wait_verdict.py --repos OWNER/A,OWNER/B --until clean    # stop-condition wait
# human re-review is OPT-IN only (the user explicitly asks to wait for a named human):
# human timing is random (days), so the loop never waits for a human by default
python wait_reviewer.py --repo OWNER/REPO --pr 1234 \
  --reviewer FredApps --hours 24 --interval 300

# reply in a review thread (id from state output) then resolve it
gh api repos/OWNER/REPO/pulls/1234/comments/<comment_id>/replies -f body="Fixed in <sha>: ..."
gh api graphql -f query='mutation { resolveReviewThread(input:{threadId:"<id>"}) { thread { isResolved } } }'

# CodeRabbit nudges
gh pr comment 1234 --repo OWNER/REPO --body "@coderabbitai resume"
gh pr comment 1234 --repo OWNER/REPO --body "@coderabbitai full review"

# CI (part of every iteration, not a final check)
gh pr checks 1234 --repo OWNER/REPO
gh run list --repo OWNER/REPO --commit <sha> --limit 20
gh run view <run_id> --repo OWNER/REPO --log-failed
# reproduce the failing gate step locally before pushing a fix
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo nextest run --workspace --lib --bins --tests   # or the repo's documented gate

# push (fork remote resolves to the author's fork)
git push <remote> HEAD:<branch>
```

## The repo's own gate (do not skip it)

Find the documented quality command in `AGENTS.md` / `CONTRIBUTING.md` / CI workflow — in the craft
repos it is `cargo xtask ci` (fmt, clippy `-D warnings`, tests, doctests, assets, brands, layers,
wasm, cleanroom). Run it **end to end** on the head you are about to push, not just the touched
crates. Record, per step: command, exit code, first failing output.

```bash
cargo xtask ci 2>&1 | tee /tmp/xtask-ci.log; echo "exit=$?"
# or step by step, same order, recording each:
cargo fmt --all -- --check; echo "fmt=$?"
cargo clippy --workspace --all-targets -- -D warnings; echo "clippy=$?"
cargo test --workspace --all-targets; echo "test=$?"
cargo xtask assets; cargo xtask brands; cargo xtask layers; cargo xtask wasm; cargo xtask cleanroom
```

If a step fails and it is not your change, prove it on upstream `main` (scratch worktree or stash,
same command) and report both outputs. Do not "fix" it in your PR and do not tick it.

PR checklists: `gh pr view <PR> --json body` then tick only what passed —

```bash
gh pr view 1234 --json body --jq .body > body.md   # edit "- [ ]" → "- [x]" for green steps only
gh pr edit 1234 --body-file body.md
```

Then reply **to the blocking review**, naming the reviewer, with commands, per-step results and the
head SHA. A general PR comment is not an answer to a `CHANGES_REQUESTED` review.

## Human review state is a gate

Every iteration, read it — not once at the start:

```bash
gh pr view 1234 --json reviewDecision,reviews \
  --jq '{decision: .reviewDecision, reviews: [.reviews[]|{a:.author.login,s:.state,at:.submittedAt,commit:(.commitId // "")}]}'
```

- `reviewDecision: CHANGES_REQUESTED` blocks regardless of CodeRabbit counts.
- An `APPROVED` from before your latest push is stale; treat the head as unreviewed.
- The reviewer's asks are the work list: implement, then answer bullet-by-bullet, then `@<login> ready`.
- `Status: waiting_author` inside a review body means exactly that: the author must act.

## Fork CI: absent is not green

```bash
gh pr checks 1234                       # may list only CodeRabbit
gh api repos/OWNER/REPO/commits/<sha>/check-suites --jq '.check_suites[]|"\(.app.slug) \(.status) \(.conclusion)"'
gh api repos/OWNER/REPO/actions/runs?head_sha=<sha> --jq '.workflow_runs[]|"\(.name) \(.status) \(.conclusion)"'
```

`action_required` on every workflow, an empty `/statuses` (`total_count: 0`), and a `pending`
combined status mean: no CI ran. Record it as absent, attach the local gate transcript, and expect a
maintainer to ask for exactly that.

## Wording for the PR body

State the stacked/limited situation explicitly so the maintainer does not read stale counts as open
work:

> Review status: 0 actionable findings in files this PR owns. The `actionable: 3` in CodeRabbit's last
> body refers to prerequisite-owned files (`crates/dax/...`), answered with the owning PR's commits
> (`<sha>`), and its threads are resolved. Hosted workflows on this fork require maintainer approval;
> local gate: `<commands and results>`.

## Failure modes seen in practice

| Symptom | Cause | Fix |
|---|---|---|
| `actionable: 0` but a finding is still open | newest review is an empty stub | aggregate counts per head, not per newest review |
| Thread resolved, count unchanged | count is per review body, not state | record it as stale in the PR body and log |
| Review shows `Major comments: N` but only a few inline entries | CodeRabbit's split-finding format moves the rest to `Review comments that did not fit the review summary for <sha> (part k/n)` issue comments | run `scripts/collect_cr_findings.py --repo OWNER/REPO --pr N`; this is additive to prstate/audit, not a replacement |
| PR shows 0 CodeRabbit findings but the review body lists `Major comments: N` | CodeRabbit moved findings that did not fit into collapsed review-body sections and issue comments titled "Review comments that did not fit the review summary"; counts do not include them | read the latest review body and those issue comments; verify each Major/Critical against the head |
| Thread resolved but the defect is still in the code | `isResolved` is a UI flag, not a code state; resolving needs no fix | re-read the cited lines on the current head, comment with evidence and fix it |
| An outside-diff finding silently disappears | later reviews only count findings in the changed files | keep a ledger of body-only findings and close each by commit; verify against the code, not the count |
| CodeRabbit never re-reviews | skipped/paused/rate limited | `@coderabbitai resume` + `@coderabbitai full review`, one per head per window |
| CodeRabbit says "reviews paused" | the series was paused (often stack-wide) and will not restart itself | `@coderabbitai resume`, confirm the reply "Reviews resumed", then request the review for the head |
| Two PRs fix the same defect differently | duplicated code across stacks | findings registry: claim before fixing |
| CI red only on Windows | env lint, font glyphs, CRLF parity check | prove it pre-existing on `main`, record, rely on the Linux gate |
| Every split PR rate-limited at once | shared OSS review pool | one outstanding request, dependency order |
