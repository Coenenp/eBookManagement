"""Destination root (J5 PR 2): organise approved books outside every scan folder.

Part A covers ``move_base_dir``, the planner refusals, the plan-time target
collision rule and the per-row revert stop folder. Part B adds the scanner
exclusion/refusal, the system check and the moves-page land text.
"""

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse

from books.checks import check_destination_root
from books.models import Book, FileMove, FinalMetadata
from books.scanner.folder import _collect_files, scan_directory
from books.services.common import _target_parts
from books.services.moves import (
    _compute_target,
    _remove_empty_dirs,
    _revert_stop_folder,
    move_base_dir,
    move_location_text,
    plan_moves,
    plan_rows,
    revert_moves,
    run_moves,
)
from books.services.move_jobs import start_move_job
from books.tests.test_helpers import create_test_book_with_file, create_test_scan_folder


class DestinationRootMixin:
    """A temp base with a scan folder and a sibling destination root."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))
        self.scan_dir = Path(self.temp_dir) / "scan"
        self.scan_dir.mkdir(parents=True, exist_ok=True)
        self.dest_root = Path(self.temp_dir) / "dest"
        self.scan_folder = create_test_scan_folder(temp_dir=str(self.scan_dir), name="Scan Folder")

    def _make_book(self, name, *, scan_folder=None, title=None, author="", language="en", series="", content_type="ebook"):
        sf = scan_folder or self.scan_folder
        path = Path(sf.path) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake pdf " + name.encode())
        book = create_test_book_with_file(
            file_path=str(path), file_format="pdf", scan_folder=sf, content_type=content_type,
        )
        cover = Path(self.temp_dir) / "_default_cover.jpg"
        if not cover.exists():
            cover.write_bytes(b"\xff\xd8\xff\xd9")
        FinalMetadata.objects.create(
            book=book,
            final_title=title if title is not None else Path(name).stem,
            is_reviewed=True,
            language=language,
            final_author=author,
            final_series=series,
            final_cover_path=str(cover),
        )
        return book, path


class MoveBaseDirTests(DestinationRootMixin, TestCase):
    def test_compute_target_uses_destination_root(self):
        book, _ = self._make_book("b.pdf", title="Beta")
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            target = _compute_target(book, "Approved", "${title}.${ext}")
        self.assertEqual(Path(target), self.dest_root / "Approved" / "Beta.pdf")

    def test_plan_rows_renders_folder_relative_to_root(self):
        self._make_book("b.pdf", title="Beta")
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            plan = plan_moves(folder_pattern="English/Books", filename_pattern="${title}.${ext}")
            data = plan_rows(plan)
        self.assertEqual(data["rows"][0]["folder"], "English/Books")

    def test_target_parts_recovers_language_folder_relative_to_root(self):
        book, _ = self._make_book("b.pdf", title="Beta")
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            target = str(self.dest_root / "English" / "Books" / "Beta.pdf")
            folder, filename = _target_parts(target, book)
        self.assertEqual(folder, "English/Books")
        self.assertEqual(filename, "Beta.pdf")

    def test_unset_equals_scan_folder_behaviour(self):
        book, _ = self._make_book("b.pdf", title="Beta")
        target = _compute_target(book, "Approved", "${title}.${ext}")
        self.assertEqual(Path(target), Path(self.scan_folder.path) / "Approved" / "Beta.pdf")
        self.assertEqual(move_base_dir(book), Path(self.scan_folder.path))
        folder, filename = _target_parts(target, book)
        self.assertEqual(folder, "Approved")
        plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}")
        data = plan_rows(plan)
        self.assertEqual(data["rows"][0]["folder"], "Approved")


class PlannerRefusalTests(DestinationRootMixin, TestCase):
    def test_target_outside_root_skipped(self):
        book, _ = self._make_book("o.pdf", title="Out")
        outside = str(Path(self.temp_dir).resolve().parent / "escaped" / "Out.pdf")

        def _outside(book, folder_pattern, filename_pattern):
            return outside

        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            with mock.patch("books.services.moves._compute_target", side_effect=_outside):
                plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}")
        self.assertEqual(plan["planned"], [])
        self.assertIn(
            {"id": book.id, "reason": "move target is outside the destination root"},
            plan["skipped"],
        )

    def test_target_inside_scan_folder_skipped(self):
        book, _ = self._make_book("i.pdf", title="In")
        inside = str(self.scan_dir / "English" / "In.pdf")

        def _inside(book, folder_pattern, filename_pattern):
            return inside

        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            with mock.patch("books.services.moves._compute_target", side_effect=_inside):
                plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}")
        self.assertEqual(plan["planned"], [])
        self.assertIn(
            {"id": book.id, "reason": "move target is inside an active scan folder"},
            plan["skipped"],
        )

    REASON = "destination root overlaps a scan folder or the archive root"

    def _overlap_plan(self, root, archive_root=None):
        self._make_book("c.pdf", title="C")
        kwargs = {"DESTINATION_ROOT": str(root)}
        if archive_root is not None:
            kwargs["ARCHIVE_ROOT"] = str(archive_root)
        with self.settings(**kwargs):
            return plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}")

    def test_root_inside_scan_folder_skips_all(self):
        plan = self._overlap_plan(self.scan_dir / "nested")
        self.assertEqual(plan["planned"], [])
        self.assertTrue(all(s["reason"] == self.REASON for s in plan["skipped"]))

    def test_scan_folder_inside_root_skips_all(self):
        plan = self._overlap_plan(self.temp_dir)
        self.assertEqual(plan["planned"], [])
        self.assertTrue(all(s["reason"] == self.REASON for s in plan["skipped"]))

    def test_root_equal_scan_folder_skips_all(self):
        plan = self._overlap_plan(self.scan_dir)
        self.assertEqual(plan["planned"], [])
        self.assertTrue(all(s["reason"] == self.REASON for s in plan["skipped"]))

    def test_root_overlaps_archive_root_skips_all(self):
        plan = self._overlap_plan(self.dest_root, archive_root=self.dest_root)
        self.assertEqual(plan["planned"], [])
        self.assertTrue(all(s["reason"] == self.REASON for s in plan["skipped"]))

    def test_root_overlap_total_is_zero_when_count_total(self):
        for name in ("a.pdf", "b.pdf", "c.pdf"):
            self._make_book(name)
        with self.settings(DESTINATION_ROOT=str(self.scan_dir / "nested")):
            plan = plan_moves(
                count_total=True, limit=2,
                folder_pattern="Approved", filename_pattern="${title}.${ext}",
            )
        self.assertEqual(plan["total"], 0)


class CollisionRuleTests(DestinationRootMixin, TestCase):
    def test_collision_across_scan_folders(self):
        self.scan_folder.name = "A Scan"
        self.scan_folder.save(update_fields=["name"])
        scan2 = Path(self.temp_dir) / "scan2"
        scan2.mkdir(parents=True, exist_ok=True)
        sf_b = create_test_scan_folder(temp_dir=str(scan2), name="B Scan")
        b1, _ = self._make_book("a.pdf", scan_folder=self.scan_folder, title="Alpha")
        b2, _ = self._make_book("b.pdf", scan_folder=sf_b, title="Zeta")
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            plan = plan_moves(folder_pattern="Approved", filename_pattern="same.pdf")
        self.assertEqual([e["id"] for e in plan["planned"]], [b1.id])
        self.assertIn({"id": b2.id, "reason": "target-collision"}, plan["skipped"])

    def test_collision_unset_same_scan_folder(self):
        b1, _ = self._make_book("alpha.pdf", title="Alpha")
        b2, _ = self._make_book("zeta.pdf", title="Zeta")
        plan = plan_moves(folder_pattern="Approved", filename_pattern="same.pdf")
        self.assertEqual([e["id"] for e in plan["planned"]], [b1.id])
        self.assertIn({"id": b2.id, "reason": "target-collision"}, plan["skipped"])

    def test_collision_casefold(self):
        self._make_book("a.pdf", title="Case")
        self._make_book("b.pdf", title="case")
        plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}")
        self.assertEqual(len(plan["planned"]), 1)
        self.assertIn("target-collision", [s["reason"] for s in plan["skipped"]])

    def test_distinct_targets_untouched_and_none_not_collision(self):
        b1, _ = self._make_book("d1.pdf", title="One")
        b2, _ = self._make_book("d2.pdf", title="Two")
        b3, _ = self._make_book("d3.pdf", title="Two")
        real = _compute_target

        def _raise_for_b3(book, folder_pattern, filename_pattern):
            if book.id == b3.id:
                raise RuntimeError("boom")
            return real(book, folder_pattern, filename_pattern)

        with mock.patch("books.services.moves._compute_target", side_effect=_raise_for_b3):
            plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}")
        planned = {e["id"]: e for e in plan["planned"]}
        self.assertIn(b1.id, planned)
        self.assertIn(b2.id, planned)
        self.assertIn(b3.id, planned)
        self.assertIsNone(planned[b3.id]["target"])
        self.assertNotIn("target-collision", [s["reason"] for s in plan["skipped"]])


class CollisionStartJobTests(DestinationRootMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.jobs_dir = Path(self.temp_dir) / "move_jobs"
        self._jobs = self.settings(MOVE_JOBS_DIR=str(self.jobs_dir))
        self._jobs.enable()
        self.addCleanup(self._jobs.disable)

    def test_typed_count_matches_planned_after_collision(self):
        self._make_book("e1.pdf", title="Same", author="Jane Doe")
        self._make_book("e2.pdf", title="Same", author="Jane Doe")
        refused = start_move_job(2, run_in_thread=False)
        self.assertEqual(refused["refusal"], "refusing: typed 2, run moves 1")
        started = start_move_job(1, run_in_thread=False)
        self.assertNotIn("refusal", started)
        self.assertIn("job_id", started)


class RuntimeTargetExistsTests(DestinationRootMixin, TestCase):
    def test_existing_file_at_target_skipped_target_exists(self):
        book, src = self._make_book("rt.pdf", title="Runtime")
        plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}")
        target = Path(self.scan_dir) / "Approved" / "Runtime.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = b"existing different file content"
        target.write_bytes(existing)
        mtime = target.stat().st_mtime_ns

        result = run_moves(plan, folder_pattern="Approved", filename_pattern="${title}.${ext}")

        self.assertIn({"id": book.id, "reason": "target-exists"}, result["extra_skipped"])
        self.assertEqual(target.read_bytes(), existing)  # content unchanged
        self.assertEqual(target.stat().st_mtime_ns, mtime)  # mtime unchanged
        self.assertTrue(src.exists())  # source still present


class RevertStopFolderTests(DestinationRootMixin, TestCase):
    def _moved_book(self, name, under_root):
        src = Path(self.scan_dir) / name
        src.parent.mkdir(parents=True, exist_ok=True)
        data = b"%PDF-1.4 fake pdf " + name.encode()
        src.write_bytes(data)
        book = create_test_book_with_file(
            file_path=str(src), file_format="pdf", scan_folder=self.scan_folder, content_type="ebook",
        )
        archive = Path(self.temp_dir) / "Archive [To Delete]" / name
        archive.parent.mkdir(parents=True, exist_ok=True)
        target = (self.dest_root / "English" / "Books" / name) if under_root else (self.scan_dir / "Approved" / name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src), str(archive))
        os.rename(str(src), str(target))
        pf = book.primary_file
        pf.file_path = str(target)
        pf.save(update_fields=["file_path"])
        h = hashlib.sha256(data).hexdigest()
        row = FileMove.objects.create(
            book=book, kind=FileMove.Kind.MAIN, db_field=FileMove.DBField.FILE_PATH,
            source_path=str(src), target_path=str(target), archived_path=str(archive),
            state=FileMove.State.PENDING_DELETION, original_sha256=h, archived_sha256=h, new_sha256=h,
            previous_paths={"file_path": str(src), "cover_path": "", "opf_path": "", "final_path": ""},
        )
        return book, src, target, archive, row, data

    def test_revert_cleanup_stops_at_destination_root(self):
        book, src, target, archive, row, data = self._moved_book("r1.pdf", under_root=True)
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            result = revert_moves(book_ids=[book.id], execute=True)
        self.assertEqual(result["counts"]["restored"], 1)
        self.assertFalse((self.dest_root / "English" / "Books").exists())
        self.assertFalse((self.dest_root / "English").exists())
        self.assertTrue(self.dest_root.exists())

    def test_revert_legacy_row_stops_at_scan_folder(self):
        book, src, target, archive, row, data = self._moved_book("r2.pdf", under_root=False)
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            result = revert_moves(book_ids=[book.id], execute=True)
        self.assertEqual(result["counts"]["restored"], 1)
        self.assertFalse((self.scan_dir / "Approved").exists())
        self.assertTrue(self.scan_dir.exists())
        self.assertTrue(src.exists())  # restored source

    def test_revert_stop_folder_choice_per_row(self):
        book, src, target, archive, row, data = self._moved_book("r3.pdf", under_root=True)
        legacy, _, _, _, leg_row, _ = self._moved_book("r4.pdf", under_root=False)
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            self.assertEqual(_revert_stop_folder(row), str(self.dest_root))
            self.assertEqual(_revert_stop_folder(leg_row), self.scan_folder.path)

    def test_remove_empty_dirs_keeps_stop_and_never_climbs_outside(self):
        deep = self.dest_root / "a" / "b" / "c"
        deep.mkdir(parents=True, exist_ok=True)
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            _remove_empty_dirs(deep, self.dest_root)
        self.assertFalse((self.dest_root / "a").exists())
        self.assertTrue(self.dest_root.exists())


class ScannerDestinationRootTests(DestinationRootMixin, TestCase):
    def test_collect_files_excludes_destination_root(self):
        top = self.scan_dir / "top.pdf"
        top.write_bytes(b"%PDF-1.4 fake")
        organized = self.scan_dir / "organized"
        hidden = organized / "hidden.pdf"
        hidden.parent.mkdir(parents=True, exist_ok=True)
        hidden.write_bytes(b"%PDF-1.4 fake")
        with self.settings(DESTINATION_ROOT=str(organized)):
            ebook_files, _, _ = _collect_files(str(self.scan_dir), {".pdf"}, {".jpg"})
        self.assertIn(str(top), ebook_files)
        self.assertNotIn(str(hidden), ebook_files)

    def test_scan_directory_refuses_folder_inside_root(self):
        inside = self.dest_root / "sub"
        inside.mkdir(parents=True, exist_ok=True)
        (inside / "book.pdf").write_bytes(b"%PDF-1.4 fake")
        with self.settings(DESTINATION_ROOT=str(self.dest_root)):
            with self.assertRaises(ValueError):
                scan_directory(str(inside), self.scan_folder)
        self.assertEqual(Book.objects.count(), 0)


class SystemCheckTests(TestCase):
    @override_settings(DESTINATION_ROOT="relative/path")
    def test_check_requires_absolute_path(self):
        errors = check_destination_root(None)
        self.assertTrue(errors)
        self.assertTrue(any("absolute" in e.msg for e in errors))

    @override_settings(DESTINATION_ROOT="/root", ARCHIVE_ROOT="/root/archive")
    def test_check_rejects_archive_overlap(self):
        errors = check_destination_root(None)
        self.assertTrue(errors)
        self.assertTrue(any("archive" in e.msg for e in errors))


class MoveLocationTextTests(TestCase):
    @override_settings(DESTINATION_ROOT="/some/root")
    def test_move_location_text_set(self):
        self.assertEqual(move_location_text(), "Files are moved to: /some/root")

    def test_move_location_text_unset(self):
        self.assertEqual(move_location_text(), "Files are moved inside each scan folder")


class MovesPlanLocationTextTests(DestinationRootMixin, TestCase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.user = User.objects.create_user("planuser", "p@example.com", "pw")
        self.client.force_login(self.user)
        jobs_dir = Path(self.temp_dir) / "move_jobs"
        self._jobs = self.settings(MOVE_JOBS_DIR=str(jobs_dir))
        self._jobs.enable()
        self.addCleanup(self._jobs.disable)

    def test_plan_page_shows_move_location_text(self):
        resp = self.client.get(reverse("books:moves_plan"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Files are moved inside each scan folder")
        with override_settings(DESTINATION_ROOT="/some/root"):
            resp = self.client.get(reverse("books:moves_plan"))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Files are moved to: /some/root")
