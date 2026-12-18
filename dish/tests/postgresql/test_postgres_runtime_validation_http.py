from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import delete, func, select

from dish_pg import models
from dish_pg import postgres_service as postgres_service_module
from dish_pg import stage3_models as wf
from dish_pg.command_contract import ACTION_COMMANDS, validate_postgres_action_request
from dish_pg.command_effects import effect_spec_for
from dish_pg.command_port import CommandResult
from dish_pg.connected_command_spec import result_envelope_schema
from dish_pg.database import session_scope
from dish_pg.postgres_service import PostgresRuntimeService
from dish_pg.transition import ProjectionService
from dish_pg.workflow import RequestSpec, WorkflowAuthorityService, sha256_json
from dish_service import admin_cli, cli, mcp_server, native_mcp_server
from dish_service.client import DishAdminServiceClient, DishServiceClient
from dish_service.config import ServiceConfig
from dish_service.http import DishHTTPServer
from dish_service.leases import ServicePrincipal
from dish_tool.errors import DishRuleError
from tests.support.canonical import TASK
from tests.support.postgresql.command import (
    _call,
    _add_destination_section,
    _add_verification_queue,
    _port,
    _prepare_for_verification,
    _start_initial,
    _start_verification,
)
from tests.support.postgresql.core import _import_one
from tests.support.postgresql.runtime_validation import (
    _post_json,
    runtime_service,
    without_replay_metadata,
)
from tests.support.postgresql.workflow import NOW, _next, _register_run, workflow_db
from tests.support.postgresql.native_read_authority import _install_native_read_authority
from tests.support.thread_teardown import start_server_thread, stop_server


def _open_operation(session, ids, context, task_id):
    operation_id = _next(ids)
    session.add(
        wf.WorkflowOperation(
            operation_id=operation_id,
            generation_id=context["generation_id"],
            task_id=task_id,
            kind="change",
            lifecycle="completed",
            phase="terminal",
            persisted_actions=[],
            import_run_id=context["import_run_id"],
            creation_request_id=None,
            creation_execution_id=None,
            contract_binding_id=context["binding_id"],
            predecessor_operation_id=None,
            terminal_outcome="submitted",
            operation_revision=1,
            created_at=NOW,
            terminal_at=NOW,
        )
    )
    session.flush()
    return operation_id


def _active_actor_lease(session, ids, context, task_id, operation_id, run_id):
    lease_id = _next(ids)
    session.add(
        wf.ServiceLease(
            lease_id=lease_id,
            generation_id=context["generation_id"],
            task_id=task_id,
            operation_id=operation_id,
            run_id=run_id,
            import_run_id=None,
            source_run_id=None,
            owner_id="owner-1",
            lease_kind="actor",
            actor_role="author",
            actor_attempt_sequence=1,
            verification_cycle_id=None,
            state="active",
            issued_at=NOW,
            expires_at=NOW + timedelta(minutes=15),
            lease_revision=1,
            terminal_at=None,
        )
    )
    session.flush()
    return lease_id


def test_mcp_cooked_discovery_invalid_since_is_a_schema_valid_normal_result(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, _context, _task_id = workflow_db
    run_id = _next(ids)
    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")

    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-mcp-invalid-since")
        adapter = mcp_server.DishMCPAdapter(
            action_url=f"http://127.0.0.1:{server.server_address[1]}",
            action_token="postgres-action-token",
        )
        try:
            for tool_name, command in (
                ("dish_query", "query"),
                ("dish_cooked_updates", "cooked-updates"),
            ):
                tool = mcp_server.DishTool(
                    next(
                        item
                        for item in mcp_server.TOOLS
                        if item["name"] == tool_name
                    ),
                    adapter,
                )
                result = asyncio.run(
                    tool.run(
                        {
                            "client": {"run_id": str(run_id)},
                            "arguments": {
                                "since": "not-an-iso-timestamp",
                                "agent": "gpt",
                            },
                        }
                    )
                )

                assert tool_name == tool.name
                assert result.is_error is False
                payload = result.structured_content
                assert payload is not None
                assert payload["ok"] is False
                assert payload["command"] == command
                assert payload["code"] == "INVALID_ARGUMENT"
                assert payload["http_status"] == 400
                assert payload["data"]["request_replayed"] is False
                Draft202012Validator(result_envelope_schema(command=command)).validate(
                    payload
                )
        finally:
            stop_server(server, thread)


def test_action_reclaim_rejects_agent_mismatch_and_bootstraps_fresh_run(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, task_id = workflow_db
    author_run = _next(ids)
    verifier_run = _next(ids)
    mismatched_run = _next(ids)
    replacement_run = _next(ids)
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=author_run,
            owner="owner-1",
            agent="claude",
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
            run_id=mismatched_run,
            owner="gpt-action",
            agent="codex",
        )
        port = _port(session, ids)
        started = _start_initial(
            port,
            ids,
            task_id=task_id,
            run_id=author_run,
            agent="claude",
        )
        _prepare_for_verification(
            port,
            ids,
            task_id=task_id,
            operation_id=started.data["operation_id"],
            run_id=author_run,
            agent="claude",
        )
        verification = _start_verification(
            port,
            ids,
            task_id=task_id,
            operation_id=started.data["operation_id"],
            run_id=verifier_run,
            owner="verifier-owner",
            agent="codex",
        )
        assert session.get(wf.ServiceRun, replacement_run) is None

    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")

    def call(
        base: str,
        command: str,
        arguments: dict[str, object],
        *,
        run_id=replacement_run,
    ) -> dict[str, object]:
        client = {"run_id": str(run_id)}
        if command != "read":
            client["request_id"] = str(_next(ids))
        status, result = _post_json(
            f"{base}/v1/action/{command}",
            token="postgres-action-token",
            body={
                "client": client,
                "arguments": arguments,
            },
        )
        assert status == 200, result
        return result

    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="fresh-verifier-reclaim-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            mismatched = call(
                base,
                "read",
                {"dish_id": str(task_id), "agent": "gpt"},
                run_id=mismatched_run,
            )
            assert mismatched["allowed_actions"] == []
            assert mismatched["data"]["service_access"] == {
                "state": "recovery_required",
                "operation_id": started.data["operation_id"],
                "lease_id": verification.data["lease_id"],
                "rule": "SAFE_RECLAIM_RUN_IDENTITY_MISMATCH",
            }
            assert "agent_action" not in mismatched["data"]

            read = call(
                base,
                "read",
                {"dish_id": str(task_id), "agent": "gpt"},
            )
            assert read["allowed_actions"] == ["safe-reclaim"], read
            reclaim = read["data"]["agent_action"]
            assert reclaim == {
                "command": "safe-reclaim",
                "arguments": {
                    "submission_id": started.data["operation_id"],
                    "lease_id": verification.data["lease_id"],
                    "agent": "gpt",
                },
            }
            with session_scope(factory) as session:
                assert session.get(wf.ServiceRun, replacement_run) is None

            reclaimed = call(base, reclaim["command"], reclaim["arguments"])
            assert reclaimed["ok"] is True, reclaimed
            successor = reclaimed["data"]["agent_action"]
            assert successor["arguments"]["target_operation_id"] == reclaimed["data"][
                "successor_operation_id"
            ]
            assert successor["arguments"]["target_cycle_id"] == reclaimed["data"][
                "prepared_cycle_id"
            ]
            with session_scope(factory) as session:
                bootstrapped = session.get(wf.ServiceRun, replacement_run)
                assert bootstrapped is not None
                assert (bootstrapped.owner_id, bootstrapped.agent) == (
                    "gpt-action",
                    "gpt",
                )
            successor["arguments"]["independence_attestation"] = (
                "I independently inspected this exact reclaimed candidate."
            )
            successor_started = call(
                base, successor["command"], successor["arguments"]
            )
            assert successor_started["ok"] is True, successor_started

            inspect = successor_started["data"]["agent_action"]
            inspect["arguments"]["agent"] = "gpt"
            inspected = call(base, inspect["command"], inspect["arguments"])
            assert inspected["ok"] is True, inspected
            assert inspected["allowed_actions"] == ["approve", "reject"]
        finally:
            stop_server(server, thread)


@pytest.mark.parametrize("correction", ["none", "small"])
def test_postgresql_action_lifecycle_is_driven_by_each_immediate_response(
    workflow_db, tmp_path: Path, correction: str
) -> None:
    factory, ids, context, _task_id = workflow_db
    planning_run = _next(ids)
    research_run = _next(ids)
    verification_run = _next(ids)
    foreign_verification_run = _next(ids)
    with session_scope(factory) as session:
        _add_verification_queue(session, ids, context)
        _add_destination_section(session, ids, context)
        ProjectionService(session, uuid_factory=lambda: _next(ids)).activate_epoch(
            generation_id=context["generation_id"],
            activation_reason="Action continuation contract test authority",
            created_at=NOW,
            external_effects_enabled=True,
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=planning_run,
            owner="gpt-action",
            agent="gpt",
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=research_run,
            owner="gpt-action",
            agent="claude",
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=verification_run,
            owner="gpt-action",
            agent="codex",
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=foreign_verification_run,
            owner="gpt-action",
            agent="gpt",
        )

    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")
    planning = """### Planning brief
Dish candidate: Test dish
Purpose: Compare texture
Role: non-main — small side for comparison
Priors: None
Locks: Keep crisp
Exemptions: None
Research emphasis: Compare two hydration levels
Destination section: Sichuan — 12345
"""

    research_text = TASK
    if correction == "small":
        planning = planning.replace("Role: non-main — small side for comparison", "Role: main")
        research_text = TASK.replace("[non-main] ", "").replace(
            "Role: non-main — small side for comparison", "Role: main"
        )

    def call(
        base: str,
        command: str,
        *,
        run_id,
        arguments: dict[str, object],
        request_id=None,
    ) -> dict[str, object]:
        status, result = _post_json(
            f"{base}/v1/action/{command}",
            token="postgres-action-token",
            body={
                "client": {
                    "run_id": str(run_id),
                    "request_id": str(request_id or _next(ids)),
                },
                "arguments": arguments,
            },
        )
        assert status == 200
        assert result["command"] == command
        assert isinstance(result["allowed_actions"], list)
        assert isinstance(result["errors"], list)
        return result

    def returned_action(result: dict[str, object]) -> tuple[str, dict[str, object]]:
        data = result["data"]
        assert isinstance(data, dict)
        action = data["agent_action"]
        assert isinstance(action, dict)
        command = action["command"]
        arguments = action["arguments"]
        assert isinstance(command, str)
        assert isinstance(arguments, dict)
        assert command in result["allowed_actions"]
        guidance = data["agent_guidance"]
        assert isinstance(guidance, dict)
        instructions = guidance["instructions"]
        assert isinstance(instructions, list)
        assert any(f"Call {command}" in instruction for instruction in instructions)
        return command, dict(arguments)

    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-action-continuation-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            create_request_id = _next(ids)
            created = call(
                base,
                "create",
                run_id=planning_run,
                arguments={"agent": "gpt", "title": "Continuation contract"},
                request_id=create_request_id,
            )
            replayed_create = call(
                base,
                "create",
                run_id=planning_run,
                arguments={"agent": "gpt", "title": "Continuation contract"},
                request_id=create_request_id,
            )
            assert replayed_create["allowed_actions"] == created["allowed_actions"]
            assert (
                replayed_create["data"]["agent_action"]
                == created["data"]["agent_action"]
            )
            assert replayed_create["data"]["request_replayed"] is True
            command, arguments = returned_action(created)
            assert (command, created["allowed_actions"]) == ("start", ["start"])
            arguments["agent"] = "gpt"
            challenged = call(
                base, command, run_id=planning_run, arguments=arguments
            )
            assert challenged["code"] == "CONFIRMATION_REQUIRED"

            command, arguments = returned_action(challenged)
            arguments.update({"agent": "gpt", "intent_basis": "user_requested"})
            planning_started = call(
                base, command, run_id=planning_run, arguments=arguments
            )
            assert planning_started["ok"] is True
            planning_submission = planning_started["submission_id"]

            command, arguments = returned_action(planning_started)
            assert arguments == {"submission_id": planning_submission}
            arguments.update(
                {"agent": "gpt", "model": "test-model", "file_text": planning}
            )
            planning_prepared = call(
                base, command, run_id=planning_run, arguments=arguments
            )

            command, arguments = returned_action(planning_prepared)
            assert command == "start"
            arguments["agent"] = "claude"
            research_started = call(
                base, command, run_id=research_run, arguments=arguments
            )

            command, arguments = returned_action(research_started)
            assert arguments == {"submission_id": research_started["submission_id"]}
            arguments.update(
                    {"agent": "claude", "model": "test-model", "file_text": research_text,
                     "research_protocol_password": "test-research-password"}
            )
            research_prepared = call(
                base, command, run_id=research_run, arguments=arguments
            )

            command, arguments = returned_action(research_prepared)
            assert (command, research_prepared["allowed_actions"]) == (
                "start",
                ["start"],
            )
            attestation = "I independently inspected this exact candidate."
            arguments.update(
                {"agent": "codex", "independence_attestation": attestation}
            )
            verification_started = call(
                base, command, run_id=verification_run, arguments=arguments
            )

            command, arguments = returned_action(verification_started)
            assert arguments == {
                "submission_id": verification_started["submission_id"],
                "independence_attestation": attestation,
            }
            arguments["agent"] = "codex"
            inspected = call(
                base, command, run_id=verification_run, arguments=arguments
            )
            assert inspected["allowed_actions"] == ["approve", "reject"]

            foreign_read = call(
                base,
                "read",
                run_id=foreign_verification_run,
                arguments={
                    "dish_id": research_prepared["data"]["dish_id"],
                    "agent": "gpt",
                },
            )
            assert foreign_read["allowed_actions"] == []
            assert "reviewed_identity" not in foreign_read["data"]
            assert "agent_action" not in foreign_read["data"]

            inspected_data = inspected["data"]
            assert isinstance(inspected_data, dict)
            with session_scope(factory) as session:
                reviewed = session.get(models.ContentVersion, uuid.UUID(
                    inspected_data["reviewed_content_version_id"]
                ))
                reviewed_text = reviewed.title + "\n" + reviewed.body
            approved = call(
                base,
                "approve",
                run_id=verification_run,
                arguments={
                    "submission_id": inspected["submission_id"],
                    "agent": "codex",
                    "model": "test-model",
                    "correction": correction,
                    **({
                        "file_text": reviewed_text.replace(
                            "Exemptions: None",
                            "Exemptions: [nutrition-fat] — exceptional high-fat dish accepted by Marco",
                        ).replace(
                            "### Research basis",
                            "Human — Marco: Accept the high-fat dish unchanged, 2026-11-18\n"
                            "### Research basis",
                        ),
                        "governed_change_fields": ["Exemptions", "Decisions"],
                    } if correction == "small" else {}),
                    "reviewed_identity": inspected_data["reviewed_identity"],
                    "semantic_review_complete": True,
                    "provenance_complete": True,
                },
            )
            assert approved["ok"] is True, approved
            if correction == "small":
                with session_scope(factory) as session:
                    signed = session.get(models.ContentVersion, uuid.UUID(
                        approved["data"]["signed_content_version_id"]
                    ))
                    assert "Exemptions: [nutrition-fat]" in signed.body
                    assert "Human — Marco: Accept the high-fat dish unchanged, 2026-11-18" in signed.body
                    assert session.scalar(select(func.count()).select_from(wf.VerificationCorrection)) == 1

            command, arguments = returned_action(approved)
            assert arguments == {"submission_id": approved["submission_id"]}
            arguments["agent"] = "codex"
            submitted = call(
                base, command, run_id=verification_run, arguments=arguments
            )
        finally:
            stop_server(server, thread)

    assert submitted["ok"] is True
    assert submitted["allowed_actions"] == ["start"]
    assert submitted["data"]["required_start_kind"] == "change"
    assert submitted["submission_id"] == approved["submission_id"]
    assert planning_submission != research_started["submission_id"]


def test_http_first_and_replay_envelopes_differ_only_by_replay_metadata(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    request_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="cli",
        )

    service = runtime_service(factory, tmp_path)
    body = {
        "client": {"run_id": str(run_id), "request_id": str(request_id)},
        "arguments": {"operation_id": "not-a-uuid"},
    }
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-validation-http")
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/commands/create"
        try:
            first_status, first = _post_json(url, body=body)
            replay_status, replay = _post_json(url, body=body)
        finally:
            stop_server(server, thread)

    assert first_status == replay_status == 200
    assert first["errors"] == replay["errors"]
    assert first["errors"][0]["rule"] == "uuid_identifier_required"
    assert first["data"]["message"] == (
        "operation_id must be a non-nil canonical lowercase UUID in 8-4-4-4-12 form"
    )
    assert first["data"]["request_id"] == str(request_id)
    assert first["retryable"] is False
    assert "request_replayed" not in first["data"]
    assert replay["data"]["request_replayed"] is True
    assert without_replay_metadata(replay) == first
    with session_scope(factory) as session:
        assert int(
            session.scalar(
                select(func.count())
                .select_from(wf.ServiceRequest)
                .where(wf.ServiceRequest.request_id == request_id)
            )
            or 0
        ) == 1
        assert int(
            session.scalar(
                select(func.count())
                .select_from(wf.ServiceRequestOutcome)
                .where(wf.ServiceRequestOutcome.request_id == request_id)
            )
            or 0
        ) == 1
        assert int(
            session.scalar(
                select(func.count())
                .select_from(wf.CommandExecution)
                .where(wf.CommandExecution.request_id == request_id)
            )
            or 0
        ) == 0


def test_normal_postgresql_runtime_query_is_unchanged(workflow_db, tmp_path: Path) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
        )

    result = runtime_service(factory, tmp_path).execute_agent(
        "sections",
        {},
        principal=ServicePrincipal.from_values("owner-1", str(run_id)),
        request_id=None,
    )

    assert result["ok"] is True
    assert result["code"] == "OK"
    assert result["data"]["request_replayed"] is False
    assert result["data"]["sections"]
    with session_scope(factory) as session:
        assert int(session.scalar(select(func.count()).select_from(wf.ServiceRequest)) or 0) == 0
        assert int(
            session.scalar(select(func.count()).select_from(wf.ServiceRequestOutcome)) or 0
        ) == 0


def test_http_postgresql_execution_unavailable_is_503_not_validation_persistence(
    tmp_path: Path,
) -> None:
    service = PostgresRuntimeService.__new__(PostgresRuntimeService)
    service.config = ServiceConfig(
        db_path=tmp_path / "unused.sqlite3",
        honest_root=tmp_path,
        port=0,
        action_port=0,
        agent_token="postgres-agent-token",
        admin_token="postgres-admin-token",
        action_token=None,
        legacy_writer_fence_path=None,
    )
    validation_calls = 0

    def fail_execute(*args, **kwargs):
        raise DishRuleError(
            "BACKEND_REJECTED",
            "PostgreSQL authority is unavailable; governed mutation was not admitted",
            rule="postgresql_authority_unavailable",
            retryable=True,
            details={"error_type": "OperationalError"},
        )

    def reject_validation_persistence(*args, **kwargs):
        nonlocal validation_calls
        validation_calls += 1
        raise AssertionError("execution failures must not enter validation persistence")

    service.execute_agent = fail_execute
    service.record_replay_validation_failure = reject_validation_persistence
    body = {
        "client": {
            "run_id": "11111111-1111-4111-8111-111111111111",
            "request_id": "22222222-2222-4222-8222-222222222222",
        },
        "arguments": {"title": "Must not commit while PostgreSQL is down"},
    }
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-execution-unavailable-http")
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/commands/create"
        try:
            status, result = _post_json(url, body=body)
        finally:
            stop_server(server, thread)

    assert status == 503
    assert result["ok"] is False
    assert result["code"] == "BACKEND_REJECTED"
    assert result["retryable"] is True
    assert result["errors"] == [
        {"error_type": "OperationalError", "rule": "postgresql_authority_unavailable"}
    ]
    assert result["data"]["message"] == (
        "PostgreSQL authority is unavailable; governed mutation was not admitted"
    )
    assert validation_calls == 0


def test_http_postgresql_validation_persistence_unavailable_is_503(
    tmp_path: Path,
) -> None:
    service = PostgresRuntimeService.__new__(PostgresRuntimeService)
    service.config = ServiceConfig(
        db_path=tmp_path / "unused.sqlite3",
        honest_root=tmp_path,
        port=0,
        action_port=0,
        agent_token="postgres-agent-token",
        admin_token="postgres-admin-token",
        action_token=None,
        legacy_writer_fence_path=None,
    )
    validation_calls = 0

    def reject_execute(*args, **kwargs):
        raise AssertionError("HTTP validation failure must happen before dispatch")

    def fail_validation_persistence(*args, **kwargs):
        nonlocal validation_calls
        validation_calls += 1
        raise DishRuleError(
            "BACKEND_REJECTED",
            "PostgreSQL authority is unavailable; validation failure was not recorded",
            rule="postgresql_authority_unavailable",
            retryable=True,
            details={"error_type": "OperationalError"},
        )

    service.execute_agent = reject_execute
    service.record_replay_validation_failure = fail_validation_persistence
    body = {
        "client": {
            "run_id": "11111111-1111-4111-8111-111111111111",
            "request_id": "22222222-2222-4222-8222-222222222222",
        },
        "arguments": {"operation_id": "not-a-uuid"},
    }
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-validation-persistence-unavailable-http")
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/commands/create"
        try:
            status, result = _post_json(url, body=body)
        finally:
            stop_server(server, thread)

    assert status == 503
    assert result["ok"] is False
    assert result["code"] == "BACKEND_REJECTED"
    assert result["retryable"] is True
    assert result["errors"] == [
        {"error_type": "OperationalError", "rule": "postgresql_authority_unavailable"}
    ]
    assert result["data"]["message"] == (
        "PostgreSQL authority is unavailable; validation failure was not recorded"
    )
    assert validation_calls == 1


def test_postgresql_agent_search_normalizes_and_paginates_with_strict_progress(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, first_task_id = workflow_db
    with session_scope(factory) as session:
        second = _import_one(session, ids, context, asana_gid="123456790")
        third = _import_one(session, ids, context, asana_gid="123456791")

    run_id = _next(ids)
    service = runtime_service(factory, tmp_path)
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-search-agent-http")
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/commands/search"
        try:
            cursor = None
            seen: list[str] = []
            seen_aliases: list[str] = []
            emitted: list[str] = []
            for index in range(3):
                arguments = {
                    "query": "  IMPORTED  " if index == 0 else "IMPORTED",
                    "agent": "gpt",
                    "page_size": 1,
                }
                if cursor is not None:
                    arguments["cursor"] = cursor
                status, result = _post_json(
                    url,
                    body={
                        "client": {"run_id": str(run_id)},
                        "arguments": arguments,
                    },
                )
                assert status == 200
                assert result["ok"] is True
                assert result["data"]["query"] == "IMPORTED"
                assert result["data"]["page_size"] == 1
                assert len(result["data"]["results"]) == 1
                row = result["data"]["results"][0]
                seen.append(row["dish_id"])
                seen_aliases.append(row["task_gid"])
                next_cursor = result["data"]["next_cursor"]
                if next_cursor is not None:
                    assert next_cursor != cursor
                    emitted.append(next_cursor)
                cursor = next_cursor
        finally:
            stop_server(server, thread)

    assert seen == sorted(
        [str(first_task_id), str(second.task_id), str(third.task_id)]
    )
    assert len(set(seen)) == 3
    assert seen_aliases == ["123456789", "123456790", "123456791"]
    assert len(set(emitted)) == 2
    assert cursor is None


def test_postgresql_action_search_all_scope_finds_cooked_and_archived_dishes(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, cooked_id = workflow_db
    with session_scope(factory) as session:
        archived_id = _import_one(session, ids, context, asana_gid="123456790").task_id
        run_id = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        for command, task_id in (("cooked", cooked_id), ("archive", archived_id)):
            assert port.execute(_call(
                command, run_id=run_id, request_id=_next(ids),
                arguments={"dish_id": str(task_id), "agent": "gpt"},
            )).ok
    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-search-all-action-http")
        try:
            def search_all():
                return _post_json(
                    f"http://127.0.0.1:{server.server_address[1]}/v1/action/search",
                    token="postgres-action-token",
                    body={"client": {"run_id": str(run_id)},
                          "arguments": {"query": "imported task", "agent": "gpt", "scope": "all"}},
                )

            legacy_status, legacy_result = search_all()
            with session_scope(factory) as session:
                _install_native_read_authority(
                    session, ids, context, section_ids=(context["section_id"],)
                )
            native_status, native_result = search_all()
        finally:
            stop_server(server, thread)
    for status, result in ((legacy_status, legacy_result), (native_status, native_result)):
        assert status == 200 and result["ok"] is True
        assert result["data"]["coverage"] == {
            "corpus": "all_current_dishes", "searched_fields": ["current_canonical_title"],
            "alternate_names_searched": False, "exhausted": True,
        }
        assert {row["dish_id"]: row["status"] for row in result["data"]["results"]} == {
            str(cooked_id): "cooked", str(archived_id): "archived",
        }


def test_postgresql_agent_search_rejects_invalid_pagination_before_execution(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, _context, _task_id = workflow_db
    run_id = _next(ids)
    service = runtime_service(factory, tmp_path)
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-search-invalid-http")
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/commands/search"
        try:
            for arguments in (
                {"query": "imported", "agent": "gpt", "page_size": 0},
                {"query": "imported", "agent": "gpt", "page_size": 101},
                {"query": "imported", "agent": "gpt", "cursor": ""},
            ):
                status, result = _post_json(
                    url,
                    body={
                        "client": {"run_id": str(run_id)},
                        "arguments": arguments,
                    },
                )
                assert status == 200
                assert result["ok"] is False
                assert result["code"] == "INVALID_ARGUMENT"
                assert "next_cursor" not in result["data"]

            status, result = _post_json(
                url,
                body={
                    "client": {"run_id": str(run_id)},
                    "arguments": {
                        "query": "imported",
                        "agent": "gpt",
                        "cursor": "not-an-authenticated-search-cursor",
                    },
                },
            )
            assert status == 200
            assert result["ok"] is False
            assert result["code"] == "INVALID_ARGUMENT"
            assert result["data"]["field"] == "cursor"
            assert "next_cursor" not in result["data"]
        finally:
            stop_server(server, thread)


def test_postgresql_runtime_exposes_only_implemented_action_commands(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
        )

    service = runtime_service(factory, tmp_path)
    service.config = replace(
        service.config,
        action_token="postgres-action-token",
        action_public_base_url="https://dish-pg-test.example.invalid/test",
    )
    service._profile = "prod"
    assert service.supports_http_route("admin", "queue") is True
    assert service.supports_http_route("admin", "archive") is True
    assert service.supports_http_route("admin", "inspect") is True
    assert service.supports_http_route("agent", "recover") is False
    assert service.supports_http_route("admin", "recover") is True
    assert service.supports_http_route("admin", "recover-lease") is True
    assert service.supports_http_route("admin-lease", "recover-lease") is True
    assert service.supports_http_route("admin-lease-expiry", "expire-lease") is True
    assert service.supports_http_route("agent", "recover-lease") is False
    assert service.supports_http_route("agent", "backup-create") is False
    assert service.supports_http_route("admin", "backup-create") is False
    assert service.supports_http_route("agent", "proposals") is True
    assert service.supports_http_route("agent", "apply-proposal") is True
    assert service.supports_http_route("agent", "safe-reclaim") is True
    assert service.supports_http_route("action", "sections") is True
    assert service.supports_http_route("action", "renew-lease") is True
    assert service.supports_http_route("action", "proposals") is True
    assert service.supports_http_route("action", "apply-proposal") is True
    assert service.supports_http_route("action", "safe-reclaim") is True
    assert service.supports_http_route("action", "cooked") is True

    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-action-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        request = urllib.request.Request(
            f"{base}/v1/action/sections",
            data=json.dumps(
                {"client": {"run_id": str(run_id)}, "arguments": {"agent": "gpt"}}
            ).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer postgres-action-token",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=3.0) as response:
                result = json.loads(response.read().decode("utf-8"))
            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/openapi/action.json",
                    headers={"Authorization": "Bearer postgres-action-token"},
                ),
                timeout=3.0,
            ) as response:
                openapi = json.loads(response.read().decode("utf-8"))
        finally:
            stop_server(server, thread)

    assert result["ok"] is True
    assert result["command"] == "sections"
    assert openapi["servers"] == [{"url": "https://dish-pg-test.example.invalid/test"}]
    assert "/v1/action/sections" in openapi["paths"]
    assert "/v1/action/renew-lease" in openapi["paths"]
    assert "/v1/action/proposals" in openapi["paths"]
    assert "/v1/action/apply-proposal" in openapi["paths"]
    assert "/v1/action/safe-reclaim" in openapi["paths"]
    assert "/v1/action/cooked" in openapi["paths"]


def test_postgresql_test_and_prod_expose_every_admin_command(
    workflow_db, tmp_path: Path
) -> None:
    from dish_pg.postgres_service import _ADMIN_EXPOSED_COMMANDS

    factory, _ids, _context, _task_id = workflow_db
    service = runtime_service(factory, tmp_path)
    assert service._profile == "test"
    assert {"queue", "archive", "unarchive", "inspect", "recover", "recover-lease"} <= (
        _ADMIN_EXPOSED_COMMANDS
    )
    admin_surfaces = ("admin", "admin-lease", "admin-lease-expiry")
    for profile in ("test", "prod"):
        service._profile = profile
        for surface in admin_surfaces:
            for command in _ADMIN_EXPOSED_COMMANDS:
                assert service.supports_http_route(surface, command) is True, (
                    profile,
                    surface,
                    command,
                )
            assert service.supports_http_route(surface, "backup-create") is False
        assert service.supports_http_route("agent", "recover") is False
        assert service.supports_http_route("agent", "recover-lease") is False


def test_postgresql_test_admin_queue_archive_unarchive_and_inspect_through_cli(
    workflow_db, tmp_path: Path, capsys
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="marco-admin",
            agent="marco",
        )

    service = runtime_service(factory, tmp_path)
    assert service._profile == "test"
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-test-admin-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        client = DishAdminServiceClient(
            base,
            token="postgres-admin-token",
            run_id=str(run_id),
        )

        def invoke(*arguments: str) -> dict[str, object]:
            assert admin_cli.main(list(arguments), application=client) == 0
            return json.loads(capsys.readouterr().out)

        try:
            queue = invoke("--profile", "test", "--json", "queue", "--non-interactive")
            archived = invoke(
                "--profile", "test", "--json", "archive", str(task_id), "--yes"
            )
            unarchived = invoke("--profile", "test", "--json", "unarchive", str(task_id))
            inspected = invoke("--profile", "test", "--json", "inspect", str(task_id))
        finally:
            stop_server(server, thread)

    assert queue["ok"] is True
    assert queue["command"] == "queue"
    assert archived["ok"] is True
    assert archived["command"] == "archive"
    assert archived["task_gid"] is None
    assert archived["submission_id"] is None
    assert archived["state"] is None
    assert archived["allowed_actions"] == []
    assert archived["errors"] == []
    assert archived["data"]["completion_state"] == "archived"
    assert archived["data"]["system_reason"] == "admin_archive"
    assert unarchived["ok"] is True
    assert unarchived["command"] == "unarchive"
    assert unarchived["data"]["completion_state"] == "active"
    assert unarchived["data"]["system_reason"] == "admin_unarchive"
    assert unarchived["data"]["fresh_run_required"] is True
    assert inspected["ok"] is True, inspected
    assert inspected["command"] == "inspect"


def test_postgresql_action_canonical_ids_work_without_asana_identity(
    workflow_db, tmp_path: Path, monkeypatch
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="gpt-action",
            agent="gpt",
        )
        ProjectionService(session, uuid_factory=lambda: _next(ids)).activate_epoch(
            generation_id=context["generation_id"],
            activation_reason="canonical Action identity test authority",
            created_at=NOW,
            external_effects_enabled=True,
        )

    from dish_tool import backend as asana_backend

    def reject_asana_construction(*_args, **_kwargs):
        raise AssertionError("PostgreSQL canonical Action path must not construct Asana")

    monkeypatch.setattr(asana_backend.AsanaBackend, "__init__", reject_asana_construction)
    service = runtime_service(factory, tmp_path)
    service.config = replace(
        service.config,
        action_token="postgres-action-token",
        action_public_base_url="https://dish-pg-test.example.invalid/test",
    )
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        assert server.action_command_allowed("search") is True
        thread = start_server_thread(server, name="postgres-canonical-action-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            read_status, read_result = _post_json(
                f"{base}/v1/action/read", token="postgres-action-token",
                body={"client": {"run_id": str(run_id)}, "arguments": {"dish_id": str(task_id), "agent": "gpt"}},
            )
            section_status, section_result = _post_json(
                f"{base}/v1/action/section-tasks", token="postgres-action-token",
                body={"client": {"run_id": str(run_id)}, "arguments": {"section_id": str(context["section_id"]), "agent": "gpt"}},
            )
            alias_read_status, alias_read_result = _post_json(
                f"{base}/v1/action/read", token="postgres-action-token",
                body={"client": {"run_id": str(run_id)}, "arguments": {"task_gid": "123456789", "agent": "gpt"}},
            )
            alias_section_status, alias_section_result = _post_json(
                f"{base}/v1/action/section-tasks", token="postgres-action-token",
                body={"client": {"run_id": str(run_id)}, "arguments": {"section_gid": "1217084805070731", "agent": "gpt"}},
            )
            proposals_status, proposals_result = _post_json(
                f"{base}/v1/action/proposals",
                token="postgres-action-token",
                body={
                    "client": {"run_id": str(run_id)},
                    "arguments": {"agent": "gpt"},
                },
            )
            create_status, create_result = _post_json(
                f"{base}/v1/action/create", token="postgres-action-token",
                body={"client": {"run_id": str(run_id), "request_id": str(_next(ids))}, "arguments": {"agent": "gpt", "title": "Canonical create"}},
            )
            created_dish_id = create_result["data"]["dish_id"]
            search_status, search_result = _post_json(
                f"{base}/v1/action/search", token="postgres-action-token",
                body={"client": {"run_id": str(run_id)}, "arguments": {"query": "Canonical create", "agent": "gpt"}},
            )
            created_read_status, created_read_result = _post_json(
                f"{base}/v1/action/read", token="postgres-action-token",
                body={"client": {"run_id": str(run_id)}, "arguments": {"dish_id": created_dish_id, "agent": "gpt"}},
            )
            start_status, start_result = _post_json(
                f"{base}/v1/action/start", token="postgres-action-token",
                body={"client": {"run_id": str(run_id), "request_id": str(_next(ids))}, "arguments": {"dish_id": created_dish_id, "agent": "gpt", "kind": "initial"}},
            )
            alias_search_status, alias_search_result = _post_json(
                f"{base}/v1/action/search", token="postgres-action-token",
                body={"client": {"run_id": str(run_id)}, "arguments": {"query": "Imported", "agent": "gpt"}},
            )
        finally:
            stop_server(server, thread)

    assert read_status == 200
    assert read_result["data"]["dish_id"] == str(task_id)
    assert section_status == 200
    assert section_result["data"]["tasks"][0]["dish_id"] == str(task_id)
    assert alias_read_status == 200
    assert alias_read_result["data"]["dish_id"] == str(task_id)
    assert alias_section_status == 200
    assert alias_section_result["data"]["tasks"][0]["dish_id"] == str(task_id)
    assert proposals_status == 200
    assert proposals_result["data"]["count"] == 0
    assert proposals_result["data"]["proposals"] == []
    assert proposals_result["data"]["instruction"] == (
        "Claim and apply an approved PostgreSQL proposal exactly as stored; "
        "do not reconstruct or edit its candidate."
    )
    assert create_status == 200 and create_result["ok"] is True
    assert create_result["data"]["dish_id"] == create_result["data"]["task_id"]
    assert search_status == 200 and search_result["ok"] is True
    assert len(search_result["data"]["results"]) == 1
    created_search_row = search_result["data"]["results"][0]
    assert created_search_row["dish_id"] == created_dish_id
    assert created_search_row["title"] == "Canonical create"
    assert created_search_row["section_id"] == str(context["section_id"])
    assert "task_gid" not in created_search_row
    assert created_read_status == 200 and created_read_result["ok"] is True
    assert created_read_result["data"]["dish_id"] == created_dish_id
    assert created_read_result["data"]["identity_binding"]["task_gid"] is None
    assert start_status == 200 and start_result["ok"] is True
    assert start_result["data"]["operation_id"]
    assert alias_search_status == 200 and alias_search_result["ok"] is True
    assert alias_search_result["data"]["results"][0]["dish_id"] == str(task_id)
    assert alias_search_result["data"]["results"][0]["task_gid"] == "123456789"


def test_postgresql_action_cooked_replays_and_leaves_exact_read_available(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id, request_id = _next(ids), _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="gpt-action",
            agent="gpt",
        )

    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")
    body = {
        "client": {"run_id": str(run_id), "request_id": str(request_id)},
        "arguments": {"dish_id": str(task_id), "agent": "gpt"},
    }
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-cooked-action-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            first_status, first = _post_json(
                f"{base}/v1/action/cooked",
                token="postgres-action-token",
                body=body,
            )
            replay_status, replay = _post_json(
                f"{base}/v1/action/cooked",
                token="postgres-action-token",
                body=body,
            )
            read_status, read = _post_json(
                f"{base}/v1/action/read",
                token="postgres-action-token",
                body={
                    "client": {"run_id": str(run_id)},
                    "arguments": {"dish_id": str(task_id), "agent": "gpt"},
                },
            )
            search_status, search = _post_json(
                f"{base}/v1/action/search",
                token="postgres-action-token",
                body={
                    "client": {"run_id": str(run_id)},
                    "arguments": {"query": "Imported", "agent": "gpt"},
                },
            )
        finally:
            stop_server(server, thread)

    assert first_status == replay_status == read_status == search_status == 200
    assert first["ok"] is True
    assert first["data"]["dish_id"] == str(task_id)
    assert first["data"]["completion_state"] == "cooked"
    assert first["data"]["request_id"] == str(request_id)
    assert replay["ok"] is True
    assert replay["data"]["request_replayed"] is True
    assert read["data"]["dish_id"] == str(task_id)
    assert read["data"]["completion_state"] == "cooked"
    assert search["data"]["results"] == []


def test_postgresql_action_agent_archive_then_unarchive_round_trip(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    archive_request, unarchive_request, rejected_request = _next(ids), _next(ids), _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="gpt-action",
            agent="gpt",
        )

    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")

    def mutation(request_id, **extra):
        return {
            "client": {"run_id": str(run_id), "request_id": str(request_id)},
            "arguments": {"dish_id": str(task_id), "agent": "gpt", **extra},
        }

    read_body = {
        "client": {"run_id": str(run_id)},
        "arguments": {"dish_id": str(task_id), "agent": "gpt"},
    }
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-archive-action-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(command, body):
            return _post_json(f"{base}/v1/action/{command}", token="postgres-action-token", body=body)

        try:
            rejected_status, rejected = post("archive", mutation(rejected_request, confirmed=True))
            archived_status, archived = post("archive", mutation(archive_request))
            replay_status, replay = post("archive", mutation(archive_request))
            archived_read_status, archived_read = post("read", read_body)
            unarchived_status, unarchived = post("unarchive", mutation(unarchive_request))
            active_read_status, active_read = post("read", read_body)
        finally:
            stop_server(server, thread)

    # Validation failures are authoritative ok:false envelopes, not transport errors.
    assert rejected_status == 200
    assert rejected["ok"] is False
    assert rejected["code"] == "INVALID_ARGUMENT"
    assert rejected["data"]["message"] == "archive arguments contain unsupported fields"
    assert archived_status == replay_status == archived_read_status == 200
    assert unarchived_status == active_read_status == 200
    assert archived["ok"] is True
    assert archived["data"]["completion_state"] == "archived"
    assert "system_reason" not in archived["data"]
    assert replay["data"]["request_replayed"] is True
    assert archived_read["data"]["completion_state"] == "archived"
    # Regression: an archived read once failed JSON encoding on a raw datetime.
    assert isinstance(archived_read["data"]["archived_at"], str)
    assert unarchived["ok"] is True
    assert unarchived["data"]["completion_state"] == "active"
    assert unarchived["data"]["fresh_run_required"] is True
    assert "system_reason" not in unarchived["data"]
    assert active_read["data"]["completion_state"] == "active"
    assert active_read["data"]["archived_at"] is None


def test_postgresql_cli_routes_native_uuid_and_preserves_imported_gid(
    workflow_db, tmp_path: Path, capsys
) -> None:
    factory, ids, context, imported_task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="cli",
            agent="gpt",
        )
        ProjectionService(session, uuid_factory=lambda: _next(ids)).activate_epoch(
            generation_id=context["generation_id"],
            activation_reason="canonical CLI identity test authority",
            created_at=NOW,
            external_effects_enabled=True,
        )

    service = runtime_service(factory, tmp_path)
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-canonical-cli-http")
        client = DishServiceClient(
            f"http://127.0.0.1:{server.server_address[1]}",
            token="postgres-agent-token",
            run_id=str(run_id),
        )

        def invoke(*arguments: str) -> dict[str, object]:
            assert cli.main(list(arguments), application=client) == 0
            return json.loads(capsys.readouterr().out)

        try:
            created = invoke("create", "--agent", "gpt", "--title", "CLI native identity")
            dish_id = str(created["data"]["dish_id"])
            cooked_created = invoke(
                "create", "--agent", "gpt", "--title", "CLI cooked identity"
            )
            cooked_id = str(cooked_created["data"]["dish_id"])
            cooked = invoke("cooked", cooked_id, "--agent", "gpt")
            cooked_read = invoke("read", cooked_id, "--agent", "gpt")
            cooked_search = invoke("search", "CLI cooked identity", "--agent", "gpt")
            cook_log = invoke(
                "record-cook-log",
                dish_id,
                "--agent",
                "gpt",
                "--text",
                "CLI generated request identity",
            )
            cook_logs = invoke("cook-logs", dish_id, "--agent", "gpt")
            searched = invoke("search", "CLI native identity", "--agent", "gpt")
            sections = invoke("sections", "--agent", "gpt")
            section_id = str(sections["data"]["sections"][0]["section_id"])
            section_tasks = invoke("section-tasks", section_id, "--agent", "gpt")
            read = invoke("read", dish_id, "--agent", "gpt")
            started = invoke(
                "start", dish_id, "--agent", "gpt", "--kind", "initial"
            )
            alias_section_tasks = invoke(
                "section-tasks", "1217084805070731", "--agent", "gpt"
            )
            alias_read = invoke("read", "123456789", "--agent", "gpt")
            alias_started = invoke(
                "start", "123456789", "--agent", "gpt", "--kind", "initial"
            )
        finally:
            stop_server(server, thread)

    assert created["ok"] is True
    assert cooked["ok"] is True
    assert cooked["data"]["dish_id"] == cooked_id
    assert cooked["data"]["completion_state"] == "cooked"
    assert cooked["data"]["request_id"]
    assert cooked_read["data"]["completion_state"] == "cooked"
    assert cooked_search["data"]["results"] == []
    assert cook_log["ok"] is True
    assert cook_log["data"]["request_id"]
    assert cook_logs["data"]["logs"][0]["request_id"] == cook_log["data"]["request_id"]
    assert cook_logs["data"]["logs"][0]["run_id"] == str(run_id)
    assert cook_logs["data"]["logs"][0]["owner_id"] == "cli"
    assert searched["data"]["results"][0]["dish_id"] == dish_id
    assert section_id == str(context["section_id"])
    assert section_tasks["data"]["tasks"][0]["dish_id"] == str(imported_task_id)
    assert read["ok"] is True and read["data"]["dish_id"] == dish_id
    assert read["data"]["identity_binding"]["task_gid"] is None
    assert started["ok"] is True and started["data"]["operation_id"]
    assert alias_section_tasks["data"]["tasks"][0]["dish_id"] == str(imported_task_id)
    assert alias_read["ok"] is True
    assert alias_read["data"]["dish_id"] == str(imported_task_id)
    assert alias_started["ok"] is True and alias_started["data"]["operation_id"]


def test_mcp_section_tasks_invalid_cursors_are_structured_client_errors(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        for offset in range(50):
            _import_one(session, ids, context, asana_gid=str(123456790 + offset))
        other_section_id = _add_destination_section(
            session, ids, context, external_id="1217084805070732"
        )

    service = runtime_service(factory, tmp_path)
    service.config = replace(
        service.config,
        action_token="postgres-action-token",
        action_public_base_url="https://dish-pg-test.example.invalid/test",
    )
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-mcp-invalid-cursor-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        adapter = mcp_server.DishMCPAdapter(
            action_url=base,
            action_token="postgres-action-token",
        )
        try:
            first = adapter.call(
                "dish_section_tasks",
                {
                    "client": {"run_id": str(run_id)},
                    "arguments": {
                        "section_id": str(context["section_id"]),
                        "agent": "gpt",
                    },
                },
            )
            assert first["ok"] is True, first
            assert first["data"]["next_cursor"]
            malformed = adapter.call(
                "dish_section_tasks",
                {
                    "client": {"run_id": str(run_id)},
                    "arguments": {
                        "section_id": str(context["section_id"]),
                        "cursor": "not-a-cursor",
                        "agent": "gpt",
                    },
                },
            )
            cross_section = adapter.call(
                "dish_section_tasks",
                {
                    "client": {"run_id": str(run_id)},
                    "arguments": {
                        "section_id": str(other_section_id),
                        "cursor": first["data"]["next_cursor"],
                        "agent": "gpt",
                    },
                },
            )
        finally:
            stop_server(server, thread)

    for result in (malformed, cross_section):
        assert result["ok"] is False
        assert result["code"] == "INVALID_ARGUMENT"
        assert result["http_status"] == 400
        assert result["retryable"] is False
        assert result["data"]["field"] == "cursor"


def test_postgresql_runtime_renew_lease_reuses_command_port(
    workflow_db, tmp_path: Path, monkeypatch
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    request_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
        )

    service = runtime_service(factory, tmp_path)
    captured: dict[str, object] = {}

    def execute(command, arguments, *, principal, request_id):
        captured.update(
            command=command,
            arguments=dict(arguments),
            principal=principal,
            request_id=request_id,
        )
        return {"ok": True}

    monkeypatch.setattr(service, "execute_agent", execute)
    principal = ServicePrincipal.from_values("gpt-action", str(run_id))
    result = service.renew_lease(
        "00000000-0000-4000-8000-000000000111",
        principal,
        request_id=str(request_id),
    )

    assert result == {"ok": True}
    assert captured == {
        "command": "renew-lease",
        "arguments": {"operation_id": "00000000-0000-4000-8000-000000000111"},
        "principal": principal,
        "request_id": str(request_id),
    }


def test_execute_admin_rejects_command_not_on_admin_surface(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)

    service = runtime_service(factory, tmp_path)
    principal = ServicePrincipal.from_values("marco-admin", str(run_id))
    try:
        service.execute_admin("sections", {}, principal=principal, request_id=None)
        raise AssertionError("expected admin_command_forbidden")
    except DishRuleError as exc:
        assert exc.code == "INVALID_ARGUMENT"
        assert exc.rule == "admin_command_forbidden"


def test_execute_admin_uses_admin_principal_class(
    workflow_db, tmp_path: Path, monkeypatch
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)

    service = runtime_service(factory, tmp_path)
    captured: dict[str, object] = {}

    class _CapturingCommandPort:
        def __init__(self, session, *, cursor_secret, honest_root):
            del session, cursor_secret, honest_root

        def execute(self, call):
            captured["principal_class"] = call.principal_class
            captured["command_name"] = call.command_name
            return CommandResult(True, call.command_name, "OK", 200, {})

    monkeypatch.setattr(postgres_service_module, "PostgresCommandPort", _CapturingCommandPort)
    principal = ServicePrincipal.from_values("marco-admin", str(run_id))
    result = service.execute_admin("attention", {}, principal=principal, request_id=None)

    assert result["ok"] is True
    assert captured == {"principal_class": "admin", "command_name": "attention"}


def test_recover_lease_resolves_operation_and_lease_from_postgresql_only(
    workflow_db, tmp_path: Path, monkeypatch
) -> None:
    # execute_admin is stubbed here (rather than run to completion) purely to
    # avoid a SQLite-only SQLAlchemy timezone round-trip gap in the "now" vs
    # stored "expires_at" comparison inside command_port's real lease-release
    # path; native PostgreSQL preserves tzinfo and does not hit this. The
    # point under test is the DB-only lease/task identity resolution below,
    # which happens entirely before execute_admin is called.
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session, generation_id=context["generation_id"], run_id=run_id, owner="marco-admin"
        )
        operation_id = _open_operation(session, ids, context, task_id)
        lease_id = _active_actor_lease(session, ids, context, task_id, operation_id, run_id)

    service = runtime_service(factory, tmp_path)
    captured: dict[str, object] = {}

    def execute_admin(command, arguments, *, principal, request_id):
        captured.update(
            command=command, arguments=dict(arguments), principal=principal, request_id=request_id
        )
        return {"ok": True, "data": {"lease_id": str(lease_id), "state": "recovered"}}

    monkeypatch.setattr(service, "execute_admin", execute_admin)
    principal = ServicePrincipal.from_values("marco-admin", str(run_id))
    request_id = str(_next(ids))
    result = service.recover_lease(
        str(operation_id),
        principal,
        reason="stuck laptop",
        request_id=request_id,
    )

    assert result["data"]["state"] == "recovered"
    assert captured == {
        "command": "recover-lease",
        "arguments": {
            "operation_id": str(operation_id),
            "lease_id": str(lease_id),
            "reason": "stuck laptop",
        },
        "principal": principal,
        "request_id": request_id,
    }


def test_recover_lease_without_active_lease_fails_closed(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        operation_id = _open_operation(session, ids, context, task_id)

    service = runtime_service(factory, tmp_path)
    principal = ServicePrincipal.from_values("marco-admin", str(run_id))
    try:
        service.recover_lease(
            str(operation_id), principal, reason="stuck laptop", request_id=str(_next(ids))
        )
        raise AssertionError("expected service_lease_not_found")
    except DishRuleError as exc:
        assert exc.code == "CONFLICT"
        assert exc.rule == "service_lease_not_found"


def test_expire_lease_by_lease_id_resolves_task_from_postgresql_only(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="marco-admin",
            agent="marco",
        )
        operation_id = _open_operation(session, ids, context, task_id)
        lease_id = _active_actor_lease(session, ids, context, task_id, operation_id, run_id)

    service = runtime_service(factory, tmp_path)
    principal = ServicePrincipal.from_values("marco-admin", str(run_id))
    result = service.expire_lease(
        principal,
        lease_id=str(lease_id),
        task_gid=None,
        reason="operator recovery",
        request_id=str(_next(ids)),
    )

    assert result["ok"] is True
    assert result["data"]["state"] == "expired"


def test_expire_lease_by_lease_id_needs_no_external_task_alias(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        session.execute(
            delete(models.TaskExternalAlias).where(
                models.TaskExternalAlias.task_id == task_id
            )
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="marco-admin",
            agent="marco",
        )
        operation_id = _open_operation(session, ids, context, task_id)
        lease_id = _active_actor_lease(session, ids, context, task_id, operation_id, run_id)

    service = runtime_service(factory, tmp_path)
    principal = ServicePrincipal.from_values("marco-admin", str(run_id))
    result = service.expire_lease(
        principal,
        lease_id=str(lease_id),
        task_gid=None,
        reason="operator recovery",
        request_id=str(_next(ids)),
    )

    assert result["ok"] is True
    assert result["data"]["lease_id"] == str(lease_id)
    assert result["data"]["dish_id"] == str(task_id)
    assert result["data"]["state"] == "expired"
    assert result["data"]["request_replayed"] is False


def test_expire_lease_by_task_gid_resolves_through_task_external_alias_only(
    workflow_db, tmp_path: Path, monkeypatch
) -> None:
    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="marco-admin",
            agent="marco",
        )
        operation_id = _open_operation(session, ids, context, task_id)
        lease_id = _active_actor_lease(session, ids, context, task_id, operation_id, run_id)

    from dish_tool import backend as asana_backend

    def reject_asana_construction(*_args, **_kwargs):
        raise AssertionError("DB-only lease expiry must not construct Asana")

    monkeypatch.setattr(asana_backend.AsanaBackend, "__init__", reject_asana_construction)
    service = runtime_service(factory, tmp_path)
    principal = ServicePrincipal.from_values("marco-admin", str(run_id))
    result = service.expire_lease(
        principal,
        lease_id=None,
        task_gid="123456789",
        reason="operator recovery",
        request_id=str(_next(ids)),
    )

    assert result["ok"] is True
    assert result["data"]["lease_id"] == str(lease_id)
    assert result["data"]["state"] == "expired"



def test_zero_run_action_first_mutation_bootstraps_once_and_replays(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    request_id = _next(ids)
    with session_scope(factory) as session:
        ProjectionService(session, uuid_factory=lambda: _next(ids)).activate_epoch(
            generation_id=context["generation_id"],
            activation_reason="first-run bootstrap Action test authority",
            created_at=NOW,
            external_effects_enabled=True,
        )
    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")

    body = {
        "client": {"run_id": str(run_id), "request_id": str(request_id)},
        "arguments": {"agent": "gpt", "title": "First bootstrap mutation"},
    }
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-first-run-action-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            first_status, first = _post_json(
                f"{base}/v1/action/create", token="postgres-action-token", body=body
            )
            replay_status, replay = _post_json(
                f"{base}/v1/action/create", token="postgres-action-token", body=body
            )
        finally:
            stop_server(server, thread)

    assert first_status == replay_status == 200
    assert first["ok"] is True
    assert replay["data"]["request_replayed"] is True
    assert replay["data"]["dish_id"] == first["data"]["dish_id"]
    with session_scope(factory) as session:
        run = session.get(wf.ServiceRun, run_id)
        assert run is not None
        assert (run.generation_id, run.owner_id, run.agent, run.status) == (
            context["generation_id"],
            "gpt-action",
            "gpt",
            "active",
        )
        assert session.scalar(
            select(func.count()).select_from(wf.ServiceRun).where(wf.ServiceRun.run_id == run_id)
        ) == 1
        assert session.scalar(
            select(func.count()).select_from(wf.ServiceRequest).where(
                wf.ServiceRequest.request_id == request_id
            )
        ) == 1


def test_zero_run_private_cli_and_admin_http_share_bootstrap_boundary(
    workflow_db, tmp_path: Path, capsys
) -> None:
    factory, ids, context, task_id = workflow_db
    cli_run = _next(ids)
    admin_run = _next(ids)
    with session_scope(factory) as session:
        ProjectionService(session, uuid_factory=lambda: _next(ids)).activate_epoch(
            generation_id=context["generation_id"],
            activation_reason="first-run bootstrap private test authority",
            created_at=NOW,
            external_effects_enabled=True,
        )
    service = runtime_service(factory, tmp_path)
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-first-run-private-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        client = DishServiceClient(base, token="postgres-agent-token", run_id=str(cli_run))
        try:
            assert cli.main(
                ["create", "--agent", "codex", "--title", "CLI first bootstrap"],
                application=client,
            ) == 0
            capsys.readouterr()
            status, archived = _post_json(
                f"{base}/v1/admin/archive",
                token="postgres-admin-token",
                body={
                    "client": {
                        "run_id": str(admin_run),
                        "request_id": str(_next(ids)),
                    },
                    "arguments": {"dish": str(task_id), "confirmed": True},
                },
            )
        finally:
            stop_server(server, thread)

    assert status == 200
    assert archived["ok"] is True
    with session_scope(factory) as session:
        cli_row = session.get(wf.ServiceRun, cli_run)
        admin_row = session.get(wf.ServiceRun, admin_run)
        assert cli_row is not None and admin_row is not None
        assert (cli_row.generation_id, cli_row.owner_id, cli_row.agent) == (
            context["generation_id"],
            "cli",
            "codex",
        )
        assert (admin_row.generation_id, admin_row.owner_id, admin_row.agent) == (
            context["generation_id"],
            "marco-admin",
            "marco",
        )


def test_bootstrap_rejects_existing_owner_agent_and_terminal_conflicts(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, _task_id = workflow_db
    service = runtime_service(factory, tmp_path)
    cases = []
    with session_scope(factory) as session:
        owner_run = _next(ids)
        agent_run = _next(ids)
        generation_run = _next(ids)
        retired_run = _next(ids)
        revoked_run = _next(ids)
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=owner_run,
            owner="cli",
            agent="gpt",
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=agent_run,
            owner="cli",
            agent="gpt",
        )
        current_generation = session.get(models.AuthorityGeneration, context["generation_id"])
        assert current_generation is not None
        stale_generation_id = _next(ids)
        session.add(
            models.AuthorityGeneration(
                generation_id=stale_generation_id,
                predecessor_generation_id=None,
                creation_reason="initial_cutover",
                external_restore_control_id=None,
                schema_head=current_generation.schema_head,
                dish_release=current_generation.dish_release,
                status="retired",
                created_at=NOW - timedelta(minutes=2),
                retired_at=NOW - timedelta(minutes=1),
            )
        )
        session.add(
            wf.ServiceRun(
                run_id=generation_run,
                generation_id=stale_generation_id,
                owner_id="cli",
                agent="gpt",
                capability_digest=b"generation-conflict".ljust(32, b"0"),
                bootstrap_id=None,
                status="active",
                registered_at=NOW - timedelta(minutes=2),
                retired_at=None,
            )
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=retired_run,
            owner="cli",
            agent="gpt",
        )
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=revoked_run,
            owner="cli",
            agent="gpt",
        )
        for run_id, status in ((retired_run, "retired"), (revoked_run, "revoked")):
            row = session.get(wf.ServiceRun, run_id)
            assert row is not None
            row.status = status
            row.retired_at = NOW + timedelta(minutes=1)
        cases = [
            (owner_run, "other-owner", "gpt"),
            (agent_run, "cli", "codex"),
            (generation_run, "cli", "gpt"),
            (retired_run, "cli", "gpt"),
            (revoked_run, "cli", "gpt"),
        ]

    for run_id, owner, agent in cases:
        try:
            service.execute_agent(
                "create",
                {"agent": agent, "title": "conflict"},
                principal=ServicePrincipal.from_values(owner, str(run_id)),
                request_id=str(_next(ids)),
            )
            raise AssertionError("expected exact run identity conflict")
        except DishRuleError as exc:
            assert exc.code == "CONFLICT"
            assert exc.rule == "postgresql_run_identity_stale"
            assert exc.details == {
                "required_next_action": "use_fresh_client_run",
                "fresh_request_id_required": True,
            }

    with session_scope(factory) as session:
        assert session.get(wf.ServiceRun, owner_run).owner_id == "cli"
        assert session.get(wf.ServiceRun, agent_run).agent == "gpt"
        assert session.get(wf.ServiceRun, generation_run).generation_id == stale_generation_id
        assert session.get(wf.ServiceRun, retired_run).status == "retired"
        assert session.get(wf.ServiceRun, revoked_run).status == "revoked"


def test_reads_and_pre_execution_validation_do_not_bootstrap_runs(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, _context, _task_id = workflow_db
    read_run = _next(ids)
    malformed_run = _next(ids)
    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="postgres-bootstrap-negative-action-http")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            read_status, _read = _post_json(
                f"{base}/v1/action/sections",
                token="postgres-action-token",
                body={
                    "client": {"run_id": str(read_run)},
                    "arguments": {"agent": "gpt"},
                },
            )
            malformed_status, _malformed = _post_json(
                f"{base}/v1/action/create",
                token="postgres-action-token",
                body={
                    "client": {
                        "run_id": str(malformed_run),
                        "request_id": str(_next(ids)),
                    },
                    "arguments": {"agent": "gpt"},
                },
            )
        finally:
            stop_server(server, thread)

    assert read_status == 200
    assert malformed_status in {200, 400, 409}
    with session_scope(factory) as session:
        assert session.get(wf.ServiceRun, read_run) is None
        assert session.get(wf.ServiceRun, malformed_run) is None


@pytest.mark.parametrize("existing_outcome", (None, "uncertain", "rule_error"))
def test_retired_run_replays_existing_request_before_fresh_identity_guidance(
    workflow_db, tmp_path: Path, existing_outcome: str | None
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id = _next(ids)
    request_id = _next(ids)
    arguments = {"agent": "gpt", "title": "Existing request"}
    payload = {
        "command": "create",
        "arguments": arguments,
        "owner_id": "cli",
        "run_id": str(run_id),
    }
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=context["generation_id"],
            run_id=run_id,
            owner="cli",
            agent="gpt",
        )
        admission = WorkflowAuthorityService(session).admit_request(
            RequestSpec(
                request_id=request_id,
                generation_id=context["generation_id"],
                run_id=run_id,
                owner_id="cli",
                principal_class="agent",
                command_name="create",
                canonical_payload=payload,
                protocol_release="protocol-1",
                dish_release="dish-42619b9",
                admitted_at=NOW,
            )
        )
        assert admission.replayed is False
        if existing_outcome is not None:
            result_payload = {
                "request_id": str(request_id),
                "outcome": existing_outcome,
            }
            session.add(
                wf.ServiceRequestOutcome(
                    outcome_id=_next(ids),
                    request_id=request_id,
                    outcome_class=existing_outcome,
                    result_code=(
                        "BACKEND_UNCERTAIN"
                        if existing_outcome == "uncertain"
                        else "STORED_RULE_ERROR"
                    ),
                    http_status=503 if existing_outcome == "uncertain" else 409,
                    result_payload=result_payload,
                    result_sha256=sha256_json(result_payload),
                    immutable_success=False,
                    recorded_at=NOW,
                )
            )
        run = session.get(wf.ServiceRun, run_id)
        assert run is not None
        run.status = "retired"
        run.retired_at = NOW + timedelta(minutes=1)
        previous = session.get(models.AuthorityGeneration, context["generation_id"])
        assert previous is not None
        previous.status = "retired"
        previous.retired_at = NOW + timedelta(minutes=2)
        session.add(
            models.AuthorityGeneration(
                generation_id=_next(ids),
                predecessor_generation_id=previous.generation_id,
                creation_reason="test_fixture_recovery",
                external_restore_control_id=None,
                schema_head=previous.schema_head,
                dish_release=previous.dish_release,
                status="active",
                created_at=NOW + timedelta(minutes=2),
                retired_at=None,
            )
        )

    service = runtime_service(factory, tmp_path)
    result = service.execute_agent(
        "create",
        arguments,
        principal=ServicePrincipal.from_values("cli", str(run_id)),
        request_id=str(request_id),
    )

    expected_code = {
        None: "REQUEST_PENDING",
        "uncertain": "BACKEND_UNCERTAIN",
        "rule_error": "STORED_RULE_ERROR",
    }[existing_outcome]
    assert result["code"] == expected_code
    assert result["data"]["request_replayed"] is True


def test_recovery_generations_never_auto_bootstrap_unknown_runs(
    workflow_db, tmp_path: Path
) -> None:
    factory, ids, context, _task_id = workflow_db
    service = runtime_service(factory, tmp_path)
    previous_id = context["generation_id"]
    predecessor_run = _next(ids)
    with session_scope(factory) as session:
        _register_run(
            session,
            generation_id=previous_id,
            run_id=predecessor_run,
            owner="cli",
            agent="gpt",
        )
    reasons = (
        ("test_fixture_recovery", None),
        ("destructive_restore", "restore-control-1"),
    )
    for index, (reason, external_control) in enumerate(reasons, start=1):
        with session_scope(factory) as session:
            previous = session.get(models.AuthorityGeneration, previous_id)
            assert previous is not None
            previous.status = "retired"
            previous.retired_at = NOW + timedelta(minutes=index)
            generation_id = _next(ids)
            session.add(
                models.AuthorityGeneration(
                    generation_id=generation_id,
                    predecessor_generation_id=previous_id,
                    creation_reason=reason,
                    external_restore_control_id=external_control,
                    schema_head=previous.schema_head,
                    dish_release=previous.dish_release,
                    status="active",
                    created_at=NOW + timedelta(minutes=index),
                    retired_at=None,
                )
            )
            previous_id = generation_id
        run_id = _next(ids)
        try:
            service.execute_agent(
                "create",
                {"agent": "gpt", "title": "recovery must not bootstrap"},
                principal=ServicePrincipal.from_values("cli", str(run_id)),
                request_id=str(_next(ids)),
            )
            raise AssertionError("expected recovery bootstrap rejection")
        except DishRuleError as exc:
            assert exc.code == "CONFLICT"
            assert exc.rule == "postgresql_run_registration_required"
            assert exc.details == {
                "required_next_action": "obtain_registered_client_run"
            }
        with session_scope(factory) as session:
            assert session.get(wf.ServiceRun, run_id) is None
        if index == 1:
            with pytest.raises(DishRuleError) as stale_predecessor:
                service.execute_agent(
                    "create",
                    {"agent": "gpt", "title": "stale predecessor run"},
                    principal=ServicePrincipal.from_values(
                        "cli", str(predecessor_run)
                    ),
                    request_id=str(_next(ids)),
                )
            assert stale_predecessor.value.rule == (
                "postgresql_run_registration_required"
            )


def test_agent_route_refuses_hold_reject_and_opens_no_evidence_hold(
    workflow_db, tmp_path: Path
) -> None:
    """``hold-reject`` is shadow-translation only; no caller may open a new Evidence hold."""

    factory, ids, context, task_id = workflow_db
    run_id = _next(ids)
    request_id = _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)

    service = runtime_service(factory, tmp_path)
    for surface in ("agent", "action", "admin"):
        assert service.supports_http_route(surface, "hold-reject") is False
    with pytest.raises(DishRuleError) as refused:
        service.execute_agent(
            "hold-reject",
            {"operation_id": str(_next(ids))},
            principal=ServicePrincipal(owner_id="cli", run_id=str(run_id)),
            request_id=str(request_id),
        )
    assert refused.value.rule == "agent_command_forbidden"

    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="private") as server:
        thread = start_server_thread(server, name="postgres-hold-reject-refused")
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/commands/hold-reject"
        try:
            status, payload = _post_json(
                url,
                body={
                    "client": {"run_id": str(run_id), "request_id": str(request_id)},
                    "arguments": {"dish": str(task_id), "operation_id": str(_next(ids))},
                },
            )
        finally:
            stop_server(server, thread)

    assert status == 404
    assert payload == {"ok": False, "error": "not_found"}
    with session_scope(factory) as session:
        assert session.get(wf.ServiceRequest, request_id) is None
        assert (
            session.scalar(
                select(func.count())
                .select_from(wf.WorkflowOperation)
                .where(wf.WorkflowOperation.phase == "held_evidence")
            )
            == 0
        )


@pytest.mark.parametrize(
    "command",
    sorted(postgres_service_module._AGENT_EXPOSED_COMMANDS | set(ACTION_COMMANDS)),
)
def test_no_externally_exposed_command_can_open_an_evidence_hold(command: str) -> None:
    # ``reject`` keeps a describable legacy ``route=evidence`` effect spec, but request
    # validation refuses that route; every other route must not open an Evidence hold.
    routes = ("large", "human-review") if command == "reject" else (None,)
    for route in routes:
        arguments = {} if route is None else {"route": route}
        for flags in (
            {},
            {"verification_hold": True},
            {"semantic_proposal_queued": True},
            {"preconstruction_hold": True},
        ):
            spec = effect_spec_for(command, arguments, **flags)
            assert "open_evidence_hold" not in spec.mutation_kinds, (command, route, flags)


@pytest.mark.parametrize("command", ["approve", "reject", "inspect"])
@pytest.mark.parametrize("transport", ["http", "native"])
def test_verification_validation_failures_preserve_and_replay_original_error(
    workflow_db, tmp_path: Path, command: str, transport: str
) -> None:
    factory, ids, context, _task_id = workflow_db
    run_id, request_id = _next(ids), _next(ids)
    with session_scope(factory) as session:
        _register_run(session, generation_id=context["generation_id"], run_id=run_id,
                      owner="gpt-action", agent="codex")
    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")
    body = {"client": {"run_id": str(run_id), "request_id": str(request_id)},
            "arguments": {"agent": "codex"}}
    with pytest.raises(DishRuleError) as expected:
        validate_postgres_action_request(command, body)
    if transport == "http":
        with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
            thread = start_server_thread(server, name="verification-validation-http")
            try:
                results = [_post_json(
                    f"http://127.0.0.1:{server.server_address[1]}/v1/action/{command}",
                    body=body, token="postgres-action-token",
                ) for _ in range(2)]
            finally:
                stop_server(server, thread)
        assert [status for status, _ in results] == [200, 200]
        first, replayed = [payload for _, payload in results]
    else:
        adapter = native_mcp_server.NativeMCPAdapter(service, owner_id="gpt-action")
        caller = {"subject": "gpt-action"}
        first = adapter.call(f"dish_{command}", body, caller=caller)
        replayed = adapter.call(f"dish_{command}", body, caller=caller)
    assert first["errors"][0]["rule"] == expected.value.rule
    assert replayed["errors"] == first["errors"]
    assert not first["data"].get("request_replayed", False)
    assert replayed["data"]["request_replayed"] is True
    with session_scope(factory) as session:
        request = session.get(wf.ServiceRequest, request_id)
        assert request.principal_class == "verification"
        assert session.scalar(select(func.count()).select_from(wf.ServiceRequestOutcome)
                              .where(wf.ServiceRequestOutcome.request_id == request_id)) == 1
        assert session.scalar(select(func.count()).select_from(wf.CommandExecution)
                              .where(wf.CommandExecution.request_id == request_id)) == 0


@pytest.mark.parametrize("command", ["approve", "reject", "inspect"])
@pytest.mark.parametrize("failure", [
    DishRuleError("CONFLICT", "persistence failed", rule="postgresql_command_rejected"),
    RuntimeError("unexpected persistence failure"),
])
def test_http_verification_persistence_failure_does_not_mask_validation(
    workflow_db, tmp_path: Path, command: str, failure: Exception
) -> None:
    factory, ids, _context, _task_id = workflow_db
    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="postgres-action-token")
    def fail_persistence(*args, **kwargs):
        raise failure
    service.record_replay_validation_failure = fail_persistence
    body = {"client": {"run_id": str(_next(ids)), "request_id": str(_next(ids))},
            "arguments": {"agent": "codex"}}
    with pytest.raises(DishRuleError) as expected:
        validate_postgres_action_request(command, body)
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="verification-validation-fallback")
        try:
            status, result = _post_json(
                f"http://127.0.0.1:{server.server_address[1]}/v1/action/{command}",
                body=body, token="postgres-action-token",
            )
        finally:
            stop_server(server, thread)
    assert status == 200
    assert result["http_status"] == 400
    assert result["errors"][0]["rule"] == expected.value.rule
