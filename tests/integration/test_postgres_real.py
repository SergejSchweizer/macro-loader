"""Raw-only integration coverage against an explicitly disposable PostgreSQL instance."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from threading import Event, Thread

import polars as pl
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import ingestion.postgres_gold_repository as postgres_module
from application.gold_catalog import GoldBuildStatus, GoldCatalogRecord
from application.gold_frame import GOLD_COLUMNS, GOLD_FEATURE_VERSION, GOLD_SCHEMA_VERSION
from application.postgres_conformance import PostgresConformanceReport
from application.postgres_conformance_service import GoldPostgresConformanceVerifier
from application.postgres_sync import (
    POSTGRES_CONSUMER_SCHEMA,
    POSTGRES_DATASET_ID,
    POSTGRES_RAW_COLUMNS,
    POSTGRES_RAW_TABLES,
    GoldDeltaPlan,
    GoldRowDigest,
    GoldRowPayload,
    GoldSyncState,
    GoldSyncTransaction,
)
from application.postgres_sync_service import GoldPostgresDeltaSync
from application.registry import OHLC_FIELDS, OHLC_SERIES
from ingestion.postgres_conformance_verifier import PostgresLiveDatabaseConformanceInspector
from ingestion.postgres_gold_repository import (
    PostgresAdminConfig,
    PostgresGoldSchemaMigrator,
    PostgresGoldSyncRepository,
    PostgresLockContentionError,
    PostgresSyncConfig,
    PostgresTimeoutPolicy,
)
from scripts.provision_postgres_role import provision_sql

pytestmark = pytest.mark.xdist_group("postgres-real")

_ROLLBACK_STATE_SQL = """
INSERT INTO macro_loader_sync.gold_sync_state (
    dataset_id, source_build_id, data_sha256, schema_version, feature_version,
    row_count, min_timestamp, max_timestamp, synced_at_utc
) VALUES ('rollback', 'build', %s, 2, 1, 0, NULL, NULL, %s)
"""


@pytest.fixture
def postgres_dsn() -> str:
    dsn = os.environ.get("POSTGRES_TEST_DSN")
    if dsn is None:
        pytest.skip("POSTGRES_TEST_DSN is required for disposable PostgreSQL integration coverage")
    target = conninfo_to_dict(dsn)
    if (
        target.get("dbname") != "macro_loader_test"
        or target.get("user") != "macro_loader_test"
        or target.get("host") not in {"localhost", "127.0.0.1", "::1"}
        or target.get("hostaddr", os.environ.get("PGHOSTADDR", "")) not in {"", "127.0.0.1", "::1"}
        or "service" in target
        or os.environ.get("PGSERVICE")
        or not target.get("port", "").isdecimal()
        or int(target["port"]) == 5432
    ):
        pytest.fail(
            "real-PostgreSQL integration tests require the disposable local "
            "macro_loader_test database and macro_loader_test role"
        )
    return dsn


def _postgres_target(dsn: str) -> tuple[str, int, str]:
    """Resolve the disposable test target so local and CI ports both work."""
    settings = conninfo_to_dict(dsn)
    return (
        settings.get("host", "localhost"),
        int(settings.get("port", "5432")),
        settings.get("dbname", "macro_loader_test"),
    )


def _runtime_dsn(dsn: str, user: str, password: str) -> str:
    return make_conninfo(dsn, user=user, password=password)


@pytest.fixture
def repository(postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> PostgresGoldSyncRepository:
    host, port, database = _postgres_target(postgres_dsn)
    with psycopg.connect(postgres_dsn, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS macro_loader_retired CASCADE")
        connection.execute("DROP SCHEMA IF EXISTS macro_loader_sync CASCADE")
        connection.execute("DROP SCHEMA IF EXISTS macro_loader CASCADE")
        connection.execute(
            "DO $$ BEGIN "
            "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'macro_reader') "
            'THEN CREATE ROLE "macro_reader" LOGIN NOSUPERUSER NOCREATEDB '
            "NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF; "
            "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'macro_writer') "
            'THEN CREATE ROLE "macro_writer" LOGIN NOSUPERUSER NOCREATEDB '
            "NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF; END $$"
        )
        connection.execute("CREATE SCHEMA macro_loader")
        connection.execute("CREATE SCHEMA macro_loader_sync")
        connection.execute("ALTER ROLE \"macro_reader\" PASSWORD 'runtime-secret'")
        connection.execute("ALTER ROLE \"macro_writer\" PASSWORD 'runtime-secret'")
    monkeypatch.setattr(postgres_module, "POSTGRES_HOST", host)
    monkeypatch.setattr(postgres_module, "POSTGRES_PORT", port)
    monkeypatch.setattr(postgres_module, "POSTGRES_USER", "macro_reader")
    monkeypatch.setattr(postgres_module, "POSTGRES_SYNC_USER", "macro_writer")
    return PostgresGoldSyncRepository(
        PostgresSyncConfig(host, port, "macro_writer", database, "runtime-secret")
    )


@pytest.fixture
def migrator(postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> PostgresGoldSchemaMigrator:
    host, port, database = _postgres_target(postgres_dsn)
    monkeypatch.setattr(postgres_module, "POSTGRES_HOST", host)
    monkeypatch.setattr(postgres_module, "POSTGRES_PORT", port)
    return PostgresGoldSchemaMigrator(
        PostgresAdminConfig(host, port, "macro_loader_admin", database, "admin"),
        connection_factory=lambda _config: psycopg.connect(postgres_dsn),
    )


def _timestamp(day: int) -> datetime:
    return datetime(2026, 8, day, 12, 34, 56, 123456, tzinfo=UTC)


def _state(timestamp: datetime) -> GoldSyncState:
    return GoldSyncState(
        dataset_id=POSTGRES_DATASET_ID,
        source_build_id="20260828T000000Z",
        data_sha256="a" * 64,
        schema_version=GOLD_SCHEMA_VERSION,
        feature_version=GOLD_FEATURE_VERSION,
        row_count=1,
        min_timestamp=timestamp,
        max_timestamp=timestamp,
        synced_at_utc=_timestamp(28),
    )


def _gold_frame(timestamp: datetime) -> pl.DataFrame:
    data: dict[str, list[object]] = {"timestamp_m1": [timestamp]}
    for column in GOLD_COLUMNS[1:]:
        data[column] = [1.0]
    return pl.DataFrame(data).with_columns(
        pl.col("timestamp_m1").cast(pl.Datetime("us", "UTC")),
        *(pl.col(column).cast(pl.Float64) for column in GOLD_COLUMNS[1:]),
    )


def _record(timestamp: datetime) -> GoldCatalogRecord:
    return GoldCatalogRecord(
        dataset_id=POSTGRES_DATASET_ID,
        build_id="20260828T000000Z",
        status=GoldBuildStatus.COMPLETE,
        current=True,
        started_at_utc=_timestamp(1),
        completed_at_utc=_timestamp(2),
        schema_version=GOLD_SCHEMA_VERSION,
        feature_version=GOLD_FEATURE_VERSION,
        min_timestamp=timestamp,
        max_timestamp=timestamp,
        row_count=1,
        data_path="versions/build_id=20260828T000000Z/data.parquet",
        build_manifest_path="versions/build_id=20260828T000000Z/manifest.json",
        plot_path="versions/build_id=20260828T000000Z/feature_profile.png",
        pruned_at_utc=None,
    )


class _Catalog:
    def __init__(self, record: GoldCatalogRecord) -> None:
        self._record = record

    def read(self) -> list[GoldCatalogRecord]:
        return [self._record]


class _Source:
    def __init__(self, frame: pl.DataFrame) -> None:
        self._frame = frame

    def validate_bundle(self, record: GoldCatalogRecord) -> None:
        del record

    def sha256_path(self, relative_data_path: str) -> str:
        del relative_data_path
        return "a" * 64

    def read_path(self, relative_data_path: str) -> pl.DataFrame:
        del relative_data_path
        return self._frame


def _sync_service(
    repository: PostgresGoldSyncRepository, timestamp: datetime
) -> GoldPostgresDeltaSync:
    frame = _gold_frame(timestamp)
    record = _record(timestamp)
    return GoldPostgresDeltaSync(
        catalog=_Catalog(record),
        source=_Source(frame),
        repository=repository,
        clock=lambda: _timestamp(28),
    )


@pytest.mark.integration
def test_real_postgres_independent_conformance_verifier_passes(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migrator.migrate()
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(
            provision_sql(
                "macro_loader_test", "runtime-secret", "runtime-secret", "macro_loader_test"
            )
        )
        connection.commit()
    timestamp = _timestamp(20)
    assert _sync_service(repository, timestamp).sync().inserted == 1

    monkeypatch.setattr(postgres_module, "POSTGRES_USER", "macro_reader")
    host, port, database = _postgres_target(postgres_dsn)
    runtime_config = PostgresSyncConfig(host, port, "macro_reader", database, "runtime-secret")
    inspector = PostgresLiveDatabaseConformanceInspector(
        runtime_config,
        connection_factory=lambda _: psycopg.connect(
            _runtime_dsn(postgres_dsn, "macro_reader", "runtime-secret")
        ),
    )
    with psycopg.connect(
        _runtime_dsn(postgres_dsn, "macro_reader", "runtime-secret")
    ) as connection:
        cursor = connection.cursor()
        try:
            for statement in postgres_module._session_configuration(runtime_config.timeout_policy):
                cursor.execute(statement)
            cursor.execute("SET TRANSACTION READ ONLY")
            inspector._assert_schema(cursor)
            inspector._assert_roles(cursor)
            inspector._assert_session(cursor)
            inspector._assert_temporal_round_trips(cursor)
        finally:
            cursor.close()
            connection.rollback()
    verifier = GoldPostgresConformanceVerifier(
        catalog=_Catalog(_record(timestamp)),
        source=_Source(_gold_frame(timestamp)),
        repository=repository,
        inspector=inspector,
    )
    assert verifier.verify() == PostgresConformanceReport(
        "PASS",
        (
            "consumer",
            "digest_index",
            "roles",
            "schema",
            "session",
            "source",
            "state",
            "summary",
            "temporal",
        ),
        {
            "consumer_row_count": 1,
            "digest_row_count": 1,
            "role_count": 3,
            "schema_table_count": 28,
            "temporal_probe_count": 2,
        },
    )


@pytest.mark.integration
def test_retire_feature_view_preserves_raw_rows_and_is_idempotent(
    repository: PostgresGoldSyncRepository, migrator: PostgresGoldSchemaMigrator, postgres_dsn: str
) -> None:
    migrator.migrate()
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(
            provision_sql(
                "macro_loader_test", "runtime-secret", "runtime-secret", "macro_loader_test"
            )
        )
    host, port, database = _postgres_target(postgres_dsn)
    inspector = PostgresLiveDatabaseConformanceInspector(
        PostgresSyncConfig(host, port, "macro_reader", database, "runtime-secret"),
        connection_factory=lambda _: psycopg.connect(
            _runtime_dsn(postgres_dsn, "macro_reader", "runtime-secret")
        ),
    )
    timestamp = _timestamp(20)
    assert _sync_service(repository, timestamp).sync().inserted == 1
    previous_state = repository.read_state(POSTGRES_DATASET_ID)
    previous_digests = repository.read_digests(POSTGRES_DATASET_ID)
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(
            "CREATE MATERIALIZED VIEW macro_loader.macro_features AS "
            "SELECT timestamp_m1, close FROM macro_loader.macro_raw_vix"
        )
        connection.execute(
            "CREATE FUNCTION macro_loader.refresh_macro_features_explicit() RETURNS void "
            "LANGUAGE sql AS 'REFRESH MATERIALIZED VIEW macro_loader.macro_features'"
        )
        connection.execute(
            "CREATE FUNCTION macro_loader.refresh_macro_feature_values() RETURNS void "
            "LANGUAGE sql AS 'SELECT macro_loader.refresh_macro_features_explicit()'"
        )
        connection.execute(
            "INSERT INTO macro_loader_sync.schema_migrations (version, applied_at_utc) "
            "SELECT version, CURRENT_TIMESTAMP FROM generate_series(1, 38) AS version "
            "ON CONFLICT (version) DO NOTHING"
        )
        connection.execute("DELETE FROM macro_loader_sync.schema_migrations WHERE version = 39")
        connection.execute(
            "CREATE VIEW macro_loader.block_retirement AS SELECT * FROM macro_loader.macro_features"
        )

    # A v38 database must reject both the preflight and direct locked mutation, even
    # if callers bypass preflight. The independent inspector must reject it too.
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="schema preflight"):
        repository.preflight_schema()
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="locked transaction"):
        repository.run_locked(
            lambda transaction: transaction.apply_delta(
                POSTGRES_DATASET_ID, GoldDeltaPlan((), (), (timestamp,), (), ()), _state(timestamp)
            )
        )
    with pytest.raises(postgres_module.PostgresGoldRepositoryError):
        repository.apply_delta(
            POSTGRES_DATASET_ID, GoldDeltaPlan((), (), (timestamp,), (), ()), _state(timestamp)
        )
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="live conformance"):
        inspector.inspect()
    assert repository.read_state(POSTGRES_DATASET_ID) == previous_state
    assert repository.read_digests(POSTGRES_DATASET_ID) == previous_digests
    with psycopg.connect(postgres_dsn) as connection:
        assert connection.execute(
            "SELECT close FROM macro_loader.macro_raw_vix WHERE timestamp_m1 = %s", (timestamp,)
        ).fetchone() == (1.0,)

    with pytest.raises(postgres_module.PostgresGoldRepositoryError):
        migrator.migrate()
    with psycopg.connect(postgres_dsn) as connection:
        assert connection.execute(
            "SELECT count(*) FROM macro_loader_sync.schema_migrations WHERE version = 39"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM macro_loader.macro_features"
        ).fetchone() == (1,)
        assert connection.execute(
            "SELECT to_regprocedure('macro_loader.refresh_macro_features_explicit()') IS NOT NULL"
        ).fetchone() == (True,)
        connection.execute("DROP VIEW macro_loader.block_retirement")

    migrator.migrate()
    migrator.migrate()
    repository.preflight_schema()
    assert inspector.inspect().schema_table_count == 28
    with psycopg.connect(postgres_dsn) as connection:
        assert connection.execute(
            "SELECT to_regclass('macro_loader.macro_features')"
        ).fetchone() == (None,)
        assert connection.execute(
            "SELECT close FROM macro_loader.macro_raw_vix WHERE timestamp_m1 = %s", (timestamp,)
        ).fetchone() == (1.0,)
        for function in ("refresh_macro_features_explicit", "refresh_macro_feature_values"):
            assert connection.execute(
                "SELECT to_regprocedure(%s)", (f"macro_loader.{function}()",)
            ).fetchone() == (None,)
        assert connection.execute(
            "SELECT count(*) FROM macro_loader_sync.schema_migrations WHERE version = 39"
        ).fetchone() == (1,)
    assert repository.read_state(POSTGRES_DATASET_ID) == previous_state
    assert repository.read_digests(POSTGRES_DATASET_ID) == previous_digests
    assert _sync_service(repository, timestamp).sync().unchanged == 1


@pytest.mark.integration
def test_real_postgres_migrations_are_idempotent_and_round_trip(
    repository: PostgresGoldSyncRepository, migrator: PostgresGoldSchemaMigrator, postgres_dsn: str
) -> None:
    migrator.migrate()
    migrator.migrate()
    repository.preflight_schema()
    with psycopg.connect(postgres_dsn) as connection:
        availability_column = connection.execute(
            """SELECT data_type, datetime_precision, is_nullable, is_generated,
                      generation_expression
               FROM information_schema.columns
               WHERE table_schema = 'macro_loader' AND table_name = 'macro_raw_vix'
                 AND column_name = 'available_at_utc'"""
        ).fetchone()
        columns = connection.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s",
            (POSTGRES_CONSUMER_SCHEMA, "macro_raw_vix"),
        ).fetchall()
        raw_tables = connection.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'macro_loader' AND table_type = 'BASE TABLE' "
            "AND table_name LIKE 'macro_raw_%' ORDER BY table_name"
        ).fetchall()
        assert connection.execute("SELECT to_regclass('macro_loader.macro_raw')").fetchone() == (
            None,
        )
        migrations = connection.execute(
            "SELECT version FROM macro_loader_sync.schema_migrations ORDER BY version"
        ).fetchall()
    assert {column[0] for column in columns} == {"timestamp_m1", "available_at_utc", *OHLC_FIELDS}
    assert tuple(row[0] for row in raw_tables) == tuple(sorted(POSTGRES_RAW_TABLES))
    assert not any(column[0].startswith("fed_") for column in columns)
    assert availability_column is not None
    assert availability_column[:4] == (
        "timestamp with time zone",
        6,
        "NO",
        "ALWAYS",
    )
    assert availability_column[4]
    assert migrations[-1] == (39,)
    assert migrations.count((39,)) == 1

    timestamp = _timestamp(20)
    row = GoldRowPayload(timestamp, tuple(1.0 for _ in POSTGRES_RAW_COLUMNS[1:]))
    digest = GoldRowDigest(timestamp, postgres_module.gold_row_sha256(row))
    repository.apply_delta(
        POSTGRES_DATASET_ID, GoldDeltaPlan((row,), (), (), (), (digest,)), _state(timestamp)
    )

    assert repository.summary(POSTGRES_DATASET_ID).row_count == 1
    assert repository.read_digests(POSTGRES_DATASET_ID) == (digest,)
    assert repository.read_state(POSTGRES_DATASET_ID) == _state(timestamp)
    repository_connection = repository._open()
    try:
        cursor = repository_connection.cursor()
        try:
            cursor.execute("SHOW TIME ZONE")
            assert cursor.fetchone() == ("UTC",)
        finally:
            cursor.close()
    finally:
        repository_connection.close()
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            (postgres_module._advisory_lock_key(POSTGRES_DATASET_ID),),
        )
        connection.execute(_ROLLBACK_STATE_SQL, ("c" * 64, timestamp))
        connection.rollback()
        assert connection.execute(
            "SELECT COUNT(*) FROM macro_loader_sync.gold_sync_state WHERE dataset_id = 'rollback'"
        ).fetchone() == (0,)


@pytest.mark.integration
def test_real_postgres_generated_availability_uses_next_weekday_in_raw(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
) -> None:
    del repository
    migrator.migrate()
    observations = (
        datetime(2026, 10, 26, tzinfo=UTC),  # Monday -> Tuesday
        datetime(2026, 10, 30, tzinfo=UTC),  # Friday -> Monday
        datetime(2026, 10, 31, tzinfo=UTC),  # Saturday -> Monday
        datetime(2026, 11, 1, tzinfo=UTC),  # Sunday -> Monday
        datetime(2026, 11, 11, tzinfo=UTC),  # Veterans Day -> Thursday; holiday ignored
    )
    expected = (
        datetime(2026, 10, 27, tzinfo=UTC),
        datetime(2026, 11, 2, tzinfo=UTC),
        datetime(2026, 11, 2, tzinfo=UTC),
        datetime(2026, 11, 2, tzinfo=UTC),
        datetime(2026, 11, 12, tzinfo=UTC),
    )

    with psycopg.connect(postgres_dsn, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.executemany(
                'INSERT INTO macro_loader.macro_raw_vix ("timestamp_m1", "close") VALUES (%s, %s)',
                ((timestamp, 20.0 + index) for index, timestamp in enumerate(observations)),
            )
        raw_values = connection.execute(
            """SELECT timestamp_m1, available_at_utc FROM macro_loader.macro_raw_vix
               ORDER BY timestamp_m1"""
        ).fetchall()
        assert connection.execute(
            "SELECT to_regclass('macro_loader.macro_features')"
        ).fetchone() == (None,)

    assert raw_values == list(zip(observations, expected, strict=True))


@pytest.mark.integration
@pytest.mark.parametrize(
    ("tamper", "statement"),
    (
        (
            "changed consumer row",
            'UPDATE macro_loader.macro_raw_vix SET "close" = 999.0',
        ),
        ("missing consumer row", "DELETE FROM macro_loader.macro_raw_vix"),
        (
            "changed digest",
            "UPDATE macro_loader_sync.gold_row_hashes SET row_sha256 = 'f' || repeat('f', 63)",
        ),
        ("missing digest", "DELETE FROM macro_loader_sync.gold_row_hashes"),
        (
            "stale state",
            "UPDATE macro_loader_sync.gold_sync_state SET data_sha256 = 'f' || repeat('f', 63)",
        ),
        ("missing state", "DELETE FROM macro_loader_sync.gold_sync_state"),
    ),
)
def test_real_postgres_tampering_fails_closed(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
    tamper: str,
    statement: str,
) -> None:
    migrator.migrate()
    timestamp = _timestamp(20)
    service = _sync_service(repository, timestamp)
    assert service.sync().inserted == 1

    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(statement)

    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="locked transaction"):
        service.sync()


@pytest.mark.integration
def test_real_postgres_second_locked_transaction_reads_committed_state(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
) -> None:
    migrator.migrate()
    timestamp = _timestamp(21)
    row = GoldRowPayload(timestamp, tuple(1.0 for _ in POSTGRES_RAW_COLUMNS[1:]))
    digest = GoldRowDigest(timestamp, postgres_module.gold_row_sha256(row))
    state = _state(timestamp)
    first_locked = Event()
    release_first = Event()
    second_read = Event()
    failures: list[Exception] = []
    observed_states: list[GoldSyncState | None] = []

    def first_sync() -> None:
        try:

            def operation(transaction: GoldSyncTransaction) -> None:
                first_locked.set()
                assert release_first.wait(timeout=5)
                transaction.apply_delta(
                    POSTGRES_DATASET_ID,
                    GoldDeltaPlan((row,), (), (), (), (digest,)),
                    state,
                )

            repository.run_locked(operation)
        except Exception as exc:
            failures.append(exc)

    def second_sync() -> None:
        try:

            def operation(transaction: GoldSyncTransaction) -> None:
                observed_states.append(transaction.read_state(POSTGRES_DATASET_ID))
                second_read.set()

            repository.run_locked(operation)
        except Exception as exc:
            failures.append(exc)

    first = Thread(target=first_sync)
    second = Thread(target=second_sync)
    first.start()
    assert first_locked.wait(timeout=5)
    second.start()
    assert not second_read.wait(timeout=0.1)
    release_first.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert failures == []
    assert observed_states == [state]


@pytest.mark.integration
def test_real_postgres_raw_sync_and_unchanged_replay(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
) -> None:
    migrator.migrate()
    timestamp = _timestamp(22)
    service = _sync_service(repository, timestamp)
    first = service.sync()
    second = service.sync()
    assert first.inserted == 1
    assert (second.inserted, second.updated, second.deleted) == (0, 0, 0)
    assert repository.read_state(POSTGRES_DATASET_ID) == _state(timestamp)
    assert repository.summary(POSTGRES_DATASET_ID).row_count == 1

    with psycopg.connect(postgres_dsn) as connection:
        assert connection.execute(
            "SELECT to_regclass('macro_loader.macro_features')"
        ).fetchone() == (None,)
        for table in POSTGRES_RAW_TABLES:
            series = table.removeprefix("macro_raw_")
            columns = OHLC_FIELDS if series in OHLC_SERIES else ("indexvalue",)
            quoted_columns = ", ".join(f'"{column}"' for column in columns)
            assert connection.execute(
                f'SELECT timestamp_m1, {quoted_columns} FROM macro_loader."{table}"'
            ).fetchall() == [(timestamp, *(1.0 for _ in columns))]


@pytest.mark.integration
def test_real_postgres_failed_locked_sync_rolls_back_raw_state_and_digests(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
) -> None:
    migrator.migrate()
    timestamp = _timestamp(22)
    row = GoldRowPayload(timestamp, tuple(1.0 for _ in POSTGRES_RAW_COLUMNS[1:]))
    digest = GoldRowDigest(timestamp, postgres_module.gold_row_sha256(row))

    def fail_after_writing(transaction: GoldSyncTransaction) -> None:
        transaction.apply_delta(
            POSTGRES_DATASET_ID,
            GoldDeltaPlan((row,), (), (), (), (digest,)),
            _state(timestamp),
        )
        raise RuntimeError("injected failure after writes")

    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="locked transaction"):
        repository.run_locked(fail_after_writing)
    assert repository.read_state(POSTGRES_DATASET_ID) is None
    assert repository.read_digests(POSTGRES_DATASET_ID) == ()
    with psycopg.connect(postgres_dsn) as connection:
        for table in POSTGRES_RAW_TABLES:
            assert connection.execute(
                f'SELECT count(*) FROM macro_loader."{table}"'
            ).fetchone() == (0,)


@pytest.mark.integration
def test_real_postgres_session_timeouts_bound_lock_and_statement(
    postgres_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    migrator: PostgresGoldSchemaMigrator,
    repository: PostgresGoldSyncRepository,
) -> None:
    del repository
    host, port, database = _postgres_target(postgres_dsn)
    monkeypatch.setattr(postgres_module, "POSTGRES_HOST", host)
    monkeypatch.setattr(postgres_module, "POSTGRES_PORT", port)
    policy = PostgresTimeoutPolicy(
        connect_timeout_seconds=5,
        lock_timeout_ms=200,
        statement_timeout_ms=500,
        idle_in_transaction_timeout_ms=500,
    )
    repository = PostgresGoldSyncRepository(
        PostgresSyncConfig(
            host,
            port,
            "macro_reader",
            database,
            "runtime-secret",
            policy,
        )
    )
    migrator.migrate()
    with psycopg.connect(postgres_dsn) as admin_connection:
        admin_connection.execute(
            provision_sql(database, "runtime-secret", "runtime-secret", "macro_loader_test")
        )
        admin_connection.commit()

    session = repository._open()
    try:
        cursor = session.cursor()
        try:
            assert cursor.execute("SHOW application_name").fetchone() == (policy.application_name,)
            assert cursor.execute("SHOW lock_timeout").fetchone() == ("200ms",)
            assert cursor.execute("SHOW statement_timeout").fetchone() == ("500ms",)
            assert cursor.execute("SHOW idle_in_transaction_session_timeout").fetchone() == (
                "500ms",
            )
            started = time.monotonic()
            with pytest.raises(psycopg.errors.QueryCanceled):
                cursor.execute("SELECT pg_sleep(1)")
            assert time.monotonic() - started < 1
        finally:
            cursor.close()
    finally:
        session.close()

    with psycopg.connect(postgres_dsn) as lock_holder:
        lock_holder.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            (postgres_module._advisory_lock_key(POSTGRES_DATASET_ID),),
        )
        started = time.monotonic()
        with pytest.raises(PostgresLockContentionError):
            repository.apply_delta(
                POSTGRES_DATASET_ID, GoldDeltaPlan((), (), (), (), ()), _state(_timestamp(1))
            )
        assert time.monotonic() - started < 1
        lock_holder.rollback()
    assert repository.summary(POSTGRES_DATASET_ID).row_count == 0


@pytest.mark.integration
@pytest.mark.parametrize(
    "drift_sql",
    (
        "ALTER TABLE macro_loader_sync.gold_row_hashes DROP COLUMN row_sha256",
        "ALTER TABLE macro_loader.macro_raw_vix ADD COLUMN forbidden INTEGER",
        "ALTER TABLE macro_loader_sync.gold_sync_state "
        "ALTER COLUMN schema_version TYPE TEXT USING schema_version::text",
        "ALTER TABLE macro_loader.macro_raw_vix ALTER COLUMN timestamp_m1 TYPE TIMESTAMPTZ(3)",
        "ALTER TABLE macro_loader_sync.gold_sync_state ALTER COLUMN source_build_id DROP NOT NULL",
        "ALTER TABLE macro_loader.macro_raw_vix DROP CONSTRAINT macro_raw_vix_pkey",
    ),
    ids=("missing", "extra", "wrong-type", "wrong-precision", "wrong-nullability", "wrong-key"),
)
def test_real_postgres_schema_drift_fails_closed_before_sync(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
    drift_sql: str,
) -> None:
    migrator.migrate()
    with psycopg.connect(postgres_dsn, autocommit=True) as connection:
        if "TIMESTAMPTZ(3)" in drift_sql:
            connection.execute(
                "ALTER TABLE macro_loader.macro_raw_vix DROP COLUMN available_at_utc"
            )
            connection.execute(drift_sql)
            connection.execute(
                "ALTER TABLE macro_loader.macro_raw_vix ADD COLUMN available_at_utc "
                "TIMESTAMPTZ(6) GENERATED ALWAYS AS "
                f"({postgres_module._AVAILABLE_AT_EXPRESSION}) STORED NOT NULL"
            )
        else:
            connection.execute(drift_sql)

    with pytest.raises(
        postgres_module.PostgresGoldRepositoryError, match="schema preflight failed"
    ):
        repository.preflight_schema()


@pytest.mark.integration
def test_real_postgres_runtime_and_sync_roles_are_least_privilege(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
) -> None:
    del repository
    migrator.migrate()
    with psycopg.connect(postgres_dsn) as admin_connection:
        admin_connection.execute(
            provision_sql(
                "macro_loader_test", "runtime-secret", "runtime-secret", "macro_loader_test"
            )
        )
        admin_connection.execute('DROP ROLE IF EXISTS "runtime-grant-probe"')
        admin_connection.execute('CREATE ROLE "runtime-grant-probe" NOLOGIN')
        admin_connection.execute("DROP SCHEMA IF EXISTS unrelated CASCADE")
        admin_connection.execute("CREATE SCHEMA unrelated")
        admin_connection.execute("CREATE TABLE unrelated.private_data (id INTEGER)")
        admin_connection.commit()

    runtime_dsn = _runtime_dsn(postgres_dsn, "macro_reader", "runtime-secret")
    with psycopg.connect(runtime_dsn) as runtime_connection:
        runtime_connection.execute("SELECT * FROM macro_loader_sync.schema_migrations")
        for table in POSTGRES_RAW_TABLES:
            privileges = runtime_connection.execute(
                "SELECT has_table_privilege(current_user, %s, 'SELECT'), "
                "has_table_privilege(current_user, %s, 'INSERT'), "
                "has_table_privilege(current_user, %s, 'UPDATE'), "
                "has_table_privilege(current_user, %s, 'DELETE')",
                (f"macro_loader.{table}",) * 4,
            ).fetchone()
            assert privileges == (True, False, False, False)
        for operation, statement in (
            (
                "INSERT",
                "INSERT INTO macro_loader_sync.gold_sync_state "
                "(dataset_id, source_build_id, data_sha256, schema_version, "
                "feature_version, row_count, synced_at_utc) VALUES "
                "('probe', 'probe', repeat('a', 64), 1, 1, 0, CURRENT_TIMESTAMP)",
            ),
            ("UPDATE", "UPDATE macro_loader_sync.gold_sync_state SET source_build_id = 'probe'"),
            ("DELETE", "DELETE FROM macro_loader_sync.gold_sync_state"),
            ("CREATE", "CREATE TABLE macro_loader.forbidden (id INTEGER)"),
            (
                "ALTER",
                "ALTER TABLE macro_loader.macro_raw_vix ADD COLUMN forbidden INTEGER",
            ),
            ("DROP", "DROP TABLE macro_loader.macro_raw_vix"),
            ("unrelated SELECT", "SELECT * FROM unrelated.private_data"),
        ):
            try:
                runtime_connection.execute(statement)
            except psycopg.errors.InsufficientPrivilege:
                pass
            else:
                pytest.fail(f"runtime role unexpectedly permitted {operation}")
            finally:
                runtime_connection.rollback()

        grant_option = runtime_connection.execute(
            """SELECT has_table_privilege(
                current_user,
                'macro_loader.macro_raw_vix',
                'SELECT WITH GRANT OPTION'
            )"""
        ).fetchone()
        assert grant_option == (False,)

    sync_dsn = _runtime_dsn(postgres_dsn, "macro_writer", "runtime-secret")
    with psycopg.connect(sync_dsn) as sync_connection:
        for table in POSTGRES_RAW_TABLES:
            privileges = sync_connection.execute(
                "SELECT has_table_privilege(current_user, %s, 'SELECT'), "
                "has_table_privilege(current_user, %s, 'INSERT'), "
                "has_table_privilege(current_user, %s, 'UPDATE'), "
                "has_table_privilege(current_user, %s, 'DELETE')",
                (f"macro_loader.{table}",) * 4,
            ).fetchone()
            assert privileges == (True, True, True, True)
        sync_connection.execute("DELETE FROM macro_loader_sync.gold_sync_state")
        sync_connection.rollback()

    with psycopg.connect(postgres_dsn) as admin_connection:
        grant_result = admin_connection.execute(
            "SELECT has_table_privilege("
            "'runtime-grant-probe', 'macro_loader.macro_raw_vix', 'SELECT')"
        )
        assert grant_result.fetchone() == (False,)


@pytest.mark.integration
@pytest.mark.parametrize(
    "retired_ddl",
    [
        "CREATE MATERIALIZED VIEW macro_loader.macro_features AS SELECT 1 AS value",
        "CREATE FUNCTION macro_loader.refresh_macro_features_explicit(integer) RETURNS integer "
        "LANGUAGE sql AS 'SELECT $1'",
        "CREATE FUNCTION macro_loader.refresh_macro_feature_values() RETURNS void "
        "LANGUAGE sql AS 'SELECT'",
    ],
)
def test_real_postgres_rejects_retired_objects_even_with_version_39(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
    retired_ddl: str,
) -> None:
    migrator.migrate()
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(retired_ddl)
    host, port, database = _postgres_target(postgres_dsn)
    inspector = PostgresLiveDatabaseConformanceInspector(
        PostgresSyncConfig(host, port, "macro_reader", database, "runtime-secret"),
        connection_factory=lambda _: psycopg.connect(
            _runtime_dsn(postgres_dsn, "macro_reader", "runtime-secret")
        ),
    )
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="schema preflight"):
        repository.preflight_schema()
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="locked transaction"):
        repository.run_locked(lambda transaction: None)
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="live conformance"):
        inspector.inspect()
    # The current-version migrator validates its result rather than silently accepting drift.
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="schema migration"):
        migrator.migrate()


@pytest.mark.integration
@pytest.mark.parametrize("versions", [(), (39, 40)])
def test_real_postgres_rejects_missing_or_future_ledger_version(
    repository: PostgresGoldSyncRepository,
    migrator: PostgresGoldSchemaMigrator,
    postgres_dsn: str,
    versions: tuple[int, ...],
) -> None:
    migrator.migrate()
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute("DELETE FROM macro_loader_sync.schema_migrations")
        for version in versions:
            connection.execute(
                "INSERT INTO macro_loader_sync.schema_migrations VALUES (%s, CURRENT_TIMESTAMP)",
                (version,),
            )
    host, port, database = _postgres_target(postgres_dsn)
    inspector = PostgresLiveDatabaseConformanceInspector(
        PostgresSyncConfig(host, port, "macro_reader", database, "runtime-secret"),
        connection_factory=lambda _: psycopg.connect(
            _runtime_dsn(postgres_dsn, "macro_reader", "runtime-secret")
        ),
    )
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="schema preflight"):
        repository.preflight_schema()
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="locked transaction"):
        repository.run_locked(lambda transaction: None)
    with pytest.raises(postgres_module.PostgresGoldRepositoryError, match="live conformance"):
        inspector.inspect()
