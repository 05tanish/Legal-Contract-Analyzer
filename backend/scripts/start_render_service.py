"""Production-safe supervisor for running FastAPI (Uvicorn) and the
PostgreSQL indexing worker together inside a single Render Web Service.

Starts one Uvicorn server (`app.main:app`) and one managed `workers.indexing_worker`
process with shared environment, stdout/stderr log passthrough, bounded worker
restarts with fail-fast escalation, and graceful SIGTERM/SIGINT teardown.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Mapping, Sequence

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

try:
    from app.core.observability import configure_logging
except Exception:  # pragma: no cover - defensive fallback if invoked before package import
    configure_logging = None

logger = logging.getLogger("contractiq_supervisor")


@dataclass(frozen=True)
class SupervisorConfig:
    api_command: tuple[str, ...]
    worker_command: tuple[str, ...]
    cwd: str = _BACKEND_DIR
    worker_start_delay_seconds: float = 1.0
    worker_max_restarts: int = 3
    worker_restart_window_seconds: float = 120.0
    worker_restart_backoff_seconds: float = 2.0
    shutdown_grace_seconds: float = 15.0
    poll_interval_seconds: float = 0.2

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "SupervisorConfig":
        source = env or os.environ
        port = source.get("PORT", "10000").strip() or "10000"
        host = source.get("API_HOST", "0.0.0.0").strip() or "0.0.0.0"
        web_concurrency = max(1, int(source.get("WEB_CONCURRENCY", "1") or "1"))
        return cls(
            api_command=(
                sys.executable, "-m", "uvicorn", "app.main:app",
                "--host", host, "--port", port, "--workers", str(web_concurrency),
            ),
            worker_command=(sys.executable, "-m", "workers.indexing_worker"),
            cwd=_BACKEND_DIR,
            worker_start_delay_seconds=max(0.0, float(source.get("SUPERVISOR_WORKER_START_DELAY_SECONDS", "1.0"))),
            worker_max_restarts=max(0, int(source.get("SUPERVISOR_WORKER_MAX_RESTARTS", "3"))),
            worker_restart_window_seconds=max(1.0, float(source.get("SUPERVISOR_WORKER_RESTART_WINDOW_SECONDS", "120.0"))),
            worker_restart_backoff_seconds=max(0.1, float(source.get("SUPERVISOR_WORKER_RESTART_BACKOFF_SECONDS", "2.0"))),
            shutdown_grace_seconds=max(0.5, float(source.get("SUPERVISOR_SHUTDOWN_GRACE_SECONDS", "15.0"))),
            poll_interval_seconds=max(0.05, float(source.get("SUPERVISOR_POLL_INTERVAL_SECONDS", "0.2"))),
        )


def _child_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(base_env or os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    # Do NOT treat an ephemeral single-container filesystem as durable storage;
    # configure Cloudinary or explicitly set INDEXING_SHARED_UPLOADS=true only
    # when a real persistent shared volume is mounted.
    existing_path = env.get("PYTHONPATH", "")
    parts = [p for p in existing_path.split(os.pathsep) if p] if existing_path else []
    if _BACKEND_DIR not in parts:
        env["PYTHONPATH"] = os.pathsep.join([_BACKEND_DIR, *parts])
    return env


def _signal_process_group(proc: subprocess.Popen, sig: int) -> None:
    if proc.poll() is not None:
        return
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, sig)
        else:  # pragma: no cover - non-POSIX fallback
            proc.send_signal(sig)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.send_signal(sig)
        except OSError:
            pass


def _stop_processes(processes: Sequence[tuple[str, subprocess.Popen | None]], grace_seconds: float) -> None:
    active = [(name, proc) for name, proc in processes if proc is not None and proc.poll() is None]
    for name, proc in active:
        logger.info("supervisor_stopping_process", extra={"stage": "supervisor_shutdown", "provider": name})
        _signal_process_group(proc, signal.SIGTERM)

    deadline = time.monotonic() + max(0.2, grace_seconds)
    for name, proc in active:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            logger.warning("supervisor_killing_unresponsive_process", extra={
                "stage": "supervisor_shutdown", "provider": name,
            })
            _signal_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass


class ServiceSupervisor:
    """Supervises one API process and one indexing worker process."""

    def __init__(self, config: SupervisorConfig, env: Mapping[str, str] | None = None):
        self.config = config
        self.env = _child_env(env)
        self.api_proc: subprocess.Popen | None = None
        self.worker_proc: subprocess.Popen | None = None
        self._shutdown_signal: int | None = None
        self._worker_restart_timestamps: list[float] = []

    def _spawn(self, name: str, cmd: tuple[str, ...]) -> subprocess.Popen:
        proc = subprocess.Popen(
            cmd,
            cwd=self.config.cwd,
            env=self.env,
            start_new_session=True,
        )
        logger.info("supervisor_started_process", extra={
            "stage": "supervisor_start", "provider": name, "pid": proc.pid,
            "hostname": socket.gethostname(),
        })
        return proc

    def _request_shutdown(self, signum: int, _frame=None) -> None:
        if self._shutdown_signal is None:
            self._shutdown_signal = signum
            logger.info("supervisor_received_signal", extra={
                "stage": "supervisor_shutdown",
                "safe_error_message": f"Received signal {signum}",
            })

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to `seconds`; returns False if interrupted by shutdown or API exit."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._shutdown_signal is not None:
                return False
            if self.api_proc is not None and self.api_proc.poll() is not None:
                return False
            time.sleep(min(self.config.poll_interval_seconds, max(0.01, deadline - time.monotonic())))
        return True

    def request_shutdown(self, signum: int = signal.SIGTERM) -> None:
        self._request_shutdown(signum)

    def run(self) -> int:
        is_main = threading.current_thread() is threading.main_thread()
        prev_sigterm = signal.getsignal(signal.SIGTERM) if is_main else None
        prev_sigint = signal.getsignal(signal.SIGINT) if is_main else None
        if is_main:
            signal.signal(signal.SIGTERM, self._request_shutdown)
            signal.signal(signal.SIGINT, self._request_shutdown)

        exit_code = 0
        try:
            self.api_proc = self._spawn("api", self.config.api_command)
            if self.config.worker_start_delay_seconds > 0:
                if not self._sleep_interruptible(self.config.worker_start_delay_seconds):
                    if self._shutdown_signal is not None:
                        return 0
                    rc = self.api_proc.poll()
                    logger.error("supervisor_api_exited_during_startup", extra={
                        "stage": "supervisor_monitor", "status_code": rc,
                    })
                    return rc if rc and rc != 0 else 1

            self.worker_proc = self._spawn("indexing_worker", self.config.worker_command)

            while self._shutdown_signal is None:
                api_rc = self.api_proc.poll() if self.api_proc else None
                if api_rc is not None:
                    logger.error("supervisor_api_exited_unexpectedly", extra={
                        "stage": "supervisor_monitor", "status_code": api_rc,
                    })
                    exit_code = api_rc if api_rc != 0 else 1
                    break

                worker_rc = self.worker_proc.poll() if self.worker_proc else None
                if worker_rc is not None:
                    now = time.monotonic()
                    window = self.config.worker_restart_window_seconds
                    self._worker_restart_timestamps = [t for t in self._worker_restart_timestamps if now - t <= window]
                    logger.error("supervisor_worker_exited_unexpectedly", extra={
                        "stage": "supervisor_monitor", "status_code": worker_rc,
                        "retry_attempt": len(self._worker_restart_timestamps),
                    })
                    if len(self._worker_restart_timestamps) >= self.config.worker_max_restarts:
                        logger.critical("supervisor_worker_restarts_exhausted_failing_fast", extra={
                            "stage": "supervisor_monitor", "status_code": worker_rc,
                        })
                        exit_code = worker_rc if worker_rc != 0 else 1
                        break

                    attempt = len(self._worker_restart_timestamps)
                    self._worker_restart_timestamps.append(now)
                    backoff = min(10.0, self.config.worker_restart_backoff_seconds * (2 ** attempt))
                    logger.warning("supervisor_restarting_worker", extra={
                        "stage": "supervisor_monitor", "retry_attempt": attempt + 1,
                        "duration_ms": round(backoff * 1000, 2),
                    })
                    if not self._sleep_interruptible(backoff):
                        if self._shutdown_signal is None:
                            api_exit = self.api_proc.poll() if self.api_proc else 1
                            exit_code = api_exit if api_exit and api_exit != 0 else 1
                        break
                    self.worker_proc = self._spawn("indexing_worker", self.config.worker_command)
                    continue

                time.sleep(self.config.poll_interval_seconds)

            return exit_code
        finally:
            _stop_processes(
                [("indexing_worker", self.worker_proc), ("api", self.api_proc)],
                self.config.shutdown_grace_seconds,
            )
            if is_main and prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if is_main and prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)


def main() -> int:
    if configure_logging is not None:
        configure_logging(os.getenv("LOG_LEVEL", "INFO"))
    else:  # pragma: no cover
        logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    config = SupervisorConfig.from_env()
    logger.info("supervisor_initializing", extra={"stage": "supervisor_start"})
    return ServiceSupervisor(config).run()


if __name__ == "__main__":
    raise SystemExit(main())
