"""Disposable PostgreSQL coverage for raw native OHLC synchronization."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import psycopg
import pytest
from test_postgres_real import _state
from test_postgres_real import migrator as migrator
from test_postgres_real import postgres_dsn as postgres_dsn
from test_postgres_real import repository as repository

from application.postgres_delta import gold_row_sha256
from application.postgres_sync import (
    POSTGRES_DATASET_ID,
    POSTGRES_RAW_COLUMNS,
    GoldDeltaPlan,
    GoldRowDigest,
    GoldRowPayload,
)
from application.registry import OHLC_FIELDS, OHLC_SERIES
from ingestion.postgres_gold_repository import (
    PostgresGoldSchemaMigrator,
    PostgresGoldSyncRepository,
)

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group("postgres-real")]


def test_raw_ohlc_sync_and_revision_preserve_each_field(
    postgres_dsn: str,
    migrator: PostgresGoldSchemaMigrator,
    repository: PostgresGoldSyncRepository,
) -> None:
    migrator.migrate()
    timestamp = datetime(2026, 8, 20, tzinfo=UTC)
    values = {column: float(index + 1) for index, column in enumerate(POSTGRES_RAW_COLUMNS[1:])}
    for index, series in enumerate(OHLC_SERIES):
        values.update(
            {
                f"{series}_level": 100.0 + index,
                f"{series}_open": 101.0 + index,
                f"{series}_high": 105.0 + index,
                f"{series}_low": 98.0 + index,
                f"{series}_close": 100.0 + index,
            }
        )
    row = GoldRowPayload(timestamp, tuple(values[column] for column in POSTGRES_RAW_COLUMNS[1:]))
    digest = GoldRowDigest(timestamp, gold_row_sha256(row))
    repository.apply_delta(
        POSTGRES_DATASET_ID, GoldDeltaPlan((row,), (), (), (), (digest,)), _state(timestamp)
    )

    with psycopg.connect(postgres_dsn) as connection:
        for series in OHLC_SERIES:
            assert connection.execute(
                "SELECT open, high, low, close, available_at_utc "
                f'FROM macro_loader."macro_raw_{series}" '
                "WHERE timestamp_m1 = %s",
                (timestamp,),
            ).fetchone() == (
                *(values[f"{series}_{field}"] for field in OHLC_FIELDS),
                datetime(2026, 8, 21, tzinfo=UTC),
            )

    values["vix_open"] += 0.5
    revised = GoldRowPayload(
        timestamp, tuple(values[column] for column in POSTGRES_RAW_COLUMNS[1:])
    )
    revised_digest = GoldRowDigest(timestamp, gold_row_sha256(revised))
    assert revised_digest != digest
    revised_state = replace(
        _state(timestamp), source_build_id="revised-build", data_sha256="b" * 64
    )
    repository.apply_delta(
        POSTGRES_DATASET_ID,
        GoldDeltaPlan((), (revised,), (), (), (revised_digest,)),
        revised_state,
    )
    assert repository.read_digests(POSTGRES_DATASET_ID) == (revised_digest,)
    assert repository.read_state(POSTGRES_DATASET_ID) == revised_state
    with psycopg.connect(postgres_dsn) as connection:
        assert connection.execute(
            "SELECT open, high, low, close FROM macro_loader.macro_raw_vix WHERE timestamp_m1 = %s",
            (timestamp,),
        ).fetchone() == tuple(values[f"vix_{field}"] for field in OHLC_FIELDS)
