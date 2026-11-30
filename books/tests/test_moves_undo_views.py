"""View tests for the moves undo page and its run action."""

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from books.models import FileMove
from books.tests.moves_fixtures import MovesFixtureMixin


class _UndoViewBase(MovesFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.jobs_dir = Path(self.temp_dir) / "move_jobs"
        self._settings = self.settings(MOVE_JOBS_DIR=str(self.jobs_dir))
        self._settings.enable()
        self.addCleanup(self._settings.disable)

        User = get_user_model()
        self.user = User.objects.create_user("undouser", "u@example.com", "pw")
        self.client.force_login(self.user)

    def _undo_url(self):
        return reverse("books:moves_undo")

    def _run_url(self):
        return reverse("books:moves_undo_run")

    def _status_url(self):
        return reverse("books:moves_status")

    def _completed_move(self, name, batch_id=None):
        """A completed safe move: source archived, file at target, BookFile at
        the target, and a pending_deletion journal row. Returns
        ``(book, src, target, archive, row, data)``."""
        book, src = self._make_book(name, title=Path(name).stem)
        data = src.read_bytes()
        archive = Path(self.temp_dir) / "Archive [To Delete]" / name
        archive.parent.mkdir(parents=True, exist_ok=True)
        target = Path(self.temp_dir) / "Approved" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src), str(archive))
        os.rename(str(src), str(target))
        pf = book.primary_file
        pf.file_path = str(target)
        pf.save(update_fields=["file_path"])
        h = hashlib.sha256(data).hexdigest()
        row = FileMove.objects.create(
            book=book,
            kind=FileMove.Kind.MAIN,
            db_field=FileMove.DBField.FILE_PATH,
            source_path=str(src),
            target_path=str(target),
            archived_path=str(archive),
            state=FileMove.State.PENDING_DELETION,
            batch_id=batch_id or "",
            original_sha256=h,
            archived_sha256=h,
            new_sha256=h,
            previous_paths={"file_path": str(src), "cover_path": "", "opf_path": "", "final_path": ""},
        )
        return book, src, target, archive, row, data


class MovesUndoListViewTests(_UndoViewBase):
    def test_list_shows_completed_batches(self):
        book, src, target, archive, row, data = self._completed_move(
            "a.pdf", batch_id=str(uuid.uuid4())
        )
        content = self.client.get(self._undo_url()).content.decode()
        self.assertIn("Completed batches", content)
        self.assertIn(row.batch_id, content)

    def test_dry_run_shows_rows_paths_refusals_and_counts(self):
        b1, s1, t1, a1, r1, d1 = self._completed_move("ok.pdf")
        b2, s2, t2, a2, r2, d2 = self._completed_move("bad.pdf")
        a2.unlink()  # archive missing -> refusal archive-missing
        content = self.client.get(
            self._undo_url(), {"book_ids": f"{b1.id},{b2.id}"}
        ).content.decode()
        # Plan row: title, restore path (archive) and delete path (target).
        self.assertIn("ok", content)
        self.assertIn("bad", content)
        self.assertIn(str(a1), content)
        self.assertIn(str(t1), content)
        # Refusal code and counts.
        self.assertIn("archive-missing", content)
        self.assertIn("planned 2", content)
        self.assertIn("refusals 1", content)
        # The dry run changed nothing on disk.
        self.assertTrue(t1.exists())
        self.assertTrue(t2.exists())
        self.assertFalse(s1.exists())
        r1.refresh_from_db()
        r2.refresh_from_db()
        self.assertEqual(r1.state, FileMove.State.PENDING_DELETION)
        self.assertEqual(r2.state, FileMove.State.PENDING_DELETION)

    def test_invalid_batch_id_refuses_no_dry_run(self):
        content = self.client.get(
            self._undo_url(), {"batch": "not-a-uuid"}
        ).content.decode()
        self.assertIn("refusing: invalid selection", content)
        self.assertNotIn("Dry run", content)

    def test_traversal_batch_id_refuses(self):
        content = self.client.get(
            self._undo_url(), {"batch": "../../etc/passwd"}
        ).content.decode()
        self.assertIn("refusing: invalid selection", content)

    def test_book_ids_non_number_refused(self):
        content = self.client.get(
            self._undo_url(), {"book_ids": "1,abc"}
        ).content.decode()
        self.assertIn("refusing: invalid selection", content)

    def test_undo_form_text_and_hidden_fields(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")
        content = self.client.get(
            self._undo_url(), {"book_ids": str(book.id)}
        ).content.decode()
        self.assertIn("Type the number of planned rows (1) to undo them now", content)
        self.assertIn('name="book_ids"', content)


class MovesUndoRunTests(_UndoViewBase):
    def test_right_count_restores_and_rolls_back(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")
        resp = self.client.post(
            self._run_url(), {"book_ids": str(book.id), "count": "1"}, follow=True
        )
        self.assertIn("undone 1 moves", resp.content.decode())
        self.assertTrue(src.is_file())
        self.assertEqual(src.read_bytes(), data)
        self.assertFalse(target.exists())
        row.refresh_from_db()
        self.assertEqual(row.state, FileMove.State.ROLLED_BACK)

    def test_wrong_count_refuses_and_changes_nothing(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")
        resp = self.client.post(
            self._run_url(), {"book_ids": str(book.id), "count": "5"}, follow=True
        )
        self.assertIn("refusing: typed 5, undo plans 1", resp.content.decode())
        self.assertFalse(src.exists())
        self.assertTrue(target.exists())
        row.refresh_from_db()
        self.assertEqual(row.state, FileMove.State.PENDING_DELETION)

    def test_second_post_refused_nothing_to_undo(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")
        self.client.post(self._run_url(), {"book_ids": str(book.id), "count": "1"})
        resp = self.client.post(
            self._run_url(), {"book_ids": str(book.id), "count": "1"}, follow=True
        )
        self.assertIn("refusing: nothing to undo", resp.content.decode())

    def test_active_move_run_refuses_and_changes_nothing(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")
        job_id = str(uuid.uuid4())
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        (self.jobs_dir / f"{job_id}.json").write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "status": "running",
                    "created_at": timezone.now().isoformat(),
                    "started_at": None,
                    "finished_at": None,
                    "heartbeat": timezone.now().isoformat(),
                    "total": 1,
                    "done": 0,
                    "current_book_id": None,
                    "counts": {"moved": 0, "needs_review": 0, "failed": 0, "skipped": 0},
                    "batch_id": "",
                    "error": "",
                    "plan": {"planned": [], "skipped": []},
                }
            )
        )
        resp = self.client.post(
            self._run_url(), {"book_ids": str(book.id), "count": "1"}, follow=True
        )
        self.assertIn("refusing: a move run is in progress", resp.content.decode())
        self.assertFalse(src.exists())
        self.assertTrue(target.exists())
        row.refresh_from_db()
        self.assertEqual(row.state, FileMove.State.PENDING_DELETION)

    def test_success_and_refusal_messages_on_status(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")
        resp = self.client.post(
            self._run_url(), {"book_ids": str(book.id), "count": "9"}, follow=True
        )
        self.assertIn("refusing: typed 9, undo plans 1", resp.content.decode())


class MovesUndoAuthMethodTests(_UndoViewBase):
    def test_get_on_run_url_405(self):
        resp = self.client.get(self._run_url())
        self.assertEqual(resp.status_code, 405)

    def test_anonymous_redirected_to_login(self):
        anon = Client()
        resp = anon.get(self._undo_url())
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp.url)
        resp = anon.post(self._run_url(), {})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp.url)

    def test_post_without_csrf_403(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        resp = csrf_client.post(self._run_url(), {"book_ids": "1", "count": "1"})
        self.assertEqual(resp.status_code, 403)
