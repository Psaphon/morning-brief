"""Tests for scripts/run-pipeline.sh: the container user under rootless vs rootful Docker.

Runs the real script against a fake `docker` on PATH that reports the daemon's
security options and records how compose was invoked.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = PROJECT_ROOT / "scripts" / "run-pipeline.sh"

# A bash function, not a file on PATH: hub mounts /tmp noexec, and bash skips a
# PATH entry it can't execute, which once fell through to the real docker and ran
# the pipeline. Functions win over PATH, and PATH below holds no docker at all.
FAKE_DOCKER = """() {
    if [[ "$1" == info ]]; then
        [[ -n "${FAKE_DOCKER_INFO_FAILS:-}" ]] && return 1
        echo "$FAKE_SECURITY_OPTIONS"
        return 0
    fi
    echo "MB_UID=${MB_UID} MB_GID=${MB_GID} ARGS=$*"
    return "${FAKE_COMPOSE_EXIT:-0}"
}"""

TOOLS = ("bash", "dirname", "grep", "id")


def _run(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in TOOLS:
        link = bin_dir / tool
        if not link.exists():
            link.symlink_to(shutil.which(tool))
    full_env = {
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "BASH_FUNC_docker%%": FAKE_DOCKER,
        **env,
    }
    return subprocess.run(
        [str(bin_dir / "bash"), str(SCRIPT)],
        capture_output=True,
        text=True,
        env=full_env,
        check=False,
    )


def test_no_real_docker_reachable(tmp_path: Path) -> None:
    result = _run(tmp_path, FAKE_SECURITY_OPTIONS="[]")
    assert "ARGS=compose up" in result.stdout, result.stderr


def test_rootless_runs_as_container_root(tmp_path: Path) -> None:
    # Under rootless, container uid 0 is the host user; the image's own user maps
    # to a subordinate uid that can't write data/ (proven on hub, 2026-09-29).
    out = _run(tmp_path, FAKE_SECURITY_OPTIONS='["name=seccomp","name=rootless"]').stdout
    assert "MB_UID=0 MB_GID=0" in out


def test_rootful_runs_as_host_user(tmp_path: Path) -> None:
    out = _run(tmp_path, FAKE_SECURITY_OPTIONS='["name=seccomp,profile=builtin"]').stdout
    assert f"MB_UID={os.getuid()} MB_GID={os.getgid()}" in out


def test_unreachable_daemon_falls_back_to_host_user(tmp_path: Path) -> None:
    out = _run(tmp_path, FAKE_DOCKER_INFO_FAILS="1").stdout
    assert f"MB_UID={os.getuid()} MB_GID={os.getgid()}" in out


def test_builds_and_returns_the_pipeline_exit_code(tmp_path: Path) -> None:
    result = _run(tmp_path, FAKE_SECURITY_OPTIONS="[]", FAKE_COMPOSE_EXIT="3")
    assert result.returncode == 3
    assert "compose up --build --abort-on-container-exit --exit-code-from morning-brief" in (
        result.stdout
    )


@pytest.mark.parametrize("name", ["run-pipeline.sh", "install-user-units.sh"])
def test_scripts_are_executable(name: str) -> None:
    # systemd execs ExecStart directly; a missing +x bit fails the unit at 04:15.
    assert os.access(PROJECT_ROOT / "scripts" / name, os.X_OK)


# --- Compose files: credentials and the link directory (radar-flags) -----------------

BASE = "ARGS=compose up --build"
CREDS = "-f docker-compose.credentials.yml"
LINK = "-f docker-compose.link.yml"


def _setup(tmp_path: Path, *, credential: bool, link: bool) -> dict[str, str]:
    env = {"FAKE_SECURITY_OPTIONS": "[]"}
    if credential:
        creds = tmp_path / "creds"
        creds.mkdir()
        (creds / "anthropic_api_key").write_text("fictional-key")
        env["CREDENTIALS_DIRECTORY"] = str(creds)
    if link:
        shared = tmp_path / "shared"
        (shared / "interests").mkdir(parents=True)
        (shared / "flags").mkdir()
        env["MORNING_BRIEF_LINK_DIR"] = str(shared)
    return env


@pytest.mark.parametrize(
    ("credential", "link", "expected"),
    [
        (False, False, BASE),
        (True, False, f"ARGS=compose -f docker-compose.yml {CREDS} up --build"),
        (False, True, f"ARGS=compose -f docker-compose.yml {LINK} up --build"),
        (True, True, f"ARGS=compose -f docker-compose.yml {CREDS} {LINK} up --build"),
    ],
)
def test_compose_files_for_credential_and_link_dir(
    tmp_path: Path, credential: bool, link: bool, expected: str
) -> None:
    result = _run(tmp_path, **_setup(tmp_path, credential=credential, link=link))
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout


@pytest.mark.parametrize("missing", ["interests", "flags"])
def test_link_dir_needs_both_subdirectories(tmp_path: Path, missing: str) -> None:
    env = _setup(tmp_path, credential=False, link=True)
    (Path(env["MORNING_BRIEF_LINK_DIR"]) / missing).rmdir()
    out = _run(tmp_path, **env).stdout
    assert BASE in out and LINK not in out


def test_link_dir_that_does_not_exist_changes_nothing(tmp_path: Path) -> None:
    out = _run(tmp_path, FAKE_SECURITY_OPTIONS="[]", MORNING_BRIEF_LINK_DIR=str(tmp_path / "x"))
    assert BASE in out.stdout


def test_link_override_mounts_only_the_two_subdirectories() -> None:
    import yaml

    data = yaml.safe_load((PROJECT_ROOT / "docker-compose.link.yml").read_text())
    svc = data["services"]["morning-brief"]
    assert svc["volumes"] == [
        "${MORNING_BRIEF_LINK_DIR}/interests:/app/link/interests:ro",
        "${MORNING_BRIEF_LINK_DIR}/flags:/app/link/flags",
    ]
    assert svc["environment"] == ["MORNING_BRIEF_LINK_DIR=/app/link"]
