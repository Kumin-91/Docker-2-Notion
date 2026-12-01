"""Verify the Jenkins shell stages and Compose deployment inputs."""

import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml


_REPO = Path(__file__).resolve().parents[1]


def _stage_script(pipeline, stage):
    match = re.search(
        rf"stage\('{re.escape(stage)}'\).*?sh(?:\s+|\(script:\s*)'''(.*?)'''",
        pipeline,
        re.S,
    )
    assert match is not None
    return match.group(1).replace("\\\n", "")


@pytest.mark.parametrize("container_exit, expected_success", [(0, True), (1, False), (2, False)])
def test_test_stage_checks_container_exit_status(tmp_path, container_exit, expected_success):
    pipeline = (_REPO / "Jenkinsfile").read_text()
    script = _stage_script(pipeline, "Test")
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$*" >> "$D2N_TEST_COMMANDS"\n'
        'case "$1" in\n'
        '    create) echo test-container-id ;;\n'
        f'    inspect) echo {container_exit} ;;\n'
        'esac\n'
    )
    fake_docker.chmod(0o755)
    fake_git = tmp_path / "git"
    fake_git.write_text('#!/bin/sh\nprintf "archive"\n')
    fake_git.chmod(0o755)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script], capture_output=True, text=True, timeout=5,
        env={
            **os.environ, "PATH": str(tmp_path) + os.pathsep + os.defpath,
            "D2N_TEST_COMMANDS": str(tmp_path / "commands.txt"), "TMPDIR": str(temp_dir),
        },
    )
    assert (result.returncode == 0) is expected_success
    assert list(temp_dir.iterdir()) == []
    commands = (tmp_path / "commands.txt").read_text().splitlines()
    assert commands[0].startswith(
        "create --workdir /workspace --env TEST_REQUIREMENTS --env MYPY_TARGETS python:3.14-trixie "
    )
    assert commands[-4].startswith(f"cp {temp_dir}/jenkins-source.")
    assert commands[-4].endswith(" test-container-id:/tmp/source.tar")
    assert commands[-3:] == [
        "start --attach test-container-id",
        "inspect --format {{.State.ExitCode}} test-container-id",
        "rm -f test-container-id",
    ]


def test_test_stage_copies_checked_out_commit(tmp_path):
    script = _stage_script((_REPO / "Jenkinsfile").read_text(), "Test")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    inputs = ["main.py", "src/client.py", "config/settings.py", "tests/test_example.py",
              "pyproject.toml", "requirements.txt", "requirements-dev.txt", "Jenkinsfile",
              "Dockerfile", "docker-compose.yaml", "README.md"]
    for name in inputs:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "-c", "commit.gpgSign=false", "-c",
                    "core.hooksPath=/dev/null", "commit", "-qm", "fixture"], check=True)
    (repo / "config" / ".env").write_text("private")
    (repo / "untracked.txt").write_text("private")
    (repo / "main.py").write_text("uncommitted change")
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        'create) echo test-container-id ;;\n'
        'cp) cp "$2" "$D2N_ARCHIVE" ;;\n'
        'inspect) echo 0 ;;\n'
        'esac\n'
    )
    fake_docker.chmod(0o755)
    archive = tmp_path / "copied.tar"
    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script], cwd=repo, capture_output=True, text=True, check=False,
        timeout=10, env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.defpath,
                         "TMPDIR": str(tmp_path), "D2N_ARCHIVE": str(archive)},
    )
    assert result.returncode == 0, result.stderr
    with tarfile.open(archive) as copied:
        files = {member.name for member in copied if member.isfile()}
        main = copied.extractfile("main.py")
        assert main is not None and main.read() == b"main.py"
    assert files == set(inputs)


def test_test_stage_stops_and_cleans_up_if_archive_fails(tmp_path):
    script = _stage_script((_REPO / "Jenkinsfile").read_text(), "Test")
    fake_git = tmp_path / "git"
    fake_git.write_text('#!/bin/sh\nexit 1\n')
    fake_git.chmod(0o755)
    fake_docker = tmp_path / "docker"
    fake_docker.write_text('#!/bin/sh\ntouch "$D2N_DOCKER_CALLED"\n')
    fake_docker.chmod(0o755)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script], capture_output=True, text=True, timeout=5, check=False,
        env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.defpath,
             "TMPDIR": str(temp_dir), "D2N_DOCKER_CALLED": str(tmp_path / "called")},
    )
    assert result.returncode != 0
    assert not (tmp_path / "called").exists()
    assert list(temp_dir.iterdir()) == []


def test_docker_build_stage_uses_registry_tag_and_build_metadata(tmp_path):
    pipeline = (_REPO / "Jenkinsfile").read_text()
    script = _stage_script(pipeline, "Build Docker image")
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        '#!/bin/sh\n'
        '[ "$DOCKER_BUILDKIT" = 1 ] || exit 2\n'
        'printf "%s\\n" "$@"\n'
    )
    fake_docker.chmod(0o755)

    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script], capture_output=True, text=True, timeout=5,
        env={
            **os.environ, "PATH": str(tmp_path), "DOCKER_BUILDKIT": "1",
            "DEPLOY_IMAGE": "registry.example/d2n:build-42",
            "BUILD_TIMESTAMP": "2026-11-26T09:00:00Z", "BUILD_NUMBER": "42",
        },
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "build", "--build-arg", "BUILD_TIMESTAMP=2026-11-26T09:00:00Z",
        "--build-arg", "BUILD_NUMBER=42", "--tag", "registry.example/d2n:build-42", ".",
    ]


def test_portainer_deploy_passes_notion_credential_and_mounts_socket_read_only():
    pipeline = (_REPO / "Jenkinsfile").read_text()
    assert "NOTION_API_KEY_CREDENTIAL_ID = 'NOTION_API_KEY'" in pipeline
    deploy = pipeline.split("stage('Deploy via Portainer')", 1)[1].split("\n    post {", 1)[0]
    assert "credentialsId: env.NOTION_API_KEY_CREDENTIAL_ID, variable: 'NOTION_API_KEY'" in deploy
    assert "stackName: env.PRJ_NAME" in deploy
    assert "stackFileContent: readFile('docker-compose.yaml')" in deploy
    assert re.findall(r"(?m)^\s+\|(.+)$", deploy) == [
        "PRJ_NAME=${env.PRJ_NAME}",
        "DEPLOY_IMAGE=${env.DEPLOY_IMAGE}",
        "NOTION_API_KEY",
    ]

    config = yaml.safe_load((_REPO / "docker-compose.yaml").read_text())
    service = config["services"]["app-1"]
    assert service["environment"]["NOTION_API_KEY"] == "${NOTION_API_KEY:?}"
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in service["volumes"]
