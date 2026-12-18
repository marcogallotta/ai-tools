"""JSON-only argparse surface for the agent-facing ``dish`` executable."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import sys
from typing import Sequence

from dish_tool.backend import AsanaBackend
from dish_tool.client_profiles import (
    add_profile_argument,
    argv_without_profile,
    profile_from_argv,
    resolve_client_profile,
)
from dish_tool.commands import DishApplication
from dish_tool.constants import DB_PATH
from dish_tool.database_initialization import initialize_database
from dish_tool.errors import DishRuleError
from dish_tool.identifiers import require_dish_uuid
from dish_tool.releases import configured_honest_path, resolve_release
from dish_service.client import DishServiceClient
from dish_service.command_spec import (
    ARGUMENT_SCHEMAS,
    APPROVE_COMMAND,
    APPLY_PROPOSAL_COMMAND,
    CREATE_COMMAND,
    INSPECT_COMMAND,
    PREPARE_COMMAND,
    PROPOSALS_COMMAND,
    READ_COMMAND,
    REJECT_COMMAND,
    SAFE_RECLAIM_COMMAND,
    SECTIONS_COMMAND,
    SECTION_TASKS_COMMAND,
    START_COMMAND,
    SUBMIT_COMMAND,
)
from dish_service.database_ownership import ServiceDatabaseOwnership, database_process_lock_path
from dish_service.process_lock import DatabaseProcessLock
from dish_tool.results import error_envelope, exit_status


LOG = logging.getLogger("dish.cli")


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise DishRuleError(
            "INVALID_ARGUMENT", message, rule="invalid_arguments"
        )


TOPIC_COMMANDS = ("planning", "research", "verification")
SEARCH_COMMAND = "search"
CONTENT_SEARCH_COMMAND = "content-search"
QUERY_COMMAND = "query"
COOKED_UPDATES_COMMAND = "cooked-updates"
COOKED_COMMAND = "cooked"
ARCHIVE_COMMAND = "archive"
UNARCHIVE_COMMAND = "unarchive"
RECORD_COOK_LOG_COMMAND = "record-cook-log"
COOK_LOGS_COMMAND = "cook-logs"
SEARCH_PAGE_SIZE_DEFAULT = 50


def _canonical_enum_choices(command, field: str) -> tuple[str, ...]:
    schema = ARGUMENT_SCHEMAS[command.name]["properties"][field]
    values = schema.get("enum")
    if values is None and isinstance(schema.get("items"), dict):
        values = schema["items"].get("enum")
    if values is None:
        raise KeyError(f"{command.name}.{field} has no canonical enum")
    return tuple(values)


_TOPIC_WALKTHROUGHS: dict[str, str] = {
    "planning": """\
dish planning -- stage walkthrough (not a governed operation; this command only prints this text)

Planning's only tool responsibility is the boundary check before handing the exact live
Planning task to Research:

  1. dish start TASK_GID --agent AGENT --kind planning
     Dish returns CONFIRMATION_REQUIRED and a durable intent challenge.
  2. Repeat start with a fresh request ID and either:
       --intent-challenge-id ID --intent-basis user_requested
     or:
       --intent-challenge-id ID --intent-basis agent_override --override-reason TEXT
  3. dish prepare SUBMISSION_ID --agent AGENT --model MODEL --file PATH

A passing `prepare` establishes deterministic structural conformance only -- it does not
authorize handoff by itself; Planning judgment still governs.

`allowed_actions` in every JSON response names the next legal command -- do not guess one.
Correct any agent-owned failure `prepare` reports and rerun it. On tool/protocol disagreement,
or any failed or uncertain tool result, stop, leave the task exactly as the tool left it, and
report; never repair it by hand. The protocol wins.

See `dish start --help` and `dish prepare --help` for the full argument reference.
""",
    "research": """\
dish research -- stage walkthrough (not a governed operation; this command only prints this text)

  1. dish start TASK_GID --agent AGENT --kind initial|change
  2. perform Research and self-review against the exact live task
  3. dish prepare SUBMISSION_ID --agent AGENT --model MODEL --file PATH

`--model` is caller-supplied, self-reported display metadata (e.g. `gpt-5.6-sol`). It is
labelled as self-reported in Researched by / Self-verified and is not authenticated runtime provenance.

A successful `prepare` writes and confirms the complete `pending-verification` task before any
Research Queue -> Verification Queue move -- the tool owns that move, not the agent.

Correct any agent-owned VALIDATION_FAILED finding and rerun `prepare`; do not treat a tool
failure as Evidence or Human Review. `allowed_actions` in the JSON response names the next
legal command.

A later material edit after signoff begins a new operation:
  dish start TASK_GID --agent AGENT --kind change --change-level small|large --change-reason TEXT

See `dish start --help` and `dish prepare --help` for the full argument reference.
""",
    "verification": """\
dish verification -- stage walkthrough (not a governed operation; this command only prints this text)

  1. dish start TASK_GID --agent AGENT --kind verification \\
       --independence-attestation TEXT
  2. dish inspect SUBMISSION_ID --agent AGENT \\
       --independence-attestation EXACT_START_ATTESTATION
  3. review the exact frozen live task for semantic and provenance conformance
  4. dish approve SUBMISSION_ID --agent AGENT --model MODEL --correction none|small \\
       --semantic-review-complete --provenance-complete \\
       --reviewed-identity CONTENT_IDENTITY --run-id RUN_ID
     -- or --
     dish reject SUBMISSION_ID --agent AGENT --reason TEXT --route large|human-review \\
       [--model MODEL]

`--reviewed-identity` is the `content_identity` returned by `read`/`start` for the exact task
you reviewed; `approve` and `reject` both require the verifier identity recorded by `start`.
`--model` is caller-supplied, self-reported display metadata (e.g. `gpt-5.6-sol`). It is
labelled as self-reported in Verified by (and Self-verified for a Large or small correction),
not authenticated runtime provenance. `reject --route large` requires it; `approve` always
requires it.

A successful `approve` returns `submit` as the next action -- run it in the same pass:
  5. dish submit SUBMISSION_ID

In service mode, keep the same `DISH_CLIENT_RUN_ID` for every command in this pass.
If supplied, `--run-id` must match it; the service uses the client envelope identity.

A Large correction stays `pending-verification` for a fresh independent verifier; the
correcting verifier must not sign its own Large correction. The decision command must repeat
the exact verifier run ID recorded by `start` -- an operation ID, cycle ID, or agent-family
label alone is not authority.

`allowed_actions` in the JSON response names the next legal command. Do not retry an uncertain
mutation; preserve the complete JSON result and escalate to Marco for recovery.

See `dish start --help`, `dish inspect --help`, `dish approve --help`,
`dish reject --help`, and `dish submit --help`
for the full argument reference.
""",
}


def build_parser() -> JsonArgumentParser:
    parser = JsonArgumentParser(
        prog="dish",
        description=(
            "Sole governed interface to protocol-managed Cooking tasks. Every "
            "protocol-managed task operation -- read, write, correction, signoff, and "
            "movement -- goes through this tool; the live Asana task is content authority, "
            "this tool never replaces protocol or agent judgment. Every governed command "
            "requires --agent claude|gpt|codex naming the agent family you are running as."
        ),
        epilog=(
            "For a stage workflow walkthrough (not a governed operation), run:\n"
            "  dish planning --help | dish research --help | dish verification --help"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_profile_argument(parser)
    subparsers = parser.add_subparsers(dest="command", required=True)

    for topic in TOPIC_COMMANDS:
        subparsers.add_parser(
            topic,
            help="stage walkthrough (not a governed operation)",
            description=_TOPIC_WALKTHROUGHS[topic],
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

    create = subparsers.add_parser(CREATE_COMMAND.name, help="open a new canonical Cooking task")
    create.add_argument("--agent", required=True, choices=_canonical_enum_choices(CREATE_COMMAND, "agent"))
    create.add_argument("--title", required=True)

    sections = subparsers.add_parser(
        SECTIONS_COMMAND.name, help="list Cooking project sections and gids"
    )
    sections.add_argument("--agent", required=True, choices=_canonical_enum_choices(SECTIONS_COMMAND, "agent"))

    section_tasks = subparsers.add_parser(
        SECTION_TASKS_COMMAND.name,
        help="list the tasks currently placed in a Cooking project section",
    )
    section_tasks.add_argument("section_gid")
    section_tasks.add_argument("--agent", required=True, choices=_canonical_enum_choices(SECTION_TASKS_COMMAND, "agent"))
    section_tasks.add_argument(
        "--cursor", default=None, help="opaque next_cursor from a prior section-tasks page"
    )
    section_tasks.add_argument(
        "--status", choices=("incomplete", "cooked"), default=argparse.SUPPRESS
    )

    search = subparsers.add_parser(
        SEARCH_COMMAND,
        help="search current Dish titles; --scope all includes cooked and archived records",
    )
    search.add_argument("query")
    search.add_argument(
        "--agent",
        required=True,
        choices=_canonical_enum_choices(SECTIONS_COMMAND, "agent"),
    )
    search.add_argument("--cursor", default=None, help="opaque next_cursor from a prior search page")
    search.add_argument("--page-size", type=int, default=SEARCH_PAGE_SIZE_DEFAULT)
    search.add_argument("--scope", choices=("active", "all"), default="active")

    content_search = subparsers.add_parser(
        CONTENT_SEARCH_COMMAND,
        help="find nonarchived Dishes by one literal term in current title or body",
    )
    content_search.add_argument("query")
    content_search.add_argument("--agent", required=True,
                                choices=_canonical_enum_choices(SECTIONS_COMMAND, "agent"))
    content_search.add_argument("--cursor", default=None)
    content_search.add_argument("--page-size", type=int, default=20)
    content_search.add_argument("--past-cook-only", action="store_true")

    cooked_updates = subparsers.add_parser(
        COOKED_UPDATES_COMMAND,
        aliases=[QUERY_COMMAND],
        help="list current cooked-history updates from a generation-fenced PostgreSQL window",
    )
    cooked_updates.add_argument("since")
    cooked_updates.add_argument(
        "--agent",
        required=True,
        choices=("claude", "gpt", "codex"),
    )
    cooked_updates.add_argument("--generation-id")
    cooked_updates.add_argument("--cursor", default=None)
    cooked_updates.add_argument("--page-size", type=int, default=50)

    record_cook_log = subparsers.add_parser(
        RECORD_COOK_LOG_COMMAND, help="append an immutable note to a Dish's cook log"
    )
    record_cook_log.add_argument("dish_id")
    record_cook_log.add_argument("--agent", required=True, choices=("claude", "gpt", "codex"))
    record_cook_log.add_argument("--text", required=True)
    record_cook_log.add_argument("--request-id")

    cook_logs = subparsers.add_parser(
        COOK_LOGS_COMMAND, help="list a Dish's immutable cook log"
    )
    cook_logs.add_argument("dish_id")
    cook_logs.add_argument("--agent", required=True, choices=("claude", "gpt", "codex"))
    cook_logs.add_argument("--cursor", default=None)
    cook_logs.add_argument("--page-size", type=int, default=50)

    read = subparsers.add_parser(
        READ_COMMAND.name, help="read the exact live task through the tool"
    )
    read.add_argument("task_gid")
    read.add_argument("--agent", required=True, choices=_canonical_enum_choices(READ_COMMAND, "agent"))

    cooked = subparsers.add_parser(
        COOKED_COMMAND,
        help="mark one active resting Dish cooked",
    )
    cooked.add_argument("dish_id")
    cooked.add_argument(
        "--agent", required=True, choices=_canonical_enum_choices(READ_COMMAND, "agent")
    )
    cooked.add_argument("--run-id")
    cooked.add_argument("--request-id")

    archive = subparsers.add_parser(
        ARCHIVE_COMMAND,
        help="archive one resting Dish while preserving its history",
        description="archive one resting Dish without deleting or rewriting its history",
    )
    archive.add_argument("dish_id")
    archive.add_argument(
        "--agent", required=True, choices=_canonical_enum_choices(READ_COMMAND, "agent")
    )
    archive.add_argument("--run-id")
    archive.add_argument("--request-id")
    archive.add_argument(
        "--yes", dest="confirmed", action="store_true",
        help="confirm archive without a separate confirmation round trip",
    )

    unarchive = subparsers.add_parser(
        UNARCHIVE_COMMAND,
        help="restore one archived Dish to its Section",
        description=(
            "restore one archived Dish to its Section; runs from before the archive stay "
            "revoked, so further work on it needs a new run"
        ),
    )
    unarchive.add_argument("dish_id")
    unarchive.add_argument(
        "--agent", required=True, choices=_canonical_enum_choices(READ_COMMAND, "agent")
    )
    unarchive.add_argument("--run-id")
    unarchive.add_argument("--request-id")

    inspect = subparsers.add_parser(
        INSPECT_COMMAND.name, help="inspect a prior tool operation's recorded state"
    )
    inspect.add_argument("submission_id")
    inspect.add_argument("--agent", required=True, choices=_canonical_enum_choices(INSPECT_COMMAND, "agent"))
    inspect.add_argument(
        "--independence-attestation",
        help="repeat the exact attestation returned by Verification start",
    )
    inspect.add_argument("--request-id")

    proposals = subparsers.add_parser(
        PROPOSALS_COMMAND.name,
        help="list Marco-approved semantic proposals ready for exact application",
    )
    proposals.add_argument("--agent", required=True, choices=_canonical_enum_choices(PROPOSALS_COMMAND, "agent"))

    apply_proposal = subparsers.add_parser(
        APPLY_PROPOSAL_COMMAND.name,
        help="claim and apply one exact Marco-approved proposal bundle",
    )
    apply_proposal.add_argument("proposal_id")
    apply_proposal.add_argument("--agent", required=True, choices=_canonical_enum_choices(APPLY_PROPOSAL_COMMAND, "agent"))
    apply_proposal.add_argument("--model", required=True)
    apply_proposal.add_argument("--run-id")
    apply_proposal.add_argument("--request-id")

    safe_reclaim = subparsers.add_parser(
        SAFE_RECLAIM_COMMAND.name,
        help="replace one mechanically clean inactive agent attempt with a linked successor",
    )
    safe_reclaim.add_argument("submission_id")
    safe_reclaim.add_argument("--lease-id", required=True)
    safe_reclaim.add_argument(
        "--agent", required=True, choices=_canonical_enum_choices(SAFE_RECLAIM_COMMAND, "agent")
    )
    safe_reclaim.add_argument("--request-id")

    start = subparsers.add_parser(
        START_COMMAND.name,
        help="open a Planning/Research/Verification/change operation on a task",
    )
    start.add_argument("task_gid")
    start.add_argument("--agent", required=True, choices=_canonical_enum_choices(START_COMMAND, "agent"))
    start.add_argument(
        "--kind",
        required=True,
        choices=_canonical_enum_choices(START_COMMAND, "kind"),
        help=(
            "planning=Planning boundary check; initial=first Research construction; "
            "change=a later material or non-material edit after signoff; "
            "verification=a fresh independent Verification pass"
        ),
    )
    start.add_argument(
        "--run-id",
        help="in service mode, must match DISH_CLIENT_RUN_ID",
    )
    start.add_argument("--independence-attestation")
    start.add_argument(
        "--change-level",
        choices=_canonical_enum_choices(START_COMMAND, "change_level"),
        help="required with --kind change: small preserves settled construction, large materially changes it",
    )
    start.add_argument("--change-reason")
    start.add_argument(
        "--prepared-operation-id",
        help="exact abandonment-created Planning/Research successor to claim",
    )
    start.add_argument(
        "--intent-challenge-id",
        help="durable challenge returned by the first Planning start call",
    )
    start.add_argument(
        "--intent-basis",
        choices=_canonical_enum_choices(START_COMMAND, "intent_basis"),
        help="explicit basis for a confirmed Planning start",
    )
    start.add_argument(
        "--override-reason",
        help="required non-blank reason when --intent-basis agent_override",
    )
    start.add_argument(
        "--target-operation-id",
        help="exact Verification operation returned by an abandonment action",
    )
    start.add_argument(
        "--target-cycle-id",
        help="exact Verification cycle returned by an abandonment action",
    )

    prepare = subparsers.add_parser(
        PREPARE_COMMAND.name,
        help="submit the completed candidate for this operation and advance its state",
        description=(
            "Submit the completed candidate for this operation and advance its state. "
            "SUBMISSION_ID is the operation identifier `start` returned -- it appears there "
            "as both `submission_id` and `data.operation_id`; the two are the same value. "
            "A Planning submission (--kind planning) needs only --agent, --model, and --file; "
            "every other option below applies to a Research or change submission. --model is "
            "caller-supplied, self-reported display metadata; Dish labels it as self-reported "
            "in Researched by / Self-verified and does not authenticate it as runtime provenance."
        ),
    )
    prepare.add_argument("submission_id")
    prepare.add_argument("--agent", required=True, choices=_canonical_enum_choices(PREPARE_COMMAND, "agent"))
    prepare.add_argument("--model", required=True)
    prepare.add_argument("--file", dest="file_path", required=True)
    prepare.add_argument(
        "--research-protocol-password", default=argparse.SUPPRESS,
        help="required for Research: password from the current dish-research-protocol.md",
    )
    prepare.add_argument(
        "--material-classification",
        choices=_canonical_enum_choices(PREPARE_COMMAND, "material_classification"),
        help=(
            "required only for a post-signoff change that alters the canonical body: "
            "classify that exact diff; Dish may force non-material to material when a "
            "protocol-defined material path changed"
        ),
    )
    prepare.add_argument(
        "--governed-change-field", dest="governed_change_fields", action="append", default=[],
        choices=_canonical_enum_choices(PREPARE_COMMAND, "governed_change_fields"),
        help=(
            "use only as explicit agent attestation for an append-only Human — Marco Decision; "
            "repeat only if the schema later exposes more attestation fields"
        ),
    )

    approve = subparsers.add_parser(
        APPROVE_COMMAND.name,
        help="sign or small-correct a Verification candidate",
        description=(
            "Sign or small-correct a Verification candidate. --model is caller-supplied, "
            "self-reported display metadata; Dish labels it as self-reported in Verified by "
            "(and, for a small correction, Self-verified)."
        ),
    )
    approve.add_argument("submission_id")
    approve.add_argument("--agent", required=True, choices=_canonical_enum_choices(APPROVE_COMMAND, "agent"))
    approve.add_argument("--model", required=True)
    approve.add_argument("--file", dest="file_path")
    approve.add_argument(
        "--correction",
        required=True,
        choices=_canonical_enum_choices(APPROVE_COMMAND, "correction"),
        help="none=sign as-is; small=fix-in-place execution-compliance correction, then sign in the same pass",
    )
    approve.add_argument("--reviewed-identity")
    approve.add_argument("--run-id")
    approve.add_argument("--semantic-review-complete", action="store_true")
    approve.add_argument("--provenance-complete", action="store_true")

    reject = subparsers.add_parser(
        REJECT_COMMAND.name,
        help="stop signoff: a Large correction, Evidence gap, or Human Review",
        description=(
            "Stop signoff: a Large correction, Evidence gap, or Human Review. --model is caller-supplied, "
            "self-reported display metadata; Dish labels it "
            "as self-reported in Self-verified."
        ),
    )
    reject.add_argument("submission_id")
    reject.add_argument("--agent", required=True, choices=_canonical_enum_choices(REJECT_COMMAND, "agent"))
    reject.add_argument("--model")
    reject.add_argument("--reason", required=True)
    reject.add_argument(
        "--route",
        choices=_canonical_enum_choices(REJECT_COMMAND, "route"),
        help=(
            "large=materially changes identity/quantities/route, needs a fresh independent verifier; "
            "human-review=only Marco can choose, authorize, classify, or accept a consequence"
        ),
    )
    reject.add_argument("--file", dest="file_path")
    reject.add_argument(
        "--resume-status", choices=("pending-verification", "pending-research"),
        help="pending-research only for a pre-construction Human Review hold during initial Research",
    )
    reject.add_argument(
        "--human-review-confirmed", action="store_true",
        help="confirm Human Review after considering whether the issue can be repaired within existing authority",
    )
    reject.add_argument(
        "--human-review-basis",
        help="for a confirmed Human Review escalation, explain what remaining choice or authority only Marco can supply",
    )
    reject.add_argument(
        "--repairs-considered",
        help="for a confirmed Human Review escalation, summarize plausible repairs considered and why they are inadequate",
    )
    reject.add_argument(
        "--governed-change-field", dest="governed_change_fields", action="append", default=[],
        help="for a Large correction, explicitly confirm one governed field whose candidate change is intentional; repeat as needed",
    )
    reject.add_argument("--run-id")

    submit = subparsers.add_parser(
        SUBMIT_COMMAND.name,
        help="move a signed task to its recorded destination (run after a successful approve)",
    )
    submit.add_argument("submission_id")
    return parser


def build_application(profile: str | None = None):
    mode = os.environ.get("DISH_MODE", "").strip().lower()
    client_profile = resolve_client_profile(profile, admin=False)
    service_url = client_profile.service_url
    if mode not in {"", "local", "service"}:
        raise DishRuleError("INVALID_ARGUMENT", "DISH_MODE must be local or service", rule="dish_mode_invalid")
    live_mode = os.environ.get("DISH_LIVE_MODE", "").strip().lower() in {"1", "true", "yes"}
    if not mode and live_mode:
        raise DishRuleError(
            "PROTOCOL_INCOMPATIBLE",
            "live mode requires the shared dish service",
            rule="shared_service_required",
        )
    if not mode:
        if service_url:
            mode = "service"
        else:
            raise DishRuleError(
                "INVALID_ARGUMENT",
                "DISH_MODE is required; use service for live operation or local only for controlled development",
                rule="dish_mode_required",
            )
    if mode == "service":
        if not service_url:
            raise DishRuleError("INVALID_ARGUMENT", "DISH_SERVICE_URL is required in service mode", rule="service_url_required")
        return DishServiceClient(
            service_url,
            token=client_profile.token,
            run_id=os.environ.get("DISH_CLIENT_RUN_ID", ""),
            connect_timeout=float(os.environ.get("DISH_SERVICE_CLIENT_CONNECT_TIMEOUT", "10")),
            response_timeout=float(os.environ.get("DISH_SERVICE_CLIENT_RESPONSE_TIMEOUT", "600")),
        )
    if live_mode:
        raise DishRuleError(
            "PROTOCOL_INCOMPATIBLE",
            "live mode requires the shared dish service",
            rule="shared_service_required",
        )
    lock = DatabaseProcessLock(
        database_process_lock_path(DB_PATH), role="local-cli"
    ).acquire()
    try:
        ServiceDatabaseOwnership(DB_PATH).assert_local_access_allowed()
        honest_root = configured_honest_path()
        conn = initialize_database(DB_PATH)
        app = DishApplication(
            conn,
            AsanaBackend(),
            release_loader=lambda role=None: resolve_release(
                honest_root, protocol_role=role
            ),
        )
        app._database_process_lock = lock
        return app
    except Exception:
        lock.release()
        raise


def _argument_context(argv: Sequence[str]) -> dict[str, str | None]:
    argv = argv_without_profile(argv)
    command = argv[0] if argv and not argv[0].startswith("-") else "unknown"
    agent = None
    if "--agent" in argv:
        index = argv.index("--agent")
        if index + 1 < len(argv):
            agent = argv[index + 1]
    task_gid = None
    submission_id = None
    if command in {"read", "start", RECORD_COOK_LOG_COMMAND, COOK_LOGS_COMMAND} and len(argv) > 1 and not argv[1].startswith("-"):
        task_gid = argv[1]
    if (
        command in {"inspect", "safe-reclaim", "prepare", "approve", "reject", "submit"}
        and len(argv) > 1
        and not argv[1].startswith("-")
    ):
        submission_id = argv[1]
    return {
        "command": command,
        "agent": agent,
        "task_gid": task_gid,
        "submission_id": submission_id,
    }


def _attach_exact_replay_command(
    result: dict[str, object], arguments: Sequence[str]
) -> None:
    data = result.get("data")
    if not isinstance(data, dict):
        return
    request_id = data.get("request_id")
    if (
        data.get("required_next_action") != "retry_exact_request"
        or not isinstance(request_id, str)
    ):
        return
    replay_arguments = list(arguments)
    for index, argument in enumerate(replay_arguments):
        if argument == "--request-id":
            if index + 1 < len(replay_arguments):
                replay_arguments[index + 1] = request_id
            else:
                replay_arguments.append(request_id)
            break
        if argument.startswith("--request-id="):
            replay_arguments[index] = f"--request-id={request_id}"
            break
    else:
        replay_arguments.extend(("--request-id", request_id))
    replay_argv = ["dish", *replay_arguments]
    run_id = data.get("run_id")
    data["replay_argv"] = replay_argv
    if isinstance(run_id, str):
        data["replay_environment"] = {"DISH_CLIENT_RUN_ID": run_id}
        data["replay_command"] = (
            f"DISH_CLIENT_RUN_ID={shlex.quote(run_id)} {shlex.join(replay_argv)}"
        )
    else:
        data["replay_command"] = shlex.join(replay_argv)


def _route_service_canonical_reference(
    command: str, arguments: dict[str, object], application: object
) -> None:
    """Route a canonical UUID without weakening legacy GID handling."""

    if not isinstance(application, DishServiceClient):
        return
    fields = {
        READ_COMMAND.name: ("task_gid", "dish_id"),
        START_COMMAND.name: ("task_gid", "dish_id"),
        SECTION_TASKS_COMMAND.name: ("section_gid", "section_id"),
    }.get(command)
    if fields is None:
        return
    legacy_field, canonical_field = fields
    reference = arguments.get(legacy_field)
    try:
        canonical_id = require_dish_uuid(reference, field=canonical_field)
    except DishRuleError:
        # The service remains the authority for legacy GID validation and
        # its exact error contract. Only an exact canonical UUID is rerouted.
        return
    arguments.pop(legacy_field, None)
    arguments[canonical_field] = canonical_id


def main(
    argv: Sequence[str] | None = None,
    *,
    application: DishApplication | None = None,
) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    command_arguments = argv_without_profile(arguments)

    if "-h" in arguments or "--help" in arguments:
        build_parser().parse_args(arguments)  # prints help and raises SystemExit(0)

    if len(command_arguments) == 1 and command_arguments[0] in TOPIC_COMMANDS:
        print(_TOPIC_WALKTHROUGHS[command_arguments[0]], end="")
        return 0

    context = _argument_context(arguments)
    owned_application = application is None
    try:
        requested_profile = profile_from_argv(arguments)
        app = application or (
            build_application(requested_profile)
            if requested_profile is not None
            else build_application()
        )
    except DishRuleError as exc:
        result = error_envelope(context["command"] or "unknown", exc)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return exit_status(result["code"])
    except Exception as unexpected:
        LOG.error(
            "dish_startup_failure command=%s error_type=%s",
            context["command"] or "unknown",
            type(unexpected).__name__,
            exc_info=(type(unexpected), unexpected, unexpected.__traceback__),
        )
        error = DishRuleError(
            "INTERNAL_ERROR",
            "dish failed during startup",
            rule="startup_failure",
            details={"error_type": type(unexpected).__name__},
        )
        result = error_envelope(context["command"] or "unknown", error)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return exit_status(result["code"])

    try:
        try:
            parsed = vars(build_parser().parse_args(arguments))
        except DishRuleError as exc:
            result = app.record_argument_failure(
                context["command"] or "unknown",
                exc,
                agent=context["agent"],
                task_gid=context["task_gid"],
                submission_id=context["submission_id"],
            )
        else:
            command = parsed.pop("command")
            parsed.pop("profile", None)
            if (
                command in {
                    "start", "approve", "reject", "apply-proposal", "cooked", "archive", "unarchive",
                }
                and isinstance(app, DishServiceClient)
            ):
                argument_run_id = parsed.pop("run_id", None)
                if argument_run_id is not None and argument_run_id != app.run_id:
                    raise DishRuleError(
                        "INVALID_ARGUMENT",
                        "--run-id must match the service client run identity",
                        rule="service_run_mismatch",
                    )
            if parsed.get("independence_attestation") is None:
                parsed.pop("independence_attestation", None)
            _route_service_canonical_reference(command, parsed, app)
            result = app.execute(command, **parsed)
    except DishRuleError as exc:
        result = error_envelope(
            context["command"] or "unknown",
            exc,
            task_gid=context["task_gid"],
            submission_id=context["submission_id"],
        )
    except Exception as exc:
        error = DishRuleError(
            "INTERNAL_ERROR",
            "dish command failed",
            rule="command_failure",
            details={"error_type": type(exc).__name__},
        )
        result = error_envelope(
            context["command"] or "unknown",
            error,
            task_gid=context["task_gid"],
            submission_id=context["submission_id"],
        )
    _attach_exact_replay_command(result, arguments)
    try:
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return exit_status(result["code"])
    finally:
        if owned_application:
            backend = getattr(app, "backend", None)
            close = getattr(backend, "close", None)
            if callable(close):
                close()
            conn = getattr(app, "conn", None)
            if conn is not None:
                conn.close()
            process_lock = getattr(app, "_database_process_lock", None)
            if process_lock is not None:
                process_lock.release()
