"""SQLite storage for experiments and runs (stdlib `sqlite3`, no ORM).

Results are append-only: an experiment gets a new random ID, every run gets its
own row, and nothing is ever overwritten. A run row is inserted with status
'running' *before* the run starts and updated once, in a single transaction,
when it ends ('completed' or 'error'). A crash or Ctrl-C therefore leaves a
'running' row, which reports count as incomplete, never as a result. Metric
columns are nullable so "unavailable" stays distinct from 0.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from patchpilot.evaluation.failures import FailureObservation
from patchpilot.evaluation.metrics import RunMetrics, RunSummary

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id   TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL CHECK (status IN ('running', 'completed', 'interrupted')),
    config_json     TEXT NOT NULL,
    config_sha256   TEXT NOT NULL,
    dataset_sha256  TEXT NOT NULL,
    task_ids_json   TEXT NOT NULL,
    patchpilot_version TEXT NOT NULL,
    git_revision    TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id          TEXT PRIMARY KEY,
    experiment_id   TEXT NOT NULL REFERENCES experiments(experiment_id),
    task_id         TEXT NOT NULL,
    task_split      TEXT NOT NULL,
    task_kind       TEXT NOT NULL,
    system          TEXT NOT NULL CHECK (system IN ('baseline', 'agent')),
    variant         TEXT NOT NULL,
    repeat_index    INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('running', 'completed', 'error')),
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    run_config_json TEXT NOT NULL,
    provider        TEXT,
    model           TEXT,
    prompt_version  TEXT,
    termination_reason TEXT,
    termination_detail TEXT,
    error           TEXT,
    patch           TEXT,
    patch_sha256    TEXT,
    primary_failure TEXT,
    resolved        INTEGER,
    patch_submitted INTEGER,
    patch_valid     INTEGER,
    hidden_tests_passed INTEGER,
    hidden_tests_total INTEGER,
    regression      INTEGER,
    steps           INTEGER,
    tool_calls      INTEGER,
    valid_tool_calls INTEGER,
    invalid_tool_calls INTEGER,
    test_runs       INTEGER,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    total_tokens    INTEGER,
    llm_calls_without_usage INTEGER,
    cost_usd        REAL,
    system_wall_s   REAL,
    grading_wall_s  REAL,
    mean_llm_latency_s REAL,
    grade_json      TEXT,
    trajectory_json TEXT,
    UNIQUE (experiment_id, task_id, system, variant, repeat_index)
);
CREATE TABLE IF NOT EXISTS failure_observations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL REFERENCES runs(run_id),
    category    TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('auto', 'human')),
    evidence    TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""
_METRIC_COLUMNS = list(RunMetrics.model_fields)


class StoreError(Exception):
    pass


class ExperimentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str
    name: str
    created_at: str
    finished_at: str | None
    status: str
    config_json: str
    config_sha256: str
    dataset_sha256: str
    task_ids_json: str
    patchpilot_version: str
    git_revision: str | None


class FinishedRun(BaseModel):
    """Everything recorded when a run ends normally."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    model: str | None
    prompt_version: str
    termination_reason: str
    termination_detail: str
    patch: str | None
    patch_sha256: str | None
    metrics: RunMetrics
    observations: list[FailureObservation]
    primary_failure: str | None
    grade_json: str
    trajectory_json: str
    error: str | None = None  # set when the run counts as an infrastructure error


class ResultStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, isolation_level=None)  # explicit transactions
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._init_schema()

    @classmethod
    def open_read_only(cls, path: Path) -> ResultStore:
        """Open an existing result database for reading only.

        Unlike the constructor this never creates a file, a directory or a table:
        SQLite opens the file with `mode=ro` and `query_only` rejects every write,
        so readers (the dashboard) cannot change results even by accident. A
        missing file, a non-PatchPilot database or another schema version is a
        `StoreError`.
        """
        if not path.is_file():
            raise StoreError(f"No result database at {path}")
        try:
            conn = sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=5
            )
        except sqlite3.Error as exc:
            raise StoreError(f"Cannot open {path} read-only: {type(exc).__name__}") from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON")
            rows = conn.execute("SELECT version FROM schema_version").fetchall()
        except sqlite3.Error as exc:
            conn.close()
            raise StoreError(f"{path} is not a PatchPilot result database") from exc
        if len(rows) != 1 or rows[0]["version"] != SCHEMA_VERSION:
            conn.close()
            raise StoreError(f"{path} has an unsupported result database schema")
        store = cls.__new__(cls)
        store._conn = conn
        return store

    def _init_schema(self) -> None:
        self._conn.executescript(_SCHEMA)
        rows = self._conn.execute("SELECT version FROM schema_version").fetchall()
        if not rows:
            self._conn.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
        elif rows[0]["version"] != SCHEMA_VERSION:
            raise StoreError(
                f"Result database has schema version {rows[0]['version']}, "
                f"this PatchPilot expects {SCHEMA_VERSION}"
            )

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # -- experiments ---------------------------------------------------------------------

    def create_experiment(self, record: ExperimentRecord) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO experiments VALUES (:experiment_id, :name, :created_at, "
                ":finished_at, :status, :config_json, :config_sha256, :dataset_sha256, "
                ":task_ids_json, :patchpilot_version, :git_revision)",
                record.model_dump(),
            )

    def finish_experiment(self, experiment_id: str, status: str, at: datetime) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE experiments SET status = ?, finished_at = ? WHERE experiment_id = ? "
                "AND status = 'running'",
                (status, at.isoformat(), experiment_id),
            )

    def experiment(self, experiment_id: str) -> ExperimentRecord:
        row = self._conn.execute(
            "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
        ).fetchone()
        if row is None:
            raise StoreError(f"No experiment {experiment_id}")
        return ExperimentRecord(**dict(row))

    def experiments(self) -> list[ExperimentRecord]:
        rows = self._conn.execute("SELECT * FROM experiments ORDER BY created_at").fetchall()
        return [ExperimentRecord(**dict(r)) for r in rows]

    # -- runs ----------------------------------------------------------------------------

    def start_run(
        self,
        *,
        run_id: str,
        experiment_id: str,
        task_id: str,
        task_split: str,
        task_kind: str,
        system: str,
        variant: str,
        repeat_index: int,
        run_config: dict[str, Any],
        at: datetime,
    ) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO runs (run_id, experiment_id, task_id, task_split, task_kind, "
                "system, variant, repeat_index, status, started_at, run_config_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                (run_id, experiment_id, task_id, task_split, task_kind, system, variant,
                 repeat_index, at.isoformat(), json.dumps(run_config, sort_keys=True)),
            )  # fmt: skip

    def finish_run(self, run_id: str, finished: FinishedRun, at: datetime) -> None:
        values: dict[str, Any] = finished.metrics.model_dump()
        values.update(
            run_id=run_id,
            status="error" if finished.error else "completed",
            finished_at=at.isoformat(),
            provider=finished.provider,
            model=finished.model,
            prompt_version=finished.prompt_version,
            termination_reason=finished.termination_reason,
            termination_detail=finished.termination_detail,
            error=finished.error,
            patch=finished.patch,
            patch_sha256=finished.patch_sha256,
            primary_failure=finished.primary_failure,
            grade_json=finished.grade_json,
            trajectory_json=finished.trajectory_json,
        )
        columns = [c for c in values if c != "run_id"]
        assignments = ", ".join(f"{c} = :{c}" for c in columns)
        with self._transaction() as db:
            updated = db.execute(
                f"UPDATE runs SET {assignments} WHERE run_id = :run_id AND status = 'running'",
                values,
            ).rowcount
            if updated != 1:
                raise StoreError(f"Run {run_id} is not a running run")
            for obs in finished.observations:
                self._insert_observation(db, run_id, obs, at)

    def fail_run(self, run_id: str, error: str, at: datetime) -> None:
        """Record an infrastructure error for a run that could not finish normally."""
        with self._transaction() as db:
            db.execute(
                "UPDATE runs SET status = 'error', error = ?, finished_at = ? "
                "WHERE run_id = ? AND status = 'running'",
                (error[:4000], at.isoformat(), run_id),
            )

    def add_observation(self, run_id: str, observation: FailureObservation, at: datetime) -> None:
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is None:
                raise StoreError(f"No run {run_id}")
            self._insert_observation(db, run_id, observation, at)

    @staticmethod
    def _insert_observation(
        db: sqlite3.Connection, run_id: str, obs: FailureObservation, at: datetime
    ) -> None:
        db.execute(
            "INSERT INTO failure_observations (run_id, category, source, evidence, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (run_id, obs.category.value, obs.source, obs.evidence, at.isoformat()),
        )

    def run_rows(self, experiment_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE experiment_id = ? "
            "ORDER BY repeat_index, task_id, variant, system",
            (experiment_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def observations(self, run_id: str) -> list[FailureObservation]:
        rows = self._conn.execute(
            "SELECT category, source, evidence FROM failure_observations WHERE run_id = ? "
            "ORDER BY id",
            (run_id,),
        ).fetchall()
        return [FailureObservation(**dict(r)) for r in rows]

    def observation_categories(self, run_id: str) -> list[str]:
        """Category names only (no evidence), for readers that must not see evidence."""
        rows = self._conn.execute(
            "SELECT DISTINCT category FROM failure_observations WHERE run_id = ? ORDER BY category",
            (run_id,),
        ).fetchall()
        return [str(r["category"]) for r in rows]

    def summaries(self, experiment_id: str) -> list[RunSummary]:
        summaries = []
        for row in self.run_rows(experiment_id):
            metrics = None
            if row["status"] in ("completed", "error") and row["resolved"] is not None:
                metrics = RunMetrics(**{c: row[c] for c in _METRIC_COLUMNS})
            summaries.append(
                RunSummary(
                    task_id=row["task_id"],
                    system=row["system"],
                    variant=row["variant"],
                    repeat_index=row["repeat_index"],
                    status=row["status"],
                    termination_reason=row["termination_reason"],
                    primary_failure=row["primary_failure"],
                    failure_categories=sorted(
                        {o.category.value for o in self.observations(row["run_id"])}
                    ),
                    metrics=metrics,
                )
            )
        return summaries
