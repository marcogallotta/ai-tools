from __future__ import annotations

import uuid
from dataclasses import replace
from collections.abc import Iterator
from pathlib import Path

import pytest

from dish_pg import models
from dish_pg.command_contract import validate_postgres_action_request
from dish_pg.database import session_scope
from dish_pg.read_model import InvalidCursor, ReadModelError
from dish_pg.postgres_service import PostgresRuntimeService
from dish_pg.repositories import CatalogRepository
from dish_tool.content_versions import content_identity
from dish_tool.errors import DishRuleError
from dish_service import mcp_server
from dish_service.http import DishHTTPServer
from tests.support.postgresql.core import _bootstrap_registry, _import_one, core_db
from tests.support.postgresql.command import _call, _port
from tests.support.postgresql.workflow import NOW, _next, _register_run, workflow_db
from tests.support.postgresql.native_read_authority import _install_native_read_authority
from tests.support.postgresql.runtime_validation import runtime_service
from tests.support.thread_teardown import start_server_thread, stop_server


def _add_native_task(
    session,
    ids: Iterator[uuid.UUID],
    context: dict[str, uuid.UUID],
    *,
    section_id: uuid.UUID,
    catalog_version_id: uuid.UUID,
    title: str,
    body: str = "Native read fixture\n",
    completed: bool = False,
    retired: bool = False,
) -> uuid.UUID:
    task_id = _next(ids)
    content_version_id = _next(ids)
    session.add(
        models.DishTask(
            task_id=task_id,
            existence_state="retired" if retired else "isolated",
            creation_route="import",
            import_run_id=context["import_run_id"],
            command_execution_id=None,
            created_at=NOW,
            retired_at=NOW if retired else None,
        )
    )
    session.flush()
    session.add(
        models.DishMutationReceipt(
            generation_id=context["generation_id"],
            task_id=task_id,
            dish_version=1,
            source_route="import",
            import_run_id=context["import_run_id"],
            command_execution_id=None,
            content_changed=True,
            placement_changed=True,
            completion_changed=True,
            archive_changed=False,
            occurred_at=NOW,
        )
    )
    session.flush()
    session.add(
        models.ContentVersion(
            content_version_id=content_version_id,
            generation_id=context["generation_id"],
            task_id=task_id,
            representation_kind="document",
            title=title,
            body=body,
            identity_scheme="canonical-title-body-sha256-v1",
            content_identity=content_identity(title, body),
            creator_route="import",
            import_run_id=context["import_run_id"],
            command_execution_id=None,
            predecessor_content_version_id=None,
            contract_binding_id=context["binding_id"],
            created_dish_version=1,
            created_at=NOW,
        )
    )
    session.add(
        models.DishState(
            generation_id=context["generation_id"],
            task_id=task_id,
            current_content_version_id=content_version_id,
            section_id=section_id,
            registry_version_id=context["registry_version_id"],
            catalog_version_id=catalog_version_id,
            completed=completed,
            completion_reason="imported",
            archived_at=None,
            dish_version=1,
            placement_version=1,
            completion_version=1,
            updated_at=NOW,
        )
    )
    session.flush()
    return task_id


def test_native_title_search_all_scope_finds_inactive_dishes_without_changing_default(workflow_db) -> None:
    factory, ids, context, cooked_id = workflow_db
    with session_scope(factory) as session:
        archived_id = _import_one(session, ids, context, asana_gid="123456790").task_id
        run_id = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        for command, task_id in (("cooked", cooked_id), ("archive", archived_id)):
            assert port.execute(_call(
                command, run_id=run_id, request_id=_next(ids),
                arguments={"dish_id": str(task_id), "agent": "codex"},
            )).ok
        native = _install_native_read_authority(
            session, ids, context, section_ids=(context["section_id"],)
        )
        task_ids = {
            label: _add_native_task(
                session, ids, context, section_id=context["section_id"],
                catalog_version_id=native["catalog_version_id"], title=f"Search task {label}",
                completed=label == "completed", retired=label == "retired",
            )
            for label in ("active", "completed", "retired")
        }
        port = _port(session, ids)

        default = port.reads.native_search(query="task", page_size=10, cursor=None)
        assert default is not None
        assert [(row["dish_id"], row["status"]) for row in default["results"]] == [
            (str(task_ids["active"]), "active")
        ]
        first = port.reads.native_search(
            query="task", page_size=2, cursor=None, scope="all"
        )
        assert first is not None and first["next_cursor"] is not None
        with pytest.raises(InvalidCursor):
            port.reads.native_search(
                query="task", page_size=2, cursor=first["next_cursor"]
            )
        second = port.reads.native_search(
            query="task", page_size=2, cursor=first["next_cursor"], scope="all"
        )
        assert second is not None and second["next_cursor"] is None
        found = {row["dish_id"]: row["status"] for row in first["results"] + second["results"]}
        assert found == {
            str(task_ids["active"]): "active", str(task_ids["completed"]): "completed",
            str(cooked_id): "cooked", str(archived_id): "archived",
        }


def test_content_search_body_hits_are_live_bounded_leads(workflow_db) -> None:
    factory, ids, context, _ = workflow_db
    with session_scope(factory) as session:
        native = _install_native_read_authority(
            session, ids, context, section_ids=(context["section_id"],)
        )
        task_ids = [
            _add_native_task(
                session, ids, context, section_id=context["section_id"],
                catalog_version_id=native["catalog_version_id"], title=f"Plain {number}",
            )
            for number in range(3)
        ]
        port = _port(session, ids)
        first = port.reads.content_search(query="read fixture", page_size=2, cursor=None)
        assert [row["dish_id"] for row in first["results"]] == [str(value) for value in task_ids[:2]]
        assert all(row["matched_fields"] == ["body"] for row in first["results"])
        assert all("read fixture" in row["excerpts"]["body"] for row in first["results"])
        assert first["next_cursor"] and first["consistency"] == "live_pages"
        with pytest.raises(InvalidCursor):
            port.reads.content_search(query="plain", page_size=2, cursor=first["next_cursor"])
        second = port.reads.content_search(
            query="read fixture", page_size=2, cursor=first["next_cursor"]
        )
        assert [row["dish_id"] for row in second["results"]] == [str(task_ids[2])]
        assert second["exhausted"] is True
        empty = port.reads.content_search(query="pineapple", page_size=2, cursor=None)
        assert empty["results"] == [] and "does not prove" in empty["message"]


def test_content_search_matches_literal_wildcards_and_both_fields(workflow_db) -> None:
    factory, ids, context, _ = workflow_db
    with session_scope(factory) as session:
        native = _install_native_read_authority(
            session, ids, context, section_ids=(context["section_id"],)
        )
        both_id = _add_native_task(
            session, ids, context, section_id=context["section_id"],
            catalog_version_id=native["catalog_version_id"],
            title="Cabbage 100%", body="cAbBaGe with 100% garlic\n",
        )
        _add_native_task(
            session, ids, context, section_id=context["section_id"],
            catalog_version_id=native["catalog_version_id"],
            title="Cabbage 100g", body="cabbage with 100g garlic\n",
        )
        port = _port(session, ids)
        exact = port.reads.content_search(query="100%", page_size=20, cursor=None)
        assert [row["dish_id"] for row in exact["results"]] == [str(both_id)]
        assert exact["results"][0]["matched_fields"] == ["title", "body"]
        assert all(len(value) <= 200 for value in exact["results"][0]["excerpts"].values())
        case = port.reads.content_search(query="CABBAGE", page_size=20, cursor=None)
        assert len(case["results"]) == 2
        assert all(row["matched_fields"] == ["title", "body"] for row in case["results"])


def test_content_search_past_cook_requires_transition_not_log(workflow_db) -> None:
    factory, ids, context, task_id = workflow_db
    with session_scope(factory) as session:
        archived_id = _import_one(session, ids, context, asana_gid="123456799").task_id
        run_id = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        assert port.execute(_call(
            "record-cook-log", run_id=run_id, request_id=_next(ids),
            arguments={"dish_id": str(task_id), "agent": "codex", "text": "used cabbage"},
        )).ok
        assert port.reads.content_search(
            query="imported task", page_size=20, cursor=None, past_cook_only=True
        )["results"] == []
        assert port.execute(_call(
            "cooked", run_id=run_id, request_id=_next(ids),
            arguments={"dish_id": str(task_id), "agent": "codex"},
        )).ok
        found = port.reads.content_search(
            query="imported task", page_size=20, cursor=None, past_cook_only=True
        )["results"]
        assert len(found) == 1
        assert found[0]["past_cook_evidence"] == [{
            "kind": "native_cooked_transition", "source_generation_id": str(context["generation_id"])
        }]
        assert port.execute(_call(
            "archive", run_id=run_id, request_id=_next(ids),
            arguments={"dish_id": str(archived_id), "agent": "codex"},
        )).ok
        assert [row["dish_id"] for row in port.reads.content_search(
            query="imported task", page_size=20, cursor=None
        )["results"]] == [str(task_id)]


def test_content_search_legacy_join_survives_later_leave(core_db) -> None:
    factory, ids = core_db
    with session_scope(factory) as session:
        context = _bootstrap_registry(session, ids, generation_status="active")
        task_id = _import_one(session, ids, context).task_id
        generic_id = _import_one(
            session, ids, context, asana_gid="123456799", completed=True,
        ).task_id
        history_project_id = _next(ids)
        session.add(models.GovernedProject(
            project_id=history_project_id, logical_name="Cooking History", lifecycle="active",
            import_run_id=context["import_run_id"], created_at=NOW, retired_at=None,
        ))
        session.flush()
        session.add(models.ProjectExternalAlias(
            alias_id=_next(ids), project_id=history_project_id, external_system="asana",
            external_id="1215259129474849", origin="imported",
            import_run_id=context["import_run_id"], projection_event_id=None,
            state="active", created_at=NOW, retired_at=None,
        ))
        for revision, event_kind in ((1, "joined"), (2, "left")):
            session.add(models.TaskProjectMembershipEvent(
                membership_event_id=_next(ids), generation_id=context["generation_id"],
                task_id=task_id, project_id=history_project_id,
                event_kind=event_kind, membership_revision=revision,
                provenance_route="import", import_run_id=context["import_run_id"],
                command_execution_id=None, occurred_at=NOW,
            ))
        session.flush()
        page = _port(session, ids).reads.content_search(
            query="imported task", page_size=20, cursor=None, past_cook_only=True,
        )
        assert [row["dish_id"] for row in page["results"]] == [str(task_id)]
        assert page["results"][0]["past_cook_evidence"] == [{
            "kind": "legacy_cooking_history_membership",
            "source_generation_id": str(context["generation_id"]),
        }]
        assert str(generic_id) not in [row["dish_id"] for row in page["results"]]


def _rollover_search_fixture(session, ids, context, task_id: uuid.UUID) -> uuid.UUID:
    predecessor_id = context["generation_id"]
    predecessor = session.get(models.AuthorityGeneration, predecessor_id)
    predecessor.status = "retired"
    predecessor.retired_at = NOW
    generation_id, registry_id, activation_id = _next(ids), _next(ids), _next(ids)
    session.add(models.AuthorityGeneration(
        generation_id=generation_id, predecessor_generation_id=predecessor_id,
        creation_reason="test_fixture_recovery", external_restore_control_id=None,
        schema_head=predecessor.schema_head, dish_release=predecessor.dish_release,
        status="active", created_at=NOW, retired_at=None,
    ))
    session.flush()
    session.add(models.SectionRegistryVersion(
        registry_version_id=registry_id, generation_id=generation_id, version_number=1,
        import_run_id=context["import_run_id"], contract_binding_id=context["binding_id"],
        registry_sha256="c" * 64, created_at=NOW,
    ))
    session.flush()
    session.add(models.SectionRegistryEntry(
        registry_version_id=registry_id, section_id=context["section_id"],
        ordinal=0, display_name="Research Queue", workflow_role="research_queue",
    ))
    session.add(models.SectionRegistryActivation(
        registry_activation_id=activation_id, generation_id=generation_id,
        registry_version_id=registry_id, activation_route="import",
        import_run_id=context["import_run_id"], command_execution_id=None,
        registry_revision=1, activated_at=NOW,
    ))
    session.flush()
    session.add(models.ActiveSectionRegistry(
        generation_id=generation_id, registry_version_id=registry_id,
        registry_activation_id=activation_id, registry_revision=1, updated_at=NOW,
    ))
    old_state = session.get(models.DishState, (predecessor_id, task_id))
    old_content = session.get(models.ContentVersion, old_state.current_content_version_id)
    content_id = _next(ids)
    session.add(models.DishMutationReceipt(
        generation_id=generation_id, task_id=task_id, dish_version=1,
        source_route="import", import_run_id=context["import_run_id"],
        command_execution_id=None, content_changed=True, placement_changed=True,
        completion_changed=True, archive_changed=False, occurred_at=NOW,
    ))
    session.flush()
    session.add(models.ContentVersion(
        content_version_id=content_id, generation_id=generation_id, task_id=task_id,
        representation_kind="document", title=old_content.title, body=old_content.body,
        identity_scheme=old_content.identity_scheme,
        content_identity=old_content.content_identity, creator_route="import",
        import_run_id=context["import_run_id"], command_execution_id=None,
        predecessor_content_version_id=None, contract_binding_id=context["binding_id"],
        created_dish_version=1, created_at=NOW,
    ))
    session.flush()
    session.add(models.DishState(
        generation_id=generation_id, task_id=task_id,
        current_content_version_id=content_id, section_id=context["section_id"],
        registry_version_id=registry_id, catalog_version_id=None,
        completed=False, completion_reason="imported",
        archived_at=None, dish_version=1, placement_version=1,
        completion_version=1, updated_at=NOW,
    ))
    session.add(models.TaskMembershipHead(
        generation_id=generation_id, task_id=task_id,
        membership_revision=0, updated_at=NOW,
    ))
    session.flush()
    context["generation_id"] = generation_id
    context["registry_version_id"] = registry_id
    return generation_id


def test_content_search_and_cook_logs_retain_two_ancestor_generations(core_db) -> None:
    factory, ids = core_db
    with session_scope(factory) as session:
        context = _bootstrap_registry(session, ids, generation_status="active")
        task_id = _import_one(session, ids, context).task_id
        original_generation_id = context["generation_id"]
        run_id = _next(ids)
        _register_run(session, generation_id=original_generation_id, run_id=run_id)
        port = _port(session, ids)
        assert port.execute(_call(
            "record-cook-log", run_id=run_id, request_id=_next(ids),
            arguments={"dish_id": str(task_id), "agent": "codex", "text": "used cabbage"},
        )).ok
        assert port.execute(_call(
            "cooked", run_id=run_id, request_id=_next(ids),
            arguments={"dish_id": str(task_id), "agent": "codex"},
        )).ok
        first = _rollover_search_fixture(session, ids, context, task_id)
        second = _rollover_search_fixture(session, ids, context, task_id)
        page = _port(session, ids).reads.content_search(
            query="imported task", page_size=20, cursor=None, past_cook_only=True,
        )
        assert page["generation_id"] == str(second)
        assert page["results"][0]["past_cook_evidence"] == [{
            "kind": "native_cooked_transition",
            "source_generation_id": str(original_generation_id),
        }]
        logs = _port(session, ids).execute(_call(
            "cook-logs", run_id=_next(ids), request_id=None,
            arguments={"dish_id": str(task_id), "agent": "codex"},
        ))
        assert logs.ok and logs.data["logs"][0]["generation_id"] == str(original_generation_id)
        assert first != second


def test_content_search_action_validation_binds_literal_filter_and_no_request_id() -> None:
    run_id = "11111111-1111-4111-8111-111111111111"
    client, arguments = validate_postgres_action_request("content-search", {
        "client": {"run_id": run_id},
        "arguments": {"query": "  cabbage  ", "agent": "codex", "past_cook_only": True},
    })
    assert client["run_id"] == run_id
    assert arguments == {
        "query": "cabbage", "agent": "codex", "page_size": 20, "past_cook_only": True,
    }
    with pytest.raises(DishRuleError) as request_error:
        validate_postgres_action_request("content-search", {
            "client": {"run_id": run_id, "request_id": "22222222-2222-4222-8222-222222222222"},
            "arguments": {"query": "cabbage", "agent": "codex"},
        })
    assert request_error.value.rule == "request_field_unexpected"
    with pytest.raises(DishRuleError) as scope_error:
        validate_postgres_action_request("content-search", {
            "client": {"run_id": run_id},
            "arguments": {"query": "cabbage", "agent": "codex", "scope": "all"},
        })
    assert scope_error.value.rule == "argument_field_forbidden"


def test_content_search_action_backed_mcp_round_trip(core_db, tmp_path: Path, request) -> None:
    if not request.config.getoption("--postgresql"):
        pytest.skip("HTTP round trip requires the disposable PostgreSQL test database")
    factory, ids = core_db
    with session_scope(factory) as session:
        context = _bootstrap_registry(session, ids, generation_status="active")
        task_id = _import_one(session, ids, context).task_id
        archived_id = _import_one(session, ids, context, asana_gid="123456790").task_id
        run_id = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        assert _port(session, ids).execute(_call(
            "archive", run_id=run_id, request_id=_next(ids),
            arguments={"dish_id": str(archived_id), "agent": "codex"},
        )).ok

    service = runtime_service(factory, tmp_path)
    service.config = replace(service.config, action_token="local-action-token")
    with DishHTTPServer(("127.0.0.1", 0), service, surface_mode="action") as server:
        thread = start_server_thread(server, name="content-search-mcp-round-trip")
        adapter = mcp_server.DishMCPAdapter(
            action_url=f"http://127.0.0.1:{server.server_address[1]}",
            action_token="local-action-token",
        )
        def call(name: str, arguments: dict) -> dict:
            return adapter.call(name, {
                "client": {"run_id": str(run_id)},
                "arguments": {"agent": "codex", **arguments},
            })
        try:
            found = call("dish_content_search", {"query": "canonical body"})
            assert found["ok"] is True, found
            assert [(row["dish_id"], row["matched_fields"]) for row in found["data"]["results"]] == [
                (str(task_id), ["body"]),
            ]
            assert call("dish_read", {"dish_id": str(task_id)})["ok"] is True
            assert call("dish_cook_logs", {"dish_id": str(task_id)})["ok"] is True
            empty = call("dish_content_search", {"query": "cabbage"})
            assert empty["ok"] is True and empty["data"]["results"] == []
            assert "does not prove" in empty["data"]["message"]
            title_only = call("dish_search", {"query": "canonical body"})
            assert title_only["ok"] is True and title_only["data"]["results"] == []
        finally:
            stop_server(server, thread)


def test_legacy_title_search_all_scope_finds_completed_and_archived_dishes(workflow_db) -> None:
    factory, ids, context, cooked_id = workflow_db
    with session_scope(factory) as session:
        archived_id = _import_one(session, ids, context, asana_gid="123456790").task_id
        run_id = _next(ids)
        _register_run(session, generation_id=context["generation_id"], run_id=run_id)
        port = _port(session, ids)
        for command, task_id in (("cooked", cooked_id), ("archive", archived_id)):
            assert port.execute(_call(
                command, run_id=run_id, request_id=_next(ids),
                arguments={"dish_id": str(task_id), "agent": "codex"},
            )).ok
        service = object.__new__(PostgresRuntimeService)
        service._cursor_secret = b"legacy-search-test-secret-is-at-least-32-bytes"
        default = service._execute_search(session, {"query": "imported task", "page_size": 10})
        assert default.ok and default.data["results"] == []
        first = service._execute_search(
            session, {"query": "imported task", "page_size": 1, "scope": "all"}
        )
        assert first.ok and first.data["next_cursor"]
        wrong_scope = service._execute_search(
            session, {"query": "imported task", "page_size": 1,
                      "cursor": first.data["next_cursor"]}
        )
        assert not wrong_scope.ok and wrong_scope.code == "INVALID_ARGUMENT"
        second = service._execute_search(
            session, {"query": "imported task", "page_size": 1, "scope": "all",
                      "cursor": first.data["next_cursor"]}
        )
        assert second.ok
        found = {row["dish_id"]: row["status"] for row in
                 first.data["results"] + second.data["results"]}
        assert found == {str(cooked_id): "cooked", str(archived_id): "archived"}


def test_native_pointer_moves_ordinary_reads_to_native_catalog(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    with session_scope(factory) as session:
        second_section_id = _next(ids)
        session.add(
            models.GovernedSection(
                section_id=second_section_id,
                project_id=context["project_id"],
                logical_name="Native read destination",
                lifecycle="active",
                import_run_id=context["import_run_id"],
                created_at=NOW,
                retired_at=None,
            )
        )
        session.add(
            models.SectionRegistryEntry(
                registry_version_id=context["registry_version_id"],
                section_id=second_section_id,
                ordinal=1,
                display_name="Native read destination",
                workflow_role="destination",
            )
        )
        session.flush()
        native = _install_native_read_authority(
            session,
            ids,
            context,
            section_ids=(context["section_id"], second_section_id),
        )
        task_ids = tuple(
            _add_native_task(
                session,
                ids,
                context,
                section_id=second_section_id,
                catalog_version_id=native["catalog_version_id"],
                title=f"Native task {index}",
            )
            for index in range(3)
        )
        port = _port(session, ids)

        sections = port.reads.sections()
        assert [row["section_id"] for row in sections] == [str(context["section_id"]), str(second_section_id)]
        assert {row["catalog_version_id"] for row in sections} == {str(native["catalog_version_id"])}
        assert {row["runtime_attestation_id"] for row in sections} == {str(native["attestation_id"])}

        first = port.reads.section_tasks(
            section_reference=second_section_id, page_size=2
        )
        assert [item.task_id for item in first.items] == list(task_ids[:2])
        assert first.read_authority["catalog_version_id"] == str(
            native["catalog_version_id"]
        )
        assert first.next_cursor is not None
        cursor_payload = port.reads.cursor_codec.decode(first.next_cursor)
        assert cursor_payload["runtime_attestation_id"] == str(native["attestation_id"])
        second = port.reads.section_tasks(
            section_reference=second_section_id,
            page_size=2,
            cursor=first.next_cursor,
        )
        assert [item.task_id for item in second.items] == [task_ids[2]]

        search = port.reads.native_search(query="Native task", page_size=2, cursor=None)
        assert search is not None
        assert search["catalog_version_id"] == str(native["catalog_version_id"])
        assert search["runtime_attestation_id"] == str(native["attestation_id"])
        assert [row["dish_id"] for row in search["results"]] == [
            str(value) for value in task_ids[:2]
        ]
        assert search["next_cursor"] is not None
        second_search = port.reads.native_search(
            query="Native task", page_size=2, cursor=search["next_cursor"]
        )
        assert second_search is not None
        assert [row["dish_id"] for row in second_search["results"]] == [str(task_ids[2])]

        read = port.execute(
            _call("read", run_id=_next(ids), arguments={"dish_id": str(task_ids[0])})
        )
        assert read.ok
        assert read.data["section_id"] == str(second_section_id)
        assert read.data["catalog_version_id"] == str(native["catalog_version_id"])
        assert read.data["runtime_attestation_id"] == str(native["attestation_id"])
        assert read.data["membership_revision"] is None


def test_native_reads_do_not_fall_back_after_transition_witness(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    with session_scope(factory) as session:
        session.add(
            models.AppliedMigrationEvent(
                migration_event_id=_next(ids),
                generation_id=context["generation_id"],
                revision="0050_native_runtime_switch_test",
                predecessor_revision="0049_native_runtime_authority_spine",
                migration_code_sha256="d" * 64,
                dish_release="dish-42619b9",
                initiator="test",
                outcome="applied",
                started_at=NOW,
                terminal_at=NOW,
                details={
                    "authority_transition": "native_section_runtime_root_v1",
                    "source_commit_sha": "e" * 40,
                },
            )
        )
        session.flush()
        port = _port(session, ids)

        with pytest.raises(
            ReadModelError, match="native runtime root is missing after the authority transition"
        ):
            port.reads.sections()


def test_native_reads_fail_closed_when_catalog_moves_past_runtime_pointer(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    with session_scope(factory) as session:
        native = _install_native_read_authority(
            session,
            ids,
            context,
            section_ids=(context["section_id"],),
        )
        next_catalog_version_id = _next(ids)
        CatalogRepository(session).install_catalog_revision(
            version=models.SectionCatalogVersion(
                catalog_version_id=next_catalog_version_id,
                generation_id=context["generation_id"],
                version_number=2,
                contract_binding_id=context["binding_id"],
                catalog_sha256="b" * 64,
                source_registry_version_id=None,
                transform_sha256=None,
                created_at=NOW,
            ),
            entries=(
                models.SectionCatalogEntry(
                    catalog_version_id=next_catalog_version_id,
                    section_id=context["section_id"],
                    ordinal=0,
                    display_name="Research Queue",
                    workflow_role="research_queue",
                ),
            ),
            activation=models.SectionCatalogActivation(
                catalog_activation_id=_next(ids),
                generation_id=context["generation_id"],
                catalog_version_id=next_catalog_version_id,
                activation_route="recovery",
                import_run_id=None,
                command_execution_id=None,
                catalog_revision=2,
                activated_at=NOW,
            ),
            expected_catalog_version_id=native["catalog_version_id"],
            expected_catalog_activation_id=native["catalog_activation_id"],
            expected_catalog_revision=1,
        )
        with pytest.raises(ReadModelError, match="stale against the active catalog"):
            _port(session, ids).reads.sections()


def test_native_reads_validate_runtime_attestation_hash(workflow_db) -> None:
    factory, ids, context, _task_id = workflow_db
    with session_scope(factory) as session:
        _install_native_read_authority(
            session,
            ids,
            context,
            section_ids=(context["section_id"],),
            attestation_hash="0" * 64,
        )
        with pytest.raises(ReadModelError, match="attestation hash is inconsistent"):
            _port(session, ids).reads.sections()
