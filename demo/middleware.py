from threading import Lock

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone

from . import sample

NOT_SAVED = ('<div hx-swap-oob="innerHTML:#ingest-status">'
             '<span class="ingest-pill">La demo no guarda cambios</span></div>')


class DemoMiddleware:
    """Makes the whole app read-only, and keeps its sample data current.

    Every request runs in a transaction that is rolled back, so the real views
    do all their work and answer with the real card, and no visitor ever sees
    what another one typed.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.loaded_on = None
        self.loading = Lock()

    def __call__(self, request):
        today = timezone.localdate()
        with self.loading:  # requests run in parallel; load once
            if self.loaded_on != today:
                sample.load(today)
                self.loaded_on = today

        with transaction.atomic():
            response = self.get_response(request)
            transaction.set_rollback(True)

        if request.headers.get("HX-Request") == "true":
            if response.status_code == 404:
                # A next step on something that was never saved. htmx ignores
                # a 404, which would leave the button looking broken.
                return HttpResponse(NOT_SAVED)
            if request.method == "POST":
                response.write(NOT_SAVED)
        return response
