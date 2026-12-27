"""Packages whose "Pedido" email never arrived: the "Enviado" dates the order."""

from dataclasses import replace
from datetime import date, timedelta
from importlib import import_module

from django.apps import apps
from django.test import TestCase

from reviews.models import Review

from .ingest import _apply, _missing_order_day
from .models import Package, PickupPoint
from .parser import EmailKind, parse_email
from .tests import fixture

ORDERED, SHIPPED = date(2026, 7, 1), date(2026, 7, 5)


class MissingOrderDayTests(TestCase):
    def setUp(self):
        self.point = PickupPoint.objects.create(name="Casa", kind=PickupPoint.Kind.HOME)

    def _shipped_email(self):
        return parse_email(fixture("020-enviado-kalvica-11-pares-pendientes.eml"))

    def test_shipped_alone_dates_the_order_until_the_real_one_arrives(self):
        parsed = self._shipped_email()
        # With and without an item list: they go through different branches.
        for items in (parsed.items, []):
            with self.subTest(items=len(items)):
                Package.objects.all().delete()
                shipped = replace(parsed, items=items)
                pkg, _ = _apply(shipped)
                self.assertEqual(pkg.ordered_on, parsed.sent_at.date())

                earlier = parsed.sent_at - timedelta(days=2)
                _apply(replace(shipped, kind=EmailKind.ORDERED, sent_at=earlier))
                pkg = Package.objects.get()
                self.assertEqual(pkg.ordered_on, earlier.date())

    def test_shipped_keeps_the_known_order_day(self):
        parsed = self._shipped_email()
        Package.objects.create(pickup_point=self.point, order_id=parsed.order_id,
                               ordered_on=ORDERED)
        _apply(parsed)
        pkg = Package.objects.get()
        self.assertIsNotNone(pkg.shipped_on)
        self.assertEqual(pkg.ordered_on, ORDERED)

    def test_another_box_of_the_same_order_knows_the_day(self):
        Package.objects.create(pickup_point=self.point, order_id="A", ordered_on=ORDERED)
        # No order id: must not borrow the day of another id-less package.
        Package.objects.create(pickup_point=self.point, order_id="", ordered_on=ORDERED)
        for order_id, expected in (("A", ORDERED), ("B", SHIPPED), ("", SHIPPED)):
            with self.subTest(order_id=order_id):
                box = Package(pickup_point=self.point, order_id=order_id)
                self.assertEqual(_missing_order_day(box, SHIPPED), expected)

    def test_migration_only_dates_open_reviews_without_order_day(self):
        cases = [
            ("pending", SHIPPED, None, SHIPPED),
            ("draft", SHIPPED, None, SHIPPED),
            ("pending", SHIPPED, ORDERED, ORDERED),
            ("published", SHIPPED, None, None),
            ("pending", None, None, None),
        ]
        packages = []
        for status, shipped_on, ordered_on, _ in cases:
            pkg = Package.objects.create(pickup_point=self.point, shipped_on=shipped_on,
                                         ordered_on=ordered_on)
            Review.objects.create(package=pkg, product_title="X", status=status)
            packages.append(pkg)
        import_module(
            "packages.migrations.0025_backfill_missing_ordered_on"
        ).backfill_ordered_on(apps, None)
        for pkg, case in zip(packages, cases):
            with self.subTest(case=case):
                pkg.refresh_from_db()
                self.assertEqual(pkg.ordered_on, case[3])
