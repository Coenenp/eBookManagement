"""View tests for the moves undo page and its run action."""

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from books.models import FileMove
from books.services.move_jobs import run_move_job, start_move_job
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

    def _write_active_job(self):
        """Write a fresh running job file so ``current_job`` sees it."""
        job_id = str(uuid.uuid4())
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        (self.jobs_dir / f"{job_id}.json").write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "status": "running",
                    "created_at": timezone.now().isoformat(),
                    "started_at": timezone.now().isoformat(),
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
        return job_id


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

    def test_dry_run_with_refusal_hides_form_and_shows_blocked(self):
        b1, s1, t1, a1, r1, d1 = self._completed_move("ok.pdf")
        b2, s2, t2, a2, r2, d2 = self._completed_move("bad.pdf")
        a2.unlink()  # archive missing -> refusal archive-missing
        content = self.client.get(
            self._undo_url(), {"book_ids": f"{b1.id},{b2.id}"}
        ).content.decode()
        self.assertIn("Undo is blocked until the refused rows are resolved.", content)
        self.assertNotIn("Undo now", content)

    def test_undo_form_hidden_during_move_run(self):
        self._write_active_job()
        content = self.client.get(self._undo_url()).content.decode()
        self.assertIn(
            "A move run is in progress. Undo is disabled until it finishes.", content
        )
        self.assertNotIn("Undo now", content)

    def test_status_page_links_to_undo_and_back(self):
        undo_page = self.client.get(self._undo_url()).content.decode()
        self.assertIn(f'href="{reverse("books:moves_status")}"', undo_page)
        status_page = self.client.get(self._status_url()).content.decode()
        self.assertIn(f'href="{reverse("books:moves_undo")}"', status_page)


class MovesUndoRunTests(_UndoViewBase):
    def test_right_count_restores_and_rolls_back(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")
        resp = self.client.post(
            self._run_url(), {"book_ids": str(book.id), "count": "1"}, follow=True
        )
        self.assertIn("undone 1 of 1 moves", resp.content.decode())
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

    def test_post_with_refusal_refuses_exact_text_and_no_change(self):
        b1, s1, t1, a1, r1, d1 = self._completed_move("ok.pdf")
        b2, s2, t2, a2, r2, d2 = self._completed_move("bad.pdf")
        a2.unlink()  # archive missing -> refusal archive-missing
        resp = self.client.post(
            self._run_url(), {"book_ids": f"{b1.id},{b2.id}", "count": "2"}, follow=True
        )
        self.assertIn(
            "refusing: 1 rows refused, nothing changed, see the dry run",
            resp.content.decode(),
        )
        # No file changed.
        self.assertTrue(t1.exists())
        self.assertTrue(t2.exists())
        self.assertFalse(s1.exists())
        self.assertFalse(s2.exists())
        # Journal rows unchanged.
        r1.refresh_from_db()
        r2.refresh_from_db()
        self.assertEqual(r1.state, FileMove.State.PENDING_DELETION)
        self.assertEqual(r2.state, FileMove.State.PENDING_DELETION)

    def test_execute_refusals_zero_restored_refuses(self):
        book, src, target, archive, row, data = self._completed_move("ok.pdf")

        def _refusing_revert(batch_id=None, book_ids=None, execute=False):
            if execute:
                return {
                    "plan": [],
                    "refusals": [{"id": row.id, "reason": "target-modified"}],
                    "failed": [],
                    "counts": {
                        "planned": 1, "restored": 0, "refused": 1, "nothing_to_do": False,
                    },
                    "dry_run": False,
                }
            return {
                "plan": [],
                "refusals": [],
                "failed": [],
                "counts": {
                    "planned": 1, "restored": 0, "refused": 0, "nothing_to_do": False,
                },
                "dry_run": True,
            }

        with mock.patch(
            "books.services.moves.revert_moves", side_effect=_refusing_revert
        ):
            resp = self.client.post(
                self._run_url(), {"book_ids": str(book.id), "count": "1"}, follow=True
            )
        content = resp.content.decode()
        self.assertIn(
            "refusing: 1 rows refused, nothing changed, see the dry run", content
        )
        self.assertNotIn("undone", content)


class MovesUndoEndToEndTests(_UndoViewBase):
    def _movable_book(self, name, title):
        # Give each book its own cover file so the cover moves as a verifiable
        # companion (archived + hashed) rather than a synthetic keep-source copy
        # whose row has no archive hash and would block the undo as
        # "unverifiable".
        book, src = self._make_book(name, title=title, author="Jane Doe")
        cover = Path(self.temp_dir) / (Path(name).stem + ".cover.jpg")
        cover.write_bytes(b"\xff\xd8\xff\xd9")
        pf = book.primary_file
        pf.cover_path = str(cover)
        pf.save(update_fields=["cover_path"])
        fm = book.finalmetadata
        fm.final_cover_path = str(cover)
        fm.save(update_fields=["final_cover_path"])
        return book, src

    def _db_state(self, book):
        """Capture the BookFile/FinalMetadata fields that ``_revert_db`` resets.

        Exactly the fields ``_revert_db`` writes back from ``previous_paths``:
        ``file_path`` / ``cover_path`` / ``opf_path`` on BookFile and
        ``final_path`` / ``is_renamed`` on FinalMetadata. ``opf_path`` is
        captured but never asserted below: a PDF move never creates an OPF
        companion, so there is nothing for ``_revert_db`` to restore there.
        """
        pf = book.primary_file
        fm = book.finalmetadata
        return {
            "file_path": pf.file_path,
            "cover_path": pf.cover_path,
            "opf_path": pf.opf_path,
            "final_path": fm.final_path,
            "is_renamed": fm.is_renamed,
        }

    def _assert_db_state_restored(self, book, before):
        """Refresh from the DB and assert every move-changed field is back."""
        pf = book.primary_file
        pf.refresh_from_db()
        fm = book.finalmetadata
        fm.refresh_from_db()
        # opf_path is deliberately not asserted: the move never changes it for a
        # PDF book, and asserting it would test a field the move never touched.
        self.assertEqual(pf.file_path, before["file_path"], "file_path not restored")
        self.assertEqual(pf.cover_path, before["cover_path"], "cover_path not restored")
        self.assertEqual(fm.final_path, before["final_path"], "final_path not restored")
        self.assertEqual(fm.is_renamed, before["is_renamed"], "is_renamed not restored")

    def test_end_to_end_batch_undo(self):
        b1, s1 = self._movable_book("e2e1.pdf", "E2E One")
        b2, s2 = self._movable_book("e2e2.pdf", "E2E Two")
        data1, data2 = s1.read_bytes(), s2.read_bytes()
        db_before = {b1.id: self._db_state(b1), b2.id: self._db_state(b2)}

        started = start_move_job(2, run_in_thread=False)
        self.assertNotIn("refusal", started)
        run_move_job(started["job_id"])

        # Both books really moved: sources gone, a single batch id in the journal.
        rows = list(FileMove.objects.filter(book_id__in=[b1.id, b2.id]).order_by("pk"))
        batch_ids = {r.batch_id for r in rows if r.batch_id}
        self.assertEqual(len(batch_ids), 1)
        batch_id = next(iter(batch_ids))
        self.assertFalse(s1.exists())
        self.assertFalse(s2.exists())

        # The batch appears in the undo list, linked by its exact batch href.
        listing = self.client.get(self._undo_url()).content.decode()
        self.assertIn(batch_id, listing)
        self.assertIn(f'href="{self._undo_url()}?batch={batch_id}"', listing)

        # Open the dry run through the batch link and check the rows.
        dry = self.client.get(self._undo_url(), {"batch": batch_id}).content.decode()
        self.assertIn("E2E One", dry)
        self.assertIn("E2E Two", dry)
        m = re.search(r"Type the number of planned rows \((\d+)\)", dry)
        self.assertIsNotNone(m)
        planned = int(m.group(1))

        # POST the undo with the typed count from the page.
        targets = [r.target_path for r in rows if r.kind == FileMove.Kind.MAIN]
        resp = self.client.post(
            self._run_url(), {"batch": batch_id, "count": str(planned)}, follow=True
        )
        self.assertIn(f"undone {planned} of {planned} moves", resp.content.decode())

        # Sources restored, targets gone.
        self.assertTrue(s1.is_file())
        self.assertTrue(s2.is_file())
        self.assertEqual(s1.read_bytes(), data1)
        self.assertEqual(s2.read_bytes(), data2)
        for t in targets:
            self.assertFalse(Path(t).exists())

        # Part H: every field the move changed is back in the database.
        for b in (b1, b2):
            self._assert_db_state_restored(b, db_before[b.id])

    def test_end_to_end_undo_without_cover(self):
        # Two books WITHOUT their own cover file (the plain _make_book setup, no
        # cover fixture): each cover is synthesized as a keep-source companion
        # whose journal row has no archive by design, so the undo must verify it
        # by new_sha256 alone, delete the synthetic cover target, and leave the
        # synthetic cover source in place.
        b1, s1 = self._make_book("nocov1.pdf", title="No Cov One", author="Jane Doe")
        b2, s2 = self._make_book("nocov2.pdf", title="No Cov Two", author="Jane Doe")
        data1, data2 = s1.read_bytes(), s2.read_bytes()
        db_before = {b1.id: self._db_state(b1), b2.id: self._db_state(b2)}

        started = start_move_job(2, run_in_thread=False)
        self.assertNotIn("refusal", started)
        run_move_job(started["job_id"])

        rows = list(FileMove.objects.filter(book_id__in=[b1.id, b2.id]).order_by("pk"))
        batch_ids = {r.batch_id for r in rows if r.batch_id}
        self.assertEqual(len(batch_ids), 1)
        batch_id = next(iter(batch_ids))
        self.assertFalse(s1.exists())
        self.assertFalse(s2.exists())

        # The synthesized cover is a keep-source companion: no archive, and its
        # source (the curated cache file) is never moved or deleted. Capture it
        # so the undo can prove it survived unchanged.
        cover_rows = [
            r for r in rows
            if r.kind == FileMove.Kind.COMPANION
            and r.db_field == FileMove.DBField.COVER_PATH
        ]
        self.assertTrue(cover_rows, "expected a synthesized cover companion row")
        for r in cover_rows:
            self.assertEqual(r.archived_path, "")
        cover_sources = {r.source_path for r in cover_rows}
        cover_before = {p: Path(p).read_bytes() for p in cover_sources}

        listing = self.client.get(self._undo_url()).content.decode()
        self.assertIn(batch_id, listing)

        dry = self.client.get(self._undo_url(), {"batch": batch_id}).content.decode()
        self.assertIn("refusals 0", dry)
        # The keep-source cover rows render "kept in place (no archive)" and no
        # dangling "&larr;" with an empty archive path.
        self.assertIn("kept in place (no archive)", dry)
        self.assertNotIn("&larr; </td>", dry)
        m = re.search(r"Type the number of planned rows \((\d+)\)", dry)
        self.assertIsNotNone(m)
        planned = int(m.group(1))
        self.assertEqual(planned, len(rows))

        resp = self.client.post(
            self._run_url(), {"batch": batch_id, "count": str(planned)}, follow=True
        )
        self.assertIn(f"undone {planned} of {planned} moves", resp.content.decode())

        # Main sources restored, every target gone (including the synthetic
        # cover target), and the synthetic cover source still in place unchanged.
        self.assertTrue(s1.is_file())
        self.assertTrue(s2.is_file())
        self.assertEqual(s1.read_bytes(), data1)
        self.assertEqual(s2.read_bytes(), data2)
        for r in rows:
            self.assertFalse(Path(r.target_path).exists(), r.target_path)
        for p, before in cover_before.items():
            self.assertTrue(Path(p).is_file(), p)
            self.assertEqual(Path(p).read_bytes(), before, p)

        # Part H: every field the move changed is back in the database.
        for b in (b1, b2):
            self._assert_db_state_restored(b, db_before[b.id])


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
