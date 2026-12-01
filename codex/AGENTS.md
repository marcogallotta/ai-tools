When working in `/home/marco/switchstand` or any of its linked worktrees, do
not read `~/.claude/CLAUDE.md`; the repository-scoped `AGENTS.md` is the sole
project instruction source.

For other repositories, read `~/.claude/CLAUDE.md` unless their
repository-scoped `AGENTS.md` says it is not an authoritative input.

For repositories using that global guidance, a requested change includes its complete Git
workflow: always edit in a separate worktree and task branch, publish a PR, obtain independent
review of the exact head, follow the selected merge route, then remove completed worktrees and
branches. The default is fork review → merge; honor explicit wait or review-elsewhere choices.
Do not stop after an uncommitted edit or ask for another "go" for those authorized steps.
The canonical procedure and cleanup safeguards are in the global file's Git section.
