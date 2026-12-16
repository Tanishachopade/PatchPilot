"""Browser end-to-end test of the web UI (Playwright, headless Chromium).

Real processes: `patchpilot web` (the launcher and its Streamlit server) and a
separate worker process (`tests/browser/run_worker.py`: the real Worker, replay
provider and Docker sandbox; only the clone reads a local origin instead of
github.com). A browser signs in, submits a run, watches its progress, reviews,
approves and exports the patch. Afterwards the test checks the exported file, the
review records, the original repository (unchanged) and the UI process's
environment (no credentials).

Opt-in: set PATCHPILOT_BROWSER_TESTS=1 (needs Node.js with the `playwright`
package and its Chromium, Docker and the sandbox image). It then fails instead of
skipping when something is missing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from patchpilot.review.store import RunStore
from patchpilot.web.config import load_web_config, open_job_store
from patchpilot.web.liveness import read_record
from tests.integration.test_docker_sandbox import _docker_ready
from tests.unit.test_web_worker import ISSUE, ROOT, URL, git, origin  # noqa: F401 - fixture

pytestmark = [pytest.mark.browser, pytest.mark.docker]
FLOW = ROOT / "tests" / "browser" / "web_flow.cjs"
WORKER = ROOT / "tests" / "browser" / "run_worker.py"
SENTINEL = "sk-ant-browser-test-sentinel"


def _browser_ready() -> str | None:
    if shutil.which("node") is None:
        return "Node.js is not installed"
    probe = subprocess.run(
        ["node", "-e", "require('playwright')"], capture_output=True, check=False, cwd=ROOT
    )
    if probe.returncode != 0:
        return "the Node `playwright` package is not available"
    return _docker_ready()


@pytest.fixture
def browser_ok() -> None:
    if os.environ.get("PATCHPILOT_BROWSER_TESTS") != "1":
        pytest.skip("set PATCHPILOT_BROWSER_TESTS=1 to run the browser test")
    reason = _browser_ready()
    if reason is not None:
        pytest.fail(f"PATCHPILOT_BROWSER_TESTS=1 but {reason}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def local_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    for name in ("NO_PROXY", "no_proxy"):
        env[name] = ",".join(filter(None, [env.get(name, ""), "localhost", "127.0.0.1"]))
    env.update(extra)
    return env


def children(pid: int) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        if int(stat.rpartition(")")[2].split()[1]) == pid:
            found.append(int(entry.name))
    return found


def environ_of(pid: int) -> dict[str, str]:
    raw = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    pairs = [item.decode(errors="replace").partition("=") for item in raw if item]
    return {name: value for name, _, value in pairs}


def stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(10)


@pytest.fixture
def setup(tmp_path: Path, origin: Path) -> Iterator[dict[str, object]]:  # noqa: F811
    web_toml = tmp_path / "web.toml"
    web_toml.write_text(
        f'[web]\njobs_dir = "{tmp_path / "jobs"}"\nexports_dir = "{tmp_path / "exports"}"\n'
        "min_free_bytes = 0\npoll_s = 0.5\nheartbeat_s = 1.0\nstale_after_s = 10.0\n\n"
        '[[profiles]]\nname = "replay-demo"\nlabel = "Replay demo (no API calls)"\n'
        f'config = "{ROOT / "configs" / "web" / "replay-demo.toml"}"\n'
    )
    processes: list[subprocess.Popen[str]] = []
    yield {"web_toml": web_toml, "processes": processes}
    for process in processes:
        stop(process)


def test_the_full_workflow_in_a_real_browser(
    browser_ok: None,
    loopback_network: None,
    setup: dict[str, object],
    origin: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    web_toml = setup["web_toml"]
    processes = setup["processes"]
    assert isinstance(web_toml, Path) and isinstance(processes, list)
    origin_head = git(origin, "rev-parse", "HEAD")
    origin_text = (origin / "calculator.py").read_text()

    # The UI, started like a user would, with credentials in the parent environment.
    port = free_port()
    patchpilot = Path(sys.executable).with_name("patchpilot")
    ui = subprocess.Popen(
        [str(patchpilot), "web", "--web-config", str(web_toml), "--port", str(port)],
        cwd=ROOT,
        env=local_env(
            ANTHROPIC_API_KEY=SENTINEL, OPENROUTER_API_KEY=SENTINEL, GITHUB_TOKEN=SENTINEL
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    processes.append(ui)
    assert ui.stdout is not None
    token = None
    for _ in range(20):
        line = ui.stdout.readline()
        found = re.search(rf"http://127\.0\.0\.1:{port}/\?token=([A-Za-z0-9_-]+)", line)
        if found:
            token = found.group(1)
            break
    assert token, "no sign-in link printed"
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 60
    while True:
        try:
            with urllib.request.urlopen(f"{base}/_stcore/health", timeout=2) as response:
                if response.status == 200:
                    break
        except OSError:
            pass
        assert time.monotonic() < deadline, "the UI did not start"
        time.sleep(0.5)

    # The worker, as a separate process.
    worker = subprocess.Popen(
        [sys.executable, str(WORKER), str(web_toml), str(origin)],
        cwd=ROOT,
        env=local_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    processes.append(worker)
    assert worker.stdout is not None
    assert worker.stdout.readline().strip() == "worker ready"

    rationale = json.loads((ROOT / "configs" / "replay" / "agent_demo.json").read_text())
    snippet = next(
        block["text"]
        for step in rationale["steps"]
        for block in step.get("content", [])
        if block.get("type") == "text" and len(block.get("text", "")) > 20
    )[:40]
    shots = tmp_path / "shots"
    shots.mkdir()
    flow = subprocess.run(
        ["node", str(FLOW), base, token, URL, ISSUE, snippet, str(shots)],
        cwd=ROOT,
        env=local_env(),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert flow.returncode == 0, flow.stdout + flow.stderr
    observed = json.loads(flow.stdout.strip().splitlines()[-1])
    print("browser observed:", json.dumps(observed))
    keep = os.environ.get("PATCHPILOT_BROWSER_SHOTS")
    if keep:  # optional: keep the screenshots for a person to look at
        shutil.copytree(shots, keep, dirs_exist_ok=True)

    # What the browser did is what happened on disk.
    store = open_job_store(load_web_config(web_toml).web)
    jobs = store.list_jobs()
    assert [j.state for j in jobs] == ["finished"]
    status = jobs[0]
    assert observed["fingerprintShown"] == status.patch_sha256
    assert "Finished" in observed["statesSeen"] and len(observed["statesSeen"]) >= 2
    run = RunStore(store.job_dir(status.job_id) / "run" / str(status.run_id))
    exported = Path(observed["exportPath"])
    assert exported.parent == (tmp_path / "exports").resolve()
    assert exported.read_text() == run.patch_text()
    assert [d.action for d in run.decisions()] == ["approved", "exported"]
    assert run.decisions()[0].reviewer == "Browser reviewer"

    # Nothing was applied to the original repository.
    assert git(origin, "rev-parse", "HEAD") == origin_head
    assert git(origin, "status", "--porcelain") == ""
    assert (origin / "calculator.py").read_text() == origin_text

    # The UI process never had the credentials of its parent.
    servers = [
        pid for pid in children(ui.pid) if b"streamlit" in Path(f"/proc/{pid}/cmdline").read_bytes()
    ]
    assert servers, "Streamlit server process not found"
    env = environ_of(servers[0])
    for name in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GITHUB_TOKEN"):
        assert name not in env
    assert SENTINEL not in "".join(env.values())
    assert token not in "".join(env.values())
    assert token not in Path(f"/proc/{servers[0]}/cmdline").read_text(errors="replace")

    # A clean worker stop removes its liveness record and leaves no container behind.
    stop(worker)
    assert worker.returncode == 0
    assert read_record(store) is None
    leftover = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=patchpilot.web-job"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert leftover.stdout.strip() == ""
