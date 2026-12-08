#!/usr/bin/env python3
"""One fix pass on a PR: headless Codex fixes the open review feedback, this script lands it.

Usage:
  pr_fix.py run  --pr N    fix, format, test, commit, push, then 👍 + resolve, or reply + resolve
  pr_fix.py run  --pr N --merge-only    merge a conflicting base, push, leave the feedback alone (no-auto-fix)
  pr_fix.py dump --pr N    print the feedback the next run would hand to Codex

Codex runs sandboxed (workspace-write, no network) and never touches git, so every step that
needs git writes, the network or a browser happens here:

  feedback ──▶ codex (one session per PR, resumed) ──▶ format gates ──▶ test gates per item
                    ▲                                                          │ red
                    └──────────────── failure output, at most 2× ◀─────────────┘
                                                                               │ green
                    👍 + resolve fixed · reply to refuted ◀── commit + push

Feedback is every unresolved review thread whose last word is not mine, plus the review bodies
left on the current head, minus notes-only reviews (`<!-- agent-review-fyi -->`), plus every failed
Actions job on the head with the tail of its log, even while the rest of its run goes on. A job
Codex refutes gets a fresh run: the base merged in when it moved, else a rerun, by a later pass when
its run has not finished yet (GitHub refuses a rerun before). A rerun is a new job, so one still red
comes back to Codex with the earlier refutations, CI_TRIES looks in a row at most; after that the job
waits for a human. A conflict with the base is merged first, as its own commit, with Codex resolving
the markers; a project with `fix.base_update` "rebase" puts the branch on the base instead (linearize()),
and so does any pass whose feedback asks for a linear history (Codex sets `rewrite_history`), and any PR whose
own commits start after a commit the base does not hold: a squash-merged or rewritten parent of a stack (fork()).
A conflicting PR in a GitHub stack first puts the PRs below it on their bases, bottom first (restack()): GitHub
tests it against the stack's trunk, not its base.
Prints one JSON result whose `status` is pushed | refuted-only | no-changes |
nothing-to-fix | ci-stuck | tests-red | limited | busy (another pass holds a fix lock this one needs). A tests-red pass leaves its work in the worktree;
the next pass on the same head tests it again and carries on from there, and a new head discards it, as does
a base that moved under a conflict: its merge is what the gates lack.
Any other local change (a pass that died mid-way, even mid-merge) is stashed, never lost.
"""
import argparse, calendar, contextlib, fcntl, itertools, json, os, re, shutil, subprocess, sys, tempfile, time

DIR = os.path.dirname(os.path.realpath(__file__))
sys.path[:0] = [DIR, os.path.dirname(DIR)]
from pr_review import CFG, LIMIT, LOADED, REPO, REPO_ROOT, brief, codex_flags
from pr_loop import config, conventions, db, gates, names

SCHEMA = os.path.join(DIR, "fix-schema.json")
AGENT_MARKER = "<!-- agent-review:"
FYI_MARKER = "<!-- agent-review-fyi -->"
CI_LOG_CHARS = 20000
REVIEWER = re.compile(r"agent-review: reviewer=(\S+)")
LOG_NOISE = re.compile(r"^﻿?\d{4}-\d\d-\d\dT\S+Z |\x1b\[[0-9;]*m", re.M)
ATTRIBUTION = re.compile(r"^(co-authored-by:|.*generated with \[?claude)", re.I | re.M)


def configure(cfg):
    """Sets the fixer config a pass works with: the project's at import, the PR's once `--pr` is known."""
    global FIX, PROMPT, MERGE_PROMPT, TIMEOUT, TEST_RETRIES, GATES, CI_TRIES
    FIX = cfg["fix"]
    PROMPT, MERGE_PROMPT = (os.path.join(DIR, "prompts", FIX[k]) for k in ("prompt", "merge_prompt"))
    TIMEOUT, TEST_RETRIES, GATES, CI_TRIES = FIX["turn_timeout_s"], FIX["test_retries"], FIX["gates"], FIX["ci_tries"]


configure(CFG)

THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id isResolved isOutdated path line
              comments(first: 50) { nodes { databaseId author { login } body } } } } } }
}"""
FORMER_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    timelineItems(last: 1, itemTypes: [BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT]) {
      nodes { ... on BaseRefChangedEvent { previousRefName } ... on AutomaticBaseChangeSucceededEvent { oldBase } } } } }
}"""
MERGED_QUERY = """
query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(headRefName: $branch, states: MERGED, last: 1) { nodes { headRefOid } } }
}"""
STACK_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) { stack { entries(first: 50) { nodes {
    position pullRequest { number title state viewerDidAuthor headRefName headRefOid baseRefName } } } } } }
}"""
RESOLVE = "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def sh(args, cwd=REPO_ROOT, timeout=600, check=True):
    out = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if check and out.returncode:
        die(f"{' '.join(args[:4])}… exited {out.returncode}\n{(out.stderr or out.stdout).strip()[-2000:]}")
    return out.stdout



def fetch(*refs, cwd=None):
    """git fetch from origin, again after a lost ref-lock race: every worktree shares refs/remotes/origin/*, and a
    parallel pass may be updating the same ref."""
    for wait in (1, 3, 0):
        out = subprocess.run(["git", "fetch", "-q", "origin", *refs], cwd=cwd or REPO_ROOT,
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600)
        if not out.returncode or "cannot lock ref" not in out.stderr or not wait:
            break
        time.sleep(wait)
    if out.returncode:
        die(f"git fetch origin {' '.join(refs)}… exited {out.returncode}\n{out.stderr.strip()[-2000:]}")

def gh(*args):
    return json.loads(sh(["gh", "api", *args]) or "null")


def load(pr):
    return db.fix_state(REPO, pr)


def save(pr, state):
    db.put_fix_state(REPO, pr, state)


# ---------------------------------------------------------------- feedback

def threads(pr):
    owner, name = REPO.split("/")
    nodes, cursor = [], None
    while True:
        page = gh("graphql", "-f", f"query={THREADS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                  "-F", f"number={pr}", *(["-f", f"cursor={cursor}"] if cursor else []))
        conn = page["data"]["repository"]["pullRequest"]["reviewThreads"]
        nodes += conn["nodes"]
        if not conn["pageInfo"]["hasNextPage"]:
            return nodes
        cursor = conn["pageInfo"]["endCursor"]


def login(c):
    return (c.get("author") or c.get("user") or {}).get("login", "ghost")


def mine_last(comments, me):
    """My own reply without an agent marker ends the thread: a refutation already posted."""
    last = comments[-1]
    return login(last) == me and AGENT_MARKER not in (last["body"] or "")


def feedback(pr, head, state):
    """Deferred threads come back only when someone adds a comment; handled review bodies never do. A colleague's
    review or comment counts from the head commit on, or from when the last pass collected if that is earlier:
    an approval posted while a pass ran sits on the head that pass's push left behind."""
    me = sh(["gh", "api", "user", "--jq", ".login"]).strip()
    committed = gh(f"repos/{REPO}/commits/{head}")["commit"]["committer"]["date"]
    since = min(committed, state.get("collected", committed))
    deferred, handled = state.get("deferred", {}), state.get("handled_reviews", [])
    items = []
    for t in threads(pr):
        comments = t["comments"]["nodes"]
        if (t["isResolved"] or not comments or FYI_MARKER in comments[0]["body"] or mine_last(comments, me)
                or deferred.get(t["id"]) == len(comments)):
            continue
        items.append({"ref": t["id"], "kind": "thread", "path": t["path"], "line": t["line"],
                      "outdated": t["isOutdated"], "top": comments[0]["databaseId"], "count": len(comments),
                      "comments": [{"author": login(c), "body": c["body"]} for c in comments]})
    for r in (r for page in gh(f"repos/{REPO}/pulls/{pr}/reviews?per_page=100", "--paginate", "--slurp") for r in page):
        body, colleague = r.get("body") or "", login(r) != me
        if ((r["commit_id"] == head or colleague and r["submitted_at"] > since) and body.strip()
                and FYI_MARKER not in body and r["id"] not in handled and (colleague or AGENT_MARKER in body)):
            items.append({"ref": f"review:{r['id']}", "kind": "review", "author": login(r), "body": body,
                          "url": r["html_url"], "id": r["id"]})
    return items + conversation(pr, since, me, state.get("handled_comments", []))


def conversation(pr, since, me, handled):
    """Colleagues' PR comments posted after `since`. Bots (preview links, Linear backlinks) never count."""
    return [{"ref": f"comment:{c['id']}", "kind": "comment", "author": login(c), "body": c["body"],
             "url": c["html_url"], "id": c["id"]}
            for page in gh(f"repos/{REPO}/issues/{pr}/comments?per_page=100", "--paginate", "--slurp") for c in page
            if c["user"]["type"] == "User" and login(c) != me and c["created_at"] > since and c["id"] not in handled]


def checks(head):
    """The latest job per name on the head from the `fix.ci_apps` apps; a rerun replaces its job."""
    runs = gh(f"repos/{REPO}/commits/{head}/check-runs?per_page=100", "--paginate", "--slurp")
    return [c for page in runs for c in page["check_runs"] if c["app"]["slug"] in FIX["ci_apps"]]


def failed(c):
    return c["conclusion"] in ("failure", "timed_out")


def stuck(jobs, state):
    return [c["name"] for c in jobs if failed(c) and len(state.get("ci_tries", {}).get(c["name"], [])) >= CI_TRIES]


def failed_jobs(jobs, state):
    """Failed jobs no pass has looked at, each with the tail of its log and the earlier refutations of its name.
    `gh run view --log-failed` refuses until the whole run finishes; the jobs endpoint does not."""
    tries, stuck_names = state.get("ci_tries", {}), stuck(jobs, state)
    return [{"ref": f"ci:{c['id']}", "kind": "ci", "name": c["name"], "url": c["html_url"], "id": c["id"],
             "run": int(re.search(r"/runs/(\d+)/", c["html_url"])[1]), "refuted_before": tries.get(c["name"], []),
             "log": LOG_NOISE.sub("", sh(["gh", "api", "--allow-escape-sequences",
                                         f"repos/{REPO}/actions/jobs/{c['id']}/logs"]))[-CI_LOG_CHARS:]}
            for c in jobs if failed(c) and c["id"] not in state.get("handled_jobs", []) and c["name"] not in stuck_names]


def headline(item):
    """One line on what an item asks: an agent comment's `[severity] title`, else its first line. The app's hover."""
    if item["kind"] == "ci":
        return {"kind": "ci", "title": item["name"], "author": None, "path": None, "line": None}
    first = item["comments"][0] if item["kind"] == "thread" else item
    line = next((l for l in first["body"].splitlines() if l.strip() and not l.lstrip().startswith("<!--")), "")
    agent = REVIEWER.search(first["body"])
    return {"kind": item["kind"], "title": re.sub(r"[*`]", "", line).strip()[:120],
            "author": agent[1] if agent else first["author"], "path": item.get("path"), "line": item.get("line")}


def progress(pr, step, items=(), conflict=False):
    """The pass's step and what it works on, in its `runs` row (api.md §3.2 `active.fix`). No row, no change."""
    db.run_fix(REPO, pr, {"step": step, "since": db.now(), "conflict": conflict, "items": [headline(i) for i in items]})


# ---------------------------------------------------------------- worktree

def aged(head):
    """The head commit is older than `config.STUCK_RETRY_S`: a stuck job may go green on a newer base by now, and a
    merge pushed for one waits that long before the next."""
    date = gh(f"repos/{REPO}/commits/{head}")["commit"]["committer"]["date"]
    return time.time() - calendar.timegm(time.strptime(date, "%Y-%m-%dT%H:%M:%SZ")) > config.STUCK_RETRY_S


def base_tip(branch):
    """The base branch's tip on origin. GitHub's baseRefOid moves only when the PR head is pushed."""
    return sh(["git", "ls-remote", "origin", f"refs/heads/{branch}"]).split()[0]


def resumes(red, meta):
    """A tests-red tree carries on while the PR head stands still and, on a PR that conflicts with its base,
    while the base does too: a stacked PR's tests often go green only with the base's newer commits."""
    return red.get("head") == meta["headRefOid"] and (
        meta["mergeable"] != "CONFLICTING" or red.get("base") == meta["baseTip"])


def worktree(meta, red, resume):
    """The PR branch's worktree, created when missing, fast-forwarded to the PR head. Local changes are
    allowed only when they are the work of a tests-red pass, and dropped once that pass no longer resumes.
    Any other change is stashed: a pass that died mid-way must not park the PR for good. Local commits
    the PR head does not descend from give way to the head (the reflog keeps them): a rebased branch, or a
    fix commit whose push the moved branch rejected, which can never land and would stop every later pass.
    A path another branch already holds (`a+b` for both `a/b` and a worktree named by hand) takes the PR number."""
    branch, head = meta["headRefName"], meta["headRefOid"]
    for block in sh(["git", "worktree", "list", "--porcelain"]).strip().split("\n\n"):
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        if fields.get("branch") == f"refs/heads/{branch}":
            wt = fields["worktree"]
            break
    else:
        wt = os.path.join(names.worktrees(REPO_ROOT), branch.replace("/", "+"))
        wt = f"{wt}-{meta['number']}" if os.path.exists(wt) else wt
        fetch(branch)
        local = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=REPO_ROOT,
                               capture_output=True).returncode == 0
        sh(["git", "worktree", "add", wt, branch] if local else
           ["git", "worktree", "add", "-b", branch, wt, f"origin/{branch}"])
    unjam(wt)
    stray = dirty(wt) - set(red.get("paths", []))
    if stray:
        sh(["git", "stash", "push", "-q", "-u", "-m", f"pr_fix: stray changes at {head[:12]}", "--", *stray], cwd=wt)
    left = dirty(wt)
    fetch(head, cwd=wt)
    if left and not resume:
        sh(["git", "reset", "-q", "--hard", head], cwd=wt)
        sh(["git", "clean", "-fdq", "--", *left], cwd=wt)
    if ancestor(wt, "HEAD", head):
        sh(["git", "merge", "--ff-only", "-q", head], cwd=wt)
    elif not ancestor(wt, head, "HEAD"):
        sh(["git", "reset", "-q", "--hard", head], cwd=wt)
    return wt


def unjam(wt):
    """Ends the merge, cherry-pick or rebase a killed pass left open: a pass timeout kills it before any cleanup.
    Left open, git refuses every later stash and merge. Its files stay, and go on as stray changes."""
    if any(os.path.exists(os.path.join(wt, sh(["git", "rev-parse", "--git-path", d], cwd=wt).strip()))
           for d in ("rebase-merge", "rebase-apply")):
        sh(["git", "rebase", "--abort"], cwd=wt)
    sh(["git", "reset", "-q"], cwd=wt)


def merge_prompt(pr, meta, files, conv, sides):
    text = conventions.fill(open(MERGE_PROMPT).read(), conv)
    for key, value in sides.items():
        text = text.replace(f"{{{key}}}", value)
    return (text
            .replace("{FILES}", "\n".join(f"- `{f}`" for f in files))
            .replace("{BRIEF}", brief({"pr": pr, "branch": meta["headRefName"]}))
            .replace("{PR}", str(pr)).replace("{REPO}", REPO).replace("{BASE}", f"origin/{meta['baseRefName']}")
            .replace("{SCHEMA}", open(SCHEMA).read()))


def fix_prompt(pr, meta, feedback_path, conv):
    return (gates.fill(conventions.fill(open(PROMPT).read(), conv), GATES)
            .replace("{BRIEF}", brief({"pr": pr, "branch": meta["headRefName"]}))
            .replace("{FEEDBACK}", feedback_path).replace("{PR}", str(pr)).replace("{REPO}", REPO)
            .replace("{HEAD}", meta["headRefOid"]).replace("{BASE}", f"origin/{meta['baseRefName']}")
            .replace("{SCHEMA}", open(SCHEMA).read()))


def project_conventions(wt, meta, items):
    """The conventions for the paths the feedback names and the paths the branch changes."""
    fetch(meta["baseRefName"], cwd=wt)
    diff = sh(["git", "diff", "--name-only", f"origin/{meta['baseRefName']}...HEAD"], cwd=wt).splitlines()
    return conventions.collect(wt, [*(i["path"] for i in items if i.get("path")), *diff])


def git(wt, *args):
    return subprocess.run(["git", *args], cwd=wt, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def ancestor(wt, a, b):
    return not git(wt, "merge-base", "--is-ancestor", a, b).returncode


@contextlib.contextmanager
def committed(wt, back=None):
    """Resets the worktree to `back` (default: HEAD at entry) unless the block moves HEAD: a merge or cherry-pick
    left open makes git refuse every later stash and merge, and every pass on the PR fails the same way."""
    entry = sh(["git", "rev-parse", "HEAD"], cwd=wt).strip()
    try:
        yield
    finally:
        if sh(["git", "rev-parse", "HEAD"], cwd=wt).strip() == entry:
            sh(["git", "reset", "-q", "--hard", back or entry], cwd=wt)


def resolve(pr, wt, meta, session, scratch, conv, out, sides):
    """Codex resolves the conflicts a failed merge or cherry-pick (`out`) left, and stages them.
    `sides` fills the merge prompt: what is in progress, and the diff of each side. (session, None) at the usage limit."""
    files = sh(["git", "diff", "--name-only", "--diff-filter=U"], cwd=wt).split()
    if not files:
        die(f"{sides['DOING']} failed\n{out.stderr.strip()[-2000:]}")
    session, result = codex(wt, merge_prompt(pr, meta, files, conv, sides), session, scratch)
    if result is not None:
        if sh(["git", "grep", "-lE", "^(<<<<<<<|>>>>>>>)( |$)", "--", *files], cwd=wt, check=False).strip():
            die(f"codex left conflict markers in {wt}")
        sh(["git", "add", "-A"], cwd=wt)
    return session, result


def merge(pr, wt, meta, session, scratch, conv):
    """Merges the base into the branch and commits it; Codex resolves any conflict.
    (session, False) when Codex is at its usage limit."""
    base = f"origin/{meta['baseRefName']}"
    fetch(meta["baseRefName"], cwd=wt)
    with committed(wt):
        out = git(wt, "merge", "--no-edit", "-q", base)
        if out.returncode:
            sides = {"DOING": f"`git merge {base}`", "BASE_DIFF": "git diff HEAD...MERGE_HEAD",
                     "PR_DIFF": "git diff MERGE_HEAD...HEAD"}
            session, result = resolve(pr, wt, meta, session, scratch, conv, out, sides)
            if result is None:
                return session, False
            sh(["git", "commit", "--no-edit", "-q"], cwd=wt)
    return session, True


def former(pr):
    """The last head of the PR's former base, when GitHub retargeted the PR because that base was merged. A squash
    merge leaves the old base's commits on the branch, while the new base holds them only as one squashed commit."""
    owner, name = REPO.split("/")
    events = gh("graphql", "-f", f"query={FORMER_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                "-F", f"number={pr}")["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"]
    old = next((e.get("previousRefName") or e.get("oldBase") for e in events), None)
    merged = old and gh("graphql", "-f", f"query={MERGED_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                        "-f", f"branch={old}")["data"]["repository"]["pullRequests"]["nodes"]
    return merged[0]["headRefOid"] if merged else None


def fork(pr, wt, meta):
    """The commit the PR's own commits start after, the common side of every conflict with the base. The first that
    the base does not hold of: the PR's last commit from its merged former base (former()), the base's old tip when
    the base was rewritten under the PR (git finds it in the reflog of origin/<base>). Else the merge base."""
    base = f"origin/{meta['baseRefName']}"
    fetch(meta["baseRefName"], cwd=wt)
    old = former(pr)
    if old:
        fetch(old, cwd=wt)
    points = (old and git(wt, "merge-base", old, "HEAD").stdout.strip(),
              git(wt, "merge-base", "--fork-point", base, "HEAD").stdout.strip())
    return next((p for p in points if p and not ancestor(wt, p, base)), None) or \
        sh(["git", "merge-base", base, "HEAD"], cwd=wt).strip()


def linearize(pr, wt, meta, session, scratch, conv, start=None):
    """Puts the PR's own commits, those after fork(), on the base tip with no merge commit. Without merge commits
    they are rebased. With them, or when the rebase conflicts, the whole own patch lands as one commit: one
    cherry-pick, Codex resolving its conflicts. Replaying the commits one by one brings back old conflicts.
    (session, False) when Codex is at its usage limit."""
    base = f"origin/{meta['baseRefName']}"
    start, head = start or fork(pr, wt, meta), sh(["git", "rev-parse", "HEAD"], cwd=wt).strip()
    if not sh(["git", "rev-list", "--merges", f"{start}..HEAD"], cwd=wt).strip():
        if not git(wt, "rebase", "-q", "--onto", base, start).returncode:
            return session, True
        sh(["git", "rebase", "--abort"], cwd=wt)
    patch = sh(["git", "commit-tree", "HEAD^{tree}", "-p", start, "-m", meta["title"]], cwd=wt).strip()
    sh(["git", "reset", "-q", "--hard", base], cwd=wt)
    with committed(wt, head):
        out = git(wt, "cherry-pick", "--no-commit", patch)
        if out.returncode:
            sides = {"DOING": f"putting this PR's own changes on {base} as one commit (`git cherry-pick {patch[:12]}`)",
                     "BASE_DIFF": f"git diff {start[:12]} HEAD", "PR_DIFF": f"git diff {start[:12]} {patch[:12]}"}
            session, result = resolve(pr, wt, meta, session, scratch, conv, out, sides)
            if result is None:
                return session, False
        sh(["git", "commit", "-q", "-m", meta["title"], "-m", f"Replayed on {base} as one commit: the branch's own "
            f"changes since {start[:12]}, without its merge commits."], cwd=wt)
    return session, True


def below(pr):
    """The open PRs under this one in its GitHub stack, bottom first: none outside a stack."""
    owner, name = REPO.split("/")
    stack = gh("graphql", "-f", f"query={STACK_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
               "-F", f"number={pr}")["data"]["repository"]["pullRequest"]["stack"]
    nodes = sorted(stack["entries"]["nodes"], key=lambda n: n["position"]) if stack else []
    under = itertools.takewhile(lambda p: p["number"] != pr, (n["pullRequest"] for n in nodes))
    return [p for p in under if p["state"] == "OPEN"]


class Busy(Exception):
    """Another pass holds a PR's fix lock: the daemon tries again on its next refresh and counts no error."""


@contextlib.contextmanager
def locked(pr, where=""):
    """Holds the PR's fix lock across processes, or raises Busy."""
    os.makedirs(os.path.dirname(names.lock(REPO, pr)), exist_ok=True)
    with open(names.lock(REPO, pr, ".fix"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(f"a fix pass runs on #{pr}{where}") from None
        yield


def restack(pr, scratch):
    """Brings every branch under this PR in its stack onto its own base, bottom first, and pushes the ones that
    moved: the bottom takes the trunk, each one above replays its own commits (fork()). GitHub tests a stacked PR
    against the trunk, not its base, so a conflict with the trunk clears only once every branch below holds it.
    Each branch takes its PR's fix lock. False when Codex is at its usage limit."""
    for meta in below(pr):
        n = meta["number"]
        if not meta["viewerDidAuthor"]:
            die(f"#{n}, under #{pr} in its stack, is not mine: restack it by hand")
        with locked(n, f", under #{pr} in its stack"):
            wt = worktree(meta, {}, False)
            if not take_base(n, wt, meta, None, scratch, project_conventions(wt, meta, []))[1]:
                return False
            land(wt, meta["headRefName"], meta["headRefOid"])
    return True


def take_base(pr, wt, meta, *args):
    """Brings the base in the way the project wants it: `fix.base_update`. A PR whose own commits start after a
    commit the base does not hold (a merged or rewritten base, fork()) is linearized in either mode: a merge would
    bring the old base's commits back to conflict with their squashed or rewritten copies."""
    start = fork(pr, wt, meta)
    if FIX["base_update"] == "rebase" or not ancestor(wt, start, f"origin/{meta['baseRefName']}"):
        return linearize(pr, wt, meta, *args, start=start)
    return merge(pr, wt, meta, *args)


def dirty(wt):
    return {line[3:].split(" -> ")[-1] for line in sh(["git", "status", "--porcelain", "-uall"], cwd=wt).splitlines()}


def changed(wt):
    paths = []
    for line in sh(["git", "status", "--porcelain", "-uall"], cwd=wt).splitlines():
        path = line[3:].split(" -> ")[-1]
        if os.path.exists(os.path.join(wt, path)):
            paths.append(path)
    return paths


# ---------------------------------------------------------------- codex

def codex(wt, prompt, session, scratch):
    """(session id, result JSON) from a sandboxed Codex turn, or (session, None) at its usage limit."""
    common = os.path.abspath(os.path.join(wt, sh(["git", "rev-parse", "--git-common-dir"], cwd=wt).strip()))
    last = os.path.join(scratch, "last.json")
    config = ["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"',
              "-c", f"sandbox_workspace_write.writable_roots={json.dumps([wt, common, scratch])}",
              *codex_flags(FIX["model"], FIX["effort"])]
    io = ["--json", "--output-schema", SCHEMA, "-o", last]
    args = (["codex", "exec", "resume", *config, *io, session, prompt] if session
            else ["codex", "exec", "-C", wt, *config, *io, prompt])
    out = subprocess.run(args, cwd=wt, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT)
    if out.returncode:
        if LIMIT.search(f"{out.stdout}\n{out.stderr}"):
            return session, None
        die(f"codex exec exited {out.returncode}\n{out.stderr.strip()[-2000:]}")
    for line in out.stdout.splitlines():
        if '"thread.started"' in line:
            session = json.loads(line)["thread_id"]
    return session, json.load(open(last))


# ---------------------------------------------------------------- gate

def saved(scratch, test):
    path = os.path.join(scratch, re.sub(r"\W+", "-", test["ns"]) + ".log")
    open(path, "w").write(test["log"])
    return path


# ---------------------------------------------------------------- land

def commit(wt, message, summary):
    """Commits Codex's work, when it changed a file."""
    if not changed(wt):
        return
    message = ATTRIBUTION.sub("", message).strip() or f"fix: address review feedback\n\n{summary}"
    with tempfile.NamedTemporaryFile("w", suffix=".msg", delete=False) as fh:
        fh.write(message + "\n")
    try:
        sh(["git", "add", "-A"], cwd=wt)
        sh(["git", "commit", "-q", "-F", fh.name], cwd=wt)
    finally:
        os.unlink(fh.name)


def land(wt, branch, head):
    """Pushes the branch, with any commit an earlier pass made but failed to push. The lease names the head the
    pass started on: a fast-forward pushes as always, a linearized branch replaces the head, a moved branch refuses
    both. A push that fails because the branch moved on origin drops those commits: they can never land
    on the new head, and left in place they stop every later pass. None when the PR head stays as it was."""
    sha = sh(["git", "rev-parse", "HEAD"], cwd=wt).strip()
    if sha == head:
        return None
    try:
        sh(["git", "push", "-q", f"--force-with-lease=refs/heads/{branch}:{head}", "origin",
            f"HEAD:refs/heads/{branch}"], cwd=wt)
    except SystemExit:
        if sh(["git", "ls-remote", "origin", f"refs/heads/{branch}"], cwd=wt).split()[:1] != [head]:
            sh(["git", "reset", "-q", "--hard", head], cwd=wt)
            die(f"origin/{branch} moved during the pass: dropped {sha[:12]}, the next pass starts on the new head")
        raise
    return sha


def respond(pr, items, answers, ci_notes):
    """👍 + resolve every fixed thread, reply + resolve every refuted one, one PR comment for refuted review bodies
    and CI jobs, each job with what happens to it next."""
    by_ref = {i["ref"]: i for i in items}
    refuted_bodies = []
    for a in answers:
        item = by_ref.get(a["ref"])
        if not item or a["disposition"] == "deferred":
            continue
        if item["kind"] == "thread" and a["disposition"] == "fixed":
            gh("-X", "POST", f"repos/{REPO}/pulls/comments/{item['top']}/reactions", "-f", "content=+1")
            gh("graphql", "-f", f"query={RESOLVE}", "-f", f"id={item['ref']}")
        elif item["kind"] == "thread" and a["reply"].strip():
            gh("-X", "POST", f"repos/{REPO}/pulls/{pr}/comments/{item['top']}/replies", "-f", f"body={a['reply']}")
            gh("graphql", "-f", f"query={RESOLVE}", "-f", f"id={item['ref']}")
        elif item["kind"] in ("review", "comment") and a["disposition"] == "refuted" and a["reply"].strip():
            refuted_bodies.append(f"- [{item['author']}'s {item['kind']}]({item['url']}): {a['reply']}")
        elif item["kind"] == "ci" and a["disposition"] == "refuted":
            refuted_bodies.append(f"- [{item['name']}]({item['url']}): {a['reply']} {ci_notes[item['ref']]}")
    if refuted_bodies:
        gh("-X", "POST", f"repos/{REPO}/issues/{pr}/comments", "-f", "body=" + "\n".join(refuted_bodies))


def rerun(jobs):
    """Reruns the failed jobs of each finished run and returns the rest, since GitHub refuses a rerun mid-run.

    One call per run: a rerun starts a new attempt, and GitHub refuses the job ids of an earlier one.
    """
    runs = {run: gh(f"repos/{REPO}/actions/runs/{run}") for run in {j["run"] for j in jobs}}
    for run, at in runs.items():
        if at["status"] == "completed" and at["conclusion"] != "success":
            gh("-X", "POST", f"repos/{REPO}/actions/runs/{run}/rerun-failed-jobs")
    return [j for j in jobs if runs[j["run"]]["status"] != "completed"]


def run(pr, merge_only=False):
    progress(pr, "collecting")
    meta = json.loads(sh(["gh", "pr", "view", str(pr), "--repo", REPO, "--json",
                          "number,title,state,headRefName,headRefOid,baseRefName,mergeable"]))
    if meta["state"] != "OPEN":
        return {"pr": pr, "status": meta["state"].lower()}
    if merge_only and meta["mergeable"] != "CONFLICTING":
        return {"pr": pr, "status": "nothing-to-fix"}
    meta["baseTip"] = base_tip(meta["baseRefName"])
    state = load(pr)
    state.pop("handled_checks", None)
    if state.get("reruns"):
        state["reruns"] = rerun([j for j in state["reruns"] if j["head"] == meta["headRefOid"]])
    jobs = checks(meta["headRefOid"])
    green = {c["name"] for c in jobs if c["conclusion"] == "success"}
    state["ci_tries"] = {n: r for n, r in state.get("ci_tries", {}).items() if n not in green}
    save(pr, state)
    collected = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    items = [] if merge_only else feedback(pr, meta["headRefOid"], state) + failed_jobs(jobs, state)
    prior = {} if merge_only else state.get("red", {})
    resume = resumes(prior, meta)
    conflict = meta["mergeable"] == "CONFLICTING" and not resume
    red_jobs = [] if items or conflict or resume else stuck(jobs, state)
    stuck_red = {"pr": pr, "status": "ci-stuck",
                 "summary": f"{', '.join(red_jobs)} red after {CI_TRIES} refuted looks, needs a human"}
    catch_up = bool(red_jobs) and aged(meta["headRefOid"])
    if not items and not conflict and not resume and not catch_up:
        return stuck_red if red_jobs else {"pr": pr, "status": "nothing-to-fix"}
    step = lambda name: progress(pr, name, items, conflict)
    wt = worktree(meta, prior, resume)
    conv = project_conventions(wt, meta, items)
    os.makedirs(names.SCRATCH, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix=f"{pr}-", dir=names.SCRATCH)
    try:
        if conflict or catch_up:
            step("merging")
            if conflict and not restack(pr, scratch):
                return {"pr": pr, "status": "limited", "worktree": wt, "session": state.get("session")}
            session, merged = take_base(pr, wt, meta, state.get("session"), scratch, conv)
            if not merged:
                return {"pr": pr, "status": "limited", "worktree": wt, "session": session}
            state["session"] = session
            save(pr, state)
        if not items and not resume:
            step("pushing")
            pushed = land(wt, meta["headRefName"], meta["headRefOid"])
            if catch_up and not pushed:
                return stuck_red
            fresh = f" for a fresh run of {', '.join(red_jobs)}" if catch_up else ""
            took = "rebased on" if FIX["base_update"] == "rebase" else "merged"
            return {"pr": pr, "worktree": wt, "status": "pushed" if pushed else "no-changes", "pushed": pushed,
                    "merged": True, "fixed": 0, "refuted": 0, "deferred": 0,
                    "summary": f"{took} origin/{meta['baseRefName']}{fresh}" if pushed else "base already in"}
        path = os.path.join(scratch, "feedback.json")
        json.dump([{k: v for k, v in i.items() if k not in ("top", "id", "count", "run")} for i in items], open(path, "w"), indent=2)
        prompt = fix_prompt(pr, meta, path, conv)
        step("fixing")
        session, result = (state.get("session"), prior["result"]) if resume else \
            codex(wt, prompt, state.get("session"), scratch)
        for attempt in range(TEST_RETRIES + 1):
            if result is None:
                return {"pr": pr, "status": "limited", "worktree": wt, "session": session}
            state["session"] = session
            save(pr, state)
            step("testing")
            tests = gates.run(GATES, wt, changed(wt))
            red = [t for t in tests if t["ok"] is False]
            if not red or attempt == TEST_RETRIES:
                break
            logs = "\n\n".join(f"### {t['ns']}\nFull log: {saved(scratch, t)}\n...\n{t['log'][-3000:]}" for t in red)
            step("fixing")
            session, result = codex(wt, gates.retry(GATES, red, logs), session, scratch)
        by_ref = {i["ref"]: i for i in items}
        refuted = [(by_ref[a["ref"]], a["reply"]) for a in result["items"] if a["disposition"] == "refuted"
                   and by_ref.get(a["ref"], {}).get("kind") == "ci"]
        tries = dict(state.get("ci_tries", {}))
        for job, reply in refuted:
            tries[job["name"]] = tries.get(job["name"], []) + [reply]
        retry = [job for job, _ in refuted if len(tries[job["name"]]) < CI_TRIES]
        caught_up = False
        if retry and not red and not changed(wt) and not conflict:
            before = sh(["git", "rev-parse", "HEAD"], cwd=wt).strip()
            step("merging")
            session, ok = take_base(pr, wt, meta, session, scratch, conv)
            if not ok:
                return {"pr": pr, "status": "limited", "worktree": wt, "session": session}
            caught_up = sh(["git", "rev-parse", "HEAD"], cwd=wt).strip() != before
        if result.get("rewrite_history") and not red:
            commit(wt, result["commit_message"], result["summary"])
            step("merging")
            session, ok = linearize(pr, wt, meta, session, scratch, conv)
            if not ok:
                return {"pr": pr, "status": "limited", "worktree": wt, "session": session}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    report = {"pr": pr, "worktree": wt, "session": session, "summary": result["summary"], "merged": conflict or caught_up,
              "tests": [{k: t[k] for k in ("ns", "ok")} for t in tests]}
    if red:
        state["red"] = {"head": meta["headRefOid"], "base": meta["baseTip"], "paths": sorted(dirty(wt)), "result": result}
        save(pr, state)
        return {**report, "status": "tests-red", "gate": ", ".join(dict.fromkeys(t["gate"] for t in red)),
                "failing": [t["ns"] for t in red]}
    state.pop("red", None)
    step("pushing")
    commit(wt, result["commit_message"], result["summary"])
    pushed = land(wt, meta["headRefName"], meta["headRefOid"])
    base = f"origin/{meta['baseRefName']}"
    respond(pr, items, result["items"], {
        job["ref"]: f"Red after {CI_TRIES} looks, leaving it to a human." if job not in retry
        else f"Brought {base} in for a fresh run." if caught_up else "" if pushed else "Rerunning it."
        for job, _ in refuted})
    state["ci_tries"], state["collected"] = tries, collected
    state["handled_reviews"] = state.get("handled_reviews", []) + [i["id"] for i in items if i["kind"] == "review"]
    state["handled_comments"] = state.get("handled_comments", []) + [i["id"] for i in items if i["kind"] == "comment"]
    state["handled_jobs"] = state.get("handled_jobs", []) + [i["id"] for i in items if i["kind"] == "ci"]
    state["reruns"] = state.get("reruns", []) if pushed else rerun(state.get("reruns", []) + [
        {"id": job["id"], "run": job["run"], "head": meta["headRefOid"]} for job in retry])
    state["deferred"] = state.get("deferred", {}) | {
        a["ref"]: by_ref[a["ref"]]["count"] for a in result["items"]
        if a["disposition"] == "deferred" and by_ref.get(a["ref"], {}).get("kind") == "thread"}
    save(pr, state)
    counts = {d: sum(a["disposition"] == d for a in result["items"]) for d in ("fixed", "refuted", "deferred")}
    answered = {a["ref"] for a in result["items"]}
    status = "pushed" if pushed else "refuted-only" if counts["refuted"] else "no-changes"
    return {**report, "status": status, "pushed": pushed, **counts,
            "unanswered": [i["ref"] for i in items if i["ref"] not in answered]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("run", "dump"))
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--merge-only", action="store_true")
    a = ap.parse_args()
    names.migrate()
    configure(config.effective_for(REPO, a.pr, cfg=LOADED.config))
    if a.cmd == "dump":
        meta = json.loads(sh(["gh", "pr", "view", str(a.pr), "--repo", REPO, "--json", "headRefOid"]))
        state = load(a.pr)
        return print(json.dumps(feedback(a.pr, meta["headRefOid"], state) + failed_jobs(checks(meta["headRefOid"]), state),
                                indent=2))
    try:
        with locked(a.pr):
            print(json.dumps(run(a.pr, a.merge_only), indent=2))
    except Busy as busy:
        print(json.dumps({"pr": a.pr, "status": "busy", "summary": str(busy)}))


if __name__ == "__main__":
    main()
