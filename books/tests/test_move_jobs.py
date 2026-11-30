"""Part A service tests for the move-run job service (books.services.move_jobs)."""

import datetime
import json
import os
import time
import uuid
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from books.models import FileMove
from books.services.move_jobs import (
    current_job,
    job_status,
    request_stop,
    run_move_job,
    start_move_job,
)
from books.tests.moves_fixtures import MovesFixtureMixin


class MoveJobsTestCase(MovesFixtureMixin, TestCase):
    """Every test uses a temp ``MOVE_JOBS_DIR`` and real temp files."""

    def setUp(self):
        super().setUp()
        self.jobs_dir = Path(self.temp_dir) / "move_jobs"
        self._settings = self.settings(MOVE_JOBS_DIR=str(self.jobs_dir))
        self._settings.enable()
        self.addCleanup(self._settings.disable)

    def _read_job(self, job_id):
        return json.loads((self.jobs_dir / f"{job_id}.json").read_text())

    def _set_job(self, job_id, **updates):
        data = self._read_job(job_id)
        data.update(updates)
        (self.jobs_dir / f"{job_id}.json").write_text(json.dumps(data))
        return data

    def _job_files(self):
        if not self.jobs_dir.is_dir():
            return []
        return sorted(p.name for p in self.jobs_dir.glob("*.json"))


class MoveJobServiceTests(MoveJobsTestCase):
    def test_default_jobs_dir_next_to_manifest_folder(self):
        from books.services.batches import DEFAULT_MANIFEST_DIR
        from books.services.move_jobs import DEFAULT_MOVE_JOBS_DIR

        self.assertEqual(DEFAULT_MOVE_JOBS_DIR, DEFAULT_MANIFEST_DIR.parent / "move_jobs")

    def test_run_moves_snapshot_books_and_writes_journal(self):
        b1, p1 = self._make_book("m1.pdf", title="M1", author="Jane Doe")
        b2, p2 = self._make_book("m2.pdf", title="M2", author="Jane Doe")

        result = start_move_job(2, run_in_thread=False)
        self.assertNotIn("refusal", result)
        job_id = result["job_id"]
        self.assertEqual(self._read_job(job_id)["status"], "queued")

        run_move_job(job_id)

        data = self._read_job(job_id)
        self.assertEqual(data["status"], "finished")
        self.assertEqual(data["counts"]["moved"], 2)
        self.assertEqual(data["done"], 2)
        self.assertTrue(data["batch_id"])
        # The snapshot ids are exactly the books that were moved.
        self.assertEqual([e["id"] for e in data["plan"]["planned"]], [b1.id, b2.id])

        rows = list(FileMove.objects.filter(book__in=[b1, b2]))
        self.assertTrue(rows)
        self.assertTrue(all(r.batch_id == data["batch_id"] for r in rows))
        for row in rows:
            if row.kind == FileMove.Kind.MAIN:
                self.assertTrue(Path(row.target_path).exists())
        self.assertFalse(p1.exists())
        self.assertFalse(p2.exists())

    def test_progress_fields_update_per_book(self):
        b1, _ = self._make_book("p1.pdf", title="P1")
        b2, _ = self._make_book("p2.pdf", title="P2")
        b3, _ = self._make_book("p3.pdf", title="P3")
        result = start_move_job(3, run_in_thread=False)
        job_id = result["job_id"]

        snapshots = []

        def fake_run_moves(plan, callback=None, stop_check=None):
            for i, entry in enumerate(plan["planned"]):
                callback(entry["id"], "moved", i, len(plan["planned"]))
                snapshots.append(self._read_job(job_id))
            return {
                "results": [], "extra_skipped": [],
                "moved": 3, "needs_review": 0, "failed": 0, "skipped": 0,
                "batch_id": "batch-123",
            }

        with mock.patch("books.services.move_jobs.run_moves", side_effect=fake_run_moves):
            run_move_job(job_id)

        # After each book the progress fields advanced.
        self.assertEqual([s["done"] for s in snapshots], [1, 2, 3])
        self.assertEqual([s["current_book_id"] for s in snapshots], [b1.id, b2.id, b3.id])
        self.assertEqual([s["counts"]["moved"] for s in snapshots], [1, 2, 3])
        self.assertTrue(all(s["heartbeat"] for s in snapshots))

        final = self._read_job(job_id)
        self.assertEqual(final["status"], "finished")
        self.assertEqual(final["done"], 3)

    def test_stop_file_ends_run_after_current_book(self):
        b1, p1 = self._make_book("s1.pdf", title="S1")
        b2, p2 = self._make_book("s2.pdf", title="S2")
        b3, p3 = self._make_book("s3.pdf", title="S3")
        result = start_move_job(3, run_in_thread=False)
        job_id = result["job_id"]

        request_stop(job_id)  # job is queued -> allowed
        self.assertTrue((self.jobs_dir / f"{job_id}.stop").exists())

        run_move_job(job_id)

        data = self._read_job(job_id)
        self.assertEqual(data["status"], "stopped")
        self.assertEqual(data["counts"]["moved"], 1)
        self.assertFalse(p1.exists())  # first book moved
        self.assertTrue(p2.exists())  # remaining books untouched
        self.assertTrue(p3.exists())

    def test_wrong_typed_count_refuses_and_creates_nothing(self):
        b1, p1 = self._make_book("w1.pdf", title="W1")
        b2, p2 = self._make_book("w2.pdf", title="W2")
        result = start_move_job(1, run_in_thread=False)  # typed 1, actual 2
        self.assertEqual(result["refusal"], "refusing: typed 1, run moves 2")
        self.assertEqual(self._job_files(), [])
        self.assertTrue(p1.exists())
        self.assertTrue(p2.exists())

    def test_empty_plan_refuses(self):
        result = start_move_job(0, run_in_thread=False)
        self.assertEqual(result["refusal"], "refusing: nothing to move")
        self.assertEqual(self._job_files(), [])

    def test_running_job_blocks_second_start(self):
        self._make_book("r1.pdf", title="R1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        self._set_job(job_id, status="running", heartbeat=timezone.now().isoformat())

        second = start_move_job(1, run_in_thread=False)
        self.assertEqual(second["refusal"], "refusing: a move run is already in progress")

    def test_stale_job_does_not_block_and_reports_interrupted(self):
        self._make_book("t1.pdf", title="T1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        stale = (timezone.now() - datetime.timedelta(seconds=300)).isoformat()
        self._set_job(job_id, status="running", heartbeat=stale)

        # A stale running job does not block a new start.
        second = start_move_job(1, run_in_thread=False)
        self.assertNotIn("refusal", second)

        # job_status reports interrupted, and the file on disk is unchanged.
        self.assertEqual(job_status(job_id)["status"], "interrupted")
        self.assertEqual(self._read_job(job_id)["status"], "running")

    def test_unresolved_journal_rows_refuse_start(self):
        clean, _ = self._make_book("clean.pdf", title="Clean")
        blocked, _ = self._make_book("blocked.pdf", title="Blocked")
        FileMove.objects.create(
            book=blocked,
            kind=FileMove.Kind.MAIN,
            db_field=FileMove.DBField.FILE_PATH,
            source_path=blocked.file_path,
            target_path=str(Path(self.temp_dir) / "x" / "blocked.pdf"),
            state=FileMove.State.PLANNED,
        )
        result = start_move_job(1, run_in_thread=False)
        self.assertEqual(
            result["refusal"],
            "refusing: 1 moves are in flight, recover them with recover_file_moves --apply",
        )
        self.assertEqual(self._job_files(), [])

    def test_run_moves_raising_marks_failed(self):
        self._make_book("f1.pdf", title="F1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]

        def boom(plan, callback=None, stop_check=None):
            raise RuntimeError("kaboom")

        with mock.patch("books.services.move_jobs.run_moves", side_effect=boom):
            run_move_job(job_id)

        data = self._read_job(job_id)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"], "kaboom")

    def test_start_path_creates_thread_with_run_move_job(self):
        self._make_book("th1.pdf", title="TH1")
        with mock.patch("books.services.move_jobs.threading.Thread") as Thread:
            result = start_move_job(1, run_in_thread=True)
        self.assertNotIn("refusal", result)
        job_id = result["job_id"]
        kwargs = Thread.call_args.kwargs
        self.assertEqual(kwargs["target"], run_move_job)
        self.assertEqual(kwargs["args"], (job_id,))
        Thread.return_value.start.assert_called_once()
        self.assertEqual(self._read_job(job_id)["status"], "queued")

    def test_stop_file_survives_progress_writes(self):
        self._make_book("sf1.pdf", title="SF1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        stop_path = self.jobs_dir / f"{job_id}.stop"
        stop_path.write_text("stop")

        run_move_job(job_id)  # progress updates rewrite the job file

        self.assertTrue(stop_path.exists())

    def test_request_stop_refuses_when_job_not_running(self):
        self.assertEqual(request_stop("no-such-id")["refusal"], "refusing: job not running")

        self._make_book("q1.pdf", title="Q1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        run_move_job(job_id)  # finishes
        self.assertEqual(request_stop(job_id)["refusal"], "refusing: job not running")

    def test_current_job_returns_active_job_or_none(self):
        self.assertIsNone(current_job())

        self._make_book("c1.pdf", title="C1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        # A fresh queued job is in progress and returned by current_job.
        job = current_job()
        self.assertIsNotNone(job)
        self.assertEqual(job["job_id"], job_id)

    # --- Part C, item 1: queued blocks, exclusive start lock ---

    def test_queued_job_blocks_second_start(self):
        self._make_book("q1.pdf", title="Q1")
        first = start_move_job(1, run_in_thread=False)
        self.assertNotIn("refusal", first)
        second = start_move_job(1, run_in_thread=False)
        self.assertEqual(
            second.get("refusal"), "refusing: a move run is already in progress"
        )

    def test_fresh_lock_file_blocks_start_and_creates_nothing(self):
        self._make_book("l1.pdf", title="L1")
        lock = self.jobs_dir / "start.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        result = start_move_job(1, run_in_thread=False)
        self.assertEqual(
            result.get("refusal"), "refusing: a move run is already in progress"
        )
        self.assertEqual(self._job_files(), [])

    def test_stale_lock_file_is_cleared_and_start_succeeds(self):
        self._make_book("l2.pdf", title="L2")
        lock = self.jobs_dir / "start.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        stale = time.time() - 300
        os.utime(str(lock), (stale, stale))
        result = start_move_job(1, run_in_thread=False)
        self.assertNotIn("refusal", result)
        self.assertFalse(lock.exists())
        self.assertEqual(len(self._job_files()), 1)

    def test_stale_queued_job_reports_interrupted(self):
        self._make_book("sq1.pdf", title="SQ1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        stale = (timezone.now() - datetime.timedelta(seconds=300)).isoformat()
        self._set_job(job_id, status="queued", heartbeat=stale)
        self.assertEqual(job_status(job_id)["status"], "interrupted")

    # --- Part C, item 2: canonical job id ---

    def test_request_stop_traversal_id_refuses_and_creates_no_outer_file(self):
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        planted = Path(self.temp_dir) / "evil.json"
        planted.write_text(
            json.dumps(
                {"job_id": "evil", "status": "running", "heartbeat": timezone.now().isoformat()}
            )
        )
        result = request_stop("../evil")
        self.assertEqual(result.get("refusal"), "refusing: job not running")
        self.assertFalse((Path(self.temp_dir) / "evil.stop").exists())

    def test_job_status_invalid_id_returns_none(self):
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        planted = Path(self.temp_dir) / "evil.json"
        planted.write_text(
            json.dumps(
                {"job_id": "evil", "status": "running", "heartbeat": timezone.now().isoformat()}
            )
        )
        self.assertIsNone(job_status("../evil"))
        self.assertIsNone(job_status("not-a-uuid"))

    def test_request_stop_valid_unknown_uuid_refuses(self):
        self.assertEqual(
            request_stop(str(uuid.uuid4())).get("refusal"), "refusing: job not running"
        )

    # --- Part C, item 3: keep-alive heartbeat file ---

    def test_hb_file_keeps_job_active_and_blocks_start(self):
        self._make_book("hb1.pdf", title="HB1")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        stale = (timezone.now() - datetime.timedelta(seconds=300)).isoformat()
        self._set_job(job_id, status="running", heartbeat=stale)
        (self.jobs_dir / f"{job_id}.hb").touch()  # fresh keep-alive file
        second = start_move_job(1, run_in_thread=False)
        self.assertEqual(
            second.get("refusal"), "refusing: a move run is already in progress"
        )
        self.assertEqual(job_status(job_id)["status"], "running")  # not interrupted

    def test_hb_and_heartbeat_both_old_interrupts_and_does_not_block(self):
        self._make_book("hb2.pdf", title="HB2")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        stale = (timezone.now() - datetime.timedelta(seconds=300)).isoformat()
        self._set_job(job_id, status="running", heartbeat=stale)
        hb = self.jobs_dir / f"{job_id}.hb"
        hb.touch()
        old = time.time() - 300
        os.utime(str(hb), (old, old))  # keep-alive file also stale
        second = start_move_job(1, run_in_thread=False)
        self.assertNotIn("refusal", second)  # does not block
        self.assertEqual(job_status(job_id)["status"], "interrupted")

    def test_touch_heartbeat_creates_and_refreshes_hb_file(self):
        from books.services.move_jobs import _touch_heartbeat

        job_id = str(uuid.uuid4())
        hb = self.jobs_dir / f"{job_id}.hb"
        self.assertFalse(hb.exists())
        _touch_heartbeat(job_id)
        self.assertTrue(hb.is_file())
        backdated = time.time() - 100
        os.utime(str(hb), (backdated, backdated))
        _touch_heartbeat(job_id)
        self.assertGreater(hb.stat().st_mtime, backdated)

    # --- Part C, item 5: run-time eligibility re-check ---

    def test_run_skips_book_no_longer_approved(self):
        b1, p1 = self._make_book("e1.pdf", title="E1")
        b2, p2 = self._make_book("e2.pdf", title="E2")
        result = start_move_job(2, run_in_thread=False)
        job_id = result["job_id"]
        b1.finalmetadata.is_reviewed = False
        b1.finalmetadata.save()

        run_move_job(job_id)

        data = self._read_job(job_id)
        self.assertEqual(data["status"], "finished")
        self.assertEqual(data["counts"]["moved"], 1)
        self.assertEqual(data["counts"]["skipped"], 1)
        self.assertTrue(p1.exists())  # revoked book not moved
        self.assertFalse(p2.exists())  # still-approved book moved
