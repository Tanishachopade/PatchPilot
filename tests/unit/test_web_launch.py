"""`patchpilot web`: the access token, the server options and the UI's clean environment."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchpilot.cli import app as cli_app
from patchpilot.dashboard import launch as dashboard_launch
from patchpilot.web import auth
from patchpilot.web import launch as web_launch

runner = CliRunner()


# -- token -------------------------------------------------------------------------------


def test_tokens_are_random_and_long() -> None:
    tokens = {auth.new_token() for _ in range(50)}
    assert len(tokens) == 50
    assert all(len(t) >= 43 for t in tokens)  # 32 random bytes, base64url


def test_check_token_compares_hashes() -> None:
    token = auth.new_token()
    expected = auth.token_hash(token)
    assert auth.check_token(token, expected)
    assert auth.check_token(f"  {token}\n", expected)  # pasted with whitespace
    assert not auth.check_token(token[:-1], expected)
    assert not auth.check_token("", expected)
    assert not auth.check_token(None, expected)
    assert not auth.check_token("x" * (auth.MAX_TOKEN_CHARS + 1), expected)


@pytest.mark.parametrize("value", ["", "abc", "A" * 64, "0" * 63, "0" * 65, "g" * 64])
def test_only_a_sha256_hex_is_accepted_as_expected_hash(value: str) -> None:
    assert auth.expected_hash({auth.TOKEN_HASH_ENV: value}) is None


def test_secret_names_finds_credentials_but_not_the_token_hash() -> None:
    env = {
        "ANTHROPIC_API_KEY": "x",
        "GITHUB_TOKEN": "x",
        "AWS_SECRET_ACCESS_KEY": "x",
        "DB_PASSWORD": "x",
        "MAPBOX_API_KEY": "",
        auth.TOKEN_HASH_ENV: "0" * 64,
        "PATH": "/usr/bin",
    }
    assert auth.secret_names(env) == [
        "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "DB_PASSWORD", "GITHUB_TOKEN",
    ]  # fmt: skip


# -- server options and environment ------------------------------------------------------


def command(**overrides: object) -> list[str]:
    kwargs: dict[str, object] = {
        "web_config": Path("configs/web.toml"),
        "db": Path("results/evaluations.sqlite3"),
        "runs_dir": None,
        "jaeger_url": None,
        "service": "patchpilot",
        "port": 8502,
    }
    kwargs.update(overrides)
    return web_launch.build_command(**kwargs)  # type: ignore[arg-type]


def option(cmd: list[str], name: str) -> list[str]:
    return [cmd[i + 1] for i, part in enumerate(cmd) if part == name]


def test_the_server_is_local_and_locked_down() -> None:
    cmd = command()
    assert option(cmd, "--server.address") == ["127.0.0.1"]
    assert option(cmd, "--server.allowedHosts") == ["localhost", "127.0.0.1"]
    assert option(cmd, "--server.enableCORS") == ["true"]
    assert option(cmd, "--server.enableXsrfProtection") == ["true"]
    assert option(cmd, "--server.headless") == ["true"]
    assert option(cmd, "--server.fileWatcherType") == ["none"]
    assert option(cmd, "--browser.gatherUsageStats") == ["false"]
    assert option(cmd, "--client.showErrorDetails") == ["none"]
    assert cmd[cmd.index("run") + 1] == str(web_launch.APP)
    assert Path(option(cmd, "--web-config")[0]).is_absolute()


@pytest.mark.parametrize(
    "overrides",
    [{"port": 80}, {"port": 70000}, {"service": "a b"}, {"jaeger_url": "javascript:alert(1)"}],
)
def test_invalid_options_are_refused(overrides: dict[str, object]) -> None:
    with pytest.raises(web_launch.LaunchError):
        command(**overrides)


def test_the_ui_environment_is_an_allow_list() -> None:
    parent = {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "GITHUB_TOKEN": "ghp-secret",
        "GH_TOKEN": "x",
        "HTTPS_PROXY": "http://proxy",
        "PYTHONPATH": "/tmp/evil",
        "MAPBOX_API_KEY": "mapbox-secret",
        "SOMETHING_ELSE": "x",
    }
    env = web_launch.child_environment("0" * 64, parent)
    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        auth.TOKEN_HASH_ENV: "0" * 64,
        "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false",
    }
    assert auth.secret_names(env) == []


# -- the command -------------------------------------------------------------------------


def web_toml(tmp_path: Path, **extra: str) -> Path:
    lines = [f'jobs_dir = "{tmp_path / "jobs"}"', f'exports_dir = "{tmp_path / "exports"}"']
    lines += [f"{k} = {v}" for k, v in extra.items()]
    path = tmp_path / "web.toml"
    path.write_text(
        "[web]\n" + "\n".join(lines) + '\n\n[[profiles]]\nname = "a"\nlabel = "A"\nconfig = "a"\n'
    )
    return path


def test_the_command_prints_a_sign_in_link_and_passes_only_its_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    def fake_launch(cmd: list[str], env: dict[str, str]) -> int:
        seen.update(cmd=cmd, env=env)
        return 0

    monkeypatch.setattr(web_launch, "launch", fake_launch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-sentinel")
    result = runner.invoke(
        cli_app, ["web", "--web-config", str(web_toml(tmp_path, ui_port="8600"))]
    )
    assert result.exit_code == 0, result.output
    match = re.search(r"http://127\.0\.0\.1:8600/\?token=([A-Za-z0-9_-]+)", result.output)
    assert match, result.output
    token = match.group(1)
    cmd, env = seen["cmd"], seen["env"]
    assert isinstance(cmd, list) and isinstance(env, dict)
    assert env[auth.TOKEN_HASH_ENV] == auth.token_hash(token)
    assert token not in " ".join(cmd)  # never on the command line (visible in ps)
    assert token not in "".join(env.values())
    assert "ANTHROPIC_API_KEY" not in env
    assert option(cmd, "--server.port") == ["8600"]
    assert (tmp_path / "jobs").is_dir()  # created by the command
    assert "patchpilot worker --web-config" in result.output


def test_each_start_uses_a_new_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_launch, "launch", lambda cmd, env: 0)
    config = str(web_toml(tmp_path))
    first = runner.invoke(cli_app, ["web", "--web-config", config, "--port", "8601"]).output
    second = runner.invoke(cli_app, ["web", "--web-config", config, "--port", "8601"]).output
    tokens = [re.search(r"token=([A-Za-z0-9_-]+)", out).group(1) for out in (first, second)]  # type: ignore[union-attr]
    assert tokens[0] != tokens[1]


def test_bad_settings_stop_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_launch, "launch", lambda cmd, env: pytest.fail("launched"))
    result = runner.invoke(cli_app, ["web", "--web-config", str(tmp_path / "missing.toml")])
    assert result.exit_code == 2 and "not found" in result.output
    config = str(web_toml(tmp_path))
    result = runner.invoke(cli_app, ["web", "--web-config", config, "--port", "80"])
    assert result.exit_code == 2 and "--port" in result.output


def test_without_streamlit_the_command_explains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dashboard_launch, "streamlit_installed", lambda: False)
    result = runner.invoke(cli_app, ["web", "--web-config", str(web_toml(tmp_path))])
    assert result.exit_code == 2 and "uv sync --extra dashboard" in result.output
