"""Experiment configuration and the evaluation runner.

One experiment = tasks x variants x systems x repeats. Each combination is one
run:

  1. copy the task's snapshot into a fresh private workspace (no hidden tests);
  2. run the system (single-pass baseline or the iterative agent) on it;
  3. throw the workspace away; grade the submitted patch on a *new* copy with
     the hidden tests (grader.py);
  4. check the original snapshot is byte-for-byte unchanged;
  5. compute metrics, classify failures, store the run.

Ablation variants change exactly one factor relative to the base configuration
(validated), so any difference between variants can be attributed to it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tomllib
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from patchpilot import __version__
from patchpilot.agent.loop import AgentRunner
from patchpilot.agent.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from patchpilot.agent.result import AgentResult, AgentTask
from patchpilot.config import ConfigError, LLMConfig, PatchPilotConfig, load_config
from patchpilot.evaluation.baseline import DEFAULT_CONTEXT_CHARS, BaselineRunner
from patchpilot.evaluation.failures import classify, primary
from patchpilot.evaluation.grader import GradeResult, grade
from patchpilot.evaluation.metrics import compute_metrics
from patchpilot.evaluation.store import ExperimentRecord, FinishedRun, ResultStore
from patchpilot.evaluation.task import LoadedTask, load_dataset
from patchpilot.llm.base import LLMProvider
from patchpilot.llm.factory import create_provider
from patchpilot.llm.pricing import PriceTable
from patchpilot.observability.tracing import span
from patchpilot.sandbox.docker_runner import DockerTestRunner, TestRunner
from patchpilot.sandbox.patch import validate_patch
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import ToolContext
from patchpilot.tools.registry import APPROVED_TOOL_NAMES, build_registry

logger = logging.getLogger(__name__)

SystemName = Literal["baseline", "agent"]
GRADING_PYTEST_OPTIONS = ("--continue-on-collection-errors",)
# Tools an ablation may switch off. run_tests is controlled by max_test_runs;
# apply_edit and submit_patch are needed to produce any patch at all.
ABLATABLE_TOOLS = frozenset({"list_files", "read_file", "search_code"})
_FACTORS = ("disabled_tools", "max_test_runs", "model", "prompt_file")


class ExperimentConfigError(Exception):
    pass


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Variant(_Model):
    """A named configuration. A variant sets at most ONE factor (the base sets none)."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    disabled_tools: list[str] | None = None
    # Number of run_tests calls the agent may make. 0 removes the tool entirely.
    max_test_runs: int | None = Field(default=None, ge=0, le=20)
    model: str | None = Field(default=None, min_length=1)
    prompt_file: Path | None = None

    @model_validator(mode="after")
    def _one_factor(self) -> Variant:
        set_factors = [f for f in _FACTORS if getattr(self, f) is not None]
        if len(set_factors) > 1:
            raise ValueError(
                f"variant {self.name!r} changes {set_factors}; change one factor at a time"
            )
        if self.disabled_tools is not None:
            bad = set(self.disabled_tools) - ABLATABLE_TOOLS
            if bad or not self.disabled_tools:
                raise ValueError(
                    f"disabled_tools must be a non-empty subset of {sorted(ABLATABLE_TOOLS)}"
                )
        return self

    @property
    def factor(self) -> str | None:
        return next((f for f in _FACTORS if getattr(self, f) is not None), None)

    def applies_to(self, system: SystemName) -> bool:
        # Tool, test-feedback and agent-prompt factors do not exist for the baseline.
        return system == "agent" or self.factor in (None, "model")


class ExperimentConfig(_Model):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}$")
    description: str = ""
    dataset: Path = Path("evaluation_data")
    tasks: list[str] | None = None
    split: Literal["dev", "heldout"] | None = None
    # Held-out tasks are for final measurements only; selecting them is explicit.
    allow_heldout: bool = False
    systems: list[SystemName] = Field(default=["baseline", "agent"], min_length=1)
    repeats: int = Field(default=1, ge=1, le=10)
    patchpilot_config: Path | None = None
    replay_dir: Path | None = None
    baseline_context_chars: int = Field(default=DEFAULT_CONTEXT_CHARS, ge=1000, le=400_000)
    variants: list[Variant] = Field(default_factory=lambda: [Variant(name="base")])

    @model_validator(mode="after")
    def _check(self) -> ExperimentConfig:
        names = [v.name for v in self.variants]
        if len(set(names)) != len(names):
            raise ValueError("variant names must be unique")
        if len(set(self.systems)) != len(self.systems):
            raise ValueError("systems must not repeat")
        return self


def load_experiment_config(path: Path) -> ExperimentConfig:
    try:
        with path.open("rb") as handle:
            return ExperimentConfig.model_validate(tomllib.load(handle))
    except FileNotFoundError as exc:
        raise ExperimentConfigError(f"Experiment config not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ExperimentConfigError(f"{path} is not valid TOML: {exc}") from exc
    except ValidationError as exc:
        raise ExperimentConfigError(f"Invalid experiment config {path}:\n{exc}") from exc


class RunPlan(_Model):
    task_id: str
    system: SystemName
    variant: str
    repeat_index: int


def plan_runs(config: ExperimentConfig, tasks: list[LoadedTask]) -> list[RunPlan]:
    """Deterministic order: repeat, then task, then variant, then system."""
    plans = []
    for repeat in range(config.repeats):
        for task in tasks:
            for variant in config.variants:
                for system in config.systems:
                    if variant.applies_to(system):
                        plans.append(
                            RunPlan(task_id=task.id, system=system, variant=variant.name,
                                    repeat_index=repeat)
                        )  # fmt: skip
    return plans


ProviderFactory = Callable[[LLMConfig], LLMProvider]
RunnerFactory = Callable[[PatchPilotConfig, bool], TestRunner]  # (config, grading)


def docker_runner_factory(config: PatchPilotConfig, grading: bool) -> TestRunner:
    options = GRADING_PYTEST_OPTIONS if grading else ()
    return DockerTestRunner(config.sandbox, pytest_options=options)


class EvaluationRunner:
    def __init__(
        self,
        config: ExperimentConfig,
        store: ResultStore,
        *,
        provider_factory: ProviderFactory = create_provider,
        runner_factory: RunnerFactory = docker_runner_factory,
        price_table: PriceTable | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        on_run: Callable[[RunPlan, str], None] | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._provider_factory = provider_factory
        self._runner_factory = runner_factory
        self._prices = price_table if price_table is not None else PriceTable()
        self._now = now
        self._on_run = on_run
        try:
            self._base = load_config(config.patchpilot_config)
        except ConfigError as exc:
            raise ExperimentConfigError(str(exc)) from exc
        self._variants = {v.name: v for v in config.variants}

    def select_tasks(self) -> list[LoadedTask]:
        cfg = self._config
        tasks = load_dataset(cfg.dataset, task_ids=cfg.tasks, split=cfg.split)
        if not tasks:
            raise ExperimentConfigError("The selection contains no tasks")
        heldout = [t.id for t in tasks if t.task.split == "heldout"]
        if heldout and not cfg.allow_heldout:
            raise ExperimentConfigError(
                f"Held-out tasks selected ({', '.join(heldout)}); set allow_heldout = true "
                "only for final measurements, never while tuning prompts or settings"
            )
        return tasks

    def run(self) -> str:
        tasks = self.select_tasks()
        by_id = {t.id: t for t in tasks}
        plans = plan_runs(self._config, tasks)
        agent_runner = self._runner_factory(self._base, False)
        grading_runner = self._runner_factory(self._base, True)
        experiment_id = uuid.uuid4().hex
        config_json = self._config.model_dump_json()
        self._store.create_experiment(
            ExperimentRecord(
                experiment_id=experiment_id,
                name=self._config.name,
                created_at=self._now().isoformat(),
                finished_at=None,
                status="running",
                config_json=json.dumps(
                    {
                        "experiment": json.loads(config_json),
                        "patchpilot": self._base.model_dump(mode="json"),
                    },
                    sort_keys=True,
                ),
                config_sha256=hashlib.sha256(config_json.encode()).hexdigest(),
                dataset_sha256=dataset_digest(tasks),
                task_ids_json=json.dumps([t.id for t in tasks]),
                patchpilot_version=__version__,
                git_revision=git_revision(),
            )
        )
        logger.info("Experiment %s: %d runs planned", experiment_id, len(plans))
        status = "interrupted"
        with span(
            "patchpilot.eval.experiment",
            {
                "patchpilot.eval.experiment_id": experiment_id,
                "patchpilot.eval.experiment_name": self._config.name,
                "patchpilot.eval.planned_runs": len(plans),
                "patchpilot.eval.tasks": len(tasks),
            },
        ) as experiment_span:
            try:
                for plan in plans:
                    self._run_one(experiment_id, plan, by_id[plan.task_id], agent_runner,
                                  grading_runner)  # fmt: skip
                status = "completed"
            finally:
                experiment_span.set({"patchpilot.eval.status": status})
                self._store.finish_experiment(experiment_id, status, self._now())
        return experiment_id

    # -- one run -------------------------------------------------------------------------

    def _run_one(
        self,
        experiment_id: str,
        plan: RunPlan,
        task: LoadedTask,
        agent_runner: TestRunner,
        grading_runner: TestRunner,
    ) -> None:
        variant = self._variants[plan.variant]
        run_id = uuid.uuid4().hex
        run_config = self._run_config(plan.system, variant)
        self._store.start_run(
            run_id=run_id, experiment_id=experiment_id, task_id=task.id,
            task_split=task.task.split, task_kind=task.task.provenance.kind,
            system=plan.system, variant=variant.name, repeat_index=plan.repeat_index,
            run_config=run_config, at=self._now(),
        )  # fmt: skip
        with span(
            "patchpilot.eval.run",
            {
                "patchpilot.eval.run_id": run_id,
                "patchpilot.eval.experiment_id": experiment_id,
                "patchpilot.task_id": task.id,
                "patchpilot.eval.system": plan.system,
                "patchpilot.eval.variant": variant.name,
                "patchpilot.eval.repeat_index": plan.repeat_index,
            },
        ) as run_span:
            try:
                finished = self._execute(task, plan, variant, agent_runner, grading_runner)
            except Exception as exc:  # an infrastructure problem, not a system failure
                logger.exception("Run %s (%s/%s) failed", run_id, task.id, plan.system)
                self._store.fail_run(run_id, f"{type(exc).__name__}: {exc}", self._now())
                run_span.record_exception(exc)
                outcome = "error"
            # Ctrl-C (KeyboardInterrupt) is not caught: the row stays 'running' and
            # reports show it as incomplete, never as a result.
            else:
                self._store.finish_run(run_id, finished, self._now())
                outcome = "error" if finished.error else (
                    "resolved" if finished.metrics.resolved else "unresolved"
                )  # fmt: skip
                run_span.set({"patchpilot.eval.primary_failure": finished.primary_failure})
                if finished.error:
                    run_span.fail("environment_failure", finished.error)
            run_span.set({"patchpilot.eval.outcome": outcome})
        if self._on_run is not None:
            self._on_run(plan, outcome)

    def _execute(
        self,
        task: LoadedTask,
        plan: RunPlan,
        variant: Variant,
        agent_runner: TestRunner,
        grading_runner: TestRunner,
    ) -> FinishedRun:
        before = tree_digest(task.repo)
        provider = self._provider(task, plan, variant)
        workspace = Workspace.create(task.repo)
        try:
            ctx = ToolContext(
                workspace=workspace, test_runner=agent_runner, rg_binary=shutil.which("rg")
            )
            result = self._run_system(plan.system, variant, provider, task, ctx)
        finally:
            workspace.cleanup()
        patch = result.submission.patch if result.submission is not None else None
        graded = grade(task, patch, grading_runner)
        if tree_digest(task.repo) != before:
            raise RuntimeError(f"The snapshot of task {task.id} changed during the run")
        reference_files = (
            validate_patch(task.reference_patch).paths if task.reference_patch else None
        )
        observations = classify(plan.system, result, graded, reference_files)
        env_error = next(
            (o.evidence for o in observations if o.category.value == "environment_failure"), None
        )
        return FinishedRun(
            provider=result.provider,
            model=result.model,
            prompt_version=result.prompt_version,
            termination_reason=result.termination_reason.value,
            termination_detail=result.termination_detail,
            patch=patch,
            patch_sha256=result.submission.patch_sha256 if result.submission else None,
            metrics=compute_metrics(plan.system, result, graded),
            observations=observations,
            primary_failure=(p.value if (p := primary(observations)) else None),
            grade_json=_grade_json(graded),
            trajectory_json=result.model_dump_json(),
            error=f"environment failure: {env_error}" if env_error else None,
        )

    def _run_system(
        self,
        system: SystemName,
        variant: Variant,
        provider: LLMProvider,
        task: LoadedTask,
        ctx: ToolContext,
    ) -> AgentResult:
        if system == "baseline":
            runner = BaselineRunner(
                provider,
                price_table=self._prices,
                context_chars=self._config.baseline_context_chars,
            )
            return runner.run(task.id, task.issue, ctx)
        limits = self._base.agent
        if variant.max_test_runs:
            limits = limits.model_copy(update={"max_test_runs": variant.max_test_runs})
        prompt, version = SYSTEM_PROMPT, PROMPT_VERSION
        if variant.prompt_file is not None:
            prompt = variant.prompt_file.read_text(encoding="utf-8")
            version = "file:" + hashlib.sha256(prompt.encode()).hexdigest()[:12]
        agent = AgentRunner(
            provider,
            build_registry(self._enabled_tools(variant)),
            limits,
            price_table=self._prices,
            system_prompt=prompt,
            prompt_version=version,
        )
        return agent.run(AgentTask(task_id=task.id, issue=task.issue), ctx)

    @staticmethod
    def _enabled_tools(variant: Variant) -> list[str]:
        disabled = set(variant.disabled_tools or ())
        if variant.max_test_runs == 0:
            disabled.add("run_tests")
        return [name for name in APPROVED_TOOL_NAMES if name not in disabled]

    def _llm_config(self, variant: Variant) -> LLMConfig:
        llm = self._base.llm
        if variant.model is not None:
            llm = llm.model_copy(update={"model": variant.model})
        return llm

    def _provider(self, task: LoadedTask, plan: RunPlan, variant: Variant) -> LLMProvider:
        llm = self._llm_config(variant)
        if llm.provider == "replay":
            llm = llm.model_copy(update={"replay_script": self._replay_script(task, plan)})
        return self._provider_factory(llm)

    def _replay_script(self, task: LoadedTask, plan: RunPlan) -> Path:
        if self._config.replay_dir is None:
            raise ExperimentConfigError("The replay provider needs replay_dir in the experiment")
        folder = self._config.replay_dir / task.id
        for name in (f"{plan.system}.{plan.variant}.json", f"{plan.system}.json"):
            if (folder / name).is_file():
                return folder / name
        raise ExperimentConfigError(f"No replay script for {task.id}/{plan.system} in {folder}")

    def _run_config(self, system: SystemName, variant: Variant) -> dict[str, Any]:
        llm = self._llm_config(variant)
        config: dict[str, Any] = {
            "system": system,
            "variant": variant.model_dump(mode="json", exclude_none=True),
            "factor": variant.factor,
            "provider": llm.provider,
            "model": llm.model,
            "max_output_tokens": llm.max_output_tokens,
            "temperature": llm.temperature,
            "effort": llm.effort,
        }
        if system == "agent":
            config["tools"] = self._enabled_tools(variant)
            limits = self._base.agent.model_dump()
            if variant.max_test_runs:
                limits["max_test_runs"] = variant.max_test_runs
            config["limits"] = limits
        else:
            config["baseline_context_chars"] = self._config.baseline_context_chars
        return config


def _grade_json(graded: GradeResult) -> str:
    data = graded.model_dump(mode="json")
    data.update(resolved=graded.resolved, regression=graded.regression)
    return json.dumps(data, sort_keys=True)


def tree_digest(root: Path) -> str:
    """SHA-256 over every path, file mode, symlink target and file content under root."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if "__pycache__" in path.parts:
            continue
        info = path.lstat()
        digest.update(f"{rel}\0{info.st_mode:o}\0".encode())
        if path.is_symlink():
            digest.update(os.readlink(path).encode())
        elif path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def dataset_digest(tasks: list[LoadedTask]) -> str:
    """Identifies the exact task files used, so results can be tied to a dataset version."""
    digest = hashlib.sha256()
    for task in sorted(tasks, key=lambda t: t.id):
        digest.update(f"{task.id}\0{tree_digest(task.directory)}\0".encode())
    return digest.hexdigest()


def git_revision() -> str | None:
    """Commit of the PatchPilot checkout (with '+dirty' if it has changes), if known."""
    root = Path(__file__).resolve().parents[3]
    env = {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}  # fmt: skip
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, env=env,
                              capture_output=True, text=True, timeout=10, check=True)  # fmt: skip
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"],
                               cwd=root, env=env, capture_output=True, text=True, timeout=30,
                               check=True)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return head.stdout.strip() + ("+dirty" if dirty.stdout.strip() else "")
