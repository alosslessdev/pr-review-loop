---
name: pr-review-loop
description: Drive open pull requests to a machine-checked clean state — CodeRabbit findings, CI failures, merge conflicts and human review comments — with per-PR subagent loops, a shared findings registry, and a stacked-PR split playbook. Use when asked to resolve review comments on one or more PRs, to keep a PR green until review is done, or to split a monolithic PR into reviewable pieces.
metadata:
  version: "27"
---

# PR review loop

The loop exists because "address the review comments" is not a task with an end; it is a state to
reach and hold. This skill defines that state precisely, the polling cadence, and the coordination
rules that stop several agents from fixing the same defect twice.

## 0a. Delegate: at least one subagent per PR

Addressing review comments on one or more PRs is orchestration work, not an editing task for the
parent. **Spawn at least one subagent per PR** (a `task` entry per PR, in one batch when the harness
supports it) and let each subagent own its PR end to end: read `prstate.py`, fix the findings, run
the proving tests, commit, push, reply in the threads, resolve them, and report the new head SHA.

- The parent must **not** edit a branch a subagent owns. It coordinates instead: shared build
  locks/`CARGO_TARGET_DIR`s, the findings registry, CodeRabbit's per-repo review slot (one
  outstanding `full review` at a time), and the final re-audit.
- Give every subagent the PR number and repo, head SHA, exact findings (quote the review body),
  its worktree path, the build/test command, and the reply format. A subagent without that context
  re-derives it and burns its budget.
- One PR may get more than one subagent only when its slices are truly independent; never split one
  finding across agents.
- The parent re-reads live state after the subagents report. A subagent's "done" is a claim, not a
  measurement.

## 0. Identity

Every GitHub interaction — comments, review replies, `@coderabbitai` commands, thread resolution,
closing, labels — must run as the PR's author. Before the first command and again after any shell or
subagent that may have switched accounts:

```bash
gh auth switch --user <author>
gh api user --jq .login        # must print <author>
```

`gh auth switch` is global to the host, so another agent switching accounts silently changes yours.
A token for a different account cannot resolve that author's threads or close their PR (`FORBIDDEN`),
and its comments carry the wrong name. Re-check identity before every write.

## 0b. Timeline

Expect up to **~200 hours** for a full loop when several PRs share one CodeRabbit review pool and the
split-finding format keeps adding follow-up rounds. The gate alone can take an hour on a large workspace;
CodeRabbit's full review waits on its hourly quota and queue (~1 h, predictable and waited for);
AutoCraft's review lands within ~1 h of the last push (also waited for). **Human reviews are different:
their timing is random and can take days — human reviews are NOT a stop condition and are never
waited for.** They are addressed only when (a) they happen to arrive while the loop is waiting for
something else (a CI run, a CodeRabbit verdict), or (b) the user says "address everything" / asks for
new reviews after the last push — then the audit sweep picks up every human review newer than the
push. A human review that has not arrived is not a pending state and never keeps a loop open. The
loop ends at the machine-checked clean state (CodeRabbit `final` on the head, 0 unresolved, CI
green). Do not compress this by declaring clean early: a
`pending`/`in_progress` verdict is a wait, and every fix round creates a new head that needs its own
verdict. Use `wait_verdict.py` outside the agent, commit before long runs, and respawn the loop when
the waiter wakes.

## 1. Define the stop condition before starting

A PR is done when — and only when — **two things are true**, re-read from the live API rather than
remembered:

**CI is part of the loop, not a final look.** After every push, wait for the workflow runs created
for that exact SHA. A failing or in-progress check is an open finding: read
`gh run view <id> --log-failed`, reproduce the failing gate locally, fix the cause, push, and repeat.
Do not report clean, hand off, or start a review wait while a check on that head is running or failed.
`action_required` / no run is **absent CI, not green**: run the repo gate end to end locally and attach
the transcript, but say CI did not run.

**CI failures are adjusted in code, config or test — never by weakening the gate.** Triage the exact
failed step and reproduce that command locally:

| Failed step | Adjustment |
|---|---|
| `fmt` | run the repo formatter, commit only the formatting |
| `clippy` | run the exact `-D warnings` command, fix every lint (no `allow` unless the lint is wrong) |
| `test` / `doctest` | run the named failing test, fix code or a genuinely stale test — never delete the assertion |
| `assets` / `layers` / `parity` / `keytips` | run the corresponding `xtask`, commit the generated file |
| dependency / lockfile | fix the manifest or refresh the lock; do not pin around the failure |
| `wasm`/target missing on this host | **environment-blocked**: record it with the exact `E0463` evidence, do not call it green |
| runner infrastructure | compare the same step on the base branch; rerun only when the failure is provably unrelated |

After every fix, push and watch the **new** SHA. A failure is never closed by rerun alone.

1. **Every GitHub check on the current head is green** — the repo's `gate`, CodeRabbit, SonarCloud,
   and any other workflow, and you have watched the newest push's runs to completion. **`skipped` is
   fine** — what matters is that every check which actually *ran* is green. `pending`/`in_progress` is
   not green (wait it out), `action_required` is absent rather than green (fork PRs need maintainer
   approval), and a check that failed once must be fixed, not re-run until it passes. The failing
   gate's own step is the authority: `fmt`, `clippy`, `test`, `keytips`, `parity`, `docs`, etc.
2. **CodeRabbit has been looped to clean** — all of:
   - every actionable comment addressed (0 actionable, 0 outside-diff, 0 additional on the head);
   - no new ones after the last review: the newest review is *on the current head*, so nothing is
     waiting to be reviewed;
   - reviews are **unpaused and settled**: `review_state: final` on the current head.
     `in_progress` is a WAIT state, never a terminal one — run `scripts/wait_verdict.py`;
     `paused` needs `@coderabbitai resume` first, and a new head — including a merge of `main` — does
     not unpause it;
   - all threads resolved, each reply naming its fixing commit;
   - **nitpick comments are ignored** — they never block, never need a reply, and are not counted.
   Human reviews are **not** part of the stop condition: they are random-timed and never waited for.
   Address one only if it arrived while you were waiting for something else, or when the user asks
   for all new reviews after the last push addressed.

**A `pending`, `in_progress`, `none`, or `paused` review state is never "done".** The waiter is
`scripts/wait_verdict.py` (default **20,000 iterations**). Do not end a run, report clean, or hand off
as finished while it reports `in_progress`: the verdict has not landed. A subagent's ~200-request soft
cap is a trigger to hand off to the waiter or respawn — never a reason to call the PR clean.

Mergeability, conflicts with `main`, and whether a maintainer has merged are **not** part of "done" —
see the note on mergeable below. Everything below elaborates those two points:

- CodeRabbit: `0 actionable`, `0 outside-diff`, `0 additional/unverified` findings on the **current
  head**, and `0` unresolved review threads.
- CodeRabbit ran on that head: `cr.review_state` is `final` — check run `completed` with conclusion
  `success` and a title like `Finished` / `Review completed`. `skipped`, `neutral`,
  `"Review rate limited"`, `"Review paused"` do **not** count; a paused series means nobody will ever
  review that head until `@coderabbitai resume` is posted.
- **A green CodeRabbit check-run is not a verdict on this head.** `gh pr checks` showing CodeRabbit
  `pass` only means some check run completed; the review that matters is the CodeRabbit review whose
  `commit_id` equals the **current head**. A `@coderabbitai full review` request (or the automatic
  review after a push) lands minutes later on that same head: if you call the PR done the moment the
  check turns green, the review arrives afterwards and opens a new wave (head `6d355ecd2` on
  gridcraft#3411 was declared clean on a green check, then the 05:57Z review on that same head raised
  18 threads). Before reporting done, read `scripts/prstate.py` and require `on_head: true` and
  `review_state: final` with 0 unresolved. If a review was requested on the head and no review with
  `commit_id == head` exists yet, it is a WAIT state — wait for it, never call it clean.
- CI green on that head (no failed, no pending). A fork PR whose workflows sit in `action_required`
  is *not* a failure — record the local gate as evidence instead.
- **Conflicts are not normally chased.** The default is to leave a dirty branch alone; it will go
  dirty again and resolving it discards a review verdict.
- **User-directed batch conflict pass (explicit override).** After a large refactor, or whenever the
  user says "resolve all conflicts, merge main once, then restart the loop on all PRs", that
  authorises a one-time merge of `upstream/main` into **every conflicting PR in the named batch**,
  one dedicated merge commit per PR, preserving both intents. This is an explicit exception to the
  normal no-conflict-chasing rule, not the default cadence. Re-run the audit/CodeRabbit loop after
  the merge heads land.
- **User-directed single main merge.** When the user says "merge with main once, then run the loop
  again from the beginning", do exactly that: fetch the latest `upstream/main` once; merge it only
  into PRs whose live `mergeable` is `CONFLICTING` (leave mergeable PRs alone); keep one merge commit
  per PR separate from the fixes, resolve preserving both intents, run the targeted tests, push, then
  restart the loop at the audit/CodeRabbit-review step on the new heads. Do not chase `main` as it
  advances and do not merge a mergeable PR just to refresh it.
- Mergeable is **information, not a gate** — for code *and* docs. Both move every few hours here, so a
  dirty branch is expected state and chasing it is busywork that produces a new head and discards a
  green verdict. Merge only when a push is actually rejected, when CI cannot run without it, or when a
  maintainer asks. Never let a conflict keep a loop alive.
- **The one hard exception: a conflicted PR runs no CI at all.** GitHub does not build the synthetic
  merge ref for a `CONFLICTING` PR, so `pull_request` workflows are never created — there is no run to
  be `action_required`, none to fail, none to approve. `gh pr checks` comes back empty and every
  "no failed, no pending" reading is vacuously true while nothing has been tested. Verify with
  `gh api repos/O/R/actions/runs?head_sha=<sha>` (empty = never ran) and `gh pr view N --json mergeable`.
  When a branch is conflicted *and* you need a measured check (a coverage/duplication gate, a test that
  has never run on the head), resolving is the only way to obtain evidence: merge `origin/main`,
  resolve preserving both intents, keep the merge commit separate from feature work, and say in the PR
  why. Resolve for no other reason.
- Every human review/comment addressed: implemented, or answered with the commit that already does it.

Nitpicks **never** block. A stale count in a review body whose threads are all resolved is not work —
say so in the PR body and move on.

**"Done" is a measurement on a head, never a conclusion you carry forward.** A verdict can land
seconds after you report clean — this session produced two PRs declared green that immediately took 3
and 2 new findings from a review already in flight. Never report from remembered counts: re-read
`prstate.py` for the exact SHA you are about to name, and treat any review timestamped after your last
push as new work. Equally, a body-only `Additional comments: N` or `Out of Scope Changes` section is
work — answer it with a commit or with `file:line` evidence; do not let it sit because its thread
count is 0.

**Outside-diff findings do not reappear.** They carry no thread, so a later review that only sees the
changed files drops them from its counts while the defect is still in the code. Keep a ledger (the
registry, or a PR comment) of every outside-diff and additional finding raised on the branch, and
close each one by name — commit plus the sentence saying what changed. "The latest review says 0" is
not evidence that an earlier body-only finding was fixed; check the code.

## 1b. Two gates that are not CodeRabbit

**The maintainer's own gate.** A repo usually has a documented quality command —
`cargo xtask ci`, `make check`, `npm run ci`. Run it **in full and early**, not "the touched crates
only". A partial run is not evidence, and reviewers block on exactly that:

> `cargo xtask ci` is incomplete or unchecked on this PR. Run it end to end (fmt, clippy, tests,
> assets, brands, layers, wasm), tick the checklist when green, and reply here with the outcome.

When a PR template carries a checklist, tick only what actually passed this run, leave anything
pre-existing unticked with its evidence beside it, and answer the review with the commands, per-step
exit codes and head SHA. Never tick an item on a partial run; never mark a step green because it
"should" pass.

**Human review state.** `CHANGES_REQUESTED` is a blocking gate even when every CodeRabbit count is
zero — but only the **latest review per author** counts: an earlier request for changes is superseded
when the same reviewer later approves or re-reviews. A tool that flags every historical
`CHANGES_REQUESTED` will report three "blockers" on PRs that were approved weeks ago. Read
`reviewDecision` where the repo enforces reviews, and otherwise take the newest review per reviewer.
An `APPROVED` from before your last push is stale in the other direction. Reply *to the review* (not just a PR comment) and address the reviewer.

**Fork CI is not green, it is absent.** A fork PR often shows only CodeRabbit in `gh pr checks`, with
the combined status `pending` because `total_count` is 0 and the workflow runs sit in
`action_required`. That means nothing ran. Say so explicitly, attach the local gate transcript, and
do not record it as a pass.

**A check that "runs" can also decline to do its job.** The SonarCloud workflow completes `success`
while its log says `SONAR_TOKEN is not available (e.g. a fork pull request); skipping SonarCloud
scan` — the app check then keeps reporting a number **pinned to an older SHA**. Two consequences:
- A red Sonar/coverage number may be *stale*, not measured on your head. Read the workflow log and the
  analysis timestamp before believing it; `11.4% duplication` measured five commits ago is not a
  finding about this code.
- Such a gate cannot be turned green from a fork PR. Record it as an infra blocker with the log line as
  evidence, never as green, and never "fix" it by editing repo-wide quality config (`sonar.exclusions`,
  `cpd.exclusions`) without an explicit user decision — propose the numbers and let them choose.

**Approval you cannot give.** Before promising a fork run will go green, check
`gh api repos/O/R --jq .permissions`. If the active account has only `pull`, every `action_required`
run needs a maintainer click; say so once with the run IDs, stop retrying, and record it.

**"Review completed with incomplete coverage"** is a completed verdict: 0 findings, 0 threads, accept it
and carry the coverage caveat into the report. It is not the same state as `skipped`/`rate limited`,
which carry no verdict at all.

## 2. Loop mechanics

Iterate with a fixed interval (5 minutes is right: long enough for CI and CodeRabbit, short enough
to react). Each iteration:

1. Refresh state (see `scripts/prstate.py`).
1b. **After any push that addressed findings, run the loop again on that PR — even if it now shows
   0 unresolved / no CodeRabbit findings yet.** Addressing the comments creates a new head, and
   CodeRabbit reviews the new head: new findings will land afterwards. A PR with no CodeRabbit
   findings on the new head is not finished until a review on that head is settled `final` with 0
   unresolved (request one spaced `@coderabbitai full review`, wait for the verdict with
   `wait_verdict.py`, triage any new threads the same way). The sweep that finds "clean" PRs must
   include those whose last push has no verdict-on-head yet, because the next review wave opens
   work there.
2. Conflicts, only when they block you: `git fetch origin main && git merge origin/main`, resolve
   preserving both intents, fix merge fallout, run the gate, push. After the push run step 6 before
   any wait: a merge head often arrives with the review series paused. Do not chase a dirty branch that
   has nothing else to do — it will go dirty again. Never rebase or force-push a branch others build on.
3. Fix CodeRabbit findings — inline threads **and** body-only sections (`Outside diff range
   comments`, `Additional comments`, unverified findings). Reply in-thread with the fixing commit,
   then resolve the thread. A finding that is factually wrong gets an evidence-backed reply, then
   resolution.
   **Never close a finding with an acknowledgment.** A reply like "acknowledged, not addressed in
   `<sha>`, leaving this open" is not a resolution: the defect is still in the tree. Every finding
   ends in one of exactly three states — **fixed** (with a regression test, reply naming the fixing
   commit, thread resolved), **refuted** (a concrete `file:line` proof that the reported behaviour
   cannot occur, reply with that proof, thread resolved), or **genuinely blocked** (an external
   dependency that cannot be satisfied here — reply with the precise API/version evidence, keep that
   one thread open, and report it as the blocker). A finding you can fix but have not fixed yet is
   work for the next round: implement it, do not defer it in a reply. Deferred findings still count
   against the stop condition, so a PR with acknowledged-but-unfixed findings is not clean.
4. **Make CI pass — every iteration.** After every push, list the runs for that SHA
   (`gh run list --commit <sha> --limit 20`), wait for queued/in-progress ones, and for each failed
   job run `gh run view <id> --log-failed`. Reproduce the failing gate step locally (`fmt`, `clippy`,
   `test`, `keytips`, `parity`, …), fix the cause, push, and watch the new SHA. Never weaken a test or
   dismiss a failure as infrastructure without comparing the same step on the base branch. Do not
   advance while any run is pending; a PR with a red or still-running gate is not clean.
5. Handle a human review **only** when it happens to arrive while the loop is waiting for something
   else (CI run, CodeRabbit verdict), or when the user says "address everything" and there are new
   reviews after our last push: implement each point, reply bullet-by-bullet, post `@<reviewer>
   ready`. **Human reviews are not a stop condition and are never waited for** — their timing is
   random (days), unlike CodeRabbit's hourly quota or AutoCraft's ~1 h window which are predictable
   and waited for. Close the loop at the machine-checked clean state and leave the PR pushed; a human
   review that arrives later is picked up only by the user's "address everything" sweep.
   `scripts/wait_reviewer.py` remains opt-in for the case where the user explicitly asks to wait for
   a named human (then use its `--hours`/`--interval`, default 24 h / 5 min, and a timeout is not
   approval). For the DAX slices the reviewer is `FredApps`.
6. CodeRabbit liveness, after **every** push — including a merge of `main`: a new head does not
   unpause the series. A paused series never restarts by itself; a plain `@coderabbitai review` is
   ignored while paused, and `wait_verdict.py` cannot settle it. Check `cr.review_state`; if
   `paused`, post `@coderabbitai resume`, wait for the bot's "Reviews resumed", then post
   `@coderabbitai full review`, and only then run the waiter. If the state is `skipped`, `none` or
   `rate limited`, post `@coderabbitai full review` once per head (only that command re-triggers;
   `@coderabbitai review` does not). `prstate.py` reports `paused` plus a blocker, and
   `wait_verdict.py` exits 3 on a paused head instead of burning its budget. In a stack one pause can
   stall every PR, so sweep them (`pr-backlog-audit`'s `resume_paused.py`).
7. Wait with `scripts/wait_verdict.py` (outside the agent): it polls to a `final` verdict on the
   target head with a **20,000-iteration** cap (default 300 s apart). Rate-limited waits are
   **free time** — they do not consume iterations. An `in_progress`/`pending` answer at the cap is a
   timeout, never a pass.

Budgets exist only to stop runaway loops; when the user raises one, the loop continues. Never yield
because of budget or a request cap: leave a precise hand-off and keep the state recoverable.

**A stopped agent is the single biggest source of lost work**, and it always fails the same way: a
turn is cut between `edit` and `commit`, leaving verified fixes in a worktree — often a temp one
(`C:/tmp/wt-…`) that can vanish. Rules that stop it:
- Commit before any long reasoning, build or test run, not after. Small, frequent commits.
- After every push, `git status --short` must be empty; a non-empty tree means the work is not safe.
- On respawn, `git status` in each worktree **first**, before reading the review: uncommitted changes
  are one turn from being lost, and they are worth more than the next finding.
- Never keep a working tree inside a temp directory for long-lived work; keep it under the user's
  workspace and only `CARGO_TARGET_DIR` in temp.

Full protocol, including the exact wording to use on PRs: `references/loop-protocol.md`.

## 2b. Audit the whole backlog, not just the PR you were asked about

A vanished finding is invisible per-PR: you have to look for it. Before declaring a repo clean, use
the companion skill **pr-backlog-audit** (`audit_prs.py --repos OWNER/A,OWNER/B`), which walks every
open PR by the author, extracts each CodeRabbit body-only finding (outside-diff, additional), and
looks for evidence it was closed:

| status | meaning |
|---|---|
| `answered-with-commit` | a later comment names the path and a commit |
| `answered` | a later comment names the path (or the finding's title) |
| `likely` | the path changed in a commit after the finding — still worth a look |
| `needs-review` | no evidence at all; someone must read the code |

`needs-review` and `likely` rows are the backlog. Fix them, or close them with an evidence-backed
comment; do not let "0 findings on the latest review" stand in for "no open work".

## 2c. CodeRabbit states that are not verdicts

Four states leave a PR looking settled while CodeRabbit never reviewed its head. `prstate.py` reports
each one and adds a blocker; none of them is a verdict, and none of them is "done".

| State | Signal | Recovery |
|---|---|---|
| paused | `cr.review_state: paused`; check-run title `Review paused` / `Skipped`; "reviews paused" in the summary | `@coderabbitai resume`, wait for "Reviews resumed", then one `@coderabbitai full review` |
| paused by the reviewed-commit limit | bot text "automatic reviews for this PR after reaching the reviewed commit limit. Later commits may go unreviewed while reviews are paused. Comment `@coderabbitai resume` to resume automatic reviews"; `cr.commit_limit_paused` | same recovery — and expect it to recur on a branch that keeps receiving commits, so re-check after every long fix round |
| rate limited | bot reply "Rate Limit Exceeded … didn't process this message"; `cr.rate_limited` | re-post the **same** command once after the reset time in that reply. Never burst: each attempt burns another reply, and the bot does not queue the earlier one |
| failed / timed-out check run | `cr.cr_failed`; the review errored rather than finishing | read the run output (`gh api repos/O/R/commits/<sha>/check-runs`), fix only what it names, then re-trigger one `full review` |

A fifth case is not a state but a hidden work list: a review body's **`Out of Scope Changes`** section
carries findings with no thread, so no count and no thread list can see it (`cr.out_of_scope`).
Enumerate its items and close each by name — a commit, or `file:line` evidence.

Sweep all of them across a repository with the audit half:

```bash
python ~/.agents/skills/pr-backlog-audit/scripts/scan_cr_states.py --repo storytold/gridcraft
python ~/.agents/skills/pr-backlog-audit/scripts/scan_cr_states.py --repos storytold/gridcraft,storytold/deckcraft --resume
```

`--resume` posts one resume comment per paused PR and never retries; `--full-review` posts one
`full review` on heads with no completed review that are not rate limited, and lists the rate-limited
ones with the instruction to re-run after the reset. A pause in a stack can freeze every PR at once,
so sweep before waiting on any single verdict.

## 2d. Other review bots and additive CodeRabbit message rounds

CodeRabbit is not the only reviewer that posts findings, and its output is not one message per head.
Both widen the work list; neither replaces the loop — iterate each to zero like any finding.

**Other review bots (e.g. `autocraft-bot`).** A second bot may post a review or a long issue comment
with blocking and non-blocking defects. It is neither CodeRabbit (so `cr.*` counts do not include it)
nor a human reviewer (`human_scan.py` drops `[bot]` logins from the human queue). Treat its findings
as part of the work list for the head:

- Find the exact login from the PR itself (`gh api repos/O/R/pulls/N/reviews --jq '.[].user.login'`,
  plus `/issues/N/comments` and `/pulls/N/comments`) — do not guess the account name.
- `prstate.py` reports it in `other_bots` (`reviews`, `comments`, `on_head`) and adds a blocker when
  its review is on the current head. Read that review/comment in full; every blocking and non-blocking
  defect is an item: fix with a regression test or refute with `file:line` evidence.
- Reply where the reviewer will see it (thread or PR comment) and resolve any thread it opened.
- After pushing fixes, re-request the bot's review the same way you would for CodeRabbit if it
  re-reviews on push or on a command/mention (check its previous review for the trigger it names);
  otherwise record that it has no re-review mechanism and that the new head's fixes answer each item
  by commit/`file:line`. A new head that the bot has not re-reviewed is a wait, not clean.
- Iterate: if its re-review raises new findings, fix/refute them, push, and repeat until the bot has
  no open findings on the final head.

**AutoCraft Bot (`autocraft-bot[bot]`) is a second reviewer on many PRs and its findings are mandatory
work on every PR.** It posts two shapes that are easy to miss because they are issue comments, not
review threads:
- `_AI-generated review (...). Not a maintainer decision._` with either `Blocking problems found:`
  or `Nothing found that blocks the merge. Other findings:` plus a numbered list / `Parts:` block;
- `_Automated message. Not a maintainer decision._` — `Needs answer.` / `Please merge main into your
  branch ...` (fork conflicts AutoCraft cannot push; see §2c/merge-main rule).
On every PR and every loop round, enumerate **all** AutoCraft comments and reviews
(`gh api repos/O/R/issues/N/comments --paginate --jq '.[]|select((.user.login|ascii_downcase)|test("autocraft"))|[.created_at,.body]|@tsv'`
and `/pulls/N/reviews`). Every blocking problem, other finding, and `Needs answer` item is a work
item: fix with a regression test or refute with `file:line` evidence, reply where AutoCraft reads
(its `Needs answer` messages are answered by replying to the comment), respond `@autocraft-bot` with
the fixing commit/evidence, and close each by name in the PR ledger. After pushing, re-check for its
next review (it re-reviews on push); a new head without an AutoCraft pass is a wait, not clean.
Do not mark a PR clean while any AutoCraft blocking or non-blocking item is unanswered on the final
head.

**AutoCraft timing and when the loop may close.** AutoCraft re-reviews on push and can take **up to
about 60 minutes** after the last push to post its review. After pushing the final head, wait for
AutoCraft (poll every ~5 minutes, e.g. a detached `wait`/loop checking `issues/N/comments` and
`pulls/N/reviews` for an `autocraft` entry created after the push timestamp). If AutoCraft posts a
review, every blocking problem, other finding and `Needs answer` item is work: fix or refute with
evidence, reply, push, and wait again. The loop may be closed only when, on the final head:
- AutoCraft either posted a review with nothing left to address **or** has not posted within 60
  minutes of the last push; **and**
- CodeRabbit is `final` with 0 actionable / 0 outside-diff / 0 additional / 0 unresolved threads and
  no open architecture/disputed item; **and**
- CI is green, or absent only because the fork PR conflicts (with local gate exit codes reported);
  **and**
- no other bot or human reviewer finding remains unanswered.

**AutoCraft can push commits itself — do not conflict with them.** AutoCraft also makes its own
fixes: it may push an auto-fix commit (or several) directly to the PR branch, which shows in
`git log --format='%h %an %s'` as an author like `autocraft-bot[bot]`. Treat those commits as part of
the branch and never fight them: `git fetch` and fast-forward before editing, never rebase, reset,
force-push or rewrite a bot commit, and re-fetch/re-check the remote head immediately before every
push so you do not overwrite a bot push. If a push is rejected because AutoCraft pushed meanwhile,
fast-forward again and replay your commits on top (never force). The loop **continues** on the bot's
head: read what AutoCraft changed (its commit messages name the parts it fixed), do not redo what it
already fixed, and address the findings AutoCraft has not addressed — open CodeRabbit threads,
architecture rows, body-only items, CI failures, human reviews. Record the bot commits (author, SHA,
parts) in the hand-off log and the PR ledger. **Continue immediately on what AutoCraft has not
grabbed or not addressed**: do not idle waiting for AutoCraft — pick up the findings and files it
has not touched (or listed as open in its reviews), finish the work on its head, and push on top
(fast-forward, replay your commits if AutoCraft pushes again mid-flight, never force or rewrite its
commits). Re-read the bot's latest review/commit messages before editing so you do not redo what it
already fixed.

**Close every CodeRabbit finding nobody has addressed, and resolve every conversation.** At every
round — and especially after an AutoCraft push — enumerate all CodeRabbit findings (inline threads,
architecture rows, body-only items) and check each against the current head: if neither we nor
AutoCraft has addressed it, fix it with a regression test or refute it with `file:line` evidence; if
AutoCraft's commit already fixed it, reply in the thread naming that commit and what it changed.
Then **resolve all conversations**: call `resolveReviewThread` for every unresolved thread on the
PR (dedupe by thread id) and verify unresolved = 0 before reporting. A finding with no thread
(architecture row, outside-diff, additional) is closed by name in the PR ledger comment. Never
leave an open conversation behind.

**One page of threads is not the thread list.** A PR can carry several hundred review threads.
A GraphQL query that reads a single page of `reviewThreads` returns at most 100 (or the page size
you asked for), so the count you get is a *truncation*, not the total. Reading one page has repeatedly
made a PR with 10, 18 or 40 open threads look like it had 0 or 3. Always enumerate with pagination
(`--paginate` on `gh api`, or a helper that loops `hasNextPage`/`endCursor`) and compare the thread
ids you collected against the full set. Only report "unresolved = 0" from a paginated read; a
one-page read that reports 0 is evidence of nothing.

**New CodeRabbit message rounds are additive.** Beyond inline threads and the
outside-diff/additional body sections, CodeRabbit now posts:
- issue comments titled `Review comments that did not fit the review summary for <sha> (part k/n)`
  with `Major comments (continued): N` / `Minor comments (continued): N`;
- review bodies with collapsed overflow sections (`Major comments: N`, `Minor comments: N`) whose
  details are not inline;
- reviews whose body says `Actionable comments posted (N)` with a `Minor comments: N` /
  `Nitpick comments: N` overflow block.

Each of these is a round of findings, not a summary replacement — the older inline/outside-diff/
additional formats still appear alongside. Enumerate them all with
`scripts/collect_cr_findings.py --repo O/R --pr N` (it is additive to `prstate.py` and
`audit_prs.py`), fix or refute every Major/Critical and treat Minor items as work too, then push —
the next round can add more parts or new findings. Iterate until a `final` verdict on the current head
has 0 actionable / 0 outside-diff / 0 additional / 0 unresolved threads and no new overflow parts.

**Architecture Findings and disputed bot replies are work too.** A CodeRabbit review body can carry a
`#### Architecture Findings` section whose rows are delimited by
`<!-- actionable-architecture-row:start -->` … `<!-- actionable-architecture-row:end -->` with a
severity comment and a long `<div>` description. They have **no thread**, are **not** included in
actionable/outside-diff/additional counts, and are routinely lost across fix rounds. Read the latest
on-head review body, list every architecture row, decide each against the head (fix with a
regression test, or refute with `file:line` evidence), and close each **by name** in a PR-comment
ledger. Likewise, a CodeRabbit reply that says it is **not marking a finding as resolved**, that the
issue **remains**, **still reproduces**, **is still not fixed**, or similar is an open finding even
if the thread is marked resolved or every count is zero — answer it with a fixing commit or
evidence-backed refutation and do not call the PR clean while it stands.

**Failed pre-merge checks are work too.** Every CodeRabbit review body can carry a pre-merge checks
section — markdown `**Failed pre-merge checks (N)**` followed by bullets (`Linked Issues check`,
`Out of Scope Changes check`, `Title check`, `Description check`, ...) or the HTML `Pre-merge checks`
summary with nested `alt="Failed"` check summaries. They have no thread and are absent from the
actionable/outside-diff/additional counts. For each failed check on the latest on-head review:
read its detail block, fix what it asks (link/reference the issue in the PR body or an allowed
comment, edit the title/description, move out-of-scope commits to a separate PR or justify them in
the body), reply on the PR naming what changed, then re-run CodeRabbit (`full review`) and confirm
the check now passes. If the bot cannot verify (e.g. it will not accept the linked-issue comment),
reply with the explicit link/evidence and record that CodeRabbit limitation in the ledger — a failed
pre-merge check is never left unaddressed. `pr-backlog-audit`'s `audit_cr_open.py` reports failed
checks as `pre_merge`.

Audit all open PRs with `pr-backlog-audit`'s `scripts/audit_cr_open.py --repos OWNER/A,OWNER/B`
(architecture rows, disputed replies, unresolved threads, outside-diff/additional/out-of-scope
sections). Every PR it flags needs its loop restarted — one subagent per PR — until each listed item
is closed by name.

## 3. Never trust a summary of state

`prstate.py` aggregates CodeRabbit counts across the reviews on the **current head** and reports
unresolved threads with their GraphQL ids, human reviews/comments, CI and mergeability. Two traps it
exists to avoid:

- CodeRabbit posts empty stub reviews after a real one; picking "the newest review" hides findings.
  Aggregate per head instead.
- A body count can outlive its threads. Cross-check `unresolved_threads` before believing
  `actionable: N`.
- **CodeRabbit's split-finding format is additive.** A review may show `Major comments: N` /
  `Minor comments: N` / `Nitpick comments: N`, list some inline, and move the rest into issue
  comments titled `Review comments that did not fit the review summary for <sha> (part k/n)` with
  `Major comments (continued): N` / `Minor comments (continued): N`. This does **not** replace the
  older inline / outside-diff / additional formats. Run `scripts/collect_cr_findings.py --repo
  OWNER/NAME --pr N` for this format, and keep using `prstate.py` + `audit_prs.py` for the old ones;
  the union is the work list. Minor and nitpick entries are still findings the user asked to address,
  so enumerate them; do not let the aggregate counts stand in for the list.
- **Collapsed review sections are work.** A CodeRabbit review body can say `Major comments: N` and move
  the details into collapsed sections, with further findings in issue comments titled "Review comments
  that did not fit the review summary". `prstate.py`/`audit_prs.py` do not parse them, so the PR shows
  0 while the findings are open. Read the latest review body and those comments; verify every
  Major/Critical against the head.
- **A resolved thread is not evidence of a fix.** `resolveReviewThread` only flips a UI flag: the
  thread text survives, an author can resolve it without touching the code, and every later count
  omits it. `prstate.py` reporting `unresolved_threads: 0` cannot see a defect that still exists in
  a resolved thread. Keep the findings ledger keyed by finding id/path and re-check each resolved
  finding against the current head (`git log -S`, `git blame`, read the cited lines). If the code
  still has the defect, reopen the conversation with evidence and fix it.

It also returns a `blockers` list — actionable/outside-diff/additional counts, unresolved threads,
`CHANGES_REQUESTED` reviews, failed checks, "no workflow ran on this head", merge conflicts, and
unchecked PR-template items. Gate on that list; it is the short form of everything a maintainer will
refuse to approve.

Verify claims about other PRs the same way — a sibling's "done" is a claim, not evidence.

## 3b. Human reviews are a work list, not a gate status

Reviewers here post **AI-assisted "first-pass review notes"** as a `COMMENTED` review body — security,
tests, API, UI, docs angles combined — ending with a verdict like "Needs changes" and a numbered list.
They are not approvals and not CodeRabbit; treat them as tasks:

- Read the review **in full** (`gh api repos/O/R/pulls/N/reviews`), then for **each** numbered point
  decide against the **current head**: satisfied (reply with the commit or `file:line` that proves it),
  missing (implement it, with a test where behavioural), or wrong/out of scope (say so with evidence).
- A point marked "not certain" or "please verify" still needs a verdict — it is not permission to skip.
- Then post `@<reviewer> ready` with the head SHA and a per-point status line. Reply to the *review*,
  not just the PR, so it threads under their notes.
- A review written against an older head is **stale but still unanswered**: verify each point against
  the head and answer it; do not assume the code changed.
- Track answered-ness mechanically: a human event with no author activity after it is unanswered.
  `prstate.py` lists `human_reviews`/`human_comments` but not answered-ness — scan with
  `human_scan.py`-style logic (reviews + conversation per PR, compare against the author's latest
  comment) before declaring a repo clean.

## 3c. Budgets, supervision, and cheap waiting

- A subagent has a **soft request budget** (~200 requests) and is force-stopped when it is exceeded.
  That is a hand-off trigger, not a finish line: never end with `review_state: in_progress`,
  `pending`, `none`, or `paused`. Respawn, or hand the wait to `scripts/wait_verdict.py`.
- **Running out of budget is a normal, recoverable state — say so and get respawned.** When an
  agent hits the cap it must end its turn with a hand-off that names the head it left on, the
  unresolved count, the failing commands and the exact next step, so the orchestrator can
  **respawn it on the same worktree** and continue instead of restarting the PR. The orchestrator
  respawns immediately: it reads the hand-off, checks `git status` in the worktree, and resumes
  from the recorded head. A budget stop is never a reason to abandon a PR or to call it clean.
- **Do not poll inside an agent.** Polling burns the budget you need for fixes. Run
  `scripts/wait_verdict.py --repo OWNER/NAME --pr N` outside the agent (default **20,000 iterations**,
  300 s apart) and wake an agent only when the verdict lands or a check fails. The iteration cap is
  a runaway stop, not a target.
- **A verdict older than your review request is stale and must never settle the wait.** After a fix
  push you post `@coderabbitai full review`; CodeRabbit creates the new check-run a few seconds
  later, but the *old* run for the same head stays `completed/success`. A poll landing in that
  window reads the stale success, reports `final`, and closes the loop — then the new review lands
  with new findings and the PR looks "done, then started again". Pass the request timestamp so the
  waiter ignores any verdict that predates it:
  `python3 scripts/wait_verdict.py --repo OWNER/NAME --pr N --since 2026-01-01T12:29:47Z`
  (`--since` marks the moment of the request; `prstate.py` then reports `verdict_after: false`
  while the only visible verdict is older). Same rule for `prstate.py`: set
  `OMP_CR_REVIEW_SINCE=<ISO timestamp>` in the environment.
- The review-slot claim is **per organisation**: the gridcraft slot and the deckcraft slot are
  independent. Announce claims per repo; yield to the oldest un-reviewed head in that repo only.
- A model that rejects forced tool calls (`400 only "auto" is supported for tool_choice`) cannot run
  these agents — the harness forces tool choice. Switch the subagent model rather than retrying.
- **The model fallback chain is re-evaluated on every turn, and it is not sticky.** Each turn
  starts again on the primary model (MiniMax M3.1 Flash here); only if that request fails does the
  walk drop to the next configured fallback (`freeflow/reflection/beam-contributor`, then
  `openrouter/z-ai/glm-5.3:free`). So a subagent
  may run a turn on a fallback model and the next turn on the primary — that is expected, not a
  bug, and not a reason to respawn or to switch models by hand. Keep the primary model on every
  agent definition and let the chain do the work; only change an agent's model when its provider
  rejects the harness (forged tool choice) or when the model itself cannot do the task.
  (The Alibaba Token Plan is no longer used — its monthly quota is gone and it was removed from
  every fallback chain. The opencode-go **deepseek** plan is exhausted too and is no longer in
  any chain. The only fallback is `freeflow/hy4-flash-free` (HY4 Flash).)

## 4. Coordinate, do not duplicate

One agent per PR. When PRs share code (stacks, duplicated files), findings repeat across them:

- Maintain `scripts/findings-registry.md`-style rows: PR, file:line, finding, owning PR, status,
  commit. Claim before fixing; anyone else replies with the owner's commit and resolves.
- The owning slice fixes; every other PR points. Duplicate *code* is acceptable; duplicate *fixes*
  are not.
- Shared review quotas (CodeRabbit OSS) are a queue: one outstanding `full review` across the
  stack, ordered by dependency. Parallel requests starve everyone.
- Send a finding to its owner directly rather than writing a second implementation.

`references/coordination.md` has the registry format and the messaging pattern.

## 5. Splitting a monolithic PR

A 74k-line PR is not reviewable; the repo's own merged-PR median is ~75 lines. Split it so each PR
merges independently:

- Size each slice against what the repo actually merges (measure: median and max of recent merged
  PRs), not against what feels small.
- Prefer a **single prerequisite** (the crate/parser/type core) plus leaves that depend only on it,
  so out-of-order merges cost a red check, never a conflict.
- Prove slice independence mechanically: own files per branch (`git log --no-merges <base>..<branch>`
  minus the prerequisite's files) must be pairwise disjoint.
- Shared registry files (`eval.rs` dispatch arrays, `catalog.rs` rows) get one inert marker line per
  slice in the prerequisite, which each slice replaces — otherwise every pair of slices conflicts.
- Only the prerequisite may create the crate/`Cargo.toml` stanza. Every other PR shows only its own
  change; that is exactly what reviewers ask for on stacked PRs.
- Prove coverage before closing the monolith: the union of the split PRs' changed files must **equal**
  the monolith's file set. Close the monolith as superseded, with the split map as the closing
  comment, and post the same map on the tracking issue.

`references/stacked-pr-split.md` carries the full playbook, including the replay problem (fixes made
on the monolith after a slice forked) and why cherry-picks may be impossible.

## 5b. Builds: cache them, and watch the disk

Put those `target/` trees on an internal NVMe (`lsblk -o NAME,ROTA`, `ROTA=0`), never on a rotational
or USB disk such as `/dev/sda`; if root is needed, ask the owner to approve it with `pkexec`. They are
still one per worktree — never share one `CARGO_TARGET_DIR` across branches.
Several PRs in parallel means several `target/` trees; the reference run filled the volume to 100% and
a full disk corrupted cargo metadata in a way that reads like a code failure — and on a Windows box a
third-party endpoint scanner intermittently refuses to execute a freshly written build script
(`os error 32`/`5`, bash exit 127), which is not a code failure either. Before a build: `df -h`. Use `sccache` (`RUSTC_WRAPPER`) with `CARGO_INCREMENTAL=0` and `CARGO_PROFILE_DEV_DEBUG=0`
so a deleted `target/` does not cost a cold rebuild, one `target/` per worktree (never a shared
`CARGO_TARGET_DIR` across concurrent agents), and delete a worktree's `target/` once that PR is at its
stop condition. Details and the verified numbers: `references/build-cache-and-disk.md`.

## 5c. Memory: do not OOM the host
Many PRs in parallel means several rustc/cargo trees competing for one small RAM pool (the reference
box: 19 GB total, 12 cores, swap nearly exhausted). OOM kills look like code failures — rustc dies
after codegen with `process didn't exit successfully` / `signal: 15` and **no `error[E...]` line** —
and they waste the whole build window. Before starting any non-trivial build:

- `free -g` and `uptime`. If available RAM is < 4 GB or load > `2 × nproc`, do not start a workspace
  build: do file edits/tests on already-warm targets, or wait for a slot.
- **Serialize** heavy builds with a host-wide lock: `flock /tmp/omp-build-1.lock <cmd>` (the host
  `agent-tmp/cargo-pool.sh` uses slots 1–3 the same way). One build at a time per agent, one
  workspace/clippy build across the host when possible.
- `CARGO_BUILD_JOBS=1` (or at most 2) when RAM is tight; never `-j $(nproc)` on 12+ cores.
- **Never** run `cargo test --workspace` / `cargo clippy --workspace --all-targets` while another agent
  is compiling — link many test binaries at once is what tips the host over. Prefer per-crate,
  per-binary: `cargo test -p <crate> --lib`, `cargo test -p <crate> --test <name>`, `cargo check -p ...`.
- Keep build output on the NVMe `CARGO_TARGET_DIR`; do **not** change `CARGO_HOME` to a fresh dir
  (it recompiles every dependency and multiplies memory/disk use). Avoid `CARGO_INCREMENTAL=1` with
  huge trees (`CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0` keeps artifact size down).
- Background long compiles with a log (`... > /tmp/build.log 2>&1 &`) and check the log instead of
  re-launching duplicate builds; check for a leftover rustc before retrying.
- If a rustc/cargo process of your own is killed with no diagnostic, record it as **environment
  OOM/TIMEOUT, not a test failure**; wait for load to drop and rerun that single target with
  `CARGO_BUILD_JOBS=1`. Do not report the step as green or as a code failure.
- When a PR reaches its stop condition, delete that worktree's NVMe `target/` and free scratch dirs.

## 6. Rules that keep the branch mergeable

- Read-only upstream: an author account often has `pull` only. Push to the fork, never to `main`, and
  never plan around "we will merge X first" — merging is the maintainer's action.
- No `unwrap()`/`expect()`/`panic!` outside tests, no `unsafe`; never break wasm builds.
- Every fix carries the test that would have caught it; prove it fails before the fix — per hunk.
  Check out the branch, revert one hunk at a time, and confirm the test that is supposed to cover
  that hunk goes red. A PR body that says "both tests fail without the fix" is often wrong by the
  time the branch has other fixes in it; correct the claim rather than repeating it.
- Regenerate generated docs (`cargo xtask parity`, keytips, i18n) rather than hand-editing counts. A
  Windows checkout with `core.autocrlf=true` can report a false "stale" — regenerate and confirm
  `git diff` is empty.
- Record each iteration in a log file per PR: head, commits, findings, gate results. Hand-offs are
  only useful if they are factual.

## 6b. Stopping safely

An agent can be stopped at any moment (budget, model switch, a human interrupt). Leave the branch in a
state the next agent can resume without archaeology — the reference incident was a PR closed by its own
agent nine seconds before it recorded the fix, so the fix was never reviewed.

- **Never leave a half-applied edit.** Either finish the change and push it, or `git checkout -- .` and
  record what you discarded. A worktree that does not compile is worse than no worktree.
- **Unpushed commits are the same hazard**: a WIP commit in a worktree is invisible to everyone else.
  Push it (fast-forward, even if incomplete) or drop it, and say which in the log.
- **Write the hand-off before you stop** — head SHA, what is done, what is left, and the exact next
  command. The next agent re-reads it; it must not have to infer state from a diff.
- **Never stop at `in_progress`.** A review in flight is not a clean PR and not a blocked one: it is a
  wait. Leave the branch pushed and the waiter running (`scripts/wait_verdict.py`, up to 20,000
  iterations); the verdict or a CI failure wakes the next agent.
- **Confirm PR state after every write.** `gh api repos/O/R/pulls/N --jq .state` should read `open`.
  A CodeRabbit reply like "Pull request is closed" means you broke something, not that the bot is
  flaky.

## 7. Do not

- Do not close, merge, or reopen a PR — that is a maintainer action, and the author's token is usually
  read-only upstream anyway. The writes you own are: push to the fork branch, comment, reply in a review
  thread, resolve a thread, request a review, edit the body.
- Do not force-push a shared branch, or delete a test to make CI pass.
- Do not treat a green check run from a prerequisite's commit as your PR's review.
- Do not let a "stable" report from another agent end your loop; re-read the live state.
- Do not read images on a runtime that cannot accept image input; assert on artifacts in tests.
- Do not accept a hand-off that contains only prose. If a run produced no diff, no commit and no
  PR state change, it did not happen: re-run it with the method rule "read → edit → run the smallest
  proving test", not with a fresh plan.
