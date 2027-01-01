Builds, disk and multiple worktrees

A PR loop runs many branches at once, each with its own `target/`. On one machine that fills the disk:
the reference run hit **100%** with nine agents building, and a full disk corrupts cargo metadata
(`failed to mmap libserde-*.rmeta`, `staticlib std instead of rlib`) — errors that look like code
failures and are not.

## sccache

Compiled objects are cacheable; linked artifacts are not. With sccache you can delete a `target/`
without paying the full compile cost again, which is what makes "clean up the disk between PRs"
practical.

```bash
# install (Windows: prebuilt release asset is fastest)
gh release download v0.19.0 --repo mozilla/sccache \
  --pattern "sccache-v0.19.0-x86_64-pc-windows-msvc.zip" --output sccache.zip
unzip -o sccache.zip && cp sccache-v0.19.0-x86_64-pc-windows-msvc/sccache.exe ~/.local/bin/

# per shell / per agent
export RUSTC_WRAPPER="$HOME/.local/bin/sccache"
export SCCACHE_DIR="$HOME/sccache"
export SCCACHE_CACHE_SIZE=20G
export CARGO_INCREMENTAL=0            # incremental + sccache is wasted disk and defeats caching
export CARGO_PROFILE_DEV_DEBUG=0      # dev debuginfo is the single biggest target/ consumer
sccache --start-server
sccache --show-stats                  # watch "Cache hits (Rust)"
```

Verified behaviour: a `cargo check` of one crate after `cargo clean -p <crate>` hit the cache and
finished in ~34 s where the cold build of the same crate and its deps took ~8.5 min.

Honest limits:
- **Hits are per exact rustc invocation.** A different worktree path changes the arguments, so
  cross-worktree hits are unlikely unless the build remaps paths. The wins are: cleaning a `target/`
  and rebuilding, switching branches in the same worktree, and re-running after a failed gate.
- **Linking is not cached.** Each worktree still needs room for its final artifacts; sccache removes
  the *recompilation* cost, not the linking cost.
- The cache itself costs disk (`SCCACHE_CACHE_SIZE`); keep it on the same volume and evict by size.

## A shared build lock can be held forever

A `flock /tmp/omp-cargo.lock` serialising many agents is only as good as its holder. Observed: an
unrelated 2-day-old `omp --resume` process kept the lock file open on several FDs, so every worker's
`flock` waited without ever running cargo. `fuser -v /tmp/omp-cargo.lock` / `lsof` names the holder;
if it is another user session, **do not kill it**. Switch the batch to a fresh lock file
(`/tmp/omp-cargo-2.lock`), broadcast the new path to every worker, and cancel commands still blocked
on the old one.

**Never hold the lock with a shell `flock` binary call**: the persistent agent shell inherits the
lock FD, so when the tool timeout kills the command the FD stays open and the lock is leaked forever
(observed twice). Use the small python wrapper `/tmp/omp-lock.py` instead — it opens the lock in its
own process and the kernel releases it when that process dies:

```bash
python3 /tmp/omp-lock.py 1800 env CARGO_TARGET_DIR=/path CARGO_BUILD_JOBS=1 cargo test ...
```

It locks `/tmp/omp-build3.lock` (fresh path each time a leak is discovered), waits with a bounded
non-blocking retry (default 1800 s), and exits 75 on timeout. Recreate the wrapper if missing:
`fcntl.flock(f, LOCK_EX|LOCK_NB)` loop + `subprocess.call(args)` + `LOCK_UN`.

**One global lock serialises every PR into a queue.** Observed: 8 PR agents on one lock with 20–36 min
queue waits while host load sat at 1.7 and 8 GB RAM was free. When the host has headroom (load < 3,
> 4 GB available), give each repository its own lane instead of one global file and broadcast it:

- `OMP_BUILD_LOCK=/tmp/omp-lane-gridcraft.lock` for gridcraft work
- `OMP_BUILD_LOCK=/tmp/omp-lane-deckcraft.lock` for deckcraft work

Keep `CARGO_BUILD_JOBS=1` per lane (2 lanes = 2 concurrent builds is memory-safe). When RAM drops
below ~3 GB, fall back to the single lane and tell the agents.

## An empty rustc diagnostic is a memory kill, not a code error

On a memory-starved host `earlyoom` SIGTERMs the biggest `rustc` process when available memory
drops below ~10 %. The symptom is a `cargo test --no-run` that ends with

```
error: process didn't exit successfully: `rustc --crate-name … --test …`
```

with **no `error[E….]` line and no JSON diagnostic** — rustc died before printing one. Treat that as
an OOM, not a compile error: do not "fix" code that compiles under `cargo check --all-targets`, and
do not record it as a red gate. Instead: run the step alone, drop `CARGO_INCREMENTAL` and
`CARGO_PROFILE_TEST_DEBUG` (debug info is the biggest memory cost of a test build), or wrap the
command in `systemd-run --user -p OOMScoreAdjust=-500 --wait --pipe env …` so the build is killed
before the rest of the host. A step that fails with an empty diagnostic and passes on a retry is
an environment failure and needs a note in the ledger, not a fix.

## Some crates need a font checkout, and missing it invalidates the whole target dir

`deckcraft-ui-egui` / `wordcraft-ui-egui` embed fonts at build time. Building them without the
fonts checkout fails with `craft-fonts: not embedding any CJK face for the interface` and — worse —
**invalidates the entire warm `CARGO_TARGET_DIR`**, so the next build rebuilds every dependency
(~1 h instead of seconds). Always export:

```bash
CRAFT_FONTS_DIR=/mnt/vmroot/craft-fonts CRAFT_FONTS_REQUIRED=1
```

together with the target dir, and never mix a fonts-enabled build with a fonts-less one in the
same target dir. UI tests that need a real font (Hangul glyphs, the `✓` mark, ribbon gallery
layout) fail without it.

## Disk hygiene for a loop

0. **Choose the physical volume first.** `lsblk -o NAME,SIZE,TYPE,MOUNTPOINTS,ROTA` (or
   `lsblk -d -o NAME,ROTA`) tells you which disks are solid state: `ROTA=1` is rotational. Put
   scratch target dirs on an internal NVMe (`ROTA=0`), **never on a rotational/USB disk** such as
   `/dev/sda` — a build there is both slow and fragile. Keep one target per worktree (rule 2 below)
   even when the fast volume has room; a symlinked shared `CARGO_TARGET_DIR` is not a substitute for
   per-worktree separation. Example:
   `CARGO_TARGET_DIR=/run/media/<user>/<nvme-uuid>/omp-target/<worktree>`.
   Check free space on that volume, not just `$HOME`. If a step genuinely needs root, ask the machine
   owner to approve it (`pkexec <command>`), never `sudo` with a stored password.
1. `df -h` before starting a build; stop and clean if free space is under ~10% of the volume.
2. One `target/` per worktree, never a shared `CARGO_TARGET_DIR` across concurrent agents — cargo
   serialises on the lock and turns parallel work into a queue. **And never share one across
   branches:** rlibs of workspace crates are keyed by path, so a worktree that reuses another branch's
   target dir links *that* branch's `gridcraft-chart`/`-engine` and you get phantom failures *and*
   phantom passes. Reference case: a merged tree "failed" a ribbon assertion because the engine rlib
   came from a sibling branch; `cargo clean -p <every workspace crate>` plus a rebuild from the tree
   under test made it pass, with no source change. Sharing is only safe for registry dependencies.
3. Delete a worktree's `target/` as soon as that PR is at its stop condition; keep the worktree for
   git operations.
4. `CARGO_PROFILE_DEV_DEBUG=0` and `CARGO_INCREMENTAL=0` in agent environments: smaller artifacts,
   fewer rebuilds.
5. If a build fails with corrupt metadata, delete that `target/` and rebuild — do not chase it as a
   code bug.
6. **A full volume can damage a worktree, not just a build.** Observed at 568 MB free: `.git` plus
   2 532 tracked files vanished from the worktree, and a test failed with `could not execute process …
   The system cannot find the file specified`. Recovery: `git checkout -f HEAD -- .` restores every
   tracked file from the object store; the branch is fine. Check `git status` before believing a file
   is gone.
7. When several agents build at once, a test that grants a spawned process a fixed timeout (30 s
   startup checks, timing assertions) can fail purely from load. Re-run it serially before treating it
   as a code failure — the reference run had 18 concurrent cargo builds.
6. Check `git status` before assuming a failed build means a bad edit: a half-written target can fail
   any crate.


## Freshly built executables that will not run (Windows endpoints)

Observed on a Windows box with a third-party endpoint scanner:

```
error: could not execute process `.../build/serde_core-*/build-script-build` (never executed)
Caused by: ... (os error 32)   # or (os error 5)
```

and, in a bash shell, `command not found` (exit 127) when launching any *newly written* executable,
while PowerShell runs the same file fine. The binary itself is intact — PowerShell reports its size and
executes it.

Diagnosis: the scanner inspects freshly written PE files and briefly denies read/execute; bash in this
harness surfaces that as 127, cargo as os error 32/5. On the reference box the holder was identified
precisely — **Bitdefender Endpoint Security Service (`EPSecurityService`)**, confirmed with Restart
Manager (`Get-Process -Id … | Select-Object -ExpandProperty Modules`, or `handle.exe`), locking freshly
linked `serde`/`serde_core` build-script images across *every* fresh target dir (`target/`, `t2/`,
`t3/`). It is not the disk, not `target/`, and not
sccache: `cargo clean`, a fresh target dir and a retry of the same command do not always clear it.

What actually works, cheapest first:

1. **Retry the build.** The denial is usually transient — the same target dir builds moments later.
2. **Run manual executables through PowerShell**, not bash: `powershell -NoProfile -Command "& '.\path\to.exe'"`.
3. **Change the build-script binary's content** so it is not the blocked file:
   `export RUSTFLAGS="-C opt-level=1"`. This changes every rustc invocation, so it **resets the sccache
   keys** — pick one RUSTFLAGS value for the machine and keep it; toggling per build gives you a cold
   cache every time.
   `CARGO_PROFILE_DEV_BUILD_OVERRIDE_DEBUG/OPT_LEVEL` does **not** help on MSVC: debuginfo lives in the
   `.pdb`, so the `.exe` stays byte-identical.
4. **Seed the target dir from an already-scanned build of the same commit** — artifacts that a scan has
   already released keep working, so copying `target/` from a sibling worktree at the same head lets
   the gate run. This is what unblocked the reference box's `dax` gate while `cargo xtask ci` still
   could not link fresh build scripts.
5. Retrying with a *different* crate order or `-j 1` sometimes slips past the lock window; both are
   cheaper than a flag change.
6. Adding an antivirus exclusion would be the clean fix but needs admin (`Add-MpPreference` fails with
   "You don't have enough permissions"; `Get-MpPreference` can fail with `0x800106ba` when Defender is
   disabled in favour of a third-party product such as Bitdefender). Escalate to the machine owner —
   this is not something the loop can fix.

Note this interacts with parallel agents: several builds writing executables at once raise the chance
of a scan collision, so `-j 4` (or lower) is steadier than a full-core build.


## When the local gate cannot run at all

Some environments make `cargo xtask ci` (or any workspace-wide clippy/test) impossible: the endpoint
scanner holds freshly linked build scripts, `link.exe` fails with 1104, and the step dies before our
crates compile. Four retries, `-j 2`, RUSTFLAGS changes and sccache do not fix it.

Do not fake it and do not block the PR on it. Instead:

1. Run the **touched-crate** gate locally and keep it green: `cargo fmt --all`,
   `cargo clippy -p <crates> --all-targets -- -D warnings`, `cargo test -p <crates>`.
2. Rely on the **hosted `gate` job** as the authoritative full run — on a fork PR it needs maintainer
   approval (`action_required`); say so and point at the workflow run rather than claiming CI.
3. State the situation in the PR body's verification block: which steps ran locally, with exit codes,
   and that the full `cargo xtask ci` is covered by the hosted `gate` job, naming the environment
   blocker (not "could not run").
4. Record it in the loop log so the next agent does not burn an hour rediscovering it.

A blocker you can name with evidence is honest; a partial run reported as "green" is not.

## When the host runs out of memory (OOM)

With >10 PR agents sharing one small machine (reference: 19 GB RAM, 12 cores, swap nearly full),
rustc processes are killed after codegen with `error: could not compile <crate> (lib test)` /
`process didn't exit successfully: rustc ... signal: 15` and **no `error[E...]`** line. That is an
OOM kill, not a code failure. Rules:

1. Before a build: `free -g`, `uptime`. If available RAM < 4 GB or load > 2×nproc, hold the build
   (edit files, warm small checks, or wait) — a SIGKILL after 10 minutes is worse than waiting.
2. Use a host-wide build semaphore: `flock /tmp/omp-build-{1,2,3}.lock -c "<cargo cmd>"` (the host
   `cargo-pool.sh` pattern), so concurrent agents do not all compile at once. One build at a time per
   agent.
3. `CARGO_BUILD_JOBS=1..2` when memory is tight (never `-j nproc`). Avoid workspace-wide
   `cargo test`/`cargo clippy --all-targets` under memory pressure: run per-crate, per-test-target
   (`cargo test -p <crate> --lib`, `--test <name>`, `cargo check -p <crate> --all-targets`).
4. Keep `CARGO_TARGET_DIR` on the NVMe disk, do **not** switch `CARGO_HOME` (cold rebuild of every
   dependency is the biggest memory/disk spike). Set `CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0`.
5. Long builds: start them detached with a log file, check the log, and look for leftover rustc
   before retrying — never run two builds of the same target.
6. When a rustc dies with no `error[E...]`: record `OOM/environment, unmeasured`, retry that single
   test target later with `jobs=1`; do not mark the step green, do not treat it as a code failure.
7. Delete a worktree's `target/` when its PR is done and free scratch dirs on the NVMe.

## Provider fallback when a plan's quota is exhausted

Provider quotas are independent and expire on their own schedule. When one provider's plan is
exhausted (for example an "insufficient_quota" 429 with a far-future reset timestamp), the
fallback chain must not keep routing requests into it first: every request then pays a failed
call before reaching a provider that still works.

Keep the exhausted provider in the chain, but place a healthy provider ahead of it, and keep the
primary first:

```yaml
retry:
  waitForUsageReset: true
  usageAwareFallback: true
  fallbackOn: usage-limit
  fallbackChains:
    default:
      - <primary>            # e.g. minimax-code/MiniMax-M3.1-Flash:high
      - <healthy fallback>   # e.g. opencode-go/deepseek-v4.1-flash
```

The chain is re-evaluated **per turn**, not stickily: each turn starts on the primary again and
only drops to the next provider when that request fails. So a provider that recovers mid-session
is picked up on the next turn without respawning anything.

Check the live limits the harness reports before reordering:

```bash
grep -ohE '"provider":"[^"]+","limits":[0-9]+' ~/.omp/logs/omp.*.log | tail -20
```

A `limits` count is concurrency for that provider; a `usage limit`/`insufficient_quota` error is a
plan quota. They need different fixes — lower concurrency for the first, reorder the chain for
the second.
