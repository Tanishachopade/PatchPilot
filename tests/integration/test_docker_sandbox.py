"""Real Docker tests. Skipped when Docker or the sandbox image is unavailable,
unless PATCHPILOT_REQUIRE_DOCKER=1 (set in CI), in which case they fail instead."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from patchpilot.config import SandboxConfig
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace

pytestmark = pytest.mark.docker
IMAGE = SandboxConfig().image


def _docker_ready() -> str | None:
    if shutil.which("docker") is None:
        return "docker CLI not installed"
    probe = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, check=False)
    if probe.returncode != 0:
        return f"Docker daemon not reachable or image {IMAGE} missing (run scripts/build_images.sh)"
    return None


@pytest.fixture(scope="module")
def docker_available() -> None:
    reason = _docker_ready()
    if reason is not None:
        if os.environ.get("PATCHPILOT_REQUIRE_DOCKER") == "1":
            pytest.fail(f"PATCHPILOT_REQUIRE_DOCKER=1 but {reason}")
        pytest.skip(reason)


@pytest.fixture
def docker_runner(docker_available: None) -> dr.DockerTestRunner:
    return dr.DockerTestRunner(SandboxConfig(test_timeout_s=60, memory_mb=256))


def _write_test(ws: Workspace, body: str) -> None:
    (ws.root / "test_probe.py").write_text(body)


def test_sample_repo_fails_then_passes_after_fix(
    docker_runner: dr.DockerTestRunner, workspace: Workspace
) -> None:
    before = docker_runner.run(workspace.root, [])
    assert before.status is dr.TestStatus.FAILED
    assert before.counts == dr.TestCounts(total=2, passed=1, failed=1, errors=0, skipped=0)
    assert before.failing_tests[0].startswith("test_calculator::test_add")
    calc = workspace.root / "calculator.py"
    calc.write_text(calc.read_text().replace("return a - b", "return a + b"))
    after = docker_runner.run(workspace.root, ["test_calculator.py::test_add"])
    assert after.status is dr.TestStatus.PASSED
    assert after.counts is not None and after.counts.total == 1


def test_container_has_no_network(docker_runner: dr.DockerTestRunner, workspace: Workspace) -> None:
    _write_test(
        workspace,
        """
import socket, pytest

def test_no_network():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 53), timeout=3)
    assert [n for _, n in socket.if_nameindex()] == ["lo"]
""",
    )
    result = docker_runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.PASSED, result.output_tail


def test_container_sees_no_host_secrets(
    docker_runner: dr.DockerTestRunner, workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-leak")
    _write_test(
        workspace,
        """
import os

def test_env():
    assert "ANTHROPIC_API_KEY" not in os.environ
    # Image defaults (GPG_KEY is the public key ID used to verify Python), our two --env
    # values, and variables pytest itself sets. Nothing from the host.
    allowed = {"PATH", "HOME", "HOSTNAME", "LANG", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256",
               "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "PYTEST_CURRENT_TEST",
               "PYTEST_VERSION"}
    assert set(os.environ) <= allowed, sorted(os.environ)
    assert os.getuid() == 65534
""",
    )
    result = docker_runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.PASSED, result.output_tail


def test_workspace_is_read_only_inside_container(
    docker_runner: dr.DockerTestRunner, workspace: Workspace
) -> None:
    _write_test(
        workspace,
        """
import pytest

def test_cannot_write():
    with pytest.raises(OSError):
        open("/workspace/planted.py", "w")
    with pytest.raises(OSError):
        open("/usr/local/lib/planted.py", "w")
""",
    )
    result = docker_runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.PASSED, result.output_tail
    assert not (workspace.root / "planted.py").exists()


def test_timeout_kills_container(workspace: Workspace, docker_available: None) -> None:
    runner = dr.DockerTestRunner(SandboxConfig(test_timeout_s=3))
    _write_test(workspace, "import time\n\ndef test_slow():\n    time.sleep(60)\n")
    result = runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.TIMEOUT
    assert result.duration_s < 30
    leftover = subprocess.run(
        ["docker", "ps", "-q", "--filter", "label=patchpilot=test-run"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert leftover.stdout.strip() == ""


def test_memory_limit_is_enforced(docker_runner: dr.DockerTestRunner, workspace: Workspace) -> None:
    _write_test(workspace, "def test_hog():\n    blob = bytearray(1024 * 1024 * 1024)\n")
    result = docker_runner.run(workspace.root, ["test_probe.py"])
    # Either the allocation fails inside pytest (MemoryError) or the kernel OOM-kills it.
    assert result.status in (dr.TestStatus.FAILED, dr.TestStatus.ERROR)


def test_original_repository_unchanged_after_container_run(
    docker_runner: dr.DockerTestRunner, source_repo: Path
) -> None:
    before = {p.name: p.read_bytes() for p in source_repo.iterdir()}
    ws = Workspace.create(source_repo)
    try:
        docker_runner.run(ws.root, [])
    finally:
        ws.cleanup()
    assert {p.name: p.read_bytes() for p in source_repo.iterdir()} == before


# -- Phase 3: the restrictions take effect inside the container -----------------------------


def test_container_runs_with_no_privileges(
    docker_runner: dr.DockerTestRunner, workspace: Workspace
) -> None:
    _write_test(
        workspace,
        """
import os

def _status():
    return dict(l.split(":\\t", 1) for l in open("/proc/self/status").read().splitlines()
                if ":\\t" in l)

def test_privileges():
    s = _status()
    for cap in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
        assert int(s[cap], 16) == 0, (cap, s[cap])
    assert s["NoNewPrivs"].strip() == "1"
    assert s["Seccomp"].strip() == "2"          # filter mode: a seccomp profile is active
    assert (os.getuid(), os.getgid(), os.geteuid()) == (65534, 65534, 65534)

def test_cannot_gain_root_or_mount():
    import pytest, subprocess
    with pytest.raises(PermissionError):
        os.setuid(0)
    with pytest.raises(OSError):
        open("/proc/sys/kernel/hostname", "w").write("x")
""",
    )
    result = docker_runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.PASSED, result.output_tail


def test_cpu_and_process_limits_are_applied(workspace: Workspace, docker_available: None) -> None:
    runner = dr.DockerTestRunner(SandboxConfig(cpus=0.5, pids_limit=64, test_timeout_s=60))
    _write_test(
        workspace,
        """
import os

def _read(*candidates):
    for path in candidates:
        if os.path.exists(path):
            return open(path).read().split()
    raise AssertionError(f"none of {candidates} exist")

def test_cpu_quota():
    v2 = _read("/sys/fs/cgroup/cpu.max") if os.path.exists("/sys/fs/cgroup/cpu.max") else None
    if v2:
        quota, period = int(v2[0]), int(v2[1])
    else:
        quota = int(_read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")[0])
        period = int(_read("/sys/fs/cgroup/cpu/cpu.cfs_period_us")[0])
    assert quota / period == 0.5

def test_pids_max():
    assert _read("/sys/fs/cgroup/pids.max", "/sys/fs/cgroup/pids/pids.max") == ["64"]

def test_fork_bomb_is_stopped():
    import subprocess, sys
    children = []
    try:
        for _ in range(200):
            children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]))
    except OSError:
        pass
    finally:
        for child in children:
            child.kill()
            child.wait()
    assert len(children) < 64
""",
    )
    result = runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.PASSED, result.output_tail
    assert result.counts is not None and result.counts.passed == 3


def test_tmp_is_noexec_and_size_limited(
    docker_runner: dr.DockerTestRunner, workspace: Workspace
) -> None:
    _write_test(
        workspace,
        """
import os, subprocess, pytest

def test_tmp_noexec():
    with open("/tmp/run.sh", "w") as f:
        f.write("#!/bin/sh\\necho hi\\n")
    os.chmod("/tmp/run.sh", 0o755)
    with pytest.raises(PermissionError):
        subprocess.run(["/tmp/run.sh"])

def test_tmp_size_limit():
    chunk = b"x" * (1024 * 1024)
    with pytest.raises(OSError):
        with open("/tmp/fill", "wb") as f:
            for _ in range(200):
                f.write(chunk)
                f.flush()
""",
    )
    result = docker_runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.PASSED, result.output_tail


def test_host_cgroup_paths_are_hidden(
    docker_runner: dr.DockerTestRunner, workspace: Workspace
) -> None:
    _write_test(
        workspace,
        """
def test_cgroup_namespace():
    for line in open("/proc/self/cgroup").read().splitlines():
        assert line.rsplit(":", 1)[1] == "/", line
""",
    )
    result = docker_runner.run(workspace.root, ["test_probe.py"])
    assert result.status is dr.TestStatus.PASSED, result.output_tail


def test_output_is_streamed_without_daemon_logs(
    docker_runner: dr.DockerTestRunner, workspace: Workspace
) -> None:
    result = docker_runner.run(workspace.root, [])
    assert result.status is dr.TestStatus.FAILED
    assert "assert -1 == 5" in result.output_tail  # captured although --log-driver none


def test_real_test_run_produces_a_trace_span(
    docker_runner: dr.DockerTestRunner, workspace: Workspace, spans: Any
) -> None:
    result = docker_runner.run(workspace.root, [])
    (span,) = [s for s in spans.get_finished_spans() if s.name == "patchpilot.tests.run"]
    attributes = dict(span.attributes or {})
    assert attributes["patchpilot.tests.status"] == result.status.value == "failed"
    assert attributes["patchpilot.tests.exit_code"] == 1
    assert result.counts is not None
    assert attributes["patchpilot.tests.failed"] == result.counts.failed >= 1
    assert attributes["patchpilot.tests.duration_s"] == result.duration_s
    assert span.end_time is not None and span.start_time is not None
