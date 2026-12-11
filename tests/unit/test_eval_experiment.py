"""Experiment configuration, ablation variants, the evaluation runner and result storage.

End-to-end runs use the replay provider (scripted, deterministic) and
LocalPytestRunner (host pytest on the project's own synthetic tasks), so they
need neither Docker nor an API key.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from patchpilot.config import LLMConfig
from patchpilot.evaluation.experiment import (
    EvaluationRunner,
    ExperimentConfig,
    ExperimentConfigError,
    Variant,
    dataset_digest,
    load_experiment_config,
    plan_runs,
    tree_digest,
)
from patchpilot.evaluation.failures import FailureCategory, FailureObservation
from patchpilot.evaluation.metrics import aggregate
from patchpilot.evaluation.store import ResultStore, StoreError
from patchpilot.evaluation.task import load_dataset
from patchpilot.llm.replay import ReplayProvider, load_replay_script
from patchpilot.sandbox.docker_runner import TestRunnerError as RunnerError
from tests.eval_helpers import (
    DATASET,
    DEV_TASKS,
    REPLAY_DIR,
    REPO_ROOT,
    LocalPytestRunner,
    local_runner_factory,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class Providers:
    """Provider factory that keeps every replay provider, to inspect what was sent."""

    def __init__(self) -> None:
        self.made: list[tuple[LLMConfig, ReplayProvider]] = []

    def __call__(self, llm: LLMConfig) -> ReplayProvider:
        assert llm.provider == "replay" and llm.replay_script is not None
        provider = ReplayProvider(load_replay_script(llm.replay_script))
        self.made.append((llm, provider))
        return provider


class Runners:
    """Runner factory that keeps the agent's and the grader's runners apart."""

    def __init__(self, grading_error: RunnerError | None = None) -> None:
        self.agent: list[LocalPytestRunner] = []
        self.grading: list[LocalPytestRunner] = []
        self._grading_error = grading_error

    def __call__(self, _config: object, grading: bool) -> LocalPytestRunner:
        runner = LocalPytestRunner(grading=grading, error=self._grading_error if grading else None)
        (self.grading if grading else self.agent).append(runner)
        return runner


def _config(**overrides: Any) -> ExperimentConfig:
    values: dict[str, Any] = {
        "name": "unit",
        "dataset": DATASET,
        "split": "dev",
        "replay_dir": REPLAY_DIR,
        "repeats": 1,
    }
    values.update(overrides)
    return ExperimentConfig.model_validate(values)


def _run(
    tmp_path: Path,
    config: ExperimentConfig,
    *,
    providers: Callable[[LLMConfig], Any] | None = None,
    runners: Callable[[Any, bool], Any] = local_runner_factory,
) -> tuple[ResultStore, str]:
    store = ResultStore(tmp_path / "results.sqlite3")
    runner = EvaluationRunner(
        config,
        store,
        provider_factory=providers or Providers(),
        runner_factory=runners,
        now=lambda: NOW,
    )
    return store, runner.run()


# -- configuration --------------------------------------------------------------------


def test_variant_changes_one_factor_at_a_time() -> None:
    assert Variant(name="base").factor is None
    assert Variant(name="v", max_test_runs=0).factor == "max_test_runs"
    with pytest.raises(ValueError, match="one factor at a time"):
        Variant(name="v", max_test_runs=1, model="m")
    with pytest.raises(ValueError, match="one factor at a time"):
        Variant(name="v", disabled_tools=["search_code"], prompt_file=Path("p.txt"))


@pytest.mark.parametrize("tools", [[], ["run_tests"], ["submit_patch"], ["apply_edit"], ["shell"]])
def test_only_inspection_tools_can_be_disabled(tools: list[str]) -> None:
    with pytest.raises(ValueError, match="non-empty subset"):
        Variant(name="v", disabled_tools=tools)


def test_variant_applicability() -> None:
    assert Variant(name="v", model="m").applies_to("baseline")
    assert not Variant(name="v", max_test_runs=1).applies_to("baseline")
    assert not Variant(name="v", disabled_tools=["search_code"]).applies_to("baseline")
    assert Variant(name="v", disabled_tools=["search_code"]).applies_to("agent")


def test_experiment_config_validation() -> None:
    with pytest.raises(ValueError, match="unique"):
        _config(variants=[{"name": "a"}, {"name": "a"}])
    with pytest.raises(ValueError, match="must not repeat"):
        _config(systems=["agent", "agent"])
    with pytest.raises(ValueError):
        _config(repeats=0)
    with pytest.raises(ValueError):
        _config(surprise=True)


@pytest.mark.parametrize("path", sorted((REPO_ROOT / "configs" / "eval").glob("*.toml")))
def test_shipped_experiment_configs_load(path: Path) -> None:
    if path.name == "anthropic.toml":  # a PatchPilot config, not an experiment
        return
    config = load_experiment_config(path)
    assert config.variants


def test_config_file_errors(tmp_path: Path) -> None:
    with pytest.raises(ExperimentConfigError, match="not found"):
        load_experiment_config(tmp_path / "missing.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("name = [")
    with pytest.raises(ExperimentConfigError, match="not valid TOML"):
        load_experiment_config(bad)
    bad.write_text('name = "x"\nrepeats = 99\n')
    with pytest.raises(ExperimentConfigError, match="Invalid experiment config"):
        load_experiment_config(bad)


def test_plan_is_deterministic_and_skips_inapplicable_variants() -> None:
    config = _config(
        repeats=2,
        variants=[{"name": "base"}, {"name": "no-search", "disabled_tools": ["search_code"]}],
    )
    tasks = load_dataset(DATASET, split="dev")
    plans = plan_runs(config, tasks)
    assert plans == plan_runs(config, tasks)
    # Per repeat and task: base x {baseline, agent} + no-search x {agent}.
    assert len(plans) == 2 * 3 * 3
    assert not any(p.system == "baseline" and p.variant == "no-search" for p in plans)
    assert [p.repeat_index for p in plans[:9]] == [0] * 9


def test_heldout_tasks_need_explicit_opt_in(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / "r.sqlite3")
    runner = EvaluationRunner(_config(split="heldout"), store)
    with pytest.raises(ExperimentConfigError, match="Held-out tasks selected"):
        runner.select_tasks()
    allowed = EvaluationRunner(_config(split="heldout", allow_heldout=True), store)
    assert {t.task.split for t in allowed.select_tasks()} == {"heldout"}


def test_replay_needs_a_replay_dir(tmp_path: Path) -> None:
    config = _config(replay_dir=None, tasks=["syn-intervals-merge-003"], split=None)
    store, experiment_id = _run(tmp_path, config, providers=None)
    rows = store.run_rows(experiment_id)
    assert {r["status"] for r in rows} == {"error"}
    assert all("replay_dir" in r["error"] for r in rows)


# -- end-to-end (replay) --------------------------------------------------------------


@pytest.fixture(scope="module")
def smoke(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """One replay experiment over the dev tasks, shared by the assertions below."""
    tmp_path = tmp_path_factory.mktemp("smoke")
    before = {t.id: tree_digest(t.directory) for t in load_dataset(DATASET)}
    providers, runners = Providers(), Runners()
    store, experiment_id = _run(tmp_path, _config(repeats=2), providers=providers, runners=runners)
    return {
        "store": store,
        "id": experiment_id,
        "providers": providers,
        "runners": runners,
        "before": before,
        "rows": store.run_rows(experiment_id),
    }


def _row(smoke: dict[str, Any], task: str, system: str, repeat: int = 0) -> dict[str, Any]:
    (row,) = [
        r
        for r in smoke["rows"]
        if r["task_id"] == task and r["system"] == system and r["repeat_index"] == repeat
    ]
    return dict(row)


def test_e2e_every_planned_run_is_stored(smoke: dict[str, Any]) -> None:
    assert len(smoke["rows"]) == 3 * 2 * 2
    assert {r["status"] for r in smoke["rows"]} == {"completed"}
    assert len({r["run_id"] for r in smoke["rows"]}) == 12
    experiment = smoke["store"].experiment(smoke["id"])
    assert experiment.status == "completed"
    assert json.loads(experiment.task_ids_json) == sorted(DEV_TASKS)
    stored = json.loads(experiment.config_json)
    assert stored["experiment"]["repeats"] == 2
    assert stored["patchpilot"]["llm"]["provider"] == "replay"


@pytest.mark.parametrize(
    ("task", "system", "resolved", "primary"),
    [
        ("syn-intervals-merge-003", "agent", 1, None),
        ("syn-intervals-merge-003", "baseline", 1, None),
        ("syn-textkit-slugify-001", "agent", 1, None),
        ("syn-textkit-slugify-001", "baseline", 0, "incorrect_code_change"),
        ("syn-settings-parse-bool-004", "agent", 0, "regression"),
        ("syn-settings-parse-bool-004", "baseline", 0, "invalid_model_output"),
    ],
)
def test_e2e_outcomes_match_the_scripted_scenarios(
    smoke: dict[str, Any], task: str, system: str, resolved: int, primary: str | None
) -> None:
    for repeat in (0, 1):
        row = _row(smoke, task, system, repeat)
        assert row["resolved"] == resolved
        assert row["primary_failure"] == primary


def test_e2e_metrics_distinguish_unavailable_from_zero(smoke: dict[str, Any]) -> None:
    agent = _row(smoke, "syn-textkit-slugify-001", "agent")
    assert agent["tool_calls"] == 7 and agent["test_runs"] == 1
    assert agent["valid_tool_calls"] == 7 and agent["invalid_tool_calls"] == 0
    assert agent["input_tokens"] is None and agent["cost_usd"] is None  # replay has no usage
    assert agent["mean_llm_latency_s"] is not None
    baseline = _row(smoke, "syn-textkit-slugify-001", "baseline")
    assert baseline["tool_calls"] is None and baseline["test_runs"] is None
    assert baseline["steps"] == 1
    invalid = _row(smoke, "syn-settings-parse-bool-004", "baseline")
    assert invalid["patch_submitted"] == 0 and invalid["patch_valid"] is None
    assert invalid["hidden_tests_passed"] is None  # not graded, not "0 passed"


def test_e2e_run_records_configuration(smoke: dict[str, Any]) -> None:
    agent = json.loads(_row(smoke, "syn-intervals-merge-003", "agent")["run_config_json"])
    assert agent["provider"] == "replay" and agent["factor"] is None
    assert agent["tools"] == [
        "list_files", "read_file", "search_code", "run_tests", "apply_edit", "submit_patch"
    ]  # fmt: skip
    assert "limits" in agent
    baseline = json.loads(_row(smoke, "syn-intervals-merge-003", "baseline")["run_config_json"])
    assert "baseline_context_chars" in baseline and "tools" not in baseline
    row = _row(smoke, "syn-intervals-merge-003", "agent")
    assert row["prompt_version"] and row["patch_sha256"] and row["grade_json"]


def test_e2e_hidden_tests_never_reach_the_systems(smoke: dict[str, Any]) -> None:
    tasks = {t.id: t for t in load_dataset(DATASET, split="dev")}
    hidden_names = {rel for t in tasks.values() for rel in t.hidden_files}
    # 1. The agent's own test runs never saw a hidden test file.
    agent_calls = [c for r in smoke["runners"].agent for c in r.calls]
    assert agent_calls  # the agent did run tests
    for _root, _targets, files in agent_calls:
        assert not hidden_names & set(files)
    # 2. No request to the model contained hidden test names or their test code.
    for _llm, provider in smoke["providers"].made:
        sent = "".join(r.model_dump_json() for r in provider.requests)
        for task in tasks.values():
            for rel in task.hidden_files:
                assert rel not in sent
                for line in (task.hidden_dir / rel).read_text().splitlines():
                    if line.startswith("def test_"):
                        assert line not in sent
    # 3. The grader did see them, in its own copies.
    grading_calls = [c for r in smoke["runners"].grading for c in r.calls]
    assert all(hidden_names & set(files) for _root, _targets, files in grading_calls)


def test_e2e_snapshots_are_unchanged(smoke: dict[str, Any]) -> None:
    after = {t.id: tree_digest(t.directory) for t in load_dataset(DATASET)}
    assert after == smoke["before"]


def test_e2e_aggregation(smoke: dict[str, Any]) -> None:
    groups = {g.system: g for g in aggregate(smoke["store"].summaries(smoke["id"]))}
    agent, baseline = groups["agent"], groups["baseline"]
    assert (agent.resolved.numerator, agent.resolved.denominator) == (4, 6)
    assert (baseline.resolved.numerator, baseline.resolved.denominator) == (2, 6)
    assert agent.resolution_rate_across_repeats.sd == 0.0  # replay is deterministic
    assert agent.total_tokens.n == 0  # unavailable, not zero
    assert baseline.failure_observations == {
        "incorrect_code_change": 2, "invalid_model_output": 2, "no_patch_produced": 2
    }  # fmt: skip


def test_a_second_experiment_never_overwrites_the_first(tmp_path: Path) -> None:
    config = _config(tasks=["syn-intervals-merge-003"], split=None)
    store, first = _run(tmp_path, config)
    first_rows = store.run_rows(first)
    store.close()
    store, second = _run(tmp_path, config)
    assert first != second
    assert store.run_rows(first) == first_rows
    assert len(store.run_rows(second)) == len(first_rows)
    assert {e.experiment_id for e in store.experiments()} == {first, second}


# -- failures during an experiment ----------------------------------------------------


def test_infrastructure_exception_is_recorded_and_the_experiment_continues(
    tmp_path: Path,
) -> None:
    providers = Providers()

    def flaky(llm: LLMConfig) -> ReplayProvider:
        if llm.replay_script is not None and "merge" in str(llm.replay_script):
            raise RuntimeError("provider construction failed")
        return providers(llm)

    store, experiment_id = _run(tmp_path, _config(), providers=flaky)
    rows = store.run_rows(experiment_id)
    errors = [r for r in rows if r["status"] == "error"]
    assert {r["task_id"] for r in errors} == {"syn-intervals-merge-003"}
    assert all("RuntimeError: provider construction failed" in r["error"] for r in errors)
    assert sum(r["status"] == "completed" for r in rows) == 4
    assert store.experiment(experiment_id).status == "completed"
    (agent,) = [g for g in aggregate(store.summaries(experiment_id)) if g.system == "agent"]
    assert agent.errored == 1 and agent.resolved.denominator == 2  # errors are not scored


def test_grading_environment_failure_is_an_error_not_a_result(tmp_path: Path) -> None:
    runners = Runners(grading_error=RunnerError("sandbox image missing"))
    config = _config(tasks=["syn-intervals-merge-003"], split=None, systems=["baseline"])
    store, experiment_id = _run(tmp_path, config, runners=runners)
    (row,) = store.run_rows(experiment_id)
    assert row["status"] == "error"
    assert row["primary_failure"] == "environment_failure"
    assert "sandbox image missing" in row["error"]


def test_interrupt_leaves_an_incomplete_run_and_an_interrupted_experiment(
    tmp_path: Path,
) -> None:
    calls = {"n": 0}
    providers = Providers()

    def interrupt_second(llm: LLMConfig) -> ReplayProvider:
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return providers(llm)

    store = ResultStore(tmp_path / "r.sqlite3")
    runner = EvaluationRunner(_config(), store, provider_factory=interrupt_second,
                              runner_factory=local_runner_factory, now=lambda: NOW)  # fmt: skip
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    (experiment,) = store.experiments()
    assert experiment.status == "interrupted"
    rows = store.run_rows(experiment.experiment_id)
    assert sorted(r["status"] for r in rows) == ["completed", "running"]
    (group,) = [g for g in aggregate(store.summaries(experiment.experiment_id))
                if g.incomplete]  # fmt: skip
    assert group.incomplete == 1 and group.resolved.denominator == 0


def test_a_run_that_changes_the_task_snapshot_is_an_error(tmp_path: Path) -> None:
    dataset = tmp_path / "data"
    (dataset / "tasks").mkdir(parents=True)
    import shutil

    shutil.copytree(DATASET / "tasks" / "syn-intervals-merge-003",
                    dataset / "tasks" / "syn-intervals-merge-003")  # fmt: skip
    snapshot_file = dataset / "tasks" / "syn-intervals-merge-003" / "repo" / "intervals.py"

    class Tampering(LocalPytestRunner):
        def run(self, workspace: Path, targets: Any) -> Any:
            snapshot_file.write_text(snapshot_file.read_text() + "\n# changed\n")
            return super().run(workspace, targets)

    config = _config(dataset=dataset, tasks=["syn-intervals-merge-003"], split=None,
                     systems=["baseline"])  # fmt: skip
    store, experiment_id = _run(tmp_path, config, runners=lambda _c, g: Tampering(grading=g))
    (row,) = store.run_rows(experiment_id)
    assert row["status"] == "error"
    assert "snapshot" in row["error"] and "changed" in row["error"]


# -- ablations (replay) ---------------------------------------------------------------


def test_ablation_factors_are_applied(tmp_path: Path) -> None:
    config = load_experiment_config(REPO_ROOT / "configs" / "eval" / "ablation-replay.toml")
    config = config.model_copy(update={"dataset": DATASET, "replay_dir": REPLAY_DIR})
    providers = Providers()
    store, experiment_id = _run(tmp_path, config, providers=providers)
    rows = {(r["variant"], r["system"]): r for r in store.run_rows(experiment_id)}
    assert set(rows) == {("base", "baseline"), ("base", "agent"), ("no-search", "agent"),
                         ("test-runs-0", "agent"), ("test-runs-1", "agent"),
                         ("test-runs-3", "agent")}  # fmt: skip
    no_search = json.loads(rows[("no-search", "agent")]["run_config_json"])
    assert "search_code" not in no_search["tools"] and no_search["factor"] == "disabled_tools"
    assert rows[("no-search", "agent")]["invalid_tool_calls"] == 1  # the script still tries it
    no_tests = json.loads(rows[("test-runs-0", "agent")]["run_config_json"])
    assert "run_tests" not in no_tests["tools"]
    assert rows[("test-runs-0", "agent")]["test_runs"] == 0
    assert (
        json.loads(rows[("test-runs-3", "agent")]["run_config_json"])["limits"]["max_test_runs"]
        == 3
    )
    # The model was never offered a disabled tool.
    agent_tool_lists = [
        sorted(t.name for t in p.requests[0].tools) for _llm, p in providers.made if p.requests
        and p.requests[0].tools
    ]  # fmt: skip
    assert sorted(["list_files", "read_file", "run_tests", "apply_edit", "submit_patch"]) in (
        agent_tool_lists
    )


def test_prompt_variant_records_its_version(tmp_path: Path) -> None:
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("You are a careful engineer. Use the tools.")
    config = _config(tasks=["syn-intervals-merge-003"], split=None, systems=["agent"],
                     variants=[{"name": "alt-prompt", "prompt_file": str(prompt)}])  # fmt: skip
    providers = Providers()
    store, experiment_id = _run(tmp_path, config, providers=providers)
    (row,) = store.run_rows(experiment_id)
    assert row["prompt_version"].startswith("file:")
    assert providers.made[0][1].requests[0].system == prompt.read_text()


def test_model_variant_changes_only_the_model(tmp_path: Path) -> None:
    config = _config(tasks=["syn-intervals-merge-003"], split=None,
                     variants=[{"name": "other-model", "model": "some-model"}])  # fmt: skip
    providers = Providers()
    store, experiment_id = _run(tmp_path, config, providers=providers)
    assert {llm.model for llm, _p in providers.made} == {"some-model"}
    assert {r["system"] for r in store.run_rows(experiment_id)} == {"baseline", "agent"}


# -- store ----------------------------------------------------------------------------


def test_store_rejects_a_second_finish_and_duplicate_runs(tmp_path: Path) -> None:
    store, experiment_id = _run(tmp_path, _config(tasks=["syn-intervals-merge-003"], split=None,
                                                  systems=["baseline"]))  # fmt: skip
    (row,) = store.run_rows(experiment_id)
    from patchpilot.evaluation.store import FinishedRun

    with pytest.raises(StoreError, match="not a running run"):
        store.finish_run(row["run_id"], FinishedRun.model_validate(_finished_from(row)), NOW)
    with pytest.raises(sqlite3.IntegrityError):
        store.start_run(run_id="x", experiment_id=experiment_id, task_id=row["task_id"],
                        task_split="dev", task_kind="synthetic", system="baseline",
                        variant="base", repeat_index=0, run_config={}, at=NOW)  # fmt: skip
    # fail_run never touches a finished run.
    store.fail_run(row["run_id"], "late error", NOW)
    assert store.run_rows(experiment_id)[0]["status"] == "completed"


def _finished_from(row: dict[str, Any]) -> dict[str, Any]:
    from patchpilot.evaluation.metrics import RunMetrics

    return {
        "provider": "replay", "model": None, "prompt_version": "v",
        "termination_reason": "patch_submitted", "termination_detail": "", "patch": None,
        "patch_sha256": None,
        "metrics": RunMetrics(**{k: row[k] for k in RunMetrics.model_fields}),
        "observations": [], "primary_failure": None, "grade_json": "{}",
        "trajectory_json": "{}",
    }  # fmt: skip


def test_human_labels_are_added_not_replacing_automatic_ones(tmp_path: Path) -> None:
    store, experiment_id = _run(tmp_path, _config(tasks=["syn-textkit-slugify-001"], split=None,
                                                  systems=["baseline"]))  # fmt: skip
    (row,) = store.run_rows(experiment_id)
    human = FailureObservation(category=FailureCategory.INCORRECT_PROBLEM_UNDERSTANDING,
                               source="human", evidence="misread the separator rule")  # fmt: skip
    store.add_observation(row["run_id"], human, NOW)
    observations = store.observations(row["run_id"])
    assert [o.source for o in observations] == ["auto", "human"]
    with pytest.raises(StoreError, match="No run"):
        store.add_observation("missing", human, NOW)


def test_store_refuses_an_unknown_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "r.sqlite3"
    ResultStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE schema_version SET version = 99")
    with pytest.raises(StoreError, match="schema version 99"):
        ResultStore(path)


def test_dataset_digest_changes_with_task_content(tmp_path: Path) -> None:
    import shutil

    shutil.copytree(DATASET, tmp_path / "d")
    tasks = load_dataset(tmp_path / "d", split="dev")
    first = dataset_digest(tasks)
    (tasks[0].directory / "issue.md").write_text("changed issue text\n")
    assert dataset_digest(load_dataset(tmp_path / "d", split="dev")) != first
