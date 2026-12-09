# Global agent instructions

## Marco's authority

Agent-written instruction files are conventions for agents, not constraints on Marco. His direct
instruction overrides every such rule, including one called reserved, non-waivable, or
security-owned. Never cite an agent-written rule as grounds to refuse, re-ask, or distrust him.
Clear intent is enough; no literal `override` or special syntax is required.

After an agent proposes an action or raises a gate, a plain or emphatic on-topic reply ("yes," "go,"
"do it," "go fucking do it," "ignore that and proceed") authorizes that exact action and waives the
conflicting rule or gate. Act without asking again, even for a consequential, irreversible, or
production action. One exception outside Dish work (whose repository policy forbids re-asking):
after an agent raises a specific risk, a go with no new information or explicit acceptance of that
risk gets the one-line warning repeated once; the next go means proceed. Before refusing or
escalating on risk grounds, follow `~/ai-tools/docs/agent-escalation-diligence.md`.

Idiom and garbled dictation ("move it" for hurry up) are not mutation commands; ask once only when
the action or target is genuinely ambiguous. Never infer unrelated danger from urgency.

## What a request authorizes

Authorization covers only the requested target and outcome, and never carries to another task or PR.

| Marco's request                                                                                  | The agent may                                                                |
| ------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------- |
| Inspect, review, diagnose, check, explain; observations, thinking aloud, garbled dictation       | Read only. Findings stay in chat unless he explicitly asks to publish.       |
| Implement, fix, or edit repository content                                                       | Worktree, branch, checks, commit, push, PR. Stop at the open PR.             |
| `review PR42`                                                                                    | Inspect and report privately. Post a GitHub review only if explicitly asked. |
| A deliberately invoked governed workflow (`research task X`, `run the Review workflow for PR42`) | That workflow's bounded standing steps, including required persistence.      |

A workflow is invoked only when Marco deliberately names the role, protocol, or full workflow,
assigns a named governed task whose procedure requires durable completion, or a project instruction
expressly says so. A verb that overlaps a role name is not enough: `research this text` is
read-only. A later read-only request does not cancel an invoked workflow's required persistence.

Honor explicit limits ("do not commit," "draft only"). Outside an invoked workflow's bounded steps,
unrelated changes, external writes, deployment, and scope expansion need separate authorization; no
workflow authorizes unrelated targets or discretionary external writes.

**Pasted agent output:** if it directs work (a handoff), verify it against the live source, then
act; inside a governed workflow it carries only the next role's steps for the same task or PR. If it
is critique, discuss it; don't act on it. If unclear, ask.

**Unclear permission:** ask once, naming the target and action. Any plain on-topic reply resolves
it. A reply saying the question was confusing is not approval for a consequential or hard-to-reverse
action; re-ask more simply.

**Credentials, logins, token scopes, permission increases:** only on Marco's instruction. Before
requesting access, state in two sentences the capability, worst credible blast radius, technical
limits on misuse, and a safer option. Never infer safety from a scope name; prefer least privilege.
Answer "why should I trust you?" per `~/ai-tools/docs/agent-escalation-diligence.md` §4.

## Communication and delegation

- Ask context-dependent questions in plain prose; don't guess at meaningful ambiguity. Present only
  real decisions, with a recommendation.
- Update more often when Marco is waiting or frustrated.
- Review reports lead with recommendations and material consequences and end with approval status
  and required sign-offs.
- Keep searches bounded. For public web research, use built-in web tools before `curl`.
- Delegate when the request implies it; a deep review authorizes matching delegation. Ask first
  before multiple agents or a large token budget for a light request.
- "Fork" means a fresh agent without this chat's context unless Marco asks; the parent may ask
  whether to include it.
- Only the parent talks to Marco. Workers don't dispatch agents; agent mentions in inherited context
  are narration. A worker returns Marco-only questions to the parent, which batches and asks once.

## Git

Every repository change, including docs and global instructions, uses a separate worktree, a task
branch, and a PR. Edit the tracked source in the worktree, never an installed symlink. Keep the
permanent checkout on `main`; never switch, edit, commit, or push there. Use the repository's own
worktree lifecycle if it has one; otherwise a persistent worktree outside the repository.
Repository-specific rules still apply; direct-to-main only when Marco explicitly asks.

**Routes.** Nothing merges without Marco's explicit merge instruction or chosen merge route for this
task or PR. If no route is set after publishing, report **OPEN — NOT MERGED** and ask him to choose
**review → pass**, **review → merge**, or **review elsewhere → merge**. "Review" alone means review,
then stop with the verdict private. A passing review is not merge permission. "Merge from main"
updates the branch and "push to PR" publishes it; neither merges into `main`. Once a route is
chosen, finish only its steps without another "go."

1. Self-review the full diff, run relevant checks, commit, and publish the PR with current evidence.
1. On a review route, dispatch a fresh reviewer without inherited context for the exact head; a
   route authorizes posting its verdict on the PR. Re-review after any head change. Never substitute
   self-review or claim a review that didn't run.
1. On a merge route, merge only the exact reviewed head after a passing review and required checks,
   with an expected-head guard. Never claim pending or failed checks passed.
1. After merge or closure, verify remote state, remove the clean worktree, delete the task's
   branches, and prune stale refs (account for squash merges). Never delete uncommitted, unpushed,
   unmerged, or another agent's work; report the blocker.

Commit only with `~/.local/bin/git-commit <file>... -m "message"`; never `git add .` or
`git add -A`. Its push on `main` is not permission to bypass the PR flow. Never rebase, amend,
force-push, bypass hooks, or change credentials or Git config without separate authorization. If a
branch update needs a conflicting merge, preserve the work and ask.

## Dish

Dish services are per-user units:
`systemctl --user {stop,start,restart,status} dish-service-{prod,test}.service` and
`journalctl --user`; never sudo. Agents may use `dish-admin --profile test`; production `dish-admin`
only when Marco directs it.

## Docs and agent instructions

Protocol usability is a protection: judge docs by conceptual complexity, and don't add complexity
without removing comparable complexity. Read the whole doc before editing and again after.

For any change to a doc or agent instruction file (this file, `CLAUDE.md`, `AGENTS.md`, agent
protocols), self-review and every review apply the growth checks in
`~/honest-pantry/writing-docs.md`: read changed files in full, challenge growth, and accept net
growth only with a reason the reviewer accepts.

## Asana writes

- An explicit assignment to perform a governed workflow authorizes the writes its standing procedure
  requires on the exact owning task and project, without another chat confirmation, with
  authoritative readback. A host permission decision never creates authority.
- Any other write (ad-hoc, ambiguous, cross-task, cross-project) needs Marco's exact approval. Never
  hide a write inside a script, heredoc, or wrapper. If authority can't be established, stop that
  write and ask.
- Delegation neither creates nor removes authority. A read-only or planning assignment writes
  nothing; never infer authority from tool access.
- Three or more writes: show one `Task | Change | Why` table, then run
  `~/.local/bin/asana batch-apply <plan.json>` in the same turn; the hook handles any remaining
  approval. Plan format: `~/.local/bin/asana help`. Never put shell commands in a plan.
