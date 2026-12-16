"""GitHub URL validation and the hardened shallow clone (W4).

The clone tests use a local fixture repository through exactly the same hardened
path as production, with only the allowed protocol switched from https to file. A
real clone from github.com runs only when PATCHPILOT_NETWORK_TESTS=1.
"""

from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from patchpilot.web import github as gh
from patchpilot.web.github import (
    CloneError,
    CloneLimits,
    GitHubRepo,
    RepoUrlError,
    check_snapshot,
    clone_github_repo,
    parse_github_url,
)

LIMITS = CloneLimits()


def git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=True)
    return done.stdout.decode().strip()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "calculator.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (repo / "run.sh").chmod(0o755)
    (repo / "outside").symlink_to("/etc/passwd")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    (repo / "calculator.py").write_text("def add(a, b):\n    return a + b - 0\n")
    git(repo, "commit", "-q", "-am", "second")
    return repo


def file_clone(origin: Path, dest: Path, limits: CloneLimits = LIMITS) -> gh.CloneResult:
    return gh._clone(f"file://{origin}", dest, limits, protocol="file")


# -- URL validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "owner", "name"),
    [
        ("https://github.com/octocat/Hello-World", "octocat", "Hello-World"),
        ("https://github.com/octocat/Hello-World.git", "octocat", "Hello-World"),
        ("https://github.com/octocat/Hello-World/", "octocat", "Hello-World"),
        ("https://github.com/my-org/.github", "my-org", ".github"),
        ("https://github.com/a/b_c.d-e", "a", "b_c.d-e"),
    ],
)
def test_accepted_urls(url: str, owner: str, name: str) -> None:
    repo = parse_github_url(url)
    assert (repo.owner, repo.name) == (owner, name)
    assert repo.clone_url == f"https://github.com/{owner}/{name}.git"


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/octocat/Hello-World",
        "HTTPS://github.com/octocat/Hello-World",
        "git@github.com:octocat/Hello-World.git",
        "ssh://git@github.com/octocat/Hello-World",
        "git://github.com/octocat/Hello-World",
        "file:///etc/passwd",
        "/home/user/repo",
        "https://github.com.evil.example/octocat/Hello-World",
        "https://evil.example/github.com/octocat/Hello-World",
        "https://www.github.com/octocat/Hello-World",
        "https://gist.github.com/octocat/abc",
        "https://user:token@github.com/octocat/Hello-World",
        "https://token@github.com/octocat/Hello-World",
        "https://github.com:443/octocat/Hello-World",
        "https://github.com/octocat/Hello-World?ref=x",
        "https://github.com/octocat/Hello-World#readme",
        "https://github.com/octocat/Hello-World/tree/main",
        "https://github.com/octocat/Hello-World/../other",
        "https://github.com/octocat/..",
        "https://github.com/octocat/.",
        "https://github.com/octocat/.git",
        "https://github.com/octocat/%2e%2e",
        "https://github.com/-octocat/Hello-World",
        "https://github.com/octo--cat/Hello-World",
        "https://github.com/octocat-/Hello-World",
        "https://github.com/octocat/Hello World",
        "https://github.com/octocat/Hello-World\n",
        " https://github.com/octocat/Hello-World",
        "https://github.com/octocat/Hellö",
        "https://github.com/octocat",
        "https://github.com/",
        "https://github.com/" + "a" * 40 + "/b",
        "https://github.com/a/" + "b" * 101,
        "",
    ],
)
def test_refused_urls(url: str) -> None:
    with pytest.raises(RepoUrlError):
        parse_github_url(url)


def test_overlong_urls_are_refused_before_matching() -> None:
    with pytest.raises(RepoUrlError, match="too long"):
        parse_github_url("https://github.com/a/" + "b" * 300)


# -- git environment ---------------------------------------------------------------------


def test_git_environment_is_an_allowlist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "ANTHROPIC_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "GIT_TEMPLATE_DIR",
        "GIT_CONFIG_PARAMETERS",
        "GIT_SSH_COMMAND",
    ):
        monkeypatch.setenv(name, "must-not-pass")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    env = gh._git_environment(tmp_path)
    assert "must-not-pass" not in env.values()
    assert env["HTTPS_PROXY"] == "http://proxy.invalid:3128"
    assert env["HOME"] == str(tmp_path)
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_TERMINAL_PROMPT"] == "0"


# -- hardened clone (local fixture) ------------------------------------------------------


def test_clone_is_shallow_and_reports_the_commit(origin: Path, tmp_path: Path) -> None:
    dest = tmp_path / "snap"
    result = file_clone(origin, dest)
    assert result.commit == git(origin, "rev-parse", "HEAD")
    assert git(dest, "rev-list", "--count", "HEAD") == "1"
    assert (dest / "calculator.py").read_text().endswith("a + b - 0\n")
    assert result.files >= 3 and result.bytes > 0


def test_symlinks_stay_links_and_are_not_followed(origin: Path, tmp_path: Path) -> None:
    dest = tmp_path / "snap"
    file_clone(origin, dest)
    link = dest / "outside"
    assert link.is_symlink()
    assert os.readlink(link) == "/etc/passwd"


def test_executable_bit_is_kept(origin: Path, tmp_path: Path) -> None:
    dest = tmp_path / "snap"
    file_clone(origin, dest)
    assert (dest / "run.sh").stat().st_mode & stat.S_IXUSR
    assert not (dest / "calculator.py").stat().st_mode & stat.S_IXUSR


def test_user_git_config_and_hooks_are_ignored(
    origin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A global config with a hooks path, and a template directory with hooks, are what a
    clone would normally run. Neither may reach the hardened clone."""
    marker = tmp_path / "hook-ran"
    hooks = tmp_path / "evil-hooks"
    hooks.mkdir()
    for hook in ("post-checkout", "post-merge", "reference-transaction"):
        script = hooks / hook
        script.write_text(f"#!/bin/sh\ntouch {marker}\n")
        script.chmod(0o755)
    template = tmp_path / "evil-template"
    (template / "hooks").mkdir(parents=True)
    for hook_file in hooks.iterdir():
        (template / "hooks" / hook_file.name).write_bytes(hook_file.read_bytes())
        (template / "hooks" / hook_file.name).chmod(0o755)
    user_home = tmp_path / "home"
    user_home.mkdir()
    (user_home / ".gitconfig").write_text(f"[core]\n\thooksPath = {hooks}\n")
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user_home / ".gitconfig"))

    file_clone(origin, tmp_path / "snap")
    assert not marker.exists()
    hooks_dir = tmp_path / "snap" / ".git" / "hooks"
    assert not hooks_dir.exists() or not any(hooks_dir.iterdir())


def test_only_the_allowed_protocol_is_used(origin: Path, tmp_path: Path) -> None:
    """With https as the only allowed protocol (production), a file URL is refused."""
    dest = tmp_path / "snap"
    with pytest.raises(CloneError, match="git clone failed"):
        gh._clone(f"file://{origin}", dest, LIMITS, protocol="https")
    assert not dest.exists()


def test_existing_destination_is_refused(origin: Path, tmp_path: Path) -> None:
    dest = tmp_path / "snap"
    dest.mkdir()
    with pytest.raises(CloneError, match="already exists"):
        file_clone(origin, dest)
    assert dest.is_dir()  # left alone


def test_size_limit_refuses_and_removes_the_clone(origin: Path, tmp_path: Path) -> None:
    dest = tmp_path / "snap"
    with pytest.raises(CloneError, match="larger than"):
        file_clone(origin, dest, CloneLimits(max_bytes=64))
    assert not dest.exists()


def test_file_count_limit_refuses_and_removes_the_clone(origin: Path, tmp_path: Path) -> None:
    dest = tmp_path / "snap"
    with pytest.raises(CloneError, match="more than 2 files"):
        file_clone(origin, dest, CloneLimits(max_files=2))
    assert not dest.exists()


def test_a_hanging_git_is_killed_at_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text("#!/bin/sh\nexec sleep 30\n")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    dest = tmp_path / "snap"
    started = time.monotonic()
    with pytest.raises(CloneError, match="longer than"):
        gh._clone("file:///nowhere", dest, CloneLimits(timeout_s=0.5), protocol="file")
    assert time.monotonic() - started < 10
    assert not dest.exists()


def test_special_files_in_a_snapshot_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "snap"
    root.mkdir()
    (root / "ok.txt").write_text("x")
    os.mkfifo(root / "pipe")
    with pytest.raises(CloneError, match="Unsupported file type"):
        check_snapshot(root, LIMITS)


def test_clone_errors_never_echo_credentials() -> None:
    line = "fatal: unable to access 'https://user:secret@github.com/a/b.git/': 403"
    assert "secret" not in gh._redact_urls(line)
    assert "github.com/a/b.git" in gh._redact_urls(line)


# -- real network (opt-in) ---------------------------------------------------------------


@pytest.mark.network
def test_real_public_clone(tmp_path: Path) -> None:
    if os.environ.get("PATCHPILOT_NETWORK_TESTS") != "1":
        pytest.skip("set PATCHPILOT_NETWORK_TESTS=1 to clone from github.com")
    result = clone_github_repo(
        GitHubRepo("octocat", "Hello-World"), tmp_path / "snap", CloneLimits(max_bytes=5_000_000)
    )
    assert len(result.commit) == 40
    assert (tmp_path / "snap" / "README").exists()
