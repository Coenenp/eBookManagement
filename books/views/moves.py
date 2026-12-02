"""Moves plan, status, and start/stop views.

The plan and status pages call the shared service functions in
:mod:`books.services.moves` (``plan_moves``/``plan_rows`` and
``status_view_data``) and :mod:`books.services.move_jobs` (``current_job``,
``job_status``, ``start_move_job``, ``request_stop``); these views hold no
pipeline logic of their own.  Starting and stopping a move run are POST-only
actions that report their result through Django messages and redirect back to
the status page (the same pattern as the batch action views).
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect, render
from django.views.generic import View

from books.services.move_jobs import current_job, job_status, request_stop, start_move_job
from books.services.moves import (
    MOVES_PAGE_LIMIT,
    move_location_text,
    plan_moves,
    plan_rows,
    status_view_data,
    undo_moves,
    undo_view_data,
)


class MovesPlanView(LoginRequiredMixin, View):
    template_name = "books/moves/plan.html"
    http_method_names = ["get"]  # GET only; anything else is 405.

    def get(self, request):
        plan = plan_moves(limit=MOVES_PAGE_LIMIT, count_total=True)
        data = plan_rows(plan, limit=MOVES_PAGE_LIMIT)
        context = {
            "page_title": "Moves",
            "total": data["total"],
            "shown": data["shown"],
            "rows": data["rows"],
            "skipped": data["skipped"],
            "job": current_job(),
            "move_location_text": move_location_text(),
        }
        return render(request, self.template_name, context)


class MovesStatusView(LoginRequiredMixin, View):
    template_name = "books/moves/status.html"
    http_method_names = ["get"]  # GET only; anything else is 405.

    def get(self, request):
        data = status_view_data()
        job = job_status()
        running = job is not None and job["status"] in ("running", "stopping")
        context = {
            "page_title": "Move Status",
            "counts_per_state": data["counts_per_state"],
            "in_flight": data["in_flight"],
            "in_flight_count": data["in_flight_count"],
            "needs_review_rows": data["needs_review_rows"],
            "failed_rows": data["failed_rows"],
            "completed_rows": data["completed_rows"],
            "job": job,
            "refresh": data["in_flight"] or running,
        }
        return render(request, self.template_name, context)


class _MoveActionView(LoginRequiredMixin, View):
    """Shared POST-only base for the start / stop actions.

    Runs the sub-view's ``_act``, reports a refusal as an error message or a
    success message, and redirects to the status page.
    """

    http_method_names = ["post"]

    def post(self, request):
        result = self._act(request)
        if result.get("refusal"):
            messages.error(request, result["refusal"])
        else:
            messages.success(request, result["message"])
            for text in self._extra_errors(result):
                messages.error(request, text)
        return redirect("books:moves_status")

    def _extra_errors(self, result):  # pragma: no cover - abstract
        """Extra error messages to send after a successful action (default none)."""
        return []

    def _act(self, request):  # pragma: no cover - abstract
        raise NotImplementedError


class MovesStartView(_MoveActionView):
    def _act(self, request):
        try:
            typed = int(request.POST.get("count", ""))
        except (TypeError, ValueError):
            return {"refusal": "invalid count"}
        result = start_move_job(typed)
        if result.get("refusal"):
            return result
        return {"message": f"started move run {result['job_id']}"}


class MovesStopView(_MoveActionView):
    def _act(self, request):
        job_id = request.POST.get("job_id", "")
        result = request_stop(job_id)
        if result.get("refusal"):
            return result
        return {"message": f"stop requested for {result['job_id']}"}


class MovesUndoView(LoginRequiredMixin, View):
    template_name = "books/moves/undo.html"
    http_method_names = ["get"]  # GET only; anything else is 405.

    def get(self, request):
        data = undo_view_data(
            batch=request.GET.get("batch", ""),
            book_ids=request.GET.get("book_ids", ""),
        )
        data["page_title"] = "Undo Moves"
        return render(request, self.template_name, data)


class MovesUndoRunView(_MoveActionView):
    def _act(self, request):
        batch = request.POST.get("batch", "").strip() or None
        book_ids = request.POST.get("book_ids", "").strip() or None
        try:
            typed = int(request.POST.get("count", ""))
        except (TypeError, ValueError):
            return {"refusal": "invalid count"}
        return undo_moves(batch, book_ids, typed)

    def _extra_errors(self, result):
        return [
            f"undo failed row {f['id']}: {f['reason']}"
            for f in result.get("failed", [])
        ] + [
            f"undo refused {r['id']}: {r['reason']}"
            for r in result.get("refusals", [])
        ]
