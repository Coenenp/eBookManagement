"""Move-job service: start, run and stop a move run from the UI.

The UI starts a move run through :func:`start_move_job`, which plans the books
via :func:`books.services.moves.plan_moves`, snapshots the plan into a job JSON
file in the jobs folder, and (by default) runs the job in a background thread
of the web process.  The run itself is :func:`books.services.moves.run_moves`
with a per-book callback and a stop check; nothing is re-implemented here.

One run at a time: a fresh ``running``/``stopping`` job (heartbeat younger than
``HEARTBEAT_STALE_SECONDS``) blocks a new start.  A run is restart safe: every
step is journaled in ``FileMove``, and a run whose thread died (stale heartbeat)
is reported as ``interrupted`` and recovered with ``recover_file_moves --apply``.

Job files are written atomically (temp file then rename).  The stop request is a
separate ``<job_id>.stop`` file whose existence means "stop", so a progress
write that rewrites ``<job_id>.json`` can never clobber it.
"""

import datetime
import json
import os
import tempfile
import threading
import uuid
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from books.models import FileMove
from books.services.moves import (
    MOVES_PAGE_LIMIT,
    UNRESOLVED_STATES,
    plan_moves,
    run_moves,
)

# Default jobs folder lives next to the batch manifest folder (a sibling under
# /workspace/state), and is overridable in tests via ``MOVE_JOBS_DIR``.
DEFAULT_MOVE_JOBS_DIR = Path("/workspace/state/move_jobs")

# A running/stopping job with a heartbeat older than this many seconds is
# treated as interrupted (and no longer blocks a new start).
HEARTBEAT_STALE_SECONDS = 120

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_STOPPING = "stopping"
STATUS_STOPPED = "stopped"
STATUS_FINISHED = "finished"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"

# A job in one of these states is still active (blocks a new start when fresh).
ACTIVE_STATUSES = (STATUS_RUNNING, STATUS_STOPPING)


def _jobs_dir():
    """The jobs folder (overridable in tests via ``MOVE_JOBS_DIR``)."""
    override = getattr(settings, "MOVE_JOBS_DIR", None)
    if override:
        return Path(override)
    return DEFAULT_MOVE_JOBS_DIR


def _job_path(job_id):
    return _jobs_dir() / f"{job_id}.json"


def _stop_path(job_id):
    return _jobs_dir() / f"{job_id}.stop"


def _now():
    return timezone.now().isoformat()


def _atomic_write(path, data):
    """Write ``data`` to ``path`` atomically (temp file then rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_job(job_id):
    path = _job_path(job_id)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (ValueError, OSError):
        return None


def _write_job(job_id, data):
    _atomic_write(_job_path(job_id), data)


def _all_jobs():
    jobs = []
    d = _jobs_dir()
    if not d.is_dir():
        return jobs
    for path in d.glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        jobs.append(data)
    return jobs


def _latest_job():
    jobs = _all_jobs()
    if not jobs:
        return None
    return sorted(jobs, key=lambda j: j.get("created_at") or "", reverse=True)[0]


def _heartbeat_age_seconds(heartbeat):
    try:
        parsed = datetime.datetime.fromisoformat(heartbeat)
    except (TypeError, ValueError):
        return None
    return (timezone.now() - parsed).total_seconds()


def _is_stale(heartbeat):
    if not heartbeat:
        return True
    age = _heartbeat_age_seconds(heartbeat)
    if age is None:
        return True
    return age > HEARTBEAT_STALE_SECONDS


def _active_job_exists():
    for job in _all_jobs():
        if job.get("status") in ACTIVE_STATUSES and not _is_stale(job.get("heartbeat")):
            return True
    return False


def start_move_job(typed_count, run_in_thread=True):
    """Plan and start a move run; return ``{"job_id": ...}`` or a refusal.

    Refusals change nothing (no job file, no thread) and carry these exact
    texts: ``refusing: nothing to move`` (empty plan), ``refusing: typed X,
    run moves Y`` (count mismatch), ``refusing: a move run is already in
    progress`` (a fresh running/stopping job), and ``refusing: N moves are in
    flight, recover them with recover_file_moves --apply`` (unresolved journal
    rows).
    """
    plan = plan_moves(limit=MOVES_PAGE_LIMIT)
    if not plan["planned"]:
        return {"refusal": "refusing: nothing to move"}
    if typed_count != len(plan["planned"]):
        return {"refusal": f"refusing: typed {typed_count}, run moves {len(plan['planned'])}"}
    if _active_job_exists():
        return {"refusal": "refusing: a move run is already in progress"}
    unresolved = FileMove.objects.filter(state__in=UNRESOLVED_STATES).count()
    if unresolved:
        return {
            "refusal": (
                f"refusing: {unresolved} moves are in flight, "
                "recover them with recover_file_moves --apply"
            )
        }

    job_id = str(uuid.uuid4())
    now = _now()
    job = {
        "job_id": job_id,
        "status": STATUS_QUEUED,
        "created_at": now,
        "started_at": None,
        "finished_at": None,
        "heartbeat": now,
        "total": len(plan["planned"]),
        "done": 0,
        "current_book_id": None,
        "counts": {"moved": 0, "needs_review": 0, "failed": 0, "skipped": 0},
        "batch_id": "",
        "error": "",
        "plan": {
            "planned": [{"id": e["id"], "target": e["target"]} for e in plan["planned"]],
            "skipped": [{"id": s["id"], "reason": s["reason"]} for s in plan["skipped"]],
        },
    }
    _write_job(job_id, job)
    if run_in_thread:
        thread = threading.Thread(target=run_move_job, args=(job_id,), daemon=True)
        thread.start()
    return {"job_id": job_id}


def run_move_job(job_id):
    """Run the snapshotted move plan for ``job_id`` (synchronous core).

    A background thread calls this; the ``finally`` releases the thread's
    database connection (harmless on the main thread, where tests call it
    synchronously).
    """
    try:
        return _run_move_job(job_id)
    finally:
        if threading.current_thread() is not threading.main_thread():
            close_old_connections()


def _run_move_job(job_id):
    job = _read_job(job_id)
    if job is None:
        return None

    job["status"] = STATUS_RUNNING
    job["started_at"] = _now()
    job["heartbeat"] = _now()
    _write_job(job_id, job)

    stopped_early = [False]

    def callback(book_id, result, index, total):
        data = _read_job(job_id)
        if data is None:
            return
        data["done"] = index + 1
        data["current_book_id"] = book_id
        if result == "moved":
            data["counts"]["moved"] += 1
        elif result == "needs_review":
            data["counts"]["needs_review"] += 1
        elif result == "failed":
            data["counts"]["failed"] += 1
        else:
            data["counts"]["skipped"] += 1
        data["heartbeat"] = _now()
        _write_job(job_id, data)

    def stop_check():
        if _stop_path(job_id).exists():
            stopped_early[0] = True
            data = _read_job(job_id)
            if data is not None and data["status"] == STATUS_RUNNING:
                data["status"] = STATUS_STOPPING
                data["heartbeat"] = _now()
                _write_job(job_id, data)
            return True
        return False

    try:
        result = run_moves(job["plan"], callback=callback, stop_check=stop_check)
    except Exception as exc:
        data = _read_job(job_id)
        if data is not None:
            data["status"] = STATUS_FAILED
            data["error"] = str(exc)
            data["finished_at"] = _now()
            data["heartbeat"] = _now()
            _write_job(job_id, data)
        return _read_job(job_id)

    data = _read_job(job_id)
    if data is None:
        return None
    data["batch_id"] = result["batch_id"]
    data["counts"] = {
        "moved": result["moved"],
        "needs_review": result["needs_review"],
        "failed": result["failed"],
        "skipped": result["skipped"],
    }
    data["status"] = STATUS_STOPPED if stopped_early[0] else STATUS_FINISHED
    data["finished_at"] = _now()
    data["heartbeat"] = _now()
    _write_job(job_id, data)
    return _read_job(job_id)


def request_stop(job_id):
    """Create the stop file for ``job_id``; refuse unless running or queued."""
    job = _read_job(job_id)
    if job is None or job.get("status") not in (STATUS_RUNNING, STATUS_QUEUED):
        return {"refusal": "refusing: job not running"}
    path = _stop_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return {"job_id": job_id}


def job_status(job_id=None):
    """The latest job (or the given one) as data, with a computed status.

    A stored ``running``/``stopping`` job whose heartbeat is stale is reported
    as ``interrupted``; the file on disk is not changed.
    """
    job = _read_job(job_id) if job_id is not None else _latest_job()
    if job is None:
        return None
    data = dict(job)
    if data["status"] in ACTIVE_STATUSES and _is_stale(data.get("heartbeat")):
        data["status"] = STATUS_INTERRUPTED
    return data


def current_job():
    """The currently running job (fresh heartbeat), or ``None``."""
    job = _latest_job()
    if job is None:
        return None
    if job.get("status") in ACTIVE_STATUSES and not _is_stale(job.get("heartbeat")):
        return job
    return None
