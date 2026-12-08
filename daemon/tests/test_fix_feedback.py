import contextlib
from pathlib import Path
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from prs import check_run, pr_fix as fix


def comment(login, body="text", key="author"):
    return {key: {"login": login}, "body": body}


class MineLast(unittest.TestCase):
    def test_my_plain_reply_ends_the_thread(self):
        self.assertTrue(fix.mine_last([comment("rev"), comment("me", "refuted: it is fine")], "me"))

    def test_my_agent_comment_does_not(self):
        marked = f"{fix.AGENT_MARKER} reviewer=opus round=1 sha=abc -->\n**[high] t**"
        self.assertFalse(fix.mine_last([comment("me", marked)], "me"))

    def test_someone_elses_last_word_does_not(self):
        self.assertFalse(fix.mine_last([comment("me"), comment("rev")], "me"))

    def test_the_login_may_sit_under_user_and_a_deleted_author_is_a_ghost(self):
        self.assertTrue(fix.mine_last([comment("me", key="user")], "me"))
        self.assertFalse(fix.mine_last([{"author": None, "body": "x"}], "me"))
        self.assertEqual(fix.login({"author": None}), "ghost")

    def test_an_empty_body_counts_as_unmarked(self):
        self.assertTrue(fix.mine_last([{"author": {"login": "me"}, "body": None}], "me"))


class Rerun(unittest.TestCase):
    def rerun(self, jobs, runs):
        calls = []

        def gh(*args):
            calls.append(args)
            return runs.get(int(args[-1].split("/")[-1])) if len(args) == 1 else None

        with patch.object(fix, "gh", gh):
            return fix.rerun(jobs), [a[-1].split("actions/")[1] for a in calls if a[0] == "-X"]

    def test_two_jobs_of_one_finished_run_take_one_rerun(self):
        jobs = [{"id": 1, "run": 7, "head": "a"}, {"id": 2, "run": 7, "head": "a"}]
        waiting, posts = self.rerun(jobs, {7: {"status": "completed", "conclusion": "failure"}})
        self.assertEqual((waiting, posts), ([], ["runs/7/rerun-failed-jobs"]))

    def test_a_running_run_waits_and_a_green_one_is_dropped(self):
        jobs = [{"id": 1, "run": 7, "head": "a"}, {"id": 2, "run": 8, "head": "a"}]
        runs = {7: {"status": "in_progress", "conclusion": None}, 8: {"status": "completed", "conclusion": "success"}}
        self.assertEqual(self.rerun(jobs, runs), (jobs[:1], []))


class Stuck(unittest.TestCase):
    state = {"ci_tries": {"build": ["a", "b", "c"], "lint": ["a", "b"], "e2e": ["a", "b", "c", "d"]}}

    def test_failed_jobs_with_the_try_cap_reached(self):
        jobs = [check_run("build"), check_run("lint"), check_run("e2e", "timed_out"), check_run("new")]
        self.assertEqual(fix.stuck(jobs, self.state), ["build", "e2e"])

    def test_green_cancelled_and_untried_jobs_never_stick(self):
        jobs = [check_run("build", "success"), check_run("e2e", "cancelled"), check_run("lint", None)]
        self.assertEqual(fix.stuck(jobs, self.state), [])
        self.assertEqual(fix.stuck([check_run("build")], {}), [])

    def test_the_cap(self):
        self.assertEqual(fix.CI_TRIES, 3)


class FailedJobs(unittest.TestCase):
    def jobs(self, jobs, state, log="log"):
        with patch.object(fix, "sh", return_value=log) as sh:
            return fix.failed_jobs(jobs, state), sh

    def test_item_shape_and_log_request(self):
        items, sh = self.jobs([check_run("build", job=5, run=77)], {"ci_tries": {"build": ["earlier"]}}, "tail")
        self.assertEqual(items, [{"ref": "ci:5", "kind": "ci", "name": "build", "id": 5, "run": 77,
                                  "url": "https://github.com/o/r/actions/runs/77/job/5",
                                  "refuted_before": ["earlier"], "log": "tail"}])
        sh.assert_called_once_with(["gh", "api", "--allow-escape-sequences", f"repos/{fix.REPO}/actions/jobs/5/logs"])

    def test_skips_green_handled_and_stuck_jobs(self):
        jobs = [check_run("a", "success", 1), check_run("b", "failure", 2), check_run("c", "failure", 3),
                check_run("d", "timed_out", 4), check_run("e", "failure", 5)]
        state = {"handled_jobs": [2], "ci_tries": {"e": ["x", "y", "z"]}}
        items, _ = self.jobs(jobs, state)
        self.assertEqual([i["name"] for i in items], ["c", "d"])

    def test_log_noise_is_stripped_and_the_tail_kept(self):
        raw = "2026-10-25T10:00:00.1234567Z \x1b[31mred\x1b[0m line\n2026-10-25T10:00:01Z next"
        items, _ = self.jobs([check_run()], {}, raw)
        self.assertEqual(items[0]["log"], "red line\nnext")
        items, _ = self.jobs([check_run()], {}, "x" * (fix.CI_LOG_CHARS + 5))
        self.assertEqual(len(items[0]["log"]), fix.CI_LOG_CHARS)


class Conversation(unittest.TestCase):
    def test_colleagues_comments_after_the_head_commit_not_yet_handled(self):
        def issue(id, login, kind="User", at="2026-11-02T11:48:07Z"):
            return {"id": id, "user": {"login": login, "type": kind}, "body": f"body {id}", "created_at": at,
                    "html_url": f"https://github.com/o/r/pull/7#issuecomment-{id}"}
        pages = [[issue(1, "rev"), issue(2, "me"), issue(3, "pvbctl", "Bot"), issue(4, "rev", at="2026-10-23T11:00:00Z")],
                 [issue(5, "rev"), issue(6, "other")]]
        with patch.object(fix, "gh", return_value=pages):
            items = fix.conversation(7, "2026-10-23T11:24:46Z", "me", [5])
        self.assertEqual([i["id"] for i in items], [1, 6])
        self.assertEqual(items[0], {"ref": "comment:1", "kind": "comment", "author": "rev", "body": "body 1",
                                    "url": "https://github.com/o/r/pull/7#issuecomment-1", "id": 1})


class Feedback(unittest.TestCase):
    """The head commit is from 10:00; the last pass collected at 09:00 and pushed it."""

    def items(self, reviews, comments=(), state=None):
        commit = {"commit": {"committer": {"date": "2026-12-04T10:00:00Z"}}}
        with patch.object(fix, "sh", return_value="me\n"), patch.object(fix, "threads", return_value=[]), \
                patch.object(fix, "gh", side_effect=[commit, [reviews], [list(comments)]]) as gh:
            items = fix.feedback(7, "head", {"collected": "2026-12-04T09:00:00Z"} if state is None else state)
        gh.assert_any_call(f"repos/{fix.REPO}/commits/head")
        return [i["ref"] for i in items]

    def review(self, id, at, login="rev", sha="old", body="Approved. Please rename `x`."):
        return {"id": id, "user": {"login": login}, "body": body, "commit_id": sha, "submitted_at": at,
                "html_url": f"https://github.com/o/r/pull/7#pullrequestreview-{id}"}

    def comment(self, id, at):
        return {"id": id, "user": {"login": "other", "type": "User"}, "body": "Also add a test.", "created_at": at,
                "html_url": f"https://github.com/o/r/pull/7#issuecomment-{id}"}

    def test_an_approval_posted_while_the_last_pass_ran_counts_on_the_head_it_left_behind(self):
        self.assertEqual(self.items([self.review(1, "2026-12-04T09:30:00Z")]), ["review:1"])

    def test_colleagues_asking_for_more_after_the_approval_count_too(self):
        refs = self.items([self.review(1, "2026-12-04T09:30:00Z"), self.review(2, "2026-12-04T09:40:00Z", "other")],
                          [self.comment(3, "2026-12-04T09:45:00Z")])
        self.assertEqual(refs, ["review:1", "review:2", "comment:3"])

    def test_older_handled_and_agent_reviews_of_an_older_head_do_not(self):
        marked = f"{fix.AGENT_MARKER} reviewer=opus round=1 sha=old -->\n**[high] t**"
        reviews = [self.review(1, "2026-12-04T08:00:00Z"), self.review(2, "2026-12-04T09:30:00Z"),
                   self.review(3, "2026-12-04T09:30:00Z", "me", body=marked),
                   self.review(4, "2026-12-04T09:30:00Z", body=""),
                   self.review(5, "2026-12-04T08:00:00Z", "me", "head", marked)]
        self.assertEqual(self.items(reviews, state={"collected": "2026-12-04T09:00:00Z", "handled_reviews": [2]}),
                         ["review:5"])

    def test_without_an_earlier_pass_the_head_commit_is_the_floor(self):
        self.assertEqual(self.items([self.review(1, "2026-12-04T09:30:00Z"), self.review(2, "2026-12-04T10:30:00Z")],
                                    [self.comment(3, "2026-12-04T09:30:00Z")], {}), ["review:2"])


class Resumes(unittest.TestCase):
    red = {"head": "h", "base": "b"}

    def meta(self, head="h", base="b", mergeable="MERGEABLE"):
        return {"headRefOid": head, "baseTip": base, "mergeable": mergeable}

    def test_a_red_tree_resumes_on_the_same_head(self):
        self.assertTrue(fix.resumes(self.red, self.meta(base="moved")))
        self.assertTrue(fix.resumes(self.red, self.meta(mergeable="CONFLICTING")))

    def test_a_new_head_or_a_moved_base_under_a_conflict_starts_over(self):
        self.assertFalse(fix.resumes(self.red, self.meta(head="new")))
        self.assertFalse(fix.resumes(self.red, self.meta(base="moved", mergeable="CONFLICTING")))
        self.assertFalse(fix.resumes({"head": "h"}, self.meta(mergeable="CONFLICTING")))
        self.assertFalse(fix.resumes({}, self.meta()))


class Worktree(unittest.TestCase):
    """worktree() against a real origin: a clone at `root`, the PR branch `f` on top of `main`."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        origin, self.root = (os.path.join(self.dir.name, d) for d in ("origin", "root"))
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True)
        subprocess.run(["git", "clone", "-q", origin, self.root], check=True, capture_output=True)
        self.commit("base", "main")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "f")
        self.head = self.commit("feature", "f")
        self.git("push", "-q", "origin", "f")
        self.git("checkout", "-q", "main")
        self.git("branch", "-q", "-D", "f")
        real = fix.sh
        self.patches = [patch.object(fix, "REPO_ROOT", self.root), patch.object(fix, "former", return_value=None),
                        patch.object(fix, "sh", lambda args, cwd=None, **kw: real(args, cwd or self.root, **kw))]
        for p in self.patches:
            p.start()
        self.wt = self.worktree({}, False)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", cwd or self.root, *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, name, text, cwd=None):
        Path(cwd or self.root, name).write_text(text)
        self.git("add", name, cwd=cwd)
        self.git("commit", "-qm", name, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def worktree(self, red, resume, head=None):
        return fix.worktree({"headRefName": "f", "headRefOid": head or self.head}, red, resume)

    def test_a_rewritten_branch_whose_commits_the_head_holds_gives_way(self):
        self.git("checkout", "-q", "main")
        self.commit("other", "main moved")
        self.git("checkout", "-q", "-b", "g")
        rebased = self.commit("feature", "f")
        self.git("push", "-q", "-f", "origin", "g:f")
        self.worktree({}, False, rebased)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.wt), rebased)

    def test_a_commit_stranded_by_a_moved_branch_gives_way_to_the_new_head(self):
        self.commit("local", "push rejected", cwd=self.wt)
        self.git("checkout", "-q", "-b", "g", self.head)
        moved = self.commit("other", "pushed meanwhile")
        self.git("push", "-q", "origin", "g:f")
        self.worktree({}, False, moved)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.wt), moved)

    def test_a_push_the_moved_branch_rejects_gives_way_to_the_new_head(self):
        self.git("checkout", "-q", "-b", "g", self.head)
        moved = self.commit("other", "pushed meanwhile")
        self.git("push", "-q", "origin", "g:f")
        Path(self.wt, "fix").write_text("fix")
        with self.assertRaises(SystemExit):
            fix.commit(self.wt, "fix: x", "")
            fix.land(self.wt, "f", self.head)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.wt), self.head)
        self.worktree({}, False, moved)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.wt), moved)

    def test_a_push_that_fails_on_the_same_head_keeps_the_commit(self):
        hook = Path(self.dir.name, "origin", "hooks", "pre-receive")
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        Path(self.wt, "fix").write_text("fix")
        with self.assertRaises(SystemExit):
            fix.commit(self.wt, "fix: x", "")
            fix.land(self.wt, "f", self.head)
        self.assertNotEqual(self.git("rev-parse", "HEAD", cwd=self.wt), self.head)

    def test_the_base_tip_follows_a_push_to_the_base(self):
        self.git("checkout", "-q", "main")
        moved = self.commit("other", "main moved")
        self.git("push", "-q", "origin", "main")
        self.assertEqual(fix.base_tip("main"), moved)

    def test_a_path_another_branch_holds_gives_the_pr_its_own(self):
        self.git("worktree", "remove", "--force", self.wt)
        self.git("worktree", "add", "-q", "-b", "f-turn", self.wt, "main")
        wt = fix.worktree({"headRefName": "f", "headRefOid": self.head, "number": 7}, {}, False)
        self.assertEqual((wt, self.git("rev-parse", "HEAD", cwd=wt)), (f"{self.wt}-7", self.head))
        self.assertEqual(os.path.realpath(fix.worktree({"headRefName": "f", "headRefOid": self.head}, {}, False)),
                         os.path.realpath(wt))

    def test_red_work_stays_only_while_the_pass_resumes(self):
        Path(self.wt, "feature").write_text("red work")
        red = {"head": self.head, "paths": ["feature"]}
        self.worktree(red, True)
        self.assertEqual(Path(self.wt, "feature").read_text(), "red work")
        self.worktree(red, False)
        self.assertEqual(Path(self.wt, "feature").read_text(), "f")

    def move_main(self, name="other", text="main moved"):
        self.git("checkout", "-q", "main")
        self.commit(name, text)
        self.git("push", "-q", "origin", "main")

    def linearize(self):
        meta = {"baseRefName": "main", "title": "Add the feature"}
        with patch.object(fix, "merge_prompt", return_value="p"), \
                patch.object(fix, "codex", side_effect=self.resolve) as codex:
            out = fix.linearize(7, self.wt, meta, "s", self.dir.name, None)
        self.assertEqual(out, ("s", True))
        return codex

    def resolve(self, wt, prompt, session, scratch):
        Path(wt, "feature").write_text("both")
        return session, {}

    def branch(self):
        """Subjects on the branch from the base, oldest first, and its merge commits."""
        log = self.git("log", "--reverse", "--format=%s", "origin/main..HEAD", cwd=self.wt).splitlines()
        return log, self.git("rev-list", "--merges", "origin/main..HEAD", cwd=self.wt)

    def test_a_branch_without_merges_is_rebased_and_keeps_its_commits(self):
        self.move_main()
        self.commit("second", "s", cwd=self.wt)
        codex = self.linearize()
        codex.assert_not_called()
        self.assertEqual(self.branch(), (["feature", "second"], ""))
        self.assertEqual(Path(self.wt, "other").read_text(), "main moved")

    def test_a_branch_with_merge_commits_is_replayed_as_one_commit(self):
        self.move_main()
        self.git("merge", "-q", "--no-edit", "origin/main", cwd=self.wt)
        self.move_main("third", "main moved again")
        self.linearize()
        self.assertEqual(self.branch(), (["Add the feature"], ""))
        self.assertEqual(self.git("diff", "--name-only", "origin/main", cwd=self.wt), "feature")

    def test_a_rebase_that_conflicts_is_merged_once_and_replayed(self):
        self.move_main("feature", "main")
        codex = self.linearize()
        codex.assert_called_once()
        self.assertEqual(self.branch(), (["Add the feature"], ""))
        self.assertEqual(Path(self.wt, "feature").read_text(), "both")

    def test_a_linearized_branch_replaces_the_head_it_started_on(self):
        self.move_main()
        self.linearize()
        pushed = fix.land(self.wt, "f", self.head)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/f").split()[0], pushed)

    def test_the_lease_refuses_a_branch_that_moved_meanwhile(self):
        self.move_main()
        self.linearize()
        self.git("checkout", "-q", "-b", "g", self.head)
        moved = self.commit("other", "pushed meanwhile")
        self.git("push", "-q", "origin", "g:f")
        with self.assertRaises(SystemExit):
            fix.land(self.wt, "f", self.head)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/f").split()[0], moved)


    def test_a_merge_a_killed_pass_left_open_is_ended_and_its_files_stashed(self):
        self.move_main("feature", "main")
        self.git("fetch", "-q", "origin", cwd=self.wt)
        subprocess.run(["git", "-C", self.wt, "merge", "-q", "origin/main"], capture_output=True)
        Path(self.wt, "other").write_text("codex was here")
        self.worktree({}, False)
        self.assertFalse(Path(self.git("rev-parse", "--git-path", "MERGE_HEAD", cwd=self.wt)).exists())
        self.assertEqual((self.git("rev-parse", "HEAD", cwd=self.wt), self.git("status", "--porcelain", cwd=self.wt)),
                         (self.head, ""))
        self.assertIn("pr_fix: stray changes", self.git("stash", "list"))

    def test_a_failed_resolution_leaves_no_merge_open(self):
        self.move_main()
        self.move_main("feature", "main")
        edit = lambda wt, *_: (Path(wt, "other").write_text("codex edit"), ("s", {}))[1]
        with patch.object(fix, "merge_prompt", return_value="p"), \
                patch.object(fix, "codex", side_effect=edit), self.assertRaises(SystemExit):
            fix.merge(7, self.wt, {"baseRefName": "main"}, "s", self.dir.name, None)
        self.assertFalse(Path(self.git("rev-parse", "--git-path", "MERGE_HEAD", cwd=self.wt)).exists())
        self.assertEqual((self.git("rev-parse", "HEAD", cwd=self.wt), self.git("status", "--porcelain", cwd=self.wt)),
                         (self.head, ""))

    def parent(self, extra, message="parent"):
        Path(self.root, "extra").write_text(extra)
        Path(self.root, "parent").write_text("v1")
        self.git("add", "extra", "parent")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def stack(self):
        """The PR branch rebuilt as a stacked PR: the parent's commit on branch p, then the PR's own commit, which
        changes the parent's file. The parent's tip."""
        self.git("checkout", "-q", "-b", "p", "origin/main")
        tip = self.parent("old")
        self.git("push", "-q", "origin", "p")
        self.git("reset", "-q", "--hard", tip, cwd=self.wt)
        self.commit("parent", "v1 and the child", cwd=self.wt)
        return tip

    def test_a_rewritten_base_replays_only_the_prs_own_commits(self):
        self.stack()
        self.git("checkout", "-q", "-B", "p", "origin/main")
        self.parent("rewritten")
        self.commit("parent2", "a fix to the parent")
        self.git("push", "-q", "-f", "origin", "p")
        with patch.object(fix, "codex") as codex:
            out = fix.linearize(7, self.wt, {"baseRefName": "p", "title": "Add the child"}, "s", self.dir.name, None)
        self.assertEqual(out, ("s", True))
        codex.assert_not_called()
        self.assertEqual(self.git("log", "--format=%s", "origin/p..HEAD", cwd=self.wt), "parent")
        self.assertEqual(Path(self.wt, "parent2").read_text(), "a fix to the parent")

    def test_a_squash_merged_former_base_replays_only_the_prs_own_commits_in_merge_mode_too(self):
        tip = self.stack()
        self.git("checkout", "-q", "main")
        self.parent("old", "Parent (#1)")
        self.git("push", "-q", "origin", "main")
        with patch.object(fix, "former", return_value=tip), patch.object(fix, "codex") as codex, \
                patch.dict(fix.FIX, base_update="merge"):
            out = fix.take_base(7, self.wt, {"baseRefName": "main", "title": "Add the child"}, "s", self.dir.name, None)
        self.assertEqual(out, ("s", True))
        codex.assert_not_called()
        self.assertEqual(self.branch(), (["parent"], ""))
        self.assertEqual(Path(self.wt, "parent").read_text(), "v1 and the child")


    def test_a_stacked_pr_puts_the_branch_under_it_on_the_trunk_then_replays_its_own_commits(self):
        tip = self.stack()
        self.move_main()
        parent = {"number": 8, "title": "Parent", "state": "OPEN", "viewerDidAuthor": True, "headRefName": "p",
                  "headRefOid": tip, "baseRefName": "main"}
        os.makedirs(os.path.dirname(fix.names.lock(fix.REPO, 8, ".fix")), exist_ok=True)
        with patch.object(fix, "below", return_value=[parent]), patch.object(fix, "codex") as codex, \
                patch.dict(fix.FIX, base_update="rebase"):
            self.assertTrue(fix.restack(7, self.dir.name))
            out = fix.take_base(7, self.wt, {"baseRefName": "p", "title": "Child"}, "s", self.dir.name, None)
        self.assertEqual(out, ("s", True))
        codex.assert_not_called()
        pushed = self.git("ls-remote", "origin", "refs/heads/p").split()[0]
        self.assertEqual(self.git("log", "--format=%s", f"origin/main..{pushed}"), "parent")
        self.assertEqual(self.git("log", "--format=%s", "origin/p..HEAD", cwd=self.wt), "parent")
        self.assertEqual(Path(self.wt, "other").read_text(), "main moved")

class Headline(unittest.TestCase):
    def test_an_agent_thread_reads_its_reviewer_and_title(self):
        body = "<!-- agent-review: reviewer=opus round=1 sha=h -->\n**[high] One sub per hop**\n\nbody"
        item = {"kind": "thread", "path": "a.cljs", "line": 4, "comments": [{"author": "me", "body": body}]}
        self.assertEqual(fix.headline(item), {"kind": "thread", "title": "[high] One sub per hop", "author": "opus",
                                              "path": "a.cljs", "line": 4})

    def test_a_colleagues_comment_reads_its_first_line(self):
        item = {"kind": "comment", "author": "aino", "body": "\n`retry` twice?\nmore"}
        self.assertEqual(fix.headline(item), {"kind": "comment", "title": "retry twice?", "author": "aino",
                                              "path": None, "line": None})

    def test_a_job_reads_its_name(self):
        self.assertEqual(fix.headline({"kind": "ci", "name": "lint"})["title"], "lint")


class MergeOnly(unittest.TestCase):
    def run_pass(self, mergeable):
        meta = f'{{"state": "OPEN", "headRefName": "b", "headRefOid": "h", "baseRefName": "main", "mergeable": "{mergeable}"}}'
        with patch.object(fix, "sh", return_value=meta), patch.object(fix, "base_tip", return_value="t"), \
                patch.object(fix, "load", return_value={"red": {"head": "h", "paths": ["x"]}}), \
                patch.object(fix, "save"), patch.object(fix, "checks", return_value=[]), \
                patch.object(fix, "feedback") as feedback, patch.object(fix, "worktree", return_value="/wt") as wt, \
                patch.object(fix, "project_conventions"), patch.object(fix, "take_base", return_value=("s", True)), \
                patch.object(fix, "restack", return_value=True) as restack, \
                patch.object(fix, "land", return_value="p") as land, patch.object(fix, "progress") as progress:
            out = fix.run(1, merge_only=True)
        feedback.assert_not_called()
        self.restacked = restack.called
        self.steps = [c.args[1] for c in progress.call_args_list]
        return out, wt, land

    def test_a_conflict_is_merged_and_the_feedback_left_alone(self):
        out, wt, land = self.run_pass("CONFLICTING")
        self.assertEqual((out["status"], out["pushed"], out["fixed"]), ("pushed", "p", 0))
        wt.assert_called_once_with(unittest.mock.ANY, {}, False)
        land.assert_called_once_with("/wt", "b", "h")
        self.assertEqual(self.steps, ["collecting", "merging", "pushing"])
        self.assertTrue(self.restacked)

    def test_no_conflict_left_is_nothing_to_fix(self):
        out, wt, land = self.run_pass("MERGEABLE")
        self.assertEqual(out["status"], "nothing-to-fix")
        wt.assert_not_called()


class StuckRetry(unittest.TestCase):
    """build failed 3 refuted looks ago; the head commit is `age` hours old."""

    def run_pass(self, age, pushed="p"):
        meta = '{"state": "OPEN", "headRefName": "b", "headRefOid": "h", "baseRefName": "main", "mergeable": "MERGEABLE"}'
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age * 3600))
        with patch.object(fix, "sh", return_value=meta), patch.object(fix, "base_tip", return_value="t"), \
                patch.object(fix, "load", return_value={"ci_tries": {"build": ["a", "b", "c"]}}), \
                patch.object(fix, "save"), patch.object(fix, "checks", return_value=[check_run("build")]), \
                patch.object(fix, "feedback", return_value=[]), patch.object(fix, "gh", return_value={
                    "commit": {"committer": {"date": at}}}), patch.object(fix, "worktree", return_value="/wt"), \
                patch.object(fix, "project_conventions"), patch.object(fix, "take_base", return_value=("s", True)) as merge, \
                patch.object(fix, "land", return_value=pushed), patch.object(fix, "progress"):
            return fix.run(1), merge

    def test_a_fresh_head_stays_stuck_without_a_merge(self):
        out, merge = self.run_pass(1)
        self.assertEqual(out["status"], "ci-stuck")
        merge.assert_not_called()

    def test_an_aged_head_takes_the_base_in_for_a_fresh_run(self):
        out, merge = self.run_pass(7)
        self.assertEqual((out["status"], out["summary"]), ("pushed", "rebased on origin/main for a fresh run of build"))
        merge.assert_called_once()

    def test_an_aged_head_already_on_the_base_stays_stuck(self):
        out, _ = self.run_pass(7, pushed=None)
        self.assertEqual(out["status"], "ci-stuck")


class RewriteHistory(unittest.TestCase):
    """A colleague's comment asks for a linear branch; Codex sets `rewrite_history` or not."""

    def run_pass(self, rewrite):
        meta = '{"state": "OPEN", "headRefName": "b", "headRefOid": "h", "baseRefName": "main", "mergeable": "MERGEABLE"}'
        item = {"ref": "comment:1", "kind": "comment", "author": "aino", "body": "rebase it", "url": "u", "id": 1}
        result = {"commit_message": "", "summary": "s", "rewrite_history": rewrite,
                  "items": [{"ref": "comment:1", "disposition": "fixed", "reply": ""}]}
        calls = unittest.mock.Mock()
        with patch.object(fix, "sh", return_value=meta), patch.object(fix, "base_tip", return_value="t"), \
                patch.object(fix, "load", return_value={}), patch.object(fix, "save"), \
                patch.object(fix, "checks", return_value=[]), patch.object(fix, "feedback", return_value=[item]), \
                patch.object(fix, "worktree", return_value="/wt"), patch.object(fix, "project_conventions"), \
                patch.object(fix, "fix_prompt"), patch.object(fix, "codex", return_value=("s", result)), \
                patch.object(fix.gates, "run", return_value=[]), patch.object(fix, "changed", return_value=[]), \
                patch.object(fix, "commit", calls.commit), patch.object(fix, "respond"), patch.object(fix, "progress"), \
                patch.object(fix, "linearize", calls.linearize), patch.object(fix, "land", calls.land):
            calls.linearize.return_value, calls.land.return_value = ("s", True), "p"
            return fix.run(1), [c[0] for c in calls.mock_calls]

    def test_a_requested_rewrite_commits_then_linearizes_then_pushes(self):
        out, calls = self.run_pass(True)
        self.assertEqual((out["status"], out["fixed"]), ("pushed", 1))
        self.assertEqual(calls, ["commit", "linearize", "commit", "land"])

    def test_no_request_leaves_the_history_alone(self):
        _, calls = self.run_pass(False)
        self.assertEqual(calls, ["commit", "land"])

class Restack(unittest.TestCase):
    def test_the_open_prs_under_this_one_bottom_first(self):
        node = lambda pos, n, state="OPEN": {"position": pos, "pullRequest": {"number": n, "state": state}}
        nodes = [node(4, 18257), node(2, 18247), node(1, 18246, "MERGED"), node(5, 18260), node(3, 18248)]
        page = lambda stack: {"data": {"repository": {"pullRequest": {"stack": stack}}}}
        with patch.object(fix, "gh", return_value=page({"entries": {"nodes": nodes}})):
            self.assertEqual([p["number"] for p in fix.below(18257)], [18247, 18248])
        with patch.object(fix, "gh", return_value=page(None)):
            self.assertEqual(fix.below(1), [])

    def test_a_fix_lock_another_pass_holds_is_busy(self):
        with fix.locked(8):
            with self.assertRaisesRegex(fix.Busy, "#8, under #7"), \
                    patch.object(fix, "below", return_value=[{"number": 8, "viewerDidAuthor": True}]):
                fix.restack(7, "scratch")
        with fix.locked(8):
            pass

    def test_a_pr_under_it_that_is_not_mine_stops_the_pass(self):
        with patch.object(fix, "below", return_value=[{"number": 8, "viewerDidAuthor": False}]), \
                self.assertRaises(SystemExit):
            fix.restack(7, "scratch")


class Fetch(unittest.TestCase):
    def test_a_lost_ref_lock_race_fetches_again_and_another_failure_does_not(self):
        lost = subprocess.CompletedProcess([], 1, "", "error: cannot lock ref 'refs/remotes/origin/main'")
        for outs, calls in (([lost, subprocess.CompletedProcess([], 0, "", "")], 2),
                            ([subprocess.CompletedProcess([], 128, "", "fatal: couldn't find remote ref")], 1)):
            with patch.object(fix.subprocess, "run", side_effect=outs) as run, patch.object(fix.time, "sleep"), \
                    patch.object(fix, "die", side_effect=SystemExit) as die:
                with contextlib.suppress(SystemExit):
                    fix.fetch("main", cwd="/wt")
            self.assertEqual((run.call_count, die.called), (calls, calls == 1))

class TakeBase(unittest.TestCase):
    def test_the_project_setting_picks_merge_or_rebase_and_a_base_without_the_start_rebases(self):
        with patch.object(fix, "fork", return_value="start"), patch.object(fix, "merge", return_value="merged"), \
                patch.object(fix, "linearize", return_value="linear"):
            for mode, held, out in (("merge", True, "merged"), ("rebase", True, "linear"), ("merge", False, "linear")):
                with patch.dict(fix.FIX, base_update=mode), patch.object(fix, "ancestor", return_value=held):
                    self.assertEqual(fix.take_base(1, "wt", {"baseRefName": "main"}), out)


if __name__ == "__main__":
    unittest.main()
