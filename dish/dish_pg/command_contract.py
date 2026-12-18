"""Approved Stage A PostgreSQL command semantic contract.

This is executable metadata for the isolated target. It follows the command/surface architecture
and deliberately contains no transport-owned workflow rules.
"""
from __future__ import annotations

from copy import deepcopy
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Mapping

from dish_service.command_spec import (
    APPROVE_COMMAND,
    CREATE_COMMAND,
    INSPECT_COMMAND,
    PREPARE_COMMAND,
    PROPOSALS_COMMAND,
    APPLY_PROPOSAL_COMMAND,
    QUALIFY_FILE_TRANSPORT_COMMAND,
    SAFE_RECLAIM_COMMAND,
    READ_COMMAND,
    REJECT_COMMAND,
    RENEW_LEASE_COMMAND,
    SECTIONS_COMMAND,
    SECTION_TASKS_COMMAND,
    START_COMMAND,
    SUBMIT_COMMAND,
    ActionCommandSpec,
    ACTION_COMMANDS as CONNECTED_ACTION_COMMANDS,
    CLIENT_REQUEST_ID_SCHEMA,
    CLIENT_RUN_ID_SCHEMA,
    action_openapi_argument_schema,
    validate_action_request as validate_legacy_action_request,
)
from dish_tool.errors import DishRuleError
from dish_tool.identifiers import CANONICAL_DISH_UUID_SCHEMA, require_dish_uuid
from dish_tool.models import validate_independence_attestation

Profile = Literal["Q", "E", "L", "R", "P", "X"]
Principal = Literal["reader", "agent", "verification", "admin", "historical"]

SEARCH_COMMAND = "search"
CONTENT_SEARCH_COMMAND = "content-search"
QUERY_COMMAND = "query"
COOKED_COMMAND = "cooked"
ARCHIVE_COMMAND = "archive"
UNARCHIVE_COMMAND = "unarchive"
COOKED_UPDATES_COMMAND = "cooked-updates"
RECORD_COOK_LOG_COMMAND = "record-cook-log"
COOK_LOGS_COMMAND = "cook-logs"
RECORD_HUMAN_DECISION_COMMAND = "record-human-decision"
COOK_LOG_TEXT_MAX_LENGTH = 8000
SEARCH_QUERY_MAX_LENGTH = 160
SEARCH_PAGE_SIZE_DEFAULT = 50
SEARCH_PAGE_SIZE_MAX = 100
CONTENT_SEARCH_PAGE_SIZE_DEFAULT = 20
COOKED_UPDATES_PAGE_SIZE_DEFAULT = 50
COOKED_UPDATES_PAGE_SIZE_MAX = 100
_SEARCH_AGENT_VALUES = ("claude", "gpt", "codex")


@dataclass(frozen=True)
class CommandDefinition:
    name: str
    profile: Profile
    principal: Principal
    request_replay: bool
    task_required: bool
    operation_required: bool
    retained: bool = True
    action_exposed: bool = False
    description: str = ""
    workflow_action: str | None = None
    admin_exposed: bool = False


def _current_action(
    current: ActionCommandSpec,
    profile: Profile,
    *,
    task_required: bool,
    operation_required: bool,
    admin_exposed: bool = False,
) -> CommandDefinition:
    """Project current Action identity/replay policy into the PG target metadata."""

    return CommandDefinition(
        name=current.name,
        profile=profile,
        principal=current.principal,
        request_replay=current.request_id_required,
        task_required=task_required,
        operation_required=operation_required,
        action_exposed=True,
        workflow_action=current.workflow_action,
        admin_exposed=admin_exposed,
    )


COMMAND_DEFINITIONS = {
    row.name: row
    for row in (
        _current_action(CREATE_COMMAND, "L", task_required=False, operation_required=False),
        _current_action(SECTIONS_COMMAND, "Q", task_required=False, operation_required=False),
        _current_action(SECTION_TASKS_COMMAND, "Q", task_required=False, operation_required=False),
        CommandDefinition(
            SEARCH_COMMAND,
            "Q",
            "reader",
            False,
            False,
            False,
            action_exposed=True,
            description="Search current Dish titles; scope=all includes cooked and archived records.",
        ),
        CommandDefinition(
            CONTENT_SEARCH_COMMAND, "Q", "reader", False, False, False,
            action_exposed=True,
            description="Find nonarchived Dishes by current title or body text; matches are discovery leads.",
        ),
        CommandDefinition(
            QUERY_COMMAND, "Q", "reader", False, False, False, action_exposed=True,
            description="Query currently cooked Dishes through the cooked-updates contract.",
        ),
        CommandDefinition(
            COOKED_UPDATES_COMMAND, "Q", "reader", False, False, False,
            action_exposed=True,
            description=(
                "List currently cooked Dishes with qualifying cook transitions or cook-log "
                "evidence in a generation-fenced incremental window."
            ),
        ),
        CommandDefinition(
            COOK_LOGS_COMMAND, "Q", "reader", False, True, False,
            action_exposed=True,
            description="List immutable cook logs for one Dish.",
        ),
        CommandDefinition(
            RECORD_COOK_LOG_COMMAND, "L", "agent", True, True, False,
            action_exposed=True,
            description="Append an immutable cook log to one Dish.",
        ),
        _current_action(READ_COMMAND, "Q", task_required=True, operation_required=False),
        _current_action(PROPOSALS_COMMAND, "Q", task_required=False, operation_required=False),
        _current_action(APPLY_PROPOSAL_COMMAND, "L", task_required=True, operation_required=True),
        _current_action(SAFE_RECLAIM_COMMAND, "R", task_required=True, operation_required=True),
        CommandDefinition("queue", "Q", "admin", False, False, False),
        CommandDefinition("attention", "Q", "admin", False, False, False),
        CommandDefinition("holds", "Q", "admin", False, False, False),
        _current_action(
            INSPECT_COMMAND,
            "E",
            task_required=True,
            operation_required=True,
            admin_exposed=True,
        ),
        _current_action(START_COMMAND, "L", task_required=True, operation_required=False),
        _current_action(PREPARE_COMMAND, "L", task_required=True, operation_required=True),
        _current_action(APPROVE_COMMAND, "L", task_required=True, operation_required=True),
        _current_action(REJECT_COMMAND, "L", task_required=True, operation_required=True),
        CommandDefinition(
            "hold-reject",
            "L",
            "agent",
            True,
            True,
            True,
            action_exposed=False,
            workflow_action=None,
        ),
        _current_action(SUBMIT_COMMAND, "L", task_required=True, operation_required=True),
        _current_action(RENEW_LEASE_COMMAND, "L", task_required=True, operation_required=True),
        CommandDefinition("recover", "P", "admin", True, True, False),
        CommandDefinition("repair-destination", "P", "admin", True, True, False),
        CommandDefinition("discard", "R", "admin", True, True, True),
        CommandDefinition("abandon-operation", "R", "admin", True, True, True),
        CommandDefinition("reconcile-abandonment", "R", "admin", True, True, True),
        CommandDefinition(
            COOKED_COMMAND,
            "L",
            "agent",
            True,
            True,
            False,
            action_exposed=True,
            description="Mark one active resting Dish cooked through PostgreSQL authority.",
        ),
        CommandDefinition(
            ARCHIVE_COMMAND,
            "L",
            "agent",
            True,
            True,
            False,
            action_exposed=True,
            description=(
                "Archive one active Dish: closes its open workflow work and revokes prior runs; "
                "history preserved; reversible with unarchive."
            ),
            admin_exposed=True,
        ),
        CommandDefinition(
            UNARCHIVE_COMMAND,
            "L",
            "agent",
            True,
            True,
            False,
            action_exposed=True,
            description=(
                "Restore one archived Dish to its section; start a new client.run_id for further "
                "work on it."
            ),
            admin_exposed=True,
        ),
        CommandDefinition("reopen-planning", "L", "admin", True, True, False),
        CommandDefinition(
            "adopt-legacy-verification",
            "L",
            "admin",
            True,
            True,
            False,
            description=(
                "Adopt one explicitly selected eligible imported pending-Verification "
                "record into current live Verification authority without rewriting content."
            ),
        ),
        CommandDefinition("reopen", "R", "admin", True, True, True, workflow_action="reopen"),
        CommandDefinition("supply-evidence", "R", "admin", True, True, True, workflow_action="supply-evidence"),
        CommandDefinition(
            RECORD_HUMAN_DECISION_COMMAND,
            "R",
            "admin",
            True,
            True,
            True,
            action_exposed=False,
            description=(
                "Legacy/admin recovery for an already-open Human Review record. "
                "New connected-agent work never creates this state."
            ),
            workflow_action=RECORD_HUMAN_DECISION_COMMAND,
            admin_exposed=True,
        ),
        CommandDefinition("resolve-legacy-attention", "R", "admin", True, False, False),
        CommandDefinition("resolved", "R", "admin", True, True, True, workflow_action="resolved"),
        CommandDefinition("review-reject", "R", "admin", True, True, True),
        CommandDefinition("authorize-governed-change", "L", "admin", True, True, False),
        CommandDefinition("revise-section-registry", "L", "admin", True, False, False),
        CommandDefinition("recover-lease", "R", "admin", True, True, False),
        CommandDefinition("expire-lease", "L", "admin", True, True, False),
        CommandDefinition("migrate", "L", "admin", True, True, False),
        CommandDefinition("planning-intent-settlement", "L", "admin", True, True, False),
        CommandDefinition("backup-create", "X", "historical", False, False, False, retained=False),
        CommandDefinition("backup-restore", "X", "historical", False, False, False, retained=False),
    )
}

ACTION_COMMANDS = tuple(
    name for name, definition in COMMAND_DEFINITIONS.items() if definition.action_exposed
)
ADMIN_COMMANDS = tuple(
    name
    for name, definition in COMMAND_DEFINITIONS.items()
    if definition.principal in {"admin", "historical"} or definition.admin_exposed
)
RETAINED_COMMANDS = tuple(
    name for name, definition in COMMAND_DEFINITIONS.items() if definition.retained
)
RETIRED_COMMANDS = tuple(
    name for name, definition in COMMAND_DEFINITIONS.items() if not definition.retained
)

# Every previously connected command remains retained. The added commands are
# intentional PostgreSQL-native additions for no-Asana operation.
CONNECTED_COMMAND_DISPOSITIONS: dict[str, str] = {
    command: "retained" for command in ACTION_COMMANDS
}
POSTGRESQL_ACTION_ADDED_COMMANDS: tuple[str, ...] = (
    SEARCH_COMMAND,
    CONTENT_SEARCH_COMMAND,
    QUERY_COMMAND,
    COOKED_COMMAND,
    COOKED_UPDATES_COMMAND,
    COOK_LOGS_COMMAND,
    RECORD_COOK_LOG_COMMAND,
    ARCHIVE_COMMAND,
    UNARCHIVE_COMMAND,
)
POSTGRESQL_ACTION_RETIRED_COMMANDS: tuple[str, ...] = (RECORD_HUMAN_DECISION_COMMAND,)
# Connected on the legacy SQLite/Asana Action surface but not yet ported to the
# PostgreSQL command-execution stack: no PG workflow/transaction handler exists
# for these. Each entry here must also be a "source_only_commands" entry in
# docs/database-backend-stage-a-baseline.json, never a claimed "retain"/"add"
# treatment, so cutover-readiness evidence stays honest.
CONNECTED_ACTION_COMMANDS_NOT_YET_PORTED: tuple[str, ...] = (
    QUALIFY_FILE_TRANSPORT_COMMAND.name,
)
_PARITY_EXPECTED_CONNECTED_COMMANDS = tuple(
    command
    for command in CONNECTED_ACTION_COMMANDS
    if command not in CONNECTED_ACTION_COMMANDS_NOT_YET_PORTED
)
if set(ACTION_COMMANDS) != set(_PARITY_EXPECTED_CONNECTED_COMMANDS) | set(
    POSTGRESQL_ACTION_ADDED_COMMANDS
):
    raise ValueError("PostgreSQL connected-command inventory drifted")

# Agent Dish-lifecycle mutations share one {dish_id, agent} argument contract.
# No confirmation argument: confirmation is a private-admin transport concern.
_DISH_LIFECYCLE_COMMANDS = frozenset({COOKED_COMMAND, ARCHIVE_COMMAND, UNARCHIVE_COMMAND})


def _add_canonical_identity_alias(
    schema: Mapping[str, Any],
    *,
    legacy_field: str,
    canonical_field: str,
) -> dict[str, Any]:
    """Make a canonical UUID primary while retaining one exact local alias alternative."""

    result = deepcopy(dict(schema))
    properties = result.get("properties")
    required = result.get("required")
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise ValueError("identity alias adaptation requires an object schema")
    if legacy_field not in properties or legacy_field not in required:
        raise ValueError(f"schema does not require {legacy_field}")
    properties[canonical_field] = dict(CANONICAL_DISH_UUID_SCHEMA)
    result["required"] = [field for field in required if field != legacy_field]
    result["oneOf"] = [
        {"required": [canonical_field]},
        {"required": [legacy_field]},
    ]
    return result


def _search_argument_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["query", "agent"],
        "additionalProperties": False,
        "properties": {
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": SEARCH_QUERY_MAX_LENGTH,
                "description": (
                    "Case-insensitive literal substring matched against current canonical Dish "
                    "titles in the selected scope."
                ),
            },
            "scope": {
                "type": "string", "enum": ["active", "all"], "default": "active",
                "description": "Use all for duplicate checks across active, cooked, completed, and archived Dishes.",
            },
            "agent": {"type": "string", "enum": list(_SEARCH_AGENT_VALUES)},
            "cursor": {
                "type": "string",
                "description": (
                    "Opaque next_cursor returned by a prior search page. Omit for the first "
                    "page; a null next_cursor means the result set is exhausted."
                ),
            },
            "page_size": {
                "type": "integer",
                "minimum": 1,
                "maximum": SEARCH_PAGE_SIZE_MAX,
                "default": SEARCH_PAGE_SIZE_DEFAULT,
            },
        },
    }


def _cooked_updates_argument_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["since", "agent"],
        "additionalProperties": False,
        "properties": {
            "since": {
                "type": "string",
                "format": "date-time",
                "description": "Inclusive lower bound for the incremental cooked-update window.",
            },
            "agent": {"type": "string", "enum": list(_SEARCH_AGENT_VALUES)},
            "generation_id": {
                "type": "string",
                "format": "uuid",
                "description": (
                    "Prior successful cooked-updates watermark generation. Omit only for bootstrap."
                ),
            },
            "cursor": {
                "type": "string",
                "description": "Opaque next_cursor from the same fixed cooked-updates window.",
            },
            "page_size": {
                "type": "integer",
                "minimum": 1,
                "maximum": COOKED_UPDATES_PAGE_SIZE_MAX,
                "default": COOKED_UPDATES_PAGE_SIZE_DEFAULT,
            },
        },
    }


def _normalize_iso8601_utc(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DishRuleError(
            "INVALID_ARGUMENT",
            f"{field} must be an ISO-8601 timestamp",
            rule="argument_type_invalid",
            details={"field": field},
        )
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError as exc:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            f"{field} must be an ISO-8601 timestamp",
            rule="argument_value_invalid",
            details={"field": field},
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            f"{field} must include a timezone offset",
            rule="argument_value_invalid",
            details={"field": field},
        )
    return parsed.astimezone(timezone.utc).isoformat()


def normalize_postgres_cooked_updates_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise DishRuleError(
            "INVALID_ARGUMENT", "arguments must be an object", rule="argument_object_required"
        )
    allowed = {"since", "agent", "generation_id", "cursor", "page_size"}
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "cooked-updates arguments contain unsupported fields",
            rule="argument_field_forbidden",
            details={"fields": unknown},
        )
    agent = arguments.get("agent")
    if not isinstance(agent, str) or agent not in _SEARCH_AGENT_VALUES:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "agent must name a supported agent family",
            rule="argument_value_invalid",
            details={"field": "agent", "allowed": list(_SEARCH_AGENT_VALUES)},
        )
    since = _normalize_iso8601_utc(arguments.get("since"), field="since")
    generation_id = arguments.get("generation_id")
    if generation_id is not None:
        if not isinstance(generation_id, str):
            raise DishRuleError(
                "INVALID_ARGUMENT",
                "generation_id must be a UUID string",
                rule="argument_type_invalid",
                details={"field": "generation_id"},
            )
        try:
            generation_id = str(uuid.UUID(generation_id))
        except ValueError as exc:
            raise DishRuleError(
                "INVALID_ARGUMENT",
                "generation_id must be a UUID string",
                rule="argument_value_invalid",
                details={"field": "generation_id"},
            ) from exc
    cursor = arguments.get("cursor")
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "cursor must be a non-empty string when provided",
            rule="argument_type_invalid",
            details={"field": "cursor"},
        )
    page_size = arguments.get("page_size", COOKED_UPDATES_PAGE_SIZE_DEFAULT)
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not (
        1 <= page_size <= COOKED_UPDATES_PAGE_SIZE_MAX
    ):
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "page_size must be an integer from 1 to 100",
            rule="argument_range_invalid",
            details={"field": "page_size"},
        )
    return {
        "since": since,
        "agent": agent,
        "page_size": page_size,
        **({"generation_id": generation_id} if generation_id is not None else {}),
        **({"cursor": cursor} if cursor is not None else {}),
    }


def _validate_cooked_updates_action_request(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_arguments = request.get("arguments") if isinstance(request, Mapping) else None
    adapted = dict(request) if isinstance(request, Mapping) else request
    if isinstance(adapted, dict):
        adapted["arguments"] = {"agent": "gpt"}
    client, _ = validate_legacy_action_request(SECTIONS_COMMAND.name, adapted)
    return client, normalize_postgres_cooked_updates_arguments(raw_arguments)


def _cook_log_argument_schema(*, mutation: bool) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "dish_id": dict(CANONICAL_DISH_UUID_SCHEMA),
        "agent": {"type": "string", "enum": list(_SEARCH_AGENT_VALUES)},
    }
    required = ["dish_id", "agent"]
    if mutation:
        properties["text"] = {"type": "string", "minLength": 1, "maxLength": COOK_LOG_TEXT_MAX_LENGTH}
        required.append("text")
    else:
        properties["cursor"] = {"type": "string"}
        properties["page_size"] = {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}
    return {"type": "object", "required": required, "additionalProperties": False, "properties": properties}


def _human_decision_argument_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": [
            "submission_id",
            "requirement_id",
            "decision",
            "agent",
        ],
        "additionalProperties": False,
        "properties": {
            "submission_id": deepcopy(CANONICAL_DISH_UUID_SCHEMA),
            "requirement_id": deepcopy(CANONICAL_DISH_UUID_SCHEMA),
            "decision": {"type": "string", "minLength": 1, "maxLength": 8000},
            "rationale": {"type": "string", "minLength": 1, "maxLength": 8000},
            "expected_cycle_id": {
                **deepcopy(CANONICAL_DISH_UUID_SCHEMA),
                "description": "Required for a Verification Human Review; omit before construction.",
            },
            "expected_hold_identity": {"type": "string", "minLength": 1, "maxLength": 128},
            "agent": {"type": "string", "enum": list(_SEARCH_AGENT_VALUES)},
        },
    }


def postgres_action_argument_schema(command: str) -> dict[str, Any]:
    """Return the no-Asana PostgreSQL Action argument schema.

    Canonical Dish/section UUIDs are the primary external identities.  Exact legacy
    Asana GIDs remain schema-visible only as optional compatibility alternatives and
    resolve exclusively through PostgreSQL alias rows.
    """

    if command == SEARCH_COMMAND:
        return _search_argument_schema()
    if command == CONTENT_SEARCH_COMMAND:
        schema = _search_argument_schema()
        schema["properties"].pop("scope")
        schema["properties"]["query"]["description"] = "One literal case-insensitive term in current Dish title or body."
        schema["properties"]["page_size"]["default"] = CONTENT_SEARCH_PAGE_SIZE_DEFAULT
        schema["properties"]["past_cook_only"] = {"type": "boolean", "default": False}
        return schema
    if command in {QUERY_COMMAND, COOKED_UPDATES_COMMAND}:
        return _cooked_updates_argument_schema()
    if command in _DISH_LIFECYCLE_COMMANDS:
        return {
            "type": "object",
            "required": ["dish_id", "agent"],
            "additionalProperties": False,
            "properties": {
                "dish_id": deepcopy(POSTGRES_DISH_ID_SCHEMA),
                "agent": {"type": "string", "enum": list(_SEARCH_AGENT_VALUES)},
            },
        }
    if command == RECORD_COOK_LOG_COMMAND:
        return _cook_log_argument_schema(mutation=True)
    if command == COOK_LOGS_COMMAND:
        return _cook_log_argument_schema(mutation=False)
    if command == RECORD_HUMAN_DECISION_COMMAND:
        return _human_decision_argument_schema()
    base = action_openapi_argument_schema(command)
    if command == APPROVE_COMMAND.name:
        result = deepcopy(base)
        for variant in result.get("oneOf", ()):
            correction = variant.get("properties", {}).get("correction", {}).get("const")
            if correction != "small":
                continue
            variant["properties"]["governed_change_fields"] = {
                "type": "array",
                "items": {"type": "string", "enum": ["Exemptions", "Decisions"]},
                "uniqueItems": True,
                "description": (
                    "Use only when Marco accepts an already-reviewed fat-limit exception unchanged: "
                    "attest the appended Decision and matching nutrition-fat Exemptions update."
                ),
            }
        return result
    if command == PREPARE_COMMAND.name:
        result = deepcopy(base)
        result["properties"]["research_protocol_password"] = {
            "type": "string",
            "description": "Required for Research: supply the password from the current dish-research-protocol.md.",
        }
        attestation = result["properties"]["governed_change_fields"]
        attestation["items"]["enum"] = [
            "Dish candidate", "Purpose", "Role", "Priors", "Locks",
            "Exemptions", "Research emphasis", "Destination section", "Decisions",
        ]
        attestation["description"] = (
            "After Marco settles a material choice in chat, name Decisions plus every "
            "Planning field that exact choice intentionally changes. Existing Decisions "
            "and Researched by remain outside chat attestation."
        )
        return result
    if command == REJECT_COMMAND.name:
        variants = [
            deepcopy(variant)
            for variant in base.get("oneOf", ())
            if variant.get("properties", {}).get("route", {}).get("const") == "large"
        ]
        if len(variants) != 1:
            raise ValueError("PostgreSQL reject schema must contain exactly one Large variant")
        return {
            "oneOf": variants,
            **(
                {"discriminator": deepcopy(base["discriminator"])}
                if "discriminator" in base
                else {}
            ),
        }
    if command == "section-tasks":
        return _add_canonical_identity_alias(
            base,
            legacy_field="section_gid",
            canonical_field="section_id",
        )
    if command == "start":
        variants = base.get("oneOf")
        if not isinstance(variants, list):
            raise ValueError("start Action schema is not variant-based")
        adapted_variants = [
            _add_canonical_identity_alias(
                variant, legacy_field="task_gid", canonical_field="dish_id"
            )
            for variant in variants
        ]
        return {
            "oneOf": adapted_variants,
            **(
                {"discriminator": deepcopy(base["discriminator"])}
                if "discriminator" in base
                else {}
            ),
        }
    if command == "inspect":
        result = deepcopy(base)
        result["required"].append("independence_attestation")
        result["properties"]["independence_attestation"] = {
            "type": "string",
            "description": (
                "Repeat the exact independence attestation returned by the successful "
                "Verification start response."
            ),
        }
        return result
    return deepcopy(base)


def normalize_postgres_search_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize the one PostgreSQL Search argument contract for every transport."""

    if not isinstance(arguments, Mapping):
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "arguments must be an object",
            rule="argument_object_required",
        )
    allowed = {"query", "agent", "cursor", "page_size", "scope"}
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "search arguments contain unsupported fields",
            rule="argument_field_forbidden",
            details={"fields": unknown},
        )
    agent = arguments.get("agent")
    if not isinstance(agent, str) or agent not in _SEARCH_AGENT_VALUES:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "agent must name a supported agent family",
            rule="argument_value_invalid",
            details={"field": "agent", "allowed": list(_SEARCH_AGENT_VALUES)},
        )
    scope = arguments.get("scope", "active")
    if scope not in ("active", "all"):
        raise DishRuleError(
            "INVALID_ARGUMENT", "scope must be active or all", rule="argument_value_invalid",
            details={"field": "scope", "allowed": ["active", "all"]},
        )
    query = arguments.get("query")
    if not isinstance(query, str):
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "query must be a string",
            rule="argument_type_invalid",
            details={"field": "query"},
        )
    clean_query = query.strip()
    if not clean_query:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "query is required",
            rule="search_query_required",
            details={"field": "query"},
        )
    if len(clean_query) > SEARCH_QUERY_MAX_LENGTH:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "query is too long",
            rule="search_query_too_long",
            details={"field": "query", "maximum": SEARCH_QUERY_MAX_LENGTH},
        )
    cursor = arguments.get("cursor")
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "cursor must be a non-empty string when provided",
            rule="argument_type_invalid",
            details={"field": "cursor"},
        )
    page_size = arguments.get("page_size", SEARCH_PAGE_SIZE_DEFAULT)
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "page_size must be an integer",
            rule="argument_type_invalid",
            details={"field": "page_size"},
        )
    if not 1 <= page_size <= SEARCH_PAGE_SIZE_MAX:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "page_size is outside the supported range",
            rule="argument_range_invalid",
            details={"field": "page_size", "minimum": 1, "maximum": SEARCH_PAGE_SIZE_MAX},
        )
    return {
        "query": clean_query,
        "agent": agent,
        "page_size": page_size,
        "scope": scope,
        **({"cursor": cursor} if cursor is not None else {}),
    }


def normalize_postgres_content_search_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise DishRuleError("INVALID_ARGUMENT", "arguments must be an object", rule="argument_object_required")
    unknown = sorted(set(arguments) - {"query", "agent", "cursor", "page_size", "past_cook_only"})
    if unknown:
        raise DishRuleError("INVALID_ARGUMENT", "content-search arguments contain unsupported fields",
                            rule="argument_field_forbidden", details={"fields": unknown})
    if type(arguments.get("past_cook_only", False)) is not bool:
        raise DishRuleError("INVALID_ARGUMENT", "past_cook_only must be boolean",
                            rule="argument_type_invalid", details={"field": "past_cook_only"})
    normalized = normalize_postgres_search_arguments(
        {key: value for key, value in arguments.items() if key != "past_cook_only"}
    )
    normalized.pop("scope")
    if "page_size" not in arguments:
        normalized["page_size"] = CONTENT_SEARCH_PAGE_SIZE_DEFAULT
    normalized["past_cook_only"] = arguments.get("past_cook_only", False)
    return normalized


def _validate_search_action_request(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_arguments = request.get("arguments") if isinstance(request, Mapping) else None
    adapted = dict(request) if isinstance(request, Mapping) else request
    if isinstance(adapted, dict):
        # Reuse the settled Action client-envelope validator without making it
        # a second authority for Search's argument semantics.
        adapted["arguments"] = {"agent": "gpt"}
    client, _ = validate_legacy_action_request(SECTIONS_COMMAND.name, adapted)
    return client, normalize_postgres_search_arguments(raw_arguments)


def _validate_dish_lifecycle_action_request(
    command: str,
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_arguments = request.get("arguments") if isinstance(request, Mapping) else None
    adapted = dict(request) if isinstance(request, Mapping) else request
    if isinstance(adapted, dict):
        # Reuse the shared mutation envelope validator without adding these
        # commands to the legacy SQLite/Asana Action inventory.
        adapted["arguments"] = {"agent": "gpt", "title": f"{command} validation"}
    client, _ = validate_legacy_action_request(CREATE_COMMAND.name, adapted)
    if not isinstance(raw_arguments, Mapping):
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "arguments must be an object",
            rule="argument_object_required",
        )
    unknown = sorted(set(raw_arguments) - {"dish_id", "agent"})
    if unknown:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            f"{command} arguments contain unsupported fields",
            rule="argument_field_forbidden",
            details={"fields": unknown},
        )
    dish_id = require_dish_uuid(raw_arguments.get("dish_id"), field="dish_id")
    agent = raw_arguments.get("agent")
    if not isinstance(agent, str) or agent not in _SEARCH_AGENT_VALUES:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "agent must name a supported agent family",
            rule="argument_value_invalid",
            details={"field": "agent", "allowed": list(_SEARCH_AGENT_VALUES)},
        )
    return client, {"dish_id": dish_id, "agent": agent}


def _normalize_cook_log_arguments(arguments: Mapping[str, Any], *, mutation: bool) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise DishRuleError("INVALID_ARGUMENT", "arguments must be an object", rule="argument_object_required")
    allowed = {"dish_id", "agent", "text", "cursor", "page_size"}
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise DishRuleError("INVALID_ARGUMENT", "cook log arguments contain unsupported fields", rule="argument_field_forbidden", details={"fields": unknown})
    dish_id = require_dish_uuid(arguments.get("dish_id"), field="dish_id")
    agent = arguments.get("agent")
    if not isinstance(agent, str) or agent not in _SEARCH_AGENT_VALUES:
        raise DishRuleError("INVALID_ARGUMENT", "agent must name a supported agent family", rule="argument_value_invalid", details={"field": "agent"})
    if mutation:
        text = arguments.get("text")
        if not isinstance(text, str):
            raise DishRuleError("INVALID_ARGUMENT", "text must be a string", rule="argument_type_invalid", details={"field": "text"})
        if not text.strip():
            raise DishRuleError("INVALID_ARGUMENT", "text is required", rule="cook_log_text_required", details={"field": "text"})
        if len(text) > COOK_LOG_TEXT_MAX_LENGTH:
            raise DishRuleError("INVALID_ARGUMENT", "text is too long", rule="cook_log_text_too_long", details={"field": "text", "maximum": COOK_LOG_TEXT_MAX_LENGTH})
        return {"dish_id": dish_id, "agent": agent, "text": text}
    cursor = arguments.get("cursor")
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise DishRuleError("INVALID_ARGUMENT", "cursor must be a non-empty string", rule="argument_type_invalid", details={"field": "cursor"})
    page_size = arguments.get("page_size", 50)
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise DishRuleError("INVALID_ARGUMENT", "page_size must be an integer from 1 to 100", rule="argument_range_invalid", details={"field": "page_size"})
    return {"dish_id": dish_id, "agent": agent, "page_size": page_size, **({"cursor": cursor} if cursor is not None else {})}


def _validate_cook_log_action_request(command: str, request: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_arguments = request.get("arguments") if isinstance(request, Mapping) else None
    adapted = dict(request) if isinstance(request, Mapping) else request
    mutation = command == RECORD_COOK_LOG_COMMAND
    if isinstance(adapted, dict):
        adapted["arguments"] = ({"agent": "gpt", "title": "cook log"} if mutation else {"agent": "gpt"})
    client, _ = validate_legacy_action_request(CREATE_COMMAND.name if mutation else SECTIONS_COMMAND.name, adapted)
    return client, _normalize_cook_log_arguments(raw_arguments, mutation=mutation)


def _validate_human_decision_action_request(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_arguments = request.get("arguments") if isinstance(request, Mapping) else None
    adapted = dict(request) if isinstance(request, Mapping) else request
    if isinstance(adapted, dict):
        adapted["arguments"] = {"agent": "gpt", "title": "Human Review decision"}
    client, _ = validate_legacy_action_request(CREATE_COMMAND.name, adapted)
    if not isinstance(raw_arguments, Mapping):
        raise DishRuleError(
            "INVALID_ARGUMENT", "arguments must be an object", rule="argument_object_required"
        )
    schema = _human_decision_argument_schema()
    allowed = set(schema["properties"])
    unknown = sorted(set(raw_arguments) - allowed)
    if unknown:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "record-human-decision arguments contain unsupported fields",
            rule="argument_field_forbidden",
            details={"fields": unknown},
        )
    missing = [field for field in schema["required"] if field not in raw_arguments]
    if missing:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "record-human-decision is missing required fields",
            rule="argument_required",
            details={"fields": missing},
        )
    normalized = dict(raw_arguments)
    for field in ("submission_id", "requirement_id"):
        normalized[field] = require_dish_uuid(raw_arguments.get(field), field=field)
    cycle_id = raw_arguments.get("expected_cycle_id")
    if cycle_id is not None:
        normalized["expected_cycle_id"] = require_dish_uuid(
            cycle_id, field="expected_cycle_id"
        )
    for field in ("decision", "rationale", "expected_hold_identity"):
        value = raw_arguments.get(field)
        if value is None and field != "decision":
            continue
        if not isinstance(value, str) or not value.strip():
            raise DishRuleError(
                "INVALID_ARGUMENT",
                f"{field} must be a non-empty string",
                rule="argument_value_invalid",
                details={"field": field},
            )
        if len(value) > int(schema["properties"][field]["maxLength"]):
            raise DishRuleError(
                "INVALID_ARGUMENT",
                f"{field} is too long",
                rule="argument_range_invalid",
                details={"field": field},
            )
        normalized[field] = value.strip()
    agent = raw_arguments.get("agent")
    if agent not in _SEARCH_AGENT_VALUES:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "agent must name a supported agent family",
            rule="argument_value_invalid",
            details={"field": "agent", "allowed": list(_SEARCH_AGENT_VALUES)},
        )
    return client, normalized


def validate_postgres_action_request(
    command: str, request: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate PostgreSQL Action requests without requiring Asana identities.

    Existing shared command-specific validation remains the semantic oracle.  For the
    two legacy fields that differ at the PostgreSQL boundary, canonical UUIDs are
    validated locally then represented to the legacy validator by a harmless synthetic
    GID.  The returned arguments preserve the caller's canonical identity unchanged.
    """

    if command not in ACTION_COMMANDS:
        raise DishRuleError(
            "INVALID_ARGUMENT",
            "command is not retained by the PostgreSQL Action contract",
            rule="action_command_forbidden",
        )
    if command == SEARCH_COMMAND:
        return _validate_search_action_request(request)
    if command == CONTENT_SEARCH_COMMAND:
        client, _ = _validate_search_action_request(
            {**request, "arguments": {"query": "validation", "agent": "gpt"}}
            if isinstance(request, Mapping) else request
        )
        return client, normalize_postgres_content_search_arguments(request.get("arguments"))
    if command in {QUERY_COMMAND, COOKED_UPDATES_COMMAND}:
        return _validate_cooked_updates_action_request(request)
    if command in _DISH_LIFECYCLE_COMMANDS:
        return _validate_dish_lifecycle_action_request(command, request)
    if command in {RECORD_COOK_LOG_COMMAND, COOK_LOGS_COMMAND}:
        return _validate_cook_log_action_request(command, request)
    if command == RECORD_HUMAN_DECISION_COMMAND:
        return _validate_human_decision_action_request(request)
    if not isinstance(request, Mapping):
        return validate_legacy_action_request(command, request)
    raw_arguments = request.get("arguments")
    if not isinstance(raw_arguments, Mapping):
        return validate_legacy_action_request(command, request)
    arguments = dict(raw_arguments)
    adapted = dict(request)
    adapted_arguments = dict(arguments)

    if command == PREPARE_COMMAND.name and "research_protocol_password" in arguments:
        value = arguments["research_protocol_password"]
        if not isinstance(value, str):
            raise DishRuleError(
                "INVALID_ARGUMENT", "research_protocol_password must be a string",
                rule="argument_type_invalid",
                details={"field": "research_protocol_password"},
            )
        adapted_arguments.pop("research_protocol_password")
        adapted["arguments"] = adapted_arguments

    postgres_governed_change_fields: list[str] | None = None
    small_approve = command == APPROVE_COMMAND.name and arguments.get("correction") == "small"
    if (command == PREPARE_COMMAND.name or small_approve) and "governed_change_fields" in arguments:
        value = arguments["governed_change_fields"]
        if isinstance(value, list):
            for index, field in enumerate(value):
                if not isinstance(field, str):
                    raise DishRuleError(
                        "INVALID_ARGUMENT",
                        f"governed_change_fields[{index}] has the wrong type",
                        rule="argument_type_invalid",
                        details={"field": f"governed_change_fields[{index}]"},
                    )
            postgres_governed_change_fields = list(value)
            if small_approve:
                adapted_arguments.pop("governed_change_fields")
            else:
                adapted_arguments["governed_change_fields"] = ["Decisions"]
            adapted["arguments"] = adapted_arguments

    inspect_attestation: str | None = None
    if command == "inspect":
        value = arguments.get("independence_attestation")
        inspect_attestation = validate_independence_attestation(
            value if isinstance(value, str) else None
        )
        adapted_arguments.pop("independence_attestation", None)
        adapted["arguments"] = adapted_arguments

    identity_pair: tuple[str, str] | None = None
    if command == "section-tasks":
        identity_pair = ("section_id", "section_gid")
    elif command == "start":
        identity_pair = ("dish_id", "task_gid")

    if identity_pair is not None:
        canonical_field, legacy_field = identity_pair
        has_canonical = canonical_field in arguments
        has_legacy = legacy_field in arguments
        if has_canonical and has_legacy:
            raise DishRuleError(
                "INVALID_ARGUMENT",
                f"exactly one of {canonical_field} and {legacy_field} is allowed",
                rule="argument_identity_conflict",
                details={"fields": [canonical_field, legacy_field]},
            )
        if has_canonical:
            require_dish_uuid(arguments[canonical_field], field=canonical_field)
            adapted_arguments.pop(canonical_field, None)
            adapted_arguments[legacy_field] = "1"
            adapted["arguments"] = adapted_arguments

    client, validated_arguments = validate_legacy_action_request(command, adapted)
    if command == PREPARE_COMMAND.name and "research_protocol_password" in arguments:
        validated_arguments["research_protocol_password"] = arguments["research_protocol_password"]
    if identity_pair is not None and identity_pair[0] in arguments:
        canonical_field, legacy_field = identity_pair
        validated_arguments.pop(legacy_field, None)
        validated_arguments[canonical_field] = arguments[canonical_field]
    if inspect_attestation is not None:
        validated_arguments["independence_attestation"] = inspect_attestation
    if postgres_governed_change_fields is not None:
        if small_approve:
            schema = next(
                variant for variant in postgres_action_argument_schema(command)["oneOf"]
                if variant["properties"]["correction"].get("const") == "small"
            )
        else:
            schema = postgres_action_argument_schema(PREPARE_COMMAND.name)
        allowed = set(schema["properties"]["governed_change_fields"]["items"]["enum"])
        unsupported = sorted(set(postgres_governed_change_fields) - allowed)
        if unsupported:
            raise DishRuleError(
                "INVALID_ARGUMENT",
                "governed_change_fields contains an unsupported value",
                rule="argument_value_invalid",
                details={
                    "field": "governed_change_fields",
                    "unsupported": unsupported,
                    "allowed": sorted(allowed),
                },
            )
        validated_arguments["governed_change_fields"] = postgres_governed_change_fields
    return client, validated_arguments


def connected_argument_schema(command: str) -> dict[str, Any]:
    """Return the transport-neutral connected-agent argument schema.

    The PostgreSQL command contract is the transition authority for domain validation.
    Action/OpenAPI adapters may continue to call their legacy names while connected
    transports consume this neutral entry point.
    """

    return postgres_action_argument_schema(command)


def validate_connected_request(
    command: str, request: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate one connected-agent request independent of its transport."""

    return validate_postgres_action_request(command, request)


POSTGRES_CLIENT_RUN_ID_SCHEMA = deepcopy(CLIENT_RUN_ID_SCHEMA)
POSTGRES_CLIENT_REQUEST_ID_SCHEMA = deepcopy(CLIENT_REQUEST_ID_SCHEMA)
POSTGRES_DISH_ID_SCHEMA = dict(CANONICAL_DISH_UUID_SCHEMA)


def definition_for(command_name: str) -> CommandDefinition:
    try:
        return COMMAND_DEFINITIONS[command_name]
    except KeyError as exc:
        raise ValueError(f"unknown PostgreSQL command: {command_name}") from exc
