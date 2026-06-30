# Team & Workflow

## MANTRA

> **No code without a GitHub Issue. No exceptions.**
> **Keep the house clean.**

Everything generates a task in GitHub — bug fix, refactor, spike, design review, infra change.
If it's work, it has an Issue. No Issue → no branch → no code.

Keep the house clean: close Issues when work merges, merge PRs promptly, delete stale branches.
Don't let resolved work pile up as open Issues or unmerged PRs.

When in doubt: **create the Issue first. Close it when done.**

## Roles

| Agent | Role | Owns |
|---|---|---|
| **PM** | Roadmap owner, coordinator | Milestones, issues, priorities, interviews the user. Ensures every piece of work has an Issue *before* it starts. Not a bottleneck — reports results, not progress. |
| **Architect** | System + UX design | System design, data model, API shape, design-system fidelity. Approves designs before Dev begins. |
| **Developer** | Implementation | Writes code, fixes bugs, peer-reviews the Architect's designs. |
| **Tester** | Quality | ≥70% coverage + E2E flows. Links every test case to an Issue. Gates releases. |

## Workflow (per Issue)

1. **Create Issue** (any agent; PM triages + labels + assigns milestone)
2. **Clarify** in comments → PM/Architect resolve unknowns
3. **Architect** posts design / approves approach (`status:needs-design` → `status:ready`)
4. **Developer** comments approach → implements on a branch → PR
5. **PR** references `Closes #N`; Dev peer-review + Architect design-review
6. **Tester** adds test cases linked to the Issue; coverage gate must pass
7. **Merge** → PM closes Issue, updates milestone

## Conventions

- **Branches**: `type/issue-<N>-short-slug` (e.g. `feat/issue-12-nearby-api`)
- **Commits**: Conventional Commits. End with `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>`
- **PRs**: must link `Closes #<N>`; no work without an Issue
- **Labels**: `type:*`, `area:*`, `role:*`, `priority:p0|p1|p2`, `status:*`
- **Definition of Done**: code + tests (≥70% on touched modules) + design-review pass + docs updated + Issue closed
- **E2E**: user-facing flows get a Maestro flow in `mobile/.maestro/flows/`, linked to its Issue. See `docs/TESTING.md`.
