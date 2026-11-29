"""Part A service tests for the moves page: ``plan_rows`` and ``status_view_data``."""

from io import BytesIO
from pathlib import Path

from django.test import TestCase

from books.models import FileMove
from books.services.moves import plan_moves, plan_rows, status_view_data
from books.tests.moves_fixtures import MovesFixtureMixin


class PlanRowsTests(MovesFixtureMixin, TestCase):
    def _real_cover(self):
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (12, 12), (200, 30, 30)).save(buf, "JPEG")
        cover = Path(self.temp_dir) / "real.jpg"
        cover.write_bytes(buf.getvalue())
        return str(cover)

    def test_plan_rows_returns_all_fields(self):
        book, path = self._make_book(
            "alpha.pdf", title="Alpha", author="Jane Doe",
            series="The Saga", series_number="7",
        )
        plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}", limit=200)
        data = plan_rows(plan, limit=200)

        self.assertEqual(data["total"], 1)
        self.assertEqual(data["shown"], 1)
        self.assertEqual(data["skipped"], [])
        row = data["rows"][0]
        self.assertEqual(
            set(row.keys()),
            {
                "id", "title", "last_name", "first_name", "series",
                "series_number", "language", "format", "cover", "source",
                "folder", "filename", "flags",
            },
        )
        self.assertEqual(row["id"], book.id)
        self.assertEqual(row["title"], "Alpha")
        self.assertEqual(row["last_name"], "Doe")
        self.assertEqual(row["first_name"], "Jane")
        self.assertEqual(row["series"], "The Saga")
        self.assertEqual(row["series_number"], "7")
        self.assertEqual(row["language"], "en")
        self.assertEqual(row["format"], "pdf")
        self.assertIsNone(row["cover"])  # undecodable fake cover -> no URI
        self.assertEqual(row["source"], str(path))
        self.assertEqual(row["folder"], "Approved")
        self.assertEqual(row["filename"], "Alpha.pdf")
        self.assertEqual(row["flags"], [])

    def test_plan_rows_cover_data_uri_for_real_cover(self):
        self._make_book("beta.pdf", title="Beta", cover_path=self._real_cover())
        plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}", limit=200)
        data = plan_rows(plan, limit=200)
        self.assertTrue(data["rows"][0]["cover"].startswith("data:image/jpeg;base64,"))

    def test_plan_rows_total_not_capped_and_rows_in_plan_order(self):
        b1, _ = self._make_book("b1.pdf", title="aa")
        b2, _ = self._make_book("b2.pdf", title="bb")
        b3, _ = self._make_book("b3.pdf", title="cc")
        plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}", limit=200)
        data = plan_rows(plan, limit=2)

        self.assertEqual(data["total"], 3)
        self.assertEqual(data["shown"], 2)
        self.assertEqual([r["id"] for r in data["rows"]], [b1.id, b2.id])

    def test_plan_rows_skipped_with_reason(self):
        book, _ = self._make_book("skip.pdf", title="Skipped", author="John Smith")
        FileMove.objects.create(
            book=book,
            kind=FileMove.Kind.MAIN,
            db_field=FileMove.DBField.FILE_PATH,
            source_path=book.file_path,
            target_path=str(Path(self.temp_dir) / "x" / "skip.pdf"),
            state=FileMove.State.PLANNED,
        )
        plan = plan_moves(folder_pattern="Approved", filename_pattern="${title}.${ext}", limit=200)
        data = plan_rows(plan, limit=200)

        self.assertEqual(data["total"], 0)
        self.assertEqual(
            data["skipped"],
            [
                {
                    "id": book.id,
                    "reason": "unresolved planned (recover_file_moves --apply)",
                    "title": "Skipped",
                    "author": "Smith, John",
                }
            ],
        )


class PlanMovesCountTotalTests(MovesFixtureMixin, TestCase):
    def _skipped(self, name):
        book, _ = self._make_book(name)
        FileMove.objects.create(
            book=book,
            kind=FileMove.Kind.MAIN,
            db_field=FileMove.DBField.FILE_PATH,
            source_path=book.file_path,
            target_path=str(Path(self.temp_dir) / "elsewhere" / name),
            state=FileMove.State.PLANNED,
        )
        return book

    def test_count_total_true_scans_all_and_returns_exact_total(self):
        a, _ = self._make_book("a.pdf")
        b, _ = self._make_book("b.pdf")
        c = self._skipped("c.pdf")
        plan = plan_moves(limit=1, count_total=True)

        self.assertEqual(plan["total"], 2)  # A and B are plannable
        self.assertEqual([s["id"] for s in plan["skipped"]], [c.id])
        self.assertEqual([e["id"] for e in plan["planned"]], [a.id])

    def test_default_stops_at_limit_and_omits_total(self):
        a, _ = self._make_book("a.pdf")
        b, _ = self._make_book("b.pdf")
        c = self._skipped("c.pdf")
        plan = plan_moves(limit=1)

        self.assertNotIn("total", plan)
        self.assertEqual(plan["skipped"], [])
        self.assertEqual([e["id"] for e in plan["planned"]], [a.id])


class StatusViewDataTests(MovesFixtureMixin, TestCase):
    def _row(self, state, **kwargs):
        return FileMove.objects.create(
            kind=FileMove.Kind.MAIN,
            db_field=FileMove.DBField.FILE_PATH,
            source_path="/tmp/mv/book.pdf",
            target_path="/tmp/mv/out/book.pdf",
            state=state,
            **kwargs,
        )

    def test_counts_per_state_and_in_flight(self):
        self._row(FileMove.State.PLANNED)
        self._row(FileMove.State.PLANNED)
        self._row(FileMove.State.PURGED)
        data = status_view_data()

        self.assertEqual(data["counts_per_state"], {"planned": 2, "purged": 1})
        self.assertTrue(data["in_flight"])
        self.assertEqual(data["in_flight_count"], 2)

    def test_no_in_flight_when_nothing_unresolved(self):
        self._row(FileMove.State.NEEDS_REVIEW, review_flags=["cover-missing"])
        data = status_view_data()

        self.assertFalse(data["in_flight"])
        self.assertEqual(data["in_flight_count"], 0)

    def test_needs_review_and_failed_separated(self):
        nr = self._row(FileMove.State.NEEDS_REVIEW, review_flags=["cover-missing"])
        fl = self._row(FileMove.State.FAILED, error="boom")
        data = status_view_data()

        self.assertEqual([r["id"] for r in data["needs_review_rows"]], [nr.id])
        self.assertEqual(data["needs_review_rows"][0]["flag_codes"], ["cover-missing"])
        self.assertEqual([r["id"] for r in data["failed_rows"]], [fl.id])
        self.assertEqual(data["failed_rows"][0]["error"], "boom")

    def test_completed_rows_have_source_and_target(self):
        row = self._row(FileMove.State.PURGED)
        data = status_view_data()

        self.assertEqual(data["completed_rows"][0]["id"], row.id)
        self.assertEqual(data["completed_rows"][0]["source"], "/tmp/mv/book.pdf")
        self.assertEqual(data["completed_rows"][0]["target"], "/tmp/mv/out/book.pdf")

    def test_status_rows_carry_title_and_author(self):
        nr, _ = self._make_book("nr.pdf", title="Need Review", author="Jane Doe")
        fl, _ = self._make_book("fl.pdf", title="Failed Book", author="John Smith")
        cp, _ = self._make_book("cp.pdf", title="Completed Book", author="Jane Doe")
        self._row(FileMove.State.NEEDS_REVIEW, book=nr, review_flags=["cover-missing"])
        self._row(FileMove.State.FAILED, book=fl, error="boom")
        self._row(FileMove.State.PURGED, book=cp)

        data = status_view_data()

        self.assertEqual(data["needs_review_rows"][0].get("title"), "Need Review")
        self.assertEqual(data["needs_review_rows"][0].get("author"), "Doe, Jane")
        self.assertEqual(data["failed_rows"][0].get("title"), "Failed Book")
        self.assertEqual(data["failed_rows"][0].get("author"), "Smith, John")
        self.assertEqual(data["completed_rows"][0].get("title"), "Completed Book")
        self.assertEqual(data["completed_rows"][0].get("author"), "Doe, Jane")

    def test_status_title_author_query_count_stable(self):
        from django.db import connection

        from django.test.utils import CaptureQueriesContext

        def _add(n):
            for i in range(n):
                b, _ = self._make_book(f"nr{n}-{i}.pdf", title=f"NR {i}", author="Jane Doe")
                self._row(FileMove.State.NEEDS_REVIEW, book=b, review_flags=["cover-missing"])
                b, _ = self._make_book(f"fl{n}-{i}.pdf", title=f"FL {i}", author="Jane Doe")
                self._row(FileMove.State.FAILED, book=b, error="boom")
                b, _ = self._make_book(f"cp{n}-{i}.pdf", title=f"CP {i}", author="Jane Doe")
                self._row(FileMove.State.PURGED, book=b)

        _add(1)
        with CaptureQueriesContext(connection) as ctx1:
            status_view_data()
        n1 = len(ctx1.captured_queries)

        _add(4)  # now 5 rows of each kind
        with CaptureQueriesContext(connection) as ctx2:
            status_view_data()
        n2 = len(ctx2.captured_queries)

        self.assertEqual(n1, n2)
