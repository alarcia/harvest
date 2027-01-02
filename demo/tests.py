from datetime import date, timedelta
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from packages import calendar
from packages.models import Package, PickupPoint, RawEmail
from reviews.models import ReferenceReview, Review

from . import sample

HTMX = {"HX-Request": "true"}

# What the sample data leaves empty on purpose: internal, or not a main case.
LEFT_OUT = {
    "Config.suggestion_prompt",
    "PickupPoint.display_name", "PickupPoint.location_key",
    "Package.carrier", "Package.carrier_tracking_number", "Package.shipment_id",
    "Package.item_id", "Package.asin", "Package.returned_on", "Package.cancelled_on",
    "Package.cost", "Package.estimated_arrival_end",
    "RawEmail.subject", "RawEmail.raw", "RawEmail.parse_error", "RawEmail.note",
    "RawEmail.dismissed",
    "Review.asin", "Review.suggestion_title", "Review.suggestion", "Review.review_id",
    "Review.approved_at",
}


@override_settings(
    ROOT_URLCONF="demo.urls",
    MIDDLEWARE=[*settings.MIDDLEWARE, "demo.middleware.DemoMiddleware"],
    # No collectstatic manifest in tests.
    STORAGES={"staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
)
class DemoTests(TestCase):
    def test_the_calendar_opens_calm(self):
        # Any day of the week, and across a leap day.
        for today in [date(2027, 1, 1) + timedelta(days=n) for n in range(7)] + [date(2028, 2, 29)]:
            with self.subTest(today=today):
                sample.load(today)
                self.assertFalse(RawEmail.objects.exclude(parse_error="").exists())
                self.assertFalse(Review.objects.stuck_approved(today).exists())
                self.assertEqual(
                    sorted(chip["kind"] for chip in calendar.get_chips(today, today, today)),
                    ["last_mile", "waiting", "waiting"])

    def test_every_field_has_sample_data_or_is_left_out_on_purpose(self):
        sample.load(timezone.localdate())
        empty = {
            f"{model.__name__}.{field.name}"
            for app in ("packages", "reviews")
            for model in apps.get_app_config(app).get_models()
            if model is not ReferenceReview  # only feeds the suggestion service
            for field in (*model._meta.fields, *model._meta.many_to_many)
            if not any(model.objects.values_list(field.name, flat=True))
        }
        self.assertEqual(empty, LEFT_OUT, "Show it in demo/sample.py, or add it to LEFT_OUT.")

    def test_every_page_and_card_opens(self):
        self.client.get("/")  # loads the sample data
        today = timezone.localdate().isoformat()
        urls = ["/", reverse("home"), reverse("reviews_list"), reverse("vine_rules"),
                reverse("stats_modal"), reverse("day_detail", args=[today])]
        urls += [reverse("package_detail", args=[pk])
                 for pk in Package.objects.values_list("pk", flat=True)]
        urls += [reverse("review_detail", args=[pk])
                 for pk in Review.objects.values_list("pk", flat=True)]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_the_landing_has_a_link_preview(self):
        html = self.client.get("/").content.decode()
        for tag in ('name="description"', 'property="og:title"', 'property="og:description"',
                    'property="og:url"'):
            self.assertIn(f"<meta {tag} content=", html)
        self.assertIn('<meta property="og:image" content='
                      '"https://harvest-demo.alarcia.dev/static/demo/og.png">', html)
        with open(finders.find("demo/og.png"), "rb") as image:
            header = image.read(24)
        self.assertEqual((int.from_bytes(header[16:20]), int.from_bytes(header[20:])), (1200, 630))

    def test_sample_data_follows_the_calendar(self):
        self.client.get("/")
        tomorrow = timezone.localdate() + timedelta(days=1)
        with patch("django.utils.timezone.localdate", return_value=tomorrow):
            self.client.get("/")
        self.assertEqual(Package.objects.get(state=Package.State.LAST_MILE).estimated_arrival,
                         tomorrow)

    def test_a_pickup_looks_done_but_is_not_saved(self):
        self.client.get("/")
        package = Package.objects.get(pickup_point__kind=PickupPoint.Kind.PEPE_Y_DALDA)
        response = self.client.post(reverse("confirm_pickup", args=[package.pk]),
                                    {"picked_up_on": timezone.localdate()}, headers=HTMX)
        self.assertContains(response, "<b>Estado</b> Recogido")
        self.assertContains(response, "La demo no guarda cambios")
        package.refresh_from_db()
        self.assertEqual(package.state, Package.State.AWAITING_PICKUP)

    def test_a_suggestion_follows_the_notes_and_reaches_the_editor(self):
        self.client.get("/")
        review = Review.objects.get(status=Review.Status.PENDING, rating=4)
        url = reverse("review_suggest", args=[review.pk])
        typed = {"notes": "Pesa poco.", "rating": "2"}
        with patch("urllib.request.urlopen") as urlopen:
            shown = self.client.post(url, {**typed, "action": "suggest"}, headers=HTMX)
            editor = self.client.post(url, {**typed, "action": "incorporate"}, headers=HTMX)
        urlopen.assert_not_called()
        for response in (shown, editor):
            self.assertContains(response, "Esperaba más")
            self.assertContains(response, "Pesa poco. Para lo que promete, se queda corto.")
        self.assertContains(editor, "Guardar borrador")
        review.refresh_from_db()
        self.assertEqual((review.rating, review.suggestion), (4, ""))

    def test_a_step_on_something_unsaved_says_why(self):
        self.client.get("/")
        review = Review.objects.filter(status=Review.Status.PENDING).first()
        response = self.client.get(reverse("review_approve", args=[review.pk]), headers=HTMX)
        self.assertContains(response, "La demo no guarda cambios")

    def test_serves_no_admin_and_no_mailbox_button(self):
        self.assertRaises(NoReverseMatch, reverse, "admin:index")
        for path in ("/admin/", "/demo/admin/"):
            self.assertEqual(self.client.get(path).status_code, 404)
        html = self.client.get(reverse("home")).content.decode()
        self.assertNotIn(reverse("ingest_now"), html)
        self.assertNotIn(reverse("add_package"), html)

    def test_the_shop_goes_by_its_sample_name(self):
        self.assertContains(self.client.get(reverse("home")), "</i>Tienda del barrio</span>")
        package = Package.objects.get(pickup_point__kind=PickupPoint.Kind.PEPE_Y_DALDA)
        card = self.client.get(reverse("package_detail", args=[package.pk]))
        self.assertContains(card, "Tienda del barrio")
        self.assertNotContains(card, "Pepe y Dalda")
