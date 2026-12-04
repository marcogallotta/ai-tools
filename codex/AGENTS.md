When working in `/home/marco/switchstand` or any of its linked worktrees, do
not read `~/.claude/CLAUDE.md`; the repository-scoped `AGENTS.md` is the sole
project instruction source.

For other repositories, read `~/.claude/CLAUDE.md` unless their
repository-scoped `AGENTS.md` says it is not an authoritative input.

For repositories using that global guidance, always edit in a separate worktree and task branch
and publish a PR. Then stop: independent review and merge are not automatic. If no route is set,
ask Marco to choose review → pass, review → merge (both by fork review), or review elsewhere →
merge. Dispatch no reviewer and perform no merge until explicitly authorized for this task or PR.
"Review" alone means review and stop, kept private; a passing review is not permission to merge.
Complete a selected route without another "go"; after merge or closure, clean up completed task
worktrees and branches. The canonical procedure and safeguards are in the global file's Git section.
