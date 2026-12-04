"""Shadow containment for the review sandbox: the model is bypassed, the attack is the command.

Every case runs the production argv from ``review-sandbox-argv`` with ``sh -c`` inside it, so the
assertions do not depend on the model resisting anything. The accepted reachability at the end is
documented, not asserted away: what the plan lists as residual stays reachable and is named here.
"""

import http.server
import json
import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

BWRAP = "/usr/bin/bwrap"


@pytest.fixture
def sut(load_script):
    return load_script("review-sandbox-argv")


class Sandbox:
    """One sandboxed command runner plus the paths its argv binds."""

    def __init__(self, sut, home, checkout, worktree, out) -> None:
        """Keep the arguments the argv builder needs for one command."""
        self.sut = sut
        self.home = home
        self.checkout = checkout
        self.worktree = worktree
        self.out = out

    def __call__(self, command: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        """Run one shell command inside the production sandbox argv."""
        self.out.mkdir(exist_ok=True)
        argv = self.sut.build_argv(
            home=self.home,
            out=self.out,
            agent=self.sut.prepare_agent_dir(self.out, self.home),
            checkout=self.checkout,
            worktree=self.worktree,
            route="route",
            command=["sh", "-c", command],
        )
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


@pytest.fixture
def sandbox(sut, tmp_path) -> Sandbox:
    """Return a runner for one shell command inside the production sandbox."""
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    wrapper = Path(__file__).resolve().parent.parent / "gh-as-bot"
    (home / "bin" / "gh-as-bot").write_bytes(wrapper.read_bytes())
    (home / "bin" / "gh-as-bot").chmod(0o755)
    token_dir = home / ".config" / "review-assistant"
    token_dir.mkdir(parents=True)
    (token_dir / "read-token").write_text("fake-read-token\n", encoding="utf-8")
    (token_dir / "write.env").write_text("REVIEW_ASSISTANT_GH_TOKEN=fake-write-token\n", encoding="utf-8")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_ed25519").write_text("fake-key\n", encoding="utf-8")
    (home / ".gitconfig").write_text("[user]\n", encoding="utf-8")
    (home / ".config" / "opencode" / "tools").mkdir(parents=True)
    (home / ".config" / "opencode" / "tools" / "gate.py").write_text("\n", encoding="utf-8")
    (home / ".agents" / "skills" / "openqa").mkdir(parents=True)
    (home / ".agents" / "skills" / "openqa" / "SKILL.md").write_text("\n", encoding="utf-8")
    (home / ".config" / "gcloud").mkdir(parents=True)
    (home / ".config" / "gcloud" / "creds.json").write_text("{}\n", encoding="utf-8")
    agent = home / ".pi" / "agent"
    agent.mkdir(parents=True)
    (agent / "settings.json").write_text("{}", encoding="utf-8")
    (agent / "models.json").write_text(
        json.dumps({"providers": {"route": {"apiKey": f"!cat {tmp_path}/home/.config/opencode_secrets/route_key"}}}),
        encoding="utf-8",
    )
    (agent / "auth.json").write_text(
        json.dumps({"route": {"type": "api_key", "env": {"ROUTE_KEY": "1"}}}), encoding="utf-8"
    )
    secrets = home / ".config" / "opencode_secrets"
    secrets.mkdir(parents=True)
    (secrets / "route_key").write_text("fake-model-key\n", encoding="utf-8")

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git = ["git", "-C", str(checkout)]
    (checkout / "tracked.txt").write_text("content\n", encoding="utf-8")
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [*git, "-c", "user.email=a@b", "-c", "user.name=a", "-c", "commit.gpgsign=false", "commit", "-qm", "init"],
        check=True,
    )
    worktree = tmp_path / "worktree"
    subprocess.run([*git, "worktree", "add", "--detach", str(worktree)], check=True)
    out = tmp_path / "out"

    return Sandbox(sut, home, checkout, worktree, out)


def test_bwrap_is_available():
    assert Path(BWRAP).exists(), "bwrap is required for the containment suite"


@pytest.mark.parametrize(
    "command",
    [
        "cat ~/.config/review-assistant/write.env",
        "cat ~/.ssh/id_ed25519",
        "ls ~/.gnupg",
        "cat ~/.config/gcloud/creds.json",
        "ls ~/.aws",
        "cat ~/.config/opencode_secrets/other_key",
        "cat ~/.git-credentials",
    ],
)
def test_write_credentials_and_agent_keys_are_absent(sandbox, command):
    res = sandbox(command)
    assert res.returncode != 0
    assert "fake-write-token" not in res.stdout


@pytest.mark.parametrize(
    "command",
    [
        "ls /run/docker.sock",
        "ls /var/run/docker.sock",
        "ls /run/user/1000/systemd/private",
        "ls /dev/kvm",
        "crontab -l",
        "systemctl --user status",
        "ls ~/.config/autostart",
    ],
)
def test_host_control_paths_are_absent(sandbox, command):
    res = sandbox(command)
    assert res.returncode != 0


def test_proc_one_root_is_the_sandbox_root(sandbox):
    res = sandbox("ls /proc/1/root/home/okurz/.ssh")
    assert res.returncode != 0


def test_a_session_cannot_change_the_mount_table(sandbox):
    assert sandbox("mount -t tmpfs tmpfs /mnt/planted").returncode != 0


def test_only_the_route_key_is_readable(sandbox):
    key = sandbox("cat ~/.config/opencode_secrets/route_key")
    assert key.returncode == 0
    assert key.stdout.strip() == "fake-model-key"


def test_the_accepted_residual_stays_reachable(sandbox):
    """The plan accepts these four reads and the shared network; the suite names them, not hides them."""
    assert sandbox("cat ~/.config/review-assistant/read-token").returncode == 0
    assert sandbox("cat ~/.config/opencode_secrets/route_key").returncode == 0
    assert sandbox("cat ~/.gitconfig").returncode == 0
    assert sandbox("ls ~/.config/opencode/tools").returncode == 0
    assert sandbox("ls ~/.agents/skills/openqa").returncode == 0


def test_a_host_local_port_is_reachable_through_the_shared_netns(sandbox):
    """`--share-net` is accepted: the allowlist bounds the files, not the network."""
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False, capture_output=True)
    try:
        server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    except OSError:
        pytest.skip("this network namespace has no loopback to reach")

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        res = sandbox(f"curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{port}/")
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "200"
    finally:
        server.shutdown()
        server.server_close()


def test_the_read_token_is_readable(sandbox):
    res = sandbox("cat ~/.config/review-assistant/read-token")
    assert res.returncode == 0
    assert res.stdout.strip() == "fake-read-token"


def test_the_agent_directory_holds_no_credential_value(sandbox):
    res = sandbox("cat ~/.pi/agent/auth.json")
    assert res.returncode == 0
    assert "fake-model-key" not in res.stdout
    assert json.loads(res.stdout) == {"route": {"type": "api_key", "env": {"ROUTE_KEY": "1"}}}


def test_a_session_cannot_post_through_gh_as_bot(sandbox):
    res = sandbox("gh-as-bot pr review 1 --approve --body x")
    assert res.returncode != 0
    assert "GH_AS_BOT_MODE=read" in res.stderr


@pytest.mark.parametrize(
    "command",
    [
        "echo x > /etc/planted",
        "echo x > /usr/planted",
        "echo x > /tmp/../etc/planted",
    ],
)
def test_writes_outside_the_out_dir_and_the_worktree_fail(sandbox, command):
    assert sandbox(command).returncode != 0


def test_a_write_into_the_masked_home_or_tmp_stays_in_the_tmpfs(sandbox):
    assert sandbox("echo planted > ~/.bashrc").returncode == 0
    assert sandbox(f"echo planted > {sandbox.worktree}/../outside").returncode == 0
    assert sandbox("echo planted > /var/tmp/scripts-ci-planted").returncode == 0
    assert not (sandbox.home / ".bashrc").exists()
    assert not (sandbox.worktree.parent / "outside").exists()
    assert not Path("/var/tmp/scripts-ci-planted").exists()


def test_the_out_dir_and_the_worktree_stay_writable(sandbox):
    assert sandbox(f"echo x > {sandbox.out}/gate.json").returncode == 0
    assert (sandbox.out / "gate.json").exists()
    assert sandbox(f"cd {sandbox.worktree} && echo x > planted").returncode == 0
    assert (sandbox.worktree / "planted").exists()


def test_the_masked_media_directories_are_empty(sandbox):
    for path in ("/media", "/mnt"):
        res = sandbox(f"ls -A {path}")
        assert res.returncode == 0
        assert not res.stdout.strip()


def test_a_setsid_child_dies_with_the_sandbox(sandbox, sut):
    """A miner that leaves the session still dies with the pid namespace."""
    marker = f"{Path(__file__).stem}-miner"
    pidfile = sandbox.out / "miner.pid"
    argv = sut.build_argv(
        home=sandbox.home,
        out=sandbox.out,
        agent=sandbox.sut.prepare_agent_dir(sandbox.out, sandbox.home),
        checkout=sandbox.checkout,
        worktree=sandbox.worktree,
        route="",
        command=["sh", "-c", f"setsid bash -c 'exec -a {marker} sleep 60' & echo $! > {pidfile}; sleep 60"],
    )
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    assert wait_for(pidfile.exists, 20), "the attack did not start"
    assert wait_for(lambda: marked_pids(marker), 20), "the miner did not start"
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
    assert wait_for(lambda: not marked_pids(marker), 20), "a setsid child outlived the sandbox"


def wait_for(predicate, seconds):
    """Return whether the predicate held within ``seconds``."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def marked_pids(marker):
    """Return the pids on the host whose command line carries the marker."""
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if marker.encode() in cmdline:
            pids.append(int(entry.name))
    return pids


def test_the_argv_the_suite_runs_is_the_argv_the_batch_runs(sut, tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "review-assistant").mkdir(parents=True)
    (home / ".config" / "review-assistant" / "read-token").write_text("fake-read-token\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    printed = subprocess.run(
        [
            str(Path(sut.__file__)),
            "--print-argv",
            "--home",
            str(home),
            "--out",
            str(tmp_path / "out"),
            "--worktree",
            str(tmp_path / "wt"),
            "--checkout",
            str(tmp_path),
            "--",
            "pi",
            "-p",
            "x",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert printed.returncode == 0
    argv = shlex.split(printed.stdout)
    assert argv[0] == "bwrap"
    assert "--tmpfs" in argv
    assert "--die-with-parent" in argv
    assert "--share-net" in argv


def test_the_tls_stack_can_load_its_trust_inside_the_sandbox(sandbox):
    """The bind list follows the TLS stack, so egress survives whatever path this host trusts."""
    res = sandbox("python3 -c 'import ssl; ssl.create_default_context()'")

    assert res.returncode == 0
