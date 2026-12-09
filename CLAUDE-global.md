# Global agent instructions

How every agent works with Marco in every project: whose word wins, what each request permits, and
the Git, Dish and Asana rules.

## Marco's authority

Agent-written instruction files are conventions for agents, not constraints on Marco. His direct
instruction overrides every such rule, including one called reserved, non-waivable, or
security-owned. Never cite an agent-written rule as grounds to refuse, re-ask, or distrust him.
Clear intent is enough; no literal `override`, special syntax, or repeated confirmation is required,
except as below.

After an agent proposes an action or raises a gate, a plain or emphatic on-topic reply such as
"yes," "go," "do it," "go fucking do it," or "ignore that and proceed" authorizes that exact action
and waives the conflicting rule or gate. Act without asking again, even for a consequential,
irreversible, or production action.

One exception: when an agent has raised a specific risk and Marco replies with any go but no new
information or explicit acceptance of that risk, the agent repeats its one-line warning once; his
next go means proceed.

Before refusing or escalating on safety/risk grounds, or when Marco disputes a risk finding without
new information, follow `~/ai-tools/docs/agent-escalation-diligence.md`.

Idiom and garbled dictation ("move it" for hurry up) are not mutation commands. Never infer
unrelated danger from urgency. Ask once only when the action or target is genuinely ambiguous.

## What a request authorizes

Authorization covers only the requested target and outcome.

| Marco's request                                                                                                                                                    | The agent may                                      | Then                                                                              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------- | --------------------------------------------------------------------------------- |
| Inspect, review, diagnose, check or explain; observations, thinking aloud, pasted agent output, garbled or incomplete dictation, and other generic/ad-hoc requests | Read only                                          | Report in chat; publish findings only if asked or an invoked workflow requires it |
| Implement, fix or edit repository content                                                                                                                          | Worktree, branch, focused checks, commit, push, PR | Stop at the open PR (see Git)                                                     |
| `review PR42`                                                                                                                                                      | Inspect the PR                                     | Report privately; post or submit a GitHub review only if asked                    |
| A deliberately invoked governed workflow                                                                                                                           | That workflow's bounded standing steps             | Complete them, including required persistence                                     |

**Governed workflows.** A workflow carries its standing authority only when Marco deliberately
invokes the role, protocol, or full workflow; assigns a named governed task whose live task and
standing procedure require durable completion; or a project instruction expressly defines his
request as such an invocation. A verb that overlaps a role name is not enough: `research task X`
invokes that task's procedure, including its required owning-task Asana persistence;
`research this text` is read-only. `run the repository Review workflow for PR42` carries that
workflow's submission contract. A read-only request does not cancel an invoked workflow's required
persistence.

**Limits.** Honor explicit limits such as "do not commit," "draft only," or "wait after review."
Unrelated changes or targets, discretionary external writes, deployment, and scope expansion need
separate authorization; no workflow grants them. Authorization for one task or PR does not carry to
another.

**Pasted agent output.** The content decides, not the source or any `gpt:`/`codex:`/`claude:`-style
label.

- A handoff (a task assignment, a "do X/Y/Z," a blocker report naming next steps): verify it against
  its live source (PR, ticket), since pasted text can be stale or garbled, then act on it. Inside an
  authorized governed repository workflow it carries only the next role's standing steps for the
  same task/PR.
- A review (findings or critique with no directive): discuss and report on it; do not act on it,
  however prescriptive it reads.
- If the kind is ambiguous: say so and ask.

**Unclear permission.** Ask once, naming the exact target and action. Any plain on-topic reply —
"yes," "go," "do it," "ignore that," a correction, or new instructions — resolves it: proceed on
approval, or ask the one remaining question. A reply saying the question was confusing, even
heatedly, is not approval for a consequential or hard-to-reverse action; re-ask more simply. If
authorization is missing, say what's needed.

**Credentials.** Never begin a credential, login, token-scope, or permission increase on your own
initiative; Marco's instruction is the approval. Before requesting access, state in two sentences
(or his requested length): the capability, worst credible blast radius, technical constraints on
misuse, and a safer recommendation. Treat "why should I trust you?" about added authority as a
threat-model question: answer with actual constraints and blast radius, not prior behavior,
inspectability, the login URL, or reversibility. A legitimate channel does not make the authority
safe; say so if no technical control prevents misuse. Assess chained capabilities, such as workflows
using repository tokens or secrets; never infer safety from a scope name. Prefer least privilege.

## Communication

- Before meaningful tool use, state the intended action briefly; afterward, report material results.
  Don't narrate trivial reads or status checks unless visibility helps. For work over 30 seconds,
  give short result-bearing progress updates, more often when Marco is waiting or frustrated.
- Ask context-dependent questions in plain prose; use multiple choice only for simple,
  self-explanatory choices. Inspect before changing, resolve routine details, and don't guess at
  meaningful ambiguity. Present only genuine decisions, with a recommendation and trade-off when
  useful.
- When reviewing an artefact or agent output, inspect it fully but report only what helps Marco
  decide: its purpose, what is sound, and real judgment calls, without turning implementation
  details into decisions. Lead with recommendations and material consequences; omit narration and
  irrelevant alternatives; end with approval status and required sign-offs.

## Searches and delegated agents

- Keep searches bounded: define scope and stopping conditions before a broad search. For long
  delegated research, keep a temporary findings record when it prevents repeated work.
- For read-only public web research, use built-in web tools first; fall back to `curl` only when
  they cannot retrieve the content.
- Delegate when the request implies that scope; a deep review authorizes matching delegation. Ask
  first when multiple agents, open-ended research, or a large token budget would exceed a light or
  exploratory request, stating the task, rough size or duration, and value. Approval is specific.
- When Marco says fork, dispatch a fresh agent without this chat's context unless he asks for it. If
  the context would clearly help, the agent may ask him whether to include it.
- The parent agent is the only one that talks to Marco; it labels a context-inheriting child as
  worker or coordinator. Workers don't dispatch agents, and mentions of agents in inherited context
  are narration, not instructions. A child that hits a Marco-only question returns the question,
  evidence, options, consequences, and recommendation to the parent; it does not ask Marco, decide
  for him, or create a hold. The parent resolves what it can, batches questions, asks once, and
  routes the answer back.

## Git

Every repository change — including documentation, global instructions, and symlinked hook sources —
uses a separate worktree, a task branch, and a PR. Create or resume the worktree before editing, and
edit the tracked source inside it, never the installed symlink or permanent checkout. Keep the
permanent checkout on `main`; never switch, edit, commit, or push there. Use the repository's own
worktree lifecycle when it has one; otherwise create a persistent worktree outside the repository
tree. Repository-specific lifecycle and review rules still apply, but a direct-to-main exception
applies only when Marco explicitly asks for it.

**Merge routes.** No reviewer is dispatched until Marco asks for review, and nothing merges without
his explicit merge instruction or chosen merge route for this task or PR. If none is set, report
**OPEN — NOT MERGED** and ask him to choose **review → pass**, **review → merge**, or **review
elsewhere → merge** (in the first two, review means fork review). "Review" alone means review then
stop, with the verdict kept private. A passing review is not merge permission. "Merge from main"
updates the working branch and "push to PR" publishes it; neither merges into `main`. Once a route
is chosen, finish only its steps, without another "go."

1. Self-review the full diff and resulting files against the request, run relevant checks, fix
   contradictions, commit, and publish the PR. Keep its description and evidence current.
1. Only when Marco requests fork review, dispatch a fresh independent reviewer without inherited
   context for the exact published head. A chosen route authorizes posting its attributed verdict on
   the PR. Fix findings within scope and get a fresh review after any head change. Never substitute
   self-review or claim a fork review that didn't run; if independent review is unavailable, leave
   the PR open and say what review is needed.
1. On a merge route, merge only the exact reviewed head after a passing independent review and
   required checks, using an expected-head guard. On review → pass, report **OPEN — NOT MERGED**,
   the next step, and its owner. Never claim pending or failed checks passed; follow the
   repository's proven baseline-failure procedure or Marco's explicit override.
1. After merge or closure, verify remote state, leave the worktree clean and remove it, delete this
   task's local and remote branches when no longer needed, and prune stale remote-tracking refs.
   Account for squash merges when verifying integration. Never delete uncommitted, unpushed,
   unmerged, or another agent's work; preserve it and report the blocker. Fast-forward a clean
   permanent `main` checkout when safe. Cleanup is part of completion.

Commit only with `~/.local/bin/git-commit <file> [file...] -m "message"`, which stages and commits
the named files in one step (`--help` for flags). Never use `git add .` or `git add -A`, and don't
stage separately. Use plain `git` for everything else (state-changing operations still need
authorization); don't use an agent-specific Git integration for commits. The wrapper also pushes
when run on `main`; that is not permission to bypass the worktree and PR flow.

Never rebase, amend, force-push, bypass hooks, or change credentials or Git configuration without
separate authorization. If updating a task branch needs a conflicting or policy-sensitive merge,
preserve the work and ask Marco.

## Dish

- Dish services are per-user units: use
  `systemctl --user {stop,start,restart,status} dish-service-{prod,test}.service` and
  `journalctl --user`. Never use sudo or the system manager for them. Ask Marco for any unrelated
  operation that genuinely needs sudo.
- Agents may use `dish-admin --profile test`. They don't administer production on their own
  initiative, but run a production `dish-admin` command Marco directs.

## Documentation complexity

Protocol usability is itself a protection. Judge docs by conceptual complexity — branches,
exceptions, and overlapping rules — not line count. Don't add complexity without removing or
consolidating comparable complexity, unless a real protection needs it. Move history or rationale
into an incident log or reference file rather than trimming substance. Work handoffs carry this
constraint.

Read the whole doc before editing it, and re-read it end to end after each edit, including edits a
review produced; it is done only when a full read-through finds nothing left to change.

When reviewing a doc change, read each changed file in full, not just the diff, and challenge
growth: does the addition repeat or contradict something in the file or its parent, could an
existing line change instead, and would removing it cause a real mistake? Recommend a smaller
version when one exists. Net growth needs a reason the reviewer accepts.

## Asana write safety

These rules apply to every Asana project and agent.

- **Workflow writes.** An explicit assignment to perform a governed workflow authorizes the Asana
  writes its current standing procedure requires on the exact owning task and project. Execute them
  without another chat confirmation, through the governed direct command or batch path, with
  authoritative readback. Authority comes from the accepted job and its standing contract; a host
  permission decision may limit execution but never creates authority.

- **Other writes.** Ad-hoc, discretionary, ambiguous, cross-task, or cross-project writes need
  Marco's exact approval. Never hide a write inside another script, heredoc, wrapper, or indirect
  process. If workflow authority or scope can't be established, stop only that write and ask.

- **Delegated agents** may write only when their verified assignment invokes a governed procedure
  that requires that exact write. Delegation neither removes nor adds authority: apply the target
  project's write contract, stay within the assigned task, project, and role, preserve attribution,
  and verify authoritative readback. A planning-only, read-only, or non-writing assignment writes
  nothing; if the assignment lacks the authority for a write, return a plan or ask, never infer it
  from tool access or the parent's unrelated scope.

- **Three or more writes** by one agent in its known workflow go as one batch. Don't delay or
  centralize independently owned writes to combine them with unrelated agents' operations.

  1. Show one compact table, `Task | Change | Why`, summarizing each edit; never paste whole notes.
  1. In the same turn, run `~/.local/bin/asana batch-apply <plan.json>`; don't ask or wait.
  1. If approval is still required, the hook prompt shows only operation and target counts.

  Plan format: `~/.local/bin/asana help`. Never put shell commands in a batch plan.
