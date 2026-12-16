"""DockerTestRunner with a fake process runner (no Docker needed)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from patchpilot.config import SandboxConfig
from patchpilot.sandbox import docker_runner as dr

JUNIT_FAIL = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="0" failures="1" skipped="0" tests="2">
<testcase classname="test_calculator" name="test_add">
<failure message="assert -1 == 5&#10;more">x</failure></testcase>
<testcase classname="test_calculator" name="test_multiply"/>
</testsuite></testsuites>"""


IMAGE_ID = "sha256:" + "ab" * 32
SECURE_DAEMON = '["name=seccomp,profile=builtin"]'


def _proc(exit_code: int, output: str) -> dr.ProcessResult:
    return dr.ProcessResult(exit_code=exit_code, output=output, timed_out=False, truncated=False)


class FakeProcesses:
    """Records argv/env; answers `info`, `image inspect`, `run` and `kill` from scripted values."""

    def __init__(
        self,
        *,
        run_result: dr.ProcessResult,
        junit: bytes | None = None,
        inspect_exit: int = 0,
        inspect_output: str = IMAGE_ID,
        info: dr.ProcessResult | None = None,
    ) -> None:
        self.run_result = run_result
        self.junit = junit
        self.inspect_exit = inspect_exit
        self.inspect_output = inspect_output
        self.info = info if info is not None else _proc(0, SECURE_DAEMON)
        self.calls: list[tuple[list[str], float, dict[str, str]]] = []

    def __call__(self, argv: list[str], timeout: float, env: dict[str, str]) -> dr.ProcessResult:
        self.calls.append((argv, timeout, env))
        if argv[1] == "info":
            return self.info
        if argv[1:3] == ["image", "inspect"]:
            output = self.inspect_output if self.inspect_exit == 0 else "no such image"
            return _proc(self.inspect_exit, output)
        if argv[1] == "kill":
            return dr.ProcessResult(exit_code=0, output="", timed_out=False, truncated=False)
        assert argv[1] == "run"
        if self.junit is not None:
            mount = next(a for a in argv if a.endswith(f"target={dr.CONTAINER_OUTPUT}"))
            out_dir = Path(mount.split("source=", 1)[1].split(",", 1)[0])
            (out_dir / dr.JUNIT_FILENAME).write_bytes(self.junit)
        return self.run_result

    def run_argv(self) -> list[str]:
        return next(a for a, _, _ in self.calls if a[1] == "run")


def _result(exit_code: int | None, *, timed_out: bool = False) -> dr.ProcessResult:
    return dr.ProcessResult(
        exit_code=exit_code, output="tail of output", timed_out=timed_out, truncated=False
    )


def _runner(fake: FakeProcesses, **config: object) -> dr.DockerTestRunner:
    return dr.DockerTestRunner(
        SandboxConfig.model_validate(config), process_runner=fake, which=lambda _: "/usr/bin/docker"
    )


def _flag_value(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_command_has_fixed_isolation_flags(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0), junit=JUNIT_FAIL)
    _runner(fake, cpus=0.5, memory_mb=256, pids_limit=64).run(tmp_path, ["test_x.py::test_a"])
    argv = fake.run_argv()
    assert _flag_value(argv, "--network") == ["none"]
    assert _flag_value(argv, "--pull") == ["never"]
    assert _flag_value(argv, "--cap-drop") == ["ALL"]
    assert _flag_value(argv, "--security-opt") == ["no-new-privileges"]
    assert _flag_value(argv, "--user") == ["65534:65534"]
    assert _flag_value(argv, "--cpus") == ["0.5"]
    assert _flag_value(argv, "--memory") == ["256m"]
    assert _flag_value(argv, "--memory-swap") == ["256m"]
    assert _flag_value(argv, "--pids-limit") == ["64"]
    assert "--read-only" in argv
    assert "--rm" in argv
    assert "--privileged" not in argv
    mounts = _flag_value(argv, "--mount")
    assert mounts[0] == f"type=bind,source={tmp_path},target=/workspace,readonly"
    assert len(mounts) == 2  # workspace (read-only) and the private output dir only
    # The command is fixed: pytest with fixed options, then the validated targets.
    # The image is pinned by the ID checked in preflight, not referenced by its tag.
    assert "patchpilot-sandbox:py3.12" not in argv
    image_index = argv.index(IMAGE_ID)
    assert argv[image_index + 1 : image_index + 4] == ["python", "-m", "pytest"]
    assert argv[-1] == "test_x.py::test_a"


def test_no_host_environment_reaches_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-secret")
    fake = FakeProcesses(run_result=_result(0), junit=JUNIT_FAIL)
    _runner(fake).run(tmp_path, [])
    argv = fake.run_argv()
    assert _flag_value(argv, "--env") == ["PYTHONDONTWRITEBYTECODE=1", "HOME=/tmp"]
    assert "--env-file" not in argv
    joined = " ".join(argv)
    for secret in ("sk-ant", "aws-secret", "ghp-secret"):
        assert secret not in joined
    # The docker CLI process itself only gets an allow-listed environment.
    for _, _, env in fake.calls:
        assert set(env) <= set(dr._DOCKER_CLI_ENV_KEYS)
        assert "ANTHROPIC_API_KEY" not in env


@pytest.mark.parametrize(
    ("exit_code", "status"),
    [
        (0, dr.TestStatus.PASSED),
        (1, dr.TestStatus.FAILED),
        (5, dr.TestStatus.NO_TESTS),
        (2, dr.TestStatus.ERROR),
        (4, dr.TestStatus.ERROR),
        (137, dr.TestStatus.ERROR),
    ],
)
def test_exit_codes_map_to_status(tmp_path: Path, exit_code: int, status: dr.TestStatus) -> None:
    result = _runner(FakeProcesses(run_result=_result(exit_code))).run(tmp_path, [])
    assert result.status is status
    assert result.exit_code == exit_code
    if exit_code == 137:
        assert "memory limit" in result.note


def test_junit_report_is_parsed(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(1), junit=JUNIT_FAIL)
    result = _runner(fake).run(tmp_path, [])
    assert result.status is dr.TestStatus.FAILED
    assert result.counts == dr.TestCounts(total=2, passed=1, failed=1, errors=0, skipped=0)
    assert result.failing_tests == ["test_calculator::test_add - assert -1 == 5"]


def test_timeout_kills_the_container(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(None, timed_out=True))
    result = _runner(fake, test_timeout_s=7).run(tmp_path, [])
    assert result.status is dr.TestStatus.TIMEOUT
    assert result.exit_code is None
    run_argv, run_timeout, _ = next(c for c in fake.calls if c[0][1] == "run")
    assert run_timeout == 7
    name = _flag_value(run_argv, "--name")[0]
    assert ["docker", "kill", name] in [c[0] for c in fake.calls]


def test_output_dir_is_removed_after_run(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0), junit=JUNIT_FAIL)
    _runner(fake).run(tmp_path, [])
    mount = _flag_value(fake.run_argv(), "--mount")[1]
    out_dir = Path(mount.split("source=", 1)[1].split(",", 1)[0])
    assert not out_dir.exists()
    assert not out_dir.parent.exists()


def test_docker_run_failure_is_an_environment_error(tmp_path: Path) -> None:
    with pytest.raises(dr.TestRunnerError, match="docker run failed"):
        _runner(FakeProcesses(run_result=_result(125))).run(tmp_path, [])


def test_missing_image_fails_preflight(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0), inspect_exit=1)
    with pytest.raises(dr.TestRunnerError, match=r"build_images\.sh"):
        _runner(fake).run(tmp_path, [])
    assert all(c[0][1] != "run" for c in fake.calls)


def test_missing_docker_cli_fails_preflight(tmp_path: Path) -> None:
    runner = dr.DockerTestRunner(
        SandboxConfig(), process_runner=FakeProcesses(run_result=_result(0)), which=lambda _: None
    )
    with pytest.raises(dr.TestRunnerError, match="not found"):
        runner.run(tmp_path, [])


def test_preflight_runs_once(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0))
    runner = _runner(fake)
    runner.run(tmp_path, [])
    runner.run(tmp_path, [])
    assert sum(1 for c in fake.calls if c[0][1] == "image") == 1


@pytest.mark.parametrize("bad", ["/tmp/a,b", "/tmp/a=b"])
def test_mount_option_injection_is_refused(bad: str) -> None:
    runner = _runner(FakeProcesses(run_result=_result(0)))
    with pytest.raises(dr.TestRunnerError, match="Unsupported characters"):
        runner.build_command(Path(bad), Path("/tmp/out"), "name", [])


# -- read_junit: the report is written by untrusted code ----------------------------------


def test_read_junit_missing(tmp_path: Path) -> None:
    counts, failing, note = dr.read_junit(tmp_path / "missing.xml")
    assert (counts, failing) == (None, [])
    assert "No JUnit report" in note


def test_read_junit_refuses_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "real.xml"
    target.write_bytes(JUNIT_FAIL)
    link = tmp_path / "junit.xml"
    os.symlink(target, link)
    counts, _, note = dr.read_junit(link)
    assert counts is None
    assert "safely" in note


def test_read_junit_refuses_oversized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dr, "MAX_JUNIT_BYTES", 10)
    path = tmp_path / "junit.xml"
    path.write_bytes(JUNIT_FAIL)
    counts, _, note = dr.read_junit(path)
    assert counts is None
    assert "too large" in note


@pytest.mark.parametrize(
    "content",
    [b"not xml", b'<testsuite tests="abc"/>', b'<testsuite tests="1" failures="-3"/>'],
)
def test_read_junit_survives_malformed_reports(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "junit.xml"
    path.write_bytes(content)
    counts, failing, note = dr.read_junit(path)
    assert counts is None
    assert failing == []
    assert note


def test_run_capped_keeps_only_the_tail_and_enforces_timeout() -> None:
    script = "import sys; sys.stdout.write('a' * 200000 + 'END')"
    result = dr.run_capped(["python3", "-c", script], 30, {"PATH": os.environ["PATH"]})
    assert result.exit_code == 0
    assert result.truncated is True
    assert result.output.endswith("END")
    assert len(result.output.encode()) <= dr.MAX_OUTPUT_BYTES
    slow = dr.run_capped(
        ["python3", "-c", "import time; time.sleep(30)"], 0.5, {"PATH": os.environ["PATH"]}
    )
    assert slow.timed_out is True
    assert slow.exit_code is None


# -- Phase 3 hardening -----------------------------------------------------------------------


def test_command_has_phase3_hardening_flags(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0), junit=JUNIT_FAIL)
    _runner(fake).run(tmp_path, [])
    argv = fake.run_argv()
    assert _flag_value(argv, "--log-driver") == ["none"]
    assert _flag_value(argv, "--ipc") == ["private"]
    assert _flag_value(argv, "--cgroupns") == ["private"]
    assert _flag_value(argv, "--ulimit") == ["core=0", "nofile=1024:1024"]
    assert _flag_value(argv, "--tmpfs") == ["/tmp:rw,nosuid,nodev,noexec,size=64m"]
    # Nothing that would widen the container's privileges is ever present.
    for forbidden in (
        "--privileged",
        "--cap-add",
        "--device",
        "--volume",
        "-v",
        "--pid",
        "--userns",
        "--env-file",
        "--add-host",
        "--dns",
        "--entrypoint",
    ):
        assert forbidden not in argv
    assert not any(a.startswith(("--security-opt=seccomp", "--network=")) for a in argv)
    assert _flag_value(argv, "--security-opt") == ["no-new-privileges"]


def test_only_two_mounts_and_only_the_output_dir_is_writable(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0))
    _runner(fake).run(tmp_path, [])
    mounts = _flag_value(fake.run_argv(), "--mount")
    assert len(mounts) == 2
    assert mounts[0].endswith(",readonly")
    assert mounts[1].endswith(f"target={dr.CONTAINER_OUTPUT}")
    out_dir = Path(mounts[1].split("source=", 1)[1].split(",", 1)[0])
    assert not out_dir.is_relative_to(tmp_path)  # never inside the workspace


@pytest.mark.parametrize(
    "info",
    [
        _proc(0, '["name=apparmor"]'),
        _proc(0, '["name=seccomp,profile=unconfined"]'),
        _proc(0, "[]"),
        _proc(0, "not json"),
        _proc(0, '{"name": "seccomp"}'),
        _proc(1, "Cannot connect to the Docker daemon"),
    ],
)
def test_daemon_without_seccomp_or_unreachable_is_refused(
    tmp_path: Path, info: dr.ProcessResult
) -> None:
    fake = FakeProcesses(run_result=_result(0), info=info)
    with pytest.raises(dr.TestRunnerError):
        _runner(fake).run(tmp_path, [])
    assert all(c[0][1] != "run" for c in fake.calls)


@pytest.mark.parametrize(
    "options",
    ['["name=seccomp,profile=builtin"]', '["name=apparmor","name=seccomp,profile=default"]'],
)
def test_daemon_with_seccomp_is_accepted(options: str) -> None:
    dr.check_daemon_security(options)


@pytest.mark.parametrize(
    "output", ["", "patchpilot-sandbox:py3.12", "sha256:xyz", "sha256:" + "a" * 63]
)
def test_unexpected_image_id_is_refused(tmp_path: Path, output: str) -> None:
    fake = FakeProcesses(run_result=_result(0), inspect_output=output)
    with pytest.raises(dr.TestRunnerError, match="not available"):
        _runner(fake).run(tmp_path, [])
    assert all(c[0][1] != "run" for c in fake.calls)


# -- Phase 4: per-test outcomes and the grading option allow-list ---------------------

JUNIT_MIXED = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="1" skipped="1" tests="5">
<testcase classname="tests.test_x" name="test_ok"/>
<testcase classname="tests.test_x" name="test_bad"><failure message="boom">x</failure></testcase>
<testcase classname="tests.test_x.TestK" name="test_p[1]"><skipped message="s"/></testcase>
<testcase classname="tests.test_x" name="test_err"><error message="e">x</error></testcase>
<testcase classname="tests.test_x" name="test_bad"/>
</testsuite></testsuites>"""


def test_per_test_outcomes_are_reported(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(1), junit=JUNIT_MIXED)
    result = _runner(fake).run(tmp_path, [])
    assert result.test_outcomes == {
        "tests.test_x::test_ok": "passed",
        # Reported twice (failed, then passed): the worse outcome is kept.
        "tests.test_x::test_bad": "failed",
        "tests.test_x.TestK::test_p[1]": "skipped",
        "tests.test_x::test_err": "error",
    }
    assert "more than once" in result.note


def test_outcomes_are_not_passed_to_the_model(tmp_path: Path) -> None:
    from patchpilot.sandbox.workspace import Workspace
    from patchpilot.tools.registry import build_registry
    from tests.helpers import make_context

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    ws = Workspace.create(tmp_path / "src")
    try:
        fake = FakeProcesses(run_result=_result(1), junit=JUNIT_MIXED)
        ctx = make_context(ws)
        ctx.test_runner = _runner(fake)
        registry = build_registry({"run_tests"})
        from patchpilot.tools.run_tests import RunTestsInput

        execution = registry.execute(registry.bind("c", "run_tests", RunTestsInput()), ctx)
        assert execution.output is not None
        assert "test_outcomes" not in execution.output
        assert "tests.test_x::test_ok" not in execution.to_result_block().content
    finally:
        ws.cleanup()


def test_grading_option_is_inserted_before_targets(tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0), junit=JUNIT_FAIL)
    runner = dr.DockerTestRunner(
        SandboxConfig(), process_runner=fake, which=lambda _: "/usr/bin/docker",
        pytest_options=["--continue-on-collection-errors"],
    )  # fmt: skip
    runner.run(tmp_path, ["test_x.py::test_a"])
    argv = fake.run_argv()
    assert argv[-2:] == ["--continue-on-collection-errors", "test_x.py::test_a"]


@pytest.mark.parametrize(
    "option",
    ["-p", "--rootdir=/", "-o", "--confcutdir=/", "--continue-on-collection-errors=1", "-x"],
)
def test_only_allow_listed_pytest_options(option: str) -> None:
    with pytest.raises(ValueError, match="unsupported pytest option"):
        dr.DockerTestRunner(SandboxConfig(), pytest_options=[option])


# -- extra labels (web worker) ------------------------------------------------------------


def test_extra_labels_are_added_and_change_nothing_else() -> None:
    plain = dr.DockerTestRunner(SandboxConfig())
    labelled = dr.DockerTestRunner(
        SandboxConfig(), labels={"patchpilot.web-job": "0123456789abcdef0123456789abcdef"}
    )
    args = (Path("/tmp/ws"), Path("/tmp/out"), "patchpilot-test-x", ["t.py"])
    without, with_label = plain.build_command(*args), labelled.build_command(*args)
    extra = ["--label", "patchpilot.web-job=0123456789abcdef0123456789abcdef"]
    position = with_label.index(extra[1]) - 1
    assert with_label[position : position + 2] == extra
    assert with_label[:position] + with_label[position + 2 :] == without


@pytest.mark.parametrize(
    "labels",
    [
        {"other.key": "x"},
        {"patchpilot": "x"},
        {"patchpilot.web-job": "x,y"},
        {"patchpilot.web-job": "--privileged"},
        {"patchpilot.web-job": "a b"},
        {"patchpilot.web-job": ""},
        {"patchpilot.web-job": "x" * 65},
        {"patchpilot.Web": "x"},
    ],
)
def test_unsafe_labels_are_refused(labels: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="unsupported container label"):
        dr.DockerTestRunner(SandboxConfig(), labels=labels)
