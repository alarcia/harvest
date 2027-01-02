"""View-level tests for the reviews module's list and review actions.

Ingestion-side coverage (Review creation/matching from real emails) lives in
packages/tests.py, next to the parser/ingest fixtures it's built from.
"""

import json
from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from packages.models import Config, Package, PickupPoint

from .models import REVIEW_TAG_COLORS, ReferenceReview, Review, ReviewTag, vine_window
from .suggest import SuggestionUnavailable, suggest_draft
from .views import _gamification_status, _window_stats


def _package(ordered_on=None, picked_up_on=None, state=None, is_vine=True,
             description="Producto de prueba"):
    """A package the user already has, unless a test says otherwise.

    The reviews page only ever lists products in hand (see
    `ReviewQuerySet.received`), so "picked up" is the default and `state=` is
    how a test builds the exception. Without a day of its own a pickup is
    dated on the order day — near enough for a fixture, and it keeps every
    caller that only cares about window placement unchanged."""
    point = PickupPoint.objects.create(
        name=f"Amazon Locker - Test {PickupPoint.objects.count()}",
        kind=PickupPoint.Kind.AMAZON_LOCKER,
    )
    if state is None:
        state = Package.State.PICKED_UP
        picked_up_on = picked_up_on or ordered_on
    return Package.objects.create(
        pickup_point=point, description=description, is_vine=is_vine,
        ordered_on=ordered_on, picked_up_on=picked_up_on, state=state,
    )


def _review_ordered(ordered_on, status=Review.Status.PENDING, **kwargs):
    """A review placed in a window by its package's ordered_on — which is what
    gives that window something to show."""
    pkg = _package(ordered_on=ordered_on)
    return Review.objects.create(package=pkg, product_title=pkg.description,
                                 status=status, **kwargs)


def _published(product_title, ordered_on=None, **kwargs):
    """A written review, with or without a package behind it — the two ways
    it gets filed into a window."""
    return Review.objects.create(
        package=_package(ordered_on=ordered_on) if ordered_on else None,
        product_title=product_title, status=Review.Status.PUBLISHED, **kwargs,
    )


class ReviewsListViewTests(TestCase):
    def setUp(self):
        # Anchored to the real `timezone.localdate()` the view reads, never to
        # a literal date, which would quietly drift out of the window.
        self.today = timezone.localdate()
        self.window_start, _ = vine_window(self.today)

    def _in_current(self, offset=0):
        """A date inside the current window, `offset` days after its start."""
        return self.window_start + timedelta(days=offset)

    def _ago(self, days):
        return self.today - timedelta(days=days)

    def _get(self, url=None, **params):
        # HX-Request avoids the full page (which pulls in the topbar's
        # {% static %} logo — needs a collectstatic manifest this dev
        # environment doesn't have); the calendar's own tests do the same.
        return self.client.get(url or reverse("reviews_list"), params, HTTP_HX_REQUEST="true")

    def test_defaults_to_the_last_180_days(self):
        response = self._get()
        self.assertEqual(response.context["window_start"], self._ago(179))
        self.assertEqual(response.context["window_end"], self.today)
        self.assertTrue(response.context["is_current_window"])

    def test_pending_review_without_order_date_is_hidden(self):
        # No package at all, or a package that was never ORDERED — either
        # way there's no order date, so its cycle is unknowable. Must not
        # show as pending anywhere: it surfaces on its own once the
        # "Gracias por tu reseña" email closes it into "Reseñas escritas".
        # The second one is in his hands (default), so the order date is the
        # only thing keeping it out.
        Review.objects.create(product_title="Sin paquete conocido", status=Review.Status.PENDING)
        pkg = _package(ordered_on=None)
        Review.objects.create(package=pkg, product_title=pkg.description,
                               status=Review.Status.PENDING)
        response = self._get()
        self.assertEqual(list(response.context["pendientes"]), [])
        self.assertEqual(list(response.context["vencidas"]), [])
        self.assertNotContains(response, "Sin paquete conocido")

    def test_pending_review_with_order_date_in_current_window_shows(self):
        pkg = _package(ordered_on=self._in_current())
        review = Review.objects.create(package=pkg, product_title=pkg.description,
                                        status=Review.Status.PENDING)
        response = self._get()
        self.assertIn(review, response.context["pendientes"])

    def test_review_of_a_package_not_yet_in_hand_is_hidden(self):
        # The bug (2026-08-02): rows ingestion created before it learned to
        # wait for the pickup are still `pending` against packages that never
        # arrived, and they were showing up in the backlog dateless — nothing
        # to review, and no due date to close them by. Same for a package that
        # regressed out of `picked_up`.
        for state in (Package.State.IN_TRANSIT, Package.State.AWAITING_PICKUP,
                       Package.State.RETURNED, Package.State.CANCELLED):
            with self.subTest(state=state):
                pkg = _package(ordered_on=self._in_current(), state=state,
                                description=f"Todavía no lo tengo ({state})")
                review = Review.objects.create(package=pkg, product_title=pkg.description,
                                                status=Review.Status.PENDING)
                response = self._get()
                self.assertNotIn(review, response.context["pendientes"])
                self.assertNotIn(review, response.context["vencidas"])
                self.assertNotContains(response, pkg.description)

    def test_it_joins_the_backlog_once_the_package_is_received(self):
        # And the stored row needs no fixing to get there: the same review
        # shows the moment its package does.
        pkg = _package(ordered_on=self._in_current(), state=Package.State.AWAITING_PICKUP)
        review = Review.objects.create(package=pkg, product_title=pkg.description,
                                        status=Review.Status.PENDING)
        self.assertNotIn(review, self._get().context["pendientes"])

        pkg.state = Package.State.PICKED_UP
        pkg.picked_up_on = self.today
        pkg.save()
        self.assertIn(review, self._get().context["pendientes"])

    def test_a_home_delivery_counts_as_received(self):
        # No trip to make: "entregado" is the end of the line, and the product
        # is just as much in his hands as a picked-up one.
        pkg = _package(ordered_on=self._in_current(), state=Package.State.DELIVERED)
        pkg.actual_arrival = self.today
        pkg.save()
        review = Review.objects.create(package=pkg, product_title=pkg.description,
                                        status=Review.Status.PENDING)
        response = self._get()
        self.assertIn(review, response.context["pendientes"])
        self.assertContains(response, "Entregado el")

    def test_pendientes_are_sorted_by_due_on(self):
        # A package ordered earlier but picked up later has a later due date.
        # Pendientes must be sorted by due_on ascending (earliest deadline first),
        # breaking ties by ordered_on ascending.
        pkg1 = _package(ordered_on=self._in_current(1), picked_up_on=self._in_current(10))
        r1 = Review.objects.create(
            package=pkg1, product_title="Ordered first, received later",
            status=Review.Status.PENDING,
            due_on=self.today + timedelta(days=20),
        )
        pkg2 = _package(ordered_on=self._in_current(5), picked_up_on=self._in_current(6))
        r2 = Review.objects.create(
            package=pkg2, product_title="Ordered later, received first",
            status=Review.Status.PENDING,
            due_on=self.today + timedelta(days=10),
        )
        pkg3 = _package(ordered_on=self._in_current(2), picked_up_on=self._in_current(6))
        r3 = Review.objects.create(
            package=pkg3, product_title="Same due date, ordered earlier",
            status=Review.Status.PENDING,
            due_on=self.today + timedelta(days=10),
        )
        response = self._get()
        pendientes = list(response.context["pendientes"])
        self.assertEqual(pendientes, [r3, r2, r1])

    def test_non_vine_review_is_hidden_until_received_and_needs_toggle(self):
        pkg = _package(ordered_on=self._in_current(), state=Package.State.IN_TRANSIT,
                       is_vine=False, description="Compra normal")
        review = Review.objects.create(package=pkg, product_title=pkg.description,
                                       status=Review.Status.PENDING)

        response = self._get()
        self.assertNotIn(review, response.context["pendientes"])
        response = self._get(non_vine="1")
        self.assertNotIn(review, response.context["pendientes"])

        pkg.state = Package.State.DELIVERED
        pkg.actual_arrival = self.today
        pkg.save()

        response = self._get(non_vine="1")
        self.assertIn(review, response.context["pendientes"])
        response = self._get()
        self.assertNotIn(review, response.context["pendientes"])

    def test_toggle_shows_only_non_vine_products(self):
        # When "No vine" toggle is activated, ONLY non-Vine products must be shown,
        # never all products (Vine products must be excluded).
        pkg_vine = _package(ordered_on=self._in_current(), state=Package.State.DELIVERED,
                            is_vine=True, description="Producto Vine")
        pkg_vine.actual_arrival = self.today
        pkg_vine.save()
        rev_vine = Review.objects.create(package=pkg_vine, product_title=pkg_vine.description,
                                         status=Review.Status.PENDING)

        pkg_non = _package(ordered_on=self._in_current(), state=Package.State.DELIVERED,
                           is_vine=False, description="Compra Normal")
        pkg_non.actual_arrival = self.today
        pkg_non.save()
        rev_non = Review.objects.create(package=pkg_non, product_title=pkg_non.description,
                                        status=Review.Status.PENDING)

        # Default (toggle OFF): shows Vine, excludes non-Vine
        res_default = self._get()
        self.assertIn(rev_vine, res_default.context["pendientes"])
        self.assertNotIn(rev_non, res_default.context["pendientes"])
        self.assertNotContains(res_default, 'class="rev is-non-vine"')
        # Toggle checkbox must NOT have hx-get so it works instantly in the browser without reloading
        self.assertContains(res_default, 'id="rev-toggle-non-vine"')
        self.assertNotContains(res_default, 'id="rev-toggle-non-vine" hx-get')
        # Both items are present in DOM for client-side instant switching
        self.assertContains(res_default, 'data-is-vine="true"')
        self.assertContains(res_default, 'data-is-vine="false"')

        # Toggle ON (non_vine="1"): shows ONLY non-Vine, excludes Vine
        res_non_vine = self._get(non_vine="1")
        self.assertIn(rev_non, res_non_vine.context["pendientes"])
        self.assertNotIn(rev_vine, res_non_vine.context["pendientes"])
        self.assertContains(res_non_vine, 'class="rev is-non-vine"')

    def test_non_vine_multi_item_reviews_appear_when_picked_up(self):
        # A multi-item non-Vine order has packages that each get ordered_on.
        # Once picked up, each pending review must appear in the non-Vine view.
        order_day = self._in_current(1)
        pkg1 = _package(ordered_on=order_day, state=Package.State.PICKED_UP, is_vine=False)
        pkg2 = _package(ordered_on=order_day, state=Package.State.PICKED_UP, is_vine=False)
        r1 = Review.objects.create(package=pkg1, product_title="Tesla Alfombrillas", status=Review.Status.PENDING)
        r2 = Review.objects.create(package=pkg2, product_title="Tesla Hub", status=Review.Status.PENDING)

        response = self._get(non_vine="1")
        self.assertIn(r1, response.context["pendientes"])
        self.assertIn(r2, response.context["pendientes"])

    def test_the_badge_never_counts_a_package_he_does_not_have(self):
        # A due_on typed into the admin on an unreceived row would otherwise
        # nag from the top bar with nothing on the list to act on.
        pkg = _package(ordered_on=self._in_current(), state=Package.State.IN_TRANSIT)
        Review.objects.create(package=pkg, product_title=pkg.description,
                               status=Review.Status.PENDING,
                               due_on=self.today - timedelta(days=1))
        response = self._get()
        self.assertEqual(response.context["vencidas_count"], 0)
        self.assertEqual(list(response.context["vencidas"]), [])

    def test_the_row_says_when_it_was_ordered_and_since_when_he_has_it(self):
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current(3))
        Review.objects.create(package=pkg, product_title=pkg.description,
                               status=Review.Status.PENDING)
        response = self._get()
        self.assertContains(response, f"Pedido el {self._in_current().day} de")
        self.assertContains(response, f"Recogido el {self._in_current(3).day} de")

    def test_a_draft_row_carries_those_dates_too(self):
        # It used to print no date at all — the one row where he has already
        # spent time on the product said the least about it (user, 2026-08-02).
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current(3))
        Review.objects.create(package=pkg, product_title=pkg.description,
                               status=Review.Status.DRAFT,
                               title="Un titular", rating=4, text="Cuerpo.")
        response = self._get()
        self.assertEqual(len(response.context["borradores"]), 1)
        self.assertContains(response, f"Pedido el {self._in_current().day} de")
        self.assertContains(response, f"Recogido el {self._in_current(3).day} de")

    def test_overdue_review_is_urgent_only_on_current_window(self):
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        review = Review.objects.create(
            package=pkg, product_title=pkg.description, status=Review.Status.PENDING,
            due_on=self.today,  # the day it comes due is already overdue
        )
        response = self._get()
        self.assertIn(review, response.context["vencidas"])
        self.assertNotIn(review, response.context["pendientes"])

    def test_home_delivered_package_overdue_review_is_in_vencidas(self):
        pkg = _package(
            ordered_on=self._in_current(),
            state=Package.State.DELIVERED,
        )
        pkg.actual_arrival = self.today - timedelta(days=31)
        pkg.save()
        review = Review.objects.create(
            package=pkg, product_title=pkg.description, status=Review.Status.PENDING,
            due_on=pkg.actual_arrival + timedelta(days=30),
        )
        response = self._get()
        self.assertIn(review, response.context["vencidas"])
        self.assertNotIn(review, response.context["pendientes"])
        self.assertEqual(response.context["vencidas_count"], 1)

    def test_draft_gets_its_own_group_above_urgent_and_pending(self):
        pkg1 = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        draft = Review.objects.create(
            package=pkg1, product_title="Borrador Title", status=Review.Status.DRAFT,
            title="Un titular", rating=4, text="El cuerpo de la reseña.",
        )
        pkg2 = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        urgent = Review.objects.create(
            package=pkg2, product_title="Urgente Title", status=Review.Status.PENDING,
            due_on=self.today - timedelta(days=2),
        )
        pkg3 = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        pending = Review.objects.create(
            package=pkg3, product_title="Pendiente Title", status=Review.Status.PENDING,
            due_on=self.today + timedelta(days=5),
        )
        response = self._get()
        self.assertIn(draft, response.context["borradores"])
        self.assertIn(urgent, response.context["vencidas"])
        self.assertIn(pending, response.context["pendientes"])
        self.assertNotIn(draft, response.context["pendientes"])
        self.assertNotIn(draft, response.context["vencidas"])
        self.assertNotIn(draft, response.context["confirmed"])  # not history yet
        # The order the user asked for, read straight off the rendered page:
        # Borradores top of the list, then Urgentes, then Pendientes.
        body = response.content.decode()
        self.assertLess(body.index("Borradores"), body.index("⚠ Urgentes"))
        self.assertLess(body.index("⚠ Urgentes"), body.index("Pendientes"))
        self.assertIn("Un titular", body)  # recognisable without opening it

    def test_review_groups_are_collapsible_details_and_open_by_default(self):
        # Borradores, Urgentes, and Pendientes must be <details ... open> (collapsible,
        # open by default) with <summary> and count badge. Reseñas escritas is <details>
        # without open (closed by default).
        pkg1 = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        Review.objects.create(
            package=pkg1, product_title="Draft Item", status=Review.Status.DRAFT,
            title="Draft Title",
        )
        pkg2 = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        Review.objects.create(
            package=pkg2, product_title="Urgent Item", status=Review.Status.PENDING,
            due_on=self.today - timedelta(days=2),
        )
        pkg3 = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        Review.objects.create(
            package=pkg3, product_title="Pending Item", status=Review.Status.PENDING,
            due_on=self.today + timedelta(days=5),
        )
        pkg4 = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        Review.objects.create(
            package=pkg4, product_title="Confirmed Item", status=Review.Status.PUBLISHED,
            published_on=self._in_current(),
        )

        response = self._get()
        body = response.content.decode()

        # Check drafts group
        self.assertIn('<details class="rev-group drafts" open>', body)
        self.assertIn('<summary><span>Borradores</span> <span class="rev-count" data-original-count="1">1</span></summary>', body)

        # Check urgent group
        self.assertIn('<details class="rev-group urgent" open>', body)
        self.assertIn('<summary><span>⚠ Urgentes</span> <span class="rev-count" data-original-count="1">1</span></summary>', body)

        # Check pending group
        self.assertIn('<details class="rev-group pending-group" data-has-pendientes="true" open>', body)
        self.assertIn('<summary><span>Pendientes</span> <span class="rev-count" data-original-count="1">1</span></summary>', body)

        # Check confirmed group: collapsible but closed by default (no open attribute)
        self.assertIn('<details class="rev-group confirmed">', body)
        self.assertNotIn('<details class="rev-group confirmed" open>', body)
        self.assertIn('<summary><span>Reseñas escritas</span> <span class="rev-count" data-original-count="1">1</span></summary>', body)

    def test_overdue_draft_leaves_the_urgent_group_but_counts_in_badge(self):
        # A draft row sits in "Borradores" rather than "Urgentes" so its
        # headline is visible, but until it is submitted to Amazon it remains
        # an overdue chore and counts towards the urgent badge in the top bar.
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        draft = Review.objects.create(
            package=pkg, product_title=pkg.description, status=Review.Status.DRAFT,
            title="Un titular", rating=4, text="Cuerpo.",
            due_on=self.today - timedelta(days=3),
        )
        response = self._get()
        self.assertIn(draft, response.context["borradores"])
        self.assertEqual(list(response.context["vencidas"]), [])
        self.assertEqual(response.context["vencidas_count"], 1)
        self.assertContains(response, "vencida desde el")

    def test_review_with_notes_only_sits_in_borradores(self):
        # A review that has suggestion notes is considered a draft, so it appears
        # at the top under Borradores instead of in Pendientes.
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        review = Review.objects.create(
            package=pkg, product_title="Con notas", status=Review.Status.PENDING,
            notes="Primeras impresiones del producto",
        )
        response = self._get()
        self.assertIn(review, response.context["borradores"])
        self.assertNotIn(review, response.context["pendientes"])
        self.assertNotIn(review, response.context["vencidas"])

    def test_overdue_review_with_notes_sits_in_borradores_and_counts_in_badge(self):
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current())
        review = Review.objects.create(
            package=pkg, product_title="Con notas urgente", status=Review.Status.PENDING,
            notes="Primeras impresiones",
            due_on=self.today - timedelta(days=4),
        )
        response = self._get()
        self.assertIn(review, response.context["borradores"])
        self.assertEqual(list(response.context["vencidas"]), [])
        self.assertEqual(response.context["vencidas_count"], 1)
        self.assertContains(response, "vencida desde el")

    def test_non_vine_review_with_notes_sits_in_non_vine_borradores(self):
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current(),
                       is_vine=False, description="Compra normal")
        review = Review.objects.create(
            package=pkg, product_title=pkg.description, status=Review.Status.PENDING,
            notes="Notas de compra personal",
        )
        response = self._get(non_vine="1")
        self.assertIn(review, response.context["borradores"])
        self.assertNotIn(review, response.context["pendientes"])

    def test_overdue_non_vine_review_never_counts_in_badge_nor_urgent_group(self):
        # Non-Vine purchases are voluntary, so they must never nag via the badge
        # nor join the "Urgentes" section, even when overdue or with non_vine toggle on.
        pkg = _package(ordered_on=self._in_current(), picked_up_on=self._in_current(),
                       is_vine=False, description="Compra normal")
        review = Review.objects.create(
            package=pkg, product_title=pkg.description, status=Review.Status.PENDING,
            due_on=self.today - timedelta(days=5),
        )
        response = self._get()
        self.assertEqual(response.context["vencidas_count"], 0)
        self.assertEqual(list(response.context["vencidas"]), [])
        self.assertNotIn(review, response.context["pendientes"])

        # When the user opts to see non-Vine items, it appears in "pendientes", never "vencidas".
        response_all = self._get(non_vine="1")
        self.assertEqual(response_all.context["vencidas_count"], 0)
        self.assertEqual(list(response_all.context["vencidas"]), [])
        self.assertIn(review, response_all.context["pendientes"])

    def test_an_order_that_left_the_window_is_shown_earlier_but_never_urgent(self):
        # 180 days on, an order no longer counts for Amazon: it leaves the
        # current page and the badge, and waits one page back as a plain
        # pending item — still reviewable, never urgent.
        pkg = _package(ordered_on=self._ago(180), picked_up_on=self._ago(175))
        review = Review.objects.create(
            package=pkg, product_title=pkg.description, status=Review.Status.PENDING,
            due_on=self._ago(161),
        )
        current_response = self._get()
        self.assertNotIn(review, current_response.context["pendientes"])
        self.assertNotIn(review, current_response.context["vencidas"])
        self.assertEqual(current_response.context["vencidas_count"], 0)

        past_response = self._get(current_response.context["prev_window_url"])
        self.assertFalse(past_response.context["is_current_window"])
        self.assertFalse(past_response.context["stats"]["is_current"])
        self.assertEqual(list(past_response.context["vencidas"]), [])
        self.assertIn(review, past_response.context["pendientes"])

    def test_the_day_it_turns_180_days_old_it_still_counts(self):
        review = _review_ordered(self._ago(179), due_on=self._ago(150))
        response = self._get()
        self.assertIn(review, response.context["vencidas"])
        self.assertEqual(response.context["vencidas_count"], 1)

    def test_no_paging_when_everything_is_in_the_current_window(self):
        _review_ordered(self._in_current(3))
        response = self._get()
        self.assertIsNone(response.context["next_window_url"])
        self.assertIsNone(response.context["prev_window_url"])
        self.assertIsNone(response.context["current_window_url"])

    def test_paging_steps_whole_windows_and_skips_empty_ones(self):
        # Something 400 days ago, nothing in the window right before the
        # current one: back jumps two windows, onto the one ending 360 days
        # ago, never onto an empty page.
        review = _review_ordered(self._ago(400))

        response = self._get()
        self.assertIn(f"until={self._ago(360).isoformat()}", response.context["prev_window_url"])

        prev_response = self._get(response.context["prev_window_url"])
        self.assertEqual(prev_response.status_code, 200)
        self.assertEqual(prev_response.context["window_start"], self._ago(539))
        self.assertIn(review, prev_response.context["pendientes"])
        # Forward from there skips the empty window too, back to the current one.
        self.assertEqual(prev_response.context["next_window_url"], reverse("reviews_list"))
        self.assertEqual(prev_response.context["current_window_url"], reverse("reviews_list"))

    def test_forward_stops_at_the_next_window_with_something_in_it(self):
        _review_ordered(self._ago(200))
        _review_ordered(self._ago(400))
        oldest = self._get(until=self._ago(360).isoformat())
        self.assertIn(f"until={self._ago(180).isoformat()}", oldest.context["next_window_url"])

    def test_today_or_a_later_day_redirects_to_current(self):
        for until in (self.today, self.today + timedelta(days=1)):
            with self.subTest(until=until):
                response = self._get(until=until.isoformat())
                self.assertRedirects(response, reverse("reviews_list"), fetch_redirect_response=False)

    def test_malformed_until_param_redirects_to_current(self):
        response = self._get(until="not-a-date")
        self.assertRedirects(response, reverse("reviews_list"), fetch_redirect_response=False)

    def test_unknown_until_redirect_preserves_the_toggle(self):
        response = self._get(until="not-a-date", non_vine="1")
        self.assertRedirects(response, reverse("reviews_list") + "?non_vine=1",
                              fetch_redirect_response=False)

    def test_paging_and_refetching_carry_the_filters_in_use(self):
        # The filters change in the browser and htmx reads hx-get only once, on
        # load: written into those URLs they would be lost, or come back stale.
        until = self._ago(180).isoformat()
        response = self._get(until=until, non_vine="1")
        self.assertContains(response, 'hx-include="#rev-toggle-non-vine, #rev-tag-filter"')
        self.assertContains(response, 'name="non_vine" value="1" checked')
        self.assertEqual(response.context["self_url"], f"{reverse('reviews_list')}?until={until}")

    @override_settings(STORAGES={
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })  # the full-page branch renders the topbar's {% static %} logo, which
        # needs a collectstatic manifest this dev/test environment doesn't have
    def test_history_restore_request_gets_the_full_page_not_a_fragment(self):
        # Same htmx gotcha as the calendar: a post-cache-miss browser-back
        # request carries HX-Request too, but htmx replaces the whole
        # document with the response, so it must get the full page.
        fragment = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true").content
        self.assertNotIn(b"<!doctype html>", fragment)

        restored = self.client.get(
            reverse("reviews_list"), HTTP_HX_REQUEST="true",
            HTTP_HX_HISTORY_RESTORE_REQUEST="true").content
        self.assertIn(b"<!doctype html>", restored)
        self.assertIn(b"app-topbar", restored)
        self.assertIn(b"app-bottombar", restored)
        self.assertIn(b"https://www.amazon.es/vine/vine-items?queue=potluck", restored)

    def test_confirmed_review_shows_product_title_not_review_headline(self):
        # The bug this guards: the card must lead with what the product
        # *is*, not the review's own headline ("Cumple con su función" reads
        # like nonsense without knowing what it's reviewing).
        pkg = _package(ordered_on=self._in_current())
        Review.objects.create(
            package=pkg, product_title="Nombre real del producto",
            status=Review.Status.PUBLISHED, title="Cumple con su función", rating=4,
        )
        response = self._get()
        self.assertContains(response, "Nombre real del producto")
        self.assertContains(response, "Cumple con su función")  # still shown, just secondary

    def test_written_reviews_are_filed_in_their_own_window(self):
        # The history section is "what I wrote for this period", not an
        # ever-growing pile repeated identically on every page.
        _published("Del periodo pasado", ordered_on=self._ago(200))
        _published("De este periodo", ordered_on=self._in_current())

        response = self._get()
        self.assertEqual([r.product_title for r in response.context["confirmed"]],
                          ["De este periodo"])

        # And a written review is enough to give its window something to
        # show, with nothing pending in it.
        past = self._get(response.context["prev_window_url"])
        self.assertEqual(past.status_code, 200)
        self.assertEqual([r.product_title for r in past.context["confirmed"]],
                          ["Del periodo pasado"])

    def test_written_review_without_a_package_is_filed_by_when_it_was_written(self):
        # The pre-Harvest import and the rows "Gracias por tu reseña" creates
        # on its own carry no order date at all. Shelving them by the only
        # date we have beats hiding the whole corpus from every window.
        _published("Escrita en este ciclo", published_on=self._in_current())
        _published("Escrita hace años", published_on=date(2025, 3, 1))

        response = self._get()
        self.assertEqual([r.product_title for r in response.context["confirmed"]],
                          ["Escrita en este ciclo"])

    def test_confirmed_review_card_shows_written_date_and_package_dates(self):
        pkg = _package(ordered_on=self.today - timedelta(days=10),
                       picked_up_on=self.today - timedelta(days=8),
                       description="Teclado mecánico RGB")
        Review.objects.create(
            package=pkg,
            product_title="Teclado mecánico RGB",
            status=Review.Status.PUBLISHED,
            approved_on=self.today - timedelta(days=5),
            published_on=self.today - timedelta(days=2),
            title="Excelente teclado",
            rating=5,
        )
        response = self._get()
        # Card contains both written date (approved_on) and Amazon validation (published_on) with delay
        self.assertContains(response, f"Escrita el {pkg.review.approved_on.day} de ")
        self.assertContains(response, f"Publicada el {pkg.review.published_on.day} de ")
        self.assertContains(response, "tardó 3 días")
        # Card contains order and delivery/pickup dates
        self.assertContains(response, f"Pedido el {pkg.ordered_on.day} de ")
        self.assertContains(response, f"Recogido el {pkg.picked_up_on.day} de ")

        # Detail modal also displays "Escrita el", "Publicada el", and the delay
        detail_resp = self.client.get(reverse("review_detail", args=[pkg.review.pk]))
        self.assertContains(detail_resp, f"<b>Escrita</b> el {pkg.review.approved_on.day} de ")
        self.assertContains(detail_resp, f"<b>Publicada</b> el {pkg.review.published_on.day} de ")
        self.assertContains(detail_resp, "tardó 3 días")

    def test_written_review_only_published_displays_published_date(self):
        pkg = _package(ordered_on=self.today - timedelta(days=15),
                       picked_up_on=self.today - timedelta(days=13),
                       description="Cargador USB-C")
        rev = Review.objects.create(
            package=pkg,
            product_title="Cargador USB-C",
            status=Review.Status.PUBLISHED,
            published_on=self.today - timedelta(days=3),
            title="Carga rápida",
            rating=4,
        )
        self.assertIsNone(rev.validation_days)
        response = self._get()
        self.assertContains(response, f"Publicada el {rev.published_on.day} de ")
        # Does not claim it was written on that date
        self.assertNotContains(response, f"Escrita el {rev.published_on.day} de ")

    def test_validation_days_property(self):
        rev = Review(
            product_title="Test",
            approved_on=self.today - timedelta(days=4),
            published_on=self.today - timedelta(days=4),
        )
        self.assertEqual(rev.validation_days, 0)

        rev.published_on = self.today - timedelta(days=3)
        self.assertEqual(rev.validation_days, 1)

        rev.published_on = self.today
        self.assertEqual(rev.validation_days, 4)

        rev.published_on = None
        self.assertIsNone(rev.validation_days)

        rev.approved_on = None
        self.assertIsNone(rev.validation_days)

    def test_unwritten_reviews_have_sort_controls_and_date_attributes(self):
        pkg = _package(ordered_on=self.today - timedelta(days=12),
                       picked_up_on=self.today - timedelta(days=10),
                       description="Auriculares Bluetooth")
        Review.objects.create(
            package=pkg,
            product_title="Auriculares Bluetooth",
            status=Review.Status.PENDING,
            due_on=self.today + timedelta(days=4),
        )
        response = self._get()
        self.assertContains(response, 'id="rev-sort-unwritten"')
        self.assertContains(response, 'data-sort-by="default"')
        self.assertContains(response, 'Urgencia')
        self.assertContains(response, 'data-sort-by="received"')
        self.assertContains(response, 'data-sort-by="ordered"')
        expected_ordered = (self.today - timedelta(days=12)).isoformat()
        expected_received = (self.today - timedelta(days=10)).isoformat()
        self.assertContains(response, f'data-ordered-on="{expected_ordered}"')
        self.assertContains(response, f'data-received-on="{expected_received}"')

    def test_confirmed_reviews_have_sort_controls_and_date_attributes(self):
        pkg = _package(ordered_on=self.today - timedelta(days=20),
                       picked_up_on=self.today - timedelta(days=18),
                       description="Lámpara LED")
        Review.objects.create(
            package=pkg,
            product_title="Lámpara LED",
            status=Review.Status.APPROVED,
            approved_on=self.today - timedelta(days=15),
            title="Buena luz",
            rating=5,
        )
        response = self._get()
        self.assertContains(response, 'id="rev-sort-written"')
        self.assertContains(response, 'data-sort-by="written"')
        self.assertContains(response, 'data-sort-by="published"')
        self.assertContains(response, 'data-sort-by="received"')
        self.assertContains(response, 'data-sort-by="ordered"')
        self.assertContains(response, 'Escrita')
        self.assertContains(response, 'Publicada')
        expected_review = (self.today - timedelta(days=15)).isoformat()
        expected_ordered = (self.today - timedelta(days=20)).isoformat()
        expected_received = (self.today - timedelta(days=18)).isoformat()
        self.assertContains(response, f'data-review-on="{expected_review}"')
        self.assertContains(response, f'data-written-on="{expected_review}"')
        self.assertContains(response, 'data-published-on=""')
        self.assertContains(response, f'data-ordered-on="{expected_ordered}"')
        self.assertContains(response, f'data-received-on="{expected_received}"')


class ReviewTagTests(TestCase):
    def setUp(self):
        self.review = _review_ordered(timezone.localdate())
        self.add_url = reverse("review_tag_add", args=[self.review.pk])

    def _tag(self, name, *reviews):
        tag = ReviewTag.objects.create(name=name)
        tag.reviews.set(reviews)
        return tag

    def test_the_filter_offers_only_tags_in_use_and_remembers_the_selected(self):
        tag = self._tag("cocina", self.review)
        unused = self._tag("sin usar")

        response = self.client.get(
            reverse("reviews_list"), {"tag": [tag.pk, unused.pk, "x"]}, HTTP_HX_REQUEST="true",
        )

        self.assertContains(response, f'name="tag" value="{tag.pk}" checked')
        self.assertContains(response, f'data-tag="{tag.pk}"')  # what the filter matches on
        self.assertNotContains(response, "sin usar")

    def test_adding_a_tag_updates_the_card_the_row_and_the_filter(self):
        selected = self._tag("coche", _review_ordered(timezone.localdate()))

        response = self.client.post(self.add_url, {"tag_name": "  Cocina  ", "tag": selected.pk})

        tag = self.review.tags.get()
        self.assertEqual(tag.name, "Cocina")
        self.assertContains(response, reverse("review_tag_remove", args=[self.review.pk, tag.pk]))
        self.assertContains(response, f'id="rev-row-tags-{self.review.pk}" hx-swap-oob="true"')
        self.assertContains(response, 'id="rev-tag-filter" hx-swap-oob="true"')
        self.assertContains(response, f'name="tag" value="{selected.pk}" checked')

    def test_adding_an_existing_tag_reuses_it_whatever_the_case(self):
        tag = self._tag("Álvaro")

        self.client.post(self.add_url, {"tag_name": "álvaro"})

        self.assertEqual(list(ReviewTag.objects.all()), [tag])
        self.assertIn(tag, self.review.tags.all())

    def test_the_card_suggests_only_the_tags_it_does_not_have(self):
        self._tag("coche", self.review)
        self._tag("cocina")

        response = self.client.get(reverse("review_detail", args=[self.review.pk]))

        self.assertContains(response, '<option value="cocina">')
        self.assertNotContains(response, '<option value="coche">')

    def test_new_tags_take_different_colors_until_the_palette_runs_out(self):
        colors = [self._tag(str(n)).color for n in range(len(REVIEW_TAG_COLORS) + 1)]

        self.assertEqual(colors, [*REVIEW_TAG_COLORS, REVIEW_TAG_COLORS[0]])

    def test_removing_a_tag_only_detaches_it_from_that_review(self):
        other_review = Review.objects.create(product_title="Otro producto")
        tag = self._tag("coche", self.review, other_review)
        url = reverse("review_tag_remove", args=[self.review.pk, tag.pk])

        for _ in range(2):  # the second, as from a card left open elsewhere
            self.assertEqual(self.client.post(url).status_code, 200)

        self.assertFalse(self.review.tags.exists())
        self.assertIn(tag, other_review.tags.all())

    def test_an_invalid_name_says_why_and_creates_nothing(self):
        for name, error in (
            ("   ", "Escribe el nombre de la etiqueta."),
            ("x" * 41, "La etiqueta no puede superar los 40 caracteres."),
        ):
            with self.subTest(name=name):
                response = self.client.post(self.add_url, {"tag_name": name})
                self.assertContains(response, error)
                self.assertFalse(ReviewTag.objects.exists())


class ReviewDetailViewTests(TestCase):
    def test_modal_heading_is_product_title(self):
        pkg = _package(ordered_on=date(2026, 2, 1))
        review = Review.objects.create(
            package=pkg, product_title="Nombre real del producto",
            status=Review.Status.PUBLISHED, title="Titular de la reseña",
        )
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertContains(response, "<h2>Nombre real del producto</h2>", html=True)
        self.assertContains(response, "Titular de la reseña")

    def test_pending_card_offers_writing_the_draft(self):
        review = Review.objects.create(product_title="Algo", status=Review.Status.PENDING)
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertContains(response, "Escribir borrador")
        self.assertContains(response, '{"action": "back"}')

    def test_draft_card_shows_its_text_and_offers_rewriting_it(self):
        # The whole point of the status: a draft reads like a written review
        # in the card, without having to reopen the editor.
        review = Review.objects.create(
            product_title="Algo", status=Review.Status.DRAFT,
            title="Mi titular", rating=4, text="Mi texto completo.",
        )
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertContains(response, "Mi titular")
        self.assertContains(response, "Mi texto completo.")
        self.assertContains(response, "4★")
        self.assertContains(response, "Editar borrador")

    def test_card_with_notes_only_is_considered_draft_but_has_no_written_text(self):
        review = Review.objects.create(
            product_title="Algo", status=Review.Status.PENDING,
            notes="Mis notas breves",
        )
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertContains(response, "<b>Estado</b> <span id=\"rev-meta-status\">Borrador</span>", html=True)
        self.assertContains(response, "Sin texto guardado.")
        self.assertContains(response, "Escribir borrador")
        self.assertNotContains(response, "Editar borrador")
        self.assertNotContains(response, "Ya la he publicado en Amazon")
        self.assertNotContains(response, "Borrador: todavía sin publicar en Amazon.")
        self.assertContains(response, '<span class="rev-dot">●</span>')

    def test_draft_card_provides_copy_buttons_for_title_and_text(self):
        review = Review.objects.create(
            product_title="Algo", status=Review.Status.DRAFT,
            title="Mi titular", rating=4, text="Mi texto completo.",
        )
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertContains(response, 'title="Copiar título"')
        self.assertContains(response, 'title="Copiar reseña"')
        self.assertContains(response, 'id="raw-rev-title"')
        self.assertContains(response, 'id="raw-rev-text"')

    def test_published_card_has_no_editor(self):
        review = Review.objects.create(product_title="Algo", status=Review.Status.PUBLISHED)
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertNotContains(response, "borrador")

    def test_approved_card_shows_amazon_links_with_edit_review_url(self):
        pkg = _package(ordered_on=date(2026, 2, 1))
        pkg.order_id = "123-4567890-1234567"
        pkg.save()
        review = Review.objects.create(
            package=pkg, product_title="Producto Aprobado",
            asin="B0H2N4FD38", status=Review.Status.APPROVED,
        )
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertContains(response, "Ver reseña en Amazon")
        self.assertContains(response, "https://www.amazon.es/review/create-review/edit?encoding=UTF&amp;channel=vine-portal&amp;asin=B0H2N4FD38")
        self.assertContains(response, "Ver pedido en Amazon")
        self.assertContains(response, "orderID=123-4567890-1234567")
        self.assertContains(response, "Ver producto en Amazon")
        self.assertContains(response, "https://www.amazon.es/dp/B0H2N4FD38")

    def test_published_card_shows_amazon_links_with_customer_review_url(self):
        pkg = _package(ordered_on=date(2026, 2, 1))
        pkg.order_id = "123-4567890-1234567"
        pkg.save()
        review = Review.objects.create(
            package=pkg, product_title="Producto Publicado",
            asin="B0GDXR8G2J", review_id="RC0DDVU1T6HA9",
            status=Review.Status.PUBLISHED,
        )
        response = self.client.get(reverse("review_detail", args=[review.pk]))
        self.assertContains(response, "Ver reseña en Amazon")
        self.assertContains(response, "https://www.amazon.es/gp/customer-reviews/RC0DDVU1T6HA9")
        self.assertContains(response, "Ver pedido en Amazon")
        self.assertContains(response, "orderID=123-4567890-1234567")
        self.assertContains(response, "Ver producto en Amazon")
        self.assertContains(response, "https://www.amazon.es/dp/B0GDXR8G2J")

    def test_amazon_review_url_property(self):
        # With review_id
        r1 = Review(review_id="RC0DDVU1T6HA9", asin="B0GDXR8G2J")
        self.assertEqual(r1.amazon_review_url, "https://www.amazon.es/gp/customer-reviews/RC0DDVU1T6HA9?nodl=1")

        # Without review_id, with asin
        r2 = Review(asin="B0H2N4FD38")
        self.assertEqual(r2.amazon_review_url, "https://www.amazon.es/review/create-review/edit?encoding=UTF&channel=vine-portal&asin=B0H2N4FD38&nodl=1")

        # Without review_id, asin from package
        pkg = Package(asin="B0H2N4FD38")
        r3 = Review(package=pkg)
        self.assertEqual(r3.amazon_review_url, "https://www.amazon.es/review/create-review/edit?encoding=UTF&channel=vine-portal&asin=B0H2N4FD38&nodl=1")

        # None available
        r4 = Review()
        self.assertIsNone(r4.amazon_review_url)


class ReviewEditorTests(TestCase):
    """The draft editor: the module's first write path."""

    def setUp(self):
        self.review = Review.objects.create(
            package=_package(ordered_on=timezone.localdate()),
            product_title="Funda con teclado", status=Review.Status.PENDING,
        )
        self.url = reverse("review_edit", args=[self.review.pk])

    def _post(self, **fields):
        data = {"title": "Un titular", "rating": "4", "text": "El cuerpo."}
        data.update(fields)
        return self.client.post(self.url, data)

    def test_editor_prefills_what_is_already_there(self):
        self.review.title, self.review.rating, self.review.text = "Titular", 3, "Cuerpo"
        self.review.status = Review.Status.DRAFT
        self.review.save()
        response = self.client.get(self.url)
        self.assertContains(response, 'value="Titular"')
        self.assertContains(response, "Cuerpo")
        # The chosen star comes back checked, not reset to nothing.
        self.assertInHTML(
            '<input type="radio" name="rating" id="rev-star-3" value="3" checked>',
            response.content.decode(),
        )

    def test_saving_turns_a_pending_review_into_a_draft(self):
        response = self._post(title="Funda completa", rating="5", text="Muy bien.")
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.DRAFT)
        self.assertEqual(self.review.title, "Funda completa")
        self.assertEqual(self.review.rating, 5)
        self.assertEqual(self.review.text, "Muy bien.")
        # Written by hand, so it belongs in the corpus.
        self.assertTrue(self.review.text_is_complete)
        # Lands back on the card, and tells the list behind it to refetch.
        self.assertContains(response, "Editar borrador")
        self.assertEqual(response["HX-Trigger"], "package-updated")

    def test_a_draft_can_be_rewritten_and_stays_a_draft(self):
        self._post(title="Primera versión", rating="3", text="Primer texto.")
        self._post(title="Segunda versión", rating="5", text="Segundo texto.")
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.DRAFT)
        self.assertEqual(self.review.title, "Segunda versión")
        self.assertEqual(self.review.text, "Segundo texto.")

    def test_every_field_is_required(self):
        for missing, message in [("title", "título"), ("rating", "puntuación"),
                                  ("text", "texto")]:
            with self.subTest(missing=missing):
                response = self._post(**{missing: ""})
                self.review.refresh_from_db()
                self.assertEqual(self.review.status, Review.Status.PENDING)
                self.assertContains(response, message)

    def test_a_rejected_save_gives_back_what_was_typed(self):
        # A thousand characters of writing must never be lost to a missing
        # star — the form comes back filled in, not blank.
        response = self._post(rating="", text="Un texto que costó escribir.")
        self.assertContains(response, "Un texto que costó escribir.")
        self.assertContains(response, 'value="Un titular"')

    def test_a_bogus_rating_is_refused(self):
        for bogus in ["0", "6", "cuatro", "4.5"]:
            with self.subTest(rating=bogus):
                self._post(rating=bogus)
                self.review.refresh_from_db()
                self.assertEqual(self.review.status, Review.Status.PENDING)

    def test_a_published_review_cannot_be_edited(self):
        self.review.status = Review.Status.PUBLISHED
        self.review.save()
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self._post().status_code, 404)

    def test_editor_does_not_contain_copy_buttons(self):
        response = self.client.get(self.url)
        self.assertNotContains(response, "Copiar título")
        self.assertNotContains(response, "Copiar reseña")


class ReviewApproveTests(TestCase):
    """"Ya la he publicado en Amazon" — the step no email can observe until
    Amazon's own confirmation turns up days later."""

    def setUp(self):
        self.review = Review.objects.create(
            package=_package(ordered_on=timezone.localdate()),
            product_title="Funda con teclado", status=Review.Status.DRAFT,
            title="Un titular", rating=4, text="El cuerpo.",
        )
        self.url = reverse("review_approve", args=[self.review.pk])

    def test_it_asks_before_doing_it(self):
        response = self.client.get(self.url)
        self.assertContains(response, "¿Ya la has publicado?")
        self.assertContains(response, "Cancelar")
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.DRAFT)  # GET changes nothing

    def test_confirming_approves_it_dated_today(self):
        response = self.client.post(self.url)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.APPROVED)
        self.assertEqual(self.review.approved_on, timezone.localdate())
        self.assertEqual(response["HX-Trigger"], "package-updated")
        # The text is untouched — approving says where it is, not what it says.
        self.assertEqual(self.review.text, "El cuerpo.")
        # The modal closes instead of showing the card again.
        self.assertIn(b"closeModal", response.content)
        self.assertNotIn(b"modal-card", response.content)

    def test_an_approved_review_leaves_the_backlog_for_the_written_ones(self):
        self.client.post(self.url)
        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.review.refresh_from_db()
        self.assertIn(self.review, response.context["confirmed"])
        self.assertNotIn(self.review, response.context["borradores"])
        self.assertNotIn(self.review, response.context["pendientes"])

    def test_only_a_draft_can_be_approved(self):
        for status in [Review.Status.PENDING, Review.Status.PUBLISHED,
                        Review.Status.APPROVED]:
            with self.subTest(status=status):
                self.review.status = status
                self.review.save()
                self.assertEqual(self.client.get(self.url).status_code, 404)
                self.assertEqual(self.client.post(self.url).status_code, 404)

    def test_a_draft_with_only_notes_cannot_be_approved(self):
        self.review.notes = "Notas para la sugerencia"
        self.review.title = ""
        self.review.text = ""
        self.review.status = Review.Status.PENDING
        self.review.save()
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url).status_code, 404)


class ReviewMarkPublishedTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.review = Review.objects.create(
            product_title="Producto retirado de Amazon",
            status=Review.Status.APPROVED,
            approved_on=self.today - timedelta(days=8),
        )
        self.url = reverse("review_mark_published", args=[self.review.pk])

    def test_confirmed_action_marks_only_that_review_published(self):
        another = Review.objects.create(
            product_title="Otro producto",
            status=Review.Status.APPROVED,
            approved_on=self.today - timedelta(days=8),
        )

        response = self.client.post(self.url, HTTP_HX_REQUEST="true")

        self.review.refresh_from_db()
        another.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.PUBLISHED)
        self.assertIsNone(self.review.published_on)
        self.assertEqual(another.status, Review.Status.APPROVED)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["HX-Trigger"], "package-updated")
        self.assertIn(b"closeModal", response.content)
        self.assertEqual(Review.objects.written().count(), 2)
        calendar = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertNotIn("Producto retirado de Amazon", calendar)
        self.assertIn("Otro producto", calendar)

    def test_only_approved_reviews_can_be_marked_published(self):
        self.review.status = Review.Status.PENDING
        self.review.save()
        self.assertEqual(self.client.post(self.url).status_code, 404)

    def test_it_asks_in_the_app_modal_before_doing_it(self):
        response = self.client.get(self.url)
        self.assertContains(response, "¿Marcar como publicada?")
        self.assertContains(response, "Cancelar")
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.APPROVED)  # GET changes nothing


class ReviewDeleteTests(TestCase):
    def setUp(self):
        self.non_vine_pkg = _package(ordered_on=timezone.localdate(), is_vine=False, description="Cables Tesla")
        self.non_vine_review = Review.objects.create(
            package=self.non_vine_pkg,
            product_title="Cables Tesla",
            status=Review.Status.PENDING,
        )
        self.url = reverse("review_delete", args=[self.non_vine_review.pk])

    def test_button_shown_on_pending_non_vine_modal(self):
        detail_url = reverse("review_detail", args=[self.non_vine_review.pk])
        response = self.client.get(detail_url)
        self.assertTrue(response.context["can_delete"])
        self.assertContains(response, "Eliminar reseña")
        self.assertContains(response, self.url)

    def test_button_shown_on_draft_non_vine_modal(self):
        self.non_vine_review.status = Review.Status.DRAFT
        self.non_vine_review.title = "Buen cable"
        self.non_vine_review.rating = 5
        self.non_vine_review.text = "Carga rápido"
        self.non_vine_review.save()
        detail_url = reverse("review_detail", args=[self.non_vine_review.pk])
        response = self.client.get(detail_url)
        self.assertTrue(response.context["can_delete"])
        self.assertContains(response, "Eliminar reseña")

    def test_button_not_shown_on_vine_modal(self):
        vine_pkg = _package(ordered_on=timezone.localdate(), is_vine=True, description="Vine item")
        vine_review = Review.objects.create(
            package=vine_pkg,
            product_title="Vine item",
            status=Review.Status.PENDING,
        )
        detail_url = reverse("review_detail", args=[vine_review.pk])
        response = self.client.get(detail_url)
        self.assertFalse(response.context["can_delete"])
        self.assertNotContains(response, reverse("review_delete", args=[vine_review.pk]))

    def test_button_not_shown_on_approved_or_published_non_vine_modal(self):
        for status in [Review.Status.APPROVED, Review.Status.PUBLISHED]:
            with self.subTest(status=status):
                self.non_vine_review.status = status
                self.non_vine_review.save()
                detail_url = reverse("review_detail", args=[self.non_vine_review.pk])
                response = self.client.get(detail_url)
                self.assertFalse(response.context["can_delete"])
                self.assertNotContains(response, self.url)

    def test_get_asks_before_deleting(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "¿Eliminar reseña?")
        self.assertContains(response, "Cables Tesla")
        self.assertContains(response, "Cancelar")
        self.assertContains(response, "Sí, eliminar reseña")
        # Review still exists in DB
        self.assertTrue(Review.objects.filter(pk=self.non_vine_review.pk).exists())

    def test_post_deletes_review_and_triggers_refresh(self):
        pkg_pk = self.non_vine_pkg.pk
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["HX-Trigger"], "package-updated")
        self.assertIn(b"closeModal", response.content)
        # Review is deleted from DB
        self.assertFalse(Review.objects.filter(pk=self.non_vine_review.pk).exists())
        # Package is preserved intact
        self.assertTrue(Package.objects.filter(pk=pkg_pk).exists())

    def test_vine_reviews_cannot_be_deleted(self):
        vine_pkg = _package(ordered_on=timezone.localdate(), is_vine=True)
        vine_review = Review.objects.create(
            package=vine_pkg,
            product_title="Vine item",
            status=Review.Status.PENDING,
        )
        url = reverse("review_delete", args=[vine_review.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertTrue(Review.objects.filter(pk=vine_review.pk).exists())

    def test_approved_or_published_reviews_cannot_be_deleted(self):
        for status in [Review.Status.APPROVED, Review.Status.PUBLISHED]:
            with self.subTest(status=status):
                self.non_vine_review.status = status
                self.non_vine_review.save()
                self.assertEqual(self.client.get(self.url).status_code, 404)
                self.assertEqual(self.client.post(self.url).status_code, 404)
                self.assertTrue(Review.objects.filter(pk=self.non_vine_review.pk).exists())


class StuckApprovedReviewTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()

    def test_stuck_approved_finds_reviews_over_warning_days(self):
        # Approved 8 days ago -> stuck
        stuck = Review.objects.create(
            product_title="Stuck Product",
            status=Review.Status.APPROVED,
            approved_on=self.today - timedelta(days=8),
        )
        # Approved 2 days ago -> normal, not stuck
        normal = Review.objects.create(
            product_title="Normal Product",
            status=Review.Status.APPROVED,
            approved_on=self.today - timedelta(days=2),
        )
        # Published 10 days ago -> published, not stuck
        published = Review.objects.create(
            product_title="Published Product",
            status=Review.Status.PUBLISHED,
            approved_on=self.today - timedelta(days=10),
            published_on=self.today - timedelta(days=8),
        )
        # Draft 10 days ago -> draft, not stuck
        draft = Review.objects.create(
            product_title="Draft Product",
            status=Review.Status.DRAFT,
        )

        stuck_qs = Review.objects.stuck_approved(self.today)
        self.assertIn(stuck, stuck_qs)
        self.assertNotIn(normal, stuck_qs)
        self.assertNotIn(published, stuck_qs)
        self.assertNotIn(draft, stuck_qs)

    def test_days_since_approval_calculation(self):
        review = Review.objects.create(
            product_title="Product",
            status=Review.Status.APPROVED,
            approved_on=self.today - timedelta(days=9),
        )
        self.assertEqual(review.get_days_since_approval(self.today), 9)
        self.assertEqual(review.days_since_approval, 9)


class ReviewSuggestTests(TestCase):
    """The notes-and-suggestion panel. The remote call isn't wired up yet, so
    what's under test is everything around it — which is the part that has to
    already work when it is."""

    def setUp(self):
        self.review = Review.objects.create(
            package=_package(ordered_on=timezone.localdate()),
            product_title="Funda con teclado", status=Review.Status.PENDING,
        )
        self.url = reverse("review_suggest", args=[self.review.pk])

    def _open(self, title="", text="", rating=""):
        """Arrive from the editor, the only way in — carrying whatever is
        typed there at that moment."""
        return self.client.post(self.url, {
            "action": "open", "title": title, "text": text, "rating": rating,
        })

    def test_panel_shows_notes_and_stars_but_never_asks_for_a_title(self):
        self.review.notes = "El hueco de la cámara queda grande"
        self.review.rating = 3
        self.review.save()
        response = self.client.get(self.url)
        self.assertContains(response, "El hueco de la cámara queda grande")
        self.assertInHTML(
            '<input type="radio" name="rating" id="rev-star-3" value="3" checked>',
            response.content.decode(),
        )
        # The product's name is the title input, and it's already known — so
        # there's a hidden field carrying the editor's headline, but nothing
        # to type one into.
        self.assertContains(response, "Funda con teclado")
        self.assertNotContains(response, 'for="rev-title"')

    def test_the_editor_is_reached_from_here_not_the_card(self):
        # With the tabbed modal, the card offers "Notas y sugerencia" directly.
        card = self.client.get(reverse("review_detail", args=[self.review.pk]))
        self.assertContains(card, "Notas y sugerencia")
        editor = self.client.get(reverse("review_edit", args=[self.review.pk]))
        self.assertContains(editor, "Notas y sugerencia")
        self.assertContains(editor, self.url)

    def test_unsaved_work_survives_the_detour(self):
        # The whole reason the editor's fields ride along as hidden inputs:
        # opening the panel swaps the modal, and a half-written review left
        # in the DOM would simply be gone.
        typed = "Un párrafo a medias\ncon salto de línea."
        panel = self._open(title="Titular a medias", text=typed, rating="4")
        self.assertContains(panel, "Titular a medias")
        self.assertContains(panel, "con salto de línea.")

        back = self.client.post(self.url, {
            "action": "back", "title": "Titular a medias", "text": typed,
            "rating": "4", "notes": "",
        })
        self.assertContains(back, "Guardar borrador")  # the editor, not the card
        self.assertContains(back, "Titular a medias")
        self.assertContains(back, "con salto de línea.")
        # And nothing was written on the way through.
        self.review.refresh_from_db()
        self.assertEqual(self.review.title, "")
        self.assertEqual(self.review.status, Review.Status.PENDING)

    def test_the_card_returns_to_the_editor_with_the_unsaved_work(self):
        card = self._open(title="Titular a medias", text="A medias.", rating="4").content.decode()
        button = card[card.index('class="modal-action write"'):]
        button = button[:button.index("</button>")]
        self.assertIn(f'hx-post="{self.url}"', button)
        self.assertIn("""hx-vals='{"action": "back"}'""", button)
        self.assertIn('hx-include="#rev-suggest-form"', button)

    def test_a_field_emptied_in_the_editor_does_not_get_its_stored_value_back(self):
        self.review.title, self.review.text = "Titular guardado", "Texto guardado."
        self.review.save()
        card = self._open().content.decode()
        self.assertInHTML('<input type="hidden" name="title" value="" data-unsaved>', card)
        self.assertInHTML('<textarea name="text" hidden></textarea>', card)

    def test_only_what_is_not_stored_yet_is_marked_unsaved(self):
        # Tapping outside the card closes it unless this mark is there.
        self._with_proposal()
        editor = reverse("review_edit", args=[self.review.pk])
        typed = {"title": "Titular", "text": "A medias.", "rating": "4"}
        for clean in [
            self.client.get(reverse("review_detail", args=[self.review.pk])),
            self.client.get(editor), self.client.get(self.url), self._open(),
        ]:
            self.assertNotContains(clean, "data-unsaved")
        for unsaved in [
            self.client.post(editor, typed | {"rating": ""}),
            self._open(**typed), self._open(rating="4"),
            self.client.post(self.url, {"action": "incorporate", "rating": "4"}),
        ]:
            self.assertContains(unsaved, "data-unsaved")
        self.assertNotContains(self.client.post(editor, typed), "data-unsaved")

    def test_saving_notes_keeps_them_and_considers_review_a_draft(self):
        response = self.client.post(self.url, {
            "action": "save", "notes": "Se enreda un poco con el uso",
            "rating": "4", "title": "Titular a medias", "text": "A medias.",
        })
        self.review.refresh_from_db()
        self.assertEqual(self.review.notes, "Se enreda un poco con el uso")
        self.assertEqual(self.review.rating, 4)
        # Text in the editor is still unsaved, but having notes makes it a draft.
        self.assertEqual(self.review.status, Review.Status.PENDING)
        self.assertTrue(self.review.is_draft)
        self.assertEqual(self.review.text, "")
        # With tabs, saving notes stays on the card's suggest tab.
        self.assertContains(response, "Se enreda un poco con el uso")
        self.assertContains(response, "Guardar notas")
        self.assertContains(response, "¡Guardado!")
        # Saving notes does not trigger package-updated, avoiding background list reload.
        self.assertNotIn("HX-Trigger", response.headers)

    def test_clearing_notes_reverts_review_from_being_a_draft(self):
        self.review.notes = "Unas notas previas"
        self.review.save()
        self.assertTrue(self.review.is_draft)

        response = self.client.post(self.url, {
            "action": "save", "notes": "", "rating": "",
        })
        self.review.refresh_from_db()
        self.assertEqual(self.review.notes, "")
        self.assertFalse(self.review.is_draft)
        # Clearing notes does not trigger package-updated, avoiding background list reload.
        self.assertNotIn("HX-Trigger", response.headers)

    def test_saving_notes_button_does_not_swap_modal(self):
        panel = self._open().content.decode()
        button = panel[panel.index('class="rev-save-notes"'):]
        button = button[:button.index("</button>")]
        self.assertIn('hx-swap="none"', button)
        self.assertIn('hx-disabled-elt="this"', button)
        self.assertIn('hx-on:htmx:after-request="onNotesSaved(this, event)"', button)
        self.assertIn('txt-saved', button)
        self.assertIn('¡Guardado!', button)

    def test_suggesting_needs_the_stars_first(self):
        response = self.client.post(self.url, {
            "action": "suggest", "notes": "Algo", "rating": "",
        })
        self.assertContains(response, "puntuación")

    def test_suggesting_with_no_notes_at_all_is_allowed(self):
        # The five-reviews-in-one-evening case (user, 2026-08-02): there are
        # products he has nothing to say about, and the proposal has to be
        # reachable anyway. It must get *past* the form and fail on the wiring
        # instead — anything else and the button is unusable without notes.
        response = self.client.post(self.url, {
            "action": "suggest", "notes": "", "rating": "4",
        })
        self.assertNotContains(response, "nota sobre el producto.")
        self.assertContains(response, "todavía no está disponible")

    def test_suggesting_says_it_is_not_connected_yet_and_keeps_the_notes(self):
        response = self.client.post(self.url, {
            "action": "suggest", "notes": "Muy cómoda", "rating": "5",
        })
        self.assertContains(response, "todavía no está")
        # Suggesting a draft does not trigger package-updated, avoiding background reload.
        self.assertNotIn("HX-Trigger", response.headers)
        self.review.refresh_from_db()
        self.assertEqual(self.review.notes, "Muy cómoda")  # never lost to a failed request
        self.assertEqual(self.review.status, Review.Status.PENDING)
        self.assertEqual(self.review.title, "")

    def _with_proposal(self):
        """Stand in for what the suggestion step will store once it's wired up."""
        self.review.suggestion_title = "Funda completa y versátil"
        self.review.suggestion = "El cuerpo propuesto, para reescribir."
        self.review.save()

    def test_incorporating_hands_the_proposal_to_the_editor_unsaved(self):
        self._with_proposal()
        response = self.client.post(self.url, {
            "action": "incorporate", "notes": "Mis notas", "rating": "4",
            "title": "", "text": "",
        })
        # In the editor, filled in, ready to rewrite — but nothing stored: the
        # editor's own "Guardar borrador" is still the only writer, so a
        # mistaken tap costs one Cancelar, not a review.
        self.assertContains(response, "Funda completa y versátil")
        self.assertContains(response, "El cuerpo propuesto, para reescribir.")
        self.assertContains(response, "Guardar borrador")
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.PENDING)
        self.assertEqual(self.review.title, "")
        self.assertEqual(self.review.text, "")
        # The proposal survives — comparing against it is the user's business.
        self.assertEqual(self.review.suggestion, "El cuerpo propuesto, para reescribir.")
        # Incorporating proposal into editor does not trigger package-updated.
        self.assertNotIn("HX-Trigger", response.headers)

    def test_only_the_action_that_writes_the_proposal_is_marked(self):
        # The spark and its cool gradient mark text the user didn't write.
        # "Incorporar al borrador" produces none — it copies a proposal that
        # already exists into the editor, locally — so marking it would spread
        # the mark across the feature until it meant nothing (user, 2026-08-02).
        self._with_proposal()
        panel = self._open().content.decode()
        self.assertIn("Incorporar al borrador", panel)
        incorporate = panel[panel.index('value="incorporate"'):]
        self.assertNotIn("spark", incorporate[:incorporate.index("</button>")])
        # Two sparks: one on the tab header and one on the proposal action button.
        self.assertEqual(panel.count('class="spark"'), 2)

    def test_asking_for_a_proposal_cannot_be_double_clicked(self):
        # It's the one request that takes seconds *and* costs money, so it
        # issues from the button (htmx marks the element that requests, and the
        # form would have spun for "Guardar notas" too) and disables it for the
        # round trip.
        panel = self._open().content.decode()
        button = panel[panel.index('class="modal-action suggest"'):]
        button = button[:button.index("</button>")]
        self.assertIn('hx-disabled-elt="this"', button)
        self.assertIn('hx-include="#rev-suggest-form"', button)
        self.assertIn("Redactando la propuesta", button)

    def test_the_panel_warns_before_replacing_work_already_typed(self):
        self._with_proposal()
        blank = self._open()
        self.assertNotContains(blank, "Sustituirá")
        started = self._open(title="Lo mío", text="Mi texto")
        self.assertContains(started, "Sustituirá")

    def test_panel_shows_incorporated_state_when_matching_draft(self):
        self._with_proposal()
        matching = self._open(
            title=self.review.suggestion_title,
            text=self.review.suggestion,
        )
        self.assertContains(matching, "Ya incorporada al borrador")
        self.assertContains(matching, "Ver borrador")
        self.assertNotContains(matching, 'value="incorporate"')
        self.assertNotContains(matching, "Sustituirá")

    def test_panel_is_closed_once_the_review_is_on_amazon(self):
        self.review.status = Review.Status.PUBLISHED
        self.review.save()
        self.assertEqual(self.client.get(self.url).status_code, 404)


@override_settings(SUGGEST_API_URL="https://example.invalid/v1",
                   SUGGEST_API_KEY="test-key", SUGGEST_MODEL="test-model")
class SuggestionPreflightTests(TestCase):
    """Pre-flight checks for draft suggestions — missing template or missing config."""

    def setUp(self):
        Config.objects.update_or_create(
            pk=1, defaults={"suggestion_prompt": "Redacta sobre {producto}"})
        self.review = Review.objects.create(
            package=_package(ordered_on=timezone.localdate()),
            product_title="Funda con teclado", status=Review.Status.PENDING,
            notes="Cierra bien y pesa poco", rating=4,
        )

    @override_settings(SUGGEST_API_URL="", SUGGEST_API_KEY="")
    def test_an_unconfigured_install_raises_unavailable(self):
        with self.assertRaises(SuggestionUnavailable):
            suggest_draft(self.review)

    def test_the_panel_shows_the_refusal_when_template_missing(self):
        Config.objects.filter(pk=1).update(suggestion_prompt="")
        response = self.client.post(
            reverse("review_suggest", args=[self.review.pk]),
            {"action": "suggest", "notes": "Cierra bien", "rating": "4"},
        )
        self.assertContains(response, "Falta la plantilla")
        # The notes still saved: asking for help and being told no is not a
        # reason to lose what was typed.
        self.assertEqual(Review.objects.get(pk=self.review.pk).notes, "Cierra bien")


def _answer(title="Cumple lo que promete", text="Un cuerpo de reseña."):
    """What the endpoint replies: the complete JSON object."""
    body = json.dumps({"title": title, "text": text}, ensure_ascii=False)
    return {"content": [{"type": "text", "text": body}]}


@override_settings(SUGGEST_API_URL="https://example.invalid/v1",
                   SUGGEST_API_KEY="test-key", SUGGEST_MODEL="test-model",
                   SUGGEST_API_HEADERS="x-version: 2026-01-01")
class SuggestDraftTests(TestCase):
    """The proposal itself: what gets sent, what comes back, and what happens
    when it doesn't. The endpoint is always mocked — the tests must never make
    a real request, least of all a billable one."""

    def setUp(self):
        Config.objects.update_or_create(pk=1, defaults={
            "suggestion_prompt": "Producto: {producto}\nEstrellas: {estrellas}\n"
                                 "Notas: {notas}\nEjemplos:\n{ejemplos}",
        })
        self.review = Review.objects.create(
            package=_package(ordered_on=timezone.localdate()),
            product_title="Funda con teclado", status=Review.Status.PENDING,
            notes="Cierra bien y pesa poco", rating=4,
        )

    def test_the_request_carries_the_notes_the_stars_and_the_corpus(self):
        ReferenceReview.objects.create(product_title="Cargador", rating=5,
                                        title="Rápido", text="Carga en una hora.")
        with patch("reviews.suggest._post", return_value=_answer()) as post:
            suggest_draft(self.review)
        payload = post.call_args[0][0]
        self.assertEqual(len(payload["messages"]), 1)
        self.assertEqual(payload["messages"][0]["role"], "user")
        sent = payload["messages"][0]["content"]
        self.assertIn("Funda con teclado", sent)
        self.assertIn("4/5", sent)
        self.assertIn("Cierra bien y pesa poco", sent)
        self.assertIn("[5/5] Rápido", sent)
        self.assertIn("Carga en una hora.", sent)
        # The model comes from the environment, never from the code.
        self.assertEqual(payload["model"], "test-model")


    def test_a_proposal_can_be_asked_for_with_no_notes(self):
        # The whole request still goes out; `{notas}` simply resolves to
        # nothing and the template is written to carry on from the product and
        # the stars. Nothing here may depend on the notes existing.
        self.review.notes = ""
        self.review.save()
        with patch("reviews.suggest._post", return_value=_answer()) as post:
            title, text = suggest_draft(self.review)
        sent = post.call_args[0][0]["messages"][0]["content"]
        self.assertIn("Funda con teclado", sent)
        self.assertIn("4/5", sent)
        self.assertNotIn("{notas}", sent)
        self.assertTrue(title and text)

    def test_every_reference_review_travels_every_time(self):
        # No cap and no selection (user, 2026-08-02): the table is curated by
        # hand and stays around a dozen rows, so all of it goes every time.
        for n in range(12):
            ReferenceReview.objects.create(product_title=f"Cosa {n}", rating=4,
                                            title=f"Titular {n}", text=f"Texto {n}")
        with patch("reviews.suggest._post", return_value=_answer()) as post:
            suggest_draft(self.review)
        sent = post.call_args[0][0]["messages"][0]["content"]
        for n in range(12):
            self.assertIn(f"Titular {n}", sent)

    def test_a_stray_brace_in_the_template_cannot_break_it(self):
        # The template is typed into a textarea; `str.format` would raise on
        # this and take the whole feature down until someone edited the DB.
        Config.objects.filter(pk=1).update(
            suggestion_prompt="Usa un {tono} coloquial sobre {producto}")
        with patch("reviews.suggest._post", return_value=_answer()) as post:
            suggest_draft(self.review)
        sent = post.call_args[0][0]["messages"][0]["content"]
        self.assertIn("{tono}", sent)          # untouched, not an error
        self.assertIn("Funda con teclado", sent)

    def test_the_answer_is_read_back_as_headline_and_body(self):
        with patch("reviews.suggest._post",
                    return_value=_answer("Ligera y resistente", "Llevo un mes.")):
            title, text = suggest_draft(self.review)
        self.assertEqual(title, "Ligera y resistente")
        self.assertEqual(text, "Llevo un mes.")

    def test_trailing_prose_after_the_json_is_ignored(self):
        answer = _answer()
        answer["content"][0]["text"] += "\n\nEspero que te sirva."
        with patch("reviews.suggest._post", return_value=answer):
            title, _ = suggest_draft(self.review)
        self.assertEqual(title, "Cumple lo que promete")

    def test_json_wrapped_in_markdown_code_block_is_parsed(self):
        fenced = "```json\n" + json.dumps({"title": "En bloque", "text": "Texto en bloque."}) + "\n```"
        with patch("reviews.suggest._post", return_value={"content": [{"type": "text", "text": fenced}]}):
            title, text = suggest_draft(self.review)
        self.assertEqual(title, "En bloque")
        self.assertEqual(text, "Texto en bloque.")

    def test_http_error_logs_details_and_raises_unavailable(self):
        from io import BytesIO
        import urllib.error
        from reviews.suggest import _post
        err_json = json.dumps({"error": {"message": "Invalid request"}}).encode("utf-8")
        exc = urllib.error.HTTPError("https://example.invalid", 400, "Bad Request", {}, BytesIO(err_json))
        with patch("urllib.request.urlopen", side_effect=exc):
            with self.assertLogs("reviews.suggest", level="WARNING") as cm:
                with self.assertRaises(SuggestionUnavailable) as ctx:
                    _post({})
        self.assertIn("400", str(ctx.exception))
        self.assertTrue(any("Invalid request" in msg for msg in cm.output))


    def test_an_unreadable_answer_says_so_instead_of_crashing(self):
        with patch("reviews.suggest._post", return_value={"content": []}):
            with self.assertRaises(SuggestionUnavailable) as broken:
                suggest_draft(self.review)
        self.assertIn("no se entiende", str(broken.exception))

    def test_truncated_answer_by_max_tokens_reports_length_limit(self):
        with patch("reviews.suggest._post", return_value={"content": [], "stop_reason": "max_tokens"}):
            with self.assertRaises(SuggestionUnavailable) as truncated:
                suggest_draft(self.review)
        self.assertIn("límite de longitud", str(truncated.exception))

    def test_answer_with_unescaped_newlines_in_json_is_parsed(self):
        # strict=False allows literal newlines inside string values
        raw = '{"title": "Mando bueno", "text": "Línea 1\nLínea 2"}'
        with patch("reviews.suggest._post", return_value={"content": [{"type": "text", "text": raw}]}):
            title, text = suggest_draft(self.review)
        self.assertEqual(title, "Mando bueno")
        self.assertEqual(text, "Línea 1\nLínea 2")

    def test_without_a_template_it_asks_for_one(self):
        Config.objects.filter(pk=1).update(suggestion_prompt="")
        with patch("reviews.suggest._post") as post:
            with self.assertRaises(SuggestionUnavailable) as missing:
                suggest_draft(self.review)
        self.assertIn("plantilla", str(missing.exception))
        post.assert_not_called()

    def test_the_panel_shows_the_proposal_once_it_arrives(self):
        with patch("reviews.suggest._post",
                    return_value=_answer("Ligera y resistente", "Llevo un mes.")):
            response = self.client.post(
                reverse("review_suggest", args=[self.review.pk]),
                {"action": "suggest", "notes": "Cierra bien", "rating": "4"},
            )
        self.assertContains(response, "Ligera y resistente")
        saved = Review.objects.get(pk=self.review.pk)
        self.assertEqual(saved.suggestion_title, "Ligera y resistente")
        # Still nothing written into the review itself: only "Incorporar"
        # moves a proposal across, and only the editor saves it.
        self.assertEqual(saved.title, "")
        self.assertEqual(saved.status, Review.Status.PENDING)
        # Generating a suggestion does not trigger package-updated, avoiding background list reload.
        self.assertNotIn("HX-Trigger", response.headers)


class WindowStatsTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.starts_on, self.ends_on = vine_window(self.today)

    def _stats(self):
        return _window_stats(self.starts_on, self.ends_on, self.today)

    def test_window_stats_empty_window(self):
        stats = self._stats()
        self.assertEqual(stats["orders_count"], 0)
        self.assertEqual(stats["reviews_count"], 0)
        self.assertEqual(stats["pct"], 0)
        self.assertEqual(stats["pct_class"], "neutral")
        self.assertFalse(stats["gold_achieved"])
        self.assertFalse(stats["is_risk_zone"])

    def test_window_stats_excludes_cancelled_and_returned_packages(self):
        pkg_active = _package(ordered_on=self.starts_on, is_vine=True, state=Package.State.IN_TRANSIT)
        _package(ordered_on=self.starts_on + timedelta(days=1), is_vine=True, state=Package.State.CANCELLED)
        _package(ordered_on=self.starts_on + timedelta(days=2), is_vine=True, state=Package.State.RETURNED)
        Review.objects.create(package=pkg_active, product_title="Active", status=Review.Status.PENDING)

        stats = self._stats()
        self.assertEqual(stats["orders_count"], 1)

    def test_window_stats_leave_out_reviews_without_order_day(self):
        pkg = _package(ordered_on=self.today, is_vine=True)
        Review.objects.create(package=pkg, product_title="Dated", status=Review.Status.PENDING)
        undated = _package(is_vine=True, state=Package.State.DELIVERED)
        for package in (undated, None):
            Review.objects.create(package=package, product_title="Undated",
                                  status=Review.Status.PUBLISHED, published_on=self.today)

        stats = self._stats()
        self.assertEqual((stats["orders_count"], stats["reviews_count"]), (1, 0))

    def test_window_stats_percentages_and_colors(self):
        # 10 recent orders, 2 reviews => 20% (<30% -> danger)
        for i in range(10):
            pkg = _package(ordered_on=self.today - timedelta(days=i), is_vine=True)
            if i < 2:
                Review.objects.create(package=pkg, product_title=f"Prod {i}", status=Review.Status.PUBLISHED)
            else:
                Review.objects.create(package=pkg, product_title=f"Prod {i}", status=Review.Status.PENDING)

        stats = self._stats()
        self.assertEqual(stats["orders_count"], 10)
        self.assertEqual(stats["reviews_count"], 2)
        self.assertEqual(stats["pct"], 20)
        self.assertEqual(stats["pct_class"], "danger")
        self.assertTrue(stats["is_risk_zone"])
        self.assertEqual(stats["needed_for_80"], 6)  # 8 - 2 = 6
        self.assertEqual(stats["needed_for_90"], 7)  # 9 - 2 = 7

    def test_window_stats_warning_color(self):
        # 10 orders, 7 reviews => 70%: above the old 60% floor, under the
        # 80% one Amazon applies from 6 Jan 2027 (-> warning)
        for i in range(10):
            pkg = _package(ordered_on=self.today - timedelta(days=i), is_vine=True)
            status = Review.Status.PUBLISHED if i < 7 else Review.Status.PENDING
            Review.objects.create(package=pkg, product_title=f"Prod {i}", status=status)

        stats = self._stats()
        self.assertEqual(stats["pct"], 70)
        self.assertEqual(stats["pct_class"], "warning")
        self.assertTrue(stats["is_risk_zone"])
        self.assertEqual(stats["needed_for_80"], 1)

    def test_window_stats_success_color_and_gold(self):
        # 100 orders, 90 reviews => 90% (>=90% -> success, >=80 revs -> gold_achieved)
        for i in range(100):
            pkg = _package(ordered_on=self.starts_on + timedelta(days=1), is_vine=True)
            status = Review.Status.PUBLISHED if i < 90 else Review.Status.PENDING
            Review.objects.create(package=pkg, product_title=f"Prod {i}", status=status)

        stats = self._stats()
        self.assertEqual(stats["pct"], 90)
        self.assertEqual(stats["pct_class"], "success")
        self.assertTrue(stats["gold_achieved"])
        self.assertFalse(stats["is_risk_zone"])
        self.assertEqual(stats["needed_for_90"], 0)

    def test_window_stats_ignores_non_vine_packages(self):
        # 2 vine packages (1 reviewed), 5 non-vine packages (all reviewed)
        for i in range(2):
            pkg = _package(ordered_on=self.starts_on + timedelta(days=i), is_vine=True)
            status = Review.Status.PUBLISHED if i == 0 else Review.Status.PENDING
            Review.objects.create(package=pkg, product_title=f"Vine {i}", status=status)
        for i in range(5):
            pkg = _package(ordered_on=self.starts_on + timedelta(days=i), is_vine=False)
            Review.objects.create(package=pkg, product_title=f"Non-vine {i}", status=Review.Status.PUBLISHED)

        stats = self._stats()
        self.assertEqual(stats["orders_count"], 2)
        self.assertEqual(stats["reviews_count"], 1)
        self.assertEqual(stats["pct"], 50)

    def test_reviews_view_renders_stats_banner(self):
        pkg = _package(ordered_on=self.starts_on + timedelta(days=1), is_vine=True)
        Review.objects.create(package=pkg, product_title="Vine item", status=Review.Status.PUBLISHED)
        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertIn("stats", response.context)
        self.assertContains(response, 'class="rev-stats"')
        self.assertContains(response, "artículos Vine")
        self.assertContains(response, "Nivel Oro")
        self.assertContains(response, "90 días")
        self.assertContains(response, "Ritmo de pedidos")

    def test_window_stats_pace_metrics_calculation(self):
        # 10 orders placed recently in this cycle (all within last 10 days)
        for i in range(10):
            pkg = _package(ordered_on=self.today - timedelta(days=i), is_vine=True)
            status = Review.Status.PUBLISHED if i < 2 else Review.Status.PENDING
            Review.objects.create(package=pkg, product_title=f"Prod {i}", status=status)

        stats = self._stats()
        self.assertGreater(stats["orders_per_day"], 0)
        self.assertGreater(stats["orders_per_week"], 0)
        self.assertGreater(stats["target_reviews_per_day"], 0)
        self.assertEqual(stats["target_reviews_per_week"], stats["target_reviews_per_day"] * 7)
        self.assertEqual(stats["horizon_days"], 14)

    def test_orders_leaving_the_window_before_the_goal_day_do_not_raise_it(self):
        # Ten unreviewed orders that drop out in a day sink today's share,
        # but the two-week goal is measured on the window Amazon will look
        # at then, without them — and with no recent pace, nothing is owed.
        # (Being months old, they're no risk to the 80% floor either.)
        for i in range(10):
            _review_ordered(self.starts_on)

        stats = self._stats()
        self.assertEqual(stats["pct"], 0)
        self.assertFalse(stats["is_risk_zone"])
        self.assertEqual(stats["target_reviews_per_day"], 0)

        # The same ten placed recently are owed within the two weeks:
        # 90% of 10 orders, plus the pace they set.
        Package.objects.update(ordered_on=self.today - timedelta(days=1))
        self.assertGreater(self._stats()["target_reviews_per_day"], 0)

    def test_the_floor_is_measured_on_the_last_90_days(self):
        # Old unreviewed orders drag the 180-day share down, but Amazon's 80%
        # floor looks at recent orders only, and those are all reviewed.
        for i in range(10):
            _review_ordered(self.today - timedelta(days=120))
        for i in range(5):
            _review_ordered(self.today - timedelta(days=i), status=Review.Status.PUBLISHED)

        stats = self._stats()
        self.assertEqual(stats["pct"], 33)
        self.assertEqual((stats["recent_orders"], stats["recent_reviews"]), (5, 5))
        self.assertEqual(stats["recent_pct"], 100)
        self.assertEqual(stats["recent_pct_class"], "success")
        self.assertFalse(stats["is_risk_zone"])
        self.assertEqual(stats["needed_for_80"], 0)

    def test_allowed_orders_keep_the_floor(self):
        # 10 recent orders, all reviewed: 10/12 is still 83%, 10/13 would be 77%.
        for i in range(10):
            _review_ordered(self.today - timedelta(days=i), status=Review.Status.PUBLISHED)
        self.assertEqual(self._stats()["allowed_orders"], 2)

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertContains(response, "puedes pedir 2")

    def test_under_the_floor_it_says_how_many_reviews_are_missing(self):
        for i in range(10):
            _review_ordered(self.today - timedelta(days=i),
                            status=Review.Status.PUBLISHED if i < 6 else Review.Status.PENDING)
        stats = self._stats()
        self.assertTrue(stats["is_risk_zone"])
        self.assertEqual(stats["recent_pct_class"], "danger")
        self.assertEqual(stats["needed_for_80"], 2)
        self.assertEqual(stats["allowed_orders"], 0)

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertContains(response, "faltan 2 reseñas")
        self.assertContains(response, "en los últimos 90 días")

    def test_the_daily_goal_covers_the_floor_when_it_asks_more(self):
        # 100 old reviewed orders keep the 180-day share at 91%, while the
        # 10 recent ones, unreviewed, leave the floor at 0%. Two weeks out,
        # 90% of 180 days asks 1 a day; 80% of 90 days asks 2: 80% of the
        # 10 orders plus 9 more at the recent pace is 16, over 14 days.
        for i in range(100):
            _review_ordered(self.today - timedelta(days=120), status=Review.Status.PUBLISHED,
                            published_on=self.today - timedelta(days=110))
        for i in range(10):
            _review_ordered(self.today - timedelta(days=i))

        stats = self._stats()
        self.assertEqual(stats["pct"], 91)
        self.assertEqual(stats["needed_for_90"], 0)
        self.assertTrue(stats["is_risk_zone"])
        self.assertEqual(stats["target_reviews_per_day"], 2)

    def test_gamification_scale_steps(self):
        # Target = 4 (half = 2.0)
        self.assertEqual(_gamification_status(0, 4), ("😴", "status-asleep", "Hay que espabilar"))
        self.assertEqual(_gamification_status(1, 4), ("😴", "status-asleep", "Hay que espabilar"))
        self.assertEqual(_gamification_status(2, 4), ("✍️", "status-progress", "¡En progreso!"))
        self.assertEqual(_gamification_status(3, 4), ("✍️", "status-progress", "¡En progreso!"))
        self.assertEqual(_gamification_status(4, 4), ("¡Par!", "status-par", "¡Objetivo diario cumplido!"))
        self.assertEqual(_gamification_status(5, 4), ("🐦 ¡Birdie!", "status-birdie", "¡1 por encima del objetivo!"))
        self.assertEqual(_gamification_status(6, 4), ("🦅 ¡Eagle!", "status-eagle", "¡2 por encima del objetivo!"))
        self.assertEqual(_gamification_status(7, 4), ("🪶 ¡Albatros!", "status-albatross", "¡3 por encima del objetivo!"))
        self.assertEqual(_gamification_status(8, 4), ("🔥 ¡On fire!", "status-fire", "¡En racha!"))
        self.assertEqual(_gamification_status(15, 4), ("🔥 ¡On fire!", "status-fire", "¡En racha!"))

    def test_gamification_scale_with_target_one(self):
        # Target = 1 (maintenance or single review goal, half = 0.5)
        self.assertEqual(_gamification_status(0, 1), ("😴", "status-asleep", "Hay que espabilar"))
        self.assertEqual(_gamification_status(1, 1), ("¡Par!", "status-par", "¡Objetivo diario cumplido!"))
        self.assertEqual(_gamification_status(2, 1), ("🐦 ¡Birdie!", "status-birdie", "¡1 por encima del objetivo!"))
        self.assertEqual(_gamification_status(3, 1), ("🦅 ¡Eagle!", "status-eagle", "¡2 por encima del objetivo!"))
        self.assertEqual(_gamification_status(4, 1), ("🪶 ¡Albatros!", "status-albatross", "¡3 por encima del objetivo!"))
        self.assertEqual(_gamification_status(5, 1), ("🔥 ¡On fire!", "status-fire", "¡En racha!"))

    def test_window_stats_today_target_immutable_during_day(self):
        # Create orders such that a target > 0 is needed
        for i in range(12):
            pkg = _package(ordered_on=self.today - timedelta(days=i), is_vine=True)
            Review.objects.create(package=pkg, product_title=f"Prod {i}", status=Review.Status.PENDING)

        stats_before = self._stats()
        initial_target = stats_before["target_reviews_per_day"]
        self.assertGreater(initial_target, 0)
        self.assertEqual(stats_before["today_reviews"], 0)
        self.assertEqual(stats_before["today_target"], initial_target)
        self.assertEqual(stats_before["today_status"], "😴")

        # Now simulate approving a review TODAY
        pending = Review.objects.filter(status=Review.Status.PENDING).first()
        pending.status = Review.Status.APPROVED
        pending.approved_on = self.today
        pending.save(update_fields=["status", "approved_on"])

        stats_after = self._stats()
        self.assertEqual(stats_after["today_reviews"], 1)
        # Daily target must remain identical to start of day (immutable)
        self.assertEqual(stats_after["target_reviews_per_day"], initial_target)
        self.assertEqual(stats_after["today_target"], initial_target)

    def test_window_stats_maintenance_defaults_to_target_one(self):
        # No pending orders, already reached high percentage
        pkg = _package(ordered_on=self.today - timedelta(days=1), is_vine=True)
        Review.objects.create(package=pkg, product_title="Prod 1", status=Review.Status.PUBLISHED, approved_on=self.today - timedelta(days=1))

        stats = self._stats()
        # Even if target_reviews_per_day is 0 (or maintenance), today_target is at least 1
        self.assertEqual(stats["today_reviews"], 0)
        self.assertEqual(stats["today_target"], max(1, stats["target_reviews_per_day"]))
        self.assertEqual(stats["today_status"], "😴")

    def test_reviews_view_renders_today_gamification_in_strip(self):
        pkg = _package(ordered_on=self.today - timedelta(days=2), is_vine=True)
        Review.objects.create(package=pkg, product_title="Item", status=Review.Status.PENDING)

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<strong>Hoy:</strong>")
        self.assertContains(response, "⛳")
        self.assertContains(response, "😴")


class UrgentUncappedTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.starts_on, _ = vine_window(self.today)

    def _create_overdue_review(self, days_ago, title="Overdue Item", is_vine=True, status=Review.Status.PENDING):
        pkg = _package(
            ordered_on=self.starts_on + timedelta(days=1),
            picked_up_on=self.today - timedelta(days=days_ago + 14),
            is_vine=is_vine,
            description=title,
        )
        return Review.objects.create(
            package=pkg,
            product_title=title,
            status=status,
            due_on=self.today - timedelta(days=days_ago),
        )

    def test_vencidas_and_badge_are_uncapped(self):
        # 5 overdue reviews created: all 5 must appear in vencidas and count in badge
        items = [self._create_overdue_review(days_ago=5 - i, title=f"Item {i}") for i in range(5)]

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)

        vencidas = list(response.context["vencidas"])
        self.assertEqual(len(vencidas), 5)
        self.assertEqual(vencidas, items)
        self.assertEqual(response.context["vencidas_count"], 5)
        self.assertEqual(Review.objects.vencidas(self.today).count(), 5)

    def test_urgent_reviews_lead_with_the_newest_order(self):
        older = _review_ordered(self.today - timedelta(days=120), due_on=self.today - timedelta(days=100))
        newer = _review_ordered(self.today - timedelta(days=30), due_on=self.today - timedelta(days=5))

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(list(response.context["vencidas"]), [newer, older])

    def test_approving_review_directly_decrements_vencidas_count(self):
        items = [self._create_overdue_review(days_ago=5 - i, title=f"Item {i}") for i in range(5)]
        self.assertEqual(Review.objects.vencidas(self.today).count(), 5)

        # Approve 1 item
        items[0].status = Review.Status.APPROVED
        items[0].approved_on = self.today
        items[0].save(update_fields=["status", "approved_on"])

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.context["vencidas_count"], 4)
        self.assertEqual(len(response.context["vencidas"]), 4)

    def test_overdue_draft_sits_in_borradores_and_counts_in_badge(self):
        draft = self._create_overdue_review(days_ago=5, title="Draft Item", status=Review.Status.DRAFT)
        pending = [self._create_overdue_review(days_ago=4 - i, title=f"Pending {i}") for i in range(3)]

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)

        # Draft sits in borradores, not vencidas
        self.assertEqual(list(response.context["borradores"]), [draft])
        self.assertEqual(list(response.context["vencidas"]), pending)
        # Total badge reflects all 4 overdue items (1 draft + 3 pending)
        self.assertEqual(response.context["vencidas_count"], 4)

    @override_settings(STORAGES={
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })  # the full page renders the topbar's {% static %} logo; no manifest in tests
    def test_section_fragments_refresh_the_nav_badge_out_of_band(self):
        # The bars sit outside #app-view and are never re-fetched, so both
        # sections' fragments must re-send the "Reseñas" link of each bar out
        # of band, carrying the current count — including none at all — and
        # aimed at the ids the bars really carry.
        review = self._create_overdue_review(days_ago=3)

        def oob_links(url):
            html = self.client.get(url, HTTP_HX_REQUEST="true").content.decode()
            return html[html.index("<template>"):html.index("</template>")]

        # htmx's settle step leaves the server-rendered class on the swapped
        # links, so each section must render its own highlight.
        for url, css in ((reverse("home"), 'class="nav-link"'),
                         (reverse("reviews_list"), 'class="nav-link active"')):
            links = oob_links(url)
            self.assertEqual(links.count('hx-swap-oob="true"'), 2)
            self.assertEqual(links.count(css), 2)
            self.assertIn('id="nav-reviews-top"', links)
            self.assertIn('id="nav-reviews-bottom"', links)
            self.assertEqual(links.count('<span class="badge">1</span>'), 2)
            self.assertEqual(links.count('aria-label="Reseñas, 1 vencidas"'), 2)

        html = self.client.get(reverse("reviews_list")).content.decode()
        bars = html[:html.index("<template>")] + html[html.index("</template>"):]
        self.assertIn('id="nav-reviews-top"', bars)
        self.assertIn('id="nav-reviews-bottom"', bars)

        review.status = Review.Status.APPROVED
        review.approved_on = self.today
        review.save(update_fields=["status", "approved_on"])
        links = oob_links(reverse("reviews_list"))
        self.assertEqual(links.count('hx-swap-oob="true"'), 2)
        self.assertNotIn('class="badge"', links)


class ReviewsSearchTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.window_start, _ = vine_window(self.today)
        self.earlier = self.window_start - timedelta(days=30)  # in no current list

    def test_search_input_and_no_results_container_are_rendered(self):
        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="rev-search-input"')
        self.assertContains(response, 'placeholder="Buscar por producto..."')
        self.assertContains(response, 'id="rev-search-clear"')
        self.assertContains(response, 'id="rev-no-results"')

    def test_search_data_attributes_rendered_for_current_and_other_windows(self):
        # Current window item
        pkg_curr = _package(ordered_on=self.window_start + timedelta(days=2),
                            picked_up_on=self.window_start + timedelta(days=3),
                            description="Auriculares Bluetooth Pro")
        Review.objects.create(
            package=pkg_curr,
            product_title="Auriculares Bluetooth Pro",
            status=Review.Status.PENDING,
            due_on=self.today + timedelta(days=5),
        )

        # Earlier window written item
        pkg_past = _package(ordered_on=self.earlier,
                            picked_up_on=self.earlier + timedelta(days=1),
                            description="Cámara de vigilancia exterior")
        past_rev = Review.objects.create(
            package=pkg_past,
            product_title="Cámara de vigilancia exterior",
            status=Review.Status.PUBLISHED,
            published_on=self.earlier + timedelta(days=15),
        )

        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)

        # Current cycle review in context and rendered without data-other-cycle
        self.assertEqual(len(response.context["pendientes"]), 1)
        self.assertContains(response, 'data-product-title="Auriculares Bluetooth Pro"')

        # Earlier window review present in other_confirmed for client search with data-other-cycle="true"
        self.assertIn(past_rev, response.context["other_confirmed"])
        self.assertContains(response, 'data-product-title="Cámara de vigilancia exterior"')
        self.assertContains(response, 'data-other-cycle="true"')


class VineRulesTests(TestCase):
    def test_the_stats_card_links_to_it(self):
        response = self.client.get(reverse("reviews_list"), HTTP_HX_REQUEST="true")
        self.assertContains(response, f'hx-get="{reverse("vine_rules")}"')

    def test_it_explains_both_bars_with_the_numbers_harvest_uses(self):
        response = self.client.get(reverse("vine_rules"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cómo funciona Vine")
        self.assertContains(response, "casilla «90 días», sobre los pedidos de los últimos 90 días")
        self.assertContains(response, "el 90 % reseñado en los últimos 180 días")
        self.assertContains(response, "vencida 14 días después")


class ReviewModelPropertyTests(TestCase):
    def test_is_draft_property(self):
        # DRAFT status is always draft
        r_draft = Review(status=Review.Status.DRAFT)
        self.assertTrue(r_draft.is_draft)

        # PENDING with non-empty notes is draft
        r_pending_notes = Review(status=Review.Status.PENDING, notes="Apuntes")
        self.assertTrue(r_pending_notes.is_draft)

        # PENDING with empty/whitespace notes is not draft
        r_pending_empty = Review(status=Review.Status.PENDING, notes="")
        self.assertFalse(r_pending_empty.is_draft)
        r_pending_whitespace = Review(status=Review.Status.PENDING, notes="   \n ")
        self.assertFalse(r_pending_whitespace.is_draft)

        # APPROVED or PUBLISHED reviews are never drafts, even with notes
        r_approved = Review(status=Review.Status.APPROVED, notes="Apuntes")
        self.assertFalse(r_approved.is_draft)
        r_published = Review(status=Review.Status.PUBLISHED, notes="Apuntes")
        self.assertFalse(r_published.is_draft)


class ConfirmedSameDayOrderTests(TestCase):
    def test_same_day_reviews_sort_by_approval_time(self):
        from reviews.views import _confirmed_on
        day = timezone.localdate()
        now = timezone.now()
        early = Review.objects.create(approved_on=day, approved_at=now - timedelta(hours=3))
        late = Review.objects.create(approved_on=day, approved_at=now - timedelta(hours=1))
        ordered = sorted([early, late], key=_confirmed_on, reverse=True)
        self.assertEqual(ordered, [late, early])
