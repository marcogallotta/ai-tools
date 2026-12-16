from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import func, select

from dish_pg import models
from dish_pg import stage3_models as wf
from dish_pg import stage5_models as tx
from dish_pg.command_port import CommandCall, PostgresCommandPort
from dish_pg.database import session_scope
from dish_pg.transition import ProjectionService
from tests.support.canonical import TASK
from tests.support.postgresql.command import (
    _add_destination_section,
    _add_verification_queue,
    _call as _support_call,
    _verification_ready,
)
from tests.support.postgresql.workflow import NOW, _next, _register_run, workflow_db

SECRET = b"operation-serialization-secret-32"


def _signed_ready_baseline(session, ids, context, task_id):
    port, author_run, verifier_run, started, prepared, _ = _verification_ready(
        session, ids, context, task_id
    )
    _add_destination_section(session, ids, context)
    operation_id = started.data["operation_id"]
    reviewed = session.get(
        models.ContentVersion, uuid.UUID(prepared.data["content_version_id"])
    )
    approved = port.execute(
        _support_call(
            "approve",
            run_id=verifier_run,
            request_id=_next(ids),
            owner="verifier-owner",
            principal="verification",
            arguments={
                "task_id": str(task_id),
                "operation_id": operation_id,
                "agent": "codex",
                "model": "test-verifier",
                "correction": "none",
                "reviewed_identity": reviewed.content_identity,
                "semantic_review_complete": True,
                "provenance_complete": True,
            },
        )
    )
    assert approved.ok, (approved.code, approved.http_status, approved.data)
    submitted = port.execute(
        _support_call(
            "submit",
            run_id=author_run,
            request_id=_next(ids),
            arguments={"task_id": str(task_id), "operation_id": operation_id},
        )
    )
    assert submitted.ok, (submitted.code, submitted.http_status, submitted.data)
    return port, session.get(
        models.ContentVersion, uuid.UUID(approved.data["signed_content_version_id"])
    )


def _port(session, ids) -> PostgresCommandPort:
    return PostgresCommandPort(
        session,
        cursor_secret=SECRET,
        uuid_factory=lambda: _next(ids),
        projection_recorder=ProjectionService(
            session, uuid_factory=lambda: _next(ids)
        ),
    )


def _seed_open_operation(factory, ids, context, task_id):
    author_run, admin_run = _next(ids), _next(ids)
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=author_run,
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=admin_run,
            owner="Marco",
        )
        ProjectionService(
            session, uuid_factory=lambda: _next(ids)
        ).activate_epoch(
            generation_id=context["generation_id"],
            activation_reason="discard prepare serialization regression",
            created_at=NOW,
            external_effects_enabled=True,
        )
        started = _port(session, ids).execute(
            CommandCall(
                command_name="start",
                arguments={
                    "task_id": str(task_id),
                    "kind": "initial",
                    "agent": "claude",
                },
                owner_id="owner-1",
                principal_class="agent",
                run_id=author_run,
                request_id=_next(ids),
                now=NOW,
            )
        )
        assert started.ok
        return author_run, admin_run, uuid.UUID(started.data["operation_id"])


def _call(
    command_name,
    *,
    run_id,
    request_id,
    task_id,
    operation_id,
    owner_id,
    principal_class,
    at,
) -> CommandCall:
    arguments = {"task_id": str(task_id), "operation_id": str(operation_id)}
    if command_name == "prepare":
        arguments["research_protocol_password"] = "test-research-password"
        arguments["file_text"] = TASK
        arguments["agent"] = "claude"
        arguments["model"] = "test-model"
    return CommandCall(
        command_name=command_name,
        arguments=arguments,
        owner_id=owner_id,
        principal_class=principal_class,
        run_id=run_id,
        request_id=request_id,
        now=at,
    )


def _artifact_counts(session, operation_id) -> tuple[int, int, int]:
    cycles = int(
        session.scalar(
            select(func.count()).select_from(wf.VerificationCycle).where(
                wf.VerificationCycle.operation_id == operation_id
            )
        )
        or 0
    )
    steps = int(
        session.scalar(
            select(func.count()).select_from(wf.OperationStep).where(
                wf.OperationStep.operation_id == operation_id
            )
        )
        or 0
    )
    projections = int(
        session.scalar(
            select(func.count())
            .select_from(tx.ProjectionOutboxEvent)
            .join(
                wf.CommandExecution,
                wf.CommandExecution.execution_id
                == tx.ProjectionOutboxEvent.command_execution_id,
            )
            .where(wf.CommandExecution.operation_id == operation_id)
        )
        or 0
    )
    return cycles, steps, projections


def test_discarded_operation_rejects_later_prepare_without_artifacts(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    author_run, admin_run, operation_id = _seed_open_operation(
        factory, ids, context, task_id
    )
    with session_scope(factory) as session:
        discarded = _port(session, ids).execute(
            _call(
                "discard",
                run_id=admin_run,
                request_id=_next(ids),
                task_id=task_id,
                operation_id=operation_id,
                owner_id="Marco",
                principal_class="admin",
                at=NOW + timedelta(seconds=1),
            )
        )
        assert discarded.ok
    with session_scope(factory) as session:
        prepared = _port(session, ids).execute(
            _call(
                "prepare",
                run_id=author_run,
                request_id=_next(ids),
                task_id=task_id,
                operation_id=operation_id,
                owner_id="owner-1",
                principal_class="agent",
                at=NOW + timedelta(seconds=2),
            )
        )
        assert prepared.ok is False
    with session_scope(factory) as session:
        operation = session.get(wf.WorkflowOperation, operation_id)
        assert (operation.lifecycle, operation.phase) == (
            "cancelled_by_marco",
            "cancelled",
        )
        assert _artifact_counts(session, operation_id) == (0, 0, 0)


def test_prepared_operation_rejects_later_discard_and_retains_atomic_intent(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    author_run, admin_run, operation_id = _seed_open_operation(
        factory, ids, context, task_id
    )
    with session_scope(factory) as session:
        prepared = _port(session, ids).execute(
            _call(
                "prepare",
                run_id=author_run,
                request_id=_next(ids),
                task_id=task_id,
                operation_id=operation_id,
                owner_id="owner-1",
                principal_class="agent",
                at=NOW + timedelta(seconds=1),
            )
        )
        assert prepared.ok
    with session_scope(factory) as session:
        discarded = _port(session, ids).execute(
            _call(
                "discard",
                run_id=admin_run,
                request_id=_next(ids),
                task_id=task_id,
                operation_id=operation_id,
                owner_id="Marco",
                principal_class="admin",
                at=NOW + timedelta(seconds=2),
            )
        )
        assert discarded.ok is False
    with session_scope(factory) as session:
        operation = session.get(wf.WorkflowOperation, operation_id)
        assert (operation.lifecycle, operation.phase) == (
            "open",
            "await_verification",
        )
        assert _artifact_counts(session, operation_id) == (1, 1, 2)


def test_failed_validation_prepare_can_be_discarded_without_erasing_audit(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    author_run, admin_run, operation_id = _seed_open_operation(
        factory, ids, context, task_id
    )
    failed_request_id = _next(ids)
    with session_scope(factory) as session:
        invalid = _call(
            "prepare",
            run_id=author_run,
            request_id=failed_request_id,
            task_id=task_id,
            operation_id=operation_id,
            owner_id="owner-1",
            principal_class="agent",
            at=NOW + timedelta(seconds=1),
        )
        invalid.arguments["file_text"] = TASK.split("\n", 1)[1]
        failed = _port(session, ids).execute(invalid)
        assert failed.ok is False
        assert failed.code == "VALIDATION_FAILED"

    with session_scope(factory) as session:
        discarded = _port(session, ids).execute(
            _call(
                "discard",
                run_id=admin_run,
                request_id=_next(ids),
                task_id=task_id,
                operation_id=operation_id,
                owner_id="Marco",
                principal_class="admin",
                at=NOW + timedelta(seconds=2),
            )
        )
        assert discarded.ok, (discarded.code, discarded.data)
        assert discarded.data["preserved_failed_prepare_attempts"] == 1
        operation = session.get(wf.WorkflowOperation, operation_id)
        assert (operation.lifecycle, operation.phase) == (
            "cancelled_by_marco",
            "cancelled",
        )
        outcome = session.scalar(
            select(wf.ServiceRequestOutcome).where(
                wf.ServiceRequestOutcome.request_id == failed_request_id
            )
        )
        assert outcome is not None
        assert (outcome.outcome_class, outcome.result_code) == (
            "rule_error",
            "VALIDATION_FAILED",
        )
        assert _artifact_counts(session, operation_id) == (0, 0, 0)


def test_change_start_rejects_missing_intent_before_creating_operation(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, _signed = _signed_ready_baseline(session, ids, context, task_id)
        author_run = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=author_run)
        for arguments in (
            {"kind": "change", "agent": "claude"},
            {"kind": "change", "agent": "claude", "change_level": "invalid", "change_reason": "test"},
            {"kind": "change", "agent": "claude", "change_level": "small", "change_reason": "  "},
        ):
            request_id = _next(ids)
            call = CommandCall(
                command_name="start", arguments={"task_id": str(task_id), **arguments},
                owner_id="owner-1", principal_class="agent", run_id=author_run,
                request_id=request_id, now=NOW + timedelta(seconds=1),
            )
            rejected = port.execute(call)
            assert (rejected.ok, rejected.code) == (False, "CHANGE_INTENT_MISSING")
            replay = port.execute(call)
            assert (replay.ok, replay.code) == (False, "CHANGE_INTENT_MISSING")
            assert session.scalar(select(func.count()).select_from(wf.WorkflowOperation).where(
                wf.WorkflowOperation.task_id == task_id,
                wf.WorkflowOperation.lifecycle == "open",
            )) == 0
        accepted = port.execute(CommandCall(
            command_name="start",
            arguments={"task_id": str(task_id), "kind": "change", "agent": "claude",
                       "change_level": "small", "change_reason": "Correct trial size"},
            owner_id="owner-1", principal_class="agent", run_id=author_run,
            request_id=_next(ids), now=NOW + timedelta(seconds=2),
        ))
        assert accepted.ok, (accepted.code, accepted.data)


def test_missing_change_intent_prepare_can_be_discarded_without_erasing_audit(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, _signed = _signed_ready_baseline(session, ids, context, task_id)
        author_run, admin_run = _next(ids), _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=author_run)
        _register_run(
            session, generation_id=context["generation_id"], run_id=admin_run,
            owner="Marco",
        )
        started = port.execute(
            CommandCall(
                command_name="start",
                arguments={
                    "task_id": str(task_id), "kind": "change", "agent": "claude",
                    "change_level": "small", "change_reason": "Test a legacy operation",
                },
                owner_id="owner-1", principal_class="agent", run_id=author_run,
                request_id=_next(ids), now=NOW + timedelta(seconds=1),
            )
        )
        assert started.ok, (started.code, started.data)
        operation_id = uuid.UUID(started.data["operation_id"])
        # Recreate a pre-fix start record; new starts cannot omit this intent.
        operation = session.get(wf.WorkflowOperation, operation_id)
        execution = session.get(wf.CommandExecution, operation.creation_execution_id)
        intent = dict(execution.canonical_intent)
        arguments = dict(intent["arguments"])
        arguments.pop("change_level")
        arguments.pop("change_reason")
        intent["arguments"] = arguments
        execution.canonical_intent = intent

    failed_request_id = _next(ids)
    with session_scope(factory) as session:
        failed = _port(session, ids).execute(
            _call(
                "prepare", run_id=author_run, request_id=failed_request_id,
                task_id=task_id, operation_id=operation_id, owner_id="owner-1",
                principal_class="agent", at=NOW + timedelta(seconds=2),
            )
        )
        assert (failed.ok, failed.code) == (False, "CHANGE_INTENT_MISSING")

    with session_scope(factory) as session:
        discarded = _port(session, ids).execute(
            _call(
                "discard", run_id=admin_run, request_id=_next(ids),
                task_id=task_id, operation_id=operation_id, owner_id="Marco",
                principal_class="admin", at=NOW + timedelta(seconds=3),
            )
        )
        assert discarded.ok, (discarded.code, discarded.data)
        assert discarded.data["preserved_failed_prepare_attempts"] == 1
        operation = session.get(wf.WorkflowOperation, operation_id)
        assert (operation.lifecycle, operation.phase) == ("cancelled_by_marco", "cancelled")
        outcome = session.scalar(
            select(wf.ServiceRequestOutcome).where(
                wf.ServiceRequestOutcome.request_id == failed_request_id
            )
        )
        assert (outcome.outcome_class, outcome.result_code) == (
            "rule_error", "CHANGE_INTENT_MISSING",
        )
        assert _artifact_counts(session, operation_id) == (0, 0, 0)


def test_discard_refuses_other_failed_operation_commands(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    author_run, admin_run, operation_id = _seed_open_operation(
        factory, ids, context, task_id
    )
    with session_scope(factory) as session:
        rejected = _port(session, ids).execute(
            _call(
                "inspect",
                run_id=author_run,
                request_id=_next(ids),
                task_id=task_id,
                operation_id=operation_id,
                owner_id="owner-1",
                principal_class="agent",
                at=NOW + timedelta(seconds=1),
            )
        )
        assert rejected.ok is False

    with session_scope(factory) as session:
        discarded = _port(session, ids).execute(
            _call(
                "discard",
                run_id=admin_run,
                request_id=_next(ids),
                task_id=task_id,
                operation_id=operation_id,
                owner_id="Marco",
                principal_class="admin",
                at=NOW + timedelta(seconds=2),
            )
        )
        assert discarded.ok is False
        assert discarded.code == "OPERATION_NOT_PROVABLY_UNAPPLIED"
