"""Fetch a public GitHub repository for a web job: strict URL check, hardened shallow clone.

Only `https://github.com/<owner>/<repo>` (optionally ending in `.git` or `/`) is
accepted (W4). Nothing else gets near git: no other hosts, ports, user names,
passwords, tokens, query strings, fragments, percent-encoding, ssh or file URLs.

The clone is anonymous and shallow, and git is run so that the repository cannot
make it do anything else:
  * the environment is an allowlist (PATH, a private HOME, proxy and CA settings).
    GitHub tokens, cloud credentials and the LLM key are never passed to git;
  * no system or global git config, no credential helper, no terminal prompts;
  * only the https protocol, no HTTP redirects, no submodules, no tags, no LFS
    downloads, no hooks (an empty template and `core.hooksPath=/dev/null`);
  * received objects are checked (`transfer.fsckObjects`);
  * a wall-clock timeout, and a size watcher that kills git when the clone grows
    past the byte limit. After the clone, file count, total size and file types are
    checked again before anything else reads the snapshot.

The snapshot (with its `.git`, which our clone wrote, not the remote) is what the
job uses as `source_repo`: `Workspace.create` copies it, so the agent never works
in it, and review export can check later that the patch still applies to it.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

# GitHub's rules: owner 1-39 chars of letters, digits and single hyphens, not at the
# ends; repository 1-100 chars of letters, digits, '.', '-' and '_'.
_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}"
_NAME = r"[A-Za-z0-9._-]{1,100}"
_URL = re.compile(rf"https://github\.com/(?P<owner>{_OWNER})/(?P<name>{_NAME})/?")
MAX_URL_CHARS = 200

# Variables git may need to reach github.com through a proxy. Everything else in the
# worker's environment (tokens, keys, cloud credentials) is left out.
_PASSED_THROUGH = (
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "GIT_SSL_CAINFO",
    "SSL_CERT_FILE",
)


class CloneError(Exception):
    """The repository could not be fetched, or was refused by a limit."""


class RepoUrlError(ValueError):
    """The URL is not an accepted public GitHub repository URL."""


@dataclass(frozen=True)
class GitHubRepo:
    owner: str
    name: str

    @property
    def clone_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.name}.git"

    @property
    def display(self) -> str:
        return f"{self.owner}/{self.name}"


def parse_github_url(url: str) -> GitHubRepo:
    """The owner and repository named by URL, or RepoUrlError. Never contacts GitHub."""
    if len(url) > MAX_URL_CHARS:
        raise RepoUrlError("URL is too long")
    match = _URL.fullmatch(url)
    if match is None:
        raise RepoUrlError("Only https://github.com/<owner>/<repository> URLs are accepted")
    owner, name = match["owner"], match["name"]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    if name in ("", ".", ".."):
        raise RepoUrlError("Not a valid repository name")
    return GitHubRepo(owner=owner, name=name)


class CloneLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_bytes: int = Field(default=200 * 1024 * 1024, gt=0)
    max_files: int = Field(default=20_000, gt=0)
    timeout_s: float = Field(default=180.0, gt=0)


class CloneResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    commit: str
    files: int
    bytes: int


def clone_github_repo(repo: GitHubRepo, destination: Path, limits: CloneLimits) -> CloneResult:
    """Shallow-clone REPO into DESTINATION (which must not exist yet)."""
    return _clone(repo.clone_url, destination, limits, protocol="https")


def _git_environment(home: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "SSH_ASKPASS": "/bin/false",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }
    for name in _PASSED_THROUGH:
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def _clone(url: str, destination: Path, limits: CloneLimits, *, protocol: str) -> CloneResult:
    """The clone itself. PROTOCOL is "https" in production; tests clone a local fixture
    over "file" through exactly the same hardened path."""
    if destination.exists() or destination.is_symlink():
        raise CloneError("Clone destination already exists")
    home = Path(tempfile.mkdtemp(prefix="patchpilot-git-"))
    env = {**_git_environment(home), "GIT_ALLOW_PROTOCOL": protocol}
    argv = [
        "git",
        "-c", "protocol.allow=never",
        "-c", f"protocol.{protocol}.allow=always",
        "-c", "http.followRedirects=false",
        "-c", "credential.helper=",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "core.symlinks=true",
        "-c", "submodule.recurse=false",
        "-c", "transfer.fsckObjects=true",
        "-c", "filter.lfs.required=false",
        "-c", "filter.lfs.smudge=",
        "-c", "filter.lfs.process=",
        "clone",
        "--template=",
        "--depth", "1",
        "--single-branch",
        "--no-tags",
        "--no-recurse-submodules",
        "--quiet",
        "--",
        url,
        str(destination),
    ]  # fmt: skip
    try:
        _run_watched(argv, env, destination, limits)
        commit = _rev_parse_head(destination, env)
        files, size = check_snapshot(destination, limits)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return CloneResult(commit=commit, files=files, bytes=size)


def _run_watched(
    argv: list[str], env: dict[str, str], destination: Path, limits: CloneLimits
) -> None:
    process = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    reason: list[str] = []
    done = threading.Event()

    def watch() -> None:
        deadline = time.monotonic() + limits.timeout_s
        while not done.wait(0.5):
            if time.monotonic() > deadline:
                reason.append(f"Clone took longer than {limits.timeout_s:g}s")
            elif _tree_bytes(destination) > limits.max_bytes:
                reason.append(f"Repository is larger than {limits.max_bytes} bytes")
            if reason:
                process.kill()
                return

    watcher = threading.Thread(target=watch, name="patchpilot-clone-watch", daemon=True)
    watcher.start()
    try:
        _, stderr = process.communicate()
    finally:
        done.set()
        watcher.join()
    if reason:
        raise CloneError(reason[0])
    if process.returncode != 0:
        tail = stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or [""]
        raise CloneError(f"git clone failed: {_redact_urls(tail[0])[:300]}")


def _rev_parse_head(repo: Path, env: dict[str, str]) -> str:
    completed = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "rev-parse", "--verify", "HEAD"],
        cwd=repo, env=env, capture_output=True, timeout=30, check=False,
    )  # fmt: skip
    commit = completed.stdout.decode("ascii", errors="replace").strip()
    if completed.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise CloneError("Cloned repository has no readable HEAD commit")
    return commit


def check_snapshot(root: Path, limits: CloneLimits) -> tuple[int, int]:
    """Count files and bytes below ROOT without following links; refuse anything that
    is not a directory, regular file or symlink, and anything over the limits."""
    files = 0
    size = 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = Path(directory, name)
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                continue
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                raise CloneError(f"Unsupported file type in repository: {path.relative_to(root)}")
            files += 1
            size += path.lstat().st_size
            if files > limits.max_files:
                raise CloneError(f"Repository has more than {limits.max_files} files")
            if size > limits.max_bytes:
                raise CloneError(f"Repository is larger than {limits.max_bytes} bytes")
    return files, size


def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _dirs, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            try:
                total += Path(directory, name).lstat().st_size
            except OSError:
                continue  # git renames temporary files while it works
    return total


def _redact_urls(text: str) -> str:
    """git error lines can echo URLs; keep the host and path, drop anything before '@'."""
    return re.sub(r"(\w+://)[^/@\s]*@", r"\1", text)
