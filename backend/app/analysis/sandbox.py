"""Where repo code runs.

DockerSandbox is the real one: one throwaway container per run, CPU/memory/
process limits, no extra privileges, and its network is cut after
dependencies are installed. LocalSandbox runs commands in a temp folder on the
worker itself; it exists for development and tests only and is refused in
production, because it does not isolate untrusted code.
"""

import glob
import io
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.config import Settings

log = logging.getLogger(__name__)

MAX_OUTPUT = 200_000  # characters kept per command
RESULTS_DIR = "/tmp/rino"  # inside the sandbox; outside the repo so results can't collide with repo files


@dataclass
class ExecResult:
    exit_code: int
    output: str
    timed_out: bool = False


def _clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    half = MAX_OUTPUT // 2
    return f"{text[:half]}\n\n… output trimmed ({len(text) - MAX_OUTPUT} characters) …\n\n{text[-half:]}"


class Sandbox(ABC):
    """One isolated workspace holding a copy of the repo at /work (or equivalent)."""

    repo_root = "/work"  # where the repo lives inside the sandbox (paths in tool output start here)

    @abstractmethod
    def start(self, repo_dir: str, python_version: str) -> None: ...

    @abstractmethod
    def run(self, command: list[str], timeout: int, shell: bool = False) -> ExecResult:
        """Run in the repo folder. With shell=True, command[0] is a shell string."""

    @abstractmethod
    def cut_network(self) -> None: ...

    @abstractmethod
    def read_file(self, path: str) -> str | None:
        """Read a file the sandbox produced (absolute path inside the sandbox)."""

    @abstractmethod
    def results_path(self, name: str) -> str: ...

    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ----------------------------------------------------------------------------- Docker


class DockerSandbox(Sandbox):
    def __init__(self, settings: Settings, run_id: str):
        import docker  # imported here so the API process doesn't need the Docker SDK at import time

        self.settings = settings
        self.run_id = run_id
        self.client = docker.from_env()
        self.container = None
        self.network = None

    def start(self, repo_dir: str, python_version: str) -> None:
        image = self.settings.sandbox_image.format(version=python_version)
        try:
            self.client.images.get(image)
        except Exception:
            log.info("Pulling sandbox image %s", image)
            self.client.images.pull(image)

        name = f"rino-run-{self.run_id[:12]}-{uuid.uuid4().hex[:6]}"
        self.network = self.client.networks.create(name, driver="bridge", labels={"rino.run": self.run_id})
        self.container = self.client.containers.run(
            image,
            command=["sleep", "infinity"],
            name=name,
            detach=True,
            network=self.network.name,
            working_dir="/work",
            mem_limit=self.settings.sandbox_memory,
            nano_cpus=int(self.settings.sandbox_cpus * 1e9),
            pids_limit=512,
            cap_drop=["ALL"],
            # Enough for pip to install packages as root inside the container; nothing more.
            cap_add=["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"],
            security_opt=["no-new-privileges"],
            labels={"rino.run": self.run_id},
            environment={
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "PIP_NO_INPUT": "1",
                "PIP_ROOT_USER_ACTION": "ignore",  # root is fine inside a throwaway container
                "PYTHONDONTWRITEBYTECODE": "1",
                "HOME": "/root",
            },
        )
        self.container.exec_run(["mkdir", "-p", "/work", RESULTS_DIR])
        self.container.put_archive("/work", _tar_dir(repo_dir))

    def run(self, command: list[str], timeout: int, shell: bool = False) -> ExecResult:
        body = ["sh", "-c", command[0]] if shell else command
        # `timeout` inside the container: the Docker API has no exec timeout.
        exit_code, output = self.container.exec_run(
            ["timeout", "-s", "KILL", str(max(1, timeout))] + body, workdir="/work", demux=False
        )
        text = (output or b"").decode("utf-8", errors="replace")
        return ExecResult(exit_code=exit_code, output=_clip(text), timed_out=exit_code in (124, 137))

    def cut_network(self) -> None:
        self.network.disconnect(self.container, force=True)

    def read_file(self, path: str) -> str | None:
        try:
            stream, _ = self.container.get_archive(path)
        except Exception:
            return None
        buf = io.BytesIO(b"".join(stream))
        with tarfile.open(fileobj=buf) as tar:
            member = tar.next()
            if member is None or not member.isfile():
                return None
            fh = tar.extractfile(member)
            return fh.read().decode("utf-8", errors="replace") if fh else None

    def results_path(self, name: str) -> str:
        return f"{RESULTS_DIR}/{name}"

    def close(self) -> None:
        for obj in (self.container, self.network):
            if obj is None:
                continue
            try:
                obj.remove(force=True) if obj is self.container else obj.remove()
            except Exception as exc:  # cleanup must never hide the real result
                log.warning("Sandbox cleanup failed: %s", exc)


def _tar_dir(path: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for entry in os.listdir(path):
            tar.add(os.path.join(path, entry), arcname=entry)
    return buf.getvalue()


# ----------------------------------------------------------------------------- Local (dev/tests only)


class LocalSandbox(Sandbox):
    """Runs in a temp folder with its own virtualenv. NOT isolated; dev and tests only."""

    def __init__(self, settings: Settings, run_id: str):
        if settings.is_production:
            raise RuntimeError("The local sandbox is not allowed in production")
        self.settings = settings
        self.root = tempfile.mkdtemp(prefix=f"rino-local-{run_id[:8]}-")
        self.work = os.path.join(self.root, "work")
        self.results = os.path.join(self.root, "results")
        self.venv = os.path.join(self.root, "venv")
        self.repo_root = self.work

    def start(self, repo_dir: str, python_version: str) -> None:
        shutil.copytree(repo_dir, self.work)
        os.makedirs(self.results)
        subprocess.run([sys.executable, "-m", "venv", self.venv], check=True, capture_output=True)
        # Let the venv see the worker's own packages (pytest, pylint, bandit), so dev
        # machines and tests don't download the tools on every run.
        site_dirs = glob.glob(os.path.join(self.venv, "lib", "python*", "site-packages"))
        if site_dirs:
            with open(os.path.join(site_dirs[0], "rino-worker.pth"), "w") as fh:
                fh.write(sysconfig.get_paths()["purelib"] + "\n")

    def _env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "SESSION_", "DATABASE_", "ANTHROPIC_"))}
        env["PATH"] = f"{self.venv}/bin:{env.get('PATH', '')}"
        env["VIRTUAL_ENV"] = self.venv
        env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def run(self, command: list[str], timeout: int, shell: bool = False) -> ExecResult:
        command = [c.replace(RESULTS_DIR, self.results) for c in command]
        try:
            proc = subprocess.run(
                command[0] if shell else command,
                shell=shell,
                cwd=self.work,
                env=self._env(),
                capture_output=True,
                timeout=max(1, timeout),
            )
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or b"") + (exc.stderr or b"")
            return ExecResult(137, _clip(out.decode("utf-8", errors="replace")), timed_out=True)
        out = (proc.stdout or b"") + (proc.stderr or b"")
        return ExecResult(proc.returncode, _clip(out.decode("utf-8", errors="replace")))

    def cut_network(self) -> None:
        pass  # not possible without isolation; one reason this sandbox is dev-only

    def read_file(self, path: str) -> str | None:
        path = path.replace(RESULTS_DIR, self.results)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return None

    def results_path(self, name: str) -> str:
        return f"{RESULTS_DIR}/{name}"

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def make_sandbox(settings: Settings, run_id: str) -> Sandbox:
    if settings.sandbox_mode == "local":
        return LocalSandbox(settings, run_id)
    return DockerSandbox(settings, run_id)
