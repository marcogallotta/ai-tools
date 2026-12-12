from __future__ import annotations

import json
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from dish_pg import models
from dish_pg import stage3_models as wf
from dish_pg import stage5_models as projection
from dish_pg.command_contract import ACTION_COMMANDS
from dish_pg.command_port import (
    CommandCall,
    CommandRuleError,
    PostgresCommandPort,
    _require_small_correction_scope,
    _task_reference_from_dish,
)
from dish_pg.document_authority import (
    destination_section_id,
    parse_canonical_document,
    prepared_document as authority_prepared_document,
)
from dish_pg.database import session_scope
from dish_pg.openapi import postgres_action_openapi
from dish_pg.planner import (
    AuthorityFence,
    AuthoritativeSnapshot,
    CanonicalCommandIntent,
    EffectObservation,
    adjudicate_effect,
    plan_command,
)
from dish_pg.protocol import AuthenticationError, PostgresProtocolService, ScopedBearerAuthenticator
from dish_pg.repositories import CatalogRepository, DishRepository, ScalarMutationSource
from dish_pg.transition import ProjectionService
from dish_pg.workflow import WorkflowAuthorityService
from dish_tool.models import material_editor_line
from dish_tool.workflow_policy import WorkflowSnapshot, legal_actions
from tests.support.canonical import TASK
from tests.support.postgresql.core import _import_one
from tests.support.postgresql.command import (
    _add_destination_section,
    _add_verification_queue,
    _call,
    _inspect,
    _port,
    _prepare_for_verification,
    _start_initial,
    _start_verification,
    _verification_ready,
)
from tests.support.postgresql.workflow import (
    NOW,
    _claimed_execution,
    _next,
    _register_run,
    workflow_db,
)

SECRET = b"stage-4-cursor-secret-32-bytes!!"
ROOT = Path(__file__).resolve().parents[2]


def _create_open_operation(session, ids, context, task_id, *, kind: str):
    execution_id = _claimed_execution(
        session, ids, context, task_id, command_name="migrate"
    )
    workflow = WorkflowAuthorityService(session, uuid_factory=lambda: _next(ids))
    workflow.repo.capture_task_fence(
        execution_id=execution_id,
        generation_id=context["generation_id"],
        task_id=task_id,
        at=NOW,
    )
    operation = workflow.create_operation(
        operation_id=_next(ids),
        execution_id=execution_id,
        task_id=task_id,
        kind=kind,
        phase="prepare_required",
        persisted_actions=["prepare"],
        created_at=NOW,
    )
    return operation


def _move_operation_to_retired_generation(session, ids, operation):
    generation_id = _next(ids)
    session.add(
        models.AuthorityGeneration(
            generation_id=generation_id,
            predecessor_generation_id=None,
            creation_reason="initial_cutover",
            external_restore_control_id=None,
            schema_head="0032_imported_operation_history",
            dish_release="dish-42619b9",
            status="retired",
            created_at=NOW,
            retired_at=NOW,
        )
    )
    session.flush()
    operation.generation_id = generation_id
    session.flush()
    return generation_id


def _install_native_planning_catalog(
    session, ids, context, *, establish_runtime: bool
) -> uuid.UUID:
    catalog = CatalogRepository(session)
    version_id = _next(ids)
    if establish_runtime:
        registry_entries = tuple(
            session.scalars(
                select(models.SectionRegistryEntry).where(
                    models.SectionRegistryEntry.registry_version_id
                    == context["registry_version_id"]
                )
            )
        )
        section_id = next(
            entry.section_id
            for entry in registry_entries
            if entry.display_name == "Sichuan"
        )
        catalog_entries = tuple(
            models.SectionCatalogEntry(
                catalog_version_id=version_id,
                section_id=entry.section_id,
                ordinal=entry.ordinal,
                display_name=entry.display_name,
                workflow_role=entry.workflow_role,
            )
            for entry in registry_entries
        )
    else:
        section_id = _next(ids)
        catalog.add_section(
            models.Section(
                section_id=section_id,
                logical_name="Sichuan",
                lifecycle="active",
                created_at=NOW,
                retired_at=None,
            )
        )
        catalog_entries = (
            models.SectionCatalogEntry(
                catalog_version_id=version_id,
                section_id=section_id,
                ordinal=0,
                display_name="Sichuan",
                workflow_role="native_destination",
            ),
        )
    activation_id = _next(ids)
    active = catalog.install_catalog_revision(
        version=models.SectionCatalogVersion(
            catalog_version_id=version_id,
            generation_id=context["generation_id"],
            version_number=1,
            contract_binding_id=context["binding_id"],
            catalog_sha256="a" * 64,
            source_registry_version_id=None,
            transform_sha256=None,
            created_at=NOW,
        ),
        entries=catalog_entries,
        activation=models.SectionCatalogActivation(
            catalog_activation_id=activation_id,
            generation_id=context["generation_id"],
            catalog_version_id=version_id,
            activation_route="recovery",
            import_run_id=None,
            command_execution_id=None,
            catalog_revision=1,
            activated_at=NOW,
        ),
        expected_catalog_version_id=None,
        expected_catalog_activation_id=None,
        expected_catalog_revision=None,
    )
    if not establish_runtime:
        return section_id

    event_id = _next(ids)
    session.add(
        models.AppliedMigrationEvent(
            migration_event_id=event_id,
            generation_id=context["generation_id"],
            revision="test-pr2f-switch",
            predecessor_revision="0049_native_catalog_runtime_authority_root",
            migration_code_sha256="b" * 64,
            dish_release="dish-42619b9",
            initiator="test",
            outcome="applied",
            started_at=NOW,
            terminal_at=NOW,
            details={
                "authority_transition": "native_section_runtime_root_v1",
                "source_commit_sha": "c" * 40,
                "catalog_activation_id": str(
                    active.catalog_activation.catalog_activation_id
                ),
                "catalog_version_id": str(
                    active.catalog_version.catalog_version_id
                ),
                "honest_contract_binding_id": str(context["binding_id"]),
                "inventory_gate": {
                    "decision": "carry_forward_completed",
                    "generation_id": str(context["generation_id"]),
                },
            },
        )
    )
    attestation_id = _next(ids)
    session.add(
        models.NativeCatalogRuntimeAttestation(
            attestation_id=attestation_id,
            generation_id=context["generation_id"],
            catalog_version_id=active.catalog_version.catalog_version_id,
            catalog_activation_id=active.catalog_activation.catalog_activation_id,
            predecessor_attestation_id=None,
            baseline_migration_event_id=event_id,
            attestation_revision=1,
            attestation_sha256=models.compute_attestation_sha256(
                generation_id=context["generation_id"],
                catalog_version_id=active.catalog_version.catalog_version_id,
                catalog_activation_id=active.catalog_activation.catalog_activation_id,
                contract_binding_id=context["binding_id"],
                attestation_revision=1,
                predecessor_attestation_id=None,
                baseline_migration_event_id=event_id,
                baseline_revision="test-pr2f-switch",
                baseline_migration_code_sha256="b" * 64,
                baseline_dish_release="dish-42619b9",
                baseline_source_commit_sha="c" * 40,
            ),
            recorded_at=NOW,
        )
    )
    session.flush()
    session.add(
        models.CurrentNativeCatalogRuntime(
            generation_id=context["generation_id"],
            attestation_id=attestation_id,
            catalog_version_id=active.catalog_version.catalog_version_id,
            catalog_activation_id=active.catalog_activation.catalog_activation_id,
            attestation_revision=1,
            updated_at=NOW,
        )
    )
    for state in session.scalars(
        select(models.DishState).where(
            models.DishState.generation_id == context["generation_id"]
        )
    ):
        next_version = state.dish_version + 1
        session.add(
            models.DishMutationReceipt(
                generation_id=state.generation_id,
                task_id=state.task_id,
                dish_version=next_version,
                source_route="import",
                import_run_id=context["import_run_id"],
                command_execution_id=None,
                content_changed=False,
                placement_changed=True,
                completion_changed=False,
                archive_changed=False,
                occurred_at=NOW,
            )
        )
        session.flush()
        state.catalog_version_id = active.catalog_version.catalog_version_id
        state.dish_version = next_version
        state.placement_version = next_version
        state.updated_at = NOW
        session.flush()
    session.flush()
    return section_id


def _start_planning_operation(port, ids, *, task_id: uuid.UUID, run_id: uuid.UUID):
    challenge = port.execute(
        _call(
            "start",
            run_id=run_id,
            request_id=_next(ids),
            arguments={"task_id": str(task_id), "kind": "planning", "agent": "claude"},
        )
    )
    assert challenge.code == "CONFIRMATION_REQUIRED"
    started = port.execute(
        _call(
            "start",
            run_id=run_id,
            request_id=_next(ids),
            arguments={
                "task_id": str(task_id),
                "kind": "planning",
                "agent": "claude",
                "intent_challenge_id": challenge.data["intent_challenge_id"],
                "intent_basis": "user_requested",
            },
        )
    )
    assert started.ok
    return started


def _ensure_migration_operation(port, ids, context, task_id):
    execution_id = _claimed_execution(
        port.session, ids, context, task_id, command_name="migrate"
    )
    execution = port.session.get(wf.CommandExecution, execution_id)
    port.workflow.repo.capture_task_fence(
        execution_id=execution_id,
        generation_id=context["generation_id"],
        task_id=task_id,
        at=NOW,
    )
    generation = port.session.get(
        models.AuthorityGeneration, context["generation_id"]
    )
    task = port.session.get(models.DishTask, task_id)
    operation = port._ensure_migration_operation(
        _call(
            "migrate",
            run_id=_next(ids),
            request_id=_next(ids),
            principal="admin",
        ),
        generation,
        None,
        execution,
        task,
    )
    return execution, operation


def test_migrate_reports_active_unrelated_open_operation_conflict(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        unrelated = _create_open_operation(
            session, ids, context, task_id, kind="initial"
        )
        unrelated_before = (
            unrelated.lifecycle,
            unrelated.phase,
            unrelated.operation_revision,
            list(unrelated.persisted_actions),
            unrelated.creation_execution_id,
        )
        migrate_run = _next(ids)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=migrate_run,
            owner="marco-admin",
            agent="marco",
        )
        port = _port(session, ids)

        result = port.execute(
            _call(
                "migrate",
                run_id=migrate_run,
                request_id=_next(ids),
                principal="admin",
                owner="marco-admin",
                arguments={"task_id": str(task_id)},
            )
        )

        assert not result.ok
        assert result.code == "CONFLICT"
        assert result.http_status == 409
        assert result.data == {
            "message": "task already has an open operation",
            "blocking_operation_id": str(unrelated.operation_id),
            "blocking_operation_kind": "initial",
            "blocking_operation_phase": "prepare_required",
        }
        session.refresh(unrelated)
        assert (
            unrelated.lifecycle,
            unrelated.phase,
            unrelated.operation_revision,
            list(unrelated.persisted_actions),
            unrelated.creation_execution_id,
        ) == unrelated_before
        active_open = list(
            session.scalars(
                select(wf.WorkflowOperation).where(
                    wf.WorkflowOperation.generation_id == context["generation_id"],
                    wf.WorkflowOperation.task_id == task_id,
                    wf.WorkflowOperation.lifecycle == "open",
                )
            )
        )
        assert [operation.operation_id for operation in active_open] == [
            unrelated.operation_id
        ]
        migrate_execution = session.scalar(
            select(wf.CommandExecution)
            .where(
                wf.CommandExecution.generation_id == context["generation_id"],
                wf.CommandExecution.task_id == task_id,
                wf.CommandExecution.command_name == "migrate",
                wf.CommandExecution.execution_id != unrelated.creation_execution_id,
            )
            .order_by(wf.CommandExecution.admitted_at.desc())
            .limit(1)
        )
        assert migrate_execution is not None
        assert migrate_execution.operation_id is None
        assert (
            session.get(wf.OperationExecutionFence, migrate_execution.execution_id)
            is None
        )


def test_migrate_ignores_stale_generation_migration_operation(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        stale = _create_open_operation(
            session, ids, context, task_id, kind="migration"
        )
        stale_generation_id = _move_operation_to_retired_generation(
            session, ids, stale
        )
        port = _port(session, ids)

        execution, operation = _ensure_migration_operation(
            port, ids, context, task_id
        )

        assert operation.operation_id != stale.operation_id
        assert operation.generation_id == context["generation_id"]
        assert stale.generation_id == stale_generation_id
        assert execution.operation_id == operation.operation_id


def test_migrate_reuses_valid_active_generation_operation_and_fences_execution(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        existing = _create_open_operation(
            session, ids, context, task_id, kind="migration"
        )
        port = _port(session, ids)

        execution, operation = _ensure_migration_operation(
            port, ids, context, task_id
        )

        assert operation.operation_id == existing.operation_id
        assert execution.operation_id == existing.operation_id
        fence = session.get(wf.OperationExecutionFence, execution.execution_id)
        assert fence is not None
        assert fence.operation_id == existing.operation_id
        assert fence.expected_operation_revision == existing.operation_revision
        assert fence.expected_phase == existing.phase


def test_migrate_creates_and_fences_operation_when_none_exists(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port = _port(session, ids)

        execution, operation = _ensure_migration_operation(
            port, ids, context, task_id
        )

        assert operation.kind == "migration"
        assert operation.lifecycle == "open"
        assert operation.phase == "prepare_required"
        assert operation.generation_id == context["generation_id"]
        assert operation.task_id == task_id
        assert operation.creation_execution_id == execution.execution_id
        assert execution.operation_id == operation.operation_id
        fence = session.get(wf.OperationExecutionFence, execution.execution_id)
        assert fence is not None
        assert fence.operation_id == operation.operation_id


def test_stage4_postgresql_action_path_contract() -> None:
    document = postgres_action_openapi()
    assert set(document["paths"]) == {f"/v1/action/{name}" for name in ACTION_COMMANDS}
    assert document["paths"]["/v1/action/inspect"]["post"]["x-openai-isConsequential"] is True
    checked_in = json.loads((ROOT / "openapi/dish-postgresql-action.openapi.json").read_text())
    assert checked_in == document


@pytest.mark.parametrize(
    ("dish_value", "expected"),
    [
        ("123456789", "123456789"),
        (
            "https://app.asana.com/1/1200569426771227/project/1217084805070730/task/123456789",
            "123456789",
        ),
        ("e55e1667-2a0a-545a-a191-091738d9c347", "e55e1667-2a0a-545a-a191-091738d9c347"),
        ("", None),
        # malformed/unsupported shapes must not accidentally resolve to a task
        ("https://app.asana.com/1/bad/url/shape", None),
        ("/dishes/not-a-uuid/some-slug", None),
        ("https://example.com/nonsense", None),
        # an arbitrary string is passed through unchanged rather than dropped,
        # so resolve_task's own not-found handling still applies to it
        ("totally-unrelated-string", "totally-unrelated-string"),
    ],
)
def test_task_reference_from_dish_reduces_known_shapes(dish_value, expected) -> None:
    assert _task_reference_from_dish(dish_value) == expected


def _signed_ready_baseline(
    session, ids, context, task_id, *, native_destination: bool = False
):
    _add_verification_queue(session, ids, context)
    destination_section_id = _add_destination_section(session, ids, context)
    author_run = _next(ids)
    verifier_run = _next(ids)
    _register_run(session, generation_id=context["generation_id"], run_id=author_run)
    _register_run(
        session,
        generation_id=context["generation_id"],
        run_id=verifier_run,
        owner="verifier-owner",
        agent="codex",
    )
    port = _port(session, ids)
    started = _start_initial(port, ids, task_id=task_id, run_id=author_run)
    if native_destination:
        prepared = port.execute(
            _call(
                "prepare",
                run_id=author_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": TASK.replace(
                        "Destination section: Sichuan — 12345",
                        f"Destination section: Sichuan — section:{destination_section_id}",
                    ),
                    "agent": "claude",
                    "model": "test-model",
                },
            )
        )
        assert prepared.ok, (prepared.code, prepared.http_status, prepared.data)
    else:
        prepared = _prepare_for_verification(
            port,
            ids,
            task_id=task_id,
            operation_id=started.data["operation_id"],
            run_id=author_run,
        )
    _start_verification(
        port,
        ids,
        task_id=task_id,
        operation_id=started.data["operation_id"],
        run_id=verifier_run,
    )
    _inspect(
        port,
        ids,
        task_id=task_id,
        operation_id=started.data["operation_id"],
        run_id=verifier_run,
    )
    reviewed = session.get(
        models.ContentVersion, uuid.UUID(prepared.data["content_version_id"])
    )
    approved = port.execute(
        _call(
            "approve",
            run_id=verifier_run,
            request_id=_next(ids),
            owner="verifier-owner",
            principal="verification",
            arguments={
                "task_id": str(task_id),
                "operation_id": started.data["operation_id"],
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
        _call(
            "submit",
            run_id=author_run,
            request_id=_next(ids),
            arguments={
                "task_id": str(task_id),
                "operation_id": started.data["operation_id"],
            },
        )
    )
    assert submitted.ok, (submitted.code, submitted.http_status, submitted.data)
    signed = session.get(
        models.ContentVersion, uuid.UUID(approved.data["signed_content_version_id"])
    )
    return port, signed


def test_submit_resolves_native_destination_from_signed_document(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        _port_instance, signed = _signed_ready_baseline(
            session, ids, context, task_id, native_destination=True
        )
        state = session.get(
            models.DishState, (context["generation_id"], task_id)
        )
        parsed = parse_canonical_document(
            title=signed.title, body=signed.body, expected_status="ready"
        )
        assert state.section_id == destination_section_id(parsed.document)


def test_read_resting_checked_in_task_offers_change_continuation(workflow_db) -> None:
    """A signed-off, checked-in task has no open operation but is not a bare

    Planning brief either: its body is the full canonical process-record
    document. The resting-task continuation heuristic must recognize this
    shape and offer a "start" continuation with kind "change" (backed by
    the signed baseline), not silently return no continuation at all.
    """
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        operation_id = session.scalar(
            select(wf.WorkflowOperation.operation_id).where(
                wf.WorkflowOperation.task_id == task_id
            )
        )
        operation = session.get(wf.WorkflowOperation, operation_id)
        assert operation.lifecycle == "completed"

        result = port.execute(
            _call("read", run_id=_next(ids), arguments={"dish_id": str(task_id)})
        )

    assert result.ok, (result.code, result.http_status, result.data)
    assert result.data["operation_id"] is None
    assert result.allowed_actions == ("start",)
    assert result.data["required_start_kind"] == "change"


def test_prepare_stamps_researched_by_and_self_verified_from_agent(workflow_db) -> None:
    """PG must own tool-owned process fields on initial prepare, like legacy.

    Reproduces the exact PROD shape: a candidate with non-canonical actor-line
    grammar *and* "Verification protocol release: None" (both present in the
    real failing gpt submission). Legacy's initial ``prepare`` deterministically
    overwrites "Status detail", "Resume status", "Verification protocol
    release", "Verified by", "Researched by", and "Self-verified" from
    known/computed values regardless of what the candidate wrote there; PG
    must do the same rather than validating the caller's self-reported text
    as-is.
    """
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        author_run = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=author_run)
        port = _port(session, ids)
        started = _start_initial(port, ids, task_id=task_id, run_id=author_run, agent="gpt")
        malformed_candidate = TASK.replace(
            "Researched by: ChatGPT — GPT-5, 2026-07-25",
            "Researched by: gpt — gpt-5.6-sol, 2026-08-12",
        ).replace(
            "Self-verified: ChatGPT — GPT-5, 2026-07-25",
            "Self-verified: gpt — gpt-5.6-sol, 2026-08-12",
        ).replace(
            "Verification protocol release: abc123",
            "Verification protocol release: None",
        )
        result = port.execute(
            _call(
                "prepare",
                run_id=author_run,
                request_id=_next(ids),
                owner="owner-1",
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": malformed_candidate,
                    "agent": "gpt",
                    "model": "gpt-5.6-sol",
                },
            )
        )
        assert result.ok, (result.code, result.http_status, result.data)

        version = session.get(
            models.ContentVersion, uuid.UUID(result.data["content_version_id"])
        )
        assert "Verification protocol release: None" not in version.body
        assert "Researched by: gpt — gpt-5.6-sol, 2026-08-12" not in version.body
        assert "Self-verified: gpt — gpt-5.6-sol, 2026-08-12" not in version.body
        assert "Verified by: None" in version.body
        assert "Status detail: None" in version.body
        assert "Resume status: None" in version.body


def test_initial_prepare_rejects_document_from_noncurrent_schema(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        author_run = _next(ids)
        _register_run(
            session, generation_id=context["generation_id"], run_id=author_run
        )
        port = _port(session, ids)
        started = _start_initial(
            port, ids, task_id=task_id, run_id=author_run, agent="gpt"
        )
        state = session.get(
            models.DishState, (context["generation_id"], task_id)
        )
        prior_content_version_id = state.current_content_version_id

        result = port.execute(
            _call(
                "prepare",
                run_id=author_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": TASK.replace("Schema version: 2", "Schema version: 1"),
                    "agent": "gpt",
                    "model": "gpt-5.6-sol",
                },
            )
        )

        assert not result.ok
        assert result.code == "VALIDATION_FAILED"
        assert any(
            error["rule"] == "schema.version-mismatch"
            for error in result.data["errors"]
        )
        session.refresh(state)
        assert state.current_content_version_id == prior_content_version_id


def test_migrate_repairs_open_schema_one_verification_occurrence(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        author_run = _next(ids)
        verifier_run = _next(ids)
        admin_run = _next(ids)
        _register_run(
            session, generation_id=context["generation_id"], run_id=author_run
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=verifier_run,
            owner="verifier-owner",
            agent="codex",
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=admin_run,
            owner="marco-admin",
            agent="marco",
        )
        port = _port(session, ids)
        started = _start_initial(port, ids, task_id=task_id, run_id=author_run)
        stale_candidate = TASK.replace("Schema version: 2", "Schema version: 1")
        with patch(
            "dish_pg.command_port.prepared_document",
            side_effect=lambda file_text, **kwargs: authority_prepared_document(
                file_text,
                agent=kwargs["agent"],
                model=kwargs["model"],
                at=kwargs["at"],
                protocol_release=kwargs["protocol_release"],
                schema_release="1",
            ),
        ):
            prepared = port.execute(
                _call(
                    "prepare",
                    run_id=author_run,
                    request_id=_next(ids),
                    arguments={
                        "task_id": str(task_id),
                        "operation_id": started.data["operation_id"],
                        "file_text": stale_candidate,
                        "agent": "claude",
                        "model": "test-model",
                    },
                )
            )
        assert prepared.ok, (prepared.code, prepared.http_status, prepared.data)
        stale_version = session.get(
            models.ContentVersion, uuid.UUID(prepared.data["content_version_id"])
        )
        verification = _start_verification(
            port,
            ids,
            task_id=task_id,
            operation_id=started.data["operation_id"],
            run_id=verifier_run,
        )
        old_cycle = session.get(
            wf.VerificationCycle, uuid.UUID(prepared.data["cycle_id"])
        )
        old_lease = session.get(
            wf.ServiceLease, uuid.UUID(verification.data["lease_id"])
        )
        blocked_inspection = port.execute(
            _call(
                "inspect",
                run_id=verifier_run,
                request_id=_next(ids),
                owner="verifier-owner",
                principal="verification",
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "agent": "codex",
                    "independence_attestation": (
                        "I independently inspected this exact candidate."
                    ),
                },
            )
        )
        assert not blocked_inspection.ok
        assert blocked_inspection.code == "VALIDATION_FAILED"
        assert session.scalar(
            select(func.count())
            .select_from(wf.VerificationInspectionOccurrence)
            .where(wf.VerificationInspectionOccurrence.cycle_id == old_cycle.cycle_id)
        ) == 0

        result = port.execute(
            _call(
                "migrate",
                run_id=admin_run,
                request_id=_next(ids),
                principal="admin",
                owner="marco-admin",
                arguments={"task_id": str(task_id)},
            )
        )

        assert result.ok, (result.code, result.http_status, result.data)
        assert result.data["operation_id"] == started.data["operation_id"]
        assert result.data["source_schema_version"] == "1"
        assert result.data["schema_version"] == "2"
        assert result.data["reset_cycle_id"] == str(old_cycle.cycle_id)
        assert result.data["placement_projection_event_id"] is None
        migrated = session.get(
            models.ContentVersion, uuid.UUID(result.data["content_version_id"])
        )
        assert migrated.body == stale_version.body.replace(
            "Schema version: 1", "Schema version: 2"
        )
        assert migrated.predecessor_content_version_id == stale_version.content_version_id
        session.refresh(old_cycle)
        session.refresh(old_lease)
        assert (old_cycle.lifecycle, old_cycle.outcome) == (
            "reset",
            "schema_migrated",
        )
        assert old_lease.state == "released"
        new_cycle = session.get(
            wf.VerificationCycle, uuid.UUID(result.data["cycle_id"])
        )
        assert new_cycle.lifecycle == "open"
        assert new_cycle.reviewed_content_version_id == migrated.content_version_id
        operation = session.get(
            wf.WorkflowOperation, uuid.UUID(started.data["operation_id"])
        )
        assert operation.phase == "await_verification"
        assert operation.persisted_actions == ["inspect"]


def test_prepare_material_change_stamps_pending_verification_from_signed_baseline(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        signed_parts = parse_canonical_document(title=signed.title, body=signed.body)
        change_run = _next(ids)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=change_run,
            agent="gpt",
        )
        started = port.execute(
            _call(
                "start",
                run_id=change_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "kind": "change",
                    "agent": "gpt",
                    "change_level": "small",
                    "change_reason": "tighten the success target",
                },
            )
        )
        assert started.ok, (started.code, started.http_status, started.data)
        candidate = (signed.title + "\n" + signed.body).replace(
            "Crisp and aromatic.",
            "Crisp, aromatic, and deeply browned.",
        )
        result = port.execute(
            _call(
                "prepare",
                run_id=change_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": candidate,
                    "agent": "gpt",
                    "model": "gpt-5.6-sol",
                    "material_classification": "non-material",
                },
            )
        )
        assert result.ok, (result.code, result.http_status, result.data)
        assert result.data["handoff"] == "verification"
        assert result.data["material_classification"]["requested"] == "non-material"
        assert result.data["material_classification"]["effective"] == "material"
        assert result.data["material_classification"]["forced_material_reasons"]

        version = session.get(
            models.ContentVersion, uuid.UUID(result.data["content_version_id"])
        )
        prepared = parse_canonical_document(title=version.title, body=version.body)
        assert prepared.document.state.values["Status"] == "pending-verification"
        assert (
            prepared.document.state.values["Researched by"]
            == signed_parts.document.state.values["Researched by"]
        )
        assert prepared.document.state.values["Verified by"] == "None"
        assert prepared.document.state.values["Self-verified"] == material_editor_line(
            "gpt", "gpt-5.6-sol", NOW.date().isoformat()
        )
        assert len(prepared.document.material_changes) == len(
            signed_parts.document.material_changes
        ) + 1
        assert "tighten the success target" in prepared.document.material_changes[-1]
        operation = session.get(
            wf.WorkflowOperation, uuid.UUID(started.data["operation_id"])
        )
        assert operation.lifecycle == "open"
        assert operation.phase == "await_verification"
        assert session.scalar(
            select(func.count())
            .select_from(wf.VerificationCycle)
            .where(wf.VerificationCycle.operation_id == operation.operation_id)
        ) == 1


def test_prepare_non_material_change_preserves_prior_signed_state_and_checks_in(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        signed_parts = parse_canonical_document(title=signed.title, body=signed.body)
        placement_before = session.get(
            models.DishState,
            (context["generation_id"], task_id),
        ).section_id
        change_run = _next(ids)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=change_run,
            agent="gpt",
        )
        started = port.execute(
            _call(
                "start",
                run_id=change_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "kind": "change",
                    "agent": "gpt",
                    "change_level": "small",
                    "change_reason": "preserve last-minute handling",
                },
            )
        )
        assert started.ok, (started.code, started.http_status, started.data)
        candidate = (signed.title + "\n" + signed.body).replace(
            "1. Cook it.",
            "1. Cook it.\n2. Finish fresh just before serving.",
        ).replace(
            "Status: ready",
            "Status: pending-verification",
        )
        result = port.execute(
            _call(
                "prepare",
                run_id=change_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": candidate,
                    "agent": "gpt",
                    "model": "gpt-5.6-sol",
                    "material_classification": "non-material",
                },
            )
        )
        assert result.ok, (result.code, result.http_status, result.data)
        assert result.data["handoff"] == "checked-in"
        assert result.data["cycle_id"] is None
        assert result.data["placement_projection_event_id"] is None
        assert result.data["material_classification"] == {
            "classified_subject": "canonical body diff from the signed baseline",
            "requested": "non-material",
            "effective": "non-material",
            "forced_material_reasons": [],
            "route": "signed-check-in",
        }

        version = session.get(
            models.ContentVersion, uuid.UUID(result.data["content_version_id"])
        )
        checked_in = parse_canonical_document(title=version.title, body=version.body)
        assert checked_in.document.state == signed_parts.document.state
        assert checked_in.document.material_changes == signed_parts.document.material_changes
        assert "Finish fresh just before serving." in checked_in.body
        operation = session.get(
            wf.WorkflowOperation, uuid.UUID(started.data["operation_id"])
        )
        assert operation.lifecycle == "completed"
        assert operation.phase == "completed"
        assert operation.terminal_outcome == "non_material_checkin"
        assert operation.persisted_actions == []
        assert session.scalar(
            select(func.count())
            .select_from(wf.VerificationCycle)
            .where(wf.VerificationCycle.operation_id == operation.operation_id)
        ) == 0
        originating_signoff = session.scalar(
            select(wf.VerificationSignoff).where(
                wf.VerificationSignoff.task_id == task_id,
                wf.VerificationSignoff.signed_content_version_id
                == signed.content_version_id,
            )
        )
        assert originating_signoff is not None
        checkin_step = session.scalar(
            select(wf.OperationStep)
            .where(wf.OperationStep.operation_id == operation.operation_id)
            .order_by(wf.OperationStep.step_sequence.desc())
            .limit(1)
        )
        assert checkin_step is not None
        assert checkin_step.evidence["inherited_signoff_id"] == str(
            originating_signoff.signoff_id
        )
        assert checkin_step.evidence["inherited_signoff_cycle_id"] == str(
            originating_signoff.cycle_id
        )
        placement_after = session.get(
            models.DishState,
            (context["generation_id"], task_id),
        ).section_id
        assert placement_after == placement_before

        second_run = _next(ids)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=second_run,
            agent="gpt",
        )
        second_started = port.execute(
            _call(
                "start",
                run_id=second_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "kind": "change",
                    "agent": "gpt",
                    "change_level": "small",
                    "change_reason": "keep the finish crisp",
                },
            )
        )
        assert second_started.ok, (
            second_started.code,
            second_started.http_status,
            second_started.data,
        )
        second_candidate = (version.title + "\n" + version.body).replace(
            "2. Finish fresh just before serving.",
            "2. Finish fresh just before serving.\n3. Keep crisp until serving.",
        )
        second = port.execute(
            _call(
                "prepare",
                run_id=second_run,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": second_started.data["operation_id"],
                    "file_text": second_candidate,
                    "agent": "gpt",
                    "model": "gpt-5.6-sol",
                    "material_classification": "non-material",
                },
            )
        )
        assert second.ok, (second.code, second.http_status, second.data)
        assert second.data["handoff"] == "checked-in"
        second_version = session.get(
            models.ContentVersion, uuid.UUID(second.data["content_version_id"])
        )
        second_checked_in = parse_canonical_document(
            title=second_version.title, body=second_version.body
        )
        assert second_checked_in.document.state == signed_parts.document.state
        second_operation = session.get(
            wf.WorkflowOperation, uuid.UUID(second_started.data["operation_id"])
        )
        second_step = session.scalar(
            select(wf.OperationStep)
            .where(wf.OperationStep.operation_id == second_operation.operation_id)
            .order_by(wf.OperationStep.step_sequence.desc())
            .limit(1)
        )
        assert second_step is not None
        assert second_step.evidence["inherited_signoff_id"] == str(
            originating_signoff.signoff_id
        )
        assert second_step.evidence["inherited_signoff_cycle_id"] == str(
            originating_signoff.cycle_id
        )



def test_exemption_only_marco_acceptance_is_same_pass_small_scope() -> None:
    before_text = TASK.replace("[non-main] ", "").replace(
        "Role: non-main — small side for comparison",
        "Role: main",
    )
    after_text = before_text.replace(
        "Exemptions: None",
        "Exemptions: [nutrition-fat] — exceptional high-fat dish accepted by Marco",
    ).replace(
        "### Research basis",
        "Human — Marco: Accept this exceptional high-fat dish unchanged, 2026-10-11\n"
        "### Research basis",
    )
    before = parse_canonical_document(file_text=before_text).document
    after = parse_canonical_document(file_text=after_text).document

    _require_small_correction_scope(
        before,
        after,
        governed_change_fields=("Exemptions", "Decisions"),
    )
    with pytest.raises(CommandRuleError) as error:
        _require_small_correction_scope(before, after)
    assert error.value.code == "SMALL_CORRECTION_SCOPE_EXCEEDED"


@pytest.mark.parametrize(
    ("edit", "allowed"),
    [
        ("clean", True),
        ("priors", False),
        ("extra_exemption", False),
        ("extra_exemption_same_line", False),
        ("recipe", False),
        ("decision_only", False),
        ("two_decisions", False),
    ],
)
def test_same_pass_fat_exemption_rejects_every_other_change(edit, allowed):
    before_text = TASK.replace("[non-main] ", "").replace(
        "Role: non-main — small side for comparison", "Role: main"
    )
    decision = "Human — Marco: Accept the high-fat dish unchanged, 2026-10-11"
    after_text = before_text.replace(
        "Exemptions: None",
        "Exemptions: [nutrition-fat] — exceptional high-fat dish accepted by Marco",
    ).replace("### Research basis", f"{decision}\n### Research basis")
    if edit == "priors":
        after_text = after_text.replace("Priors: None", "Priors: Tested elsewhere")
    elif edit == "extra_exemption":
        after_text = after_text.replace(
            "[nutrition-fat] — exceptional high-fat dish accepted by Marco",
            "[nutrition-fat] — exceptional high-fat dish accepted by Marco\n"
            "[equipment] skip wok hei",
        )
    elif edit == "extra_exemption_same_line":
        after_text = after_text.replace(
            "accepted by Marco", "accepted by Marco [equipment] skip wok hei"
        )
    elif edit == "recipe":
        after_text = after_text.replace("1. Cook it.", "1. Cook it.\n2. Change the construction.")
    elif edit == "decision_only":
        after_text = before_text.replace("### Research basis", f"{decision}\n### Research basis")
    elif edit == "two_decisions":
        after_text = after_text.replace(
            "### Research basis", f"{decision.replace('unchanged', 'as built')}\n### Research basis"
        )
    before = parse_canonical_document(file_text=before_text).document
    after = parse_canonical_document(file_text=after_text).document
    if allowed:
        _require_small_correction_scope(
            before, after, governed_change_fields=("Exemptions", "Decisions")
        )
    else:
        with pytest.raises(CommandRuleError):
            _require_small_correction_scope(
                before, after, governed_change_fields=("Exemptions", "Decisions")
            )


def _start_change(port, ids, context, task_id, *, reason="governed parity"):
    run_id = _next(ids)
    _register_run(
        port.session,
        generation_id=context["generation_id"],
        run_id=run_id,
        agent="gpt",
    )
    started = port.execute(
        _call(
            "start",
            run_id=run_id,
            request_id=_next(ids),
            arguments={
                "task_id": str(task_id),
                "kind": "change",
                "agent": "gpt",
                "change_level": "small",
                "change_reason": reason,
            },
        )
    )
    assert started.ok, (started.code, started.http_status, started.data)
    return run_id, started


def _prepare_change(port, ids, task_id, run_id, operation_id, candidate, **extra):
    arguments = {
        "task_id": str(task_id),
        "operation_id": operation_id,
        "file_text": candidate,
        "agent": "gpt",
        "model": "gpt-5.6-sol",
        "material_classification": "material",
    }
    arguments.update(extra)
    return port.execute(
        _call(
            "prepare",
            run_id=run_id,
            request_id=_next(ids),
            arguments=arguments,
        )
    )


def test_prepare_change_blocks_unauthorized_governed_field_before_activation_or_projection(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        run_id, started = _start_change(port, ids, context, task_id)
        candidate = (signed.title + "\n" + signed.body).replace(
            "Purpose: Compare texture",
            "Purpose: Compare texture and aroma",
        )
        current_before = port._current_content_version_id(context["generation_id"], task_id)
        version_count_before = session.scalar(select(func.count()).select_from(models.ContentVersion))
        projection_count_before = session.scalar(
            select(func.count()).select_from(projection.ProjectionOutboxEvent)
        )

        blocked = _prepare_change(
            port,
            ids,
            task_id,
            run_id,
            started.data["operation_id"],
            candidate,
        )
        assert not blocked.ok
        assert blocked.code == "CONFIRMATION_REQUIRED"
        assert {item["field"] for item in blocked.data["required_authorizations"]} == {"Purpose"}
        assert port._current_content_version_id(context["generation_id"], task_id) == current_before
        assert session.scalar(select(func.count()).select_from(models.ContentVersion)) == version_count_before
        assert session.scalar(
            select(func.count()).select_from(projection.ProjectionOutboxEvent)
        ) == projection_count_before


def test_prepare_change_requires_explicit_decision_attestation_and_records_provenance(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        run_id, started = _start_change(port, ids, context, task_id, reason="record Marco choice")
        decision = "Human — Marco: Keep the finish crisp at serving time"
        candidate = (signed.title + "\n" + signed.body).replace(
            "### Research basis",
            f"{decision}\n### Research basis",
        )
        current_before = port._current_content_version_id(context["generation_id"], task_id)

        blocked = _prepare_change(
            port, ids, task_id, run_id, started.data["operation_id"], candidate
        )
        assert not blocked.ok
        assert blocked.code == "CONFIRMATION_REQUIRED"
        assert blocked.data["rule"] == "decision_attestation_required"
        assert blocked.data["appended_decisions"] == [decision]
        assert port._current_content_version_id(context["generation_id"], task_id) == current_before

        accepted = _prepare_change(
            port,
            ids,
            task_id,
            run_id,
            started.data["operation_id"],
            candidate,
            governed_change_fields=["Decisions"],
        )
        assert accepted.ok, (accepted.code, accepted.http_status, accepted.data)
        assert accepted.data["agent_attested_decisions"] == [decision]
        audit = session.scalar(
            select(wf.GovernedAuditEvent)
            .where(
                wf.GovernedAuditEvent.operation_id == uuid.UUID(started.data["operation_id"]),
                wf.GovernedAuditEvent.event_type == "decision.agent_attested",
            )
            .order_by(wf.GovernedAuditEvent.occurred_at.desc())
            .limit(1)
        )
        assert audit is not None
        assert audit.payload["appended_decisions"] == [decision]
        assert audit.payload["formal_marco_authorization"] is False
        assert session.scalar(
            select(func.count())
            .select_from(wf.MarcoAuthorizationGrant)
            .where(wf.MarcoAuthorizationGrant.operation_id == uuid.UUID(started.data["operation_id"]))
        ) == 0


def test_prepare_change_rejects_decision_attestation_without_new_decision(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        run_id, started = _start_change(port, ids, context, task_id)
        candidate = (signed.title + "\n" + signed.body).replace(
            "1. Cook it.", "1. Cook it.\n2. Keep crisp until serving."
        )
        blocked = _prepare_change(
            port, ids, task_id, run_id, started.data["operation_id"], candidate,
            material_classification="non-material",
            governed_change_fields=["Decisions"],
        )
        assert not blocked.ok
        assert blocked.code == "INVALID_ARGUMENT"
        assert blocked.data["rule"] == "decision_attestation_not_applicable"


def test_prepare_decision_attestation_requires_every_changed_governed_field(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        run_id, started = _start_change(port, ids, context, task_id, reason="mixed governed diff")
        decision = "Human — Marco: Change the purpose to compare texture and aroma"
        candidate = (signed.title + "\n" + signed.body).replace(
            "Purpose: Compare texture",
            "Purpose: Compare texture and aroma",
        ).replace(
            "### Research basis",
            f"{decision}\n### Research basis",
        )
        current_before = port._current_content_version_id(context["generation_id"], task_id)

        blocked = _prepare_change(
            port,
            ids,
            task_id,
            run_id,
            started.data["operation_id"],
            candidate,
            governed_change_fields=["Decisions"],
        )
        assert not blocked.ok
        assert blocked.code == "GOVERNED_CHANGE_FIELDS_INCOMPLETE"
        assert blocked.data["missing_fields"] == ["Purpose"]
        assert port._current_content_version_id(context["generation_id"], task_id) == current_before

        accepted = _prepare_change(
            port,
            ids,
            task_id,
            run_id,
            started.data["operation_id"],
            candidate,
            governed_change_fields=["Purpose", "Decisions"],
        )
        assert accepted.ok, (accepted.code, accepted.http_status, accepted.data)
        assert accepted.data["agent_attested_decisions"] == [decision]


def test_prepare_change_consumes_exact_durable_grant_before_governed_activation(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        run_id, started = _start_change(port, ids, context, task_id)
        candidate = (signed.title + "\n" + signed.body).replace(
            "Purpose: Compare texture",
            "Purpose: Compare texture and aroma",
        )
        blocked = _prepare_change(
            port, ids, task_id, run_id, started.data["operation_id"], candidate
        )
        required = blocked.data["required_authorizations"]
        assert blocked.code == "CONFIRMATION_REQUIRED" and len(required) == 1

        admin_run = _next(ids)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=admin_run,
            owner="marco",
            agent="codex",
        )
        change = required[0]
        grant_result = port.execute(
            _call(
                "authorize-governed-change",
                run_id=admin_run,
                request_id=_next(ids),
                owner="marco",
                principal="admin",
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "field_name": change["field"],
                    "before": change["before"],
                    "after": change["after"],
                    "reason": "Marco approved exact Purpose change",
                },
            )
        )
        assert grant_result.ok, (grant_result.code, grant_result.http_status, grant_result.data)

        accepted = _prepare_change(
            port, ids, task_id, run_id, started.data["operation_id"], candidate
        )
        assert accepted.ok, (accepted.code, accepted.http_status, accepted.data)
        grant_id = uuid.UUID(grant_result.data["grant_id"])
        assert accepted.data["authorization_grant_ids"] == [str(grant_id)]
        state = session.get(wf.MarcoAuthorizationState, grant_id)
        assert state.state == "consumed"
        assert state.consumed_result_id == uuid.UUID(accepted.data["content_version_id"])
        events = list(
            session.scalars(
                select(wf.MarcoAuthorizationEvent)
                .where(wf.MarcoAuthorizationEvent.grant_id == grant_id)
                .order_by(wf.MarcoAuthorizationEvent.occurred_at)
            )
        )
        assert {event.event_kind for event in events} == {"reserved", "consumed"}
        assert len(events) == 2


def test_inspect_resolves_task_from_dish_argument(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        author_run = _next(ids)
        verifier_run = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=author_run)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=verifier_run,
            owner="verifier-owner",
            agent="codex",
        )
        port = _port(session, ids)
        started = _start_initial(port, ids, task_id=task_id, run_id=author_run)
        _prepare_for_verification(
            port, ids, task_id=task_id, operation_id=started.data["operation_id"], run_id=author_run
        )
        _start_verification(
            port, ids, task_id=task_id, operation_id=started.data["operation_id"], run_id=verifier_run
        )
        result = port.execute(
            _call(
                "inspect",
                run_id=verifier_run,
                request_id=_next(ids),
                owner="verifier-owner",
                principal="verification",
                arguments={
                    "dish": "123456789",
                    "operation_id": started.data["operation_id"],
                    "agent": "codex",
                    "independence_attestation": "I independently inspected this exact candidate.",
                },
            )
        )
    assert result.ok, (result.code, result.http_status, result.data)


def test_inspect_without_task_reference_still_requires_one(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        run_id = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        result = port.execute(
            _call(
                "inspect",
                run_id=run_id,
                request_id=_next(ids),
                owner="owner-1",
                principal="verification",
                arguments={"agent": "codex"},
            )
        )
    assert not result.ok
    assert result.code == "TASK_REQUIRED"


def test_inspect_with_unresolvable_dish_argument_does_not_accidentally_resolve(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        run_id = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        result = port.execute(
            _call(
                "inspect",
                run_id=run_id,
                request_id=_next(ids),
                owner="owner-1",
                principal="verification",
                arguments={"dish": "https://example.com/nonsense", "agent": "codex"},
            )
        )
    assert not result.ok
    assert result.code == "TASK_REQUIRED"


@pytest.mark.parametrize(
    ("command", "principal"),
    [
        ("prepare", "agent"),
        ("reject", "verification"),
        ("approve", "verification"),
        ("submit", "agent"),
    ],
)
def test_postgresql_planner_matches_shared_legal_actions(command: str, principal: str) -> None:
    workflow = WorkflowSnapshot(
        operation_status="open",
        operation_phase="prepare_required",
        persisted_actions=("prepare", "reject"),
        live_status="pending-research",
        live_section_gid="rq",
        verification_queue_gid="vq",
        verifier_established=False,
        latest_cycle_outcome=None,
        latest_cycle_route=None,
        validation_rules=(),
        operation_kind="initial",
    )
    allowed = legal_actions(workflow)
    snapshot = AuthoritativeSnapshot(
        generation_id=str(uuid.uuid4()),
        task_id=str(uuid.uuid4()),
        fence=AuthorityFence(1, 1, 1, "prepare_required"),
        workflow=workflow,
        task_exists=True,
    )

    plan = plan_command(
        snapshot=snapshot,
        intent=CanonicalCommandIntent(command, {}, principal, "owner", str(uuid.uuid4())),
        pinned_now=NOW,
    )

    assert plan.legal is (command in allowed)
    if not plan.legal:
        assert plan.result_code == "ACTION_NOT_LEGAL"
        assert plan.recovery_guidance["allowed_actions"] == tuple(allowed)


def test_planner_delegates_legality_and_adjudicates_exact_effects() -> None:
    workflow = WorkflowSnapshot(
        operation_status="open",
        operation_phase="prepare_required",
        persisted_actions=("prepare",),
        live_status="pending-research",
        live_section_gid="rq",
        verification_queue_gid="vq",
        verifier_established=False,
        latest_cycle_outcome=None,
        latest_cycle_route=None,
        validation_rules=(),
        operation_kind="initial",
    )
    snapshot = AuthoritativeSnapshot(
        generation_id=str(uuid.uuid4()),
        task_id=str(uuid.uuid4()),
        fence=AuthorityFence(1, 1, 1, "prepare_required"),
        workflow=workflow,
        task_exists=True,
    )
    plan = plan_command(
        snapshot=snapshot,
        intent=CanonicalCommandIntent("prepare", {}, "agent", "owner", str(uuid.uuid4())),
        pinned_now=NOW,
    )
    assert plan.legal is True
    assert [mutation.kind for mutation in plan.mutations] == [
        "activate_content_version",
        "place_verification_queue",
        "append_operation_step",
        "open_verification_cycle",
        "advance_operation",
    ]
    confirmed = adjudicate_effect(
        intended_identity="intent-1",
        observation=EffectObservation("intent-1", "intent-1", True, True, True, {"reread": 1}),
    )
    uncertain = adjudicate_effect(
        intended_identity="intent-1",
        observation=EffectObservation("intent-1", None, None, False, False, {}),
    )
    assert (confirmed.outcome, confirmed.retry_safe) == ("confirmed", False)
    assert (uncertain.outcome, uncertain.retry_safe) == ("uncertain", False)


def test_authoritative_sections_and_registry_bound_pagination(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    with session_scope(factory) as session:
        _import_one(session, ids, context, asana_gid="123456790")
        _import_one(session, ids, context, asana_gid="123456791")
        port = _port(session, ids)
        sections = port.execute(_call("sections", run_id=_next(ids)))
        assert sections.ok and sections.data["sections"][0]["workflow_role"] == "research_queue"
        first = port.execute(
            _call(
                "section-tasks",
                run_id=_next(ids),
                arguments={"section_gid": "1217084805070731", "page_size": 2},
            )
        )
        assert len(first.data["tasks"]) == 2
        assert first.data["next_cursor"]
        second = port.execute(
            _call(
                "section-tasks",
                run_id=_next(ids),
                arguments={
                    "section_gid": "1217084805070731",
                    "page_size": 2,
                    "cursor": first.data["next_cursor"],
                },
            )
        )
        assert len(second.data["tasks"]) == 1
        invalid = port.execute(
            _call(
                "section-tasks",
                run_id=_next(ids),
                arguments={
                    "section_gid": "1217084805070731",
                    "page_size": 3,
                    "cursor": first.data["next_cursor"],
                },
            )
        )
        assert invalid.ok is False
        assert invalid.code == "INVALID_ARGUMENT"
        assert invalid.http_status == 400
        assert invalid.data == {
            "message": "cursor is stale or belongs to another list query",
            "field": "cursor",
        }


def test_canonical_section_id_lists_tasks_without_section_gid(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port = _port(session, ids)
        result = port.execute(
            _call(
                "section-tasks",
                run_id=_next(ids),
                arguments={"section_id": str(context["section_id"])},
            )
        )

    assert result.ok
    assert [item["dish_id"] for item in result.data["tasks"]] == [str(task_id)]
    assert result.data["tasks"][0]["section_id"] == str(context["section_id"])
    assert result.data["tasks"][0]["task_gid"] == "123456789"


def test_read_resolves_canonical_dish_id_without_task_gid(workflow_db) -> None:
    factory, ids, _context, task_id = workflow_db
    with session_scope(factory) as session:
        port = _port(session, ids)
        result = port.execute(
            _call("read", run_id=_next(ids), arguments={"dish_id": str(task_id)})
        )

    assert result.ok
    assert result.data["dish_id"] == str(task_id)
    assert result.data["identity_binding"] == {
        "dish_id": str(task_id),
        "task_gid": "123456789",
    }


def test_unknown_canonical_read_and_section_ids_fail_locally(workflow_db) -> None:
    factory, ids, _context, _task_id = workflow_db
    unknown_dish = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    unknown_section = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    with session_scope(factory) as session:
        port = _port(session, ids)
        read_result = port.execute(
            _call("read", run_id=_next(ids), arguments={"dish_id": str(unknown_dish)})
        )
        section_result = port.execute(
            _call(
                "section-tasks",
                run_id=_next(ids),
                arguments={"section_id": str(unknown_section)},
            )
        )

    assert read_result.ok is False
    assert (read_result.code, read_result.http_status) == ("DISH_NOT_FOUND", 404)
    assert read_result.data == {"dish_reference": str(unknown_dish)}
    assert section_result.ok is False
    assert (section_result.code, section_result.http_status) == ("SECTION_NOT_FOUND", 404)
    assert section_result.data == {"section_reference": str(unknown_section)}


def test_start_resolves_canonical_dish_id_without_task_gid(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        result = port.execute(
            _call(
                "start",
                run_id=run_id,
                request_id=_next(ids),
                arguments={"dish_id": str(task_id), "kind": "initial", "agent": "claude"},
            )
        )

    assert result.ok, (result.code, result.http_status, result.data)
    assert result.data["operation_id"]


def test_legacy_task_gid_alias_resolves_locally_for_start(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        result = port.execute(
            _call(
                "start",
                run_id=run_id,
                request_id=_next(ids),
                arguments={"task_gid": "123456789", "kind": "initial", "agent": "claude"},
            )
        )

    assert result.ok, (result.code, result.http_status, result.data)


def test_safe_reclaim_is_postgresql_native_different_run_recovery(workflow_db, monkeypatch) -> None:
    factory, ids, context, task_id = workflow_db
    source_run = _next(ids)
    successor_run = _next(ids)
    from dish_tool import backend as asana_backend

    monkeypatch.setattr(
        asana_backend.AsanaBackend,
        "__init__",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("PostgreSQL safe-reclaim must not construct Asana")
        ),
    )
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=source_run)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=successor_run,
            owner="successor-owner",
        )
        port = _port(session, ids)
        started = _start_initial(port, ids, task_id=task_id, run_id=source_run)
        later = NOW + timedelta(minutes=11)
        same_run = port.execute(
            CommandCall(
                command_name="safe-reclaim",
                arguments={
                    "submission_id": started.data["operation_id"],
                    "lease_id": started.data["lease_id"],
                    "agent": "claude",
                },
                owner_id="owner-1",
                principal_class="agent",
                run_id=source_run,
                request_id=_next(ids),
                now=later,
            )
        )
        assert not same_run.ok
        assert same_run.code == "SAFE_RECLAIM_REQUIRES_DIFFERENT_RUN"

        reclaimed = port.execute(
            CommandCall(
                command_name="safe-reclaim",
                arguments={
                    "submission_id": started.data["operation_id"],
                    "lease_id": started.data["lease_id"],
                    "agent": "claude",
                },
                owner_id="successor-owner",
                principal_class="agent",
                run_id=successor_run,
                request_id=_next(ids),
                now=later,
            )
        )
        assert reclaimed.ok, (reclaimed.code, reclaimed.http_status, reclaimed.data)
        successor_id = uuid.UUID(reclaimed.data["successor_operation_id"])
        source = session.get(wf.WorkflowOperation, uuid.UUID(started.data["operation_id"]))
        successor = session.get(wf.WorkflowOperation, successor_id)
        edge = session.scalar(
            select(wf.OperationSuccessionEdge).where(
                wf.OperationSuccessionEdge.source_operation_id == source.operation_id
            )
        )
        assert source.lifecycle == "abandoned"
        assert source.terminal_outcome == "safe_reclaimed"
        assert successor.lifecycle == "open"
        assert successor.predecessor_operation_id == source.operation_id
        assert edge.successor_operation_id == successor.operation_id
        assert reclaimed.data["agent_action"]["arguments"]["prepared_operation_id"] == str(successor_id)

        source_reclaim = port.execute(
            CommandCall(
                command_name="start",
                arguments={
                    "dish_id": str(task_id),
                    "agent": "claude",
                    "kind": "initial",
                    "prepared_operation_id": str(successor_id),
                },
                owner_id="owner-1",
                principal_class="agent",
                run_id=source_run,
                request_id=_next(ids),
                now=later,
            )
        )
        assert not source_reclaim.ok
        assert source_reclaim.code == "SAFE_RECLAIM_SOURCE_RUN_FORBIDDEN"

        claimed = port.execute(
            CommandCall(
                command_name="start",
                arguments={
                    "dish_id": str(task_id),
                    "agent": "claude",
                    "kind": "initial",
                    "prepared_operation_id": str(successor_id),
                },
                owner_id="successor-owner",
                principal_class="agent",
                run_id=successor_run,
                request_id=_next(ids),
                now=later,
            )
        )
        assert claimed.ok, (claimed.code, claimed.http_status, claimed.data)
        assert claimed.data["operation_id"] == str(successor_id)
        assert claimed.data["claimed_prepared_successor"] is True


def test_safe_reclaimed_change_intent_uses_only_exact_committed_successor_claim(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, _signed = _signed_ready_baseline(session, ids, context, task_id)
        source_run, started = _start_change(port, ids, context, task_id)
        successor_run = _next(ids)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=successor_run,
            owner="successor-owner",
            agent="gpt",
        )
        later = NOW + timedelta(minutes=11)
        reclaimed = port.execute(CommandCall(
            command_name="safe-reclaim",
            arguments={
                "submission_id": started.data["operation_id"],
                "lease_id": started.data["lease_id"],
                "agent": "gpt",
            },
            owner_id="successor-owner",
            principal_class="agent",
            run_id=successor_run,
            request_id=_next(ids),
            now=later,
        ))
        assert reclaimed.ok, (reclaimed.code, reclaimed.data)
        successor_id = uuid.UUID(reclaimed.data["successor_operation_id"])
        successor = session.get(wf.WorkflowOperation, successor_id)
        with pytest.raises(CommandRuleError) as error:
            port._change_intent(successor)
        assert error.value.code == "CHANGE_INTENT_MISSING"

        claimed = port.execute(CommandCall(
            command_name="start",
            arguments={
                "task_id": str(task_id),
                "prepared_operation_id": str(successor_id),
                "kind": "change",
                "agent": "gpt",
                "change_level": "large",
                "change_reason": "use full-fat yoghurt",
            },
            owner_id="successor-owner",
            principal_class="agent",
            run_id=successor_run,
            request_id=_next(ids),
            now=later,
        ))
        assert claimed.ok, (claimed.code, claimed.data)
        assert port._change_intent(successor) == ("large", "use full-fat yoghurt")

        claim = session.scalar(select(wf.CommandExecution).where(
            wf.CommandExecution.operation_id == successor_id,
            wf.CommandExecution.command_name == "start",
            wf.CommandExecution.status == "committed",
        ))
        original_intent = claim.canonical_intent
        for bad_arguments in (
            {**original_intent["arguments"], "prepared_operation_id": str(uuid.uuid4())},
            {**original_intent["arguments"], "change_reason": ""},
        ):
            claim.canonical_intent = {**original_intent, "arguments": bad_arguments}
            with pytest.raises(CommandRuleError) as error:
                port._change_intent(successor)
            assert error.value.code == "CHANGE_INTENT_MISSING"
        claim.canonical_intent = original_intent

        actor = session.scalar(select(wf.OperationActorFact).where(
            wf.OperationActorFact.command_execution_id == claim.execution_id,
        ))
        original_agent = actor.agent
        actor.agent = "unrelated-agent"
        with pytest.raises(CommandRuleError) as error:
            port._change_intent(successor)
        assert error.value.code == "CHANGE_INTENT_MISSING"
        actor.agent = original_agent

        claim.status = "failed"
        with pytest.raises(CommandRuleError) as error:
            port._change_intent(successor)
        assert error.value.code == "CHANGE_INTENT_MISSING"
        claim.status = "committed"

        duplicate_id = _claimed_execution(
            session, ids, context, task_id, command_name="start"
        )
        duplicate = session.get(wf.CommandExecution, duplicate_id)
        duplicate.operation_id = successor_id
        duplicate.status = "committed"
        duplicate.claim_owner = None
        duplicate.claim_token = None
        duplicate.claim_expires_at = None
        duplicate.terminal_at = later
        duplicate.canonical_intent = original_intent
        session.flush()
        with pytest.raises(CommandRuleError) as error:
            port._change_intent(successor)
        assert error.value.code == "CHANGE_INTENT_MISSING"


def test_postgresql_governed_large_change_without_marco_decision_returns_to_chat(
    workflow_db, monkeypatch
) -> None:
    factory, ids, context, task_id = workflow_db
    from dish_tool import backend as asana_backend

    monkeypatch.setattr(
        asana_backend.AsanaBackend,
        "__init__",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("PostgreSQL connected correction must not construct Asana")
        ),
    )
    with session_scope(factory) as session:
        port, _author_run, verifier_run, started, prepared, _inspection = _verification_ready(
            session, ids, context, task_id
        )
        reviewed = session.get(
            models.ContentVersion, uuid.UUID(prepared.data["content_version_id"])
        )
        candidate_text = (reviewed.title + "\n" + reviewed.body).replace(
            "Purpose: Compare texture",
            "Purpose: Compare texture and aroma",
        )
        blocked = port.execute(
            _call(
                "reject",
                run_id=verifier_run,
                request_id=_next(ids),
                owner="verifier-owner",
                principal="verification",
                arguments={
                    "task_id": str(task_id),
                    "submission_id": started.data["operation_id"],
                    "agent": "codex",
                    "reason": "Purpose change needs Marco's choice",
                    "route": "large",
                    "model": "test-verifier",
                    "file_text": candidate_text,
                    "governed_change_fields": ["Purpose"],
                },
            )
        )
        assert not blocked.ok
        assert blocked.code == "CONFIRMATION_REQUIRED"
        assert blocked.data["rule"] == "marco_chat_decision_required"
        assert blocked.data["required_governed_fields"] == ["Purpose"]
        operation = session.get(
            wf.WorkflowOperation, uuid.UUID(started.data["operation_id"])
        )
        assert operation.phase == "await_verification"
        cycle = port._latest_cycle(operation.operation_id)
        assert cycle.lifecycle == "open"
        assert session.scalar(
            select(func.count()).select_from(wf.HumanReviewRequirement)
        ) == 0

def test_governed_large_change_with_exact_marco_decision_opens_fresh_verification(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, _author_run, verifier_run, started, prepared, _inspection = _verification_ready(
            session, ids, context, task_id
        )
        reviewed = session.get(
            models.ContentVersion, uuid.UUID(prepared.data["content_version_id"])
        )
        decision = (
            "Human — Marco: Change Purpose to texture and aroma and keep the finish crisp and warm, "
            "2026-10-11"
        )
        candidate_text = (
            (reviewed.title + "\n" + reviewed.body)
            .replace("Purpose: Compare texture", "Purpose: Compare texture and aroma")
            .replace("Locks: Keep crisp", "Locks: Keep crisp and warm")
            .replace("### Research basis", f"{decision}\n### Research basis")
        )
        accepted = port.execute(
            _call(
                "reject",
                run_id=verifier_run,
                request_id=_next(ids),
                owner="verifier-owner",
                principal="verification",
                arguments={
                    "task_id": str(task_id),
                    "submission_id": started.data["operation_id"],
                    "agent": "codex",
                    "reason": "Apply Marco's exact governed choice",
                    "route": "large",
                    "model": "test-verifier",
                    "file_text": candidate_text,
                    "governed_change_fields": ["Purpose", "Locks", "Decisions"],
                },
            )
        )
        assert accepted.ok, (accepted.code, accepted.http_status, accepted.data)
        assert accepted.data["route"] == "large"
        assert accepted.data["new_cycle_id"]
        assert accepted.data["verification_hold"] is False
        operation = session.get(
            wf.WorkflowOperation, uuid.UUID(started.data["operation_id"])
        )
        assert operation.phase == "await_verification"
        current = session.get(
            models.ContentVersion,
            port._current_content_version_id(context["generation_id"], task_id),
        )
        assert "Purpose: Compare texture and aroma" in current.body
        assert "Locks: Keep crisp and warm" in current.body
        assert decision in current.body
        assert session.scalar(
            select(func.count()).select_from(wf.HumanReviewRequirement)
        ) == 0

def test_governed_large_change_requires_every_changed_field_attested(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, _author_run, verifier_run, started, prepared, _inspection = _verification_ready(
            session, ids, context, task_id
        )
        reviewed = session.get(
            models.ContentVersion, uuid.UUID(prepared.data["content_version_id"])
        )
        decision = "Human — Marco: Change both Purpose and Locks, 2026-10-11"
        candidate_text = (
            (reviewed.title + "\n" + reviewed.body)
            .replace("Purpose: Compare texture", "Purpose: Compare texture and aroma")
            .replace("Locks: Keep crisp", "Locks: Keep crisp and warm")
            .replace("### Research basis", f"{decision}\n### Research basis")
        )
        blocked = port.execute(
            _call(
                "reject",
                run_id=verifier_run,
                request_id=_next(ids),
                owner="verifier-owner",
                principal="verification",
                arguments={
                    "task_id": str(task_id),
                    "submission_id": started.data["operation_id"],
                    "agent": "codex",
                    "reason": "Incomplete governed-field attestation",
                    "route": "large",
                    "model": "test-verifier",
                    "file_text": candidate_text,
                    "governed_change_fields": ["Purpose", "Decisions"],
                },
            )
        )
        assert not blocked.ok
        assert blocked.code == "GOVERNED_CHANGE_FIELDS_INCOMPLETE"
        assert blocked.data["missing_fields"] == ["Locks"]

def test_postgresql_queue_hides_expired_lease_as_system_noise(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    author_run = _next(ids)
    admin_run = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session, generation_id=context["generation_id"], run_id=author_run
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=admin_run,
            owner="marco",
            agent="marco",
        )
        port = _port(session, ids)
        started = _start_initial(port, ids, task_id=task_id, run_id=author_run)
        lease = session.get(wf.ServiceLease, uuid.UUID(started.data["lease_id"]))
        lease.issued_at = NOW - timedelta(minutes=2)
        lease.expires_at = NOW - timedelta(minutes=1)

        queued = port.execute(
            _call("queue", run_id=admin_run, owner="marco", principal="admin")
        )

        assert queued.ok
        assert queued.data["needs_you_count"] == 0
        assert queued.data["system_count"] == 1
        assert queued.data["issue_items"][0]["needs_you"] is False
        assert queued.data["issue_items"][0]["queue_group"] == "system"
        assert queued.data["issue_items"][0]["signals"] == [
            {
                "kind": "expired_lease",
                "category": "system",
                "summary": "The actor lease expired and is system-recoverable.",
            }
        ]


def test_create_commits_one_authoritative_bundle_and_exact_replay(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id, request_id = _next(ids), _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        call = _call(
            "create",
            run_id=run_id,
            request_id=request_id,
            arguments={"title": "New governed dish"},
        )
        first = port.execute(call)
        replay = port.execute(call)
        created = session.scalar(
            select(models.DishTask).where(models.DishTask.task_id == uuid.UUID(first.data["dish_id"]))
        )
        assert first.ok and created.creation_route == "create"
        assert first.data["dish_id"] == first.data["task_id"]
        assert first.data["section_id"] == str(context["section_id"])
        assert replay.ok and replay.request_replayed is True
        assert session.scalar(
            select(func.count()).select_from(models.DishTask).where(models.DishTask.creation_route == "create")
        ) == 1
        assert session.scalar(
            select(func.count()).select_from(wf.ServiceRequestOutcome).where(
                wf.ServiceRequestOutcome.request_id == request_id
            )
        ) == 1


def test_planning_challenge_then_fresh_start_opens_exact_operation(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        first = port.execute(
            _call(
                "start",
                run_id=run_id,
                request_id=_next(ids),
                arguments={"task_id": str(task_id), "kind": "planning", "agent": "claude"},
            )
        )
        assert first.code == "CONFIRMATION_REQUIRED"
        assert session.scalar(select(func.count()).select_from(wf.CommandExecution)) == 0
        second = port.execute(
            _call(
                "start",
                run_id=run_id,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "kind": "planning",
                    "agent": "claude",
                    "intent_challenge_id": first.data["intent_challenge_id"],
                    "intent_basis": "user_requested",
                },
            )
        )
        operation = session.get(wf.WorkflowOperation, uuid.UUID(second.data["operation_id"]))
        lease = session.get(wf.ServiceLease, uuid.UUID(second.data["lease_id"]))
        assert second.ok and operation.kind == "planning"
        assert second.data["operation_kind"] == "planning"
        assert lease.operation_id == operation.operation_id and lease.state == "active"
        challenge = session.get(
            wf.PlanningIntentChallenge, uuid.UUID(first.data["intent_challenge_id"])
        )
        assert challenge.state == "consumed"


def test_protocol_authenticates_before_loading_body(workflow_db) -> None:
    factory, ids, _context, _task_id = workflow_db
    loaded = False

    def body_loader():
        nonlocal loaded
        loaded = True
        return {"client": {"run_id": str(_next(ids))}, "arguments": {}}

    with session_scope(factory) as session:
        service = PostgresProtocolService(
            _port(session, ids),
            ScopedBearerAuthenticator(action_token="action-secret", private_token="private-secret"),
        )
        with pytest.raises(AuthenticationError):
            service.handle(
                command_name="sections",
                authorization="Bearer wrong",
                body_loader=body_loader,
                owner_id="owner-1",
                now=NOW,
            )
        assert loaded is False


def test_document_authority_returns_canonical_native_section_uuid() -> None:
    section_id = uuid.UUID("123e4567-e89b-12d3-a456-426614174000")
    native = TASK.replace(
        "Destination section: Sichuan — 12345",
        f"Destination section: Sichuan — section:{section_id}",
    )
    parts = parse_canonical_document(file_text=native)
    assert destination_section_id(parts.document) == section_id


def test_planning_prepare_accepts_native_destination_before_runtime_switch(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        section_id = _install_native_planning_catalog(
            session, ids, context, establish_runtime=False
        )
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        started = _start_planning_operation(
            port, ids, task_id=task_id, run_id=run_id
        )
        read = port.execute(
            _call(
                "read",
                run_id=run_id,
                principal="reader",
                arguments={"dish_id": str(task_id), "agent": "claude"},
            )
        )
        assert read.ok, (read.code, read.http_status, read.data)
        assert read.data["prepare_input"] == {
            "requires_complete_document": False,
            "assembly": "Planning brief body",
            "body_only_valid": True,
        }
        planning = f"""### Planning brief
Dish candidate: Test dish
Purpose: Compare texture
Role: main
Priors: None
Locks: Keep crisp
Exemptions: None
Research emphasis: Compare two hydration levels
Destination section: Sichuan — section:{section_id}
"""
        prepared = port.execute(
            _call(
                "prepare",
                run_id=run_id,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": planning,
                    "agent": "claude",
                    "model": "test-model",
                },
            )
        )
        assert prepared.ok, (prepared.code, prepared.http_status, prepared.data)
        state = session.get(models.DishState, (context["generation_id"], task_id))
        current = session.get(models.ContentVersion, state.current_content_version_id)
        assert f"Destination section: Sichuan — section:{section_id}" in current.body


def test_planning_runtime_pointer_requires_native_destination_and_exact_identity(
    workflow_db,
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _add_destination_section(session, ids, context, external_id="12345")
        section_id = _install_native_planning_catalog(
            session, ids, context, establish_runtime=True
        )
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        started = _start_planning_operation(
            port, ids, task_id=task_id, run_id=run_id
        )
        base = """### Planning brief
Dish candidate: Test dish
Purpose: Compare texture
Role: main
Priors: None
Locks: Keep crisp
Exemptions: None
Research emphasis: Compare two hydration levels
Destination section: {destination}
"""

        legacy = port.execute(
            _call(
                "prepare",
                run_id=run_id,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": base.format(destination="Sichuan — 12345"),
                    "agent": "claude",
                    "model": "test-model",
                },
            )
        )
        assert not legacy.ok
        assert legacy.code == "VALIDATION_FAILED"
        assert legacy.data["rule"] == "planning_destination_native_required"

        mismatch = port.execute(
            _call(
                "prepare",
                run_id=run_id,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": base.format(
                        destination=f"Wrong name — section:{section_id}"
                    ),
                    "agent": "claude",
                    "model": "test-model",
                },
            )
        )
        assert not mismatch.ok
        assert mismatch.code == "VALIDATION_FAILED"
        assert mismatch.data["rule"] == "planning_destination_identity_mismatch"

        native = port.execute(
            _call(
                "prepare",
                run_id=run_id,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": base.format(
                        destination=f"Sichuan — section:{section_id}"
                    ),
                    "agent": "claude",
                    "model": "test-model",
                },
            )
        )
        assert native.ok, (native.code, native.http_status, native.data)


@pytest.mark.parametrize("start_away_from_research", [False, True])
@pytest.mark.parametrize("external_projection_enabled", [True, False])
def test_planning_prepare_matches_production_handoff_without_verification(
    workflow_db,
    monkeypatch,
    start_away_from_research: bool,
    external_projection_enabled: bool,
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    planning = """### Planning brief
Dish candidate: Test dish
Purpose: Compare texture
Role: main
Priors: None
Locks: Keep crisp
Exemptions: None
Research emphasis: Compare two hydration levels
Destination section: Sichuan — 12345
"""
    with session_scope(factory) as session:
        if not external_projection_enabled:
            monkeypatch.setattr(
                "dish_pg.command_port.external_projection_required",
                lambda *_args, **_kwargs: False,
            )
            monkeypatch.setattr(
                "dish_pg.command_effect_runtime.external_projection_required",
                lambda *_args, **_kwargs: False,
            )
        destination_section_id = _add_destination_section(
            session, ids, context, external_id="12345"
        )
        if start_away_from_research:
            state = session.get(
                models.DishState,
                (context["generation_id"], task_id),
            )
            membership = session.get(
                models.TaskMembershipHead, (context["generation_id"], task_id)
            )
            mutation = DishRepository(session).begin_scalar_mutation(
                generation_id=context["generation_id"],
                task_id=task_id,
                expected_dish_version=state.dish_version,
                expected_membership_revision=membership.membership_revision,
                source=ScalarMutationSource(
                    route="import",
                    import_run_id=context["import_run_id"],
                    occurred_at=NOW,
                ),
            )
            mutation.place(
                section_id=destination_section_id,
                registry_version_id=state.registry_version_id,
            )
            mutation.finalize()
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        challenge = port.execute(
            _call(
                "start",
                run_id=run_id,
                request_id=_next(ids),
                arguments={"task_id": str(task_id), "kind": "planning", "agent": "claude"},
            )
        )
        assert challenge.code == "CONFIRMATION_REQUIRED"
        started = port.execute(
            _call(
                "start",
                run_id=run_id,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "kind": "planning",
                    "agent": "claude",
                    "intent_challenge_id": challenge.data["intent_challenge_id"],
                    "intent_basis": "user_requested",
                },
            )
        )
        assert started.ok
        prepared = port.execute(
            _call(
                "prepare",
                run_id=run_id,
                request_id=_next(ids),
                arguments={
                    "task_id": str(task_id),
                    "operation_id": started.data["operation_id"],
                    "file_text": planning,
                    "agent": "claude",
                    "model": "test-model",
                },
            )
        )
        assert prepared.ok, (prepared.code, prepared.http_status, prepared.data)
        assert prepared.data["handoff"] == "planning-to-research"
        assert prepared.data["dish_id"] == str(task_id)
        assert prepared.data["required_start_kind"] == "initial"
        assert prepared.data["allowed_actions"] == ["start"]
        assert prepared.data["cycle_id"] is None
        assert (prepared.data["placement_projection_event_id"] is not None) is (
            start_away_from_research and external_projection_enabled
        )
        assert "_placement_changed" not in prepared.data

        asana_alias = session.scalar(
            select(models.TaskExternalAlias).where(
                models.TaskExternalAlias.task_id == task_id,
                models.TaskExternalAlias.external_system == "asana",
                models.TaskExternalAlias.state == "active",
            )
        )
        assert asana_alias is not None
        session.delete(asana_alias)
        session.flush()

        resting = port.execute(
            _call("read", run_id=run_id, arguments={"dish_id": str(task_id)})
        )
        assert resting.ok, (resting.code, resting.http_status, resting.data)
        assert resting.data["dish_id"] == str(task_id)
        assert resting.data["identity_binding"] == {
            "dish_id": str(task_id),
            "task_gid": None,
        }
        assert resting.task_gid is None
        assert resting.allowed_actions == ("start",)
        assert resting.data["required_start_kind"] == "initial"
        assert resting.data["agent_action"] == {
            "command": "start",
            "arguments": {"dish_id": str(task_id), "kind": "initial"},
        }

        operation = session.get(wf.WorkflowOperation, uuid.UUID(started.data["operation_id"]))
        assert operation.lifecycle == "completed"
        assert operation.phase == "completed"
        assert operation.terminal_outcome == "planning_handoff_confirmed"
        assert session.scalar(
            select(func.count()).select_from(wf.VerificationCycle).where(
                wf.VerificationCycle.operation_id == operation.operation_id
            )
        ) == 0

        state = session.get(models.DishState, (context["generation_id"], task_id))
        current = session.get(models.ContentVersion, state.current_content_version_id)
        assert current.body.startswith("### Planning brief\n")
        assert "Destination section: Sichuan — 12345" in current.body
        assert state.section_id == context["section_id"]


# Exact fields from the independent Research/Verification R1 handoff (2026-11-24).
_SIDE_HANDOFF = {'Role': 'non-main — side; normal 150 g cabbage portion plus dressing, not a complete meal.',
 'Portions': '1 non-main side for Marco, explicitly selected and approved; one batch, eaten in one '
             'sitting.',
 'Exemptions': '[nutrition-fat] — R1 only, unchanged cold cabbage side for Marco, one portion of '
               '150 g cabbage plus the exact dressing; total fat approved estimate 12 g, fixed '
               'maximum 13.2 g; saturated fat approved estimate 3.5 g, fixed maximum 3.85 g; '
               'actual Human — Marco Decision dated 2026-11-24 below. Caps are the standing 10% '
               'allowance, not additional words attributed to Marco. No percentage-policy '
               'exemption and no exemption for any linked main or other record.',
 'Decision': "Human — Marco: 'Keep this exact one-portion recipe. I approve12g total fat and3.5g "
             "saturated fat for it.' Actual answer, 2026-11-24, supplied verbatim in input.md R1. "
             "Applies only to R1's unchanged one-portion recipe. No additional reason or offered "
             'alternatives were supplied; do not invent them. Origin is the supplied answer, not a '
             'new approval obtained by this Research run.',
 'Quantities': '- 150 g cabbage, finely sliced\n'
               '- 8 g olive oil\n'
               '- 10 g grated cheese\n'
               '- 10 ml lemon juice',
 'Method': '1. Weigh the cabbage, olive oil and grated cheese; measure the lemon juice. Finely '
           "slice the cabbage with the owned chef's knife and board. Set out a mixing bowl and "
           'whisk.\n'
           '2. Whisk the olive oil, grated cheese and lemon juice together as the dressing.\n'
           '3. Toss the cabbage thoroughly with all the dressing.\n'
           '4. Rest ten minutes, then serve the whole portion cold, including all dressing. '
           '(input.md, R1 supplied coherent source capture; equipment.md.)'}


def test_non_main_fat_exemption_signing_and_submission(workflow_db):
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        _add_destination_section(session, ids, context)
        author_run, verifier_run = _next(ids), _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=author_run)
        _register_run(session, generation_id=context["generation_id"], run_id=verifier_run,
                      owner="verifier-owner", agent="codex")
        port = _port(session, ids)
        started = _start_initial(port, ids, task_id=task_id, run_id=author_run)
        research = TASK.replace("Portions: one sitting", f"Portions: {_SIDE_HANDOFF['Portions']}").replace(
            "100 g test ingredient", _SIDE_HANDOFF["Quantities"]
        ).replace("1. Cook it.", _SIDE_HANDOFF["Method"]).replace(
            "Role: non-main — small side for comparison", f"Role: {_SIDE_HANDOFF['Role']}"
        )
        prepared = port.execute(_call("prepare", run_id=author_run, request_id=_next(ids), arguments={
            "task_id": str(task_id), "operation_id": started.data["operation_id"],
            "file_text": research, "agent": "claude", "model": "test-researcher",
        }))
        assert prepared.ok, (prepared.code, prepared.data)
        _start_verification(port, ids, task_id=task_id, operation_id=started.data["operation_id"],
                            run_id=verifier_run)
        inspected = _inspect(port, ids, task_id=task_id, operation_id=started.data["operation_id"],
                             run_id=verifier_run)
        reviewed = session.get(models.ContentVersion, uuid.UUID(prepared.data["content_version_id"]))
        candidate = (reviewed.title + "\n" + reviewed.body).replace(
            "Exemptions: None", f"Exemptions: {_SIDE_HANDOFF['Exemptions']}"
        ).replace("### Research basis", f"{_SIDE_HANDOFF['Decision']}\n### Research basis")
        approved = port.execute(_call(
            "approve", run_id=verifier_run, request_id=_next(ids),
            owner="verifier-owner", principal="verification", arguments={
                "task_id": str(task_id), "operation_id": started.data["operation_id"],
                "agent": "codex", "model": "test-verifier", "correction": "small",
                "file_text": candidate, "reviewed_identity": reviewed.content_identity,
                "semantic_review_complete": True, "provenance_complete": True,
                "governed_change_fields": ["Exemptions", "Decisions"],
            },
        ))
        assert approved.ok, (approved.code, approved.data)
        submitted = port.execute(_call("submit", run_id=author_run, request_id=_next(ids), arguments={
            "task_id": str(task_id), "operation_id": started.data["operation_id"],
        }))
        assert submitted.ok, (submitted.code, submitted.data)
        current = session.get(models.ContentVersion,
                              port._current_content_version_id(context["generation_id"], task_id))
        document = parse_canonical_document(
            title=current.title, body=current.body, expected_status="ready"
        ).document
        assert document.planning_brief.values["Exemptions"] == _SIDE_HANDOFF["Exemptions"]
        assert document.planning_brief.values["Role"] == _SIDE_HANDOFF["Role"]
        assert f"Portions: {_SIDE_HANDOFF['Portions']}" in current.body
        assert _SIDE_HANDOFF["Quantities"] in current.body
        assert document.decisions[-1] == _SIDE_HANDOFF["Decision"]
        signoff = session.get(wf.VerificationSignoff, uuid.UUID(approved.data["signoff_id"]))
        assert signoff.inspection_id == uuid.UUID(inspected.data["inspection_id"])
        assert signoff.signed_content_version_id == current.content_version_id
        assert "Codex" in document.state.values["Verified by"]


@pytest.mark.parametrize("tags", [
    "[nutrition-kcal]", "[nutrition-protein]",
    "[nutrition-fat] [nutrition-kcal]", "[nutrition-fat] [nutrition-protein]",
])
def test_non_main_main_meal_exemptions_fail_before_content_write(workflow_db, tags):
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        port, signed = _signed_ready_baseline(session, ids, context, task_id)
        run_id, started = _start_change(port, ids, context, task_id)
        candidate = (signed.title + "\n" + signed.body).replace(
            "Exemptions: None", f"Exemptions: {tags} — proposed side exemption"
        )
        current_before = port._current_content_version_id(context["generation_id"], task_id)
        counts_before = [session.scalar(select(func.count()).select_from(model)) for model in
                         (models.ContentVersion, wf.VerificationSignoff)]
        rejected = _prepare_change(port, ids, task_id, run_id, started.data["operation_id"], candidate)
        assert not rejected.ok
        assert rejected.code == "VALIDATION_FAILED"
        assert "calorie or protein exemptions" in rejected.data["contradictions"][0]
        assert port._current_content_version_id(context["generation_id"], task_id) == current_before
        assert [session.scalar(select(func.count()).select_from(model)) for model in
                (models.ContentVersion, wf.VerificationSignoff)] == counts_before
