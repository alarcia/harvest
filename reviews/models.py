from datetime import timedelta

from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Coalesce, Lower, TruncDate
from django.utils import timezone

from packages.models import Package

REVIEW_GRACE_DAYS = 14
# Safe margin before alerting about an approved review waiting for publication
REVIEW_UNPUBLISHED_WARNING_DAYS = 7


# Amazon Vine's evaluation period since 6 Jan 2027: always the last 180
# days, reassessed every day, instead of the fixed six-month cycles before.
VINE_WINDOW_DAYS = 180

# In the order they're handed out, so that the first few are far apart.
REVIEW_TAG_COLORS = (
    "#1570EF",
    "#DC6803",
    "#039855",
    "#C11574",
    "#7A5AF8",
    "#0E7490",
    "#D92D20",
    "#667085",
)


def next_review_tag_color():
    """The palette's least used color: tags only share one when it runs out."""
    used = list(ReviewTag.objects.values_list("color", flat=True))
    return min(REVIEW_TAG_COLORS, key=used.count)


def vine_window(until):
    """The evaluation window that ends on `until`: (first day, last day), both
    included."""
    return until - timedelta(days=VINE_WINDOW_DAYS - 1), until


def _window_date():
    """The date a review is filed under when browsing by window.

    Normally the package's `ordered_on`: Amazon counts a review against the
    orders placed in the window, so the order date is what binds a review to
    it. Written reviews with no package at all fall back to when they were
    written — the pre-Harvest historical import, and the rows the "Gracias
    por tu reseña" email creates on its own, carry no order date, and
    shelving those by the only date we do have beats making the whole corpus
    unreachable from every window. Pending reviews get no such fallback (see
    `reviews_list`): there the window drives nagging, and a guess would nag in
    the wrong period.
    """
    return Coalesce(
        "package__ordered_on", "published_on", "approved_on", TruncDate("created_at"),
    )


class VineCycle(models.Model):
    """One of Amazon Vine's fixed evaluation periods (~6 months, e.g. 26 Jul
    → 24 Jan), as they ran until 6 Jan 2027, when Amazon replaced them with a
    rolling window (`VINE_WINDOW_DAYS`).

    Nothing reads this table any more: it stays, with its admin, only because
    dropping it takes a migration.
    """

    starts_on = models.DateField(unique=True)
    ends_on = models.DateField()

    class Meta:
        ordering = ["-starts_on"]

    def __str__(self):
        return f"{self.starts_on} – {self.ends_on}"


class ReviewQuerySet(models.QuerySet):
    def vine(self, include_non_vine=False):
        """Vine items plus package-less rows (historical imports, always
        Vine in practice) by default; the reviews page's "No vine" toggle
        opts into everything."""
        if include_non_vine:
            return self
        return self.filter(Q(package__isnull=True) | Q(package__is_vine=True))

    def non_vine(self):
        """Only non-Vine items (voluntary personal purchases)."""
        return self.filter(package__is_vine=False)

    def received(self):
        """Only reviews of products the user actually has in his hands.

        A review is owed for something he can try out: while the package is
        still on its way — or still sitting on a counter waiting for the trip —
        there is nothing to say about it, and its `due_on` (pickup + 30 days)
        doesn't even exist yet, so the row would sit in the backlog dateless
        and impossible to close.

        Review rows are created when an Amazon order enters the database, but
        older rows may have been created before that rule existed, and some
        packages may have regressed out of `picked_up` when a late
        "Entregado" was forwarded after a bulk pickup sweep. Filtering by the
        current package state belongs here rather than in a cleanup: the same
        row reappears, dated, as soon as the package is received.

        A package-less row never matches, which is right: those are the
        historical import and the ones the "Gracias por tu reseña" email
        creates on its own — written reviews, and `written()` is what the
        history is built from."""
        return self.filter(package__state__in=[Package.State.PICKED_UP,
                                                Package.State.DELIVERED])

    def written(self):
        """The ones that are *on Amazon* — the "Reseñas escritas" history.
        A `draft` has text too, but it's still a chore: it belongs with the
        backlog at the top of the page, not with the history at the bottom."""
        return self.filter(status__in=[Review.Status.APPROVED, Review.Status.PUBLISHED])

    def in_window(self, starts_on, ends_on):
        """Filed inside the given period, by `_window_date`, which it leaves
        annotated as `window_date`."""
        return self.annotate(window_date=_window_date()).filter(
            window_date__gte=starts_on, window_date__lte=ends_on,
        )

    def listed(self):
        """Every review some page of the reviews list shows — the open ones
        in hand with an order date, and the written ones — annotated with the
        `window_date` that places it. Paging asks it where there is something
        to show, so it must mirror the lists `reviews_list` renders."""
        listed_open = self.filter(status__in=Review.EDITABLE,
                                  package__ordered_on__isnull=False).received()
        return (listed_open | self.written()).annotate(window_date=_window_date())

    def vencidas(self, today=None):
        """Vine items pending or in draft, in hand, overdue, and ordered inside
        the current evaluation window — the only ones that nag: an order that
        has left the window no longer counts for Amazon.
        Non-Vine packages do not count because reviews are voluntary.

        `received()` is redundant in practice (a `due_on` is only ever set on
        receipt) and kept anyway: one hand-typed `due_on` in the admin is all
        it would take.

        Both `pending` and `draft` count: until a review is actually submitted
        and approved, it remains an overdue obligation for the current Vine
        evaluation window."""
        today = today or timezone.localdate()
        starts_on, ends_on = vine_window(today)
        return self.vine(include_non_vine=False).received().filter(
            status__in=Review.EDITABLE, due_on__isnull=False, due_on__lte=today,
            package__ordered_on__gte=starts_on, package__ordered_on__lte=ends_on,
        )

    def stuck_approved(self, today=None, days=REVIEW_UNPUBLISHED_WARNING_DAYS):
        """Reviews marked as approved by the user that have been waiting for
        publication for more than `days` days without the confirmation email
        arriving."""
        today = today or timezone.localdate()
        cutoff = today - timedelta(days=days)
        return self.filter(
            status=Review.Status.APPROVED,
        ).annotate(
            effective_approved_on=Coalesce("approved_on", TruncDate("created_at")),
        ).filter(
            effective_approved_on__lte=cutoff,
        )


class ReviewTag(models.Model):
    name = models.CharField(max_length=40, verbose_name="nombre")
    color = models.CharField(
        max_length=7,
        default=next_review_tag_color,
        validators=[RegexValidator(
            r"\A#[0-9A-Fa-f]{6}\Z",
            "Usa un color hexadecimal, por ejemplo #336699.",
        )],
        verbose_name="color",
    )

    class Meta:
        ordering = [Lower("name")]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="reviews_reviewtag_name_ci_unique",
            ),
        ]
        verbose_name = "etiqueta de reseña"
        verbose_name_plural = "etiquetas de reseña"

    def __str__(self):
        return self.name


class Review(models.Model):
    """One product review, from pending chore to published text.

    The approved text is the point: it joins the corpus of the user's past
    reviews, which seeds future draft suggestions. Historical reviews
    (pre-Harvest) will be imported with no package row, so `package` is
    nullable and the product identity (title, ASIN) is denormalized here —
    the corpus must also survive a package ever being deleted.

    There is no "overdue" status: urgency is derived — a `pending` review
    whose `due_on` has passed and whose package was ordered inside the
    current evaluation window is *vencida* (feeds the red badge).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pendiente"
        # Written in Harvest's own editor but not yet on Amazon: the whole
        # trio (title/rating/text) is filled in and re-editable. Not part of
        # `written()` — "Reseñas escritas" is what's actually been posted —
        # and not part of the corpus either, for the same reason.
        DRAFT = "draft", "Borrador"
        # The user has pasted it into Amazon and said so ("Ya la he
        # publicado"). Terminal as far as Harvest is concerned; the
        # confirmation email only upgrades it to PUBLISHED days later.
        APPROVED = "approved", "Aprobada"
        # Confirmed live by the "tu reseña está en directo" email.
        PUBLISHED = "published", "Publicada"

    # The statuses still being worked on: the editor and the suggestion panel
    # open these and nothing else. Everything past DRAFT is already on
    # Amazon — its text is a record of what was posted, not a working copy —
    # so it stays read-only here (the admin remains the safety net, as
    # always).
    EDITABLE = (Status.PENDING, Status.DRAFT)

    package = models.OneToOneField(
        "packages.Package", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="review",
    )
    tags = models.ManyToManyField(
        ReviewTag, blank=True, related_name="reviews", verbose_name="etiquetas",
    )
    product_title = models.CharField(max_length=255)
    # The matching key for the REVIEW_PUBLISHED email, which carries no order
    # number — only ASIN and review id.
    asin = models.CharField(max_length=16, blank=True, db_index=True)

    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )

    # The user's own impressions of the product, jotted down while using it:
    # the raw material a suggestion is built from, and the only field of the
    # working area he writes himself. Kept apart from `text` on purpose
    # (user, 2026-08-01) — notes are for him, `text` is for Amazon.
    notes = models.TextField(blank=True)

    # The current suggested draft, headline and body, overwritten each time a
    # new one is requested — never merged into the trio below on its own: the
    # user incorporates it explicitly, and rewrites it from there. Named
    # `suggestion`, not `draft`, because `Status.DRAFT` means something else
    # entirely (his own finished text, waiting to be posted) and the two side
    # by side read as the same thing.
    suggestion_title = models.CharField(max_length=255, blank=True)
    suggestion = models.TextField(blank=True)

    # The review as written by the user — headline, stars, body. Filled by
    # the editor while still a `draft`, then unchanged through
    # approved/published: what he saved is what he pastes into Amazon. This
    # trio is what the corpus is made of (from `approved` on; a draft is not
    # in it yet, it may still be rewritten).
    title = models.CharField(max_length=255, blank=True)
    rating = models.PositiveSmallIntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )
    text = models.TextField(blank=True)
    # False when `text` is the truncated excerpt the REVIEW_PUBLISHED email
    # carries for a review closed without ever going through the Harvest
    # editor — shown so the user isn't staring at a blank card, but excluded
    # from the corpus that seeds future draft suggestions (a cut-off
    # sentence would otherwise leak into a generated draft). True for
    # anything approved in Harvest or brought in by the historical import.
    text_is_complete = models.BooleanField(default=True)

    # Amazon's "R…" review id, read from the live-confirmation email.
    review_id = models.CharField(max_length=20, blank=True)

    # The hard-reminder day: pickup + 14 days by default, editable per review.
    due_on = models.DateField(null=True, blank=True)
    approved_on = models.DateField(null=True, blank=True)
    # Exact moment of approval, to order several reviews written the same day.
    # Null for older rows: they fall back to `created_at` as tie-breaker.
    approved_at = models.DateTimeField(null=True, blank=True)
    published_on = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ReviewQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]

    @property
    def effective_due_on(self):
        """The deadline date: explicit `due_on`, or 14 days after receipt."""
        if self.due_on:
            return self.due_on
        if self.package and self.package.received_on:
            return self.package.received_on + timedelta(days=REVIEW_GRACE_DAYS)
        return None


    def __str__(self):
        return self.product_title

    def get_days_since_approval(self, today=None):
        """Days elapsed since the review was marked as approved."""
        today = today or timezone.localdate()
        ref_date = self.approved_on or self.created_at.date()
        return (today - ref_date).days

    @property
    def days_since_approval(self):
        return self.get_days_since_approval()

    @property
    def validation_days(self):
        """Days Amazon took to validate and publish the review after it was approved."""
        if self.approved_on and self.published_on:
            return max(0, (self.published_on - self.approved_on).days)
        return None

    @property
    def is_draft(self):
        """A review is considered a draft if its status is DRAFT, or if it is
        an unwritten review (PENDING) that has suggestion notes written
        (initial thoughts jotted down to finish later). Approved and published
        reviews are never drafts."""
        if self.status == self.Status.DRAFT:
            return True
        if self.status == self.Status.PENDING and bool(self.notes and self.notes.strip()):
            return True
        return False

    @property
    def is_vine(self):
        """A package-less row is always a historical import — Vine in
        practice, same assumption the "No vine" toggle's default rests on."""
        return self.package_id is None or self.package.is_vine

    @property
    def product_asin(self):
        """The ASIN from the review or its linked package."""
        if self.asin:
            return self.asin
        try:
            return self.package.asin if self.package else ""
        except Exception:
            return ""

    @property
    def amazon_review_url(self):
        """Link to view/edit the review on Amazon.

        If published with a known review_id, points to Amazon's public review URL.
        If approved (waiting validation), draft, or pending, points to the
        Vine edit review portal using the product's ASIN.
        """
        if self.review_id:
            return f"https://www.amazon.es/gp/customer-reviews/{self.review_id}?nodl=1"
        asin = self.product_asin
        if asin:
            return f"https://www.amazon.es/review/create-review/edit?encoding=UTF&channel=vine-portal&asin={asin}&nodl=1"
        return None


class ReferenceReview(models.Model):
    """One review known to be good, kept as an example of how the user writes.

    Separate from `Review` on purpose, and not a query over it. A `Review` is
    a **chore** — something owed, written, posted — with a lifecycle, a
    package, a deadline. A row here is a **sample of a voice**, and the two
    populations only partly overlap: the corpus wants texts Harvest never saw
    (years of reviews written straight on Amazon, pasted in by hand), and it
    does *not* want most of what `Review` holds — the ~32 rows the
    confirmation email created carry a truncated excerpt, which as an example
    would teach the wrong thing (see `text_is_complete`).

    **Hand-curated, in full, and nothing else (user, 2026-08-02).** Every row
    goes into every request — there is no cap, no selection, no ranking and no
    automatic feeding. That is the whole design, and it followed from settling
    the question the module was built around: ten fixed examples beat feeding
    the corpus back on itself, because few-shot examples **saturate**. Their
    job is tone, length and format; eight or ten good ones do all of it, and
    the two-hundredth teaches nothing the tenth didn't while making every
    prompt longer — and worse, if it came from text the model itself drafted.

    So the table is exactly what the user puts in it: ten today, twelve the day
    two more come out well. At that size "all of them" is both the simplest
    rule and the right one, and it needs no field to express. An earlier
    version had `is_example`, `is_pinned`, `source_review` and a configurable
    slice size, all of which existed to manage a growth that isn't going to
    happen. Don't bring them back without the growth.
    """

    product_title = models.CharField(max_length=255, verbose_name="producto")
    rating = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name="estrellas",
    )
    title = models.CharField(max_length=255, verbose_name="titular")
    text = models.TextField(verbose_name="texto")

    added_on = models.DateField(default=timezone.localdate, verbose_name="añadida el")

    class Meta:
        # Oldest first, which is the order they were typed in: with every row
        # going out on every request this decides nothing but readability.
        ordering = ["added_on", "pk"]
        verbose_name = "reseña de referencia"
        verbose_name_plural = "reseñas de referencia"

    def __str__(self):
        return f"{self.product_title} ({self.rating}★)"
