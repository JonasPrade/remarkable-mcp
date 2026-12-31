"""deploy/update.sh: switches the pinned version, and rolls back on failure.

docker and curl are replaced by stubs on PATH, so the test needs neither.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent / "deploy" / "update.sh"
SHA = "02ccf3a" + "0" * 33

COMPOSE = """services:
  remarkable-mcp:
    image: remarkable-mcp:jp-v2.1.0-2
    container_name: remarkable-mcp
"""
DOCKERFILE = (
    "FROM python:3.12-slim\n"
    'RUN pip install --no-cache-dir "https://github.com/JonasPrade/remarkable-mcp'
    '/archive/refs/tags/jp-v2.1.0-2.zip"\n'
)

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def server(tmp_path):
    srv = tmp_path / "srv"
    (srv / "mcp").mkdir(parents=True)
    (srv / "docker-compose.yml").write_text(COMPOSE)
    (srv / "mcp" / "Dockerfile").write_text(DOCKERFILE)
    shutil.copy(SCRIPT, srv / "update.sh")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    _stub(
        bin_dir / "curl",
        'case "$*" in\n'
        """  */compare/*) echo "{\\"status\\": \\"${COMPARE:-behind}\\"}" ;;\n"""
        f'  *raw.githubusercontent*) cat "{srv}/update.sh" ;;\n'
        f'  *) echo -n "{SHA}" ;;\n'
        "esac\n",
    )
    _stub(
        bin_dir / "docker",
        f'echo "$* | $(grep -o "image: .*" {srv}/docker-compose.yml)" >> {log}\n'
        'if [[ "$1" == build && -n "${FAIL_BUILD:-}" ]]; then exit 1; fi\n'
        'if [[ "$1" == build ]]; then echo build-details; fi\n'
        'if [[ "$1" == inspect ]]; then echo true; fi\n'
        'if [[ "$1 $2" == "image ls" ]]; then\n'
        "  printf '%s\\n' jp-02ccf3a jp-1111111 jp-v2.1.0-2; fi\n",
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REMARKABLE_MCP_SMOKE_DELAY": "0",
    }
    return srv, log, env


def _run(srv, env, *args):
    return subprocess.run(
        ["bash", str(srv / "update.sh"), *args], env=env, capture_output=True, text=True
    )


def test_update_pins_commit_and_restarts(server):
    srv, log, env = server
    _stub(srv / "smoke.sh", "exit 0\n")

    result = _run(srv, env, "main")

    assert result.returncode == 0, result.stderr
    assert f"/archive/{SHA}.zip" in (srv / "mcp" / "Dockerfile").read_text()
    assert "image: remarkable-mcp:jp-02ccf3a" in (srv / "docker-compose.yml").read_text()
    calls = log.read_text()
    assert "build --pull -t remarkable-mcp:jp-02ccf3a mcp/" in calls
    assert "compose up -d | image: remarkable-mcp:jp-02ccf3a" in calls


def test_failed_smoke_test_rolls_back(server):
    srv, log, env = server
    _stub(srv / "smoke.sh", "exit 1\n")

    result = _run(srv, env)

    assert result.returncode != 0
    assert (srv / "docker-compose.yml").read_text() == COMPOSE
    assert (srv / "mcp" / "Dockerfile").read_text() == DOCKERFILE
    assert log.read_text().splitlines()[-1] == "compose up -d | image: remarkable-mcp:jp-v2.1.0-2"


def test_failed_build_rolls_back_without_starting_new_image(server):
    srv, log, env = server
    env["FAIL_BUILD"] = "1"

    result = _run(srv, env)

    assert result.returncode != 0
    assert (srv / "docker-compose.yml").read_text() == COMPOSE
    assert "jp-02ccf3a" not in "".join(
        line for line in log.read_text().splitlines() if line.startswith("compose")
    )


def test_same_version_is_a_no_op(server):
    srv, log, env = server
    (srv / "docker-compose.yml").write_text(COMPOSE.replace("jp-v2.1.0-2", "jp-02ccf3a"))

    result = _run(srv, env)

    assert result.returncode == 0
    assert "nichts zu tun" in result.stdout
    assert not log.exists()


def _run_ssh(srv, env, command):
    return _run(srv, {**env, "SSH_ORIGINAL_COMMAND": command}, "--ssh")


def test_ssh_deploys_commit_on_main_and_keeps_details_on_the_server(server):
    srv, log, env = server

    result = _run_ssh(srv, env, SHA)

    assert result.returncode == 0, result.stderr
    assert "image: remarkable-mcp:jp-02ccf3a" in (srv / "docker-compose.yml").read_text()
    assert "Fertig" in result.stdout
    assert "build-details" not in result.stdout + result.stderr
    assert "build-details" in (srv / "update.log").read_text()


@pytest.mark.parametrize("command", ["", "main", "02ccf3a", f"{SHA}; id", "--ssh"])
def test_ssh_accepts_only_a_full_sha(server, command):
    srv, log, env = server

    result = _run_ssh(srv, env, command)

    assert result.returncode != 0
    assert (srv / "docker-compose.yml").read_text() == COMPOSE
    assert not log.exists()


@pytest.mark.parametrize("status", ["ahead", "diverged"])
def test_ssh_rejects_commit_outside_main(server, status):
    srv, log, env = server

    result = _run_ssh(srv, {**env, "COMPARE": status}, SHA)

    assert result.returncode != 0
    assert "liegt nicht auf main" in result.stdout
    assert not log.exists()


def test_ssh_reports_rollback(server):
    srv, _, env = server
    _stub(srv / "smoke.sh", "echo smoke-details; exit 1\n")

    result = _run_ssh(srv, env, SHA)

    assert result.returncode != 0
    assert "jp-v2.1.0-2 ist wieder gestartet" in result.stdout
    assert "smoke-details" not in result.stdout + result.stderr
    assert (srv / "docker-compose.yml").read_text() == COMPOSE


def test_ssh_finishes_when_the_connection_drops(server):
    srv, _, env = server
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        code = subprocess.call(
            ["bash", str(srv / "update.sh"), "--ssh"],
            env={**env, "SSH_ORIGINAL_COMMAND": SHA},
            stdout=write_end,
            stderr=write_end,
        )
    finally:
        os.close(write_end)

    assert code == 0
    assert "image: remarkable-mcp:jp-02ccf3a" in (srv / "docker-compose.yml").read_text()


def test_only_older_commit_images_are_removed(server):
    srv, log, env = server

    assert _run(srv, env).returncode == 0

    removed = [line for line in log.read_text().splitlines() if line.startswith("image rm")]
    assert [line.split(" | ")[0] for line in removed] == ["image rm remarkable-mcp:jp-1111111"]


def test_second_update_at_the_same_time_is_refused(server):
    srv, log, env = server
    holder = subprocess.Popen(
        ["flock", str(srv / ".update.lock"), "-c", "echo locked; read _"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    holder.stdout.readline()
    try:
        result = _run(srv, env)
    finally:
        holder.communicate("\n")

    assert result.returncode != 0
    assert "anderes Update" in result.stderr
    assert not log.exists()
