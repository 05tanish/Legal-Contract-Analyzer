from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import os
import signal
import socket
import subprocess
import sys
import time

import fitz
import httpx
import psutil
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.models import Base, Contract, IndexingJob
from app.services.ingestion.indexing_jobs import claim_next_indexing_job
from scripts.start_render_service import ServiceSupervisor, SupervisorConfig
from workers import indexing_worker


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _synthetic_pdf(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(50, 50, 550, 760), text, fontsize=11)
    return doc.tobytes()


def _worker_pids(supervisor_pid: int) -> list[int]:
    pids: list[int] = []
    for proc in psutil.Process(supervisor_pid).children(recursive=True):
        try:
            cmd = proc.cmdline() or []
            if proc.status() != psutil.STATUS_ZOMBIE and any("workers.indexing_worker" in part for part in cmd):
                pids.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
            continue
    return pids


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_supervisor_starts_both_processes_and_shuts_down_gracefully_without_orphans(tmp_path):
    api_pid_file = tmp_path / "api.pid"
    worker_pid_file = tmp_path / "worker.pid"
    env_file = tmp_path / "env.json"

    api_script = "\n".join([
        "import json, os, signal, time",
        f"open({str(api_pid_file)!r}, 'w').write(str(os.getpid()))",
        f"open({str(env_file)!r}, 'w').write(json.dumps({{'shared': os.environ.get('SHARED_CFG'), 'unbuf': os.environ.get('PYTHONUNBUFFERED'), 'shared_uploads': os.environ.get('INDEXING_SHARED_UPLOADS')}}))",
        "signal.signal(signal.SIGTERM, lambda *_: exit(0))",
        "print('api_stdout_ready', flush=True)",
        "while True:",
        "    time.sleep(0.1)",
    ])
    worker_script = "\n".join([
        "import os, signal, time",
        f"open({str(worker_pid_file)!r}, 'w').write(str(os.getpid()))",
        "signal.signal(signal.SIGTERM, lambda *_: exit(0))",
        "print('worker_stdout_ready', flush=True)",
        "while True:",
        "    time.sleep(0.1)",
    ])

    sup_code = "\n".join([
        "import sys",
        "from scripts.start_render_service import SupervisorConfig, ServiceSupervisor",
        f"cfg = SupervisorConfig(api_command=(sys.executable, '-c', {api_script!r}), worker_command=(sys.executable, '-c', {worker_script!r}), worker_start_delay_seconds=0.05, worker_max_restarts=2, shutdown_grace_seconds=5.0, poll_interval_seconds=0.05)",
        "raise SystemExit(ServiceSupervisor(cfg).run())",
    ])

    env = os.environ.copy()
    env["SHARED_CFG"] = "render-shared-secret"
    env["PYTHONPATH"] = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    proc = subprocess.Popen(
        [sys.executable, "-c", sup_code],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if api_pid_file.exists() and worker_pid_file.exists():
                break
            time.sleep(0.05)
        assert api_pid_file.exists() and worker_pid_file.exists()
        api_pid = int(api_pid_file.read_text().strip())
        worker_pid = int(worker_pid_file.read_text().strip())
        assert api_pid != worker_pid
        assert json.loads(env_file.read_text()) == {
            "shared": "render-shared-secret",
            "unbuf": "1",
            "shared_uploads": None,
        }

        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=10)
        assert proc.returncode == 0
        assert "api_stdout_ready" in out
        assert "worker_stdout_ready" in out
        assert not _pid_alive(api_pid)
        assert not _pid_alive(worker_pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_supervisor_restarts_worker_bounded_then_fails_fast_stopping_api(tmp_path):
    worker_count_file = tmp_path / "worker_starts.txt"
    api_pid_file = tmp_path / "api.pid"

    api_script = "\n".join([
        "import os, signal, time",
        f"open({str(api_pid_file)!r}, 'w').write(str(os.getpid()))",
        "signal.signal(signal.SIGTERM, lambda *_: exit(0))",
        "while True:",
        "    time.sleep(0.1)",
    ])
    worker_crash_script = "\n".join([
        "import sys",
        f"open({str(worker_count_file)!r}, 'a').write('1\\n')",
        "sys.exit(2)",
    ])

    cfg = SupervisorConfig(
        api_command=(sys.executable, "-c", api_script),
        worker_command=(sys.executable, "-c", worker_crash_script),
        worker_start_delay_seconds=0.05,
        worker_max_restarts=1,
        worker_restart_window_seconds=30.0,
        worker_restart_backoff_seconds=0.1,
        shutdown_grace_seconds=5.0,
        poll_interval_seconds=0.05,
    )
    rc = ServiceSupervisor(cfg).run()
    assert rc != 0
    # 1 initial start + 1 restart = 2 worker starts before fail-fast terminated API cleanly
    assert len(worker_count_file.read_text().splitlines()) == 2
    api_pid = int(api_pid_file.read_text().strip())
    assert not _pid_alive(api_pid)


def test_supervisor_fails_fast_if_api_exits_unexpectedly(tmp_path):
    worker_pid_file = tmp_path / "worker.pid"
    worker_script = "\n".join([
        "import os, signal, time",
        f"open({str(worker_pid_file)!r}, 'w').write(str(os.getpid()))",
        "signal.signal(signal.SIGTERM, lambda *_: exit(0))",
        "while True:",
        "    time.sleep(0.1)",
    ])
    api_crash_script = "import sys, time; time.sleep(0.25); sys.exit(3)"

    cfg = SupervisorConfig(
        api_command=(sys.executable, "-c", api_crash_script),
        worker_command=(sys.executable, "-c", worker_script),
        worker_start_delay_seconds=0.05,
        worker_max_restarts=2,
        shutdown_grace_seconds=5.0,
        poll_interval_seconds=0.05,
    )
    rc = ServiceSupervisor(cfg).run()
    assert rc == 3
    worker_pid = int(worker_pid_file.read_text().strip())
    assert not _pid_alive(worker_pid)


@pytest.mark.asyncio
async def test_worker_sigterm_preserves_running_lease_for_recovery(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lease_sigterm.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    monkeypatch.setattr(indexing_worker, "AsyncSessionLocal", factory)
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "bm25")

    started = asyncio.Event()

    async def slow_index(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(indexing_worker, "_index_contract", slow_index)

    async with factory() as db:
        db.add(Contract(
            id="c-sigterm", filename="c.pdf", file_path="/tmp/c.pdf",
            file_hash="a" * 64, file_size_bytes=10, status="PROCESSING",
        ))
        db.add(IndexingJob(
            id="j-sigterm", contract_id="c-sigterm", status="PENDING",
            available_at=datetime.utcnow(), max_attempts=3,
        ))
        await db.commit()

    task = asyncio.create_task(indexing_worker.process_next_indexing_job("worker-old"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Lease must stay RUNNING so recovery worker reclaims after lease expiry.
    async with factory() as db:
        job = await db.get(IndexingJob, "j-sigterm")
        assert job.status == "RUNNING"
        assert job.lease_owner == "worker-old"
        job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
        await db.commit()

    async with factory() as db:
        reclaimed = await claim_next_indexing_job(db, "worker-restarted", lease_seconds=60)
        assert reclaimed is not None
        assert reclaimed["lease_owner"] == "worker-restarted"
        assert reclaimed["attempt_count"] == 2
    await engine.dispose()


@pytest.mark.asyncio
async def test_single_render_supervisor_end_to_end_upload_worker_restart_ready_and_audit(tmp_path):
    port = _free_port()
    db_path = tmp_path / "render_e2e.sqlite"
    upload_dir = tmp_path / "uploads"
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    env = os.environ.copy()
    env.update({
        "ENVIRONMENT": "test",
        "PORT": str(port),
        "API_HOST": "127.0.0.1",
        "WEB_CONCURRENCY": "1",
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        "UPLOAD_DIR": str(upload_dir),
        "EMBEDDING_PROVIDER": "bm25",
        "QDRANT_URL": "http://127.0.0.1:6333",
        "QDRANT_API_KEY": "",
        "QDRANT_ALLOW_IN_MEMORY_FALLBACK": "true",
        "OPENAI_API_KEY": "",
        "GROQ_API_KEY": "",
        "GEMINI_API_KEY": "",
        "CLOUDINARY_CLOUD_NAME": "",
        "CLOUDINARY_API_KEY": "",
        "CLOUDINARY_API_SECRET": "",
        "INDEXING_WORKER_POLL_SECONDS": "0.25",
        "SUPERVISOR_WORKER_START_DELAY_SECONDS": "0.5",
        "SUPERVISOR_WORKER_MAX_RESTARTS": "3",
        "SUPERVISOR_WORKER_RESTART_BACKOFF_SECONDS": "0.2",
        "SUPERVISOR_SHUTDOWN_GRACE_SECONDS": "8.0",
        "PYTHONPATH": backend_dir,
    })

    supervisor = subprocess.Popen(
        [sys.executable, os.path.join(backend_dir, "scripts", "start_render_service.py")],
        cwd=backend_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        base_url = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
            # 1. Wait for /health -> 200
            healthy = False
            for _ in range(60):
                if supervisor.poll() is not None:
                    out, _ = supervisor.communicate(timeout=2)
                    pytest.fail(f"Supervisor exited early ({supervisor.returncode}):\n{out}")
                try:
                    resp = await client.get("/health")
                    if resp.status_code == 200:
                        healthy = True
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.25)
            if not healthy:
                supervisor.terminate()
                out, _ = supervisor.communicate(timeout=5)
                pytest.fail(f"API did not become healthy:\n{out}")

            # Verify exactly 1 uvicorn process and 1 indexing_worker child under supervisor
            worker_procs = _worker_pids(supervisor.pid)
            assert len(worker_procs) == 1
            first_worker_pid = worker_procs[0]

            # 2. Register authenticated user and upload contract 1
            guest_headers = {"X-Guest-Session-ID": "e2e-guest-session"}
            reg = await client.post("/api/v1/auth/register", json={
                "email": "render-e2e@example.com",
                "password": "StrongPassword123!",
                "full_name": "Render Test",
            })
            assert reg.status_code == 200
            token = reg.json()["access_token"]
            auth_headers = {"Authorization": f"Bearer {token}", **guest_headers}

            pdf1 = _synthetic_pdf(
                "Section 1. Limitation of Liability. The vendor's aggregate liability shall not exceed "
                "fees paid in the prior twelve months. Confidential obligations survive termination."
            )
            up1 = await client.post(
                "/api/v1/contracts/upload",
                headers=auth_headers,
                files={"file": ("e2e-contract-1.pdf", pdf1, "application/pdf")},
            )
            assert up1.status_code == 200
            c1 = up1.json()
            assert c1["status"] == "PROCESSING"
            assert c1["indexing_job_id"]

            # 3. Poll until real worker marks contract 1 READY
            ready1 = None
            for _ in range(60):
                st = await client.get(f"/api/v1/contracts/{c1['id']}", headers=auth_headers)
                assert st.status_code == 200
                body = st.json()
                if body["status"] == "READY":
                    ready1 = body
                    break
                assert body["status"] != "FAILED"
                await asyncio.sleep(0.25)
            assert ready1 is not None

            # 4. Run audit workflow on contract 1 once READY
            audit_res = await client.post(f"/api/v1/audit/{c1['id']}", headers=auth_headers)
            assert audit_res.status_code == 200
            assert audit_res.json()["contract_id"] == c1["id"]

            # 5. Terminate worker mid-flight (SIGTERM) and verify supervisor auto-restarts it & processes contract 2
            try:
                os.kill(first_worker_pid, signal.SIGTERM)
            except ProcessLookupError:
                supervisor.terminate()
                out, _ = supervisor.communicate(timeout=5)
                pytest.fail(f"Worker PID {first_worker_pid} exited unexpectedly before SIGTERM:\n{out}")
            restarted_worker_pid = None
            for _ in range(40):
                workers_now = _worker_pids(supervisor.pid)
                if len(workers_now) == 1 and workers_now[0] != first_worker_pid:
                    restarted_worker_pid = workers_now[0]
                    break
                await asyncio.sleep(0.15)
            assert restarted_worker_pid is not None

            pdf2 = _synthetic_pdf(
                "Section 2. Termination for Convenience. Customer may terminate with thirty days written notice."
            )
            up2 = await client.post(
                "/api/v1/contracts/upload",
                headers=auth_headers,
                files={"file": ("e2e-contract-2.pdf", pdf2, "application/pdf")},
            )
            assert up2.status_code == 200
            c2 = up2.json()
            assert c2["status"] == "PROCESSING"

            ready2 = None
            for _ in range(60):
                st2 = await client.get(f"/api/v1/contracts/{c2['id']}", headers=auth_headers)
                assert st2.status_code == 200
                if st2.json()["status"] == "READY":
                    ready2 = st2.json()
                    break
                assert st2.json()["status"] != "FAILED"
                await asyncio.sleep(0.25)
            assert ready2 is not None

        # 6. Graceful shutdown via SIGTERM on supervisor -> exits 0 with zero orphan processes
        tracked_pids = [p.pid for p in psutil.Process(supervisor.pid).children(recursive=True)]
        supervisor.send_signal(signal.SIGTERM)
        supervisor.wait(timeout=15)
        assert supervisor.returncode == 0
        for child_pid in tracked_pids:
            assert not _pid_alive(child_pid)
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait(timeout=5)
