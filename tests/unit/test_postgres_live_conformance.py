from __future__ import annotations

import logging
from collections.abc import Callable

import pytest

import ingestion.postgres_conformance_verifier as verifier_module
from application.postgres_conformance import PostgresDatabaseConformanceEvidence
from application.postgres_sync import POSTGRES_CONSUMER_SCHEMA, POSTGRES_SYNC_SCHEMA
from ingestion.postgres_conformance_verifier import (
    _DATABASE_OWNER_SQL,
    PostgresLiveDatabaseConformanceInspector,
)
from ingestion.postgres_gold_repository import (
    _CURRENT_CUTOVER_SQL,
    _SCHEMA_SPECIFICATION,
    POSTGRES_HOST,
    POSTGRES_PORT,
    POSTGRES_USER,
    PostgresGoldRepositoryError,
    PostgresSyncConfig,
)
from scripts.provision_postgres_role import POSTGRES_OWNER_ROLE, POSTGRES_ROLE, POSTGRES_SYNC_ROLE


class FakeCursor:
    def __init__(self, *, timezone: str = "UTC") -> None:
        self.timezone = timezone
        self.queries: list[str] = []
        self._one: tuple[object, ...] | None = None
        self._many: list[tuple[object, ...]] = []

    @property
    def rowcount(self) -> int:
        return 1

    def execute(self, query: str, params: tuple[object, ...] | None = None) -> FakeCursor:
        self.queries.append(query)
        if query == _CURRENT_CUTOVER_SQL:
            self._one = (True, False, False)
        elif "FROM information_schema.tables" in query:
            self._many = sorted((table.schema, table.name) for table in _SCHEMA_SPECIFICATION)
        elif "FROM information_schema.columns" in query and "table_name = %s" not in query:
            self._many = [
                (
                    table.schema,
                    table.name,
                    ordinal,
                    column.name,
                    column.data_type,
                    column.precision if column.data_type == "timestamp with time zone" else None,
                    column.precision if column.data_type == "character" else None,
                    "YES" if column.nullable else "NO",
                )
                for table in _SCHEMA_SPECIFICATION
                for ordinal, column in enumerate(table.columns, start=1)
            ]
        elif "generation_expression" in query:
            self._one = (
                "ALWAYS",
                "timezone('UTC'::text, timestamp_m1)::date + CASE "
                "EXTRACT(isodow FROM timezone('UTC'::text, timestamp_m1))::integer "
                "WHEN 5 THEN 3 WHEN 6 THEN 2 WHEN 7 THEN 1 ELSE 1 END",
            )
        elif "FROM pg_constraint" in query:
            self._many = [
                (table.schema, table.name, "p", table.primary_key)
                for table in sorted(
                    _SCHEMA_SPECIFICATION,
                    key=lambda item: (item.schema, item.name),
                )
            ]
        elif "current_database() = 'macro_loader'" in query:
            self._one = (0,)
        elif "FROM pg_roles" in query:
            self._many = [
                (POSTGRES_ROLE, True, False, False, False, False, False),
                (POSTGRES_SYNC_ROLE, True, False, False, False, False, False),
            ]
        elif "FROM pg_database" in query:
            self._one = (POSTGRES_SYNC_ROLE,)
        elif "FROM pg_namespace AS namespaces" in query and "classes" not in query:
            self._many = [
                (schema, POSTGRES_OWNER_ROLE)
                for schema in sorted((POSTGRES_CONSUMER_SCHEMA, POSTGRES_SYNC_SCHEMA))
            ]
        elif "SELECT relname FROM pg_class AS relations" in query:
            self._many = []
        elif "FROM pg_class AS classes" in query:
            self._many = [
                (table.schema, table.name, POSTGRES_OWNER_ROLE)
                for table in sorted(
                    _SCHEMA_SPECIFICATION,
                    key=lambda item: (item.schema, item.name),
                )
            ]
        elif "has_schema_privilege" in query:
            self._one = (
                True,
                False,
                True,
                True,
            )
        elif "has_table_privilege" in query:
            assert params is not None
            if "'SELECT')" in query and "'INSERT')" not in query:
                self._one = (params[0] != "public",)
                return self
            has_dml = params[0] == POSTGRES_SYNC_ROLE and "schema_migrations" not in str(params[1])
            self._one = (True, has_dml)
            self._one = (self._one[0], self._one[1], self._one[1], self._one[1])
        elif query == "SHOW TIME ZONE":
            self._one = (self.timezone,)
        elif query.startswith("SHOW "):
            settings: dict[str, object] = {
                "SHOW application_name": "macro-loader",
                "SHOW lock_timeout": "5s",
                "SHOW statement_timeout": "300s",
                "SHOW idle_in_transaction_session_timeout": "30s",
                "SHOW jit": "off",
            }
            self._one = (settings[query],)
        elif query.startswith("SELECT %s::TIMESTAMPTZ(6)"):
            assert params is not None
            self._one = (params[0],)
        return self

    def fetchone(self) -> tuple[object, ...] | None:
        return self._one

    def fetchall(self) -> list[tuple[object, ...]]:
        return self._many

    def close(self) -> None:
        return None


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> FakeCursor:
        return self._cursor

    def commit(self) -> None:
        raise AssertionError("live conformance inspection must not commit")

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def _config() -> PostgresSyncConfig:
    return PostgresSyncConfig(POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, "macro_loader", "secret")


def _fake_connection_factory(
    *, timezone: str = "UTC"
) -> tuple[Callable[[PostgresSyncConfig], FakeConnection], list[FakeConnection]]:
    connections: list[FakeConnection] = []

    def create_connection(_: PostgresSyncConfig) -> FakeConnection:
        if connections:
            assert connections[0].closed, "schema transaction must close before metadata checks"
        connection = FakeConnection(FakeCursor(timezone=timezone))
        connections.append(connection)
        return connection

    return create_connection, connections


def test_live_inspector_independently_checks_schema_roles_session_and_temporal_probes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection_factory, connections = _fake_connection_factory()
    inspector = PostgresLiveDatabaseConformanceInspector(
        _config(), connection_factory=connection_factory
    )

    with caplog.at_level(logging.DEBUG, logger="ingestion.postgres_conformance_verifier"):
        evidence = inspector.inspect()

    assert evidence == PostgresDatabaseConformanceEvidence(28, 3, 2)
    assert "postgres live conformance inspection started" in caplog.text
    assert "schema_table_count=28 temporal_probe_count=2" in caplog.text
    assert "secret" not in caplog.text
    assert connections[0].rollbacks == 1
    assert all(connection.closed for connection in connections)
    final_cursor = connections[-1].cursor()
    assert final_cursor.queries.count("SELECT %s::TIMESTAMPTZ(6)") == 2
    assert all(
        "SET TRANSACTION READ ONLY" in connection.cursor().queries for connection in connections
    )
    assert not any(
        "refresh" in query.lower()
        for connection in connections
        for query in connection.cursor().queries
    )


def test_live_inspector_fails_closed_and_rolls_back_when_session_timezone_drifts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection_factory, connections = _fake_connection_factory(timezone="Europe/Berlin")
    inspector = PostgresLiveDatabaseConformanceInspector(
        _config(), connection_factory=connection_factory
    )

    with (
        caplog.at_level(logging.DEBUG, logger="ingestion.postgres_conformance_verifier"),
        pytest.raises(PostgresGoldRepositoryError, match="live conformance inspection failed"),
    ):
        inspector.inspect()
    assert connections[0].rollbacks == 1
    assert all(connection.closed for connection in connections)
    assert all(connection.rollbacks == 1 for connection in connections)
    assert "error_type=ValueError" in caplog.text
    assert "session timezone differs" not in caplog.text
    assert "secret" not in caplog.text


def test_live_inspector_rejects_duplicate_primary_key_metadata() -> None:
    class DuplicateKeyCursor(FakeCursor):
        def execute(
            self, query: str, params: tuple[object, ...] | None = None
        ) -> DuplicateKeyCursor:
            result = super().execute(query, params)
            if "FROM pg_constraint" in query:
                self._many.append(self._many[0])
            return result

    inspector = PostgresLiveDatabaseConformanceInspector(
        _config(), connection_factory=lambda _: FakeConnection(DuplicateKeyCursor())
    )

    with pytest.raises(PostgresGoldRepositoryError, match="live conformance inspection failed"):
        inspector.inspect()
    assert not inspector._setting_matches("unexpected", 5_000)


def test_live_inspector_requires_macro_writer_database_ownership() -> None:
    class WrongDatabaseOwnerCursor(FakeCursor):
        def execute(
            self, query: str, params: tuple[object, ...] | None = None
        ) -> WrongDatabaseOwnerCursor:
            result = super().execute(query, params)
            if query == _DATABASE_OWNER_SQL:
                self._one = ("postgres",)
            return result

    inspector = PostgresLiveDatabaseConformanceInspector(_config())
    with pytest.raises(ValueError, match="macro_loader database owner differs"):
        inspector._assert_roles(WrongDatabaseOwnerCursor())


def test_live_inspector_rejects_unexpected_loader_namespace_roles() -> None:
    class UnexpectedRoleCursor(FakeCursor):
        def execute(
            self, query: str, params: tuple[object, ...] | None = None
        ) -> UnexpectedRoleCursor:
            result = super().execute(query, params)
            if "FROM pg_roles" in query:
                self._many.append(
                    ("macro-loader-unexpected", True, False, False, False, False, False)
                )
            return result

    inspector = PostgresLiveDatabaseConformanceInspector(_config())
    with pytest.raises(ValueError, match="roles differ"):
        inspector._assert_roles(UnexpectedRoleCursor())


def test_live_inspector_closes_every_connection_when_role_check_fails() -> None:
    class FailingRoleCursor(FakeCursor):
        def execute(
            self, query: str, params: tuple[object, ...] | None = None
        ) -> FailingRoleCursor:
            if query == _DATABASE_OWNER_SQL:
                raise RuntimeError("private role failure")
            return super().execute(query, params)

    connections: list[FakeConnection] = []

    def factory(_: PostgresSyncConfig) -> FakeConnection:
        if connections:
            assert connections[0].closed
        connection = FakeConnection(FailingRoleCursor())
        connections.append(connection)
        return connection

    inspector = PostgresLiveDatabaseConformanceInspector(_config(), connection_factory=factory)

    with pytest.raises(PostgresGoldRepositoryError, match="live conformance inspection failed"):
        inspector.inspect()

    assert len(connections) == 2
    assert all(connection.closed for connection in connections)
    assert all(connection.rollbacks == 1 for connection in connections)


@pytest.mark.parametrize(
    "cutover",
    [
        pytest.param((False, False, False), id="wrong-version"),
        pytest.param((None, False, False), id="empty-ledger"),
        pytest.param((True, True, False), id="view-or-materialized-view"),
        pytest.param((True, False, True), id="function"),
        pytest.param(None, id="missing-result"),
    ],
)
def test_independent_inspector_rejects_incomplete_cutover(
    cutover: tuple[object, ...] | None,
) -> None:
    class CutoverCursor(FakeCursor):
        def execute(self, query: str, params: tuple[object, ...] | None = None) -> CutoverCursor:
            super().execute(query, params)
            if query == _CURRENT_CUTOVER_SQL:
                self._one = cutover
            return self

    connection = FakeConnection(CutoverCursor())
    inspector = PostgresLiveDatabaseConformanceInspector(
        _config(), connection_factory=lambda _: connection
    )
    with pytest.raises(PostgresGoldRepositoryError, match="live conformance inspection failed"):
        inspector.inspect()
    assert connection.closed
    assert connection.rollbacks == 1


def test_inspector_calls_shared_cutover_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    def guard(cursor: object) -> None:
        calls.append(cursor)
        raise ValueError("cutover rejected")

    monkeypatch.setattr(verifier_module, "_assert_current_cutover", guard)
    cursor = FakeCursor()
    with pytest.raises(ValueError, match="cutover rejected"):
        PostgresLiveDatabaseConformanceInspector._assert_schema(cursor)
    assert calls == [cursor]
