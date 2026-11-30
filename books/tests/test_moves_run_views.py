"""Part B view tests for the move-run start/stop actions and job UI."""

import datetime
import json
import uuid
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from books.services.move_jobs import start_move_job
from books.tests.moves_fixtures import MovesFixtureMixin


class _MoveRunViewBase(MovesFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.jobs_dir = Path(self.temp_dir) / "move_jobs"
        self._settings = self.settings(MOVE_JOBS_DIR=str(self.jobs_dir))
        self._settings.enable()
        self.addCleanup(self._settings.disable)

        User = get_user_model()
        self.user = User.objects.create_user("moverunuser", "m@example.com", "pw")
        self.client.force_login(self.user)

    def _plan_url(self):
        return reverse("books:moves_plan")

    def _status_url(self):
        return reverse("books:moves_status")

    def _start_url(self):
        return reverse("books:moves_start")

    def _stop_url(self):
        return reverse("books:moves_stop")

    def _job_files(self):
        if not self.jobs_dir.is_dir():
            return []
        return sorted(p.name for p in self.jobs_dir.glob("*.json"))

    def _read_job(self, job_id):
        return json.loads((self.jobs_dir / f"{job_id}.json").read_text())

    def _write_job(self, job_id, data):
        (self.jobs_dir / f"{job_id}.json").write_text(json.dumps(data))

    def _running_job_id(self):
        self._make_book("job.pdf", title="Job Book")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        data = self._read_job(job_id)
        data["status"] = "running"
        data["heartbeat"] = timezone.now().isoformat()
        self._write_job(job_id, data)
        return job_id


class MovesStartStopViewTests(_MoveRunViewBase):
    def test_start_right_count_creates_job_and_redirects(self):
        self._make_book("a.pdf", title="A")
        self._make_book("b.pdf", title="B")
        with mock.patch("books.services.move_jobs.threading.Thread") as Thread:
            resp = self.client.post(self._start_url(), {"count": "2"})
        self.assertRedirects(resp, self._status_url())
        files = self._job_files()
        self.assertEqual(len(files), 1)
        Thread.return_value.start.assert_called_once()
        self.assertEqual(self._read_job(files[0][:-5])["status"], "queued")

    def test_start_wrong_count_refuses_and_creates_nothing(self):
        self._make_book("a.pdf", title="A")
        self._make_book("b.pdf", title="B")
        with mock.patch("books.services.move_jobs.threading.Thread"):
            resp = self.client.post(self._start_url(), {"count": "1"}, follow=True)
        self.assertIn("refusing: typed 1, run moves 2", resp.content.decode())
        self.assertEqual(self._job_files(), [])

    def test_stop_posts_and_creates_stop_file(self):
        job_id = self._running_job_id()
        resp = self.client.post(self._stop_url(), {"job_id": job_id})
        self.assertRedirects(resp, self._status_url())
        self.assertTrue((self.jobs_dir / f"{job_id}.stop").exists())


class MovesPlanJobBlockTests(_MoveRunViewBase):
    def test_plan_page_shows_start_form_when_no_job(self):
        self._make_book("a.pdf", title="A")
        content = self.client.get(self._plan_url()).content.decode()
        self.assertIn("Type the number of books shown (1) to move them now", content)
        self.assertIn('name="count"', content)
        self.assertIn("Move now", content)

    def test_running_job_hides_start_form_and_shows_progress(self):
        self._running_job_id()
        content = self.client.get(self._plan_url()).content.decode()
        self.assertIn("A move run is in progress", content)
        self.assertNotIn('name="count"', content)
        self.assertNotIn("Move now", content)

        status = self.client.get(self._status_url()).content.decode()
        self.assertIn("0 of 1 done", status)
        self.assertIn("running", status)


class MovesStatusInterruptedTests(_MoveRunViewBase):
    def test_status_page_shows_interrupted_with_recover(self):
        self._make_book("i.pdf", title="I")
        result = start_move_job(1, run_in_thread=False)
        job_id = result["job_id"]
        data = self._read_job(job_id)
        data["status"] = "running"
        data["heartbeat"] = (timezone.now() - datetime.timedelta(seconds=300)).isoformat()
        self._write_job(job_id, data)

        content = self.client.get(self._status_url()).content.decode()
        self.assertIn("interrupted", content)
        self.assertIn("recover_file_moves --apply", content)


class MovesRunMethodAndAuthTests(_MoveRunViewBase):
    def test_get_on_start_and_stop_405(self):
        for url in (self._start_url(), self._stop_url()):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 405, url)

    def test_anonymous_redirected_to_login(self):
        anon = Client()
        for url in (self._start_url(), self._stop_url()):
            resp = anon.post(url, {})
            self.assertEqual(resp.status_code, 302, url)
            self.assertIn("/login/", resp.url, url)

    def test_post_without_csrf_403(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        resp = csrf_client.post(self._start_url(), {"count": "1"})
        self.assertEqual(resp.status_code, 403)


class MovesStartFormLimitTests(_MoveRunViewBase):
    def test_start_form_uses_shown_count_and_limits_run(self):
        self._make_book("a.pdf", title="A")
        self._make_book("b.pdf", title="B")
        self._make_book("c.pdf", title="C")
        with mock.patch("books.services.move_jobs.MOVES_PAGE_LIMIT", 2), mock.patch(
            "books.views.moves.MOVES_PAGE_LIMIT", 2
        ):
            content = self.client.get(self._plan_url()).content.decode()
            self.assertIn("Type the number of books shown (2) to move them now", content)
            self.assertIn("showing the first 2 of 3 planned books", content)
            self.assertIn("the next run takes the rest", content)

            # typing 2 starts a run for exactly 2 books
            with mock.patch("books.services.move_jobs.threading.Thread"):
                resp = self.client.post(self._start_url(), {"count": "2"})
            self.assertRedirects(resp, self._status_url())
            files = self._job_files()
            self.assertEqual(len(files), 1)
            job = self._read_job(files[0][:-5])
            self.assertEqual(job["total"], 2)
            self.assertEqual(len(job["plan"]["planned"]), 2)

            # typing 3 is refused with the exact refusal text
            with mock.patch("books.services.move_jobs.threading.Thread"):
                resp = self.client.post(self._start_url(), {"count": "3"}, follow=True)
            self.assertIn("refusing: typed 3, run moves 2", resp.content.decode())


class MovesMissingViewTests(_MoveRunViewBase):
    def test_non_integer_count_shows_invalid_and_creates_nothing(self):
        self._make_book("a.pdf", title="A")
        resp = self.client.post(self._start_url(), {"count": "abc"}, follow=True)
        self.assertIn("invalid count", resp.content.decode())
        self.assertEqual(self._job_files(), [])

    def test_second_start_while_queued_refuses_no_second_job(self):
        self._make_book("a.pdf", title="A")
        with mock.patch("books.services.move_jobs.threading.Thread"):
            self.client.post(self._start_url(), {"count": "1"})
        self.assertEqual(len(self._job_files()), 1)
        with mock.patch("books.services.move_jobs.threading.Thread"):
            resp = self.client.post(self._start_url(), {"count": "1"}, follow=True)
        self.assertIn("refusing: a move run is already in progress", resp.content.decode())
        self.assertEqual(len(self._job_files()), 1)

    def test_stop_invalid_or_unknown_id_refuses_no_stop_file(self):
        for bad in ("../evil", str(uuid.uuid4())):
            resp = self.client.post(self._stop_url(), {"job_id": bad}, follow=True)
            self.assertIn("refusing: job not running", resp.content.decode())
        self.assertEqual(list(Path(self.temp_dir).rglob("*.stop")), [])

    def test_start_success_message_shown_on_status(self):
        self._make_book("a.pdf", title="A")
        with mock.patch("books.services.move_jobs.threading.Thread"):
            resp = self.client.post(self._start_url(), {"count": "1"}, follow=True)
        self.assertIn("started move run", resp.content.decode())

    def test_stop_success_message_shown_on_status(self):
        job_id = self._running_job_id()
        resp = self.client.post(self._stop_url(), {"job_id": job_id}, follow=True)
        self.assertIn("stop requested for", resp.content.decode())
