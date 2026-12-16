"""Stage 4 command/read port over PostgreSQL authority.

The port is transport-neutral and never commits. Callers own the transaction.
Every replay-bound command admits an immutable request before execution, and
all workflow legality is delegated to the shared planner/current policy.
"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models
from . import stage3_models as wf
from . import stage5_models as projection
from .command_contract import ACTION_COMMANDS, definition_for
from .command_effects import effect_spec_for
from .command_effect_runtime import (
    ProjectionAuthority,
    assert_committed_command_effects,
    external_projection_required,
    record_projection_intent,
)
from .legacy_attention import RESOLUTION_EVENT, unresolved_legacy_attention
from .document_authority import (
    CanonicalDocumentError,
    destination_gid,
    destination_section_id,
    parse_canonical_document,
    prepared_change_document,
    prepared_document,
    ready_document,
    render_parts,
    resumed_document,
)
from .planner import (
    CanonicalCommandIntent,
    plan_command,
)
from .read_model import PostgresReadModel, ReadModelError
from .repositories import (
    AuthorityRepository,
    CatalogRepository,
    CoreAuthorityError,
    DishRepository,
    REGISTRY_ROLE_CORRECTION_KIND,
    REGISTRY_ROLE_CORRECTION_SOURCE_RELEASE,
    RegistryRepository,
    ScalarDishMutation,
    ScalarMutationSource,
    registry_source_import_run,
)
from .transition import ProjectionService, TransitionAuthorityError
from .stage_context import current_research_password, StageContextUnavailable
from dish_tool.constants import NO_EVIDENCE_HOLD_MESSAGE
from dish_tool.content_versions import CONTENT_IDENTITY_SCHEME, content_identity
from dish_tool.governed_diff import (
    GOVERNED_FIELDS,
    agent_attested_decision_appends,
    canonical_diff,
    governed_changes,
    governed_changes_requiring_authorization,
    require_small_scope,
    validate_semantic_proposal,
)
from dish_tool.migrations import migrate_task_document
from dish_tool.errors import DishRuleError
from dish_tool.task_document import (
    DESTINATION_RE,
    NATIVE_DESTINATION_RE,
    DocumentParseError,
    document_shape,
    finding_payload,
    parse_canonical_planning_notes,
    parse_planning_brief,
    render_planning_brief_notes,
    TaskState,
    validate_planning_brief,
)
from dish_tool.workflow_policy import RestingTaskSnapshot, required_resting_start_kind
from .workflow import (
    UNARCHIVE_FRESH_RUN_GUIDANCE,
    ContentionLost,
    ExecutionSpec,
    RequestSpec,
    StoredOutcome,
    VALIDATION_FAILURE_REQUEST_KIND,
    WorkflowAuthorityError,
    WorkflowAuthorityService,
)
from .command_port_common import (
    SAFE_RECLAIM_REASON_PREFIX as _SAFE_RECLAIM_REASON_PREFIX,
    SEMANTIC_PROPOSAL_PREFIX as _SEMANTIC_PROPOSAL_PREFIX,
    CommandCall,
    CommandPortError,
    CommandResult,
    CommandRuleError,
    json_safe as _json_safe,
    task_reference_from_dish as _task_reference_from_dish,
)
from .command_port_reads import PostgresCommandReadMixin


_RESULT_ENVELOPE_KEY = "_postgres_result_envelope"


class _SubmittedCandidateError(CanonicalDocumentError):
    """Validation of caller content, distinct from stored or generated content."""


def _validate_submitted_candidate(validator, *args, **kwargs):
    try:
        return validator(*args, **kwargs)
    except CanonicalDocumentError as exc:
        raise _SubmittedCandidateError(str(exc), errors=list(exc.errors)) from exc


class PostgresCommandPort(PostgresCommandReadMixin):
    """Complete retained command surface in one caller-owned transaction."""

    def __init__(
        self,
        session: Session,
        *,
        cursor_secret: bytes,
        uuid_factory: Callable[[], uuid.UUID] = uuid.uuid4,
        projection_recorder: ProjectionAuthority | None = None,
        projection_origin: str = "live",
        lease_duration: timedelta = timedelta(minutes=15),
        honest_root: Path | None = None,
    ) -> None:
        self.session = session
        self.honest_root = honest_root
        self.uuid_factory = uuid_factory
        self.reads = PostgresReadModel(session, cursor_secret=cursor_secret)
        self.workflow = WorkflowAuthorityService(session, uuid_factory=uuid_factory)
        if projection_origin not in {"live", "shadow"}:
            raise ValueError("projection_origin must be 'live' or 'shadow'")
        self.projection_origin = projection_origin
        self.projection_recorder: ProjectionAuthority = projection_recorder or ProjectionService(
            session, uuid_factory=uuid_factory
        )
        self.lease_duration = lease_duration
        self.dishes = DishRepository(session, uuid_factory=uuid_factory)
        self._pending_scalar_mutations: dict[uuid.UUID, ScalarDishMutation] = {}

    def record_validation_failure(
        self,
        call: CommandCall,
        *,
        result_payload: Mapping[str, Any],
        invocation_surface: str,
    ) -> tuple[dict[str, Any], bool]:
        """Record a pre-execution rule failure through canonical replay authority."""

        if call.request_id is None:
            raise CommandRuleError(
                "REQUEST_ID_REQUIRED",
                "validation failure requires request_id",
                http_status=400,
            )
        existing_request = self.session.get(wf.ServiceRequest, call.request_id)
        if existing_request is None:
            generation = self.session.scalar(
                select(models.AuthorityGeneration).where(
                    models.AuthorityGeneration.status == "active"
                )
            )
            if generation is None:
                raise WorkflowAuthorityError("no active authority generation")
            try:
                binding = RegistryRepository(self.session).active_release_contract(
                    generation.generation_id
                ).honest_binding
            except CoreAuthorityError as exc:
                raise WorkflowAuthorityError(str(exc)) from exc
            generation_id = generation.generation_id
            protocol_release = binding.protocol_release
            dish_release = generation.dish_release
        else:
            generation_id = existing_request.generation_id
            protocol_release = existing_request.protocol_release
            dish_release = existing_request.dish_release
        validation_error = {
            "code": result_payload["code"],
            "retryable": result_payload["retryable"],
            "message": result_payload["data"]["message"],
            "errors": [dict(item) for item in result_payload["errors"]],
        }
        admission = self.workflow.record_validation_failure(
            spec=RequestSpec(
                request_id=call.request_id,
                generation_id=generation_id,
                run_id=call.run_id,
                owner_id=call.owner_id,
                principal_class=call.principal_class,
                command_name=call.command_name,
                canonical_payload={
                    "request_kind": VALIDATION_FAILURE_REQUEST_KIND,
                    "command": call.command_name,
                    "arguments": dict(call.arguments),
                    "owner_id": call.owner_id,
                    "run_id": str(call.run_id),
                    "validation_error": validation_error,
                },
                protocol_release=protocol_release,
                dish_release=dish_release,
                admitted_at=call.now,
            ),
            outcome=StoredOutcome(
                outcome_id=self.uuid_factory(),
                outcome_class="rule_error",
                result_code=validation_error["code"],
                http_status=400,
                result_payload=dict(result_payload),
                immutable_success=False,
                recorded_at=call.now,
            ),
            audit_event_id=self.uuid_factory(),
            audit_event_type=f"{call.command_name}_validation_rejected",
            actor=f"{call.owner_id}:{call.run_id}",
            audit_payload={
                "code": validation_error["code"],
                "data": dict(result_payload["data"]),
                "errors": validation_error["errors"],
            },
            obligation_id=self.uuid_factory(),
            invocation_metadata={
                "surface": invocation_surface,
                "protocol_release": protocol_release,
            },
        )
        if admission.outcome is None:
            raise WorkflowAuthorityError(
                "validation request has no authoritative outcome"
            )
        return copy.deepcopy(admission.outcome.result_payload), admission.replayed

    def execute(self, call: CommandCall) -> CommandResult:
        definition = definition_for(call.command_name)
        if not definition.retained:
            return CommandResult(
                False,
                call.command_name,
                "COMMAND_RETIRED",
                410,
                {"retained": False},
            )
        if definition.profile == "Q":
            try:
                return self._execute_read(call)
            except CommandRuleError as exc:
                return CommandResult(
                    False,
                    call.command_name,
                    exc.code,
                    exc.http_status,
                    dict(exc.data),
                )
        if call.request_id is None:
            raise CommandRuleError(
                "REQUEST_ID_REQUIRED", "mutation requires request_id", http_status=400
            )

        payload = {
            "command": call.command_name,
            "arguments": dict(call.arguments),
            "owner_id": call.owner_id,
            "run_id": str(call.run_id),
        }
        existing_request = self.session.get(wf.ServiceRequest, call.request_id)
        if existing_request is None:
            generation = self.reads.active_generation()
            binding = self._binding_for(generation)
            generation_id = generation.generation_id
            dish_release = generation.dish_release
            protocol_release = call.protocol_release
        else:
            generation = None
            binding = None
            generation_id = existing_request.generation_id
            dish_release = existing_request.dish_release
            protocol_release = existing_request.protocol_release
        admission = self.workflow.admit_request(
            RequestSpec(
                request_id=call.request_id,
                generation_id=generation_id,
                run_id=call.run_id,
                owner_id=call.owner_id,
                principal_class=call.principal_class,
                command_name=call.command_name,
                canonical_payload=payload,
                protocol_release=protocol_release,
                dish_release=dish_release,
                admitted_at=call.now,
            )
        )
        if admission.outcome is not None:
            outcome = admission.outcome
            return self._command_result(
                outcome.outcome_class == "success",
                call.command_name,
                outcome.result_code,
                outcome.http_status,
                dict(outcome.result_payload),
                retryable=False,
                request_replayed=True,
            )
        if admission.replayed:
            return CommandResult(
                False,
                call.command_name,
                "REQUEST_PENDING",
                409,
                {"request_id": str(call.request_id)},
                retryable=False,
                request_replayed=True,
            )

        if generation is None or binding is None:
            raise WorkflowAuthorityError(
                "new request admission did not retain active generation authority"
            )

        task: models.DishTask | None = None
        operation: wf.WorkflowOperation | None = None
        archive_prelocked_operation_id: uuid.UUID | None = None
        execution: wf.CommandExecution | None = None
        execution_id: uuid.UUID | None = None
        self._pending_scalar_mutations.clear()
        try:
            if call.command_name == "archive":
                self.workflow.repo.lock_service_runs_for_archive()
            task, operation = self._resolve_targets(call)
            if (
                call.command_name == "start"
                and call.arguments.get("kind") == "planning"
                and not call.arguments.get("intent_challenge_id")
                and not call.arguments.get("prepared_operation_id")
            ):
                if task is None:
                    raise CommandRuleError("TASK_REQUIRED", "planning start requires a task")
                state, _membership, _catalog_version_id = self.workflow.repo.lock_task_currentness(
                    generation_id=generation.generation_id,
                    task_id=task.task_id,
                )
                self._assert_task_not_archived(state)
                self._assert_planning_task_reopened(state)
                self._validate_planning_intent_basis(call, initial=True)
                self._validate_planning_agent(
                    generation_id=generation.generation_id, call=call
                )
                challenge = self.workflow.issue_planning_challenge(
                    challenge_id=self.uuid_factory(),
                    issuing_request_id=call.request_id,
                    task_id=task.task_id,
                    issued_at=call.now,
                )
                data = {
                    "request_id": str(call.request_id),
                    "intent_challenge_id": str(challenge.challenge_id),
                    "required_intent_basis": ["user_requested", "agent_override"],
                }
                data, envelope = self._continuation_envelope(
                    call=call,
                    task=task,
                    operation=None,
                    data=data,
                )
                self._store_outcome(
                    call=call,
                    execution_id=None,
                    task_id=task.task_id,
                    operation_id=None,
                    ok=False,
                    code="CONFIRMATION_REQUIRED",
                    http_status=409,
                    data=self._stored_result_data(data, envelope),
                    audit_event_type="planning_intent_challenge_issued",
                )
                return self._command_result(
                    False,
                    call.command_name,
                    "CONFIRMATION_REQUIRED",
                    409,
                    data,
                    envelope=envelope,
                )

            execution_id = self.uuid_factory()
            execution = self.workflow.begin_execution(
                ExecutionSpec(
                    execution_id=execution_id,
                    request_id=call.request_id,
                    generation_id=generation.generation_id,
                    task_id=task.task_id if task else None,
                    operation_id=operation.operation_id if operation else None,
                    command_name=call.command_name,
                    transaction_profile=definition.profile,
                    canonical_intent=payload,
                    pinned_inputs={"now": call.now.isoformat()},
                    contract_binding_id=binding.binding_id,
                    admitted_at=call.now,
                )
            )
            self.workflow.repo.claim_execution(
                execution_id=execution_id,
                claimant=f"{call.owner_id}:{call.run_id}",
                claim_token=self.uuid_factory(),
                now=call.now,
                ttl=timedelta(minutes=2),
            )
            if call.command_name == "archive" and task is not None:
                prelock_stmt = select(wf.WorkflowOperation).where(
                    wf.WorkflowOperation.generation_id == generation.generation_id,
                    wf.WorkflowOperation.task_id == task.task_id,
                    wf.WorkflowOperation.lifecycle == "open",
                )
                if self.session.get_bind().dialect.name == "postgresql":
                    prelock_stmt = prelock_stmt.with_for_update().execution_options(populate_existing=True)
                prelocked = self.session.scalar(prelock_stmt)
                archive_prelocked_operation_id = prelocked.operation_id if prelocked is not None else None
            if operation is not None and call.command_name in {
                "start",
                "inspect",
                "approve",
                "reject",
                "supply-evidence",
                "prepare",
                "discard",
                "hold-reject",
                "safe-reclaim",
                "apply-proposal",
                "review-reject",
            }:
                operation = self._lock_operation_transition(operation.operation_id)
            if task is not None:
                self.workflow.repo.capture_task_fence(
                    execution_id=execution_id,
                    generation_id=generation.generation_id,
                    task_id=task.task_id,
                    at=call.now,
                )
                if call.command_name == "archive":
                    current_open_id = self.session.scalar(
                        select(wf.WorkflowOperation.operation_id).where(
                            wf.WorkflowOperation.generation_id == generation.generation_id,
                            wf.WorkflowOperation.task_id == task.task_id,
                            wf.WorkflowOperation.lifecycle == "open",
                        )
                    )
                    if current_open_id != archive_prelocked_operation_id:
                        raise ContentionLost("task open-operation authority changed during archive prelock")
            if operation is not None:
                self.workflow.repo.capture_operation_fence(
                    execution_id=execution_id,
                    operation_id=operation.operation_id,
                    at=call.now,
                )

            snapshot = self._planner_snapshot(generation.generation_id, task, operation)
            plan = plan_command(
                snapshot=snapshot,
                intent=CanonicalCommandIntent(
                    command_name=call.command_name,
                    arguments={**dict(call.arguments), "request_id": str(call.request_id)},
                    principal_class=call.principal_class,
                    owner_id=call.owner_id,
                    run_id=str(call.run_id),
                ),
                pinned_now=call.now,
            )
            if not plan.legal:
                data = {"guidance": dict(plan.recovery_guidance)}
                self._store_outcome(
                    call=call,
                    execution_id=execution_id,
                    task_id=task.task_id if task else None,
                    operation_id=operation.operation_id if operation else None,
                    ok=False,
                    code=plan.result_code,
                    http_status=409,
                    data=data,
                    audit_event_type=plan.audit_event_type,
                )
                return CommandResult(
                    False, call.command_name, plan.result_code, 409, data
                )

            with self.session.begin_nested():
                data = self._apply(
                    call=call,
                    generation=generation,
                    binding=binding,
                    execution=execution,
                    task=task,
                    operation=operation,
                )
                preconstruction_hold = bool(data.pop("_preconstruction_hold", False))
                self._finalize_scalar_mutations()
                self.session.flush()
                assert_committed_command_effects(
                    self.session,
                    command_name=call.command_name,
                    arguments=call.arguments,
                    now=call.now,
                    execution=execution,
                    task=task,
                    operation=operation,
                    expected=effect_spec_for(
                        call.command_name,
                        call.arguments,
                        verification_hold=bool(data.get("verification_hold")),
                        preconstruction_hold=preconstruction_hold,
                        semantic_proposal_queued=bool(
                            data.get("semantic_proposal_queued")
                        ),
                        non_material_checkin=(
                            call.command_name == "prepare"
                            and data.get("handoff") == "checked-in"
                        ),
                        planning_handoff=(
                            call.command_name == "prepare"
                            and data.get("handoff") == "planning-to-research"
                        ),
                        placement_changed=bool(
                            data.pop("_placement_changed", False)
                        ),
                    ),
                    result_data=data,
                    projection_origin=self.projection_origin,
                )
        except CanonicalDocumentError as exc:
            rule_error = CommandRuleError(
                "VALIDATION_FAILED",
                str(exc),
                http_status=400,
                data={"errors": list(exc.errors)},
            )
            return self._record_rule_failure(
                call, rule_error, execution_id, task, operation,
                candidate_rejected=isinstance(exc, _SubmittedCandidateError),
            )
        except CommandRuleError as exc:
            return self._record_rule_failure(
                call, exc, execution_id, task, operation
            )
        except ContentionLost as exc:
            return self._record_rule_failure(
                call,
                CommandRuleError("AUTHORITY_CONTENTION", str(exc)),
                execution_id,
                task,
                operation,
            )
        except (WorkflowAuthorityError, CoreAuthorityError, TransitionAuthorityError) as exc:
            return self._record_rule_failure(
                call,
                CommandRuleError("AUTHORITY_MISMATCH", str(exc)),
                execution_id,
                task,
                operation,
            )

        assert execution is not None and execution_id is not None
        data = {"request_id": str(call.request_id), **data}
        data, envelope = self._continuation_envelope(
            call=call,
            task=task,
            operation=operation,
            data=data,
        )
        self._store_outcome(
            call=call,
            execution_id=execution_id,
            task_id=execution.task_id,
            operation_id=execution.operation_id,
            ok=True,
            code="OK",
            http_status=200,
            data=self._stored_result_data(data, envelope),
            audit_event_type=f"{call.command_name}_committed",
        )
        return self._command_result(
            True, call.command_name, "OK", 200, data, envelope=envelope
        )

    @staticmethod
    def _stored_result_data(
        data: Mapping[str, Any], envelope: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Persist the public continuation with the immutable replay outcome."""

        return {**dict(data), _RESULT_ENVELOPE_KEY: dict(envelope)}

    @staticmethod
    def _command_result(
        ok: bool,
        command: str,
        code: str,
        http_status: int,
        data: Mapping[str, Any],
        *,
        retryable: bool = False,
        request_replayed: bool = False,
        envelope: Mapping[str, Any] | None = None,
    ) -> CommandResult:
        public_data = dict(data)
        stored_envelope = public_data.pop(_RESULT_ENVELOPE_KEY, None)
        contract = dict(envelope or stored_envelope or {})
        return CommandResult(
            ok=ok,
            command=command,
            code=code,
            http_status=http_status,
            data=public_data,
            retryable=retryable,
            request_replayed=request_replayed,
            task_gid=contract.get("task_gid"),
            submission_id=contract.get("submission_id"),
            state=contract.get("state"),
            allowed_actions=tuple(contract.get("allowed_actions") or ()),
        )

    def _continuation_envelope(
        self,
        *,
        call: CommandCall,
        task: models.DishTask | None,
        operation: wf.WorkflowOperation | None,
        data: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Project canonical public continuations from the just-mutated authority."""

        result_data = dict(data)
        if task is None and result_data.get("dish_id"):
            try:
                task = self.reads.resolve_task(str(result_data["dish_id"]))
            except ReadModelError:
                task = None
        if task is not None:
            result_data.setdefault("dish_id", str(task.task_id))
        task_view = self.reads.task_view(task.task_id) if task is not None else None
        cooked = task_view is not None and task_view.completion_state == "cooked"

        result_operation = operation
        operation_id = result_data.get("operation_id")
        if operation_id is not None:
            try:
                result_operation = self.session.get(
                    wf.WorkflowOperation, uuid.UUID(str(operation_id))
                )
            except ValueError:
                result_operation = operation

        raw_actions: list[str]
        verification_projection = None
        if (
            call.command_name == "read"
            and task is not None
            and result_operation is not None
            and result_operation.phase == "await_verification"
            and not cooked
        ):
            verification_projection = self._verification_continuation(
                call=call,
                task=task,
                operation=result_operation,
            )
            if verification_projection is not None:
                result_data.update(verification_projection[1])
                result_data["legal_actions"] = tuple(verification_projection[0])
        supplied_actions = result_data.get("allowed_actions")
        if verification_projection is not None:
            raw_actions = verification_projection[0]
        elif isinstance(supplied_actions, list) and all(
            isinstance(item, str) for item in supplied_actions
        ):
            raw_actions = list(supplied_actions)
        elif call.command_name == "create" or (
            call.command_name == "start"
            and call.arguments.get("kind") == "planning"
            and result_operation is None
        ):
            raw_actions = ["start"]
        elif task is not None:
            assert task_view is not None
            raw_actions = list(task_view.legal_actions)
            if (
                not raw_actions
                and task_view.operation_id is None
                and not task_view.completed
            ):
                required_kind = self._resting_task_required_start_kind(task_view)
                if required_kind is not None:
                    raw_actions = ["start"]
                    result_data.setdefault("required_start_kind", required_kind)
        else:
            raw_actions = []

        projected_actions = [
            "start" if action == "verify" else action for action in raw_actions
        ]
        allowed_actions = list(
            dict.fromkeys(
                action for action in projected_actions if action in ACTION_COMMANDS
            )
        )
        if cooked:
            allowed_actions = []
            result_data["legal_actions"] = []
            result_data.pop("required_start_kind", None)
            for key in ("agent_action", "service_access", "verification_eligibility"):
                result_data.pop(key, None)
        if call.command_name == "read" and task is not None:
            generation = self.reads.active_generation()
            snapshot = self._planner_snapshot(
                generation.generation_id, task, result_operation
            )
            if result_operation is None and not allowed_actions:
                recovery = self.legacy_verification_recovery(
                    generation_id=generation.generation_id,
                    task=task,
                )
                if recovery is not None:
                    result_data["workflow_recovery"] = recovery
                    result_data["required_admin_action"] = recovery["command"]
            agent = str(call.arguments.get("agent", "")).strip()
            run_blocker = self.workflow.repo.mutation_run_admission_blocker(
                generation=generation,
                run_id=call.run_id,
                owner_id=call.owner_id,
                agent=agent,
            )

            def task_command(command_name: str) -> dict[str, Any]:
                plan = plan_command(
                    snapshot=snapshot,
                    intent=CanonicalCommandIntent(
                        command_name=command_name,
                        arguments={"dish_id": str(task.task_id)},
                        principal_class="agent",
                        owner_id=call.owner_id,
                        run_id=str(call.run_id),
                    ),
                    pinned_now=call.now,
                )
                command: dict[str, Any] = {
                    "command": command_name,
                    "eligible": plan.legal and run_blocker is None,
                    "arguments": {"dish_id": str(task.task_id)},
                }
                if run_blocker is not None:
                    command["blocked_by"] = dict(run_blocker)
                elif not plan.legal:
                    command["blocked_by"] = {
                        "rule": plan.result_code,
                        **dict(plan.recovery_guidance),
                    }
                return command

            result_data["workflow_continuations"] = allowed_actions
            result_data["task_commands"] = [
                task_command("record-cook-log"),
                task_command("cooked"),
            ]
        if "prepare" in allowed_actions:
            if result_operation is not None and result_operation.kind == "planning":
                prepare_input = {
                    "requires_complete_document": False,
                    "assembly": "Planning brief body",
                    "body_only_valid": True,
                }
            else:
                prepare_input = {
                    "requires_complete_document": True,
                    "assembly": "title + newline + body",
                    "body_only_valid": False,
                }
            result_data.setdefault("prepare_input", prepare_input)
        required_start_kind = result_data.get("required_start_kind")
        if "start" in allowed_actions and required_start_kind is None:
            if "verify" in raw_actions:
                required_start_kind = "verification"
            elif call.command_name == "create" or (
                call.command_name == "start"
                and call.arguments.get("kind") == "planning"
                and result_operation is None
            ):
                required_start_kind = "planning"
            if required_start_kind is not None:
                result_data["required_start_kind"] = required_start_kind

        submission_id = (
            str(result_operation.operation_id) if result_operation is not None else None
        )
        if "start" in allowed_actions and required_start_kind and task is not None:
            arguments: dict[str, Any] = {
                "dish_id": str(task.task_id),
                "kind": str(required_start_kind),
            }
            if result_data.get("intent_challenge_id"):
                arguments["intent_challenge_id"] = result_data["intent_challenge_id"]
            result_data.setdefault(
                "agent_action",
                {"command": "start", "arguments": arguments},
            )
        elif len(allowed_actions) == 1 and submission_id is not None:
            next_action = allowed_actions[0]
            if next_action == "record-human-decision":
                review = self._open_human_review_continuation(result_operation)
                if review is not None:
                    result_data.setdefault("human_review", review)
                    result_data.setdefault(
                        "agent_action",
                        {
                            "command": next_action,
                            "arguments": {"submission_id": submission_id, **review},
                        },
                    )
            elif next_action in {"prepare", "inspect", "submit"}:
                arguments = {"submission_id": submission_id}
                if next_action == "inspect" and result_data.get(
                    "independence_attestation"
                ):
                    arguments["independence_attestation"] = result_data[
                        "independence_attestation"
                    ]
                result_data.setdefault(
                    "agent_action",
                    {"command": next_action, "arguments": arguments},
                )

        if result_operation is not None:
            result_data.setdefault("operation_kind", result_operation.kind)

        if (
            call.command_name == "read"
            and task is not None
            and result_operation is not None
            and allowed_actions == ["start"]
            and result_data.get("required_start_kind") == "verification"
        ):
            conflicting = self._verification_conflict(
                operation=result_operation,
                call=call,
            )
            if conflicting is not None:
                result_data.update(
                    self._ineligible_verification_metadata(
                        task.task_id,
                        conflicting.actor_fact_id,
                    )
                )
                result_data.pop("required_start_kind", None)
                result_data.pop("agent_action", None)
                allowed_actions = []

        return result_data, {
            "task_gid": None,
            "submission_id": submission_id,
            "state": result_operation.phase if result_operation is not None else None,
            "allowed_actions": allowed_actions,
        }

    def legacy_verification_recovery(
        self, *, generation_id: uuid.UUID, task: models.DishTask
    ) -> dict[str, Any] | None:
        """Describe, but never perform, recovery for a resting pending-Verification import."""
        view = self.reads.task_view(task.task_id)
        if view.operation_id is not None or document_shape(view.body) != "canonical":
            return None
        try:
            canonical = parse_canonical_document(title=view.title, body=view.body)
        except CanonicalDocumentError:
            return None
        if canonical.document.state.values.get("Status") != "pending-verification":
            return None
        state = self.session.get(models.DishState, (generation_id, task.task_id))
        version = self.session.get(models.ContentVersion, view.content_version_id)
        entry = (
            self.session.get(
                models.SectionCatalogEntry,
                (state.catalog_version_id, state.section_id),
            )
            if state is not None and state.catalog_version_id is not None
            else None
        )
        eligible_shape = bool(
            task.existence_state == "ordinary"
            and task.creation_route == "import"
            and state is not None
            and not state.completed
            and state.archived_at is None
            and version is not None
            and version.creator_route == "import"
            and version.generation_id == generation_id
            and version.content_version_id == state.current_content_version_id
            and entry is not None
            and entry.workflow_role == "verification_queue"
            and self.session.scalar(
                select(models.CurrentTaskProjectMembership.project_id).where(
                    models.CurrentTaskProjectMembership.generation_id == generation_id,
                    models.CurrentTaskProjectMembership.task_id == task.task_id,
                    models.CurrentTaskProjectMembership.is_member.is_(True),
                )
            )
            is not None
        )
        if eligible_shape:
            return {
                "kind": "legacy_verification_adoption",
                "command": "adopt-legacy-verification",
                "private_admin_only": True,
                "dish_id": str(task.task_id),
                "content_version_id": str(view.content_version_id),
                "instruction": (
                    "This imported pending-Verification Dish has no live operation. "
                    "A private administrator may adopt this exact content into current "
                    "Verification authority after reviewing its provenance."
                ),
            }
        return {
            "kind": "admin_diagnosis",
            "command": "inspect",
            "private_admin_only": True,
            "dish_id": str(task.task_id),
            "instruction": (
                "This pending-Verification Dish has no live operation, but it does not "
                "match the narrow legacy-adoption shape. Diagnose it administratively."
            ),
        }

    @staticmethod
    def _verification_handoff(task_id: object) -> dict[str, Any]:
        return {
            "required": True,
            "requirement": "independent_verifier",
            "instruction": (
                "Hand this task to an independent caller. That caller must read the current "
                "task and follow its returned Verification continuation."
            ),
            "action_template": {
                "command": "read",
                "arguments": {"dish_id": str(task_id)},
                "required_caller_arguments": ["agent"],
            },
        }

    def _verification_conflict(
        self,
        *,
        operation: wf.WorkflowOperation | None,
        call: CommandCall,
    ) -> wf.OperationActorFact | None:
        if operation is None or operation.phase != "await_verification":
            return None
        return self.session.scalar(
            select(wf.OperationActorFact)
            .where(
                wf.OperationActorFact.operation_id == operation.operation_id,
                wf.OperationActorFact.actor_role != "verification",
                wf.OperationActorFact.run_id == call.run_id,
            )
            .limit(1)
        )

    def _ineligible_verification_metadata(
        self,
        task_id: object,
        actor_fact_id: object,
    ) -> dict[str, Any]:
        return {
            "verification_eligibility": {
                "eligible": False,
                "rule": "VERIFIER_NOT_INDEPENDENT",
                "conflicting_actor_fact_id": str(actor_fact_id),
            },
            "verification_handoff": self._verification_handoff(task_id),
        }

    def _open_human_review_continuation(
        self, operation: wf.WorkflowOperation | None
    ) -> dict[str, str] | None:
        """Return the exact identifiers `record-human-decision` requires, if a plain Human Review is open."""

        if operation is None or operation.phase != "held_human":
            return None
        requirement = self.session.scalar(
            select(wf.HumanReviewRequirement)
            .where(
                wf.HumanReviewRequirement.operation_id == operation.operation_id,
                wf.HumanReviewRequirement.state == "open",
            )
            .order_by(
                wf.HumanReviewRequirement.opened_at.desc(),
                wf.HumanReviewRequirement.requirement_id.desc(),
            )
            .limit(1)
        )
        if requirement is None or requirement.question.startswith(_SEMANTIC_PROPOSAL_PREFIX):
            return None
        baseline = self.session.get(
            models.ContentVersion, requirement.baseline_content_version_id
        )
        review = {"requirement_id": str(requirement.requirement_id)}
        if requirement.cycle_id is not None:
            review["expected_cycle_id"] = str(requirement.cycle_id)
        if baseline is not None:
            review["expected_hold_identity"] = baseline.content_identity
        return review

    def _verification_continuation(
        self,
        *,
        call: CommandCall,
        task: models.DishTask,
        operation: wf.WorkflowOperation,
        exclude_execution_id: uuid.UUID | None = None,
    ) -> tuple[list[str], dict[str, Any]] | None:
        """Return the exact caller's continuation for the current verifier occurrence."""

        cycle = self._latest_cycle(operation.operation_id)
        lease = self.session.scalar(
            select(wf.ServiceLease)
            .where(
                wf.ServiceLease.operation_id == operation.operation_id,
                wf.ServiceLease.verification_cycle_id == cycle.cycle_id,
                wf.ServiceLease.lease_kind == "actor",
                wf.ServiceLease.actor_role == "verification",
            )
            .order_by(
                wf.ServiceLease.actor_attempt_sequence.desc(),
                wf.ServiceLease.issued_at.desc(),
            )
            .limit(1)
        )
        if lease is None or lease.run_id is None:
            return None
        actor = self.session.scalar(
            select(wf.OperationActorFact)
            .where(
                wf.OperationActorFact.operation_id == operation.operation_id,
                wf.OperationActorFact.actor_role == "verification",
                wf.OperationActorFact.run_id == lease.run_id,
                wf.OperationActorFact.owner_id == lease.owner_id,
                wf.OperationActorFact.actor_attempt_sequence
                == lease.actor_attempt_sequence,
            )
            .limit(1)
        )
        if actor is None:
            return [], {
                "verification_eligibility": {
                    "eligible": False,
                    "rule": "VERIFICATION_OCCURRENCE_INCOMPLETE",
                }
            }

        caller_agent = str(call.arguments.get("agent", "")).strip()
        caller_owns = (
            lease.run_id == call.run_id
            and lease.owner_id == call.owner_id
            and caller_agent == actor.agent
        )
        expires_at = lease.expires_at
        if expires_at.tzinfo is None and call.now.tzinfo is not None:
            expires_at = expires_at.replace(tzinfo=call.now.tzinfo)
        live = lease.state == "active" and expires_at > call.now

        if not live:
            if caller_owns:
                return [], {
                    "service_access": {
                        "state": "same_run_recovery_required",
                        "operation_id": str(operation.operation_id),
                        "lease_id": str(lease.lease_id),
                        "legal_next_step": (
                            "The exact verifier run must recover its expired lease before continuing."
                        ),
                    }
                }
            try:
                self._assert_safe_reclaimable(
                    call=call,
                    generation_id=operation.generation_id,
                    task=task,
                    operation=operation,
                    lease=lease,
                    exclude_execution_id=exclude_execution_id,
                    allow_initial_cutover_bootstrap=True,
                )
            except CommandRuleError as exc:
                return [], {
                    "service_access": {
                        "state": "recovery_required",
                        "operation_id": str(operation.operation_id),
                        "lease_id": str(lease.lease_id),
                        "rule": exc.code,
                    }
                }
            return ["safe-reclaim"], {
                "service_access": {
                    "state": "safe_reclaim_available",
                    "operation_id": str(operation.operation_id),
                    "lease_id": str(lease.lease_id),
                },
                "agent_action": {
                    "command": "safe-reclaim",
                    "arguments": {
                        "submission_id": str(operation.operation_id),
                        "lease_id": str(lease.lease_id),
                        "agent": caller_agent,
                    },
                },
            }

        if not caller_owns:
            return [], {
                "verification_eligibility": {
                    "eligible": False,
                    "rule": "VERIFICATION_OCCURRENCE_OWNED",
                    "operation_id": str(operation.operation_id),
                    "cycle_id": str(cycle.cycle_id),
                }
            }

        inspection = self.session.scalar(
            select(wf.VerificationInspectionOccurrence)
            .where(
                wf.VerificationInspectionOccurrence.cycle_id == cycle.cycle_id,
                wf.VerificationInspectionOccurrence.verifier_actor_fact_id
                == actor.actor_fact_id,
            )
            .order_by(wf.VerificationInspectionOccurrence.inspected_at.desc())
            .limit(1)
        )
        if inspection is not None:
            reviewed = self.session.get(
                models.ContentVersion, inspection.reviewed_content_version_id
            )
            if reviewed is None:
                return [], {
                    "verification_eligibility": {
                        "eligible": False,
                        "rule": "REVIEWED_CONTENT_MISSING",
                    }
                }
            return ["approve", "reject"], {
                "inspection_id": str(inspection.inspection_id),
                "cycle_id": str(cycle.cycle_id),
                "lease_id": str(lease.lease_id),
                "independence_attestation": inspection.attestation,
                "reviewed_content_version_id": str(reviewed.content_version_id),
                "reviewed_identity": reviewed.content_identity,
            }

        attestation = None
        for step in self.session.scalars(
            select(wf.OperationStep)
            .where(wf.OperationStep.operation_id == operation.operation_id)
            .order_by(wf.OperationStep.step_sequence.desc())
        ):
            evidence = dict(step.evidence or {})
            if (
                evidence.get("cycle_id") == str(cycle.cycle_id)
                and evidence.get("actor_fact_id") == str(actor.actor_fact_id)
                and evidence.get("lease_id") == str(lease.lease_id)
            ):
                attestation = str(
                    evidence.get("independence_attestation") or ""
                ).strip()
                break
        if not attestation:
            return [], {
                "verification_eligibility": {
                    "eligible": False,
                    "rule": "VERIFICATION_ATTESTATION_MISSING",
                }
            }
        return ["inspect"], {
            "cycle_id": str(cycle.cycle_id),
            "lease_id": str(lease.lease_id),
            "independence_attestation": attestation,
            "agent_action": {
                "command": "inspect",
                "arguments": {
                    "submission_id": str(operation.operation_id),
                    "independence_attestation": attestation,
                },
            },
        }

    def _record_rule_failure(
        self,
        call: CommandCall,
        exc: CommandRuleError,
        execution_id: uuid.UUID | None,
        task: models.DishTask | None,
        operation: wf.WorkflowOperation | None,
        *,
        candidate_rejected: bool = False,
    ) -> CommandResult:
        if (
            exc.code == "VERIFIER_NOT_INDEPENDENT"
            and task is not None
            and operation is not None
        ):
            conflicting_actor_fact_id = exc.data.get("conflicting_actor_fact_id")
            if conflicting_actor_fact_id is not None:
                exc.data.update(
                    self._ineligible_verification_metadata(
                        task.task_id,
                        conflicting_actor_fact_id,
                    )
                )
        continuation: tuple[list[str], dict[str, Any]] | None = None
        if (
            exc.code == "VERIFICATION_OCCURRENCE_EXISTS"
            and task is not None
            and operation is not None
        ):
            continuation = self._verification_continuation(
                call=call,
                task=task,
                operation=operation,
                exclude_execution_id=execution_id,
            )
            if continuation is not None:
                exc.data.update(continuation[1])
                exc.data["legal_actions"] = tuple(continuation[0])
        data = {"message": str(exc), **exc.data}
        envelope = None
        stored_data = data
        if candidate_rejected:
            # The candidate validator raised inside the rolled-back savepoint.
            # Admission/audit still persist; this is no claim of zero DB writes.
            data, envelope = self._continuation_envelope(
                call=call, task=task, operation=operation, data=data,
            )
            findings = data.get("errors")
            if (
                exc.code == "VALIDATION_FAILED"
                and call.command_name in {"prepare", "approve"}
                and call.command_name in envelope["allowed_actions"]
                and isinstance(findings, list)
                and findings
                and all(
                    isinstance(item, Mapping)
                    and item.get("kind") in {"syntax", "agent-correctable", "illegal-combination"}
                    and item.get("recovery")
                    for item in findings
                )
            ):
                data["retry"] = {
                    "mode": "correct_then_retry",
                    "action": call.command_name,
                    "same_run": True,
                    "same_operation": True,
                    "same_cycle": call.command_name == "approve",
                    "fresh_request_id": True,
                    "instruction": (
                        "Correct every reported candidate finding using its location, current, "
                        "expected and recovery details, then automatically resubmit "
                        f"`{call.command_name}` with the corrected arguments and a fresh request ID "
                        "on this same run and open operation"
                        + (" and Verification cycle." if call.command_name == "approve" else ".")
                        + " Do not ask Marco to relay the correction or repeat an unchanged invalid candidate."
                    ),
                }
            stored_data = self._stored_result_data(data, envelope)
        if continuation is not None:
            assert operation is not None
            envelope = {
                "task_gid": None,
                "submission_id": str(operation.operation_id),
                "state": operation.phase,
                "allowed_actions": continuation[0],
            }
            stored_data = self._stored_result_data(data, envelope)
        self._store_outcome(
            call=call,
            execution_id=execution_id,
            task_id=task.task_id if task else None,
            operation_id=operation.operation_id if operation else None,
            ok=False,
            code=exc.code,
            http_status=exc.http_status,
            data=stored_data,
            audit_event_type=f"{call.command_name}_rejected",
        )
        if envelope is not None:
            return self._command_result(
                False,
                call.command_name,
                exc.code,
                exc.http_status,
                data,
                envelope=envelope,
            )
        return CommandResult(
            False, call.command_name, exc.code, exc.http_status, data
        )

    def _apply(
        self,
        *,
        call: CommandCall,
        generation: models.AuthorityGeneration,
        binding: models.HonestContractBinding,
        execution: wf.CommandExecution,
        task: models.DishTask | None,
        operation: wf.WorkflowOperation | None,
    ) -> dict[str, Any]:
        handlers = {
            "create": self._create,
            "record-cook-log": self._record_cook_log,
            "apply-proposal": self._apply_semantic_proposal,
            "review-reject": self._reject_semantic_proposal,
            "safe-reclaim": self._safe_reclaim,
            "start": self._start,
            "prepare": self._prepare,
            "inspect": self._inspect,
            "approve": self._approve,
            "hold-reject": self._hold_reject,
            "reject": self._reject,
            "submit": self._submit,
            "renew-lease": self._renew_lease,
            "recover": self._projection_only,
            "repair-destination": self._projection_only,
            "discard": self._discard,
            "abandon-operation": self._abandon,
            "reconcile-abandonment": self._reconcile_abandonment,
            "cooked": self._complete_semantically,
            "archive": self._archive,
            "unarchive": self._unarchive,
            "reopen-planning": self._reopen_planning,
            "adopt-legacy-verification": self._adopt_legacy_verification,
            "reopen": self._reopen,
            "supply-evidence": self._supply_evidence,
            "record-human-decision": self._record_human_decision,
            "resolve-legacy-attention": self._resolve_legacy_attention,
            "resolved": self._resolved,
            "authorize-governed-change": self._authorize,
            "revise-section-registry": self._revise_section_registry,
            "recover-lease": self._release_lease,
            "expire-lease": self._release_lease,
            "migrate": self._migrate,
            "planning-intent-settlement": self._settle_planning,
        }
        handler = handlers.get(call.command_name)
        if handler is None:
            raise CommandRuleError("COMMAND_NOT_PORTED", "retained command has no PostgreSQL handler")
        return handler(call, generation, binding, execution, task, operation)

    def _resolve_legacy_attention(self, call, generation, _binding, execution, _task, _operation):
        attention_id, resolution = str(call.arguments.get("attention_id") or "").strip(), str(call.arguments.get("resolution") or "").strip()
        if not resolution or len(resolution) > 4000:
            raise CommandRuleError("INVALID_ARGUMENT", "resolution must contain 1 to 4000 characters", http_status=400)
        item = next((row for row in unresolved_legacy_attention(self.session, generation.generation_id) if row["attention_id"] == attention_id), None)
        if item is None:
            raise CommandRuleError("NOT_FOUND", "unresolved imported legacy attention was not found", http_status=404)
        imported = self.session.get(wf.GovernedAuditEvent, uuid.UUID(attention_id))
        self.session.add(wf.GovernedAuditEvent(audit_event_id=self.uuid_factory(), generation_id=generation.generation_id, request_id=call.request_id, command_execution_id=execution.execution_id, task_id=imported.task_id, operation_id=None, event_type=RESOLUTION_EVENT, actor=f"{call.owner_id}:{call.run_id}", payload={"attention_id": attention_id, "source_snapshot_sha256": imported.payload["source_snapshot_sha256"], "resolution": resolution}, occurred_at=call.now))
        return {"attention_id": attention_id, "resolved": True, "dish_id": item["dish_id"], "next_step": "Start a fresh native PostgreSQL operation for this Dish if work should continue."}

    def _record_cook_log(
        self, call, generation, _binding, execution, task, _operation
    ) -> dict[str, Any]:
        if task is None:
            raise CommandRuleError("TASK_REQUIRED", "dish_id is required", http_status=400)
        state = self.workflow.repo.assert_task_fence(execution.execution_id)
        text = call.arguments.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise CommandRuleError("INVALID_ARGUMENT", "cook log text must contain 1 to 8000 characters", http_status=400)
        entry = wf.CookLogEntry(
            log_id=self.uuid_factory(),
            generation_id=generation.generation_id,
            task_id=task.task_id,
            content_version_id=state.current_content_version_id,
            dish_version=state.dish_version,
            command_execution_id=execution.execution_id,
            text=text,
            recorded_at=call.now,
        )
        self.session.add(entry)
        self.session.flush()
        return {
            "dish_id": str(task.task_id),
            "log_id": str(entry.log_id),
            "text": entry.text,
            "recorded_at": entry.recorded_at.isoformat(),
            "content_version_id": str(entry.content_version_id),
            "dish_version": entry.dish_version,
        }

    def _revise_section_registry(
        self, call, generation, binding, execution, _task, _operation
    ) -> dict[str, Any]:
        def required_section_id(name: str) -> uuid.UUID:
            raw = call.arguments.get(name)
            if raw in {None, ""}:
                raise CommandRuleError(
                    "REGISTRY_ROLE_SECTION_REQUIRED",
                    f"{name} is required",
                    http_status=400,
                    data={"field": name},
                )
            try:
                return uuid.UUID(str(raw))
            except ValueError as exc:
                raise CommandRuleError(
                    "INVALID_SECTION_ID",
                    f"{name} must be a UUID",
                    http_status=400,
                    data={"field": name},
                ) from exc

        research_section_id = required_section_id("research_queue_section_id")
        verification_section_id = required_section_id("verification_queue_section_id")
        if research_section_id == verification_section_id:
            raise CommandRuleError(
                "REGISTRY_ROLE_COLLISION",
                "Research Queue and Verification Queue must be different sections",
                http_status=400,
            )

        statement = select(models.ActiveSectionRegistry).where(
            models.ActiveSectionRegistry.generation_id == generation.generation_id
        )
        if self.session.get_bind().dialect.name == "postgresql":
            statement = statement.with_for_update()
        active = self.session.scalar(statement.execution_options(populate_existing=True))
        if active is None:
            raise CommandRuleError("REGISTRY_MISSING", "generation has no active section registry")
        current_version = self.session.get(
            models.SectionRegistryVersion, active.registry_version_id
        )
        if current_version is None:
            raise CommandRuleError("REGISTRY_MISSING", "active registry version is missing")
        current_entries = list(
            self.session.scalars(
                select(models.SectionRegistryEntry)
                .where(
                    models.SectionRegistryEntry.registry_version_id
                    == current_version.registry_version_id
                )
                .order_by(models.SectionRegistryEntry.ordinal)
            )
        )
        by_section = {entry.section_id: entry for entry in current_entries}
        if research_section_id not in by_section or verification_section_id not in by_section:
            raise CommandRuleError(
                "REGISTRY_SECTION_MISSING",
                "workflow-role targets must already be present in the active registry",
                http_status=400,
            )
        requested = {
            "research_queue": research_section_id,
            "verification_queue": verification_section_id,
        }
        existing_special = {
            entry.workflow_role: entry.section_id
            for entry in current_entries
            if entry.workflow_role in requested
        }
        conflicts = {
            role: str(section_id)
            for role, section_id in existing_special.items()
            if requested[role] != section_id
        }
        if conflicts:
            raise CommandRuleError(
                "REGISTRY_ROLE_ALREADY_ASSIGNED",
                "active registry already assigns a special workflow role to another section",
                data={"conflicts": conflicts},
            )
        if all(existing_special.get(role) == section_id for role, section_id in requested.items()):
            return {
                "registry_version_id": str(current_version.registry_version_id),
                "registry_revision": active.registry_revision,
                "changed": False,
            }

        source_import_run = registry_source_import_run(self.session, current_version)
        registry_version_id = self.uuid_factory()
        correction_import_run_id = self.uuid_factory()
        activation_id = self.uuid_factory()
        next_registry_revision = active.registry_revision + 1
        revised_entries = [
            models.SectionRegistryEntry(
                registry_version_id=registry_version_id,
                section_id=entry.section_id,
                ordinal=entry.ordinal,
                display_name=entry.display_name,
                workflow_role=(
                    "research_queue"
                    if entry.section_id == research_section_id
                    else "verification_queue"
                    if entry.section_id == verification_section_id
                    else entry.workflow_role
                ),
            )
            for entry in current_entries
        ]
        sections = {
            section_id: self.session.get(models.GovernedSection, section_id)
            for section_id in by_section
        }
        project_ids = {
            section.project_id for section in sections.values() if section is not None
        }
        if any(section is None for section in sections.values()) or len(project_ids) != 1:
            raise CommandRuleError(
                "REGISTRY_AUTHORITY_INVALID",
                "active registry does not resolve one complete governed project",
            )
        project_id = next(iter(project_ids))
        project = self.session.get(models.GovernedProject, project_id)
        project_aliases = list(
            self.session.scalars(
                select(models.ProjectExternalAlias).where(
                    models.ProjectExternalAlias.project_id == project_id,
                    models.ProjectExternalAlias.external_system == "asana",
                    models.ProjectExternalAlias.state == "active",
                )
            )
        )
        if project is None or len(project_aliases) != 1:
            raise CommandRuleError(
                "REGISTRY_AUTHORITY_INVALID",
                "active registry project does not have one active Asana identity",
            )
        section_aliases: dict[uuid.UUID, str] = {}
        for section_id in by_section:
            aliases = list(
                self.session.scalars(
                    select(models.SectionExternalAlias).where(
                        models.SectionExternalAlias.section_id == section_id,
                        models.SectionExternalAlias.external_system == "asana",
                        models.SectionExternalAlias.state == "active",
                    )
                )
            )
            if len(aliases) != 1:
                raise CommandRuleError(
                    "REGISTRY_AUTHORITY_INVALID",
                    "registered section does not have one active Asana identity",
                    data={"section_id": str(section_id)},
                )
            section_aliases[section_id] = aliases[0].external_id
        registry_payload = {
            "format": "dish-section-registry-v1",
            "project": {
                "project_id": str(project.project_id),
                "logical_name": project.logical_name,
                "external_system": "asana",
                "external_id": project_aliases[0].external_id,
            },
            "sections": [
                {
                    "section_id": str(entry.section_id),
                    "logical_name": sections[entry.section_id].logical_name,
                    "display_name": entry.display_name,
                    "workflow_role": entry.workflow_role,
                    "ordinal": entry.ordinal,
                    "external_system": "asana",
                    "external_id": section_aliases[entry.section_id],
                }
                for entry in revised_entries
            ],
        }
        registry_sha256 = hashlib.sha256(
            json.dumps(
                registry_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()
        correction_payload = {
            "format": "dish-registry-role-correction-v1",
            "generation_id": str(generation.generation_id),
            "predecessor_registry_version_id": str(
                current_version.registry_version_id
            ),
            "source_import_run_id": str(source_import_run.import_run_id),
            "command_execution_id": str(execution.execution_id),
            "requested_roles": {
                role: str(section_id) for role, section_id in requested.items()
            },
            "result_registry_sha256": registry_sha256,
        }
        correction_bundle_sha256 = hashlib.sha256(
            json.dumps(
                correction_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        correction_high_water_mark = (
            "registry-role-correction:"
            f"{current_version.registry_version_id}:{registry_sha256}"
        )
        AuthorityRepository(self.session).add_import_run(
            models.ImportRun(
                import_run_id=correction_import_run_id,
                source_commit=source_import_run.source_commit,
                source_release=REGISTRY_ROLE_CORRECTION_SOURCE_RELEASE,
                legacy_generation_id=source_import_run.legacy_generation_id,
                baseline_high_water_mark=correction_high_water_mark,
                source_bundle_sha256=correction_bundle_sha256,
                status="complete",
                started_at=call.now,
                completed_at=call.now,
                provenance={
                    "correction_kind": REGISTRY_ROLE_CORRECTION_KIND,
                    "correction_bundle_sha256": correction_bundle_sha256,
                    "source_import_run_id": str(source_import_run.import_run_id),
                    "predecessor_registry_version_id": str(
                        current_version.registry_version_id
                    ),
                    "command_execution_id": str(execution.execution_id),
                    "requested_roles": {
                        role: str(section_id)
                        for role, section_id in requested.items()
                    },
                    "result_registry_sha256": registry_sha256,
                    "source_record_count": 0,
                },
            )
        )
        registry = RegistryRepository(self.session)
        registry.add_registry_version(
            models.SectionRegistryVersion(
                registry_version_id=registry_version_id,
                generation_id=generation.generation_id,
                version_number=current_version.version_number + 1,
                import_run_id=correction_import_run_id,
                contract_binding_id=current_version.contract_binding_id,
                registry_sha256=registry_sha256,
                created_at=call.now,
            ),
            revised_entries,
        )
        state_statement = (
            select(models.DishState)
            .where(models.DishState.generation_id == generation.generation_id)
            .order_by(models.DishState.task_id)
        )
        if self.session.get_bind().dialect.name == "postgresql":
            state_statement = state_statement.with_for_update()
        states = tuple(self.session.scalars(state_statement))
        for state in states:
            membership = self.session.get(
                models.TaskMembershipHead,
                (generation.generation_id, state.task_id),
            )
            if membership is None:
                raise CommandRuleError(
                    "REGISTRY_AUTHORITY_INVALID",
                    "registry rebind requires complete membership authority",
                    data={"task_id": str(state.task_id)},
                )
            mutation = self.dishes.begin_scalar_mutation(
                generation_id=generation.generation_id,
                task_id=state.task_id,
                expected_dish_version=state.dish_version,
                expected_membership_revision=membership.membership_revision,
                source=ScalarMutationSource(
                    route="import",
                    import_run_id=correction_import_run_id,
                    occurred_at=call.now,
                ),
            )
            mutation.place(
                section_id=state.section_id,
                registry_version_id=registry_version_id,
            )
            mutation.finalize()
        registry.activate_registry(
            activation=models.SectionRegistryActivation(
                registry_activation_id=activation_id,
                generation_id=generation.generation_id,
                registry_version_id=registry_version_id,
                activation_route="import",
                import_run_id=correction_import_run_id,
                command_execution_id=None,
                registry_revision=next_registry_revision,
                activated_at=call.now,
            ),
            current=models.ActiveSectionRegistry(
                generation_id=generation.generation_id,
                registry_version_id=registry_version_id,
                registry_activation_id=activation_id,
                registry_revision=next_registry_revision,
                updated_at=call.now,
            ),
        )
        return {
            "correction_import_run_id": str(correction_import_run_id),
            "registry_version_id": str(registry_version_id),
            "registry_activation_id": str(activation_id),
            "registry_revision": next_registry_revision,
            "changed": True,
        }

    def _create(self, call, generation, binding, execution, _task, _operation) -> dict[str, Any]:
        title = str(call.arguments.get("title", "")).strip()
        if not title:
            raise CommandRuleError("TITLE_REQUIRED", "create requires a non-blank title", http_status=400)
        native_contract = self._active_runtime_catalog_contract(generation.generation_id)
        active = self.session.get(models.ActiveSectionRegistry, generation.generation_id)
        if native_contract is None:
            entry = self.session.scalar(
                select(models.SectionRegistryEntry).where(
                    models.SectionRegistryEntry.registry_version_id == active.registry_version_id,
                    models.SectionRegistryEntry.workflow_role == "research_queue",
                )
            ) if active else None
            if active is None or entry is None:
                raise CommandRuleError("RESEARCH_QUEUE_MISSING", "active registry has no Research Queue")
            section = self.session.get(models.GovernedSection, entry.section_id)
            if section is None:
                raise CommandRuleError(
                    "RESEARCH_QUEUE_MISSING", "active registry has no Research Queue"
                )
            section_id = section.section_id
            catalog_version_id = None
            membership_revision = 1
        else:
            entry = next(
                (
                    row
                    for row in native_contract.entries
                    if row.workflow_role == "research_queue"
                ),
                None,
            )
            if entry is None:
                raise CommandRuleError(
                    "RESEARCH_QUEUE_MISSING", "active native catalog has no Research Queue"
                )
            if active is None or self.session.get(models.GovernedSection, entry.section_id) is None:
                raise CommandRuleError(
                    "PLACEMENT_ADAPTER_MISSING",
                    "native Research Queue has no legacy placement adapter row",
                )
            section_id = entry.section_id
            catalog_version_id = native_contract.catalog_version.catalog_version_id
            membership_revision = 0
        task_id, version_id = self.uuid_factory(), self.uuid_factory()
        body = str(call.arguments.get("body", ""))
        identity = content_identity(title, body)
        task = models.DishTask(task_id=task_id, existence_state="ordinary", creation_route="create", import_run_id=None, command_execution_id=execution.execution_id, created_at=call.now, retired_at=None)
        receipt = models.DishMutationReceipt(generation_id=generation.generation_id, task_id=task_id, dish_version=1, source_route="command_execution", import_run_id=None, command_execution_id=execution.execution_id, content_changed=True, placement_changed=True, completion_changed=True, occurred_at=call.now)
        version = models.ContentVersion(content_version_id=version_id, generation_id=generation.generation_id, task_id=task_id, representation_kind="document", title=title, body=body, identity_scheme=CONTENT_IDENTITY_SCHEME, content_identity=identity, creator_route="command_execution", import_run_id=None, command_execution_id=execution.execution_id, predecessor_content_version_id=None, contract_binding_id=binding.binding_id, created_dish_version=1, created_at=call.now)
        state = models.DishState(generation_id=generation.generation_id, task_id=task_id, current_content_version_id=version_id, section_id=section_id, registry_version_id=active.registry_version_id, catalog_version_id=catalog_version_id, completed=False, completion_reason="archive", dish_version=1, placement_version=1, completion_version=1, updated_at=call.now)
        membership_head = models.TaskMembershipHead(generation_id=generation.generation_id, task_id=task_id, membership_revision=membership_revision, updated_at=call.now)
        self.session.add(task)
        self.session.flush()
        execution.task_id = task_id
        self.session.flush()
        self.session.add(receipt)
        self.session.flush()
        self.session.add(version)
        self.session.flush()
        self.session.add(state)
        self.session.flush()
        self.session.add(membership_head)
        self.session.flush()
        if native_contract is None:
            membership_id = self.uuid_factory()
            membership_event = models.TaskProjectMembershipEvent(membership_event_id=membership_id, generation_id=generation.generation_id, task_id=task_id, project_id=section.project_id, event_kind="joined", membership_revision=1, provenance_route="command_execution", import_run_id=None, command_execution_id=execution.execution_id, occurred_at=call.now)
            current_membership = models.CurrentTaskProjectMembership(generation_id=generation.generation_id, task_id=task_id, project_id=section.project_id, latest_event_id=membership_id, is_member=True, membership_revision=1, updated_at=call.now)
            self.session.add(membership_event)
            self.session.flush()
            self.session.add(current_membership)
            self.session.flush()
        projection_id = self._project(generation.generation_id, execution.execution_id, task_id, "create_task", {"title": title}, call.now)
        return {
            "dish_id": str(task_id),
            "task_id": str(task_id),
            "content_version_id": str(version_id),
            "section_id": str(section_id),
            "projection_event_id": projection_id,
        }

    def _start(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None
        kind = str(call.arguments.get("kind", ""))
        phases = {
            "planning": "prepare_required",
            "initial": "prepare_required",
            "change": "prepare_required",
            "verification": "await_verification",
        }
        if kind not in phases:
            raise CommandRuleError(
                "INVALID_OPERATION_KIND", "unsupported operation kind", http_status=400
            )

        # Existing operation-backed starts are locked before this handler. New
        # operation starts have no operation row yet, so the task fence is the
        # first mutation lock. In both cases the fence is held through commit.
        state = self.workflow.repo.assert_task_fence(execution.execution_id)
        if kind == "planning":
            self._assert_planning_task_reopened(state)

        agent = str(call.arguments.get("agent", "")).strip()
        if not agent:
            raise CommandRuleError(
                "AGENT_REQUIRED", "start requires an exact agent", http_status=400
            )

        if kind == "change":
            level = str(call.arguments.get("change_level") or "").strip()
            reason = str(call.arguments.get("change_reason") or "").strip()
            if level not in {"small", "large"} or not reason:
                raise CommandRuleError(
                    "CHANGE_INTENT_MISSING",
                    "change start requires change_level (small or large) and a nonblank change_reason; no change operation was started",
                    http_status=400,
                )

        challenge_id = call.arguments.get("intent_challenge_id")
        prepared_operation_id = call.arguments.get("prepared_operation_id")
        if prepared_operation_id is not None:
            if kind == "verification":
                raise CommandRuleError(
                    "PREPARED_OPERATION_FORBIDDEN",
                    "Verification successors use target_operation_id/target_cycle_id, not prepared_operation_id",
                    http_status=400,
                )
            if (
                operation is None
                or operation.operation_id != uuid.UUID(str(prepared_operation_id))
                or operation.lifecycle != "open"
                or operation.phase != "prepare_required"
                or operation.kind != kind
            ):
                raise CommandRuleError(
                    "PREPARED_OPERATION_STALE",
                    "start requires the exact open prepared successor for this kind",
                )
            edge = self.session.scalar(
                select(wf.OperationSuccessionEdge).where(
                    wf.OperationSuccessionEdge.successor_operation_id
                    == operation.operation_id
                )
            )
            attempt = (
                self.session.get(wf.AbandonmentAttempt, edge.abandonment_id)
                if edge is not None
                else None
            )
            if (
                edge is None
                or edge.claim_mode != "operation"
                or attempt is None
                or attempt.state != "completed"
            ):
                raise CommandRuleError(
                    "PREPARED_OPERATION_STALE",
                    "prepared successor has no completed durable succession authority",
                )
            self._assert_reclaim_successor_claimable(operation=operation, call=call)
            if self.session.scalar(
                select(wf.ServiceLease.lease_id)
                .where(
                    wf.ServiceLease.task_id == task.task_id,
                    wf.ServiceLease.state == "active",
                )
                .limit(1)
            ) is not None:
                raise CommandRuleError(
                    "ACTIVE_LEASE_EXISTS",
                    "prepared successor cannot be claimed while another actor lease is active",
                )
            sequence = self._next_actor_attempt_sequence(task.task_id)
            actor_fact = self.workflow.create_actor_fact(
                actor_fact_id=self.uuid_factory(),
                execution_id=execution.execution_id,
                operation_id=operation.operation_id,
                run_id=call.run_id,
                owner_id=call.owner_id,
                actor_role="author",
                agent=agent,
                actor_attempt_sequence=sequence,
                recorded_at=call.now,
            )
            lease = self.workflow.acquire_actor_lease(
                lease_id=self.uuid_factory(),
                execution_id=execution.execution_id,
                operation_id=operation.operation_id,
                run_id=call.run_id,
                owner_id=call.owner_id,
                actor_role=actor_fact.actor_role,
                actor_attempt_sequence=sequence,
                issued_at=call.now,
                expires_at=call.now + self.lease_duration,
            )
            operation.persisted_actions = ["prepare"]
            operation.operation_revision += 1
            return {
                "operation_id": str(operation.operation_id),
                "lease_id": str(lease.lease_id),
                "phase": operation.phase,
                "claimed_prepared_successor": True,
            }

        if kind == "planning" and challenge_id:
            self._validate_planning_intent_basis(call, initial=False)
            self._validate_planning_agent(
                generation_id=generation.generation_id, call=call
            )
            try:
                challenge_uuid = uuid.UUID(str(challenge_id))
            except ValueError as exc:
                raise CommandRuleError(
                    "INVALID_CHALLENGE_ID",
                    "intent challenge identifier must be a UUID",
                    http_status=400,
                ) from exc
            challenge = self.session.get(wf.PlanningIntentChallenge, challenge_uuid)
            if (
                challenge is None
                or challenge.task_id != task.task_id
                or challenge.agent != agent
                or challenge.target_kind != kind
            ):
                raise CommandRuleError(
                    "PLANNING_CHALLENGE_MISMATCH",
                    "Planning confirmation does not match the issued task, agent, and target",
                )
            self._assert_planning_challenge_target(challenge=challenge, call=call)
            self.workflow.claim_planning_challenge(
                challenge_id=challenge_uuid,
                claiming_request_id=call.request_id,
                intent_basis=str(call.arguments.get("intent_basis", "")),
                override_reason=call.arguments.get("override_reason"),
            )

        if kind == "verification":
            if operation is None or operation.lifecycle != "open":
                raise CommandRuleError(
                    "OPEN_OPERATION_REQUIRED",
                    "Verification start requires the existing open operation",
                )
            if operation.phase != "await_verification":
                raise CommandRuleError(
                    "VERIFICATION_NOT_READY",
                    "the existing operation is not awaiting Verification",
                )
            cycle = self._latest_cycle(operation.operation_id)
            self._assert_cycle_is_current(generation.generation_id, task.task_id, cycle)
            self._assert_reclaim_successor_claimable(operation=operation, call=call)
            target_cycle = call.arguments.get("target_cycle_id")
            if target_cycle is not None:
                try:
                    target_cycle_uuid = uuid.UUID(str(target_cycle))
                except ValueError as exc:
                    raise CommandRuleError(
                        "INVALID_CYCLE_ID",
                        "target cycle identifier must be a UUID",
                        http_status=400,
                    ) from exc
                if target_cycle_uuid != cycle.cycle_id:
                    raise CommandRuleError(
                        "VERIFICATION_CYCLE_MISMATCH",
                        "Verification start does not target the current cycle",
                    )
            existing_occurrence = self.session.scalar(
                select(wf.ServiceLease.lease_id)
                .where(
                    wf.ServiceLease.operation_id == operation.operation_id,
                    wf.ServiceLease.verification_cycle_id == cycle.cycle_id,
                    wf.ServiceLease.lease_kind == "actor",
                    wf.ServiceLease.actor_role == "verification",
                )
                .limit(1)
            )
            if existing_occurrence is not None:
                raise CommandRuleError(
                    "VERIFICATION_OCCURRENCE_EXISTS",
                    "Verification start cannot bypass the existing verifier occurrence or its recovery lineage",
                )
            supplied_attestation = call.arguments.get("independence_attestation")
            attestation = (
                supplied_attestation.strip()
                if isinstance(supplied_attestation, str)
                else ""
            )
            if not attestation or attestation.lower() == "none":
                raise CommandRuleError(
                    "INDEPENDENCE_ATTESTATION_REQUIRED",
                    "Verification start requires independence_attestation",
                    http_status=400,
                )
            conflicting = self.session.scalar(
                select(wf.OperationActorFact)
                .where(
                    wf.OperationActorFact.operation_id == operation.operation_id,
                    wf.OperationActorFact.actor_role != "verification",
                    wf.OperationActorFact.run_id == call.run_id,
                )
                .limit(1)
            )
            if conflicting is not None:
                raise CommandRuleError(
                    "VERIFIER_NOT_INDEPENDENT",
                    "the author or material editor cannot verify this candidate",
                    data={"conflicting_actor_fact_id": str(conflicting.actor_fact_id)},
                )
            sequence = self._next_actor_attempt_sequence(task.task_id)
            actor_fact = self.workflow.create_actor_fact(
                actor_fact_id=self.uuid_factory(),
                execution_id=execution.execution_id,
                operation_id=operation.operation_id,
                run_id=call.run_id,
                owner_id=call.owner_id,
                actor_role="verification",
                agent=agent,
                actor_attempt_sequence=sequence,
                recorded_at=call.now,
            )
            lease = self.workflow.acquire_actor_lease(
                lease_id=self.uuid_factory(),
                execution_id=execution.execution_id,
                operation_id=operation.operation_id,
                run_id=call.run_id,
                owner_id=call.owner_id,
                actor_role="verification",
                actor_attempt_sequence=sequence,
                issued_at=call.now,
                expires_at=call.now + self.lease_duration,
                verification_cycle_id=cycle.cycle_id,
            )
            operation.persisted_actions = ["inspect"]
            operation.operation_revision += 1
            step_sequence = self._next_step(operation.operation_id)
            self.session.add(
                wf.OperationStep(
                    step_id=self.uuid_factory(),
                    operation_id=operation.operation_id,
                    step_name=f"verification-start-{step_sequence}",
                    step_sequence=step_sequence,
                    outcome="complete",
                    command_execution_id=execution.execution_id,
                    evidence={
                        "cycle_id": str(cycle.cycle_id),
                        "actor_fact_id": str(actor_fact.actor_fact_id),
                        "lease_id": str(lease.lease_id),
                        "independence_attestation": attestation,
                    },
                    occurred_at=call.now,
                )
            )
            return {
                "operation_id": str(operation.operation_id),
                "cycle_id": str(cycle.cycle_id),
                "lease_id": str(lease.lease_id),
                "phase": operation.phase,
                "independence_attestation": attestation,
            }

        operation_id = self.uuid_factory()
        operation = self.workflow.create_operation(
            operation_id=operation_id,
            execution_id=execution.execution_id,
            task_id=task.task_id,
            kind=kind,
            phase=phases[kind],
            persisted_actions=["prepare"],
            created_at=call.now,
        )
        sequence = self._next_actor_attempt_sequence(task.task_id)
        actor_fact = self.workflow.create_actor_fact(
            actor_fact_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            operation_id=operation_id,
            run_id=call.run_id,
            owner_id=call.owner_id,
            actor_role="author",
            agent=agent,
            actor_attempt_sequence=sequence,
            recorded_at=call.now,
        )
        lease = self.workflow.acquire_actor_lease(
            lease_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            operation_id=operation_id,
            run_id=call.run_id,
            owner_id=call.owner_id,
            actor_role=actor_fact.actor_role,
            actor_attempt_sequence=sequence,
            issued_at=call.now,
            expires_at=call.now + self.lease_duration,
        )
        if kind == "planning" and challenge_id:
            self.workflow.consume_planning_challenge(
                challenge_id=uuid.UUID(str(challenge_id)),
                operation_id=operation_id,
                consumed_at=call.now,
            )
        return {
            "operation_id": str(operation_id),
            "lease_id": str(lease.lease_id),
            "phase": operation.phase,
        }

    @staticmethod
    def _assert_planning_task_reopened(state: models.DishState) -> None:
        if not state.completed:
            return
        if state.completion_reason == "cooked":
            raise CommandRuleError(
                "TASK_COOKED", "Cooked Dish cannot be reopened for Planning"
            )
        raise CommandRuleError(
            "WRONG_STATE",
            "completed tasks require Marco to reopen them before Planning",
            data={
                "rule": "planning_completed_task_reopen_required",
                "required_admin_action": "reopen-planning",
                "resolver": "Marco/admin reopen-planning",
                "legal_next_step": (
                    "Marco/admin runs reopen-planning with a reason; after it succeeds, "
                    "retry start with kind=planning using a fresh client.request_id"
                ),
            },
        )

    @staticmethod
    def _assert_task_not_archived(state: models.DishState) -> None:
        if state.archived_at is None:
            return
        raise CommandRuleError(
            "TASK_ARCHIVED",
            "archived tasks cannot admit further workflow mutation",
        )

    def _lock_operation_transition(
        self, operation_id: uuid.UUID
    ) -> wf.WorkflowOperation:
        statement = select(wf.WorkflowOperation).where(
            wf.WorkflowOperation.operation_id == operation_id
        )
        if self.session.get_bind().dialect.name == "postgresql":
            statement = statement.with_for_update()
        operation = self.session.scalar(
            statement.execution_options(populate_existing=True)
        )
        if operation is None:
            raise CommandRuleError(
                "OPEN_OPERATION_REQUIRED", "workflow operation no longer exists"
            )
        return operation

    def _change_intent(self, operation: wf.WorkflowOperation) -> tuple[str, str]:
        creation_execution_id = operation.creation_execution_id
        if creation_execution_id is None:
            raise CommandRuleError(
                "CHANGE_INTENT_MISSING",
                "change operation is missing its durable start execution",
            )
        start_execution = self.session.get(wf.CommandExecution, creation_execution_id)
        if start_execution is not None and start_execution.command_name == "safe-reclaim":
            edge = self.session.scalar(
                select(wf.OperationSuccessionEdge).where(
                    wf.OperationSuccessionEdge.successor_operation_id == operation.operation_id
                )
            )
            attempt = (
                self.session.get(wf.AbandonmentAttempt, edge.abandonment_id)
                if edge is not None else None
            )
            if (
                edge is None
                or edge.claim_mode != "operation"
                or edge.task_id != operation.task_id
                or edge.source_operation_id != operation.predecessor_operation_id
                or edge.published_by_execution_id != creation_execution_id
                or attempt is None
                or attempt.state != "completed"
                or attempt.generation_id != operation.generation_id
                or attempt.task_id != operation.task_id
                or attempt.source_operation_id != operation.predecessor_operation_id
                or attempt.command_execution_id != creation_execution_id
                or attempt.successor_operation_id != operation.operation_id
                or start_execution.status != "committed"
                or start_execution.generation_id != operation.generation_id
                or start_execution.task_id != operation.task_id
            ):
                raise CommandRuleError(
                    "CHANGE_INTENT_MISSING",
                    "change successor is missing completed succession evidence",
                )
            claims = list(self.session.scalars(
                select(wf.CommandExecution).where(
                    wf.CommandExecution.operation_id == operation.operation_id,
                    wf.CommandExecution.command_name == "start",
                    wf.CommandExecution.status == "committed",
                )
            ))
            if len(claims) != 1:
                raise CommandRuleError(
                    "CHANGE_INTENT_MISSING",
                    "change successor requires one committed start claim",
                )
            claim = claims[0]
            claim_args = dict(claim.canonical_intent.get("arguments") or {})
            request = self.session.get(wf.ServiceRequest, claim.request_id)
            actors = list(self.session.scalars(
                select(wf.OperationActorFact).where(
                    wf.OperationActorFact.command_execution_id == claim.execution_id,
                    wf.OperationActorFact.operation_id == operation.operation_id,
                    wf.OperationActorFact.actor_role == "author",
                )
            ))
            if (
                claim.status != "committed"
                or claim.generation_id != operation.generation_id
                or claim.task_id != operation.task_id
                or claim.contract_binding_id != operation.contract_binding_id
                or claim_args.get("prepared_operation_id") != str(operation.operation_id)
                or claim_args.get("dish_id", claim_args.get("task_id")) != str(operation.task_id)
                or claim_args.get("kind") != "change"
                or request is None
                or request.generation_id != operation.generation_id
                or request.command_name != "start"
                or len(actors) != 1
                or actors[0].run_id != request.run_id
                or actors[0].owner_id != request.owner_id
                or actors[0].agent != claim_args.get("agent")
            ):
                raise CommandRuleError(
                    "CHANGE_INTENT_MISSING",
                    "change successor start claim does not match its authority",
                )
            start_execution = claim
        intent = dict(start_execution.canonical_intent) if start_execution is not None else {}
        arguments = dict(intent.get("arguments") or {})
        change_level = str(arguments.get("change_level") or "").strip()
        change_reason = str(arguments.get("change_reason") or "").strip()
        if (
            start_execution is None
            or start_execution.command_name != "start"
            or change_level not in {"small", "large"}
            or not change_reason
        ):
            raise CommandRuleError(
                "CHANGE_INTENT_MISSING",
                "change operation is missing durable change_level or change_reason; an administrator must discard this unapplied operation before a new change start with both fields",
            )
        return change_level, change_reason

    def _resting_task_required_start_kind(self, task_view) -> str | None:
        """Derive ordinary start authority for a task with no open operation.

        Mirrors ``dish_tool.commands._resting_task_required_start_kind``: a
        resting task's body may be a bare Planning brief, or the full
        canonical process-record document produced once Research/Verification
        has run. Only the Planning-brief shape is a plain-text parse; the
        canonical shape is authoritative validated document state.
        """
        shape = document_shape(task_view.body)
        canonical_status: str | None = None
        structurally_valid = True
        signed_baseline_bound = False
        if shape == "canonical":
            try:
                canonical = parse_canonical_document(
                    title=task_view.title, body=task_view.body
                )
            except CanonicalDocumentError:
                structurally_valid = False
            else:
                canonical_status = canonical.document.state.values.get("Status")
                if canonical_status == "ready":
                    signed_baseline_bound = (
                        self._signed_baseline_signoff(
                            task_view.task_id, task_view.content_version_id
                        )
                        is not None
                    )
        return required_resting_start_kind(
            RestingTaskSnapshot(
                document_shape=shape,
                structurally_valid=structurally_valid,
                migration_required=False,
                completed=task_view.completed,
                canonical_status=canonical_status,
                signed_baseline_bound=signed_baseline_bound,
            )
        )

    def _signed_baseline_signoff(
        self, task_id: uuid.UUID, content_version_id: uuid.UUID
    ) -> wf.VerificationSignoff | None:
        current_version_id: uuid.UUID | None = content_version_id
        expected_inherited_signoff_id: uuid.UUID | None = None
        visited: set[uuid.UUID] = set()
        while current_version_id is not None:
            if current_version_id in visited:
                return None
            visited.add(current_version_id)

            signoff = self.session.scalar(
                select(wf.VerificationSignoff)
                .where(
                    wf.VerificationSignoff.task_id == task_id,
                    wf.VerificationSignoff.signed_content_version_id
                    == current_version_id,
                )
                .order_by(wf.VerificationSignoff.signed_at.desc())
                .limit(1)
            )
            if signoff is not None:
                if (
                    expected_inherited_signoff_id is not None
                    and signoff.signoff_id != expected_inherited_signoff_id
                ):
                    return None
                return signoff

            version = self.session.get(models.ContentVersion, current_version_id)
            if (
                version is None
                or version.task_id != task_id
                or version.command_execution_id is None
                or version.predecessor_content_version_id is None
            ):
                return None
            prepare_execution = self.session.get(
                wf.CommandExecution, version.command_execution_id
            )
            if (
                prepare_execution is None
                or prepare_execution.command_name != "prepare"
                or prepare_execution.operation_id is None
            ):
                return None
            checkin_operation = self.session.get(
                wf.WorkflowOperation, prepare_execution.operation_id
            )
            if (
                checkin_operation is None
                or checkin_operation.task_id != task_id
                or checkin_operation.lifecycle != "completed"
                or checkin_operation.terminal_outcome != "non_material_checkin"
            ):
                return None
            step = self.session.scalar(
                select(wf.OperationStep)
                .where(
                    wf.OperationStep.operation_id == checkin_operation.operation_id,
                    wf.OperationStep.command_execution_id
                    == prepare_execution.execution_id,
                    wf.OperationStep.outcome == "complete",
                )
                .order_by(wf.OperationStep.step_sequence.desc())
                .limit(1)
            )
            evidence = dict(step.evidence or {}) if step is not None else {}
            if (
                evidence.get("handoff") != "checked-in"
                or evidence.get("content_version_id") != str(current_version_id)
            ):
                return None
            inherited_signoff_id = evidence.get("inherited_signoff_id")
            if inherited_signoff_id is not None:
                try:
                    inherited_signoff_uuid = uuid.UUID(str(inherited_signoff_id))
                except ValueError:
                    return None
                if (
                    expected_inherited_signoff_id is not None
                    and inherited_signoff_uuid != expected_inherited_signoff_id
                ):
                    return None
                expected_inherited_signoff_id = inherited_signoff_uuid
            current_version_id = version.predecessor_content_version_id

    def _reserve_change_prepare_authority(
        self,
        *,
        call: CommandCall,
        generation_id: uuid.UUID,
        execution: wf.CommandExecution,
        task: models.DishTask,
        operation: wf.WorkflowOperation,
        before: Any,
        after: Any,
    ) -> tuple[tuple[str, ...], list[tuple[uuid.UUID, uuid.UUID]], list[dict[str, Any]]]:
        """Authorize exact governed changes from legacy grants or Marco's chat Decision.

        Existing durable grants remain consumable for legacy/recovery work. New connected-agent
        work instead appends Marco's exact choice to Decisions and attests every governed field that
        choice intentionally changes. Existing Decision history and Researched by are never
        rewriteable through chat attestation.
        """
        declared = tuple(
            dict.fromkeys(
                str(value).strip()
                for value in (call.arguments.get("governed_change_fields") or ())
                if str(value).strip()
            )
        )
        unknown = sorted(set(declared) - set(GOVERNED_FIELDS))
        if unknown:
            raise CommandRuleError(
                "INVALID_ARGUMENT",
                "governed_change_fields contains unsupported field names",
                http_status=400,
                data={
                    "rule": "governed_change_field_invalid",
                    "unsupported": unknown,
                    "allowed": list(GOVERNED_FIELDS),
                },
            )

        try:
            validate_semantic_proposal(before, after)
            newly_attributed = agent_attested_decision_appends(before, after)
            attested = (
                newly_attributed
                if "Decisions" in declared
                else ()
            )
            required_changes = governed_changes_requiring_authorization(
                before, after, agent_attested_decisions=attested
            )
        except DishRuleError as exc:
            raise CommandRuleError(
                str(exc.code),
                str(exc),
                http_status=409,
                data=dict(getattr(exc, "details", {}) or {}),
            ) from exc

        if "Decisions" in declared and not newly_attributed:
            raise CommandRuleError(
                "INVALID_ARGUMENT",
                "Decisions attestation requires a newly appended Marco Decision",
                http_status=400,
                data={"rule": "decision_attestation_not_applicable"},
            )
        if newly_attributed and "Decisions" not in declared:
            raise CommandRuleError(
                "CONFIRMATION_REQUIRED",
                "an appended Marco Decision requires explicit conversation attestation",
                data={
                    "rule": "decision_attestation_required",
                    "appended_decisions": list(newly_attributed),
                    "required_governed_change_field": "Decisions",
                    "instruction": (
                        "Retry the same exact candidate with governed_change_fields including "
                        "Decisions only if Marco actually stated this choice in the conversation."
                    ),
                    "fresh_request_id": True,
                },
            )

        required = [
            {
                "field": change.field,
                "before": _json_safe(change.before),
                "after": _json_safe(change.after),
            }
            for change in required_changes
        ]
        if not required:
            return attested, [], []

        grants = self._available_governed_change_grants(
            generation_id=generation_id,
            task_id=task.task_id,
            operation_id=operation.operation_id,
            required=required,
        )
        if len(grants) == len(required):
            reservations: list[tuple[uuid.UUID, uuid.UUID]] = []
            for grant, _state in grants:
                token = self.uuid_factory()
                self.workflow.reserve_marco_authorization(
                    grant_id=grant.grant_id,
                    reservation_token=token,
                    execution_id=execution.execution_id,
                    reserved_at=call.now,
                )
                reservations.append((grant.grant_id, token))
            return attested, reservations, required

        required_fields = {change.field for change in required_changes}
        unsupported = sorted(required_fields - set(GOVERNED_FIELDS[:8]))
        if unsupported:
            raise CommandRuleError(
                "GOVERNED_AUTHORIZATION_REQUIRED",
                "existing Decision history and provenance cannot be changed by chat attestation",
                data={
                    "required_authorizations": required,
                    "unsupported_chat_fields": unsupported,
                },
            )
        if not newly_attributed:
            raise CommandRuleError(
                "CONFIRMATION_REQUIRED",
                "Marco must settle these governed changes in chat before they are applied",
                data={
                    "rule": "marco_chat_decision_required",
                    "required_governed_fields": sorted(required_fields),
                    "required_authorizations": required,
                    "instruction": (
                        "Ask Marco the concrete choice in chat. Then append his answer as a "
                        "Human — Marco: Decision and retry the exact candidate with Decisions plus "
                        "every changed governed field in governed_change_fields."
                    ),
                    "fresh_request_id": True,
                },
            )
        missing = sorted(required_fields - set(declared))
        if missing:
            raise CommandRuleError(
                "GOVERNED_CHANGE_FIELDS_INCOMPLETE",
                "governed_change_fields must name every governed field changed by Marco's choice",
                http_status=409,
                data={"missing_fields": missing},
            )
        return attested, [], required

    def _validate_planning_destination(
        self,
        *,
        generation_id: uuid.UUID,
        destination_value: str,
    ) -> uuid.UUID | None:
        native_match = NATIVE_DESTINATION_RE.fullmatch(destination_value)
        try:
            current_runtime = models.resolve_current_native_catalog_runtime(
                self.session, generation_id
            )
        except ValueError as exc:
            raise CoreAuthorityError(str(exc)) from exc

        if current_runtime is not None:
            if native_match is None:
                raise CommandRuleError(
                    "VALIDATION_FAILED",
                    "Planning requires a native Section UUID destination after the native runtime switch",
                    http_status=400,
                    data={"rule": "planning_destination_native_required"},
                )
            return self._validate_native_planning_destination(
                catalog_version_id=current_runtime[0].catalog_version_id,
                destination_match=native_match,
            )

        if native_match is not None:
            active_catalog = self.session.get(models.ActiveSectionCatalog, generation_id)
            if active_catalog is None:
                raise CommandRuleError(
                    "VALIDATION_FAILED",
                    "Planning destination is not governed by the active native catalog",
                    http_status=400,
                    data={"rule": "planning_destination_unresolved"},
                )
            return self._validate_native_planning_destination(
                catalog_version_id=active_catalog.catalog_version_id,
                destination_match=native_match,
            )

        legacy_match = DESTINATION_RE.fullmatch(destination_value)
        if legacy_match is None:
            raise CommandRuleError(
                "VALIDATION_FAILED",
                "Planning destination is malformed",
                http_status=400,
                data={"rule": "planning_destination_invalid"},
            )
        try:
            self.reads.resolve_section(legacy_match.group("gid"))
        except ReadModelError as exc:
            raise CommandRuleError(
                "VALIDATION_FAILED",
                "Planning destination is not governed by the active registry",
                http_status=400,
                data={"rule": "planning_destination_unresolved"},
            ) from exc
        return None

    def _validate_native_planning_destination(
        self,
        *,
        catalog_version_id: uuid.UUID,
        destination_match: Any,
    ) -> uuid.UUID:
        section_id = uuid.UUID(destination_match.group("section_id"))
        entry = self.session.get(
            models.SectionCatalogEntry, (catalog_version_id, section_id)
        )
        section = self.session.get(models.Section, section_id)
        if entry is None or section is None or section.lifecycle != "active":
            raise CommandRuleError(
                "VALIDATION_FAILED",
                "Planning destination is not governed by the native catalog",
                http_status=400,
                data={"rule": "planning_destination_unresolved"},
            )
        if entry.display_name != destination_match.group("name"):
            raise CommandRuleError(
                "VALIDATION_FAILED",
                "Planning destination display name does not match its native Section UUID",
                http_status=400,
                data={"rule": "planning_destination_identity_mismatch"},
            )
        return section_id

    def _prepare(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        if operation.lifecycle != "open":
            raise CommandRuleError(
                "OPEN_OPERATION_REQUIRED", "prepare requires an open operation"
            )
        if operation.kind in {"initial", "change"}:
            try:
                expected = current_research_password(self.honest_root)
            except StageContextUnavailable as exc:
                raise CommandRuleError(
                    "RESEARCH_PROTOCOL_UNAVAILABLE",
                    "Current Research protocol unavailable; retry with a fresh request ID "
                    "when it can be loaded.",
                    http_status=503,
                ) from exc
            if call.arguments.get("research_protocol_password") != expected:
                raise CommandRuleError(
                    "RESEARCH_PROTOCOL_PASSWORD_REQUIRED",
                    "Read the current dish-research-protocol.md and supply its password "
                    "as research_protocol_password; retry with a fresh request ID.",
                    http_status=400,
                )
        self.workflow.repo.assert_task_fence(execution.execution_id)
        self.workflow.repo.assert_operation_fence(execution.execution_id)
        state = self.session.get(models.DishState, (generation.generation_id, task.task_id))
        if state is None:
            raise CommandRuleError("CONTENT_AUTHORITY_MISSING", "task has no DishState")
        prior = self.session.get(models.ContentVersion, state.current_content_version_id)
        if prior is None:
            raise CommandRuleError("CONTENT_AUTHORITY_MISSING", "current content is missing")
        file_text = call.arguments.get("file_text")
        body_value = call.arguments.get("body")
        if operation.kind == "planning":
            if file_text is None:
                raise CommandRuleError(
                    "VALIDATION_FAILED",
                    "Planning prepare requires a Planning brief",
                    http_status=400,
                    data={"rule": "planning_candidate_required"},
                )
            try:
                brief = parse_planning_brief(str(file_text))
            except DocumentParseError as exc:
                raise CommandRuleError(
                    "VALIDATION_FAILED",
                    "Planning candidate is malformed",
                    http_status=400,
                    data={"rule": exc.rule, **dict(exc.details)},
                ) from exc
            findings = validate_planning_brief(brief).findings
            if findings:
                raise CommandRuleError(
                    "VALIDATION_FAILED",
                    "Planning candidate failed validation",
                    http_status=400,
                    data={"errors": [finding_payload(item) for item in findings]},
                )
            destination_value = brief.values["Destination section"]
            self._validate_planning_destination(
                generation_id=generation.generation_id,
                destination_value=destination_value,
            )
            notes = render_planning_brief_notes(brief)
            try:
                exact_brief = parse_canonical_planning_notes(notes)
            except DocumentParseError as exc:
                raise CommandRuleError(
                    "VALIDATION_FAILED",
                    "Planning candidate could not be rendered canonically",
                    data={"rule": exc.rule, **dict(exc.details)},
                ) from exc
            exact_findings = validate_planning_brief(exact_brief).findings
            if exact_findings:
                raise CommandRuleError(
                    "VALIDATION_FAILED",
                    "rendered Planning candidate failed validation",
                    data={"errors": [finding_payload(item) for item in exact_findings]},
                )
            version_id = self._activate_document(
                generation_id=generation.generation_id,
                task_id=task.task_id,
                binding_id=binding.binding_id,
                execution_id=execution.execution_id,
                title=prior.title,
                body=notes,
                predecessor_content_version_id=prior.content_version_id,
                at=call.now,
            )
            research_section_id = self._section_for_role(
                generation.generation_id,
                "research_queue",
                missing_code="RESEARCH_QUEUE_MISSING",
                missing_message="active registry has no Research Queue",
            )
            placement = self.session.get(
                models.DishState,
                (generation.generation_id, task.task_id),
            )
            placement_changed = placement is None or placement.section_id != research_section_id
            if placement_changed:
                self._set_placement(
                    generation.generation_id,
                    task.task_id,
                    research_section_id,
                    execution.execution_id,
                    call.now,
                )
            author_lease = self.session.scalar(
                select(wf.ServiceLease).where(
                    wf.ServiceLease.operation_id == operation.operation_id,
                    wf.ServiceLease.state == "active",
                    wf.ServiceLease.actor_role == "author",
                )
            )
            if author_lease is not None:
                self._terminalize_lease(
                    author_lease, "released", execution, call.now, "Planning handed off to Research"
                )
            operation.lifecycle = "completed"
            operation.phase = "completed"
            operation.persisted_actions = []
            operation.terminal_outcome = "planning_handoff_confirmed"
            operation.terminal_at = call.now
            operation.operation_revision += 1
            self.session.add(
                wf.OperationStep(
                    step_id=self.uuid_factory(),
                    operation_id=operation.operation_id,
                    step_name=f"prepare-{operation.operation_revision}",
                    step_sequence=self._next_step(operation.operation_id),
                    outcome="complete",
                    command_execution_id=execution.execution_id,
                    evidence={
                        "content_version_id": str(version_id),
                        "handoff": "planning-to-research",
                        "section_id": str(research_section_id),
                    },
                    occurred_at=call.now,
                )
            )
            self.session.flush()
            projection_id = self._project(
                generation.generation_id,
                execution.execution_id,
                task.task_id,
                "update_task_document",
                {"content_version_id": str(version_id)},
                call.now,
            )
            placement_projection_id = None
            if placement_changed:
                placement_projection_id = self._project(
                    generation.generation_id,
                    execution.execution_id,
                    task.task_id,
                    "move_task",
                    {"section_id": str(research_section_id)},
                    call.now,
                )
            return {
                "dish_id": str(task.task_id),
                "content_version_id": str(version_id),
                "cycle_id": None,
                "projection_event_id": projection_id,
                "placement_projection_event_id": placement_projection_id,
                "_placement_changed": placement_changed,
                "handoff": "planning-to-research",
                "required_start_kind": "initial",
                "allowed_actions": ["start"],
            }

        change_preparation = None
        inherited_signoff = None
        agent_attested_decisions: tuple[str, ...] = ()
        authorization_reservations: list[tuple[uuid.UUID, uuid.UUID]] = []
        required_authorizations: list[dict[str, Any]] = []
        if operation.kind == "initial" and file_text is not None:
            parts = _validate_submitted_candidate(
                prepared_document,
                str(file_text),
                agent=str(call.arguments.get("agent")),
                model=str(call.arguments.get("model")),
                at=call.now,
                protocol_release=binding.protocol_release,
                schema_release=binding.schema_release,
            )
        elif operation.kind == "change" and file_text is not None:
            requested_classification = call.arguments.get("material_classification")
            prior_parts = parse_canonical_document(
                title=prior.title, body=prior.body
            )
            change_level, change_reason = self._change_intent(operation)
            change_preparation = prepared_change_document(
                str(file_text),
                prior=prior_parts.document,
                requested_classification=(
                    str(requested_classification)
                    if requested_classification is not None
                    else None
                ),
                change_level=change_level,
                change_reason=change_reason,
                agent=str(call.arguments.get("agent")),
                model=str(call.arguments.get("model")),
                at=call.now,
                protocol_release=binding.protocol_release,
                schema_release=binding.schema_release,
            )
            parts = change_preparation.parts
            if change_preparation.effective_classification != "material":
                inherited_signoff = self._signed_baseline_signoff(
                    task.task_id, prior.content_version_id
                )
                if inherited_signoff is None:
                    raise CommandRuleError(
                        "NON_MATERIAL_SIGNED_BASELINE_MISSING",
                        "signed check-in requires an exact signed baseline",
                    )
            (
                agent_attested_decisions,
                authorization_reservations,
                required_authorizations,
            ) = self._reserve_change_prepare_authority(
                call=call,
                generation_id=generation.generation_id,
                execution=execution,
                task=task,
                operation=operation,
                before=prior_parts.document,
                after=parts.document,
            )
        else:
            validator = (
                lambda **kwargs: _validate_submitted_candidate(parse_canonical_document, **kwargs)
            ) if operation.kind == "initial" else parse_canonical_document
            parts = validator(
                file_text=str(file_text) if file_text is not None else None,
                title=str(call.arguments.get("title", prior.title)),
                body=str(body_value) if body_value is not None else None,
                expected_status="pending-verification",
                expected_schema_version=binding.schema_release,
            )
        version_id = self._activate_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            binding_id=binding.binding_id,
            execution_id=execution.execution_id,
            title=parts.title,
            body=parts.body,
            predecessor_content_version_id=prior.content_version_id,
            at=call.now,
        )
        for grant_id, token in authorization_reservations:
            self.workflow.consume_marco_authorization(
                grant_id=grant_id,
                reservation_token=token,
                execution_id=execution.execution_id,
                bound_result_id=version_id,
                consumed_at=call.now,
            )
        non_material_checkin = (
            change_preparation is not None
            and change_preparation.effective_classification != "material"
        )
        verification_section_id = None
        cycle = None
        if not non_material_checkin:
            verification_section_id = self._section_for_role(
                generation.generation_id,
                "verification_queue",
                missing_code="VERIFICATION_QUEUE_MISSING",
                missing_message="active registry has no Verification Queue",
            )
            self._set_placement(
                generation.generation_id,
                task.task_id,
                verification_section_id,
                execution.execution_id,
                call.now,
            )
        author_lease = self.session.scalar(
            select(wf.ServiceLease).where(
                wf.ServiceLease.operation_id == operation.operation_id,
                wf.ServiceLease.state == "active",
                wf.ServiceLease.actor_role == "author",
            )
        )
        if author_lease is not None:
            self._terminalize_lease(
                author_lease,
                "released",
                execution,
                call.now,
                (
                    "non-material change checked in"
                    if non_material_checkin
                    else "candidate prepared for Verification"
                ),
            )
        if non_material_checkin:
            operation.lifecycle = "completed"
            operation.phase = "completed"
            operation.persisted_actions = []
            operation.terminal_outcome = "non_material_checkin"
            operation.terminal_at = call.now
        else:
            operation.phase = "await_verification"
            operation.persisted_actions = ["inspect"]
        operation.operation_revision += 1
        step_evidence: dict[str, Any] = {
            "content_version_id": str(version_id),
        }
        if verification_section_id is not None:
            step_evidence["section_id"] = str(verification_section_id)
        if change_preparation is not None:
            step_evidence["handoff"] = (
                "checked-in" if non_material_checkin else "verification"
            )
            if agent_attested_decisions:
                step_evidence["agent_attested_decisions"] = list(agent_attested_decisions)
            if authorization_reservations:
                step_evidence["authorization_grant_ids"] = [
                    str(grant_id) for grant_id, _token in authorization_reservations
                ]
                step_evidence["required_authorizations"] = required_authorizations
            if change_preparation.body_changed:
                step_evidence["material_classification"] = {
                    "requested": change_preparation.requested_classification,
                    "effective": change_preparation.effective_classification,
                    "forced_material_reasons": list(
                        change_preparation.forced_material_reasons
                    ),
                    "effective_change_level": change_preparation.effective_change_level,
                }
            if inherited_signoff is not None:
                step_evidence["inherited_signoff_id"] = str(
                    inherited_signoff.signoff_id
                )
                step_evidence["inherited_signoff_cycle_id"] = str(
                    inherited_signoff.cycle_id
                )
        self.session.add(
            wf.OperationStep(
                step_id=self.uuid_factory(),
                operation_id=operation.operation_id,
                step_name=f"prepare-{operation.operation_revision}",
                step_sequence=self._next_step(operation.operation_id),
                outcome="complete",
                command_execution_id=execution.execution_id,
                evidence=step_evidence,
                occurred_at=call.now,
            )
        )
        if agent_attested_decisions:
            self.session.add(
                wf.GovernedAuditEvent(
                    audit_event_id=self.uuid_factory(),
                    generation_id=generation.generation_id,
                    request_id=execution.request_id,
                    command_execution_id=execution.execution_id,
                    task_id=task.task_id,
                    operation_id=operation.operation_id,
                    event_type="decision.agent_attested",
                    actor=call.owner_id,
                    payload={
                        "agent": call.arguments.get("agent"),
                        "run_id": str(call.run_id),
                        "source": "agent-attested-conversation",
                        "appended_decisions": list(agent_attested_decisions),
                        "formal_marco_authorization": False,
                        "before_decisions": list(prior_parts.document.decisions),
                        "after_decisions": list(parts.document.decisions),
                    },
                    occurred_at=call.now,
                )
            )
        if not non_material_checkin:
            # The verification occurrence binds the newly created immutable content row.
            # Finalize the one collected content+placement mutation before that FK-backed
            # workflow occurrence is admitted; the outer command transaction still owns
            # commit/rollback and the generic finalizer becomes a no-op.
            self._finalize_scalar_mutations()
            cycle = self.workflow.open_verification_cycle(
                cycle_id=self.uuid_factory(),
                execution_id=execution.execution_id,
                operation_id=operation.operation_id,
                reviewed_content_version_id=version_id,
                created_at=call.now,
            )
        self.session.flush()
        projection_id = self._project(
            generation.generation_id,
            execution.execution_id,
            task.task_id,
            "update_task_document",
            {"content_version_id": str(version_id)},
            call.now,
        )
        placement_projection_id = None
        if verification_section_id is not None:
            placement_projection_id = self._project(
                generation.generation_id,
                execution.execution_id,
                task.task_id,
                "move_task",
                {"section_id": str(verification_section_id)},
                call.now,
            )
        result: dict[str, Any] = {
            "content_version_id": str(version_id),
            "cycle_id": str(cycle.cycle_id) if cycle is not None else None,
            "projection_event_id": projection_id,
            "placement_projection_event_id": placement_projection_id,
        }
        if change_preparation is not None:
            result["handoff"] = (
                "checked-in" if non_material_checkin else "verification"
            )
        if authorization_reservations:
            result["authorization_grant_ids"] = [
                str(grant_id) for grant_id, _token in authorization_reservations
            ]
        if agent_attested_decisions:
            result["agent_attested_decisions"] = list(agent_attested_decisions)
        if change_preparation is not None and change_preparation.body_changed:
            result["material_classification"] = {
                "classified_subject": "canonical body diff from the signed baseline",
                "requested": change_preparation.requested_classification,
                "effective": change_preparation.effective_classification,
                "forced_material_reasons": list(
                    change_preparation.forced_material_reasons
                ),
                "route": (
                    "signed-check-in"
                    if non_material_checkin
                    else "verification"
                ),
            }
        return result

    def _inspect(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        cycle = self._latest_cycle(operation.operation_id)
        self._assert_cycle_is_current(generation.generation_id, task.task_id, cycle)
        agent = str(call.arguments.get("agent", "")).strip()
        attestation = str(
            call.arguments.get(
                "attestation", call.arguments.get("independence_attestation", "")
            )
        ).strip()
        if not agent or not attestation:
            raise CommandRuleError(
                "VERIFIER_IDENTITY_REQUIRED",
                "inspect requires the exact verifier agent and independence attestation",
                http_status=400,
            )

        actor = self.session.scalar(
            select(wf.OperationActorFact)
            .where(
                wf.OperationActorFact.operation_id == operation.operation_id,
                wf.OperationActorFact.run_id == call.run_id,
                wf.OperationActorFact.owner_id == call.owner_id,
                wf.OperationActorFact.actor_role == "verification",
                wf.OperationActorFact.agent == agent,
            )
            .order_by(wf.OperationActorFact.recorded_at.desc())
            .limit(1)
        )
        if actor is None:
            raise CommandRuleError(
                "VERIFICATION_START_REQUIRED",
                "inspect requires the exact verifier occurrence created by Verification start",
            )
        lease = self.session.scalar(
            select(wf.ServiceLease)
            .where(
                wf.ServiceLease.operation_id == operation.operation_id,
                wf.ServiceLease.run_id == call.run_id,
                wf.ServiceLease.owner_id == call.owner_id,
                wf.ServiceLease.actor_role == "verification",
                wf.ServiceLease.actor_attempt_sequence
                == actor.actor_attempt_sequence,
                wf.ServiceLease.verification_cycle_id == cycle.cycle_id,
                wf.ServiceLease.state == "active",
            )
            .order_by(wf.ServiceLease.issued_at.desc())
            .limit(1)
        )
        lease_expiry = lease.expires_at if lease is not None else None
        if (
            lease_expiry is not None
            and lease_expiry.tzinfo is None
            and call.now.tzinfo is not None
        ):
            lease_expiry = lease_expiry.replace(tzinfo=call.now.tzinfo)
        if lease is None or lease_expiry is None or lease_expiry <= call.now:
            raise CommandRuleError(
                "VERIFICATION_LEASE_REQUIRED",
                "inspect requires the exact active Verification lease for this cycle",
            )

        start_attestation = None
        steps = self.session.scalars(
            select(wf.OperationStep)
            .where(wf.OperationStep.operation_id == operation.operation_id)
            .order_by(wf.OperationStep.step_sequence.desc())
        ).all()
        for step in steps:
            evidence = dict(step.evidence or {})
            if (
                evidence.get("cycle_id") == str(cycle.cycle_id)
                and evidence.get("actor_fact_id") == str(actor.actor_fact_id)
                and evidence.get("lease_id") == str(lease.lease_id)
            ):
                start_attestation = str(
                    evidence.get("independence_attestation") or ""
                ).strip()
                break
        if not start_attestation or attestation != start_attestation:
            raise CommandRuleError(
                "VERIFIER_ATTESTATION_MISMATCH",
                "inspect must repeat the exact attestation bound by Verification start",
            )

        reviewed = self.session.get(
            models.ContentVersion, cycle.reviewed_content_version_id
        )
        if reviewed is None:
            raise CommandRuleError(
                "REVIEWED_CONTENT_MISSING", "reviewed content version is missing"
            )
        parse_canonical_document(
            title=reviewed.title,
            body=reviewed.body,
            expected_status="pending-verification",
            expected_schema_version=binding.schema_release,
        )

        existing_inspection = self.session.scalar(
            select(wf.VerificationInspectionOccurrence)
            .where(
                wf.VerificationInspectionOccurrence.cycle_id == cycle.cycle_id,
                wf.VerificationInspectionOccurrence.reviewed_content_version_id
                == reviewed.content_version_id,
                wf.VerificationInspectionOccurrence.verifier_actor_fact_id
                == actor.actor_fact_id,
                wf.VerificationInspectionOccurrence.placement_version
                == self.workflow.repo.assert_task_fence(
                    execution.execution_id
                ).dish_version,
            )
            .limit(1)
        )
        if existing_inspection is not None:
            operation.persisted_actions = ["approve", "reject"]
            operation.operation_revision += 1
            return {
                "inspection_id": str(existing_inspection.inspection_id),
                "cycle_id": str(cycle.cycle_id),
                "lease_id": str(lease.lease_id),
                "reviewed_content_version_id": str(reviewed.content_version_id),
                "reviewed_identity": reviewed.content_identity,
                "inspection_reused": True,
            }

        inspection = self.workflow.record_inspection(
            inspection_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            cycle_id=cycle.cycle_id,
            actor_fact_id=actor.actor_fact_id,
            verifier_run_id=call.run_id,
            attestation=attestation,
            inspected_at=call.now,
        )
        operation.persisted_actions = ["approve", "reject"]
        operation.operation_revision += 1
        return {
            "inspection_id": str(inspection.inspection_id),
            "cycle_id": str(cycle.cycle_id),
            "lease_id": str(lease.lease_id),
            "reviewed_content_version_id": str(reviewed.content_version_id),
            "reviewed_identity": reviewed.content_identity,
        }

    def _approve(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        cycle = self._latest_cycle(operation.operation_id)
        self._assert_cycle_is_current(generation.generation_id, task.task_id, cycle)
        inspection, actor = self._exact_verifier_inspection(call, cycle)

        agent = str(call.arguments.get("agent", "")).strip()
        model = str(call.arguments.get("model", "")).strip()
        correction = call.arguments.get("correction")
        reviewed_identity = call.arguments.get("reviewed_identity")
        if not agent or not model:
            raise CommandRuleError(
                "VERIFIER_MODEL_REQUIRED",
                "approve requires the exact verifier agent and self-reported model",
                http_status=400,
            )
        if correction not in {"none", "small"}:
            raise CommandRuleError(
                "INVALID_CORRECTION_CLASS",
                "correction is required and must be none or small",
                http_status=400,
            )
        if reviewed_identity is None:
            raise CommandRuleError(
                "REVIEWED_IDENTITY_REQUIRED",
                "approve requires the exact inspected content identity",
                http_status=400,
            )
        if call.arguments.get("semantic_review_complete") is not True:
            raise CommandRuleError(
                "SEMANTIC_REVIEW_REQUIRED",
                "semantic_review_complete must be true",
                http_status=400,
            )
        if call.arguments.get("provenance_complete") is not True:
            raise CommandRuleError(
                "PROVENANCE_REVIEW_REQUIRED",
                "provenance_complete must be true",
                http_status=400,
            )

        reviewed = self.session.get(models.ContentVersion, cycle.reviewed_content_version_id)
        if reviewed is None:
            raise CommandRuleError(
                "REVIEWED_CONTENT_MISSING", "reviewed content version is missing"
            )
        if str(reviewed_identity) != reviewed.content_identity:
            raise CommandRuleError(
                "REVIEWED_IDENTITY_MISMATCH",
                "the supplied reviewed identity does not match the inspected occurrence",
            )
        reviewed_parts = parse_canonical_document(
            title=reviewed.title,
            body=reviewed.body,
            expected_status="pending-verification",
            expected_schema_version=binding.schema_release,
        )

        source_parts = reviewed_parts
        if correction == "small":
            file_text = call.arguments.get("file_text")
            if file_text is None:
                raise CommandRuleError(
                    "SMALL_CORRECTION_CONTENT_REQUIRED",
                    "small correction requires a complete canonical file_text",
                    http_status=400,
                )
            source_parts = _validate_submitted_candidate(
                parse_canonical_document,
                file_text=str(file_text),
                expected_status="pending-verification",
                expected_schema_version=binding.schema_release,
            )
            candidate_identity = content_identity(source_parts.title, source_parts.body)
            if candidate_identity == reviewed.content_identity:
                raise CommandRuleError(
                    "SMALL_CORRECTION_REQUIRED",
                    "small correction must create a distinct canonical candidate",
                )
            _require_small_correction_scope(
                reviewed_parts.document,
                source_parts.document,
                governed_change_fields=tuple(
                    str(value).strip()
                    for value in (call.arguments.get("governed_change_fields") or ())
                    if str(value).strip()
                ),
            )

        signed_parts = ready_document(
            source_parts.document,
            agent=agent,
            model=model,
            at=call.now,
        )
        signed_version_id = self._activate_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            binding_id=binding.binding_id,
            execution_id=execution.execution_id,
            title=signed_parts.title,
            body=signed_parts.body,
            predecessor_content_version_id=reviewed.content_version_id,
            at=call.now,
        )
        self._finalize_scalar_mutations()
        if correction == "small":
            self.session.add(
                wf.VerificationCorrection(
                    correction_id=self.uuid_factory(),
                    cycle_id=cycle.cycle_id,
                    source_content_version_id=cycle.reviewed_content_version_id,
                    corrected_content_version_id=signed_version_id,
                    correction_class="small",
                    reason=str(
                        call.arguments.get("reason", "exact Small correction")
                    ),
                    command_execution_id=execution.execution_id,
                    recorded_at=call.now,
                )
            )
            self.session.flush()

        signoff = self.workflow.signoff_verification(
            signoff_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            cycle_id=cycle.cycle_id,
            inspection_id=inspection.inspection_id,
            signed_content_version_id=signed_version_id,
            signoff_kind="direct",
            signed_at=call.now,
        )
        self._release_verifier_lease(
            call=call, execution=execution, cycle=cycle, actor=actor, reason="verification approved"
        )
        operation.phase = "await_submission"
        operation.persisted_actions = ["submit"]
        operation.operation_revision += 1
        projection_id = self._project(
            generation.generation_id,
            execution.execution_id,
            task.task_id,
            "update_task_document",
            {"content_version_id": str(signed_version_id)},
            call.now,
        )
        return {
            "signoff_id": str(signoff.signoff_id),
            "cycle_id": str(cycle.cycle_id),
            "signed_content_version_id": str(signed_version_id),
            "correction": correction,
            "projection_event_id": projection_id,
        }

    def _hold_reject(self, call, generation, _binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        route = str(call.arguments.get("route", "")).replace("_", "-").strip()
        if route != "evidence":
            raise CommandRuleError(
                "INVALID_REJECTION_ROUTE",
                "hold-reject supports only the pre-construction evidence route",
                http_status=400,
            )
        reason = str(call.arguments.get("reason", "")).strip()
        if not reason:
            raise CommandRuleError(
                "REJECTION_REASON_REQUIRED",
                "hold-reject requires a non-blank reason",
                http_status=400,
            )
        resume_status = str(call.arguments.get("resume_status", "")).strip()
        if resume_status != "pending-research":
            raise CommandRuleError(
                "INVALID_RESUME_STATUS",
                "pre-construction Evidence holds must resume to pending-research",
                http_status=400,
            )
        forbidden = sorted(
            key
            for key in (
                "file_text",
                "file_path",
                "model",
                "independence_attestation",
                "reviewed_identity",
                "correction",
            )
            if call.arguments.get(key) not in {None, ""}
        )
        if forbidden:
            raise CommandRuleError(
                "PRECONSTRUCTION_CANDIDATE_UNEXPECTED",
                "hold-reject cannot carry candidate or Verification-only fields",
                http_status=400,
                data={"unexpected": forbidden},
            )
        self.workflow.repo.assert_task_fence(execution.execution_id)
        self.workflow.repo.assert_operation_fence(execution.execution_id)
        baseline_content_version_id = self._current_content_version_id(
            generation.generation_id, task.task_id
        )
        hold = self.workflow.open_evidence_hold(
            hold_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            operation_id=operation.operation_id,
            baseline_content_version_id=baseline_content_version_id,
            reason=reason,
            opened_at=call.now,
            cycle_id=None,
        )
        operation.phase = "held_evidence"
        operation.persisted_actions = ["supply-evidence"]
        operation.operation_revision += 1
        return {
            "operation_id": str(operation.operation_id),
            "route": "evidence",
            "resume_status": "pending-research",
            "hold_id": str(hold.hold_id),
            "baseline_content_version_id": str(baseline_content_version_id),
            "cycle_id": None,
        }

    def _reject(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        cycle = self._latest_cycle(operation.operation_id)
        self._assert_cycle_is_current(generation.generation_id, task.task_id, cycle)
        _inspection, actor = self._exact_verifier_inspection(call, cycle)
        route = str(call.arguments.get("route", "large")).replace("_", "-")
        if route.strip().lower() == "evidence":
            raise CommandRuleError(
                "INVALID_REJECTION_ROUTE",
                NO_EVIDENCE_HOLD_MESSAGE,
                http_status=400,
            )
        if route != "large":
            raise CommandRuleError(
                "INVALID_REJECTION_ROUTE",
                "route must be large",
                http_status=400,
            )
        reason = str(call.arguments.get("reason", "")).strip()
        if not reason:
            raise CommandRuleError(
                "REJECTION_REASON_REQUIRED",
                "reject requires a non-blank reason",
                http_status=400,
            )
        reviewed = self.session.get(models.ContentVersion, cycle.reviewed_content_version_id)
        if reviewed is None:
            raise CommandRuleError(
                "REVIEWED_CONTENT_MISSING", "reviewed content version is missing"
            )
        reviewed_parts = parse_canonical_document(
            title=reviewed.title,
            body=reviewed.body,
            expected_status="pending-verification",
            expected_schema_version=binding.schema_release,
        )

        verification_hold = False
        cycle.lifecycle = "rejected"
        cycle.outcome = "verification-hold" if verification_hold else "rejected"
        cycle.terminal_at = call.now
        if route == "large":
            file_text = call.arguments.get("file_text")
            if file_text is None:
                raise CommandRuleError(
                    "LARGE_CORRECTION_CONTENT_REQUIRED",
                    "large rejection requires a complete canonical file_text",
                    http_status=400,
                )
            corrected = parse_canonical_document(
                file_text=str(file_text),
                expected_status="pending-verification",
                expected_schema_version=binding.schema_release,
            )
            corrected_state = dict(corrected.document.state.values)
            corrected_state["Researched by"] = reviewed_parts.document.state.values[
                "Researched by"
            ]
            corrected = render_parts(
                dataclasses.replace(
                    corrected.document,
                    state=TaskState(corrected_state),
                )
            )
            identity = content_identity(corrected.title, corrected.body)
            if identity == reviewed.content_identity:
                raise CommandRuleError(
                    "LARGE_CORRECTION_REQUIRED",
                    "large rejection must create a distinct canonical candidate",
                )
            declared = {
                str(value).strip()
                for value in (call.arguments.get("governed_change_fields") or ())
                if str(value).strip()
            }
            unknown = sorted(declared - set(GOVERNED_FIELDS))
            if unknown:
                raise CommandRuleError(
                    "INVALID_ARGUMENT",
                    "governed_change_fields contains unsupported field names",
                    http_status=400,
                    data={
                        "rule": "governed_change_field_invalid",
                        "unsupported": unknown,
                        "allowed": list(GOVERNED_FIELDS),
                    },
                )
            try:
                validate_semantic_proposal(
                    reviewed_parts.document, corrected.document
                )
                newly_attributed = agent_attested_decision_appends(
                    reviewed_parts.document, corrected.document
                )
                attested = (
                    newly_attributed if "Decisions" in declared else ()
                )
                required_changes = governed_changes_requiring_authorization(
                    reviewed_parts.document,
                    corrected.document,
                    agent_attested_decisions=attested,
                )
            except DishRuleError as exc:
                raise CommandRuleError(
                    str(exc.code),
                    str(exc),
                    http_status=409,
                    data=dict(getattr(exc, "details", {}) or {}),
                ) from exc

            if "Decisions" in declared and not newly_attributed:
                raise CommandRuleError(
                    "INVALID_ARGUMENT",
                    "Decisions attestation requires a newly appended Marco Decision",
                    http_status=400,
                    data={"rule": "decision_attestation_not_applicable"},
                )
            if newly_attributed and "Decisions" not in declared:
                raise CommandRuleError(
                    "CONFIRMATION_REQUIRED",
                    "an appended Marco Decision requires explicit conversation attestation",
                    data={
                        "rule": "decision_attestation_required",
                        "appended_decisions": list(newly_attributed),
                        "required_governed_change_field": "Decisions",
                        "fresh_request_id": True,
                    },
                )

            required_fields = {change.field for change in required_changes}
            if required_fields:
                unsupported = sorted(required_fields - set(GOVERNED_FIELDS[:8]))
                if unsupported:
                    raise CommandRuleError(
                        "GOVERNED_AUTHORIZATION_REQUIRED",
                        "existing Decision history and provenance cannot be changed by chat attestation",
                        data={
                            "required_authorizations": [
                                {
                                    "field": change.field,
                                    "before": _json_safe(change.before),
                                    "after": _json_safe(change.after),
                                }
                                for change in required_changes
                            ],
                            "unsupported_chat_fields": unsupported,
                        },
                    )
                if not newly_attributed:
                    raise CommandRuleError(
                        "CONFIRMATION_REQUIRED",
                        "Marco must settle these governed changes in chat before the Large correction is applied",
                        data={
                            "rule": "marco_chat_decision_required",
                            "required_governed_fields": sorted(required_fields),
                            "instruction": (
                                "Return the concrete choice to Marco (or to the parent when child-dispatched). "
                                "Then append his answer as a Human — Marco: Decision and retry with Decisions "
                                "plus every changed governed field in governed_change_fields."
                            ),
                            "fresh_request_id": True,
                        },
                    )
                missing = sorted(required_fields - declared)
                if missing:
                    raise CommandRuleError(
                        "GOVERNED_CHANGE_FIELDS_INCOMPLETE",
                        "governed_change_fields must name every governed field changed by Marco's choice",
                        http_status=409,
                        data={"missing_fields": missing},
                    )

            target_parts = corrected
            version_id = self._activate_document(
                generation_id=generation.generation_id,
                task_id=task.task_id,
                binding_id=binding.binding_id,
                execution_id=execution.execution_id,
                title=target_parts.title,
                body=target_parts.body,
                predecessor_content_version_id=reviewed.content_version_id,
                at=call.now,
            )
            self._finalize_scalar_mutations()
            self.session.add(
                wf.VerificationCorrection(
                    correction_id=self.uuid_factory(),
                    cycle_id=cycle.cycle_id,
                    source_content_version_id=cycle.reviewed_content_version_id,
                    corrected_content_version_id=version_id,
                    correction_class="large",
                    reason=reason,
                    command_execution_id=execution.execution_id,
                    recorded_at=call.now,
                )
            )
            self.session.flush()
            next_cycle = None
            if verification_hold:
                operation.phase = "verification_hold"
                operation.persisted_actions = ["reopen"]
            else:
                next_cycle = self.workflow.open_verification_cycle(
                    cycle_id=self.uuid_factory(),
                    execution_id=execution.execution_id,
                    operation_id=operation.operation_id,
                    reviewed_content_version_id=version_id,
                    created_at=call.now,
                )
                operation.phase = "await_verification"
                operation.persisted_actions = ["inspect"]
            projection_id = self._project(
                generation.generation_id,
                execution.execution_id,
                task.task_id,
                "update_task_document",
                {"content_version_id": str(version_id)},
                call.now,
            )
            result = {
                "route": "large",
                "corrected_content_version_id": str(version_id),
                "new_cycle_id": str(next_cycle.cycle_id) if next_cycle else None,
                "verification_hold": verification_hold,
                "projection_event_id": projection_id,
            }
        result["cycle_id"] = str(cycle.cycle_id)
        self._release_verifier_lease(
            call=call, execution=execution, cycle=cycle, actor=actor, reason=f"verification rejected: {route}"
        )
        operation.operation_revision += 1
        return result

    def _apply_semantic_proposal(
        self, call, generation, binding, execution, task, operation
    ) -> dict[str, Any]:
        assert task is not None and operation is not None
        proposal_id = call.arguments.get("proposal_id")
        if proposal_id is None:
            raise CommandRuleError(
                "PROPOSAL_ID_REQUIRED",
                "apply-proposal requires proposal_id",
                http_status=400,
            )
        requirement = self._semantic_proposal_requirement(
            str(proposal_id), lock=True
        )
        if (
            requirement.generation_id != generation.generation_id
            or requirement.task_id != task.task_id
            or requirement.operation_id != operation.operation_id
        ):
            raise CommandRuleError(
                "SEMANTIC_PROPOSAL_STALE",
                "proposal no longer matches the exact task and operation",
            )
        payload, candidate, required = self._validate_semantic_proposal_requirement(
            requirement
        )
        grants = self._available_semantic_proposal_grants(requirement, required)
        if len(grants) != len(required):
            raise CommandRuleError(
                "GOVERNED_AUTHORIZATION_REQUIRED",
                "proposal is not yet authorized for every exact governed change",
                data={"required_authorizations": required},
            )
        reservations: list[tuple[uuid.UUID, uuid.UUID]] = []
        for grant, _state in grants:
            token = self.uuid_factory()
            self.workflow.reserve_marco_authorization(
                grant_id=grant.grant_id,
                reservation_token=token,
                execution_id=execution.execution_id,
                reserved_at=call.now,
            )
            reservations.append((grant.grant_id, token))

        candidate_version_id = self._activate_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            binding_id=binding.binding_id,
            execution_id=execution.execution_id,
            title=candidate.title,
            body=candidate.body,
            predecessor_content_version_id=requirement.baseline_content_version_id,
            at=call.now,
        )
        self._finalize_scalar_mutations()
        source_cycle = self.session.get(wf.VerificationCycle, requirement.cycle_id)
        if (
            source_cycle is None
            or source_cycle.operation_id != operation.operation_id
            or source_cycle.lifecycle != "rejected"
        ):
            raise CommandRuleError(
                "SEMANTIC_PROPOSAL_STALE",
                "proposal source Verification cycle is no longer the rejected source occurrence",
            )
        self.session.add(
            wf.VerificationCorrection(
                correction_id=self.uuid_factory(),
                cycle_id=source_cycle.cycle_id,
                source_content_version_id=requirement.baseline_content_version_id,
                corrected_content_version_id=candidate_version_id,
                correction_class="large",
                reason=str(payload.get("reason") or "approved semantic proposal"),
                command_execution_id=execution.execution_id,
                recorded_at=call.now,
            )
        )
        next_cycle = self.workflow.open_verification_cycle(
            cycle_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            operation_id=operation.operation_id,
            reviewed_content_version_id=candidate_version_id,
            created_at=call.now,
        )
        requirement.state = "decided"
        requirement.terminal_at = call.now
        operation.phase = "await_verification"
        operation.persisted_actions = ["inspect"]
        operation.operation_revision += 1
        projection_id = self._project(
            generation.generation_id,
            execution.execution_id,
            task.task_id,
            "update_task_document",
            {"content_version_id": str(candidate_version_id)},
            call.now,
        )
        for grant_id, token in reservations:
            self.workflow.consume_marco_authorization(
                grant_id=grant_id,
                reservation_token=token,
                execution_id=execution.execution_id,
                bound_result_id=candidate_version_id,
                consumed_at=call.now,
            )
        self.session.add(
            wf.GovernedAuditEvent(
                audit_event_id=self.uuid_factory(),
                generation_id=generation.generation_id,
                request_id=execution.request_id,
                command_execution_id=execution.execution_id,
                task_id=task.task_id,
                operation_id=operation.operation_id,
                event_type="semantic_proposal_applied",
                actor=call.owner_id,
                payload={
                    "proposal_id": str(requirement.requirement_id),
                    "candidate_content_version_id": str(candidate_version_id),
                    "candidate_identity": payload["candidate"]["identity"],
                    "source_cycle_id": str(source_cycle.cycle_id),
                    "new_cycle_id": str(next_cycle.cycle_id),
                    "agent": call.arguments.get("agent"),
                    "model": call.arguments.get("model"),
                    "authorization_grant_ids": [
                        str(grant_id) for grant_id, _token in reservations
                    ],
                },
                occurred_at=call.now,
            )
        )
        return {
            "proposal_id": str(requirement.requirement_id),
            "dish_id": str(task.task_id),
            "operation_id": str(operation.operation_id),
            "corrected_content_version_id": str(candidate_version_id),
            "candidate_identity": payload["candidate"]["identity"],
            "new_cycle_id": str(next_cycle.cycle_id),
            "projection_event_id": projection_id,
            "authorization_grant_ids": [
                str(grant_id) for grant_id, _token in reservations
            ],
        }

    def _submit(self, call, generation, _binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        forbidden = {
            key: call.arguments[key]
            for key in ("destination_section_id", "destination_section_gid")
            if key in call.arguments
        }
        if forbidden:
            raise CommandRuleError(
                "UNEXPECTED_DESTINATION_ARGUMENT",
                "submit destination is derived exclusively from the signed document",
                http_status=400,
                data={"unexpected": sorted(forbidden)},
            )
        cycle = self._latest_cycle(operation.operation_id)
        signoff = self.session.scalar(
            select(wf.VerificationSignoff).where(
                wf.VerificationSignoff.cycle_id == cycle.cycle_id
            )
        )
        state = self.session.get(models.DishState, (generation.generation_id, task.task_id))
        if (
            cycle.lifecycle != "approved"
            or signoff is None
            or state is None
            or signoff.signed_content_version_id != state.current_content_version_id
        ):
            raise CommandRuleError(
                "SIGNED_STATE_REQUIRED",
                "submit requires the exact approved current content occurrence",
            )
        inspection = self.session.get(
            wf.VerificationInspectionOccurrence, signoff.inspection_id
        )
        if (
            inspection is None
            or inspection.cycle_id != cycle.cycle_id
            or signoff.verifier_actor_fact_id != inspection.verifier_actor_fact_id
        ):
            raise CommandRuleError(
                "SIGNOFF_LINEAGE_INVALID", "submit signoff lineage is incomplete"
            )
        signed = self.session.get(models.ContentVersion, state.current_content_version_id)
        if signed is None:
            raise CommandRuleError(
                "SIGNED_CONTENT_MISSING", "signed content occurrence is missing"
            )
        signed_parts = parse_canonical_document(
            title=signed.title, body=signed.body, expected_status="ready"
        )
        destination_value = signed_parts.document.planning_brief.values[
            "Destination section"
        ]
        destination_reference = (
            destination_section_id(signed_parts.document)
            if NATIVE_DESTINATION_RE.fullmatch(destination_value)
            else destination_gid(signed_parts.document)
        )
        section = self.reads.resolve_section(destination_reference)
        self._set_placement(
            generation.generation_id,
            task.task_id,
            section.section_id,
            execution.execution_id,
            call.now,
        )
        operation.lifecycle = "completed"
        operation.phase = "completed"
        operation.terminal_outcome = "submitted"
        operation.terminal_at = call.now
        operation.operation_revision += 1
        projection_id = self._project(
            generation.generation_id,
            execution.execution_id,
            task.task_id,
            "move_task",
            {
                "destination_section_id": str(section.section_id),
                "signed_content_version_id": str(signed.content_version_id),
            },
            call.now,
        )
        return {
            "operation_id": str(operation.operation_id),
            "destination_section_id": str(section.section_id),
            "signed_content_version_id": str(signed.content_version_id),
            "projection_event_id": projection_id,
        }

    def _renew_lease(self, call, _generation, _binding, execution, _task, operation) -> dict[str, Any]:
        lease_ref = call.arguments.get("lease_id")
        lease = self.session.get(wf.ServiceLease, uuid.UUID(str(lease_ref))) if lease_ref else self.session.scalar(select(wf.ServiceLease).where(wf.ServiceLease.operation_id == operation.operation_id, wf.ServiceLease.state == "active"))
        if lease is None:
            raise CommandRuleError("ACTIVE_LEASE_REQUIRED", "no active lease")
        row = self.workflow.renew_lease(lease_id=lease.lease_id, execution_id=execution.execution_id, run_id=call.run_id, owner_id=call.owner_id, now=call.now, new_expiry=call.now + self.lease_duration)
        return {"lease_id": str(row.lease_id), "expires_at": row.expires_at.isoformat(), "lease_revision": row.lease_revision}

    def _projection_only(self, call, _generation, _binding, _execution, task, _operation) -> dict[str, Any]:
        attempt_id = call.arguments.get("attempt_id")
        if not attempt_id:
            raise CommandRuleError("PROJECTION_ATTEMPT_REQUIRED", "attempt_id is required", http_status=400)
        try:
            result = self.projection_recorder.recover(
                attempt_id=uuid.UUID(str(attempt_id)),
                route=call.command_name,
                arguments=dict(call.arguments),
                actor=call.owner_id,
                recovered_at=call.now,
                expected_task_id=task.task_id if task is not None else None,
            )
        except ValueError as exc:
            raise CommandRuleError("PROJECTION_RECOVERY_REJECTED", str(exc)) from exc
        return dict(result)

    def _discard(self, call, generation, _binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        self.workflow.repo.assert_task_fence(execution.execution_id)
        self.workflow.repo.assert_operation_fence(execution.execution_id)
        if operation.lifecycle != "open":
            raise CommandRuleError("OPEN_OPERATION_REQUIRED", "discard requires an open operation")
        steps = int(self.session.scalar(select(func.count()).select_from(wf.OperationStep).where(wf.OperationStep.operation_id == operation.operation_id)) or 0)
        creation_fence = self.session.get(wf.TaskExecutionFence, operation.creation_execution_id)
        state = self.session.get(models.DishState, (generation.generation_id, task.task_id))
        membership = self.session.get(models.TaskMembershipHead, (generation.generation_id, task.task_id))
        if creation_fence is None or state is None or membership is None:
            raise CommandRuleError("OPERATION_BASELINE_MISSING", "discard requires the immutable pre-operation baseline")
        baseline_matches = (
            state.dish_version == creation_fence.expected_dish_version
            and membership.membership_revision == creation_fence.expected_membership_revision
        )
        prior_execution_rows = list(
            self.session.execute(
                select(wf.CommandExecution, wf.ServiceRequestOutcome)
                .join(
                    wf.ServiceRequestOutcome,
                    wf.ServiceRequestOutcome.request_id
                    == wf.CommandExecution.request_id,
                )
                .where(
                    wf.CommandExecution.operation_id == operation.operation_id,
                    wf.CommandExecution.execution_id.notin_(
                        [operation.creation_execution_id, execution.execution_id]
                    ),
                )
            )
        )
        prior_executions = int(
            self.session.scalar(
                select(func.count())
                .select_from(wf.CommandExecution)
                .where(
                    wf.CommandExecution.operation_id == operation.operation_id,
                    wf.CommandExecution.execution_id.notin_(
                        [operation.creation_execution_id, execution.execution_id]
                    ),
                )
            )
            or 0
        )
        failed_validation_prepares = all(
            prior.command_name == "prepare"
            and prior.status == "failed"
            and outcome.outcome_class == "rule_error"
            and outcome.result_code in {
                "VALIDATION_FAILED", "RESEARCH_PROTOCOL_PASSWORD_REQUIRED",
                "RESEARCH_PROTOCOL_UNAVAILABLE", "CHANGE_INTENT_MISSING",
            }
            and outcome.immutable_success is False
            for prior, outcome in prior_execution_rows
        ) and len(prior_execution_rows) == prior_executions
        harmless_prior_executions = prior_executions == 0 or (
            operation.phase == "prepare_required" and failed_validation_prepares
        )
        projection_events = int(self.session.scalar(select(func.count()).select_from(projection.ProjectionOutboxEvent).join(wf.CommandExecution, wf.CommandExecution.execution_id == projection.ProjectionOutboxEvent.command_execution_id).where(wf.CommandExecution.operation_id == operation.operation_id)) or 0)
        if steps or not harmless_prior_executions or projection_events or not baseline_matches or operation.operation_revision != 1:
            raise CommandRuleError(
                "OPERATION_NOT_PROVABLY_UNAPPLIED",
                "operation has workflow progress, external-effect intent, or baseline drift",
                data={
                    "steps": steps,
                    "prior_executions": prior_executions,
                    "failed_validation_prepares": len(prior_execution_rows)
                    if failed_validation_prepares
                    else 0,
                    "projection_events": projection_events,
                    "baseline_matches": baseline_matches,
                },
            )
        lease = self.session.scalar(select(wf.ServiceLease).where(wf.ServiceLease.operation_id == operation.operation_id, wf.ServiceLease.state == "active"))
        if lease is not None:
            self._terminalize_lease(lease, "released", execution, call.now, "operation discarded")
        operation.lifecycle = "cancelled_by_marco"
        operation.phase = "cancelled"
        operation.persisted_actions = []
        operation.terminal_outcome = "discarded"
        operation.terminal_at = call.now
        operation.operation_revision += 1
        return {
            "operation_id": str(operation.operation_id),
            "originating_request_id": str(operation.creation_request_id),
            "originating_execution_id": str(operation.creation_execution_id),
            "lifecycle": operation.lifecycle,
            "preserved_failed_prepare_attempts": len(prior_execution_rows),
        }

    def _assert_reclaim_successor_claimable(
        self, *, operation: wf.WorkflowOperation, call: CommandCall
    ) -> None:
        edge = self.session.scalar(
            select(wf.OperationSuccessionEdge).where(
                wf.OperationSuccessionEdge.successor_operation_id
                == operation.operation_id
            )
        )
        if edge is None:
            return
        attempt = self.session.get(wf.AbandonmentAttempt, edge.abandonment_id)
        if (
            attempt is not None
            and attempt.reason.startswith(_SAFE_RECLAIM_REASON_PREFIX)
            and attempt.source_owner_id == call.owner_id
            and attempt.source_run_id == call.run_id
        ):
            raise CommandRuleError(
                "SAFE_RECLAIM_SOURCE_RUN_FORBIDDEN",
                "the reclaimed source owner/run is permanently barred from claiming its successor",
            )

    def _copy_available_marco_authorizations(
        self,
        *,
        source_operation_id: uuid.UUID,
        successor_operation_id: uuid.UUID,
        task_id: uuid.UUID,
        generation_id: uuid.UUID,
        copied_at: datetime,
    ) -> list[str]:
        rows = list(
            self.session.execute(
                select(wf.MarcoAuthorizationGrant, wf.MarcoAuthorizationState)
                .join(
                    wf.MarcoAuthorizationState,
                    wf.MarcoAuthorizationState.grant_id
                    == wf.MarcoAuthorizationGrant.grant_id,
                )
                .where(
                    wf.MarcoAuthorizationGrant.generation_id == generation_id,
                    wf.MarcoAuthorizationGrant.task_id == task_id,
                    wf.MarcoAuthorizationGrant.operation_id == source_operation_id,
                    wf.MarcoAuthorizationState.state == "available",
                )
            ).all()
        )
        copied: list[str] = []
        for grant, _state in rows:
            new_id = self.uuid_factory()
            self.session.add(
                wf.MarcoAuthorizationGrant(
                    grant_id=new_id,
                    generation_id=generation_id,
                    task_id=task_id,
                    operation_id=successor_operation_id,
                    field_name=grant.field_name,
                    before_value=_json_safe(grant.before_value),
                    after_value=_json_safe(grant.after_value),
                    reason=grant.reason,
                    actor=grant.actor,
                    run_id=grant.run_id,
                    request_id=grant.request_id,
                    command_execution_id=grant.command_execution_id,
                    granted_at=grant.granted_at,
                )
            )
            self.session.add(
                wf.MarcoAuthorizationState(
                    grant_id=new_id,
                    state="available",
                    reservation_token=None,
                    reservation_request_id=None,
                    consumed_result_id=None,
                    authorization_revision=1,
                    updated_at=copied_at,
                )
            )
            copied.append(str(new_id))
        self.session.flush()
        return copied

    def _assert_safe_reclaimable(
        self,
        *,
        call: CommandCall,
        generation_id: uuid.UUID,
        task: models.DishTask,
        operation: wf.WorkflowOperation,
        lease: wf.ServiceLease,
        exclude_execution_id: uuid.UUID | None,
        allow_initial_cutover_bootstrap: bool = False,
    ) -> wf.VerificationCycle | None:
        """Evaluate the complete read/admission predicate for different-run reclaim."""

        if operation.generation_id != generation_id or operation.lifecycle != "open":
            raise CommandRuleError(
                "OPEN_OPERATION_REQUIRED",
                "safe-reclaim requires the exact open source operation",
            )
        if (
            lease is None
            or lease.generation_id != generation_id
            or lease.task_id != task.task_id
            or lease.operation_id != operation.operation_id
            or lease.lease_kind != "actor"
            or lease.run_id is None
            or lease.actor_attempt_sequence is None
        ):
            raise CommandRuleError(
                "SOURCE_LEASE_REQUIRED",
                "safe-reclaim requires the exact prior PostgreSQL actor lease for this operation",
            )
        if lease.run_id == call.run_id:
            raise CommandRuleError(
                "SAFE_RECLAIM_REQUIRES_DIFFERENT_RUN",
                "same-run recovery must use renew/recover lease; safe-reclaim is only for a different run",
            )
        lease_expiry = lease.expires_at
        if lease_expiry.tzinfo is None and call.now.tzinfo is not None:
            lease_expiry = lease_expiry.replace(tzinfo=call.now.tzinfo)
        if lease.state == "active" and lease_expiry > call.now:
            raise CommandRuleError(
                "SOURCE_LEASE_STILL_ACTIVE",
                "safe-reclaim requires the exact source lease to be released or expired",
            )
        caller_agent = str(call.arguments.get("agent", "")).strip()
        bootstrap_agent = (
            "marco"
            if call.principal_class == "admin"
            else caller_agent
            if caller_agent in {"claude", "gpt", "codex"}
            else None
        )
        caller_run = self.session.get(wf.ServiceRun, call.run_id)
        if caller_run is None and allow_initial_cutover_bootstrap:
            generation = self.session.get(models.AuthorityGeneration, generation_id)
            if (
                generation is None
                or generation.status != "active"
                or generation.creation_reason != "initial_cutover"
                or bootstrap_agent is None
            ):
                raise CommandRuleError(
                    "SAFE_RECLAIM_RUN_INACTIVE",
                    "fresh reclaim caller is not eligible for initial-cutover run bootstrap",
                )
        else:
            try:
                self.workflow.repo.require_active_run(
                    generation_id=generation_id,
                    run_id=call.run_id,
                    owner_id=call.owner_id,
                )
            except WorkflowAuthorityError as exc:
                raise CommandRuleError("SAFE_RECLAIM_RUN_INACTIVE", str(exc)) from exc
            if bootstrap_agent is None or caller_run.agent != bootstrap_agent:
                raise CommandRuleError(
                    "SAFE_RECLAIM_RUN_IDENTITY_MISMATCH",
                    "safe-reclaim caller agent does not match the registered run identity",
                )

        later_attempt = self.session.scalar(
            select(wf.ServiceLease.lease_id)
            .where(
                wf.ServiceLease.task_id == task.task_id,
                wf.ServiceLease.lease_kind == "actor",
                wf.ServiceLease.actor_attempt_sequence
                > lease.actor_attempt_sequence,
            )
            .limit(1)
        )
        if later_attempt is not None:
            raise CommandRuleError(
                "SAFE_RECLAIM_LATER_ATTEMPT_EXISTS",
                "a later actor attempt already exists; the source lease is no longer the reclaimable frontier",
            )
        if self.session.scalar(
            select(wf.OperationSuccessionEdge.succession_id)
            .where(
                wf.OperationSuccessionEdge.source_operation_id
                == operation.operation_id
            )
            .limit(1)
        ) is not None:
            raise CommandRuleError(
                "SAFE_RECLAIM_ALREADY_SUCCEEDED",
                "the source operation already has a durable successor",
            )
        if self.session.scalar(
            select(wf.AbandonmentAttempt.abandonment_id)
            .where(
                wf.AbandonmentAttempt.generation_id == generation_id,
                wf.AbandonmentAttempt.task_id == task.task_id,
                wf.AbandonmentAttempt.state.in_(
                    ("preparing", "published", "blocked", "reconciling")
                ),
            )
            .limit(1)
        ) is not None:
            raise CommandRuleError(
                "ABANDONMENT_FENCE_ACTIVE",
                "an abandonment/reclaim transition is already active for this Dish",
            )
        proposal_requirement = self.session.scalar(
            select(wf.HumanReviewRequirement)
            .where(
                wf.HumanReviewRequirement.operation_id == operation.operation_id,
                wf.HumanReviewRequirement.state == "open",
            )
            .limit(1)
        )
        if (
            proposal_requirement is not None
            and proposal_requirement.question.startswith(_SEMANTIC_PROPOSAL_PREFIX)
        ):
            raise CommandRuleError(
                "SEMANTIC_PROPOSAL_ACTIVE",
                "safe-reclaim cannot cross an unresolved governed semantic proposal",
            )
        unresolved_execution = self.session.scalar(
            select(wf.CommandExecution.execution_id).where(
                wf.CommandExecution.operation_id == operation.operation_id,
                wf.CommandExecution.status.in_(("pending", "claimed", "uncertain")),
                *(
                    (wf.CommandExecution.execution_id != exclude_execution_id,)
                    if exclude_execution_id is not None
                    else ()
                ),
            )
            .limit(1)
        )
        if unresolved_execution is not None:
            raise CommandRuleError(
                "SAFE_RECLAIM_EXECUTION_UNRESOLVED",
                "the source operation still has unresolved command execution authority",
            )
        unresolved_projection = self.session.scalar(
            select(projection.ProjectionAttempt.attempt_id)
            .join(
                projection.ProjectionOutboxEvent,
                projection.ProjectionOutboxEvent.projection_event_id
                == projection.ProjectionAttempt.projection_event_id,
            )
            .join(
                wf.CommandExecution,
                wf.CommandExecution.execution_id
                == projection.ProjectionOutboxEvent.command_execution_id,
            )
            .where(
                wf.CommandExecution.operation_id == operation.operation_id,
                projection.ProjectionAttempt.state.in_(
                    ("dispatched", "uncertain", "blocked")
                ),
            )
            .limit(1)
        )
        if unresolved_projection is not None:
            raise CommandRuleError(
                "SAFE_RECLAIM_EXTERNAL_EFFECT_UNRESOLVED",
                "the source operation has unresolved PostgreSQL projection/effect evidence",
            )
        try:
            self.workflow.repo.assert_operation_run_not_revoked(
                generation_id=generation_id,
                operation_id=operation.operation_id,
                owner_id=call.owner_id,
                run_id=call.run_id,
                lock_operation=False,
            )
        except WorkflowAuthorityError as exc:
            raise CommandRuleError(
                "SAFE_RECLAIM_RUN_REVOKED", str(exc)
            ) from exc

        source_cycle: wf.VerificationCycle | None = None
        if operation.phase == "prepare_required":
            if operation.kind not in {"planning", "initial", "change"}:
                raise CommandRuleError(
                    "SAFE_RECLAIM_STAGE_UNSUPPORTED",
                    "only connected Planning/Research clean-frontier operations are reclaimable before prepare",
                )
            creation_fence = self.session.get(
                wf.TaskExecutionFence, operation.creation_execution_id
            )
            state = self.session.get(models.DishState, (generation_id, task.task_id))
            membership = self.session.get(models.TaskMembershipHead, (generation_id, task.task_id))
            if creation_fence is None or state is None or membership is None:
                raise CommandRuleError(
                    "SAFE_RECLAIM_BASELINE_MISSING",
                    "clean-frontier PostgreSQL baseline evidence is incomplete",
                )
            baseline_matches = (
                state.dish_version == creation_fence.expected_dish_version
                and membership.membership_revision
                == creation_fence.expected_membership_revision
            )
            progressed_step = self.session.scalar(
                select(wf.OperationStep.step_id)
                .where(wf.OperationStep.operation_id == operation.operation_id)
                .limit(1)
            )
            if not baseline_matches or progressed_step is not None:
                raise CommandRuleError(
                    "SAFE_RECLAIM_NOT_CLEAN_FRONTIER",
                    "Planning/Research source has progressed or its canonical PostgreSQL baseline drifted",
                )
        elif operation.phase == "await_verification":
            source_cycle = self._latest_cycle(operation.operation_id)
            self._assert_cycle_is_current(
                generation_id, task.task_id, source_cycle
            )
            if (
                lease.actor_role != "verification"
                or lease.verification_cycle_id != source_cycle.cycle_id
            ):
                raise CommandRuleError(
                    "SAFE_RECLAIM_VERIFICATION_LEASE_MISMATCH",
                    "Verification reclaim requires the exact source cycle lease",
                )
            placement = self.session.get(
                models.DishState,
                (generation_id, task.task_id),
            )
            verification_section_id = self._section_for_role(
                generation_id,
                "verification_queue",
                missing_code="VERIFICATION_QUEUE_MISSING",
                missing_message="active Section authority has no Verification Queue",
            )
            if (
                placement is None
                or placement.section_id != verification_section_id
            ):
                raise CommandRuleError(
                    "SAFE_RECLAIM_NOT_CLEAN_FRONTIER",
                    "Verification source is no longer at the exact PostgreSQL Verification Queue frontier",
                )
        else:
            raise CommandRuleError(
                "SAFE_RECLAIM_NOT_CLEAN_FRONTIER",
                "safe-reclaim is allowed only at a clean pre-prepare or awaiting-Verification frontier",
            )
        return source_cycle

    def _safe_reclaim(
        self, call, generation, _binding, execution, task, operation
    ) -> dict[str, Any]:
        assert task is not None and operation is not None
        lease_id = call.arguments.get("lease_id")
        if not lease_id:
            raise CommandRuleError(
                "SOURCE_LEASE_REQUIRED",
                "safe-reclaim requires the exact prior actor lease",
                http_status=400,
            )
        try:
            lease_uuid = uuid.UUID(str(lease_id))
        except ValueError as exc:
            raise CommandRuleError(
                "INVALID_LEASE_ID", "lease identifier must be a UUID", http_status=400
            ) from exc
        lease = self.session.get(wf.ServiceLease, lease_uuid)
        if lease is None:
            raise CommandRuleError(
                "SOURCE_LEASE_REQUIRED",
                "safe-reclaim requires the exact prior PostgreSQL actor lease for this operation",
            )
        source_cycle = self._assert_safe_reclaimable(
            call=call,
            generation_id=generation.generation_id,
            task=task,
            operation=operation,
            lease=lease,
            exclude_execution_id=execution.execution_id,
        )

        attempt = self.workflow.begin_abandonment(
            abandonment_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            source_operation_id=operation.operation_id,
            source_lease_id=lease.lease_id,
            reason=(
                f"{_SAFE_RECLAIM_REASON_PREFIX} different-run recovery from "
                f"{lease.owner_id}/{lease.run_id} to {call.owner_id}/{call.run_id}"
            ),
            created_at=call.now,
            source_cycle_id=source_cycle.cycle_id if source_cycle else None,
        )
        source_operation_id = operation.operation_id
        operation.lifecycle = "abandoned"
        operation.terminal_outcome = "safe_reclaimed"
        operation.terminal_at = call.now
        operation.operation_revision += 1
        if source_cycle is not None:
            source_cycle.lifecycle = "abandoned"
            source_cycle.outcome = "safe_reclaimed"
            source_cycle.terminal_at = call.now
        if lease.state == "active":
            self._terminalize_lease(
                lease,
                "expired",
                execution,
                call.now,
                "safe-reclaim fenced expired source lease",
            )

        successor = self._publish_abandonment_successor(
            attempt, operation, execution, call.now
        )
        successor.persisted_actions = (
            ["inspect"] if source_cycle is not None else ["prepare"]
        )
        copied_grants = self._copy_available_marco_authorizations(
            source_operation_id=source_operation_id,
            successor_operation_id=successor.operation_id,
            task_id=task.task_id,
            generation_id=generation.generation_id,
            copied_at=call.now,
        )
        edge = self.session.scalar(
            select(wf.OperationSuccessionEdge).where(
                wf.OperationSuccessionEdge.abandonment_id == attempt.abandonment_id
            )
        )
        if edge is None:
            raise CommandRuleError(
                "SAFE_RECLAIM_SUCCESSOR_EVIDENCE_MISSING",
                "safe-reclaim successor edge was not durably published",
            )
        agent = str(call.arguments.get("agent", "")).strip()
        if source_cycle is None:
            action_arguments: dict[str, Any] = {
                "dish_id": str(task.task_id),
                "agent": agent,
                "kind": operation.kind,
                "prepared_operation_id": str(successor.operation_id),
            }
        else:
            if edge.prepared_cycle_id is None:
                raise CommandRuleError(
                    "SAFE_RECLAIM_SUCCESSOR_EVIDENCE_MISSING",
                    "Verification successor is missing its prepared cycle",
                )
            action_arguments = {
                "dish_id": str(task.task_id),
                "agent": agent,
                "kind": "verification",
                "target_operation_id": str(successor.operation_id),
                "target_cycle_id": str(edge.prepared_cycle_id),
            }
        return {
            "dish_id": str(task.task_id),
            "source_operation_id": str(source_operation_id),
            "source_lease_id": str(lease.lease_id),
            "successor_operation_id": str(successor.operation_id),
            "prepared_cycle_id": (
                str(edge.prepared_cycle_id) if edge.prepared_cycle_id else None
            ),
            "copied_authorization_grant_ids": copied_grants,
            "agent_action": {"command": "start", "arguments": action_arguments},
        }

    def _abandon(self, call, generation, _binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        lease_id = call.arguments.get("lease_id")
        if not lease_id:
            raise CommandRuleError("SOURCE_LEASE_REQUIRED", "abandonment requires the exact actor lease", http_status=400)
        lease = self.session.get(wf.ServiceLease, uuid.UUID(str(lease_id)))
        if lease is None or lease.operation_id != operation.operation_id or lease.state != "active":
            raise CommandRuleError("SOURCE_LEASE_REQUIRED", "abandonment requires the exact active actor lease")
        source_cycle = self.session.scalar(select(wf.VerificationCycle).where(wf.VerificationCycle.operation_id == operation.operation_id, wf.VerificationCycle.lifecycle == "open"))
        attempt = self.workflow.begin_abandonment(abandonment_id=self.uuid_factory(), execution_id=execution.execution_id, source_operation_id=operation.operation_id, source_lease_id=lease.lease_id, reason=str(call.arguments.get("reason", "permanent abandonment")), created_at=call.now, source_cycle_id=source_cycle.cycle_id if source_cycle else None)
        operation.lifecycle = "abandoned"
        operation.terminal_outcome = "abandoned"
        operation.terminal_at = call.now
        operation.operation_revision += 1
        self._terminalize_lease(lease, "released", execution, call.now, "operation abandoned")
        if operation.phase in {"prepare_required", "await_verification", "await_submission"}:
            successor = self._publish_abandonment_successor(attempt, operation, execution, call.now)
            return {"abandonment_id": str(attempt.abandonment_id), "state": attempt.state, "successor_operation_id": str(successor.operation_id)}
        attempt.state = "blocked"
        return {"abandonment_id": str(attempt.abandonment_id), "state": attempt.state, "required_action": "reconcile-abandonment"}

    def _reconcile_abandonment(self, call, _generation, _binding, execution, task, _operation) -> dict[str, Any]:
        assert task is not None
        attempt_id = call.arguments.get("abandonment_id")
        if not attempt_id:
            raise CommandRuleError("ABANDONMENT_ID_REQUIRED", "reconciliation requires an exact abandonment_id", http_status=400)
        attempt = self.session.get(wf.AbandonmentAttempt, uuid.UUID(str(attempt_id)))
        if attempt is None or attempt.task_id != task.task_id or attempt.state != "blocked":
            raise CommandRuleError("BLOCKED_ABANDONMENT_REQUIRED", "no exact blocked abandonment")
        if attempt.generation_id != execution.generation_id:
            raise CommandRuleError(
                "ABANDONMENT_GENERATION_MISMATCH",
                "abandonment belongs to a different authority generation",
            )
        source = self.session.get(wf.WorkflowOperation, attempt.source_operation_id)
        if source is None:
            raise CommandRuleError("SOURCE_OPERATION_REQUIRED", "abandonment source operation is missing")
        successor = self._publish_abandonment_successor(attempt, source, execution, call.now)
        return {"abandonment_id": str(attempt.abandonment_id), "state": attempt.state, "successor_operation_id": str(successor.operation_id)}

    def _complete_semantically(
        self, call, generation, _binding, execution, task, _operation
    ) -> dict[str, Any]:
        assert task is not None
        self.workflow.repo.assert_task_fence(execution.execution_id)
        current = self.session.get(
            models.DishState, (generation.generation_id, task.task_id)
        )
        if current is None:
            raise CommandRuleError(
                "COMPLETION_AUTHORITY_MISSING",
                "task completion authority is incomplete",
            )
        if current.completed:
            raise CommandRuleError(
                "TASK_NOT_ACTIVE", "Cooked requires an active Dish"
            )
        self._set_completion(
            generation.generation_id,
            task.task_id,
            True,
            "cooked",
            execution.execution_id,
            call.now,
        )
        data = {
            "dish_id": str(task.task_id),
            "task_id": str(task.task_id),
            "completed": True,
            "completion_reason": "cooked",
            "completion_state": "cooked",
        }
        return data

    def _archive(self, call, generation, _binding, execution, task, _operation) -> dict[str, Any]:
        assert task is not None
        self.workflow.repo.assert_task_fence(execution.execution_id)
        current = self.session.get(models.DishState, (generation.generation_id, task.task_id))
        if current is None:
            raise CommandRuleError("ARCHIVE_AUTHORITY_MISSING", "task archive authority is incomplete")
        if current.completed or current.archived_at is not None:
            raise CommandRuleError("TASK_NOT_ACTIVE", "Archive requires an active Dish")

        projection_count = ProjectionService(
            self.session, uuid_factory=self.uuid_factory
        ).terminalize_task_projection_for_archive(
            generation_id=generation.generation_id, task_id=task.task_id, at=call.now
        )
        counts = self.workflow.terminalize_task_for_archive(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            archive_execution_id=execution.execution_id,
            archive_request_id=call.request_id,
            actor=f"{call.owner_id}:{call.run_id}",
            at=call.now,
        )
        revocations = self.workflow.repo.revoke_generation_runs_for_task(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            archive_execution_id=execution.execution_id,
            revoked_at=call.now,
        )
        self._scalar_mutation(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            execution_id=execution.execution_id,
            at=call.now,
        ).archive()
        data = {
            "dish_id": str(task.task_id),
            "task_id": str(task.task_id),
            "completed": current.completed,
            "completion_reason": current.completion_reason,
            "completion_state": "archived",
            "terminalized": {**counts, "projection_events": projection_count, "runs": len(revocations)},
        }
        if call.principal_class == "admin":
            data.update(system_reason="admin_archive", authority_mode="postgresql")
        return data

    def _unarchive(self, call, generation, _binding, execution, task, _operation) -> dict[str, Any]:
        """Clear archive state only; pre-archive authority stays revoked."""
        assert task is not None
        self.workflow.repo.assert_task_fence(execution.execution_id)
        current = self.session.get(models.DishState, (generation.generation_id, task.task_id))
        if current is None:
            raise CommandRuleError("ARCHIVE_AUTHORITY_MISSING", "task archive authority is incomplete")
        if current.archived_at is None:
            raise CommandRuleError("TASK_NOT_ARCHIVED", "Unarchive requires an archived Dish")
        self._scalar_mutation(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            execution_id=execution.execution_id,
            at=call.now,
        ).unarchive()
        data = {
            "dish_id": str(task.task_id),
            "task_id": str(task.task_id),
            "completed": current.completed,
            "completion_reason": current.completion_reason,
            "completion_state": "active" if not current.completed else "completed",
            "section_id": None if current.section_id is None else str(current.section_id),
            "fresh_run_required": True,
            "agent_guidance": UNARCHIVE_FRESH_RUN_GUIDANCE,
        }
        if call.principal_class == "admin":
            data.update(system_reason="admin_unarchive", authority_mode="postgresql")
        return data

    def _reopen_planning(self, call, generation, _binding, execution, task, _operation) -> dict[str, Any]:
        assert task is not None
        self._set_completion(generation.generation_id, task.task_id, False, "reopen_planning", execution.execution_id, call.now)
        projection_id = self._project(generation.generation_id, execution.execution_id, task.task_id, "set_completion", {"completed": False}, call.now)
        return {"task_id": str(task.task_id), "completed": False, "projection_event_id": projection_id}

    def _adopt_legacy_verification(
        self, call, generation, binding, execution, task, _operation
    ) -> dict[str, Any]:
        """Create present-day Verification authority for one stranded import.

        This is deliberately not a Research replay.  It binds a new operation
        and cycle to the byte-identical current imported content and records
        the administrative adoption as current audit evidence.
        """
        assert task is not None
        state = self.workflow.repo.assert_task_fence(execution.execution_id)
        reason = str(call.arguments.get("reason") or "").strip()
        if not reason or len(reason) > 4000:
            raise CommandRuleError(
                "INVALID_ARGUMENT",
                "adoption reason must contain 1 to 4000 characters",
                http_status=400,
            )

        blockers: dict[str, Any] = {}
        if task.existence_state != "ordinary" or task.creation_route != "import":
            blockers["task_provenance"] = {
                "existence_state": task.existence_state,
                "creation_route": task.creation_route,
            }
        if state.completed or state.archived_at is not None:
            blockers["task_state"] = "archived" if state.archived_at else "completed"

        version = self.session.get(models.ContentVersion, state.current_content_version_id)
        if (
            version is None
            or version.task_id != task.task_id
            or version.generation_id != generation.generation_id
            or version.creator_route != "import"
            or version.import_run_id is None
        ):
            blockers["content_provenance"] = "current_content_is_not_imported"
        elif version.contract_binding_id != binding.binding_id:
            blockers["contract_binding"] = "current_content_uses_another_contract"
        else:
            try:
                parsed = parse_canonical_document(title=version.title, body=version.body)
            except CanonicalDocumentError:
                blockers["document"] = "current_content_is_not_structurally_valid"
            else:
                if parsed.document.state.values.get("Status") != "pending-verification":
                    blockers["document_status"] = parsed.document.state.values.get("Status")

        catalog_entry = None
        if state.catalog_version_id is not None:
            catalog_entry = self.session.get(
                models.SectionCatalogEntry,
                (state.catalog_version_id, state.section_id),
            )
        if catalog_entry is None or catalog_entry.workflow_role != "verification_queue":
            blockers["placement"] = "not_in_verification_queue"
        active_membership = self.session.scalar(
            select(models.CurrentTaskProjectMembership.project_id).where(
                models.CurrentTaskProjectMembership.generation_id
                == generation.generation_id,
                models.CurrentTaskProjectMembership.task_id == task.task_id,
                models.CurrentTaskProjectMembership.is_member.is_(True),
            )
        )
        if active_membership is None:
            blockers["membership"] = "no_active_project_membership"

        open_operation_id = self.session.scalar(
            select(wf.WorkflowOperation.operation_id).where(
                wf.WorkflowOperation.generation_id == generation.generation_id,
                wf.WorkflowOperation.task_id == task.task_id,
                wf.WorkflowOperation.lifecycle == "open",
            )
        )
        if open_operation_id is not None:
            blockers["open_operation_id"] = str(open_operation_id)
        open_cycle_id = self.session.scalar(
            select(wf.VerificationCycle.cycle_id).where(
                wf.VerificationCycle.generation_id == generation.generation_id,
                wf.VerificationCycle.task_id == task.task_id,
                wf.VerificationCycle.lifecycle == "open",
            )
        )
        if open_cycle_id is not None:
            blockers["open_cycle_id"] = str(open_cycle_id)

        snapshot = self._planner_snapshot(generation.generation_id, task, None)
        for key, value in (
            ("active_lease_id", snapshot.active_lease_id),
            ("unresolved_projection_attempt_id", snapshot.unresolved_projection_attempt_id),
            ("open_hold_id", snapshot.open_hold_id),
            ("open_human_requirement_id", snapshot.open_human_requirement_id),
            ("open_abandonment_id", snapshot.open_abandonment_id),
        ):
            if value is not None:
                blockers[key] = value
        conflicting_execution_id = self.session.scalar(
            select(wf.CommandExecution.execution_id).where(
                wf.CommandExecution.generation_id == generation.generation_id,
                wf.CommandExecution.task_id == task.task_id,
                wf.CommandExecution.execution_id != execution.execution_id,
                wf.CommandExecution.status.in_(("pending", "claimed", "uncertain")),
            )
        )
        if conflicting_execution_id is not None:
            blockers["conflicting_execution_id"] = str(conflicting_execution_id)

        if blockers:
            raise CommandRuleError(
                "LEGACY_VERIFICATION_ADOPTION_INELIGIBLE",
                "Dish is not eligible for legacy Verification adoption",
                data={"blockers": blockers},
            )
        assert version is not None

        operation_id = self.uuid_factory()
        cycle_id = self.uuid_factory()
        operation = wf.WorkflowOperation(
            operation_id=operation_id,
            generation_id=generation.generation_id,
            task_id=task.task_id,
            kind="verification",
            lifecycle="open",
            phase="await_verification",
            persisted_actions=["inspect"],
            import_run_id=None,
            creation_request_id=call.request_id,
            creation_execution_id=execution.execution_id,
            contract_binding_id=binding.binding_id,
            catalog_version_id=state.catalog_version_id,
            predecessor_operation_id=None,
            terminal_outcome=None,
            operation_revision=1,
            created_at=call.now,
            terminal_at=None,
        )
        cycle = wf.VerificationCycle(
            cycle_id=cycle_id,
            generation_id=generation.generation_id,
            task_id=task.task_id,
            operation_id=operation_id,
            reviewed_content_version_id=version.content_version_id,
            contract_binding_id=binding.binding_id,
            cycle_sequence=1,
            lifecycle="open",
            outcome=None,
            import_run_id=None,
            created_by_execution_id=execution.execution_id,
            created_at=call.now,
            terminal_at=None,
        )
        evidence = {
            "adoption_kind": "legacy_import_pending_verification",
            "task_creation_route": task.creation_route,
            "task_import_run_id": str(task.import_run_id),
            "content_version_id": str(version.content_version_id),
            "content_identity": version.content_identity,
            "content_creator_route": version.creator_route,
            "content_import_run_id": str(version.import_run_id),
            "catalog_version_id": str(state.catalog_version_id),
            "section_id": str(state.section_id),
            "reason": reason,
            "admin_actor": call.owner_id,
            "admin_run_id": str(call.run_id),
            "operation_id": str(operation_id),
            "cycle_id": str(cycle_id),
        }
        self.session.add(operation)
        self.session.flush()
        execution.operation_id = operation_id
        self.session.add(cycle)
        self.session.add(
            wf.OperationStep(
                step_id=self.uuid_factory(),
                operation_id=operation_id,
                step_name="legacy_verification_adoption",
                step_sequence=1,
                outcome="complete",
                command_execution_id=execution.execution_id,
                evidence=evidence,
                occurred_at=call.now,
            )
        )
        self.session.add(
            wf.GovernedAuditEvent(
                audit_event_id=self.uuid_factory(),
                generation_id=generation.generation_id,
                request_id=call.request_id,
                command_execution_id=execution.execution_id,
                task_id=task.task_id,
                operation_id=operation_id,
                event_type="legacy_verification_adopted",
                actor=f"{call.owner_id}:{call.run_id}",
                payload=evidence,
                occurred_at=call.now,
            )
        )
        return {
            "dish_id": str(task.task_id),
            "operation_id": str(operation_id),
            "cycle_id": str(cycle_id),
            "content_version_id": str(version.content_version_id),
            "content_identity": version.content_identity,
            "phase": "await_verification",
            "adopted": True,
        }

    def _reopen(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        if operation.phase not in {"verification_hold", "held_human"}:
            raise CommandRuleError(
                "VERIFICATION_HOLD_REQUIRED",
                "reopen requires the exact Verification stop or a legacy Human Review hold",
            )
        cycle = self._latest_cycle(operation.operation_id)
        if cycle.outcome == "verification-hold":
            self._assert_exact_verification_hold_target(
                call=call, generation_id=generation.generation_id, task_id=task.task_id, cycle=cycle
            )
            return self._reopen_verification_hold(
                call=call,
                generation=generation,
                binding=binding,
                execution=execution,
                task=task,
                operation=operation,
                cycle=cycle,
            )
        requirement_id = call.arguments.get("requirement_id")
        if not requirement_id:
            raise CommandRuleError(
                "REQUIREMENT_ID_REQUIRED",
                "reopen requires requirement_id",
                http_status=400,
            )
        try:
            requirement_uuid = uuid.UUID(str(requirement_id))
        except ValueError as exc:
            raise CommandRuleError(
                "INVALID_REQUIREMENT_ID",
                "requirement identifier must be a UUID",
                http_status=400,
            ) from exc
        requirement = self.session.get(wf.HumanReviewRequirement, requirement_uuid)
        decision = (
            self.session.scalar(
                select(wf.HumanReviewDecision).where(
                    wf.HumanReviewDecision.requirement_id == requirement.requirement_id
                )
            )
            if requirement
            else None
        )
        if (
            requirement is None
            or requirement.operation_id != operation.operation_id
            or requirement.state != "decided"
            or decision is None
        ):
            raise CommandRuleError(
                "DECIDED_HUMAN_REVIEW_REQUIRED",
                "the exact Human Review requirement is not decided",
            )
        if requirement.cycle_id is None:
            raise CommandRuleError(
                "VERIFICATION_HOLD_REQUIRED",
                "reopen currently requires a Verification-cycle Human Review hold",
            )
        result = self._resume_held_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            operation=operation,
            execution=execution,
            binding_id=binding.binding_id,
            baseline_content_version_id=requirement.baseline_content_version_id,
            expected_status="pending-human-review",
            decision_line=(
                f"Human — Marco: Human Review resolved for cycle "
                f"{requirement.cycle_id} — {decision.decision}"
            ),
            at=call.now,
        )
        result.update(
            {
                "requirement_id": str(requirement.requirement_id),
                "reopened_from": str(requirement.cycle_id),
            }
        )
        return result

    def _reject_semantic_proposal(
        self, call, generation, binding, execution, task, operation
    ) -> dict[str, Any]:
        """Cancel one exact unapproved PG proposal and resume unchanged Verification."""

        assert task is not None and operation is not None
        reason = str(call.arguments.get("reason") or "").strip()
        if not reason:
            raise CommandRuleError(
                "REJECTION_REASON_REQUIRED",
                "semantic proposal rejection requires a non-blank reason",
                http_status=400,
            )
        requirement = self._semantic_proposal_requirement(
            str(call.arguments.get("proposal_id") or ""), lock=True
        )
        if (
            requirement.task_id != task.task_id
            or requirement.operation_id != operation.operation_id
        ):
            raise CommandRuleError(
                "SEMANTIC_PROPOSAL_STALE",
                "proposal no longer belongs to the exact selected workflow occurrence",
            )
        _payload, _candidate, required = self._validate_semantic_proposal_requirement(
            requirement
        )
        if self._available_semantic_proposal_grants(requirement, required):
            raise CommandRuleError(
                "SEMANTIC_PROPOSAL_ALREADY_AUTHORIZED",
                "an already-authorized proposal cannot be rejected from Marco's queue",
            )

        self._assert_baseline_content_current(
            generation.generation_id,
            task.task_id,
            requirement.baseline_content_version_id,
        )
        source_cycle = self.session.get(wf.VerificationCycle, requirement.cycle_id)
        if (
            source_cycle is None
            or source_cycle.operation_id != operation.operation_id
            or source_cycle.lifecycle != "rejected"
        ):
            raise CommandRuleError(
                "SEMANTIC_PROPOSAL_STALE",
                "proposal source Verification cycle is no longer the rejected source occurrence",
            )
        next_cycle = self.workflow.open_verification_cycle(
            cycle_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            operation_id=operation.operation_id,
            reviewed_content_version_id=requirement.baseline_content_version_id,
            created_at=call.now,
        )
        requirement.state = "cancelled"
        requirement.terminal_at = call.now
        operation.phase = "await_verification"
        operation.persisted_actions = ["inspect"]
        operation.operation_revision += 1
        self.session.add(
            wf.GovernedAuditEvent(
                audit_event_id=self.uuid_factory(),
                generation_id=generation.generation_id,
                request_id=execution.request_id,
                command_execution_id=execution.execution_id,
                task_id=task.task_id,
                operation_id=operation.operation_id,
                event_type="semantic_proposal_rejected",
                actor=call.owner_id,
                payload={
                    "proposal_id": str(requirement.requirement_id),
                    "source_cycle_id": str(source_cycle.cycle_id),
                    "new_cycle_id": str(next_cycle.cycle_id),
                    "baseline_content_version_id": str(
                        requirement.baseline_content_version_id
                    ),
                    "reason": reason,
                },
                occurred_at=call.now,
            )
        )
        return {
            "proposal_id": str(requirement.requirement_id),
            "proposal_state": requirement.state,
            "rejection_reason": reason,
            "dish_id": str(task.task_id),
            "operation_id": str(operation.operation_id),
            "new_cycle_id": str(next_cycle.cycle_id),
            "resumed_content_version_id": str(
                requirement.baseline_content_version_id
            ),
            "projection_event_id": None,
        }

    def _reopen_verification_hold(
        self,
        *,
        call: CommandCall,
        generation: models.AuthorityGeneration,
        binding: models.HonestContractBinding,
        execution: wf.CommandExecution,
        task: models.DishTask,
        operation: wf.WorkflowOperation,
        cycle: wf.VerificationCycle,
    ) -> dict[str, Any]:
        file_text = call.arguments.get("file_text")
        category = str(call.arguments.get("category", "")).strip()
        before = str(call.arguments.get("before", "")).strip()
        after = str(call.arguments.get("after", "")).strip()
        editor = str(call.arguments.get("editor", "")).strip()
        model = str(call.arguments.get("model", "")).strip()
        if (
            file_text is None
            or category not in {"evidence", "premise", "method", "scope"}
            or not before
            or not after
            or before == after
            or editor not in {"claude", "gpt", "codex"}
            or not model
        ):
            raise CommandRuleError(
                "SUBSTANTIVE_RESET_REQUIRED",
                "reopen requires a canonical corrected candidate and exact substantive reset proof",
                http_status=400,
            )
        baseline_id = self._current_content_version_id(
            generation.generation_id, task.task_id
        )
        baseline = self.session.get(models.ContentVersion, baseline_id)
        if baseline is None:
            raise CommandRuleError(
                "HOLD_BASELINE_MISSING", "Verification hold content is missing"
            )
        baseline_parts = parse_canonical_document(
            title=baseline.title,
            body=baseline.body,
        )
        if baseline_parts.document.state.values["Status"] not in {
            "pending-verification",
            "pending-human-review",
        }:
            raise CommandRuleError(
                "VERIFICATION_HOLD_STATUS_INVALID",
                "Verification stop baseline must be pending-verification or legacy pending-human-review",
            )
        candidate = parse_canonical_document(
            file_text=str(file_text), expected_status="pending-verification"
        )
        baseline_text = f"{baseline.title}\n{baseline.body}"
        candidate_text = f"{candidate.title}\n{candidate.body}"
        if before not in baseline_text or after not in candidate_text:
            raise CommandRuleError(
                "SUBSTANTIVE_RESET_NOT_PROVED",
                "before must occur in the held document and after in the corrected candidate",
            )
        version_id = self._activate_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            binding_id=binding.binding_id,
            execution_id=execution.execution_id,
            title=candidate.title,
            body=candidate.body,
            predecessor_content_version_id=baseline_id,
            at=call.now,
        )
        self._finalize_scalar_mutations()
        next_cycle = self.workflow.open_verification_cycle(
            cycle_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            operation_id=operation.operation_id,
            reviewed_content_version_id=version_id,
            created_at=call.now,
        )
        operation.phase = "await_verification"
        operation.persisted_actions = ["inspect"]
        operation.operation_revision += 1
        projection_id = self._project(
            generation.generation_id,
            execution.execution_id,
            task.task_id,
            "update_task_document",
            {"content_version_id": str(version_id)},
            call.now,
        )
        return {
            "source_cycle_id": str(cycle.cycle_id),
            "new_cycle_id": str(next_cycle.cycle_id),
            "corrected_content_version_id": str(version_id),
            "category": category,
            "editor": editor,
            "model": model,
            "projection_event_id": projection_id,
        }

    def _supply_evidence(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        hold_id = call.arguments.get("hold_id")
        if hold_id not in {None, ""}:
            try:
                hold_uuid = uuid.UUID(str(hold_id))
            except ValueError as exc:
                raise CommandRuleError(
                    "INVALID_HOLD_ID",
                    "hold identifier must be a UUID",
                    http_status=400,
                ) from exc
            hold = self.session.get(wf.EvidenceHold, hold_uuid)
        else:
            holds = list(
                self.session.scalars(
                    select(wf.EvidenceHold)
                    .where(
                        wf.EvidenceHold.operation_id == operation.operation_id,
                        wf.EvidenceHold.state == "open",
                    )
                    .order_by(wf.EvidenceHold.opened_at.desc())
                    .limit(2)
                )
            )
            hold = holds[0] if len(holds) == 1 else None
        if (
            hold is None
            or hold.operation_id != operation.operation_id
            or hold.state != "open"
            or operation.phase != "held_evidence"
        ):
            raise CommandRuleError(
                "OPEN_EVIDENCE_HOLD_REQUIRED", "the exact Evidence hold is not open"
            )

        detail = str(call.arguments.get("detail", "")).strip()
        evidence = call.arguments.get("evidence")
        if not detail and isinstance(evidence, Mapping) and evidence:
            detail = str(evidence.get("detail") or evidence.get("finding") or "").strip()
        if not detail:
            raise CommandRuleError(
                "EVIDENCE_REQUIRED",
                "supply-evidence requires a non-blank detail or evidence finding",
                http_status=400,
            )
        if detail.startswith("<") and detail.endswith(">"):
            raise CommandRuleError(
                "EVIDENCE_PLACEHOLDER",
                "evidence detail still contains the unfilled command placeholder",
                http_status=400,
            )
        requested_resume_status = call.arguments.get("resume_status")
        if requested_resume_status in {None, ""}:
            # Omitted means "derive from the exact hold", matching the queue.
            resume_status = (
                "pending-research" if hold.cycle_id is None else "pending-verification"
            )
        else:
            resume_status = str(requested_resume_status).strip()
        if resume_status not in {"pending-research", "pending-verification"}:
            raise CommandRuleError(
                "INVALID_RESUME_STATUS",
                "resume_status must be pending-research or pending-verification",
                http_status=400,
            )
        candidate_file_text = call.arguments.get("file_text")
        editor = call.arguments.get("editor")
        model = call.arguments.get("model")
        preconstruction_hold = hold.cycle_id is None
        if preconstruction_hold:
            if resume_status != "pending-research":
                raise CommandRuleError(
                    "INVALID_RESUME_STATUS",
                    "pre-construction Evidence holds must resume to pending-research",
                    http_status=400,
                )
            forbidden = sorted(
                key
                for key in ("file_text", "file_path", "editor", "model")
                if call.arguments.get(key) not in {None, ""}
            )
            if forbidden:
                raise CommandRuleError(
                    "PRECONSTRUCTION_CANDIDATE_UNEXPECTED",
                    "pre-construction Evidence hold resolution cannot install candidate content",
                    http_status=400,
                    data={"unexpected": forbidden},
                )
        else:
            if call.arguments.get("file_path") and candidate_file_text is None:
                raise CommandRuleError(
                    "MATERIAL_CONTENT_REQUIRED",
                    "shadow-safe hold resolution requires complete canonical file_text, not a filesystem path",
                    http_status=400,
                )
            if candidate_file_text is not None and (
                editor not in {"claude", "gpt", "codex"}
                or not str(model or "").strip()
            ):
                raise CommandRuleError(
                    "MATERIAL_EDITOR_REQUIRED",
                    "material hold resolution requires editor and model",
                    http_status=400,
                )
        self._assert_hold_resolution_target(
            call=call,
            generation_id=generation.generation_id,
            task=task,
            baseline_content_version_id=hold.baseline_content_version_id,
            cycle_id=hold.cycle_id,
        )
        evidence_payload = (
            dict(evidence) if isinstance(evidence, Mapping) and evidence else {"detail": detail}
        )
        evidence_payload.update(
            {
                "detail": detail,
                "resume_status": resume_status,
                "material": candidate_file_text is not None and not preconstruction_hold,
            }
        )
        if preconstruction_hold:
            baseline = self.session.get(
                models.ContentVersion, hold.baseline_content_version_id
            )
            if baseline is None:
                raise CommandRuleError(
                    "HOLD_BASELINE_MISSING",
                    "pre-construction Evidence hold baseline is missing",
                )
            parse_canonical_document(
                title=baseline.title,
                body=baseline.body,
                expected_status="pending-research",
            )
            self.workflow.repo.assert_task_fence(execution.execution_id)
            self.workflow.repo.assert_operation_fence(execution.execution_id)
            self.workflow.supply_evidence(
                hold_id=hold.hold_id,
                execution_id=execution.execution_id,
                evidence_payload=evidence_payload,
                supplied_at=call.now,
            )
            operation.phase = "prepare_required"
            operation.persisted_actions = ["prepare"]
            operation.operation_revision += 1
            return {
                "hold_id": str(hold.hold_id),
                "state": hold.state,
                "resume_status": "pending-research",
                "baseline_content_version_id": str(hold.baseline_content_version_id),
                "cycle_id": None,
                "projection_event_id": None,
                "phase": "prepare_required",
                "_preconstruction_hold": True,
            }
        self.workflow.supply_evidence(
            hold_id=hold.hold_id,
            execution_id=execution.execution_id,
            evidence_payload=evidence_payload,
            supplied_at=call.now,
        )
        result = self._resume_held_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            operation=operation,
            execution=execution,
            binding_id=binding.binding_id,
            baseline_content_version_id=hold.baseline_content_version_id,
            expected_status="pending-evidence",
            decision_line=f"Human — Marco: evidence resolved — {detail}",
            at=call.now,
            resume_status=resume_status,
            candidate_file_text=(
                str(candidate_file_text) if candidate_file_text is not None else None
            ),
            editor=str(editor) if editor is not None else None,
            model=str(model) if model is not None else None,
            terminal_outcome_prefix="evidence",
        )
        result.update({"hold_id": str(hold.hold_id), "state": hold.state})
        return result

    def _record_human_decision(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        requirement_id = call.arguments.get("requirement_id")
        if requirement_id not in {None, ""}:
            try:
                requirement_uuid = uuid.UUID(str(requirement_id))
            except ValueError as exc:
                raise CommandRuleError(
                    "INVALID_REQUIREMENT_ID",
                    "requirement identifier must be a UUID",
                    http_status=400,
                ) from exc
            requirement = self.session.get(wf.HumanReviewRequirement, requirement_uuid)
        else:
            requirements = list(
                self.session.scalars(
                    select(wf.HumanReviewRequirement)
                    .where(
                        wf.HumanReviewRequirement.operation_id == operation.operation_id,
                        wf.HumanReviewRequirement.state == "open",
                    )
                    .order_by(wf.HumanReviewRequirement.opened_at.desc())
                    .limit(2)
                )
            )
            requirement = requirements[0] if len(requirements) == 1 else None
        if (
            requirement is None
            or requirement.operation_id != operation.operation_id
            or requirement.state != "open"
            or operation.phase != "held_human"
        ):
            raise CommandRuleError(
                "OPEN_HUMAN_REVIEW_REQUIRED",
                "the exact Human Review requirement is not open",
            )

        decision_value = str(
            call.arguments.get("detail", call.arguments.get("decision", ""))
        ).strip()
        rationale = str(call.arguments.get("rationale", decision_value)).strip()
        if not decision_value or not rationale:
            raise CommandRuleError(
                "HUMAN_DECISION_INCOMPLETE",
                "decision detail and rationale are required",
                http_status=400,
            )
        if decision_value.startswith("<") and decision_value.endswith(">"):
            raise CommandRuleError(
                "HUMAN_DECISION_PLACEHOLDER",
                "human decision still contains the unfilled command placeholder",
                http_status=400,
            )
        resume_status = (
            "pending-research"
            if requirement.cycle_id is None
            else "pending-verification"
        )
        candidate_file_text = call.arguments.get("file_text")
        if call.arguments.get("file_path") and candidate_file_text is None:
            raise CommandRuleError(
                "MATERIAL_CONTENT_REQUIRED",
                "shadow-safe hold resolution requires complete canonical file_text, not a filesystem path",
                http_status=400,
            )
        editor = call.arguments.get("editor")
        model = call.arguments.get("model")
        if candidate_file_text is not None and (
            editor not in {"claude", "gpt", "codex"} or not str(model or "").strip()
        ):
            raise CommandRuleError(
                "MATERIAL_EDITOR_REQUIRED",
                "material hold resolution requires editor and model",
                http_status=400,
            )
        self._assert_hold_resolution_target(
            call=call,
            generation_id=generation.generation_id,
            task=task,
            baseline_content_version_id=requirement.baseline_content_version_id,
            cycle_id=requirement.cycle_id,
        )
        decision = self.workflow.record_human_decision(
            decision_id=self.uuid_factory(),
            requirement_id=requirement.requirement_id,
            execution_id=execution.execution_id,
            decision=decision_value,
            rationale=rationale,
            actor=call.owner_id,
            decided_at=call.now,
        )
        result = self._resume_held_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            operation=operation,
            execution=execution,
            binding_id=binding.binding_id,
            baseline_content_version_id=requirement.baseline_content_version_id,
            expected_status="pending-human-review",
            decision_line=f"Human — Marco: human_review resolved — {decision_value}",
            at=call.now,
            resume_status=resume_status,
            candidate_file_text=(
                str(candidate_file_text) if candidate_file_text is not None else None
            ),
            editor=str(editor) if editor is not None else None,
            model=str(model) if model is not None else None,
            terminal_outcome_prefix="human_review",
        )
        result.update(
            {
                "decision_id": str(decision.decision_id),
                "requirement_id": str(requirement.requirement_id),
                "state": requirement.state,
            }
        )
        return result

    def _resolved(self, call, generation, binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None and operation is not None
        if operation.phase != "held_human":
            raise CommandRuleError(
                "VERIFICATION_HOLD_REQUIRED",
                "resolved requires the exact current Verification hold",
            )
        cycle = self._latest_cycle(operation.operation_id)
        if cycle.outcome != "verification-hold":
            raise CommandRuleError(
                "VERIFICATION_HOLD_REQUIRED",
                "the latest Verification cycle is not a Verification hold",
            )
        self._assert_exact_verification_hold_target(
            call=call, generation_id=generation.generation_id, task_id=task.task_id, cycle=cycle
        )
        baseline_version_id = self._current_content_version_id(
            generation.generation_id, task.task_id
        )
        result = self._resume_held_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            operation=operation,
            execution=execution,
            binding_id=binding.binding_id,
            baseline_content_version_id=baseline_version_id,
            expected_status="pending-human-review",
            decision_line=f"Human — Marco: Verification hold {cycle.cycle_id} resolved",
            at=call.now,
        )
        result.update(
            {
                "source_cycle_id": str(cycle.cycle_id),
                "approved": False,
                "signed_off": False,
            }
        )
        return result

    def _authorize(self, call, _generation, _binding, execution, task, operation) -> dict[str, Any]:
        assert task is not None
        field_name = str(call.arguments.get("field_name", "")).strip()
        reason = str(call.arguments.get("reason", "")).strip()
        if not field_name or not reason or "before" not in call.arguments or "after" not in call.arguments:
            raise CommandRuleError("AUTHORIZATION_SCOPE_REQUIRED", "field_name, before, after, and reason are required", http_status=400)
        grant = self.workflow.grant_marco_authorization(grant_id=self.uuid_factory(), execution_id=execution.execution_id, task_id=task.task_id, operation_id=operation.operation_id if operation else None, field_name=field_name, before_value=call.arguments["before"], after_value=call.arguments["after"], reason=reason, actor=call.owner_id, run_id=call.run_id, granted_at=call.now)
        return {"grant_id": str(grant.grant_id)}

    def _release_lease(self, call, _generation, _binding, execution, _task, operation) -> dict[str, Any]:
        lease_id = call.arguments.get("lease_id")
        if not lease_id:
            raise CommandRuleError("LEASE_ID_REQUIRED", f"{call.command_name} requires lease_id", http_status=400)
        lease = self.session.get(wf.ServiceLease, uuid.UUID(str(lease_id)))
        if lease is None or lease.state != "active" or (operation is not None and lease.operation_id != operation.operation_id):
            raise CommandRuleError("EXACT_LEASE_REQUIRED", "no matching active lease")
        if call.command_name == "recover-lease" and lease.expires_at > call.now:
            raise CommandRuleError("LEASE_NOT_EXPIRED", "recover-lease requires an expired lease")
        state = "recovered" if call.command_name == "recover-lease" else "expired"
        self._terminalize_lease(lease, state, execution, call.now, call.command_name)
        return {"lease_id": str(lease.lease_id), "state": lease.state}

    def _migrate(self, call, generation, binding, execution, task, _operation) -> dict[str, Any]:
        assert task is not None
        operation = self._ensure_migration_operation(
            call, generation, binding, execution, task
        )
        self.workflow.repo.assert_task_fence(execution.execution_id)
        self.workflow.repo.assert_operation_fence(execution.execution_id)

        state = self.session.get(
            models.DishState, (generation.generation_id, task.task_id)
        )
        if state is None:
            raise CommandRuleError(
                "CONTENT_AUTHORITY_MISSING", "task has no DishState"
            )
        prior = self.session.get(
            models.ContentVersion, state.current_content_version_id
        )
        if prior is None:
            raise CommandRuleError(
                "CONTENT_AUTHORITY_MISSING", "current content is missing"
            )
        source = parse_canonical_document(
            title=prior.title,
            body=prior.body,
            expected_status="pending-verification",
        )
        source_schema = source.document.schema_version
        if source_schema == binding.schema_release:
            raise CommandRuleError(
                "CONFLICT",
                "task already uses the current schema",
                data={"rule": "migration_not_required"},
            )
        if source_schema != "1" or binding.schema_release != "2":
            raise CommandRuleError(
                "VALIDATION_FAILED",
                "no supported migration path",
                http_status=400,
                data={
                    "rule": "migration_path_missing",
                    "from": source_schema,
                    "to": binding.schema_release,
                },
            )
        migrated = migrate_task_document(
            f"{prior.title}\n{prior.body}",
            {
                "from_schema_version": "1",
                "to_schema_version": "2",
                "operations": [{"type": "canonical-parse-render"}],
            },
        )
        if not migrated.ok or migrated.transformed_content is None:
            raise CanonicalDocumentError(
                "migration could not safely produce the current schema",
                errors=[finding_payload(item) for item in migrated.findings],
            )
        rendered = migrated.transformed_content.splitlines()
        title = rendered[0]
        body = "\n".join(rendered[1:]) + "\n"
        version_id = self._activate_document(
            generation_id=generation.generation_id,
            task_id=task.task_id,
            binding_id=binding.binding_id,
            execution_id=execution.execution_id,
            title=title,
            body=body,
            predecessor_content_version_id=prior.content_version_id,
            at=call.now,
        )

        verification_section_id = self._section_for_role(
            generation.generation_id,
            "verification_queue",
            missing_code="VERIFICATION_QUEUE_MISSING",
            missing_message="active registry has no Verification Queue",
        )
        placement_changed = state.section_id != verification_section_id
        if placement_changed:
            self._set_placement(
                generation.generation_id,
                task.task_id,
                verification_section_id,
                execution.execution_id,
                call.now,
            )

        prior_cycle = self.session.scalar(
            select(wf.VerificationCycle)
            .where(
                wf.VerificationCycle.operation_id == operation.operation_id,
                wf.VerificationCycle.lifecycle == "open",
            )
            .order_by(wf.VerificationCycle.cycle_sequence.desc())
            .limit(1)
        )
        if operation.phase == "await_verification" and prior_cycle is None:
            raise CommandRuleError(
                "VERIFICATION_CYCLE_REQUIRED",
                "await-verification migration requires the current open cycle",
            )
        if prior_cycle is not None:
            prior_cycle.lifecycle = "reset"
            prior_cycle.outcome = "schema_migrated"
            prior_cycle.terminal_at = call.now
            active_leases = self.session.scalars(
                select(wf.ServiceLease).where(
                    wf.ServiceLease.operation_id == operation.operation_id,
                    wf.ServiceLease.state == "active",
                )
            ).all()
            for lease in active_leases:
                self._terminalize_lease(
                    lease,
                    "released",
                    execution,
                    call.now,
                    "schema migration reset the reviewed content occurrence",
                )

        operation.phase = "await_verification"
        operation.persisted_actions = ["inspect"]
        operation.operation_revision += 1
        self.session.add(
            wf.OperationStep(
                step_id=self.uuid_factory(),
                operation_id=operation.operation_id,
                step_name=f"migrate-{operation.operation_revision}",
                step_sequence=self._next_step(operation.operation_id),
                outcome="complete",
                command_execution_id=execution.execution_id,
                evidence={
                    "source_schema_version": source_schema,
                    "target_schema_version": binding.schema_release,
                    "source_content_version_id": str(prior.content_version_id),
                    "content_version_id": str(version_id),
                    "reset_cycle_id": (
                        str(prior_cycle.cycle_id) if prior_cycle is not None else None
                    ),
                },
                occurred_at=call.now,
            )
        )
        self._finalize_scalar_mutations()
        cycle = self.workflow.open_verification_cycle(
            cycle_id=self.uuid_factory(),
            execution_id=execution.execution_id,
            operation_id=operation.operation_id,
            reviewed_content_version_id=version_id,
            created_at=call.now,
        )
        projection_id = self._project(
            generation.generation_id,
            execution.execution_id,
            task.task_id,
            "update_task_document",
            {"content_version_id": str(version_id)},
            call.now,
        )
        placement_projection_id = None
        if placement_changed:
            placement_projection_id = self._project(
                generation.generation_id,
                execution.execution_id,
                task.task_id,
                "move_task",
                {"section_id": str(verification_section_id)},
                call.now,
            )
        return {
            "operation_id": str(operation.operation_id),
            "source_content_version_id": str(prior.content_version_id),
            "content_version_id": str(version_id),
            "source_schema_version": source_schema,
            "schema_version": binding.schema_release,
            "reset_cycle_id": (
                str(prior_cycle.cycle_id) if prior_cycle is not None else None
            ),
            "cycle_id": str(cycle.cycle_id),
            "projection_event_id": projection_id,
            "placement_projection_event_id": placement_projection_id,
            "_placement_changed": placement_changed,
        }

    def _ensure_migration_operation(self, call, generation, _binding, execution, task):
        statement = select(wf.WorkflowOperation).where(
            wf.WorkflowOperation.generation_id == generation.generation_id,
            wf.WorkflowOperation.task_id == task.task_id,
            wf.WorkflowOperation.lifecycle == "open",
        )
        if self.session.get_bind().dialect.name == "postgresql":
            statement = statement.with_for_update()
        operation = self.session.scalar(
            statement.execution_options(populate_existing=True)
        )
        if operation is not None and (
            operation.kind != "migration"
            and operation.phase != "await_verification"
        ):
            raise CommandRuleError(
                "CONFLICT",
                "task already has an open operation",
                data={
                    "blocking_operation_id": str(operation.operation_id),
                    "blocking_operation_kind": operation.kind,
                    "blocking_operation_phase": operation.phase,
                },
            )
        if operation is None:
            operation = self.workflow.create_operation(
                operation_id=self.uuid_factory(),
                execution_id=execution.execution_id,
                task_id=task.task_id,
                kind="migration",
                phase="prepare_required",
                persisted_actions=["prepare"],
                created_at=call.now,
            )
        else:
            execution.operation_id = operation.operation_id
            self.session.flush()
        self.workflow.repo.capture_operation_fence(
            execution_id=execution.execution_id,
            operation_id=operation.operation_id,
            at=call.now,
        )
        return operation

    def _settle_planning(self, call, _generation, _binding, _execution, _task, _operation) -> dict[str, Any]:
        challenge_id = call.arguments.get("challenge_id")
        if not challenge_id:
            raise CommandRuleError("CHALLENGE_REQUIRED", "challenge_id is required", http_status=400)
        challenge = self.workflow.settle_planning_challenge(challenge_id=uuid.UUID(str(challenge_id)), actor=call.owner_id, reason=str(call.arguments.get("reason", "settled by Marco")), settled_at=call.now)
        return {"challenge_id": str(challenge.challenge_id), "state": challenge.state}

    def _assert_exact_verification_hold_target(
        self,
        *,
        call: CommandCall,
        generation_id: uuid.UUID,
        task_id: uuid.UUID,
        cycle: wf.VerificationCycle,
    ) -> None:
        cycle_id = call.arguments.get("cycle_id")
        hold_identity = str(call.arguments.get("hold_identity", "")).strip()
        if bool(cycle_id) != bool(hold_identity):
            raise CommandRuleError(
                "VERIFICATION_HOLD_TARGET_PAIR_REQUIRED",
                "cycle_id and hold_identity must be supplied together when an explicit hold target is used",
                http_status=400,
            )
        current_version_id = self._current_content_version_id(generation_id, task_id)
        current_version = self.session.get(models.ContentVersion, current_version_id)
        if current_version is None:
            raise CommandRuleError(
                "EXACT_VERIFICATION_HOLD_REQUIRED",
                "the current Verification hold content is missing",
            )
        current_parts = parse_canonical_document(
            title=current_version.title,
            body=current_version.body,
        )
        if current_parts.document.state.values["Status"] not in {
            "pending-verification",
            "pending-human-review",
        }:
            raise CommandRuleError(
                "VERIFICATION_HOLD_STATUS_INVALID",
                "Verification stop content must be pending-verification or legacy pending-human-review",
            )
        if not cycle_id:
            return
        try:
            target_cycle_id = uuid.UUID(str(cycle_id))
        except ValueError as exc:
            raise CommandRuleError(
                "INVALID_CYCLE_ID",
                "cycle identifier must be a UUID",
                http_status=400,
            ) from exc
        if (
            target_cycle_id != cycle.cycle_id
            or current_version.content_identity != hold_identity
        ):
            raise CommandRuleError(
                "EXACT_VERIFICATION_HOLD_REQUIRED",
                "cycle_id or hold_identity does not match the current Verification hold",
            )

    def _assert_hold_resolution_target(
        self,
        *,
        call: CommandCall,
        generation_id: uuid.UUID,
        task: models.DishTask,
        baseline_content_version_id: uuid.UUID,
        cycle_id: uuid.UUID | None,
    ) -> None:
        expected_task_gid = call.arguments.get("expected_task_gid")
        if expected_task_gid not in {None, ""}:
            actual_task_gid = self.session.scalar(
                select(models.TaskExternalAlias.external_id).where(
                    models.TaskExternalAlias.task_id == task.task_id,
                    models.TaskExternalAlias.external_system == "asana",
                    models.TaskExternalAlias.state == "active",
                )
            )
            expected = str(expected_task_gid).strip()
            # Absent means no task check. A Dish without an Asana task has no
            # GID, so its canonical Dish UUID is accepted as the same pin.
            if expected not in {str(actual_task_gid or ""), str(task.task_id)}:
                raise CommandRuleError(
                    "HOLD_TASK_MISMATCH",
                    "resolution command does not match the held task",
                    data={
                        "dish_id": str(task.task_id),
                        "task_gid": None if actual_task_gid is None else str(actual_task_gid),
                    },
                )

        expected_cycle_id = call.arguments.get("expected_cycle_id")
        if expected_cycle_id not in {None, ""}:
            try:
                parsed_cycle_id = uuid.UUID(str(expected_cycle_id))
            except ValueError as exc:
                raise CommandRuleError(
                    "INVALID_CYCLE_ID",
                    "expected cycle identifier must be a UUID",
                    http_status=400,
                ) from exc
            if cycle_id is None or parsed_cycle_id != cycle_id:
                raise CommandRuleError(
                    "HOLD_CYCLE_MISMATCH",
                    "resolution command does not match the active hold cycle",
                )

        self._assert_baseline_content_current(
            generation_id, task.task_id, baseline_content_version_id
        )
        expected_identity = call.arguments.get("expected_hold_identity")
        if expected_identity not in {None, ""}:
            baseline = self.session.get(
                models.ContentVersion, baseline_content_version_id
            )
            if (
                baseline is None
                or str(expected_identity).strip() != baseline.content_identity
            ):
                raise CommandRuleError(
                    "HOLD_IDENTITY_MISMATCH",
                    "resolution command does not match the active hold identity",
                )

    def _resume_held_document(
        self,
        *,
        generation_id: uuid.UUID,
        task_id: uuid.UUID,
        operation: wf.WorkflowOperation,
        execution: wf.CommandExecution,
        binding_id: uuid.UUID,
        baseline_content_version_id: uuid.UUID,
        expected_status: str,
        decision_line: str,
        at: datetime,
        resume_status: str | None = None,
        candidate_file_text: str | None = None,
        editor: str | None = None,
        model: str | None = None,
        terminal_outcome_prefix: str = "hold",
    ) -> dict[str, Any]:
        self._assert_baseline_content_current(
            generation_id, task_id, baseline_content_version_id
        )
        baseline = self.session.get(models.ContentVersion, baseline_content_version_id)
        if baseline is None:
            raise CommandRuleError(
                "HOLD_BASELINE_MISSING", "held content occurrence is missing"
            )
        held_parts = parse_canonical_document(
            title=baseline.title, body=baseline.body, expected_status=expected_status
        )
        candidate = (
            parse_canonical_document(file_text=candidate_file_text).document
            if candidate_file_text is not None
            else None
        )
        resumed_parts = resumed_document(
            held_parts.document,
            decision_line=decision_line,
            resume_status=resume_status,
            candidate=candidate,
            editor=editor,
            model=model,
            at=at,
        )
        resumed_status = resumed_parts.document.state.values["Status"]
        version_id = self._activate_document(
            generation_id=generation_id,
            task_id=task_id,
            binding_id=binding_id,
            execution_id=execution.execution_id,
            title=resumed_parts.title,
            body=resumed_parts.body,
            predecessor_content_version_id=baseline_content_version_id,
            at=at,
        )
        self._finalize_scalar_mutations()
        projection_id = self._project(
            generation_id,
            execution.execution_id,
            task_id,
            "update_task_document",
            {"content_version_id": str(version_id)},
            at,
        )
        if resumed_status == "pending-verification":
            cycle = self.workflow.open_verification_cycle(
                cycle_id=self.uuid_factory(),
                execution_id=execution.execution_id,
                operation_id=operation.operation_id,
                reviewed_content_version_id=version_id,
                created_at=at,
            )
            operation.phase = "await_verification"
            operation.persisted_actions = ["inspect"]
            cycle_id = str(cycle.cycle_id)
        elif resumed_status == "pending-research":
            operation.lifecycle = "completed"
            operation.phase = "terminal"
            operation.terminal_outcome = f"{terminal_outcome_prefix}_resolved_to_research"
            operation.terminal_at = at
            operation.persisted_actions = []
            cycle_id = None
        else:
            raise CommandRuleError(
                "HOLD_RESUME_STATUS_INVALID",
                "held document does not resume to a supported workflow status",
                data={"resume_status": resumed_status},
            )
        operation.operation_revision += 1
        return {
            "resumed_content_version_id": str(version_id),
            "resume_status": resumed_status,
            "cycle_id": cycle_id,
            "projection_event_id": projection_id,
        }

    def _scalar_mutation(
        self,
        *,
        generation_id: uuid.UUID,
        task_id: uuid.UUID,
        execution_id: uuid.UUID,
        at: datetime,
    ) -> ScalarDishMutation:
        current = self._pending_scalar_mutations.get(execution_id)
        if current is not None:
            if current.generation_id != generation_id or current.task_id != task_id:
                raise CommandRuleError(
                    "SCALAR_MUTATION_TARGET_MISMATCH",
                    "one command execution cannot mutate multiple Dishes",
                )
            return current
        fence = self.session.get(wf.TaskExecutionFence, execution_id)
        if fence is None or fence.generation_id != generation_id or fence.task_id != task_id:
            raise CommandRuleError(
                "SCALAR_FENCE_REQUIRED", "scalar mutation requires the exact task fence"
            )
        mutation = self.dishes.begin_scalar_mutation(
            generation_id=generation_id,
            task_id=task_id,
            expected_dish_version=fence.expected_dish_version,
            expected_membership_revision=fence.expected_membership_revision,
            expected_placement_version=fence.expected_placement_version,
            catalog_version_id=fence.catalog_version_id,
            source=ScalarMutationSource(
                route="command_execution",
                command_execution_id=execution_id,
                occurred_at=at,
            ),
        )
        self._pending_scalar_mutations[execution_id] = mutation
        return mutation

    def _finalize_scalar_mutations(self) -> None:
        for mutation in self._pending_scalar_mutations.values():
            mutation.finalize()
        self._pending_scalar_mutations.clear()

    def _activate_document(
        self,
        *,
        generation_id: uuid.UUID,
        task_id: uuid.UUID,
        binding_id: uuid.UUID,
        execution_id: uuid.UUID,
        title: str,
        body: str,
        predecessor_content_version_id: uuid.UUID,
        at: datetime,
    ) -> uuid.UUID:
        identity = content_identity(title, body)
        try:
            return self._scalar_mutation(
                generation_id=generation_id,
                task_id=task_id,
                execution_id=execution_id,
                at=at,
            ).replace_content(
                title=title,
                body=body,
                identity_scheme=CONTENT_IDENTITY_SCHEME,
                content_identity=identity,
                contract_binding_id=binding_id,
                predecessor_content_version_id=predecessor_content_version_id,
            )
        except CoreAuthorityError as exc:
            raise CommandRuleError("CONTENT_AUTHORITY_DRIFT", str(exc)) from exc

    def _current_content_version_id(self, generation_id: uuid.UUID, task_id: uuid.UUID) -> uuid.UUID:
        state = self.session.get(models.DishState, (generation_id, task_id))
        if state is None:
            raise CommandRuleError("CONTENT_AUTHORITY_MISSING", "task has no current content occurrence")
        pending = next(
            (
                mutation
                for mutation in self._pending_scalar_mutations.values()
                if mutation.generation_id == generation_id and mutation.task_id == task_id
            ),
            None,
        )
        if pending is not None and pending._content is not None:
            return pending._content.content_version_id
        return state.current_content_version_id

    def _assert_baseline_content_current(self, generation_id: uuid.UUID, task_id: uuid.UUID, expected_version_id: uuid.UUID) -> None:
        if self._current_content_version_id(generation_id, task_id) != expected_version_id:
            raise CommandRuleError("HOLD_BASELINE_DRIFT", "the task changed after the hold was created")

    def _assert_cycle_is_current(self, generation_id: uuid.UUID, task_id: uuid.UUID, cycle: wf.VerificationCycle) -> None:
        if cycle.lifecycle != "open":
            raise CommandRuleError("OPEN_VERIFICATION_CYCLE_REQUIRED", "Verification cycle is not open")
        if self._current_content_version_id(generation_id, task_id) != cycle.reviewed_content_version_id:
            raise CommandRuleError("STALE_VERIFIER_REVIEW", "the current task no longer matches the reviewed occurrence")

    def _exact_verifier_inspection(self, call: CommandCall, cycle: wf.VerificationCycle) -> tuple[wf.VerificationInspectionOccurrence, wf.OperationActorFact]:
        inspection = self.session.scalar(select(wf.VerificationInspectionOccurrence).where(wf.VerificationInspectionOccurrence.cycle_id == cycle.cycle_id).order_by(wf.VerificationInspectionOccurrence.inspected_at.desc()).limit(1))
        if inspection is None:
            raise CommandRuleError("INSPECTION_REQUIRED", f"{call.command_name} requires an exact inspection")
        actor = self.session.get(wf.OperationActorFact, inspection.verifier_actor_fact_id)
        agent = str(call.arguments.get("agent", "")).strip()
        if actor is None or actor.actor_role != "verification" or actor.run_id != call.run_id or actor.owner_id != call.owner_id or (agent and actor.agent != agent):
            raise CommandRuleError("VERIFIER_AUTHORITY_MISMATCH", "the command does not match the exact verifier occurrence")
        return inspection, actor

    def _publish_abandonment_successor(self, attempt: wf.AbandonmentAttempt, source: wf.WorkflowOperation, execution: wf.CommandExecution, published_at: datetime) -> wf.WorkflowOperation:
        if (
            attempt.generation_id != execution.generation_id
            or source.generation_id != attempt.generation_id
        ):
            raise CommandRuleError(
                "ABANDONMENT_GENERATION_MISMATCH",
                "abandonment succession cannot cross authority generations",
            )
        state = self.session.get(models.DishState, (attempt.generation_id, attempt.task_id))
        if state is None or state.current_content_version_id != attempt.baseline_content_version_id or state.placement_version != attempt.baseline_placement_version:
            raise CommandRuleError("ABANDONMENT_BASELINE_DRIFT", "the immutable abandonment baseline no longer matches current authority")
        existing = self.session.scalar(select(wf.OperationSuccessionEdge).where(wf.OperationSuccessionEdge.abandonment_id == attempt.abandonment_id))
        if existing is not None:
            successor = self.session.get(wf.WorkflowOperation, existing.successor_operation_id)
            if successor is None:
                raise CommandRuleError("SUCCESSOR_AUTHORITY_INCOMPLETE", "published successor operation is missing")
            return successor
        successor = self.workflow.create_operation(operation_id=self.uuid_factory(), execution_id=execution.execution_id, task_id=attempt.task_id, kind=source.kind, phase=source.phase, persisted_actions=list(source.persisted_actions), created_at=published_at, predecessor_operation_id=source.operation_id)
        prepared_cycle_id = None
        claim_mode = "operation"
        if attempt.source_cycle_id is not None:
            source_cycle = self.session.get(wf.VerificationCycle, attempt.source_cycle_id)
            if source_cycle is None:
                raise CommandRuleError("SOURCE_CYCLE_REQUIRED", "abandonment source cycle is missing")
            prepared_cycle = self.workflow.open_verification_cycle(cycle_id=self.uuid_factory(), execution_id=execution.execution_id, operation_id=successor.operation_id, reviewed_content_version_id=source_cycle.reviewed_content_version_id, created_at=published_at)
            prepared_cycle_id = prepared_cycle.cycle_id
            claim_mode = "operation_cycle"
        self.session.add(wf.OperationSuccessionEdge(succession_id=self.uuid_factory(), abandonment_id=attempt.abandonment_id, task_id=attempt.task_id, source_operation_id=source.operation_id, successor_operation_id=successor.operation_id, claim_mode=claim_mode, prepared_cycle_id=prepared_cycle_id, published_by_execution_id=execution.execution_id, published_at=published_at))
        attempt.state = "completed"
        attempt.successor_operation_id = successor.operation_id
        attempt.terminal_at = published_at
        return successor

    def _latest_cycle(self, operation_id: uuid.UUID) -> wf.VerificationCycle:
        cycle = self.session.scalar(
            select(wf.VerificationCycle)
            .where(wf.VerificationCycle.operation_id == operation_id)
            .order_by(wf.VerificationCycle.cycle_sequence.desc())
            .limit(1)
        )
        if cycle is None:
            raise CommandRuleError("VERIFICATION_CYCLE_REQUIRED", "operation has no Verification cycle")
        return cycle

    def _next_step(self, operation_id: uuid.UUID) -> int:
        return int(self.session.scalar(select(func.coalesce(func.max(wf.OperationStep.step_sequence), 0)).where(wf.OperationStep.operation_id == operation_id)) or 0) + 1

    def _next_actor_attempt_sequence(self, task_id: uuid.UUID) -> int:
        live_max = int(
            self.session.scalar(
                select(func.coalesce(func.max(wf.OperationActorFact.actor_attempt_sequence), 0)).where(
                    wf.OperationActorFact.task_id == task_id
                )
            )
            or 0
        )
        imported_lease_max = int(
            self.session.scalar(
                select(func.coalesce(func.max(wf.ServiceLease.actor_attempt_sequence), 0)).where(
                    wf.ServiceLease.task_id == task_id,
                    wf.ServiceLease.lease_kind == "actor",
                    wf.ServiceLease.import_run_id.is_not(None),
                )
            )
            or 0
        )
        return max(live_max, imported_lease_max) + 1

    def _section_for_role(
        self,
        generation_id: uuid.UUID,
        workflow_role: str,
        *,
        missing_code: str,
        missing_message: str,
    ) -> uuid.UUID:
        native_contract = self._active_runtime_catalog_contract(generation_id)
        if native_contract is not None:
            entry = next(
                (
                    row
                    for row in native_contract.entries
                    if row.workflow_role == workflow_role
                ),
                None,
            )
            if entry is None:
                raise CommandRuleError(missing_code, missing_message)
            return entry.section_id
        active = self.session.get(models.ActiveSectionRegistry, generation_id)
        entry = (
            self.session.scalar(
                select(models.SectionRegistryEntry).where(
                    models.SectionRegistryEntry.registry_version_id == active.registry_version_id,
                    models.SectionRegistryEntry.workflow_role == workflow_role,
                )
            )
            if active is not None
            else None
        )
        if entry is None:
            raise CommandRuleError(missing_code, missing_message)
        return entry.section_id

    def _active_runtime_catalog_contract(self, generation_id: uuid.UUID):
        try:
            return CatalogRepository(self.session).active_runtime_catalog_contract(
                generation_id
            )
        except CoreAuthorityError as exc:
            raise CommandRuleError("CATALOG_AUTHORITY_DRIFT", str(exc)) from exc

    def _set_placement(self, generation_id, task_id, section_id, execution_id, at) -> None:
        native_contract = self._active_runtime_catalog_contract(generation_id)
        if native_contract is not None:
            if not any(row.section_id == section_id for row in native_contract.entries):
                raise CommandRuleError(
                    "DESTINATION_NOT_REGISTERED",
                    "destination is not in the active native catalog",
                )
            self._scalar_mutation(
                generation_id=generation_id,
                task_id=task_id,
                execution_id=execution_id,
                at=at,
            ).place(
                section_id=section_id,
                catalog_version_id=native_contract.catalog_version.catalog_version_id,
            )
            return
        active = self.session.get(models.ActiveSectionRegistry, generation_id)
        if active is None:
            raise CommandRuleError("PLACEMENT_AUTHORITY_MISSING", "task placement authority is incomplete")
        registered = self.session.get(models.SectionRegistryEntry, (active.registry_version_id, section_id))
        if registered is None:
            raise CommandRuleError("DESTINATION_NOT_REGISTERED", "destination is not in active registry")
        self._scalar_mutation(
            generation_id=generation_id,
            task_id=task_id,
            execution_id=execution_id,
            at=at,
        ).place(section_id=section_id, registry_version_id=active.registry_version_id)

    def _set_completion(self, generation_id, task_id, completed, reason, execution_id, at) -> None:
        self._scalar_mutation(
            generation_id=generation_id,
            task_id=task_id,
            execution_id=execution_id,
            at=at,
        ).set_completion(completed=completed, reason=reason)

    def _release_verifier_lease(
        self,
        *,
        call: CommandCall,
        execution: wf.CommandExecution,
        cycle: wf.VerificationCycle,
        actor: wf.OperationActorFact,
        reason: str,
    ) -> None:
        lease = self.session.scalar(
            select(wf.ServiceLease)
            .where(
                wf.ServiceLease.operation_id == cycle.operation_id,
                wf.ServiceLease.run_id == actor.run_id,
                wf.ServiceLease.owner_id == actor.owner_id,
                wf.ServiceLease.actor_role == "verification",
                wf.ServiceLease.actor_attempt_sequence == actor.actor_attempt_sequence,
                wf.ServiceLease.verification_cycle_id == cycle.cycle_id,
                wf.ServiceLease.state == "active",
            )
            .order_by(wf.ServiceLease.issued_at.desc())
            .limit(1)
        )
        if lease is None:
            raise CommandRuleError(
                "VERIFICATION_LEASE_REQUIRED",
                f"{call.command_name} requires the exact active Verification lease",
            )
        self._terminalize_lease(lease, "released", execution, call.now, reason)

    def _terminalize_lease(self, lease, state, execution, at, reason) -> None:
        if state not in {"released", "expired", "recovered"}:
            raise ValueError(f"unsupported lease terminal state: {state}")
        if lease.state != "active":
            if lease.state == state:
                return
            raise CommandRuleError(
                "LEASE_ALREADY_TERMINAL",
                "lease is already terminal with a different durable state",
                data={"lease_id": str(lease.lease_id), "state": lease.state},
            )
        prior_revision, prior_expiry = lease.lease_revision, lease.expires_at
        lease.state = state
        lease.lease_revision = prior_revision + 1
        lease.terminal_at = at
        self.session.add(
            wf.LeaseEvent(
                lease_event_id=self.uuid_factory(),
                lease_id=lease.lease_id,
                event_kind=state,
                request_id=execution.request_id,
                command_execution_id=execution.execution_id,
                prior_revision=prior_revision,
                resulting_revision=prior_revision + 1,
                prior_expiry=prior_expiry,
                resulting_expiry=prior_expiry,
                reason=reason,
                occurred_at=at,
            )
        )

    def _project(self, generation_id, execution_id, task_id, event_type, payload, at) -> str | None:
        if self.projection_origin == "live" and not external_projection_required(
            self.session, generation_id=generation_id
        ):
            return None
        return record_projection_intent(
            self.projection_recorder,
            generation_id=generation_id,
            execution_id=execution_id,
            task_id=task_id,
            event_type=event_type,
            payload=payload,
            origin=self.projection_origin,
            created_at=at,
        )


    def _store_outcome(self, *, call, execution_id, task_id, operation_id, ok, code, http_status, data, audit_event_type) -> None:
        self.workflow.repo.record_outcome(
            request_id=call.request_id,
            outcome=StoredOutcome(outcome_id=self.uuid_factory(), outcome_class="success" if ok else "rule_error", result_code=code, http_status=http_status, result_payload=dict(data), immutable_success=ok, recorded_at=call.now),
            execution_id=execution_id,
            audit_event_id=self.uuid_factory(),
            audit_event_type=audit_event_type,
            actor=call.owner_id,
            audit_payload={"command": call.command_name, "code": code},
            task_id=task_id,
            operation_id=operation_id,
            obligation_id=self.uuid_factory(),
            invocation_metadata={"surface": "postgresql-port", "protocol_release": call.protocol_release},
        )


_SMALL_FROZEN_STATE_FIELDS = ("Researched by", "Verification protocol release")


def _same_pass_fat_exemption(
    before, after, governed_change_fields: tuple[str, ...]
) -> bool:
    """Permit only a single fat-exemption addition and append-only Marco Decision."""

    if set(governed_change_fields) != {"Exemptions", "Decisions"}:
        return False
    changes = governed_changes(before, after)
    if {change.field for change in changes} != {"Exemptions", "Decisions"}:
        return False
    if (
        before.title != after.title
        or before.recognition != after.recognition
        or before.introduction != after.introduction
        or dict(before.sections) != dict(after.sections)
        or before.research_basis != after.research_basis
        or before.state.values != after.state.values
        or tuple(before.material_changes) != tuple(after.material_changes)
    ):
        return False
    # Compare all planning fields, including Priors (omitted by canonical_diff).
    if any(
        before.planning_brief.values.get(field) != after.planning_brief.values.get(field)
        for field in set(before.planning_brief.values) | set(after.planning_brief.values)
        if field != "Exemptions"
    ):
        return False
    old_value = str(before.planning_brief.values.get("Exemptions", ""))
    new_value = str(after.planning_brief.values.get("Exemptions", ""))
    if "[nutrition-fat]" in old_value:
        return False
    # 'None' is the empty baseline; otherwise additions must be a single line.
    remainder = new_value if old_value.strip() == "None" else (
        new_value[len(old_value):].lstrip("\n")
        if new_value.startswith(old_value + "\n") else ""
    )
    added = remainder.splitlines()
    if (
        len(added) != 1
        or not added[0].strip().startswith("[nutrition-fat]")
        or added[0].count("[") != 1
        or added[0].count("]") != 1
    ):
        return False
    if not agent_attested_decision_appends(before, after):
        return False
    if len(after.decisions) != len(before.decisions) + 1:
        return False
    # Run the ordinary scope checker on a candidate with only the permitted
    # metadata additions removed, so construction changes cannot bypass it.
    normalized = dataclasses.replace(
        after,
        planning_brief=dataclasses.replace(after.planning_brief, values=before.planning_brief.values),
        decisions=before.decisions,
    )
    try:
        require_small_scope(before, normalized)
    except DishRuleError:
        return False
    return True


def _require_small_correction_scope(
    before, after, *, governed_change_fields: tuple[str, ...] = ()
) -> None:
    """Reject a Verification Small correction that is really a Large one.

    Uses the same ``require_small_scope`` classifier as legacy
    ``step8.approve_small`` but is deliberately stricter in two ways:

    * governed planning/Decision changes are Large except the narrow case where Marco accepts
      an already-reviewed fat-limit exception unchanged and only `Exemptions` plus an append-only
      Decision change;
    * an edited ``Researched by`` (or frozen protocol release) is refused as
      Large, where legacy silently restored the original value.

    Any rewrite of the tool-owned Material changes history is tampering, not a
    Large correction, and is refused with its own code.
    """

    if tuple(before.material_changes) != tuple(after.material_changes):
        raise CommandRuleError(
            "MATERIAL_CHANGE_HISTORY_MODIFIED",
            "Material changes is tool-owned history; preserve every existing entry exactly",
            data={
                "rule": "material_change_history_modified",
                "expected_entry_count": len(before.material_changes),
                "supplied_entry_count": len(after.material_changes),
                "required_action": (
                    "Restore the Material changes section exactly as reviewed. Dish appends "
                    "and finalizes workflow entries; no correction route may rewrite them."
                ),
            },
        )

    declared = tuple(dict.fromkeys(governed_change_fields))
    frozen_changed = [
        field
        for field in _SMALL_FROZEN_STATE_FIELDS
        if before.state.values.get(field) != after.state.values.get(field)
    ]
    if not frozen_changed and _same_pass_fat_exemption(before, after, declared):
        try:
            validate_semantic_proposal(before, after)
        except DishRuleError as exc:
            raise CommandRuleError(
                str(exc.code),
                str(exc),
                http_status=409,
                data=dict(getattr(exc, "details", {}) or {}),
            ) from exc
        return
    if declared:
        raise CommandRuleError(
            "INVALID_ARGUMENT",
            "governed_change_fields on approve apply only to an exemption-only Marco Decision",
            http_status=400,
            data={"rule": "approve_governed_change_attestation_not_applicable"},
        )

    fields: list[str] = []
    material_reasons: list[str] = []
    try:
        require_small_scope(before, after)
    except DishRuleError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        fields.extend(
            "Researched by" if field == "researched_by" else str(field)
            for field in details.get("fields", ())
        )
        material_reasons.extend(str(reason) for reason in details.get("material_reasons", ()))
    for field in _SMALL_FROZEN_STATE_FIELDS:
        if before.state.values.get(field) != after.state.values.get(field) and field not in fields:
            fields.append(field)
    governed_fields = list(
        dict.fromkeys(
            change.field
            for change in governed_changes_requiring_authorization(before, after)
            if change.field not in fields
        )
    )
    if not (fields or material_reasons or governed_fields):
        return
    raise CommandRuleError(
        "SMALL_CORRECTION_SCOPE_EXCEEDED",
        "Small correction exceeds its permitted scope; use the Large route",
        data={
            "rule": "large_correction_required",
            "governed_fields": governed_fields,
            "fields": fields,
            "material_reasons": material_reasons,
            "changed_paths": sorted(canonical_diff(before, after)),
            "required_action": (
                "This change is Large. Do not approve it. Use reject with route=large and "
                "the complete corrected file_text so it stays pending-verification for a "
                "fresh independent Verification run; never sign your own Large correction."
                + (
                    " Because governed fields changed, the reject must also carry "
                    "governed_change_fields naming every changed governed field ("
                    + ", ".join(governed_fields)
                    + "); it then becomes a proposal awaiting Marco's approval rather than "
                    "an applied correction."
                    if governed_fields
                    else ""
                )
            ),
        },
    )
