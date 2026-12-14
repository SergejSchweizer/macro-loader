from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from application.gold_catalog import GoldBuildStatus, GoldCatalogRecord
from application.gold_frame import (
    GOLD_COLUMNS,
    GOLD_FEATURE_VERSION,
    GOLD_SCHEMA_VERSION,
    GOLD_SOURCE_SERIES,
    SilverInputSignature,
)
from application.gold_sidecars import (
    CURRENT_MANIFEST_VERSION,
    GoldSidecarBuilder,
    expected_manifest_keys,
    feature_set_sha256,
)
from application.paths import LakePaths
from ingestion.gold_build_store import GoldBuildStore
from ingestion.gold_sidecar_store import _profile_png
from ingestion.gold_sync_source import FilesystemGoldFrameSource

START = datetime(2026, 8, 19, 2, tzinfo=UTC)
GIT_SHA = "a" * 40


def _frame() -> pl.DataFrame:
    timestamps = [START, START + timedelta(days=1)]
    values: dict[str, object] = {"timestamp_m1": timestamps}
    for index, column in enumerate(GOLD_COLUMNS[1:]):
        values[column] = [float(index + 1), None]
    return pl.DataFrame(
        values,
        schema={
            "timestamp_m1": pl.Datetime("us", "UTC"),
            **{column: pl.Float64 for column in GOLD_COLUMNS[1:]},
        },
    )


def _inputs() -> tuple[SilverInputSignature, ...]:
    return tuple(
        SilverInputSignature(series_id, 2, date(2026, 8, 19), date(2026, 8, 20), f"{index:064x}")
        for index, series_id in enumerate(GOLD_SOURCE_SERIES)
    )


def test_manifest_certifies_ordered_silver_input_provenance() -> None:
    manifest = GoldSidecarBuilder(git_commit_hash=GIT_SHA).build(
        _frame(),
        build_id="20260819T020000Z",
        started_at_utc=START,
        completed_at_utc=START,
        data_path="versions/build_id=20260819T020000Z/data.parquet",
        data_sha256="b" * 64,
        plot_path="versions/build_id=20260819T020000Z/feature_profile.png",
        inputs=_inputs(),
    )

    assert manifest.manifest_version == CURRENT_MANIFEST_VERSION == 3
    assert manifest.provenance_certified
    assert not replace(manifest, manifest_version=2).provenance_certified
    assert manifest.as_dict()["inputs"] == [
        {
            "max_observation_date": "2026-08-20",
            "min_observation_date": "2026-08-19",
            "row_count": 2,
            "series_id": signature.series_id,
            "sha256": signature.sha256,
        }
        for signature in _inputs()
    ]

    with pytest.raises(ValueError, match="series order"):
        GoldSidecarBuilder(git_commit_hash=GIT_SHA).build(
            _frame(),
            build_id="20260819T020000Z",
            started_at_utc=START,
            completed_at_utc=START,
            data_path="versions/build_id=20260819T020000Z/data.parquet",
            data_sha256="b" * 64,
            plot_path="versions/build_id=20260819T020000Z/feature_profile.png",
            inputs=tuple(reversed(_inputs())),
        )


def test_manifest_has_exact_deterministic_json_contract_without_publication_status() -> None:
    frame = _frame()
    builder = GoldSidecarBuilder(git_commit_hash=GIT_SHA)
    manifest = builder.build(
        frame,
        build_id="20260819T020000Z",
        started_at_utc=START,
        completed_at_utc=START + timedelta(minutes=2),
        data_path="versions/build_id=20260819T020000Z/data.parquet",
        data_sha256="b" * 64,
        plot_path="versions/build_id=20260819T020000Z/feature_profile.png",
        inputs=_inputs(),
    )
    payload = manifest.as_dict()
    assert sorted(payload) == list(expected_manifest_keys())
    assert payload["artifact_state"] == "built"
    assert "status" not in payload
    assert payload["dataset_id"] == "macro_features_daily"
    assert payload["columns"] == list(GOLD_COLUMNS)
    assert payload["row_count"] == 2
    assert payload["started_at_utc"] == "2026-08-19T02:00:00.000000Z"
    assert payload["completed_at_utc"] == "2026-08-19T02:02:00.000000Z"
    assert payload["git_commit_hash"] == GIT_SHA
    expected = (
        json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode()
    assert manifest.to_json_bytes() == expected
    assert (
        builder.build(
            frame,
            build_id="20260819T020000Z",
            started_at_utc=START,
            completed_at_utc=START + timedelta(minutes=2),
            data_path="versions/build_id=20260819T020000Z/data.parquet",
            data_sha256="b" * 64,
            plot_path="versions/build_id=20260819T020000Z/feature_profile.png",
            inputs=_inputs(),
        ).to_json_bytes()
        == expected
    )


def test_feature_set_hash_covers_raw_columns_order_dtype_and_versions() -> None:
    frame = _frame()
    base = feature_set_sha256(frame)
    assert len(base) == 64
    assert base == feature_set_sha256(frame)
    assert base != feature_set_sha256(frame, schema_version=7)
    assert base != feature_set_sha256(frame, feature_version=7)
    reordered = frame.select(["timestamp_m1", *reversed(GOLD_COLUMNS[1:])])
    assert base != feature_set_sha256(reordered)
    changed_dtype = frame.with_columns(pl.col("vix_level").cast(pl.Float32))
    assert base != feature_set_sha256(changed_dtype)


def test_feature_set_hash_uses_only_current_raw_metadata_and_rejects_old_format() -> None:
    frame = _frame()
    payload = {
        "columns": [
            {"dtype": str(frame.schema[column]), "name": column} for column in frame.columns
        ],
        "feature_version": 6,
        "schema_version": 11,
    }

    def digest(value: dict[str, object]) -> str:
        encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n"
        return hashlib.sha256(encoded.encode()).hexdigest()

    assert feature_set_sha256(frame, schema_version=11, feature_version=6) == digest(payload)
    old_payload = {**payload, "formula_parameters": {"volatility_delta_lags": [1, 5, 20]}}
    assert feature_set_sha256(frame, schema_version=11, feature_version=6) != digest(old_payload)


def test_builder_rejects_missing_or_incomplete_provenance() -> None:
    builder = GoldSidecarBuilder(git_commit_hash=GIT_SHA)
    kwargs = {
        "build_id": "20260819T020000Z",
        "started_at_utc": START,
        "completed_at_utc": START,
        "data_path": "versions/build_id=20260819T020000Z/data.parquet",
        "data_sha256": "b" * 64,
        "plot_path": "versions/build_id=20260819T020000Z/feature_profile.png",
    }
    with pytest.raises(TypeError, match="inputs"):
        builder.build(_frame(), **kwargs)
    for inputs in ((), _inputs()[:-1]):
        with pytest.raises(ValueError, match="series order"):
            builder.build(_frame(), **kwargs, inputs=inputs)


def test_sync_validation_rejects_old_formula_metadata_hash(tmp_path: Path) -> None:
    build_id = "20260819T020000Z"
    paths = LakePaths(tmp_path / "lake")
    store = GoldBuildStore(paths)
    frame = _frame()
    artifact = store.create(frame, build_id=build_id)
    data_path = f"versions/build_id={build_id}/data.parquet"
    manifest_path = f"versions/build_id={build_id}/manifest.json"
    plot_path = f"versions/build_id={build_id}/feature_profile.png"
    manifest = GoldSidecarBuilder(git_commit_hash=GIT_SHA).build(
        frame,
        build_id=build_id,
        started_at_utc=START,
        completed_at_utc=START,
        data_path=data_path,
        data_sha256=artifact.data_sha256,
        plot_path=plot_path,
        inputs=_inputs(),
    )
    payload = manifest.as_dict()
    old_hash_payload = {
        "columns": [
            {"dtype": str(frame.schema[column]), "name": column} for column in frame.columns
        ],
        "feature_version": GOLD_FEATURE_VERSION,
        "schema_version": GOLD_SCHEMA_VERSION,
        "formula_parameters": {"volatility_delta_lags": [1, 5, 20]},
    }
    old_json = json.dumps(
        old_hash_payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    )
    payload["feature_set_hash"] = hashlib.sha256((old_json + "\n").encode()).hexdigest()
    paths.gold_build_manifest(build_id).write_text(json.dumps(payload), encoding="utf-8")
    paths.gold_build_profile(build_id).write_bytes(b"png")
    record = GoldCatalogRecord(
        dataset_id="macro_features_daily",
        build_id=build_id,
        status=GoldBuildStatus.COMPLETE,
        current=True,
        started_at_utc=START,
        completed_at_utc=START,
        schema_version=GOLD_SCHEMA_VERSION,
        feature_version=GOLD_FEATURE_VERSION,
        min_timestamp=START,
        max_timestamp=START + timedelta(days=1),
        row_count=frame.height,
        data_path=data_path,
        build_manifest_path=manifest_path,
        plot_path=plot_path,
        pruned_at_utc=None,
    )
    with pytest.raises(ValueError, match="feature set hash differs"):
        FilesystemGoldFrameSource(paths, store).validate_bundle(record)


def test_git_identity_is_required_with_explicit_deterministic_test_fallback() -> None:
    with pytest.raises(ValueError, match="required"):
        GoldSidecarBuilder(git_commit_hash=None)
    with pytest.raises(ValueError, match="hexadecimal"):
        GoldSidecarBuilder(git_commit_hash="not-a-git-sha")
    fallback = GoldSidecarBuilder(git_commit_hash=None, allow_test_git_fallback=True)
    manifest = fallback.build(
        _frame(),
        build_id="20260819T020000Z",
        started_at_utc=START,
        completed_at_utc=START,
        data_path="versions/build_id=20260819T020000Z/data.parquet",
        data_sha256=hashlib.sha256(b"data").hexdigest(),
        plot_path="versions/build_id=20260819T020000Z/feature_profile.png",
        inputs=_inputs(),
    )
    assert manifest.git_commit_hash == "0" * 40


def test_feature_profile_is_a_diagnostic_png_with_all_features() -> None:
    png = _profile_png(_frame())
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 10_000


def test_builder_rejects_wrong_frame_order_naive_time_and_reverse_completion() -> None:
    builder = GoldSidecarBuilder(git_commit_hash=GIT_SHA)
    frame = _frame()
    kwargs = {
        "build_id": "20260819T020000Z",
        "started_at_utc": START,
        "completed_at_utc": START,
        "data_path": "versions/build_id=20260819T020000Z/data.parquet",
        "data_sha256": "b" * 64,
        "plot_path": "versions/build_id=20260819T020000Z/feature_profile.png",
        "inputs": _inputs(),
    }
    with pytest.raises(ValueError, match="column order"):
        builder.build(frame.select(list(reversed(frame.columns))), **kwargs)
    with pytest.raises(ValueError, match="timezone-aware"):
        builder.build(frame, **{**kwargs, "started_at_utc": datetime(2026, 8, 19, 2)})
    with pytest.raises(ValueError, match="cannot precede"):
        builder.build(
            frame,
            **{
                **kwargs,
                "started_at_utc": START + timedelta(minutes=1),
                "completed_at_utc": START,
            },
        )
