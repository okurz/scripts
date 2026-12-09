"""Tests for review-sandbox-argv: the bind list, the masks, the env, the namespace and the argv output."""

import json
import shlex
from pathlib import Path

import pytest


@pytest.fixture
def sut(load_script):
    return load_script("review-sandbox-argv")


@pytest.fixture
def sandbox_home(tmp_path):
    """Return a home the sandbox binds: its shims, its token and its agent config live in it."""
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    token = home / ".config" / "review-assistant" / "read-token"
    token.parent.mkdir(parents=True)
    token.write_text("read-token-value\n", encoding="utf-8")
    (home / ".gitconfig").write_text("[user]\n", encoding="utf-8")
    (home / "local" / "os-autoinst" / "review-assistant").mkdir(parents=True)
    return home


@pytest.fixture
def agent_dir(sandbox_home):
    agent = sandbox_home / ".pi" / "agent"
    agent.mkdir(parents=True)
    (agent / "models.json").write_text(json.dumps({"providers": {}}), encoding="utf-8")
    (agent / "settings.json").write_text("{}", encoding="utf-8")
    (agent / "auth.json").write_text("{}", encoding="utf-8")
    return agent


@pytest.fixture
def sandbox_dirs(sut, tmp_path, monkeypatch, agent_dir):
    assert agent_dir.is_dir()
    home = agent_dir.parent.parent
    monkeypatch.setattr(sut, "git_common_dir", lambda _checkout: tmp_path / "cache")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    return home, worktree


def verify_paths(sut, *, cafile=None, capath=None):
    """Return the trust paths the TLS stack would report for a host with this CA configuration."""
    return sut.ssl.DefaultVerifyPaths(
        cafile=cafile,
        capath=capath,
        openssl_cafile_env="",
        openssl_cafile="",
        openssl_capath_env="",
        openssl_capath="",
    )


def binds(argv, flag, path):
    target = [flag, str(path), str(path)]
    return any(argv[i : i + 3] == target for i in range(len(argv)))


def argv_of(sut, *, home, out, agent, worktree, checkout=None, route="helmcode", command=None):
    return sut.build_argv(
        home=home,
        out=out,
        agent=agent,
        checkout=checkout or out,
        worktree=worktree,
        route=route,
        command=command or ["pi", "-p", "x"],
    )


def test_system_ro_binds_names_only_paths_this_host_has(sut):
    assert sut.system_ro_binds()
    assert all(Path(path).exists() for path in sut.system_ro_binds())


def test_system_ro_binds_skips_a_missing_path(sut, monkeypatch, tmp_path):
    present = tmp_path / "usr"
    present.mkdir()
    monkeypatch.setattr(sut, "SYSTEM_DIRS", (str(present), str(tmp_path / "absent")))
    monkeypatch.setattr(sut, "ca_paths", lambda: ())

    assert sut.system_ro_binds() == (str(present),)


def test_ca_paths_asks_the_tls_stack(sut, monkeypatch, tmp_path):
    bundle = tmp_path / "ca-bundle.pem"
    bundle.write_text("", encoding="utf-8")
    monkeypatch.setattr(sut.ssl, "get_default_verify_paths", lambda: verify_paths(sut, cafile=str(bundle)))

    assert sut.ca_paths() == (str(bundle),)


def test_ca_paths_is_empty_without_a_configured_bundle(sut, monkeypatch):
    monkeypatch.setattr(sut.ssl, "get_default_verify_paths", lambda: verify_paths(sut))

    assert sut.ca_paths() == ()


def test_user_scope_available_without_systemd_run(sut, monkeypatch):
    monkeypatch.setattr(sut.shutil, "which", lambda _name: None)

    assert sut.user_scope_available() is False


def test_user_scope_available_when_the_probe_succeeds(sut, mocker):
    mocker.patch.object(sut.shutil, "which", return_value="/usr/bin/systemd-run")
    probe = mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=0))

    assert sut.user_scope_available() is True
    assert probe.call_args.args[0][:4] == ["systemd-run", "--user", "--scope", "--quiet"]


def test_user_scope_is_unavailable_when_the_probe_fails(sut, mocker):
    mocker.patch.object(sut.shutil, "which", return_value="/usr/bin/systemd-run")
    mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=1))

    assert sut.user_scope_available() is False


def test_argv_starts_with_the_cgroup_scope_and_the_namespace_flags(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    argv = sut.scope_argv(argv_of(sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree))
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
    home, worktree = sandbox_dirs
    argv = argv_of(sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree)
    for path in sut.system_ro_binds():
        assert binds(argv, "--ro-bind", path)


def test_argv_masks_the_host_paths(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    argv = argv_of(sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree)
    masked = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--tmpfs"]
    for path in ("/run", "/var/run", "/tmp", "/var/tmp", "/media", "/mnt", str(home)):
        assert path in masked


def test_argv_binds_the_session_inputs_and_outputs(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    (home / ".gitconfig").write_text("[user]\n", encoding="utf-8")
    argv = argv_of(sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree)
    git_dir = tmp_path / "cache"
    admin = git_dir / "worktrees" / "wt"
    read_token = sut.read_token_path(home)
    review_bot = home / "local" / "os-autoinst" / "review-assistant"
    for path in (home / "bin", home / ".gitconfig", read_token, git_dir, review_bot):
        assert binds(argv, "--ro-bind", path)
    for path in (admin, worktree, tmp_path):
        assert binds(argv, "--bind", path)


def test_argv_clears_the_environment_and_sets_only_the_allowlist(sut, tmp_path, agent_dir, sandbox_dirs, monkeypatch):
    home, worktree = sandbox_dirs
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("GITHUB_TOKEN", "should-not-leak")
    monkeypatch.setenv("REVIEW_BOT_POST", "1")
    argv = argv_of(sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree)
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
    secrets = home / ".secrets"
    secrets.mkdir(parents=True)
    (secrets / "helmcode_suse_api_key").write_text("key\n", encoding="utf-8")
    (secrets / "strata_okpc4_key").write_text("other\n", encoding="utf-8")
    (agent_dir / "models.json").write_text(
        json.dumps({"providers": {"helmcode": {"apiKey": f"!cat {secrets}/helmcode_suse_api_key"}}}),
        encoding="utf-8",
    )
    argv = argv_of(sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree)
    assert str(secrets / "helmcode_suse_api_key") in argv
    assert str(secrets / "strata_okpc4_key") not in argv


def test_argv_binds_no_key_without_a_route(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    argv = argv_of(sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree, route="")

    assert not [arg for arg in argv if ".secrets" in arg]


def test_argv_binds_no_key_without_a_models_file(sut, tmp_path, sandbox_dirs):
    home, worktree = sandbox_dirs
    bare_agent = tmp_path / "bare-agent"
    bare_agent.mkdir()

    argv = argv_of(sut, home=home, out=tmp_path, agent=bare_agent, worktree=worktree, route="helmcode")

    assert not [arg for arg in argv if ".secrets" in arg]


def test_argv_ends_with_the_worktree_and_the_command(sut, tmp_path, agent_dir, sandbox_dirs):
    home, worktree = sandbox_dirs
    argv = argv_of(
        sut, home=home, out=tmp_path, agent=agent_dir, worktree=worktree, command=["pi", "--no-mcp", "-p", "x"]
    )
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


def test_prepare_agent_dir_copies_config_and_links_resources(sut, tmp_path):
    source = tmp_path / "home" / ".pi" / "agent"
    (source / "prompts").mkdir(parents=True)
    (source / "settings.json").write_text('{"a": 1}', encoding="utf-8")
    (source / "models.json").write_text('{"providers": {}}', encoding="utf-8")
    (source / "auth.json").write_text(json.dumps({"r": {"type": "api_key", "env": {"K": "1"}}}), encoding="utf-8")
    agent = sut.prepare_agent_dir(tmp_path / "out", tmp_path / "home")
    assert (agent / "settings.json").read_text(encoding="utf-8") == '{"a": 1}'
    assert (agent / "prompts").is_symlink()
    assert json.loads((agent / "auth.json").read_text(encoding="utf-8")) == {
        "r": {"type": "api_key", "env": {"K": "1"}}
    }


def test_main_prints_the_bwrap_argv(sut, tmp_path, sandbox_dirs, capsys):
    home, worktree = sandbox_dirs
    out = tmp_path / "out"
    code = sut.main([
        "--print-argv",
        "--home",
        str(home),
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
    assert argv[0] == "bwrap"
    assert "bwrap" in argv
    assert argv[-3:] == ["pi", "-p", "x"]
    assert (out / "sessions").is_dir()
    assert (out / "pi-agent" / "auth.json").is_file()


def test_main_refuses_without_a_command(sut, tmp_path, sandbox_dirs, capsys):
    home, worktree = sandbox_dirs
    code = sut.main([
        "--home",
        str(home),
        "--out",
        str(tmp_path),
        "--worktree",
        str(worktree),
        "--checkout",
        str(tmp_path),
    ])
    assert code == 2
    assert "no command to run" in capsys.readouterr().err


def test_main_refuses_without_the_read_token(sut, tmp_path, sandbox_dirs, capsys):
    home, worktree = sandbox_dirs
    sut.read_token_path(home).unlink()
    code = sut.main([
        "--home",
        str(home),
        "--out",
        str(tmp_path),
        "--worktree",
        str(worktree),
        "--checkout",
        str(tmp_path),
        "--",
        "pi",
    ])
    assert code == 2
    assert "read token missing" in capsys.readouterr().err


def test_main_wraps_the_sandbox_in_a_user_scope(sut, tmp_path, sandbox_dirs, mocker):
    home, worktree = sandbox_dirs
    mocker.patch.object(sut, "user_scope_available", return_value=True)
    execvp = mocker.patch.object(sut.os, "execvp")
    code = sut.main([
        "--home",
        str(home),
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


def test_main_execs_bwrap_directly_without_a_user_scope(sut, tmp_path, sandbox_dirs, mocker):
    home, worktree = sandbox_dirs
    mocker.patch.object(sut, "user_scope_available", return_value=False)
    execvp = mocker.patch.object(sut.os, "execvp")
    code = sut.main([
        "--home",
        str(home),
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
    assert execvp.call_args.args[0] == "bwrap"
