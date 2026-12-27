"""Date the packages whose "Pedido" email never arrived.

Without `ordered_on` the reviews page hides their pending review. The shipping
day stands in for it, the same rule ingestion now applies to new packages.
"""

from django.db import migrations
from django.db.models import F


def backfill_ordered_on(apps, schema_editor):
    Package = apps.get_model("packages", "Package")
    ids = list(Package.objects.filter(
        ordered_on__isnull=True, shipped_on__isnull=False,
        review__status__in=["pending", "draft"],
    ).values_list("pk", flat=True))
    Package.objects.filter(pk__in=ids).update(ordered_on=F("shipped_on"))


class Migration(migrations.Migration):

    dependencies = [
        ("packages", "0024_rawemail_dismissed"),
        ("reviews", "0011_review_approved_at"),
    ]

    operations = [
        migrations.RunPython(backfill_ordered_on, migrations.RunPython.noop),
    ]
