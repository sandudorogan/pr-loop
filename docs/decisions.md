# Decisions

Every settled design decision, with its reason. The owner made or approved each one. Change a decision only with a
stated reason, and record the change here. Most date from the overhaul of 2026-10-25, which turned the
`review-queue` script (`review-queue@3dc9b3f`) into PR Wizard, renamed PR Loop on 2026-11-04 (D31).

## Before and after the overhaul

| What | Before | Now |
| --- | --- | --- |
| Processes | 2 daemons (`IPR_REPO` per process) + a prune job | 1 daemon (`local.pr-loop`), prune is a thread |
| Repos | `iprally/iprally`, `iprally/gitops`, hard-coded | detected from my PRs, worked where a checkout exists |
| Knobs | constants in 3 files | one config file in chezmoi, three override levels |
| Conventions | iprally's, in the prompts | each project's own files, read at the PR head |
| Fixer checks | cljfmt + Karma in `pr_fix.py` | per-project `fix.gates`; iprally's are its built-in override |
| State | `review-queue*.json`, `pr-fix*/`, `.clean-reviews.json`, `now.d/` | `~/.local/state/pr-loop/state.db` |
| Control | SIGUSR1, a shell snippet to re-arm | HTTP/1.1 + JSON on `api.sock` |
| Ready alert | terminal-notifier | `ready_for_approval` events; the app notifies |
| UI | `review-queue -l` | `pr-loop -l` and `PR Loop.app` |
| Code | `daemon/bin/review-queue`, 841 lines | `daemon/pr_loop/` package; `daemon/bin/review-queue` → `daemon/bin/pr-loop` |
| Name | review-queue (repo, label, paths) | PR Loop (D31); `review-queue` and `pr-wizard` stay as CLI aliases |

## Process and transport

**D1. One daemon process for the whole system. Never more.** One process watches every repo, runs the lanes as
threads and serves one socket. *Why:* two daemons worked the same PRs twice and needed per-repo plumbing. Pass
children (`pr_review.py`, `pr_fix.py`, `claude -p`, `codex exec`) are not daemons. This is a permanent invariant.

**D2. The daemon is a server with a control API, like the Docker daemon.** Clients read and change its state
only through the API. *Why:* the CLI, the app and later UIs share one contract ([api.md](api.md)).

**D3. Transport: HTTP/1.1 + JSON over a Unix socket, mode 0600.** No TCP port. *Why:* a localhost port is open to
every local process and to browser CSRF. Only the owner's uid can connect to the socket. Python serves it with the
standard library; Swift talks to it with a POSIX socket.

**D4. Live updates are long-polls, not SSE or WebSockets.** *Why:* one request, one response. A hand-rolled
client needs no streaming parser.

**D5. Prune is a thread of the daemon.** No separate launchd job. *Why:* D1.

**D6. The daemon has no UI and stays system-agnostic.** It reports `ready_for_approval` and `ready_withdrawn`
events. A front end posts the notification. terminal-notifier and `Review Queue.app` are gone. *Why:* other UIs
come later; the daemon must not depend on one OS's notification system.

**D7. One notification only: "Ready for your approval" on a colleague's PR.** It stays on screen until dismissed
(alert style Persistent). Do not add more notifications. *Why:* the owner wants to act on that event only.

## Projects and conventions

**D8. Projects are detected, not hard-coded.** Every repo with an open PR I authored, that requests me, that is
assigned to me or that I reviewed is a candidate. It is worked when a main checkout of it exists under
`detect.roots`. *Why:* the old repo list needed a code change for each new repo.

**D9. A new project inherits the "All repos" defaults, with both lanes on.** A project has specifics only where the
owner overrides them. Built-in overrides: `iprally/gitops` has review off; `iprally/iprally` has its fixer gates.

**D10. Project conventions, not iprally conventions.** The prompts are generic. Each run reads the project's own
agent files, contributing doc, editorconfig, formatter and linter configs and skill list at the PR head. No iprally
rule applies to another project. *Why:* PR Loop now works any repo.

**D11. Fixer gates are per-project config (`fix.gates`).** iprally's cljfmt and Karma are config in its built-in
override, not code. A project without gates runs none, and CI stays its gate.

## Config and state

**D12. One JSON config file; the chezmoi source is the source of truth.** `~/.config/pr-loop/config.json` is a
chezmoi symlink. The daemon saves with temp + rename beside the real file, so the link survives. The daemon never
runs git or chezmoi: the owner commits the dotfiles. *Why:* the config is durable policy and belongs in dotfiles.

**D13. With no config file, the defaults reproduce the old behaviour exactly.** An invalid file never crashes
anything: the daemon runs on the defaults and reports the error.

**D14. Three override levels: All repos → project → PR, then the labels.** Unset keys inherit. Labels
(`no-auto-review`, `no-auto-fix`) can only turn a lane off.

**D15. PR overrides live in `state.db`, not in the config file.** *Why:* they are short-lived and tied to one PR;
in dotfiles they would churn commits and leave stale keys. They drop when the PR merges or closes.

**D16. All state lives in one SQLite database (`state.db`, stdlib `sqlite3`, WAL).** It replaced every JSON state
file. One owning code path per table. *Why:* several processes write state; SQLite transactions make that safe.

**D17. Pools are shared by default.** One review pool (3) and one fix pool (3). `lanes.separate` gives each
project its own pair. *Why:* the real limits (CPU, model quotas) are per machine, not per repo.

**D18. Pause one PR, not only every lane** (`POST …/pause`). *Why:* parking a PR by turning its lanes off hid why
it sat still and mixed a temporary hold into its settings.

**D19. A PR can pick the built-in default over a project value** (2026-10-25). The app sends `PUT …/config` when a
picker's "default" sets `null`; PATCH `null` still means "inherit". *Why:* a merge patch deletes a `null` key, so
the PR inherited the project's model and "Codex default" could not win at the PR level.

## Reviewers and fixer

**D20. Keep the three default reviewers: opus, codex, quality.** *Why:* they work well together.

**D21. Codex never writes git.** It runs `workspace-write` with no network. `pr_fix.py` commits, pushes, replies
and resolves. *Why:* one place controls what lands, and it strips AI attribution.

**D22. No AI attribution anywhere.** No `Co-Authored-By`, no "Generated with". `land()` strips them from commits.

**D33. The fixer reads the task brief as context, not as orders** (2026-11-06). `fix.md` and `merge.md` say the
brief's process rules (a size limit, stop and `ESCALATE`) were for the author. *Why:* a delegator brief says "over
~700 lines, stop and reply `ESCALATE:`". Codex obeyed it on a 934-line PR, changed nothing five passes in a row,
and `no-changes` settled the lane with 60 open threads and red CI. Splitting a PR is the owner's call; the fixer's
job is the feedback.

**D34. A posted review has one verdict, and the code sets it** (2026-11-06). The header badge comes from the fix
floor only ("notes only, nothing to fix" or "needs attention"); the engine's `verdict` field no longer picks it.
The opus and codex prompts define severity by what it does to the merge, and `summary` makes no ship call. From
round 4 the round note states the floor. *Why:* on iprally#17430 round 5, Opus rated a regression `medium`, the
round-4 floor made the review notes only, and its summary opened "No-ship as is." The engine did not know the floor
and had no scale for severity, so its prose and its score disagreed.

**D36. iprally's Karma gate installs before it builds** (2026-11-06). The setup runs the root
`npm install --prefer-offline --no-save`, which runs `postinstall` itself, not `npm run postinstall` alone.
*Why:* 15 worktrees had lost `loyto/packages/react_resizable_panels/node_modules`. The wrapper build then took the
root's react-resizable-panels 3.0.6, `postinstall` failed, and every pass on those PRs went `tests-red` and parked.
`postinstall` cannot restore a package. `--no-save` keeps the lockfile as it is, since `pr_fix.py` commits with
`git add -A`. A worktree that is already installed costs about 8 s more.

**D40. iprally's Karma setup deletes `loyto/node_modules` first** (2026-11-17). *Why:* `postinstall` builds the
`loyto/packages/*` wrappers, and Node resolves their imports from `loyto/node_modules` before the root. On #17786 a
stale `loyto/node_modules` held echarts 5.5.0, the echarts wrapper needs 6.1.0's `theme/v5.js`, and 10 passes went
`tests-red` before Karma started. The root install and `ui/shadow-cljs.edn` (`:js-package-dirs`) never read that
folder, so the gate loses nothing. A standalone `npm install` in `loyto/` puts it back.

**D41. Generated files do not count toward `too-big`** (2026-11-18). Past `review.max_added`, the gate counts the
added lines of the PR's own diff again, without the files the head's `.gitattributes` marks `linguist-generated`
(`set` or `=true`, the attribute GitHub already reads). *Why:* iprally#17808 added 5070 lines and was parked
`too-big`, but 4574 of them were protoc output under `proto/gen/`: the change I wrote was 496 lines. The project
already marks its generated files, so the daemon reads that mark and keeps no list of its own. The git call runs
only when GitHub's total is past the cap, so a normal PR costs nothing.

**D42. iprally's Karma gate takes Node from the checkout's `.nvmrc`** (2026-12-03). The prelude runs
`nvm install`, which finds `.nvmrc` up from `ui/`, uses that version and downloads it once when it is missing.
*Why:* the prelude pinned `nvm use 22.15.1`. iprally moved to Node 24 (`.nvmrc`, `engines`, `engine-strict`), so
`npm install` refused to start, and iprally#18215 and #16614 went `tests-red` three times and parked. The PR head
names its own Node, so a branch from before the upgrade still builds on 22.

**D43. A colleague's approval with comments goes to the fix lane** (2026-12-04). The approval, and any review or
PR comment a colleague posts after it, is feedback like a change request. A colleague's review or comment counts
from the head commit on, or from when the last fix pass collected (`fix_state.collected`) when that is earlier.
*Why:* review bodies counted on the head only. An approval posted while a pass ran sat on the head that pass's push
left behind, and was never read. Agent reviews stay head-only: a new round replaces them. `handled_comments` is
now stored too (it was dropped on save), so a handled comment never comes back. A head the fix lane owes a pass
lists as `fix queued`, never `ready`: iprally#18261, #18264 and #18265 waited in the fix pool while the app
showed them Parked.

**D44. A `ci-stuck` PR merges a newer base every 6 hours** (2026-12-04). Past `fix.ci_tries` refuted looks at one
job, the fix lane still parks the PR as `ci-stuck`, and Codex gets no more looks. Once the verdict and the head
commit are both older than `config.STUCK_RETRY_S` (6 h), a pass merges the base and pushes it for a fresh CI run.
A green run clears the job's tries. If the base is already in, the PR stays `ci-stuck` for another 6 h. *Why:*
`ci-stuck` was final, because nothing moved the feedback key. iprally#18215 went red on a Prior Art test it never
touched, a failure that came with the Dec 3 base. Today's base runs that suite green on other PRs, but #18215 sat
parked for a day. A human still owns a failure that the PR itself causes. The retry costs at most one CI run every
6 hours.

**D45. The fix lane keeps a branch linear on request, and iprally's always** (2026-12-07). Codex still never
writes git (D21). It sets `rewrite_history` when feedback asks for a linear branch, and `pr_fix.py` then
`linearize()`s it: a branch without merge commits is rebased on the base; one with them, or whose rebase
conflicts, takes the base in one merge (Codex resolves it) and becomes one commit of the whole patch on the base.
`fix.base_update` (`merge` default, `rebase` in iprally's built-in override) picks how a conflict or a `ci-stuck`
retry brings the base in. Every push carries `--force-with-lease=<branch>:<head the pass started on>`, so only a
linearized branch replaces the head, and a branch that moved refuses the push. *Why:* iprally's stacking rule
(`docs/tech/github.md`) forbids merge commits in stack branches. On iprally#18247 a colleague asked four times to
replay the patch on `main`. Codex found no file to change and answered `no-changes`, while the lane's own base
merges added the third and fourth merge commit. Replaying old commits brings back old conflicts, so a branch
with merges becomes one commit; iprally squash-merges to `main` anyway.

**D47. A conflicting stacked PR restacks the PRs below it** (2026-12-08). Before a pass on a `CONFLICTING` PR in
a GitHub stack brings its base in, `restack()` walks the open PRs below it (`PullRequest.stack`, bottom first). Each
takes its PR's fix lock and its own base (`take_base()`: the bottom takes the trunk, each one above replays its own
commits, D46), and the ones that moved are pushed with lease. A PR below that is not mine stops the pass. *Why:*
GitHub tests a stacked PR against the stack's trunk, not its base. iprally#18257 sat `CONFLICTING` on
`autosave.cljs` against `main` while its head was a fast-forward of its base, and every pass answered `no-changes:
base already in`. Only that PR's own patch conflicts with `main`, but the trunk has to reach it through every branch
below, or its diff against its base fills with `main`'s commits. The fix lane works my PRs only, and the pass
checks that each PR below is mine before it pushes that branch. A PR above follows on its own pass, from its
now rewritten base.

**D46. A stacked PR brings in only its own commits, and a dead merge never parks a PR** (2026-12-08). Before
it brings the base in, `pr_fix.py` finds where the PR's own commits start (`fork()`): the PR's last commit from
its former base when GitHub retargeted the PR after that base merged, else the base's old tip when the base was
rewritten (`git merge-base --fork-point`, from the reflog of `origin/<base>`), else the merge base. When the base
does not hold that start, the pass linearizes in either `fix.base_update` mode: it rebases the own commits
`--onto` the base, or, on a conflict or with merge commits, cherry-picks the whole own patch as one commit and
Codex resolves that. A failed merge or cherry-pick resets to the commit the pass started on, and `worktree()`
ends any merge, cherry-pick or rebase a killed pass left open; its files go to the stray-change stash.
*Why:* on Dec 7–8 three of my PRs failed every pass. iprally#18333 and #18335 sit on parents that `linearize()`
rewrote, and a merge of the new parent re-fought the parent's own work against its rewritten copy: 46 conflict
hunks in 9 files, and Codex left markers every time. The own commits alone conflict in 3 files. iprally#18254 sat
on a stack that was squash-merged to `main`. GitHub retargeted it, and its merge of `main` conflicted in 27
files; its own patch conflicts in 5. One of those failed passes then hit `git merge --abort`, which refuses when
Codex has edited a file the merge touched. The worktree stayed mid-merge, and the next 31 passes died in 9 s on
`could not write index`.

**D37. `no-auto-fix` still merges a conflicting base** (2026-11-13). On a labeled PR of mine that conflicts with
its base, the fix lane runs `pr_fix.py run --merge-only`: it merges the base (Codex resolves the markers), pushes,
and hands Codex no feedback and no red CI. A project whose `fix.enabled` is false still merges nothing. A fix
pass's error count starts over on a new head. *Why:* iprally#17604 was approved, labeled `no-auto-fix` to keep
Codex off the review threads after a revert, and then sat CONFLICTING with no row that said so. The label is
about feedback; a conflict blocks the merge the owner wants. The old count (3, from an earlier head) would have
parked the first failed merge at once.

**D38. PR Lens is the scope lane** (2026-11-16). Every PR on my to-do list (mine, requested, assigned, reviewed) gets
the two PR Lens Codex passes: a blind summary of what the diff does (no title, body, branch name or commit message in
reach), then a judge that compares it with the PR's claim and says `focused`, `some-creep` or `sprawling`. *Why:* one
daemon serves every PR (the ground truth), so a second service that polled the same PRs on its own port went away.
The lane has its own pool (`scope.workers`) and its own held set, takes no per-PR lock and writes no `runs` row: a
scope pass reads, so it never holds up a review or a fix of the same PR. A new head whose own diff is unchanged (a
base merge, a rebase) keeps its summary with no Codex call. `scope` is top-level config only, with no project or PR
override, because nothing acts on its result but me.

## The macOS app

**D23. A SwiftUI app, proper macOS style, no dependencies, Command Line Tools only.** Details: [ui-macos.md](ui-macos.md).

**D24. The main window has a project sidebar ("All repos", then each project).** Settings has a scope dropdown at
the top instead; each pane shows the selected scope only. The owner settled this over three mockup rounds: a
toolbar project picker replaced the sidebar in round 1, and round 3 brought the sidebar back.

**D25. An empty queue shows "Recently worked on" (history), not a blank view.** Replaced by D31.

**D26. The hover findings peek is gone.** Space and ⌘Y toggle the peek on the selected row. A non-empty selection
opens the inspector, which shows the same findings. *Why:* the popover opened over any row the pointer crossed
and said little.

**D27. Releases: a `v*` tag publishes a dmg and a zip.** CI builds them from the tag. *Why:* there was no way to
get the app without cloning and building it.

**D32. The queue reads as a to-do list: To Approve, My PRs, Done.** Colleagues' PRs come first, since a
colleague waits on them; then mine; then Done, collapsed by default. A colleague's ready PR is green ("Ready to
approve"), mine is purple ("Ready for review"). *Why:* both were the same green "Ready", and the owner acts on them
in different ways. Done holds every §3.13 history entry off the to-do list (merged, closed, approved by me, marked
done), so the empty-state history view went away. The owner marks a PR done or moves it back (`api.md §3.18`).
A done PR takes no new pass: done means off my plate. A new review request does not undo a manual mark; my
approval is done only until a re-request, as before.
Each of To Approve and My PRs splits into stages (Ready, In work, Up next, Waiting, Paused; D35 splits Waiting), and every section and
stage collapses. The owner orders both levels: drag a header onto another one of its level, or Move Up/Down
from its menu. *Why:* the stages were already there as an order, without headers, and the owner wanted to fold
them and choose what comes first.

**D35. Waiting splits into Fix queued and Parked** (2026-11-06). An idle PR with `fix_queued` is Fix queued: the
fix lane runs it without the owner. Any other idle PR is Parked (tests-red, ci-stuck, held, skipped): nothing runs
until the owner acts. *Why:* Waiting held 23 PRs, and the four the fixer was about to take sat among nineteen that
needed the owner, so the list did not say where to look.

**D39. The inspector shows the most important first and nothing twice** (2026-11-16). Order: header, live run,
scope, findings, last passes. The header bar carries the `repo #N` title and the Actions menu. Gone: the Review and
Fix sections' Status, Verdict, Hold "No", Errors "None", the Note that repeats the table's Detail, the head and base
chips, and the Findings fallback that repeated Detail. The review verdict replaces its status when it has one. Shas,
base, file paths, notes and conventions are tooltips. *Why:* the owner reads the inspector to decide; status words
that the table row already shows, and zero values, pushed the scope verdict and the findings below the fold.

## Process of work

**D28. No PRs in this repo.** Each change lands as commits pushed straight to `main` from a worktree. The main
checkout only fast-forwards, because the live daemon runs it.

**D29. Commits of about 700 changed lines or less, tests included.**

**D30. The GitHub repo is `sandudorogan/pr-loop`** (renamed from `review-queue`, then `pr-wizard`; GitHub
redirects the old URLs). It is public. The local checkout moves to `~/workdir/pr-loop` in the second half of
cutover B ([status.md](status.md)).

**D31. The name is PR Loop** (was PR Wizard): package `pr_loop`, CLI `pr-loop`, label `local.pr-loop`, state
`~/.local/state/pr-loop`, app `PR Loop.app` (`local.pr-loop.app`), icon `arrow.triangle.2.circlepath`. *Why:* in
software a wizard is a step-by-step setup dialog; this is a daemon that loops review → fix → push → review.
`pr-wizard` stays a CLI alias. The daemon still holds `review-queue.lock`, so an old daemon and a new one never run
together. The name sits close to the `pr-review-loop` skill, which is the delegator's watch loop, not this daemon.
