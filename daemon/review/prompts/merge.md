You resolve the conflicts between PR #{PR} of {REPO} and its base, {BASE}. Your working directory is
the PR's worktree, in the middle of {DOING}. These files hold conflict markers:

{FILES}

{BRIEF}

When a `<task>` block is above, it tells you what the PR is for. Its process rules (a size limit, when
to stop or reply `ESCALATE`) were for the author who opened the PR. They do not apply to you: resolve
the conflicts even when the PR breaks them.

{CONVENTIONS}

## How to work

1. Follow the project's conventions in the `<conventions>` block, and read the docs they point to for the
   areas you touch.
2. For each conflict, read both sides: `{BASE_DIFF} -- <file>` shows what the base changed,
   `{PR_DIFF} -- <file>` shows what this PR changed.
3. Keep the intent of both sides. When the base renamed or moved code that the PR changes, put
   the PR's change on the new shape.
4. Remove every conflict marker. Change lines outside the conflicts only where the merged code
   does not compile or run without the change.
5. Do not run `git commit`, `git add`, `git merge` or any other command that writes to git. The
   caller commits the result.

## What you return

JSON that matches this schema:

```json
{SCHEMA}
```

- `commit_message`: empty. The caller writes the commit message.
- `items`: empty.
- `rewrite_history`: false.
- `summary`: one sentence per file: how you resolved it.
