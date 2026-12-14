from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta, timezone

import pytest

import ingestion.postgres_gold_repository as module
from application.postgres_sync import (
    POSTGRES_DATASET_ID,
    POSTGRES_RAW_COLUMNS,
    GoldDeltaPlan,
    GoldRowDigest,
    GoldRowPayload,
    GoldSyncState,
    GoldSyncTransaction,
    GoldTargetSummary,
)
from ingestion.postgres_gold_repository import (
    POSTGRES_HOST,
    POSTGRES_PORT,
    POSTGRES_USER,
    PostgresAdminConfig,
    PostgresGoldRepositoryError,
    PostgresGoldSchemaMigrator,
    PostgresGoldSchemaReconstructor,
    PostgresGoldSyncRepository,
    PostgresLockContentionError,
    PostgresSyncConfig,
    PostgresTimeoutPolicy,
)


def _ts(day: int) -> datetime:
    return datetime(2026, 8, day, tzinfo=UTC)


def _config(password: str = "repo-secret") -> PostgresSyncConfig:
    return PostgresSyncConfig(POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, "macro_loader", password)


def _admin_config(password: str = "admin-secret") -> PostgresAdminConfig:
    return PostgresAdminConfig(
        POSTGRES_HOST, POSTGRES_PORT, "macro-loader-admin", "macro_loader", password
    )


def _row(day: int, value: float) -> GoldRowPayload:
    return GoldRowPayload(_ts(day), tuple(value for _ in POSTGRES_RAW_COLUMNS[1:]))


def _state(
    *, count: int = 2, minimum: datetime | None = None, maximum: datetime | None = None
) -> GoldSyncState:
    if minimum is None and count:
        minimum = _ts(1)
    if maximum is None and count:
        maximum = _ts(2)
    return GoldSyncState(
        dataset_id=POSTGRES_DATASET_ID,
        source_build_id="20260822T100000Z",
        data_sha256="a" * 64,
        schema_version=1,
        feature_version=1,
        row_count=count,
        min_timestamp=minimum,
        max_timestamp=maximum,
        synced_at_utc=_ts(22),
    )


class FakeCursor:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.one: tuple[object, ...] | None = None
        self.many: list[tuple[object, ...]] = []
        self._rowcount = 1

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def execute(self, query: str, params: object = None) -> object:
        self.connection.events.append(("execute", query, params))
        self._rowcount = self.connection.rowcounts.get(query, 1)
        if self.connection.fail_on and self.connection.fail_on in query:
            raise RuntimeError("database failure repo-secret")
        if query == module._CURRENT_CUTOVER_SQL:
            self.one = self.connection.cutover
        elif query.startswith("SELECT to_regclass"):
            self.one = (self.connection.ledger,)
        elif query.startswith("SELECT version"):
            self.many = [(version,) for version in self.connection.versions]
        elif query.startswith("SELECT (SELECT count(*) FROM pg_class"):
            self.one = (self.connection.object_count,)
        elif "FROM information_schema.tables" in query:
            self.many = sorted(
                (specification.schema, specification.name)
                for specification in module._SCHEMA_SPECIFICATION
            )
        elif "FROM information_schema.columns" in query and "table_name = %s" not in query:
            self.many = [
                (
                    specification.schema,
                    specification.name,
                    ordinal,
                    column.name,
                    column.data_type,
                    column.precision if column.data_type == "timestamp with time zone" else None,
                    column.precision if column.data_type == "character" else None,
                    "YES" if column.nullable else "NO",
                )
                for specification in module._SCHEMA_SPECIFICATION
                for ordinal, column in enumerate(specification.columns, start=1)
            ]
        elif "generation_expression" in query:
            self.one = (
                "ALWAYS",
                "timezone('UTC'::text, timestamp_m1)::date + CASE "
                "EXTRACT(isodow FROM timezone('UTC'::text, timestamp_m1))::integer "
                "WHEN 5 THEN 3 WHEN 6 THEN 2 WHEN 7 THEN 1 ELSE 1 END",
            )
        elif "FROM pg_constraint" in query:
            self.many = [
                (
                    specification.schema,
                    specification.name,
                    "p",
                    specification.primary_key,
                )
                for specification in module._SCHEMA_SPECIFICATION
            ]
        elif "SELECT relname FROM pg_class AS relations" in query:
            self.many = []
        elif "has_table_privilege" in query:
            if "'SELECT'" in query:
                self.one = (params[0] != "public",) if isinstance(params, tuple) else (True,)
            else:
                self.one = (False,)
        elif query.startswith("SELECT dataset_id"):
            self.one = self.connection.state_row
        elif query.startswith("SELECT timestamp_m1, row_sha256"):
            self.many = list(self.connection.digest_rows)
        elif query.startswith('SELECT "timestamp_m1"'):
            self.many = list(self.connection.consumer_rows)
        elif query.startswith("SELECT COUNT"):
            self.one = self.connection.summary_row
        return self

    def fetchone(self) -> tuple[object, ...] | None:
        return self.one

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.many

    def close(self) -> None:
        self.connection.events.append(("cursor-close", None, None))


class FakeConnection:
    def __init__(
        self,
        *,
        state_row: tuple[object, ...] | None = None,
        digest_rows: tuple[tuple[object, ...], ...] = (),
        consumer_rows: tuple[tuple[object, ...], ...] = (),
        rowcounts: dict[str, int] | None = None,
        summary_row: tuple[object, ...] = (0, None, None),
        fail_on: str | None = None,
        ledger: str | None = None,
        versions: tuple[int, ...] = (),
        object_count: int = 0,
        cutover: tuple[object, ...] | None = (True, False, False),
    ) -> None:
        self.state_row = state_row
        self.digest_rows = digest_rows
        self.consumer_rows = consumer_rows
        self.rowcounts = {} if rowcounts is None else rowcounts
        self.summary_row = summary_row
        self.fail_on = fail_on
        self.ledger = ledger
        self.versions = versions
        self.object_count = object_count
        self.cutover = cutover
        self.events: list[tuple[str, object, object]] = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.events.append(("commit", None, None))

    def rollback(self) -> None:
        self.events.append(("rollback", None, None))

    def close(self) -> None:
        self.events.append(("close", None, None))


class Factory:
    def __init__(self, *connections: FakeConnection) -> None:
        self.connections = list(connections)
        self.configs: list[PostgresSyncConfig] = []

    def __call__(self, config: PostgresSyncConfig) -> FakeConnection:
        self.configs.append(config)
        if not self.connections:
            raise RuntimeError("no fake connection")
        return self.connections.pop(0)


def _execute_queries(connection: FakeConnection) -> list[str]:
    return [str(query) for kind, query, _ in connection.events if kind == "execute"]


def test_schema_reconstructor_recreates_only_loader_schemas_and_revalidates_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection()
    verified = False

    def verify(cursor: object) -> None:
        nonlocal verified
        verified = True

    monkeypatch.setattr(module.PostgresGoldSyncRepository, "_assert_schema_contract", verify)

    PostgresGoldSchemaReconstructor(
        _admin_config(), connection_factory=Factory(connection)
    ).recreate()

    queries = _execute_queries(connection)
    assert 'DROP SCHEMA IF EXISTS "macro_loader" CASCADE' in queries
    assert 'DROP SCHEMA IF EXISTS "macro_loader_sync" CASCADE' in queries
    assert all("DROP SCHEMA" not in query or "macro_loader" in query for query in queries)
    assert 'ALTER SCHEMA "macro_loader" OWNER TO "macro_writer"' in queries
    assert 'ALTER SCHEMA "macro_loader_sync" OWNER TO "macro_writer"' in queries
    assert all(
        f'ALTER TABLE "macro_loader"."{table}" OWNER TO "macro_writer"' in queries
        for table in module.POSTGRES_RAW_TABLES
    )
    assert 'GRANT USAGE ON SCHEMA "macro_loader" TO "macro_reader"' in queries
    assert verified
    assert ("commit", None, None) in connection.events


def test_schema_reconstructor_rolls_back_and_sanitizes_failure() -> None:
    connection = FakeConnection(fail_on="DROP SCHEMA")

    with pytest.raises(PostgresGoldRepositoryError) as error:
        PostgresGoldSchemaReconstructor(
            _admin_config(), connection_factory=Factory(connection)
        ).recreate()

    assert "repo-secret" not in str(error.value)
    assert ("rollback", None, None) in connection.events


def test_config_requires_exact_endpoint_role_and_hides_password() -> None:
    config = PostgresSyncConfig.from_mapping(
        {
            "PGHOST": "10.10.1.3",
            "PGPORT": "5432",
            "PGUSER": "macro_reader",
            "PGDATABASE": "macro_loader",
            "PGPASSWORD": "repo-secret",
        }
    )
    assert (config.host, config.port, config.user) == ("10.10.1.3", 5432, "macro_reader")
    assert "repo-secret" not in repr(config)
    with pytest.raises(ValueError, match="host"):
        PostgresSyncConfig("localhost", 5432, POSTGRES_USER, "macro_loader", "x")
    with pytest.raises(ValueError, match="port"):
        PostgresSyncConfig(POSTGRES_HOST, 54321, POSTGRES_USER, "macro_loader", "x")
    with pytest.raises(ValueError, match="user"):
        PostgresSyncConfig(POSTGRES_HOST, POSTGRES_PORT, "postgres", "macro_loader", "x")
    with pytest.raises(ValueError, match="database"):
        PostgresSyncConfig(POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, "", "x")
    with pytest.raises(ValueError, match="password"):
        PostgresSyncConfig(POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, "macro_loader", "")
    with pytest.raises(ValueError, match="PGPORT"):
        PostgresSyncConfig.from_mapping({"PGPORT": "invalid"})


def test_reader_config_uses_only_dedicated_read_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key, value in {
        "PGHOST": POSTGRES_HOST,
        "PGPORT": str(POSTGRES_PORT),
        "PGDATABASE": "macro_loader",
        "PGUSER": "macro_writer",
        "PGPASSWORD": "writer-secret",
        "PGREADUSER": POSTGRES_USER,
        "PGREADPASSWORD": "reader-secret",
    }.items():
        monkeypatch.setenv(key, value)

    config = PostgresSyncConfig.reader_from_env()

    assert config.user == POSTGRES_USER
    assert config.password == "reader-secret"


def test_admin_config_uses_distinct_namespace_role_and_redacted_password() -> None:
    config = PostgresAdminConfig.from_mapping(
        {
            "MARKET_MACRO_POSTGRES_ADMIN_HOST": "10.10.1.3",
            "MARKET_MACRO_POSTGRES_ADMIN_PORT": "5432",
            "MARKET_MACRO_POSTGRES_ADMIN_USER": "macro-loader-admin",
            "MARKET_MACRO_POSTGRES_ADMIN_DATABASE": "macro_loader",
            "MARKET_MACRO_POSTGRES_ADMIN_PASSWORD": "admin-secret",
        }
    )
    assert config.user == "macro-loader-admin"
    assert "admin-secret" not in repr(config)
    with pytest.raises(ValueError, match="host"):
        PostgresAdminConfig("localhost", POSTGRES_PORT, "macro-loader-admin", "macro_loader", "x")
    with pytest.raises(ValueError, match="port"):
        PostgresAdminConfig(POSTGRES_HOST, 54321, "macro-loader-admin", "macro_loader", "x")
    with pytest.raises(ValueError, match="user"):
        PostgresAdminConfig(POSTGRES_HOST, POSTGRES_PORT, "", "macro_loader", "x")
    with pytest.raises(ValueError, match="database"):
        PostgresAdminConfig(POSTGRES_HOST, POSTGRES_PORT, "macro-loader-admin", "", "x")
    with pytest.raises(ValueError, match="password"):
        PostgresAdminConfig(POSTGRES_HOST, POSTGRES_PORT, "macro-loader-admin", "macro_loader", "")
    with pytest.raises(ValueError, match="differ from runtime"):
        PostgresAdminConfig(POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, "macro_loader", "x")
    with pytest.raises(ValueError, match="password must differ"):
        PostgresAdminConfig.from_mapping(
            {
                "MARKET_MACRO_POSTGRES_ADMIN_HOST": "10.10.1.3",
                "MARKET_MACRO_POSTGRES_ADMIN_PORT": "5432",
                "MARKET_MACRO_POSTGRES_ADMIN_USER": "macro-loader-admin",
                "MARKET_MACRO_POSTGRES_ADMIN_DATABASE": "macro_loader",
                "MARKET_MACRO_POSTGRES_ADMIN_PASSWORD": "shared-secret",
                "PGPASSWORD": "shared-secret",
            }
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("connect_timeout_seconds", 0),
        ("lock_timeout_ms", 0),
        ("statement_timeout_ms", -1),
        ("idle_in_transaction_timeout_ms", 0),
    ],
)
def test_timeout_policy_rejects_non_positive_bounds(field: str, value: int) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        PostgresTimeoutPolicy(**{field: value})


def test_default_connection_passes_connect_timeout_and_application_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def connect(**kwargs: object) -> FakeConnection:
        captured.update(kwargs)
        return FakeConnection()

    monkeypatch.setattr(module.psycopg, "connect", connect)
    policy = PostgresTimeoutPolicy(connect_timeout_seconds=9)
    module._default_connection(
        PostgresSyncConfig(
            POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, "macro_loader", "secret", policy
        )
    )
    assert captured["connect_timeout"] == 9
    assert captured["application_name"] == "macro-loader"


def test_fresh_migration_bootstraps_raw_schema_and_records_current_version() -> None:
    connection = FakeConnection()
    PostgresGoldSchemaMigrator(_admin_config(), connection_factory=Factory(connection)).migrate()

    queries = _execute_queries(connection)
    creates = [
        query for query in queries if query.startswith('CREATE TABLE "macro_loader"."macro_raw_')
    ]
    assert len(creates) == len(module.POSTGRES_RAW_TABLES) == 25
    for table in module.POSTGRES_RAW_TABLES:
        ddl = next(query for query in creates if f'"{table}"' in query)
        assert "TIMESTAMPTZ(6) NOT NULL PRIMARY KEY" in ddl
        assert "GENERATED ALWAYS AS" in ddl
    assert any('"macro_loader_sync"."gold_sync_state"' in query for query in queries)
    assert any('"macro_loader_sync"."gold_row_hashes"' in query for query in queries)
    assert not any(
        "CREATE MATERIALIZED VIEW" in query or "refresh" in query.lower() for query in queries
    )
    assert any(
        kind == "execute"
        and "INSERT INTO" in str(query)
        and '"schema_migrations"' in str(query)
        and params == (39,)
        for kind, query, params in connection.events
    )
    assert ("commit", None, None) in connection.events
    assert ("rollback", None, None) not in connection.events


def test_current_migration_is_idempotent() -> None:
    connection = FakeConnection(ledger="macro_loader_sync.schema_migrations", versions=(39,))
    PostgresGoldSchemaMigrator(_admin_config(), connection_factory=Factory(connection)).migrate()
    queries = _execute_queries(connection)
    assert not any(
        query.startswith(("CREATE", "DROP", "ALTER", "DELETE", "UPDATE", "TRUNCATE", "INSERT"))
        for query in queries
    )
    assert module._OWNED_TABLES_SQL in queries
    assert module._CURRENT_CUTOVER_SQL in queries
    assert ("commit", None, None) in connection.events


@pytest.mark.parametrize(
    ("versions", "object_count"),
    [
        ((), 1),
        ((38,), 0),
        (tuple(range(1, 39)), 0),
        ((2, 39), 0),
        (tuple(range(1, 40)), 0),
        ((40,), 0),
        ((39, 40), 0),
    ],
)
def test_migration_rejects_unversioned_objects_and_incompatible_ledgers(
    versions: tuple[int, ...], object_count: int
) -> None:
    connection = FakeConnection(
        ledger="macro_loader_sync.schema_migrations" if versions else None,
        versions=versions,
        object_count=object_count,
    )
    with pytest.raises(PostgresGoldRepositoryError, match="schema migration"):
        PostgresGoldSchemaMigrator(
            _admin_config(), connection_factory=Factory(connection)
        ).migrate()
    assert not any(
        query.startswith(("CREATE", "DROP", "ALTER", "DELETE", "UPDATE", "TRUNCATE", "INSERT"))
        for query in _execute_queries(connection)
    )
    assert ("rollback", None, None) in connection.events
    assert ("commit", None, None) not in connection.events


def test_migration_rejects_empty_existing_ledger_without_mutation() -> None:
    connection = FakeConnection(ledger="macro_loader_sync.schema_migrations")
    with pytest.raises(PostgresGoldRepositoryError, match="schema migration"):
        PostgresGoldSchemaMigrator(
            _admin_config(), connection_factory=Factory(connection)
        ).migrate()
    assert not any(
        query.startswith(("CREATE", "DROP", "ALTER", "DELETE", "UPDATE", "TRUNCATE", "INSERT"))
        for query in _execute_queries(connection)
    )
    assert ("rollback", None, None) in connection.events
    assert ("commit", None, None) not in connection.events


def test_current_migration_rejects_raw_schema_drift_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection(ledger="macro_loader_sync.schema_migrations", versions=(39,))

    def reject_schema(cursor: object) -> None:
        raise ValueError("raw schema drift")

    monkeypatch.setattr(module.PostgresGoldSyncRepository, "_assert_schema_contract", reject_schema)
    with pytest.raises(PostgresGoldRepositoryError, match="schema migration"):
        PostgresGoldSchemaMigrator(
            _admin_config(), connection_factory=Factory(connection)
        ).migrate()
    assert not any(
        query.startswith(("CREATE", "DROP", "ALTER", "DELETE", "UPDATE", "TRUNCATE", "INSERT"))
        for query in _execute_queries(connection)
    )
    assert ("rollback", None, None) in connection.events
    assert ("commit", None, None) not in connection.events


def test_fresh_migration_failure_rolls_back_without_recording_version() -> None:
    connection = FakeConnection(fail_on='CREATE TABLE "macro_loader"."macro_raw_')
    with pytest.raises(PostgresGoldRepositoryError, match="schema migration") as error:
        PostgresGoldSchemaMigrator(
            _admin_config(), connection_factory=Factory(connection)
        ).migrate()
    assert "repo-secret" not in str(error.value)
    assert not any(params == (39,) for kind, _, params in connection.events if kind == "execute")
    assert ("rollback", None, None) in connection.events
    assert ("commit", None, None) not in connection.events


def test_admin_migration_timeout_is_bounded_and_longer_than_runtime_sync() -> None:
    admin = module.PostgresAdminConfig("10.10.1.3", 5432, "postgres", "macro_loader", "secret")
    runtime = module.PostgresTimeoutPolicy()

    assert admin.timeout_policy.statement_timeout_ms == 900_000
    assert admin.timeout_policy.statement_timeout_ms > runtime.statement_timeout_ms == 300_000


def test_raw_schema_has_one_table_per_registered_series() -> None:
    assert len(module.POSTGRES_RAW_TABLES) == 25
    raw_specs = tuple(
        spec
        for spec in module._SCHEMA_SPECIFICATION
        if spec.schema == "macro_loader" and spec.name.startswith("macro_raw_")
    )
    assert tuple(spec.name for spec in raw_specs) == tuple(module.POSTGRES_RAW_TABLES)
    for spec in raw_specs:
        assert spec.primary_key == ("timestamp_m1",)
        assert tuple(column.name for column in spec.columns[:2]) == (
            "timestamp_m1",
            "available_at_utc",
        )
        assert spec.columns[0].data_type == "timestamp with time zone"
        assert spec.columns[0].precision == 6
        assert not spec.columns[0].nullable


def test_feature_row_writer_routes_scalar_and_ohlc_values_to_their_own_tables() -> None:
    class RecordingCursor:
        def __init__(self) -> None:
            self.calls: list[tuple[str, object]] = []

        def execute(self, query: str, params: object = None) -> None:
            self.calls.append((query, params))

    cursor = RecordingCursor()
    row = _row(1, 2.5)
    module._apply_feature_row(cursor, row)
    inserts = [(query, params) for query, params in cursor.calls if query.startswith("INSERT INTO")]

    assert len(inserts) == len(module.POSTGRES_RAW_TABLES)
    vix_insert = next(item for item in inserts if '"macro_raw_vix"' in item[0])
    assert '"open", "high", "low", "close"' in vix_insert[0]
    assert vix_insert[1] == (_ts(1), 2.5, 2.5, 2.5, 2.5)
    scalar_insert = next(item for item in inserts if '"macro_raw_us_3m"' in item[0])
    assert '"indexvalue"' in scalar_insert[0]
    assert scalar_insert[1] == (_ts(1), 2.5)


def test_feature_row_writer_rejects_divergent_ohlc_close_and_level() -> None:
    class RecordingCursor:
        def execute(self, query: str, params: object = None) -> None:
            raise AssertionError("invalid rows must be rejected before database writes")

    values = [None] * (len(POSTGRES_RAW_COLUMNS) - 1)
    positions = {name: index - 1 for index, name in enumerate(POSTGRES_RAW_COLUMNS)}
    values[positions["vix_level"]] = 10.0
    values[positions["vix_close"]] = 9.0
    with pytest.raises(ValueError, match="must equal vix_close"):
        module._apply_feature_row(RecordingCursor(), GoldRowPayload(_ts(1), tuple(values)))


def test_raw_ohlc_schema_preserves_available_at_and_field_order() -> None:
    raw_spec = next(
        spec
        for spec in module._SCHEMA_SPECIFICATION
        if spec.schema == "macro_loader" and spec.name == "macro_raw_vix"
    )
    names = tuple(column.name for column in raw_spec.columns)
    assert names[:2] == ("timestamp_m1", "available_at_utc")
    assert tuple(name for name in names if name in module.OHLC_FIELDS) == module.OHLC_FIELDS
    for column in raw_spec.columns[2:]:
        assert column.data_type == "double precision"
        assert column.nullable


@pytest.mark.parametrize(
    ("metadata", "error_message"),
    [
        (None, "not a generated column"),
        (("NEVER", "timestamp_m1"), "not a generated column"),
        (("ALWAYS", "timestamp_m1 + 1"), "generation expression differs"),
    ],
)
def test_generated_availability_contract_fails_closed(
    metadata: tuple[str, str] | None, error_message: str
) -> None:
    class MetadataCursor:
        def execute(self, query: str, params: object = None) -> None:
            assert query == module._GENERATED_AVAILABILITY_SQL
            assert params is not None and params[0] == "macro_loader"
            assert params[1] in module.POSTGRES_RAW_TABLES

        def fetchone(self) -> tuple[str, str] | None:
            return metadata

    with pytest.raises(ValueError, match=error_message):
        module._assert_generated_availability(MetadataCursor())


def test_generated_availability_accepts_postgres_at_time_zone_deparser() -> None:
    expression = (
        "((timestamp_m1 AT TIME ZONE 'UTC')::date + CASE "
        "EXTRACT(ISODOW FROM timestamp_m1 AT TIME ZONE 'UTC')::integer "
        "WHEN 5 THEN 3 WHEN 6 THEN 2 WHEN 7 THEN 1 ELSE 1 END)::timestamp "
        "AT TIME ZONE 'UTC'"
    )

    class MetadataCursor:
        def execute(self, query: str, params: object = None) -> None:
            assert query == module._GENERATED_AVAILABILITY_SQL
            assert params is not None and params[0] == "macro_loader"
            assert params[1] in module.POSTGRES_RAW_TABLES

        def fetchone(self) -> tuple[str, str]:
            return ("ALWAYS", expression)

    module._assert_generated_availability(MetadataCursor())


def test_gold_sync_sql_reads_registered_raw_series() -> None:
    for table in module.POSTGRES_RAW_TABLES:
        assert f'"macro_loader"."{table}"' in module._CONSUMER_ROWS_SQL
    assert '"vix_level" IS NOT NULL' in module._CONSUMER_ROWS_SQL
    assert '"vix_level" IS NOT NULL' in module._TARGET_SUMMARY_SQL


def test_runtime_schema_preflight_is_read_only_and_contains_no_ddl(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection = FakeConnection()
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))

    with caplog.at_level(logging.DEBUG, logger="ingestion.postgres_gold_repository"):
        repository.preflight_schema()

    queries = _execute_queries(connection)
    assert "SET TRANSACTION READ ONLY" in queries
    prohibited = ("CREATE", "ALTER", "DROP", "TRUNCATE", "GRANT")
    assert not any(query.startswith(prohibited) for query in queries)
    assert ("rollback", None, None) in connection.events
    assert ("commit", None, None) not in connection.events
    assert "postgres schema preflight started" in caplog.text
    assert "postgres schema preflight passed" in caplog.text
    assert "repo-secret" not in caplog.text


def test_read_state_round_trips_exact_sync_metadata() -> None:
    state = _state()
    connection = FakeConnection(
        state_row=(
            state.dataset_id,
            state.source_build_id,
            state.data_sha256,
            state.schema_version,
            state.feature_version,
            state.row_count,
            state.min_timestamp,
            state.max_timestamp,
            state.synced_at_utc,
        )
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    assert repository.read_state(POSTGRES_DATASET_ID) == state

    empty = FakeConnection(state_row=None)
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(empty))
    assert repository.read_state(POSTGRES_DATASET_ID) is None


@pytest.mark.parametrize(
    "invalid_timestamp",
    [
        datetime(2026, 8, 1),
        datetime(2026, 8, 1, tzinfo=timezone(timedelta(hours=1))),
    ],
)
def test_read_state_rejects_invalid_database_timestamp(invalid_timestamp: datetime) -> None:
    state = _state()
    connection = FakeConnection(
        state_row=(
            state.dataset_id,
            state.source_build_id,
            state.data_sha256,
            state.schema_version,
            state.feature_version,
            state.row_count,
            invalid_timestamp,
            state.max_timestamp,
            state.synced_at_utc,
        )
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))

    with pytest.raises(PostgresGoldRepositoryError, match="sync-state read failed"):
        repository.read_state(POSTGRES_DATASET_ID)


def test_read_digests_fetches_only_timestamp_and_hash_in_order() -> None:
    connection = FakeConnection(digest_rows=((_ts(1), "a" * 64), (_ts(2), "b" * 64)))
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    assert repository.read_digests(POSTGRES_DATASET_ID) == (
        GoldRowDigest(_ts(1), "a" * 64),
        GoldRowDigest(_ts(2), "b" * 64),
    )
    digest_query = next(
        query for query in _execute_queries(connection) if query.startswith("SELECT timestamp")
    )
    assert "row_sha256" in digest_query
    for feature in POSTGRES_RAW_COLUMNS[1:]:
        assert feature not in digest_query


def test_read_digests_rejects_invalid_database_timestamp() -> None:
    connection = FakeConnection(digest_rows=((datetime(2026, 8, 1), "a" * 64),))
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))

    with pytest.raises(PostgresGoldRepositoryError, match="digest read failed"):
        repository.read_digests(POSTGRES_DATASET_ID)


def test_read_consumer_digests_hashes_complete_rows_in_timestamp_order() -> None:
    first = _row(1, 1.0)
    second = _row(2, 2.0)
    connection = FakeConnection(
        consumer_rows=(
            (first.timestamp_m1, *first.values),
            (second.timestamp_m1, *second.values),
        )
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))

    assert repository.read_consumer_digests(POSTGRES_DATASET_ID) == (
        GoldRowDigest(first.timestamp_m1, module.gold_row_sha256(first)),
        GoldRowDigest(second.timestamp_m1, module.gold_row_sha256(second)),
    )
    consumer_query = next(
        query for query in _execute_queries(connection) if query.startswith('SELECT "timestamp_m1"')
    )
    assert all(f'"{column}"' in consumer_query for column in POSTGRES_RAW_COLUMNS)
    assert '"fed_next_expected_move_bp"' not in consumer_query


def test_summary_returns_count_and_utc_bounds() -> None:
    connection = FakeConnection(summary_row=(2, _ts(1), _ts(2)))
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    assert repository.summary(POSTGRES_DATASET_ID) == GoldTargetSummary(2, _ts(1), _ts(2))


def test_summary_rejects_non_utc_database_timestamp() -> None:
    connection = FakeConnection(
        summary_row=(2, _ts(1), datetime(2026, 8, 2, tzinfo=timezone(timedelta(hours=2))))
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))

    with pytest.raises(PostgresGoldRepositoryError, match="summary read failed"):
        repository.summary(POSTGRES_DATASET_ID)


def test_apply_delta_is_locked_exact_and_state_is_last_before_commit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    insert = _row(2, 2.0)
    update = _row(1, 10.0)
    delete = _ts(3)
    digests = (
        GoldRowDigest(update.timestamp_m1, module.gold_row_sha256(update)),
        GoldRowDigest(insert.timestamp_m1, module.gold_row_sha256(insert)),
    )
    plan = GoldDeltaPlan((insert,), (update,), (delete,), (), digests)
    state = _state()
    connection = FakeConnection(
        digest_rows=tuple((digest.timestamp_m1, digest.row_sha256) for digest in digests),
        consumer_rows=(
            (update.timestamp_m1, *update.values),
            (insert.timestamp_m1, *insert.values),
        ),
        summary_row=(2, _ts(1), _ts(2)),
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    with caplog.at_level(logging.DEBUG, logger="ingestion.postgres_gold_repository"):
        repository.apply_delta(POSTGRES_DATASET_ID, plan, state)

    queries = _execute_queries(connection)
    lock_index = next(i for i, query in enumerate(queries) if "pg_advisory_xact_lock" in query)
    insert_index = next(
        i
        for i, query in enumerate(queries)
        if query.startswith('INSERT INTO "macro_loader"."macro_raw_')
    )
    delete_index = next(
        i
        for i, query in enumerate(queries)
        if query.startswith('DELETE FROM "macro_loader"."macro_raw_')
    )
    summary_index = next(i for i, query in enumerate(queries) if query.startswith("SELECT COUNT"))
    state_index = next(
        i
        for i, query in enumerate(queries)
        if 'INSERT INTO "macro_loader_sync"."gold_sync_state"' in query
    )
    assert lock_index < insert_index < delete_index < summary_index < state_index
    assert sum(query.startswith('INSERT INTO "macro_loader"."macro_raw_') for query in queries) > 0
    assert sum(query.startswith('DELETE FROM "macro_loader"."macro_raw_') for query in queries) > 0
    assert not any("refresh" in query.lower() for query in queries)
    assert not any(query.startswith("TRUNCATE TABLE") for query in queries)
    assert ("commit", None, None) in connection.events
    assert ("rollback", None, None) not in connection.events
    assert (
        "postgres delta transaction started dataset_id=macro_features_daily inserted=1 "
        "updated=1 deleted=1" in caplog.text
    )
    assert "postgres delta transaction committed" in caplog.text
    assert "repo-secret" not in caplog.text
    assert "10.0" not in caplog.text
    assert module.gold_row_sha256(insert) not in caplog.text


def test_locked_transaction_uses_deterministic_namespaced_key_before_reads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection = FakeConnection()
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    expected_key = module._advisory_lock_key(POSTGRES_DATASET_ID)

    def operation(transaction: GoldSyncTransaction) -> None:
        transaction.read_state(POSTGRES_DATASET_ID)

    with caplog.at_level(logging.DEBUG, logger="ingestion.postgres_gold_repository"):
        repository.run_locked(operation)

    queries = _execute_queries(connection)
    lock_index = next(i for i, query in enumerate(queries) if "pg_advisory_xact_lock" in query)
    state_index = next(
        i for i, query in enumerate(queries) if query.startswith("SELECT dataset_id")
    )
    lock_event = next(
        event
        for event in connection.events
        if event[0] == "execute" and "pg_advisory_xact_lock" in str(event[1])
    )
    assert lock_index < state_index
    assert lock_event[2] == (expected_key,)
    assert expected_key == module._advisory_lock_key(POSTGRES_DATASET_ID)
    assert "macro-loader" in module.POSTGRES_ADVISORY_LOCK_NAMESPACE
    assert "postgres advisory lock acquired dataset_id=macro_features_daily" in caplog.text
    assert "postgres locked transaction committed" in caplog.text
    assert "repo-secret" not in caplog.text


def test_first_bootstrap_can_insert_complete_source_without_full_reload_sql() -> None:
    rows = (_row(1, 1.0), _row(2, 2.0))
    digests = (
        GoldRowDigest(rows[0].timestamp_m1, module.gold_row_sha256(rows[0])),
        GoldRowDigest(rows[1].timestamp_m1, module.gold_row_sha256(rows[1])),
    )
    plan = GoldDeltaPlan(rows, (), (), (), digests)
    connection = FakeConnection(
        digest_rows=tuple((digest.timestamp_m1, digest.row_sha256) for digest in digests),
        consumer_rows=tuple((row.timestamp_m1, *row.values) for row in rows),
        summary_row=(2, _ts(1), _ts(2)),
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    repository.apply_delta(POSTGRES_DATASET_ID, plan, _state())
    queries = _execute_queries(connection)
    assert sum(query.startswith('INSERT INTO "macro_loader"."macro_raw_') for query in queries) == (
        2 * len(module.POSTGRES_RAW_TABLES)
    )
    assert all(
        not query.startswith("TRUNCATE TABLE") and "DROP TABLE" not in query for query in queries
    )


def test_transaction_failure_rolls_back_and_error_is_sanitized(
    caplog: pytest.LogCaptureFixture,
) -> None:
    row = _row(1, 1.0)
    plan = GoldDeltaPlan(
        (),
        (row,),
        (),
        (),
        (GoldRowDigest(_ts(1), "a" * 64),),
    )
    connection = FakeConnection(
        summary_row=(1, _ts(1), _ts(1)), fail_on='INSERT INTO "macro_loader"."macro_raw_vix"'
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    with (
        caplog.at_level(logging.DEBUG, logger="ingestion.postgres_gold_repository"),
        pytest.raises(PostgresGoldRepositoryError) as exc_info,
    ):
        repository.apply_delta(
            POSTGRES_DATASET_ID,
            plan,
            _state(count=1, minimum=_ts(1), maximum=_ts(1)),
        )
    assert "repo-secret" not in str(exc_info.value)
    assert "repo-secret" not in caplog.text
    assert "database failure" not in caplog.text
    assert ("rollback", None, None) in connection.events
    assert ("commit", None, None) not in connection.events


def test_locked_transaction_logs_commit_and_rolls_back_without_error_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection = FakeConnection()
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))

    def fail_operation(transaction: GoldSyncTransaction) -> None:
        del transaction
        raise RuntimeError("dsn=postgresql://user:secret@db/password")

    with (
        caplog.at_level(logging.DEBUG, logger="ingestion.postgres_gold_repository"),
        pytest.raises(PostgresGoldRepositoryError),
    ):
        repository.run_locked(fail_operation)

    assert "postgres locked transaction started" in caplog.text
    assert "postgres locked transaction rolled back" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert "postgresql://" not in caplog.text
    assert "secret" not in caplog.text
    assert "password" not in caplog.text
    assert ("rollback", None, None) in connection.events
    assert ("commit", None, None) not in connection.events


def test_missing_planned_update_rolls_back_before_state_write() -> None:
    row = _row(1, 1.0)
    plan = GoldDeltaPlan(
        (),
        (row,),
        (),
        (),
        (GoldRowDigest(row.timestamp_m1, module.gold_row_sha256(row)),),
    )
    connection = FakeConnection(
        rowcounts={module._UPDATE_ROW_SQL: 0},
        summary_row=(1, _ts(1), _ts(1)),
    )
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))

    with pytest.raises(PostgresGoldRepositoryError):
        repository.apply_delta(
            POSTGRES_DATASET_ID,
            plan,
            _state(count=1, minimum=_ts(1), maximum=_ts(1)),
        )

    queries = _execute_queries(connection)
    assert not any(
        'INSERT INTO "macro_loader_sync"."gold_sync_state"' in query for query in queries
    )
    assert ("rollback", None, None) in connection.events


def test_lock_timeout_is_typed_sanitized_and_rolls_back() -> None:
    class LockTimeoutError(RuntimeError):
        sqlstate = "55P03"

    class LockTimeoutCursor(FakeCursor):
        def execute(self, query: str, params: object = None) -> object:
            if "pg_advisory_xact_lock" in query:
                raise LockTimeoutError("postgresql://secret@host")
            return super().execute(query, params)

    class LockTimeoutConnection(FakeConnection):
        def cursor(self) -> LockTimeoutCursor:
            return LockTimeoutCursor(self)

    connection = LockTimeoutConnection(summary_row=(0, None, None))
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    with pytest.raises(PostgresLockContentionError) as exc_info:
        repository.apply_delta(
            POSTGRES_DATASET_ID, GoldDeltaPlan((), (), (), (), ()), _state(count=0)
        )
    assert "secret" not in str(exc_info.value)
    assert ("rollback", None, None) in connection.events


def test_statement_timeout_is_typed_and_sanitized() -> None:
    class StatementTimeoutError(RuntimeError):
        sqlstate = "57014"

    class StatementTimeoutCursor(FakeCursor):
        def execute(self, query: str, params: object = None) -> object:
            if query.startswith("SELECT COUNT"):
                raise StatementTimeoutError("postgresql://secret@host")
            return super().execute(query, params)

    class StatementTimeoutConnection(FakeConnection):
        def cursor(self) -> StatementTimeoutCursor:
            return StatementTimeoutCursor(self)

    connection = StatementTimeoutConnection()
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    with pytest.raises(module.PostgresOperationTimeoutError) as exc_info:
        repository.summary(POSTGRES_DATASET_ID)
    assert "secret" not in str(exc_info.value)


def test_post_write_verification_failure_rolls_back_before_state_write() -> None:
    connection = FakeConnection(summary_row=(99, _ts(1), _ts(2)))
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    with pytest.raises(PostgresGoldRepositoryError):
        repository.apply_delta(POSTGRES_DATASET_ID, GoldDeltaPlan((), (), (), (), ()), _state())
    queries = _execute_queries(connection)
    assert not any(
        'INSERT INTO "macro_loader_sync"."gold_sync_state"' in query for query in queries
    )
    assert ("rollback", None, None) in connection.events


def test_connection_failure_does_not_echo_password() -> None:
    def broken_factory(config: PostgresSyncConfig) -> FakeConnection:
        raise RuntimeError(f"cannot connect with {config.password}")

    repository = PostgresGoldSyncRepository(_config(), connection_factory=broken_factory)
    with pytest.raises(PostgresGoldRepositoryError) as exc_info:
        repository.preflight_schema()
    assert "repo-secret" not in str(exc_info.value)


def test_unsupported_dataset_and_missing_digest_fail_before_mutation() -> None:
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory())
    with pytest.raises(ValueError, match="unsupported"):
        repository.read_state("silver")
    row = _row(1, 1.0)
    with pytest.raises(ValueError, match="missing"):
        repository.apply_delta(
            POSTGRES_DATASET_ID,
            GoldDeltaPlan((row,), (), (), (), ()),
            _state(count=1, minimum=_ts(1), maximum=_ts(1)),
        )


def test_cutover_guard_checks_all_views_and_functions_in_loader_schema() -> None:
    connection = FakeConnection()
    module._assert_current_cutover(connection.cursor())

    query = module._CURRENT_CUTOVER_SQL.lower()
    assert "pg_class" in query
    assert "relkind" in query
    assert "'v'" in query and "'m'" in query
    assert "pg_proc" in query
    assert not re.search(r"\b(?:relname|proname)\b", query)
    assert connection.events[-1] == (
        "execute",
        module._CURRENT_CUTOVER_SQL,
        (39, "macro_loader", "macro_loader_sync", "macro_loader", "macro_loader_sync"),
    )


@pytest.mark.parametrize(
    "cutover",
    [
        pytest.param((False, False, False), id="wrong-version"),
        pytest.param((True, True, False), id="view-or-materialized-view"),
        pytest.param((True, False, True), id="function"),
        pytest.param(None, id="missing-result"),
    ],
)
@pytest.mark.parametrize("path", ["preflight", "locked", "delta"])
def test_runtime_cutover_guard_fails_closed_before_mutation(
    cutover: tuple[object, ...] | None, path: str
) -> None:
    connection = FakeConnection(cutover=cutover)
    repository = PostgresGoldSyncRepository(_config(), connection_factory=Factory(connection))
    invoked = False

    def operation(transaction: GoldSyncTransaction) -> None:
        nonlocal invoked
        invoked = True

    with pytest.raises(PostgresGoldRepositoryError):
        if path == "preflight":
            repository.preflight_schema()
        elif path == "locked":
            repository.run_locked(operation)
        else:
            repository.apply_delta(
                POSTGRES_DATASET_ID, GoldDeltaPlan((), (), (), (), ()), _state(count=0)
            )
    queries = _execute_queries(connection)
    assert not invoked
    assert not any(query.startswith(("INSERT", "UPDATE", "DELETE")) for query in queries)
    assert ("rollback", None, None) in connection.events
    if path != "preflight":
        assert queries.index(module._CURRENT_CUTOVER_SQL) > next(
            i for i, query in enumerate(queries) if "pg_advisory_xact_lock" in query
        )


def test_migration_checks_cutover_after_raw_validation_and_rolls_back_if_incomplete() -> None:
    connection = FakeConnection(
        ledger="macro_loader_sync.schema_migrations", versions=(39,), cutover=(True, False, True)
    )
    with pytest.raises(PostgresGoldRepositoryError, match="schema migration"):
        PostgresGoldSchemaMigrator(
            _admin_config(), connection_factory=Factory(connection)
        ).migrate()
    queries = _execute_queries(connection)
    assert queries.index(module._CURRENT_CUTOVER_SQL) > queries.index(module._OWNED_TABLES_SQL)
    assert ("rollback", None, None) in connection.events
