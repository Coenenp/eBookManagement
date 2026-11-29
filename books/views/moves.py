"""Read-only moves plan and status views.

Both pages call the shared service functions in :mod:`books.services.moves`
(``plan_moves``/``plan_rows`` and ``status_view_data``) and hold no pipeline
logic of their own.  This pull request is read-only: no button starts, stops or
reverts anything, so there is no POST, no thread and no job file.
"""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import render
from django.views.generic import View

from books.services.moves import MOVES_PAGE_LIMIT, plan_moves, plan_rows, status_view_data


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
        }
        return render(request, self.template_name, context)


class MovesStatusView(LoginRequiredMixin, View):
    template_name = "books/moves/status.html"
    http_method_names = ["get"]  # GET only; anything else is 405.

    def get(self, request):
        data = status_view_data()
        context = {
            "page_title": "Move Status",
            "counts_per_state": data["counts_per_state"],
            "in_flight": data["in_flight"],
            "in_flight_count": data["in_flight_count"],
            "needs_review_rows": data["needs_review_rows"],
            "failed_rows": data["failed_rows"],
            "completed_rows": data["completed_rows"],
        }
        return render(request, self.template_name, context)
