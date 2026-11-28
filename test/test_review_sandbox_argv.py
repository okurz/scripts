"""Tests for review-sandbox-argv: the bind list, the masks, the env, the namespace and the argv output."""

import json
import shlex
from pathlib import Path

import pytest


@pytest.fixture
def sut(load_script):
    return load_script("review-sandbox-argv")


@pytest.fixture
def agent_dir(sut, tmp_path, monkeypatch):
    agent = tmp_path / "pi-agent"
    agent.mkdir()
    (agent / "models.json").write_text(json.dumps({"providers": {}}), encoding="utf-8")
    (agent / "settings.json").write_text("{}", encoding="utf-8")
    (agent / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sut, "PI_AGENT", agent)
    return agent


@pytest.fixture
def sandbox_dirs(sut, tmp_path, monkeypatch, agent_dir):
    assert agent_dir.is_dir()
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    token = home / ".config" / "review-assistant" / "read-token"
    token.parent.mkdir(parents=True)
    token.write_text("read-token-value\n", encoding="utf-8")
    monkeypatch.setattr(sut, "HOME", home)
    monkeypatch.setattr(sut, "READ_TOKEN", token)
    monkeypatch.setattr(sut, "git_common_dir", lambda _checkout: tmp_path / "cache")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    return home, worktree


def binds(argv, flag, path):
    target = [flag, str(path), str(path)]
    return any(argv[i : i + 3] == target for i in range(len(argv)))


def argv_of(sut, *, out, agent, worktree, checkout=None, route="helmcode", command=None):
    return sut.build_argv(
        out=out,
        agent=agent,
        checkout=checkout or out,
        worktree=worktree,
        route=route,
        command=command or ["pi", "-p", "x"],
    )


def test_argv_starts_with_the_cgroup_scope_and_the_namespace_flags(sut, tmp_path, agent_dir, sandbox_dirs):
    _, worktree = sandbox_dirs
    argv = sut.scope_argv(argv_of(sut, out=tmp_path, agent=agent_dir, worktree=worktree))
    assert argv[:2] == ["systemd-run", "--user"]
    assert "--property=MemoryHigh=16G" in argv
    assert "--property=MemoryMax=20G" in argv
    assert "--property=CPUQuota=1000%" in argv
    assert "--property=TasksMax=1024" in argv
    assert argv[argv.index("bwrap") + 1] == "--clearenv"
    for flag in (
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup",
        "--die-with-parent",
        "--new-session",
        "--share-net",
    ):
        assert flag in argv
    assert argv[argv.index("--cap-drop") + 1] == "ALL"


def test_git_common_dir_raises_when_git_fails(sut, tmp_path, monkeypatch, mocker):
    class Failed:
        returncode = 128
        stdout = ""
        stderr = "not a git repository\n"

    monkeypatch.setattr(sut.subprocess, "run", mocker.Mock(return_value=Failed()))
    with pytest.raises(RuntimeError, match="cannot resolve the git directory"):
        sut.git_common_dir(tmp_path)


def test_git_common_dir_reads_the_common_directory(sut, tmp_path, monkeypatch, mocker):
    class Ok:
        returncode = 0
        stdout = "/repo/.git\n"
        stderr = ""

    monkeypatch.setattr(sut.subprocess, "run", mocker.Mock(return_value=Ok()))
    assert sut.git_common_dir(tmp_path) == Path("/repo/.git")


def test_argv_binds_each_system_path_read_only(sut, tmp_path, agent_dir, sandbox_dirs):
    _, worktree = sandbox_dirs
    argv = argv_of(sut, out=tmp_path, agent=agent_dir, worktree=worktree)
    for path in ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64", "/var/lib/ca-certificates"):
        assert binds(argv, "--ro-bind", path)


def test_argv_masks_the_host_paths(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    argv = argv_of(sut, out=tmp_path, agent=agent_dir, worktree=worktree)
    masked = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--tmpfs"]
    for path in ("/run", "/var/run", "/tmp", "/var/tmp", "/media", "/mnt", str(home)):
        assert path in masked


def test_argv_binds_the_session_inputs_and_outputs(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    (home / ".gitconfig").write_text("[user]\n", encoding="utf-8")
    argv = argv_of(sut, out=tmp_path, agent=agent_dir, worktree=worktree)
    git_dir = tmp_path / "cache"
    admin = git_dir / "worktrees" / "wt"
    for path in (home / "bin", home / ".gitconfig", sut.READ_TOKEN, git_dir):
        assert binds(argv, "--ro-bind", path)
    for path in (admin, worktree, tmp_path):
        assert binds(argv, "--bind", path)


def test_argv_clears_the_environment_and_sets_only_the_allowlist(sut, tmp_path, agent_dir, sandbox_dirs, monkeypatch):
    _home, worktree = sandbox_dirs
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("GITHUB_TOKEN", "should-not-leak")
    monkeypatch.setenv("REVIEW_BOT_POST", "1")
    argv = argv_of(sut, out=tmp_path, agent=agent_dir, worktree=worktree)
    pairs = {argv[i + 1]: argv[i + 2] for i, arg in enumerate(argv) if arg == "--setenv"}
    assert pairs["LANG"] == "de_DE.UTF-8"
    assert pairs["GH_AS_BOT_MODE"] == "read"
    assert pairs["TMPDIR"] == "/tmp"
    assert pairs["REVIEW_BOT_HANDOVER"] == str(tmp_path)
    assert pairs["PI_CODING_AGENT_DIR"] == str(agent_dir)
    assert pairs["PI_CODING_AGENT_SESSION_DIR"] == str(tmp_path / "sessions")
    assert "GITHUB_TOKEN" not in pairs
    assert "REVIEW_BOT_POST" not in pairs


def test_argv_binds_only_the_route_key_file(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    secrets = home / ".config" / "opencode_secrets"
    secrets.mkdir(parents=True)
    (secrets / "helmcode_suse_api_key").write_text("key\n", encoding="utf-8")
    (secrets / "strata_okpc4_key").write_text("other\n", encoding="utf-8")
    (agent_dir / "models.json").write_text(
        json.dumps({"providers": {"helmcode": {"apiKey": f"!cat {secrets}/helmcode_suse_api_key"}}}),
        encoding="utf-8",
    )
    argv = argv_of(sut, out=tmp_path, agent=agent_dir, worktree=worktree)
    assert str(secrets / "helmcode_suse_api_key") in argv
    assert str(secrets / "strata_okpc4_key") not in argv


def test_argv_ends_with_the_worktree_and_the_command(sut, tmp_path, agent_dir, sandbox_dirs):
    _, worktree = sandbox_dirs
    argv = argv_of(sut, out=tmp_path, agent=agent_dir, worktree=worktree, command=["pi", "--no-mcp", "-p", "x"])
    assert argv[argv.index("--chdir") + 1] == str(worktree)
    assert argv[-4:] == ["pi", "--no-mcp", "-p", "x"]


def test_filtered_auth_drops_a_literal_credential(sut, tmp_path):
    path = tmp_path / "auth.json"
    path.write_text(
        json.dumps({
            "route": {"type": "api_key", "env": {"ROUTE_KEY": "1"}, "key": "literal-secret"},
            "env-only": {"type": "api_key", "env": {"OTHER": "1"}},
            "bare": "api_key",
        }),
        encoding="utf-8",
    )
    assert sut.filtered_auth(path) == {"env-only": {"type": "api_key", "env": {"OTHER": "1"}}}


def test_filtered_auth_accepts_a_missing_file(sut, tmp_path):
    assert sut.filtered_auth(tmp_path / "absent.json") == {}


def test_prepare_agent_dir_copies_config_and_links_resources(sut, tmp_path, monkeypatch):
    source = tmp_path / "agent"
    (source / "prompts").mkdir(parents=True)
    (source / "settings.json").write_text('{"a": 1}', encoding="utf-8")
    (source / "models.json").write_text('{"providers": {}}', encoding="utf-8")
    (source / "auth.json").write_text(json.dumps({"r": {"type": "api_key", "env": {"K": "1"}}}), encoding="utf-8")
    monkeypatch.setattr(sut, "PI_AGENT", source)
    agent = sut.prepare_agent_dir(tmp_path / "out")
    assert (agent / "settings.json").read_text(encoding="utf-8") == '{"a": 1}'
    assert (agent / "prompts").is_symlink()
    assert json.loads((agent / "auth.json").read_text(encoding="utf-8")) == {
        "r": {"type": "api_key", "env": {"K": "1"}}
    }


def test_main_prints_the_argv(sut, tmp_path, sandbox_dirs, capsys):
    _, worktree = sandbox_dirs
    out = tmp_path / "out"
    code = sut.main([
        "--print-argv",
        "--out",
        str(out),
        "--worktree",
        str(worktree),
        "--checkout",
        str(tmp_path),
        "--route",
        "helmcode",
        "--",
        "pi",
        "-p",
        "x",
    ])
    assert code == 0
    argv = shlex.split(capsys.readouterr().out)
    assert argv[0] == "systemd-run"
    assert "bwrap" in argv
    assert argv[-3:] == ["pi", "-p", "x"]
    assert (out / "sessions").is_dir()
    assert (out / "pi-agent" / "auth.json").is_file()


def test_main_refuses_without_a_command(sut, tmp_path, sandbox_dirs, capsys):
    _, worktree = sandbox_dirs
    code = sut.main(["--out", str(tmp_path), "--worktree", str(worktree), "--checkout", str(tmp_path)])
    assert code == 2
    assert "no command to run" in capsys.readouterr().err


def test_main_refuses_without_the_read_token(sut, tmp_path, sandbox_dirs, capsys):
    home, worktree = sandbox_dirs
    monkeypatch_target = home / ".config" / "review-assistant" / "read-token"
    monkeypatch_target.unlink()
    code = sut.main(["--out", str(tmp_path), "--worktree", str(worktree), "--checkout", str(tmp_path), "--", "pi"])
    assert code == 2
    assert "read token missing" in capsys.readouterr().err


def test_main_execs_the_sandbox(sut, tmp_path, sandbox_dirs, mocker):
    _, worktree = sandbox_dirs
    execvp = mocker.patch.object(sut.os, "execvp")
    code = sut.main([
        "--out",
        str(tmp_path),
        "--worktree",
        str(worktree),
        "--checkout",
        str(tmp_path),
        "--",
        "pi",
        "-p",
        "x",
    ])
    assert code == 0
    assert execvp.call_args.args[0] == "systemd-run"
