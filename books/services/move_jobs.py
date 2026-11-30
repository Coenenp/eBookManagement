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
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.db import connections
from django.utils import timezone

from books.models import FileMove
from books.services.common import canonical_uuid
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

# The keep-alive helper touches the ``<job_id>.hb`` file this often so a long
# single-book move never looks stale while the run thread is still alive.
HEARTBEAT_KEEPALIVE_SECONDS = 30

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_STOPPING = "stopping"
STATUS_STOPPED = "stopped"
STATUS_FINISHED = "finished"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"

# A job in one of these states is still active (blocks a new start when fresh).
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING, STATUS_STOPPING)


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


def _heartbeat_path(job_id):
    return _jobs_dir() / f"{job_id}.hb"


def _start_lock_path():
    return _jobs_dir() / "start.lock"


def _canonical_job_id(job_id):
    """Return ``job_id`` when it is a canonical lowercase uuid, else ``None``.

    The single guard applied before any job path is built: only a value that is
    already the canonical form of a uuid (``str(uuid.UUID(x)) == x``) may reach
    the filesystem, so a traversal id can never address a file outside the jobs
    folder.
    """
    canonical = canonical_uuid(job_id)
    if canonical is None or canonical != job_id:
        return None
    return canonical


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
    if _canonical_job_id(job_id) is None:
        return None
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


def _hb_file_age_seconds(job_id):
    path = _heartbeat_path(job_id)
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def _touch_heartbeat(job_id):
    """Touch the ``<job_id>.hb`` keep-alive file (creating it if needed)."""
    path = _heartbeat_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _start_keepalive(job_id):
    """Start the keep-alive daemon thread; return a stop callable.

    The thread touches ``<job_id>.hb`` every ``HEARTBEAT_KEEPALIVE_SECONDS`` so
    a long single-book move never reads as stale.  The returned callable sets a
    ``threading.Event`` and joins the thread (called from ``run_move_job``'s
    ``finally``).  Tests patch this to a no-op so no thread is ever started.
    """
    stop_event = threading.Event()

    def _loop():
        while not stop_event.wait(HEARTBEAT_KEEPALIVE_SECONDS):
            try:
                _touch_heartbeat(job_id)
            except OSError:
                pass

    _touch_heartbeat(job_id)
    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()

    def stop():
        stop_event.set()
        thread.join(timeout=1)

    return stop


def _is_stale(job):
    """A job is stale when both its heartbeat field and its ``.hb`` file are
    older than ``HEARTBEAT_STALE_SECONDS`` (or missing/unreadable).  Either one
    being fresh keeps the job alive."""
    ages = []
    heartbeat = job.get("heartbeat")
    hb_age = _heartbeat_age_seconds(heartbeat) if heartbeat else None
    if hb_age is not None:
        ages.append(hb_age)
    file_age = _hb_file_age_seconds(job.get("job_id"))
    if file_age is not None:
        ages.append(file_age)
    if not ages:
        return True
    return min(ages) > HEARTBEAT_STALE_SECONDS


def _active_job_exists():
    for job in _all_jobs():
        if job.get("status") in ACTIVE_STATUSES and not _is_stale(job):
            return True
    return False


def _acquire_start_lock():
    """Take the exclusive ``start.lock``; return its path, or ``None`` if held.

    A lock file older than ``HEARTBEAT_STALE_SECONDS`` is stale and removed
    first, so a crashed start can never wedge the run forever.  A fresh lock
    means another start is in progress and is refused unchanged.
    """
    lock_path = _start_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if lock_path.exists():
            if time.time() - lock_path.stat().st_mtime > HEARTBEAT_STALE_SECONDS:
                lock_path.unlink()
            else:
                return None
    except OSError:
        return None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        return None
    return lock_path


def start_move_job(typed_count, run_in_thread=True):
    """Plan and start a move run; return ``{"job_id": ...}`` or a refusal.

    Refusals change nothing (no job file, no thread) and carry these exact
    texts: ``refusing: nothing to move`` (empty plan), ``refusing: typed X,
    run moves Y`` (count mismatch), ``refusing: a move run is already in
    progress`` (a fresh active job or a fresh start lock), and ``refusing: N
    moves are in flight, recover them with recover_file_moves --apply``
    (unresolved journal rows).
    """
    plan = plan_moves(limit=MOVES_PAGE_LIMIT)
    if not plan["planned"]:
        return {"refusal": "refusing: nothing to move"}
    if typed_count != len(plan["planned"]):
        return {"refusal": f"refusing: typed {typed_count}, run moves {len(plan['planned'])}"}

    # The exclusive start lock is held from the active check until the job
    # file is written, so two concurrent starts can never both pass the check.
    lock_path = _acquire_start_lock()
    if lock_path is None:
        return {"refusal": "refusing: a move run is already in progress"}
    try:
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
    finally:
        try:
            lock_path.unlink()
        except OSError:
            pass


def run_move_job(job_id):
    """Run the snapshotted move plan for ``job_id`` (synchronous core).

    A background thread calls this.  The ``finally`` stops the keep-alive helper
    and releases the thread's database connections (harmless on the main thread,
    where tests call it synchronously).
    """
    stop_keepalive = _start_keepalive(job_id)
    try:
        return _run_move_job(job_id)
    finally:
        stop_keepalive()
        if threading.current_thread() is not threading.main_thread():
            connections.close_all()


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
    if _canonical_job_id(job_id) is None:
        return {"refusal": "refusing: job not running"}
    job = _read_job(job_id)
    if job is None or job.get("status") not in (STATUS_RUNNING, STATUS_QUEUED):
        return {"refusal": "refusing: job not running"}
    path = _stop_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return {"job_id": job_id}


def job_status(job_id=None):
    """The latest job (or the given one) as data, with a computed status.

    A stored active job whose heartbeat and keep-alive file are both stale is
    reported as ``interrupted``; the file on disk is not changed.
    """
    if job_id is not None and _canonical_job_id(job_id) is None:
        return None
    job = _read_job(job_id) if job_id is not None else _latest_job()
    if job is None:
        return None
    data = dict(job)
    if data["status"] in ACTIVE_STATUSES and _is_stale(data):
        data["status"] = STATUS_INTERRUPTED
    return data


def current_job():
    """The currently active job (fresh heartbeat), or ``None``."""
    job = _latest_job()
    if job is None:
        return None
    if job.get("status") in ACTIVE_STATUSES and not _is_stale(job):
        return job
    return None
