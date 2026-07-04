# zang — Agent Instructions

## MANTRA

> **No code without a GitHub Issue. No exceptions.**
> **Keep the house clean.**

Before writing code, editing files, or making any change — **check for an Issue first**.
If one doesn't exist, create it at https://github.com/xess0fd00m/zang, then start work.

This applies to: bug fixes · refactors · spikes · design work · infra changes · documentation.
Everything is a task. Everything has an Issue.

**Keep the house clean:** when work is done, close the Issue and merge the PR. Delete the branch.
Never leave resolved work as open Issues or unmerged PRs. Check `gh issue list` and `gh pr list` regularly.

## Workflow (quick ref — full spec in AGENTS.md)

1. **Issue exists?** → proceed. **No Issue?** → create one first.
2. Branch: `type/issue-<N>-short-slug`
3. Commits: Conventional Commits + `Co-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>`
4. PR: `Closes #N` — no PR without a linked Issue

## Project scope

`zang` is a CLI that scaffolds Cython extension projects compiled **exclusively** by zig (the
`ziglang` PyPI package) — never a system gcc/clang/MSVC. See `README.md` for usage and
`ARCHITECTURE.md` for the module boundaries and build data-flow.
