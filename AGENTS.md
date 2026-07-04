# Team & Workflow

## MANTRA

> **No code without a GitHub Issue. No exceptions.**
> **Keep the house clean.**

Everything generates a task in GitHub — bug fix, refactor, spike, design review, infra change.
If it's work, it has an Issue. No Issue → no branch → no code.

Keep the house clean: close Issues when work merges, merge PRs promptly, delete stale branches.
Don't let resolved work pile up as open Issues or unmerged PRs.

When in doubt: **create the Issue first. Close it when done.**

## Workflow (per Issue)

1. **Create Issue** at https://github.com/xess0fd00m/zang, describing the problem/goal.
2. **Clarify** in comments if the approach is unclear.
3. **Branch**: `type/issue-<N>-short-slug` (e.g. `feat/issue-12-add-c-command`).
4. **Implement** on the branch → open a PR referencing `Closes #N`.
5. **Merge** → close the Issue, delete the branch.

## Conventions

- **Branches**: `type/issue-<N>-short-slug`
- **Commits**: Conventional Commits. End with `Co-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>`
- **PRs**: must link `Closes #<N>`; no work without an Issue
- **Definition of Done**: code + tests + docs updated (README/ARCHITECTURE.md when behavior
  changes) + Issue closed + branch deleted
