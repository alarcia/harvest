"""Ingestion pipeline: inbox → RawEmail → parser → Package.

Two halves, deliberately separate: scan_inbox() talks IMAP and feeds raw
bytes in; process_message() stores, parses and applies — that half is what
the tests exercise, fixture bytes in, database rows out.

Rules that matter:

- The raw email is stored *before* parsing, always. History gets reprocessed
  the day the parser improves.
- Idempotent by Message-ID: the same email seen twice changes nothing. Gmail
  preserves the original Message-ID on auto-forward, and a hand-forward gets
  the forwarding Gmail's own one — both stable. Idempotency is by the DB, never
  by IMAP flags, so trashing processed mail (below) can't break it.
- Idempotency guards *successes*, not failures. A stored failure applied no
  state, so every sweep re-parses it with whatever the parser knows now, and a
  parser fix reaches history the moment it deploys (2026-07-31). `manage.py
  reprocess` still exists as the instant, no-IMAP version of the same thing.
- A failed parse is recorded on the RawEmail (the calendar shows it as a red
  banner) and never aborts the scan of the remaining messages.
- Removing a failed email from the inbox is how the user dismisses its banner;
  the RawEmail stays, and putting the email back brings the banner back.
- "Ya no está disponible" is misleading (proven repeatedly): it drives no
  state change. "Se ha recogido" is treated as final truth: it confirms
  picked_up, and a pickup empties the whole point.
- "Dirección de envío actualizada" changes the destination and nothing else:
  the package keeps its state, its dates come from the same email, and where
  it lands is whatever the email now says.
- "Actualización de la estimación de entrega" *is* the "Pedido" email for a
  Vine item still in versión preliminar: those products have no listing yet
  when they're requested, so Amazon never sends a "Pedido" and this is where
  the package enters Harvest — in_transit, with the arrival it prints. It only
  ever goes out for Vine, so it flags Vine outright, with no total to read it
  from.
- An "Enviado" with no "Pedido" before it also stands in as the order day:
  without one the reviews page hides the package's review. A "Pedido" that
  turns up later overwrites it with the real day.
- An order of several products is never Vine, whatever it cost: Vine items are
  requested one at a time. The order still becomes one row here — how many
  boxes it ships in is the later "Enviado" emails' news, not this one's.
- Home deliveries (location is not an Amazon Locker/Counter) create no rows:
  the calendar tracks trips to pickup points. The raw email stays stored, so
  the decision is reversible by reprocessing.
- Pepe y Dalda (the one non-Amazon sender) has a one-email lifecycle: the
  notice arrives when the thing is already on the counter, so it creates a
  row straight in `awaiting_pickup` with no deadline, and only the user can
  close it (the shop sends nothing else, ever).
- An Amazon order can be *addressed* to that shop, and then the two worlds
  meet: Amazon's own three emails drive it, the destination line says it went
  there (Config.pepe_addresses), and the "Entregado" that would end a home
  delivery instead parks it in `awaiting_pickup` — it's on the counter, the
  trip is still owed, and no further email is coming.
- Once GMAIL_TRASH_PROCESSED is on, successfully-processed emails are moved to
  Gmail's Trash (30-day grace). Parse failures are left in the inbox so an
  unhandled email is doubly visible (inbox + red banner). The whole run is
  logged with timestamps for `docker logs`.
"""

import hashlib
import imaplib
import logging
import re
from datetime import timedelta
from decimal import Decimal
from email import message_from_bytes, policy
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from reviews.models import Review

from .models import Config, Package, PickupPoint, RawEmail
from .parser import EmailKind, ParseError, parse_email

logger = logging.getLogger("packages.ingest")

_LOCATION = re.compile(r"^Amazon (Locker|Counter) - ")
_POSTAL_CODE = re.compile(r"\b(\d{5})\b")


class Outcome:
    """What one sweep did with a message, so the caller can log and count it
    honestly instead of guessing from a bare "was it new?" boolean."""

    NEW = "new"  # first sighting of this Message-ID: stored, parsed, applied
    FIXED = "fixed"  # a stored failure that parses now — a parser fix
    # reaching history by itself, without `manage.py reprocess`
    KNOWN = "known"  # nothing to do: already applied, or still unparseable

# States only move forward; a late or re-forwarded email never regresses one.
# PICKED_UP and DELIVERED are both terminal (a pickup and a home delivery).
_RANK = {
    Package.State.IN_TRANSIT: 0,
    Package.State.LAST_MILE: 1,
    Package.State.AWAITING_PICKUP: 2,
    Package.State.PICKED_UP: 3,
    Package.State.DELIVERED: 3,
    Package.State.RETURNED: 3,
    Package.State.CANCELLED: 3,
}


def _pickup_point(location):
    """PickupPoint for a destination line. "Amazon Locker/Counter - …" is a
    real pickup point; Pepe y Dalda's street address is the shop (see
    Config.pepe_addresses); any other named place is a home/relative address
    (a HOME point, delivered and done, no trip). None only when there's no
    location at all.

    Amazon spells the same venue differently depending on the email template
    (the order line reads "Les Mesures, ..., LA SEU D´URGELL, 25700", the
    pickup-ready/picked-up line reads "Les Mesures ... LLEIDA , 25700" — same
    counter). That's not benign: the pickup-empties-the-whole-point sweep
    (below, on EmailKind.PICKED_UP) matches by PickupPoint FK, so two rows
    for the same physical point would let packages hide from the sweep.
    Amazon/Locker points therefore dedup by postal code, the one token every
    template agrees on, not by the free-text name."""
    if not location:
        return None
    match = _LOCATION.match(location)
    if not match:
        # Checked before the home fallback, and only here: an Amazon Locker
        # or Counter is never the shop, whatever a marker says.
        if Config.load().is_pepe_address(location):
            return _pepe_point()
        point, _ = PickupPoint.objects.get_or_create(
            name=location[:120], defaults={"kind": PickupPoint.Kind.HOME},
        )
        return point
    kind = (PickupPoint.Kind.AMAZON_LOCKER if match.group(1) == "Locker"
            else PickupPoint.Kind.AMAZON_COUNTER)
    postal = _POSTAL_CODE.search(location)
    if postal:
        point, _ = PickupPoint.objects.get_or_create(
            kind=kind, location_key=postal.group(1),
            defaults={"name": location[:120]},
        )
        return point
    # No postal code found (layout moved): fall back to exact-string dedup
    # rather than refusing to create a point at all.
    point, _ = PickupPoint.objects.get_or_create(
        name=location[:120], defaults={"kind": kind},
    )
    return point


def _pepe_point(name=None):
    """The one Pepe y Dalda row, created on first sighting.

    Deduped by kind alone, unlike every other point: there is exactly one
    such shop, and its name is a hand-written signature line that may well be
    reworded between emails — matching on it would quietly split the shop in
    two, which is the bug `location_key` was introduced to kill for Amazon
    venues (see _pickup_point).

    `name` is the shop's own signature, and only its own notices carry one.
    An Amazon package landing there names the address the way Amazon renders
    it, which is not what the calendar should call the shop, so that path
    passes nothing and takes the plain default — and, the row being shared,
    the first real notice's signature stands from then on."""
    point, _ = PickupPoint.objects.get_or_create(
        kind=PickupPoint.Kind.PEPE_Y_DALDA,
        defaults={"name": (name or "Pepe y Dalda")[:120]},
    )
    return point


def _reception_description(parsed):
    """"Carta para Marina", "2 paquetes para Javier" — the chip's whole label.

    This shop's notice names no product (it has no idea what's inside), so
    what the calendar can usefully say is what it is and who it's for. The
    recipient rides in the description on purpose: it's the one thing that
    has to be said out loud at the counter, so it belongs where it can be
    read without opening the card."""
    count = parsed.item_count or 1
    noun = "carta" if parsed.item_kind == Package.ItemKind.LETTER else "paquete"
    label = noun.capitalize() if count == 1 else f"{count} {noun}s"
    if parsed.recipient:
        label += f" para {parsed.recipient}"
    return label[:255]


_COUNT_ONLY = re.compile(r"^\d+\s+productos?$", re.IGNORECASE)


def _description(parsed):
    """A human name for the package. Item links carry the real product title;
    picked-up and home-delivery emails often have none. Their subject sometimes
    names the product ("Se ha recogido Cargador…") and sometimes only counts it
    ("Se han recogido 2 productos", "Entregado: 1 producto") — naming nothing.
    Return "" in the count-only case so the calendar shows a "desconocido"
    placeholder instead of echoing the boilerplate; an empty description is not
    user data, so a later email that does carry the item can still fill it in."""
    if parsed.items:
        return " + ".join(item.title for item in parsed.items)[:255]
    remainder = re.sub(r"^Se han? recogido\s+", "", parsed.subject).strip()
    remainder = re.sub(r"^Entregado:\s*", "", remainder, flags=re.IGNORECASE).strip()
    # Delivered subjects append "| N.º de pedido XXX-…"; drop it so what's left
    # is either a product name or just a count.
    remainder = re.sub(r"\s*\|?\s*N\.?º de pedido.*$", "", remainder,
                       flags=re.IGNORECASE).strip()
    return "" if not remainder or _COUNT_ONLY.match(remainder) else remainder[:255]


def _find_packages(parsed):
    """Packages this email talks about. The shipment id is the strongest key;
    order numbers come second — matching *any* seen id covers consolidated
    locker pickups, which bundle items from several orders."""
    if parsed.shipment_id:
        found = list(Package.objects.filter(shipment_id=parsed.shipment_id))
        if found:
            return found
    ids = set(parsed.order_ids) | ({parsed.order_id} if parsed.order_id else set())
    if ids:
        return list(Package.objects.filter(order_id__in=ids))
    return []


def _missing_order_day(pkg, sent_on):
    """The order day for a package whose own "Pedido" never arrived: the one
    another box of the same order already has, or else the day it shipped."""
    known = Package.objects.filter(order_id=pkg.order_id, ordered_on__isnull=False)
    sibling = known.first() if pkg.order_id else None
    return sibling.ordered_on if sibling else sent_on


def _find_all_packages(parsed, point):
    """Every package this email covers — id matches plus an ASIN rescue,
    unlike _find_packages's single strongest-key match.

    _find_packages deliberately narrows to *one* shipment (right for "which
    box is this Enviado about", when a split order has several packages
    sharing an order_id but only one may share this shipment_id). Two gaps
    that leaves, both confirmed against real mail (2026-07-18: a dog ramp
    and a hair dryer, two unrelated home orders, delivered in the same
    visit):

    - A notification can print more than one order/shipment id at once —
      matching shipment_ids/order_ids (plural) already covers that (see
      fixture 018, a consolidated pickup naming two orders).
    - Worse: Amazon's "Entregado"/"En reparto" template for a home address
      prints only ONE order's "Pedido n.º" and tracking link even when it
      *pictures* an item from a second, unrelated order — that order's id
      never appears anywhere in the email. The only thread back to its
      package is the product photo (ASIN), so a package still in flight at
      the same destination is rescued by ASIN too.

    Used by the kinds where dropping a match would strand a package
    (READY_FOR_PICKUP, DELIVERED); PICKED_UP doesn't need it — its
    point-wide sweep already catches everything else waiting there."""
    found = {}
    if parsed.shipment_ids:
        for pkg in Package.objects.filter(shipment_id__in=parsed.shipment_ids):
            found[pkg.pk] = pkg
    ids = set(parsed.order_ids) | ({parsed.order_id} if parsed.order_id else set())
    if ids:
        qs = Package.objects.filter(order_id__in=ids)
        if parsed.shipment_ids:
            qs = qs.filter(Q(shipment_id__in=parsed.shipment_ids) | Q(shipment_id=""))
        for pkg in qs:
            found[pkg.pk] = pkg
    asins = {item.asin for item in parsed.items if item.asin}
    if asins and point is not None:
        qs = Package.objects.filter(asin__in=asins, pickup_point=point).exclude(pk__in=found)
        active = [p for p in qs if _RANK[p.state] < _RANK[Package.State.PICKED_UP]]
        candidates = active if active else list(qs)
        for pkg in candidates:
            found[pkg.pk] = pkg
    return list(found.values())


def _fill(pkg, parsed):
    """Copy fields the email knows and the package doesn't. Never overwrites
    user-edited data with blanks. Cost/Vine is deliberately *not* here — it
    follows a lifecycle rule of its own (see _apply_cost)."""
    item = (
        next((it for it in parsed.items if it.asin and it.asin == pkg.asin), None)
        if (parsed.items and pkg.asin)
        else (parsed.items[0] if parsed.items and len(parsed.items) == 1 else None)
    )
    if not pkg.description:
        pkg.description = (item.title if item else _description(parsed))[:255]
    if not pkg.asin:
        pkg.asin = (item.asin if item else parsed.asin) or ""
    if not pkg.image_url:
        pkg.image_url = (item.image_url if item else parsed.image_url) or ""
    if parsed.shipment_id and not pkg.shipment_id:
        pkg.shipment_id = parsed.shipment_id
    if parsed.item_id and not pkg.item_id:
        pkg.item_id = parsed.item_id
    if parsed.estimated_arrival:
        pkg.estimated_arrival = parsed.estimated_arrival
        # A delivery window only lives between "Pedido" and "Enviado" — the
        # shipping notice always narrows it to one firm day. Assigning it
        # unconditionally alongside the start is what clears it: a stored
        # window that outlived the email it came from would keep contradicting
        # the date right next to it.
        pkg.estimated_arrival_end = parsed.estimated_arrival_end


def _could_be_vine(parsed):
    """Could this email be about a Vine item at all?

    Vine products are requested one at a time — one order, one shipment, one
    item, always (user, 2026-08-02) — so an email naming *two or more*
    products is by construction an ordinary paid order, whatever its total
    says. That outranks the total: a multi-item order settled with gift
    balance prints the same "Total 0.00€" a Vine one does, and there is no
    later email to refute it with (the Enviado prints the same figure).

    Only ever *refutes* Vine, never grants it: a single-item email still has
    to get past Config.means_vine."""
    return len(parsed.items) < 2


def _apply_cost(pkg, parsed, *, authoritative):
    """Set cost and the Vine flag.

    A Vine order and a paid order settled with Amazon balance BOTH print
    "Total 0.00€" on the *Pedido* email — indistinguishable there. Only the
    *Enviado* email prints the real amount (the colchón: 0.00€ ordered,
    19.98€ shipped). So: assume Vine from a free order, then let the shipped
    email confirm or refute it. The shipped total is `authoritative` and a
    later-processed Pedido (re-forward, out-of-order delivery) must not
    clobber it — guarded by shipped_on.

    "Free" is not always 0.00€: a Vine item from a seller outside the EU
    carries the import surcharge, and that is the whole total the user pays.
    Config.means_vine owns that rule; `cost` still records what was really
    charged.

    None of that applies to an order of several products, which is never Vine
    whatever it cost — see _could_be_vine."""
    if parsed.total is None:
        return
    if authoritative or not pkg.shipped_on:
        pkg.cost = parsed.total
        pkg.is_vine = (Config.load().means_vine(parsed.total)
                       and _could_be_vine(parsed))


def _sync_review_for_package(pkg):
    """Keep an Amazon package's Review row in lockstep with its lifecycle.

    Every Amazon order is reviewable, whether Vine or not, so the row is
    created as soon as the order enters the database.  Visibility in the
    reviews page is a separate concern: ``ReviewQuerySet.received()`` keeps
    it out of the backlog until the package is picked up or delivered.

    A package without an order id is still allowed here for legacy/manual
    Amazon-like packages used by the calendar; the one package type excluded
    is Pepe y Dalda's own notice, which has no Amazon order behind it. The
    helper is idempotent and is called both after email events and after the
    manual pickup confirmation.
    """
    existing = getattr(pkg, "review", None)
    if pkg.state in (Package.State.CANCELLED, Package.State.RETURNED):
        return ""
    is_shop_notice = (pkg.pickup_point.kind == PickupPoint.Kind.PEPE_Y_DALDA
                      and not pkg.order_id)
    if not is_shop_notice and existing is None:
        received_on = pkg.received_on
        due_on = (received_on + timedelta(days=14)) if received_on else None
        Review.objects.create(
            package=pkg,
            product_title=pkg.description or f"Paquete #{pkg.pk}",
            asin=pkg.asin,
            due_on=due_on,
        )
        return "reseña pendiente creada"
    if (existing is not None
            and existing.due_on is None and pkg.received_on):
        existing.due_on = pkg.received_on + timedelta(days=14)
        existing.save(update_fields=["due_on", "updated_at"])
    return ""


def set_review_due(pkg, picked_up_on):
    """Pickup starts the use/testing window: the hard reminder is pickup +
    14 days, the default the model promises — set once here and never
    overwritten again (due_on stays user-editable after that).

    Public because the manual "ya lo he recogido" confirmation (views.py)
    must start the same clock: a pickup is a pickup, whether an email or the
    user reported it."""
    # An Amazon "Entregado" addressed to Pepe y Dalda becomes
    # ``awaiting_pickup``: it has reached the counter, not the user.  The
    # review clock must not start until the manual pickup confirmation.
    if not pkg.is_received:
        return
    review = getattr(pkg, "review", None)
    if review is not None and not review.due_on:
        review.due_on = picked_up_on + timedelta(days=14)
        review.save(update_fields=["due_on"])


def _best_review_match(rows):
    """The row a published-confirmation email should close, out of several
    candidates for one product: the one carrying the most of the user's own
    work. `approved` means he already pasted that exact text into Amazon;
    `draft` means he wrote it and hasn't yet; `pending` is an empty chore. In
    practice there's only ever one row, so this only decides the rare
    duplicate — but closing the empty one and leaving the written one open
    would lose the text from the corpus."""
    rows = list(rows)
    preference = {Review.Status.APPROVED: 0, Review.Status.DRAFT: 1}
    return min(rows, key=lambda r: preference.get(r.status, 2)) if rows else None


def _apply_review_published(parsed, sent_on):
    """The absolute end of the review chapter, whatever happened before in
    Harvest — or nothing at all: a review written straight on Amazon closes
    the same way. Matching: ASIN first (any status not yet confirmed by
    email; prefer `approved` — the user's own pasted-in text beats a fresh
    row), falling back to the full item title against `product_title` (exact
    or a prefix either way, since a title stored before this parser could be
    shorter). A row manually marked published has no `published_on`, so a
    late email can still match and fill in its confirmation details. No match
    ⇒ the chapter still closes: a fresh `published` row is created directly
    from the email, package linked by ASIN if one is known.

    Idempotent by `review_id` — Amazon's own globally-unique id for one
    review — so a replayed email (the R1 backfill, or a stray re-forward)
    never creates a duplicate."""
    if parsed.review_id and Review.objects.filter(review_id=parsed.review_id).exists():
        return None, "Reseña publicada: ya registrada"

    review = None
    if parsed.asin:
        candidates = Review.objects.filter(asin=parsed.asin).exclude(
            status=Review.Status.PUBLISHED, published_on__isnull=False)
        review = _best_review_match(candidates)
    if review is None and parsed.item_title:
        title = parsed.item_title
        matches = [
            r for r in Review.objects.exclude(
                status=Review.Status.PUBLISHED, published_on__isnull=False,
            )
            if r.product_title and (r.product_title == title
                                     or title.startswith(r.product_title)
                                     or r.product_title.startswith(title))
        ]
        review = _best_review_match(matches)

    created = review is None
    if created:
        review = Review(product_title=parsed.item_title or "Producto desconocido",
                         asin=parsed.asin or "")
        if parsed.asin:
            pkg = Package.objects.filter(asin=parsed.asin, review__isnull=True).first()
            if pkg is not None:
                review.package = pkg

    if not review.title and parsed.review_headline:
        review.title = parsed.review_headline[:255]
    if review.rating is None and parsed.review_rating:
        review.rating = parsed.review_rating
    if not review.text and parsed.review_excerpt:
        review.text = parsed.review_excerpt
        review.text_is_complete = False
    review.status = Review.Status.PUBLISHED
    review.review_id = parsed.review_id or review.review_id
    review.published_on = review.published_on or sent_on
    review.save()

    return None, "Reseña publicada" + (" (nueva)" if created else "")


_CARRIER_KINDS = frozenset({
    EmailKind.CARRIER_OUT_FOR_DELIVERY, EmailKind.CARRIER_MISSED,
    EmailKind.CARRIER_AT_POINT, EmailKind.CARRIER_PICKED_UP,
})


def _carrier_package(parsed):
    """The package a Correos Express email is about.

    None of its templates carries an Amazon order id, only the carrier's
    tracking number, so the link is made once and then kept: the first email
    ("Tu paquete de AMAZON llegará…") claims the one open home delivery it can
    be, and every later email finds it by the stored number. Claiming needs
    exactly one candidate — if Amazon's own "Intento de entrega" already named
    the carrier on one of several, that narrows it. Anything else raises
    ParseError, so a wrong guess can't happen silently: the red banner shows,
    the tracking number is typed into the admin, and the next sweep re-parses.
    """
    number = parsed.tracking_number
    pkg = Package.objects.filter(carrier_tracking_number=number).first()
    if pkg is not None:
        return pkg
    if (parsed.kind != EmailKind.CARRIER_OUT_FOR_DELIVERY
            or "amazon" not in parsed.subject.lower()):
        raise ParseError(f"Correos Express {number}: sin paquete asociado "
                         "(rellena carrier_tracking_number en el admin)")
    candidates = list(Package.objects.filter(
        state__in=(Package.State.IN_TRANSIT, Package.State.LAST_MILE),
        pickup_point__kind=PickupPoint.Kind.HOME, carrier_tracking_number="",
    ))
    if len(candidates) > 1:
        candidates = [p for p in candidates if p.carrier == "Correos Express"]
    if len(candidates) != 1:
        raise ParseError(f"Correos Express {number}: no hay un único pedido "
                         "a domicilio al que asociarlo")
    return candidates[0]


def _apply_carrier(parsed, sent_on):
    pkg = _carrier_package(parsed)
    kind = parsed.kind
    pkg.carrier = "Correos Express"
    pkg.carrier_tracking_number = parsed.tracking_number
    if kind == EmailKind.CARRIER_OUT_FOR_DELIVERY:
        pkg.shipped_on = pkg.shipped_on or sent_on
        if _RANK[pkg.state] < _RANK[Package.State.LAST_MILE]:
            pkg.state = Package.State.LAST_MILE
        if parsed.estimated_arrival:
            pkg.estimated_arrival = parsed.estimated_arrival
            pkg.estimated_arrival_end = None
        note = "Correos Express: en reparto"
    elif kind == EmailKind.CARRIER_MISSED:
        # Nobody home. The package stays on the van: Correos Express sends the
        # next email (a shop to collect from) by itself, and an own state for
        # this hour would be noise (user, 2026-11-14).
        note = "Aviso de paso: sin cambios"
    elif kind == EmailKind.CARRIER_AT_POINT:
        name = parsed.pickup_location[:120]
        query = quote_plus(f"{name}, {parsed.pickup_address or ''}".strip(", "))
        point, _ = PickupPoint.objects.get_or_create(
            kind=PickupPoint.Kind.ALT_STORE, name=name,
            defaults={"display_name": name[:60],
                      "maps_url": f"https://www.google.com/maps/search/?api=1&query={query}"},
        )
        if _RANK[pkg.state] < _RANK[Package.State.PICKED_UP]:
            pkg.state = Package.State.AWAITING_PICKUP
            pkg.pickup_point = point
            pkg.actual_arrival = sent_on
            pkg.deadline = parsed.pickup_before
        note = f"Correos Express: a recoger en {name}"
    else:  # CARRIER_PICKED_UP
        if _RANK[pkg.state] < _RANK[Package.State.PICKED_UP]:
            pkg.state = Package.State.PICKED_UP
            pkg.picked_up_on = sent_on
        note = "Correos Express: recogido"
    pkg.save()
    if kind == EmailKind.CARRIER_PICKED_UP:
        _sync_review_for_package(pkg)
        set_review_due(pkg, pkg.picked_up_on)
    return pkg, note


def _apply(parsed):
    """Map one parsed email onto the packages table.

    Returns (package, note) — package may be None when the email correctly
    leads to no row (reviews, unmatched return notices, or a placeless email).
    """
    sent_on = parsed.sent_at.date() if parsed.sent_at else None
    kind = parsed.kind

    if kind == EmailKind.STORE_RECEPTION:
        # Pepe y Dalda's single email *is* the arrival: there is no ordered
        # or shipped half to match against, and no id of any kind to match
        # *with*, so every notice is a new row — one email, one thing to go
        # and fetch. Straight to awaiting_pickup with no deadline: the shop
        # holds it indefinitely (it only gets pricier), so the urgency comes
        # from the chip walking forward day after day, not from a red date.
        # Handled before _pickup_point below, which would read this shop's
        # signature as a home address.
        pkg = Package(
            pickup_point=_pepe_point(parsed.pickup_location),
            state=Package.State.AWAITING_PICKUP,
            actual_arrival=sent_on,
            description=_reception_description(parsed),
            item_kind=parsed.item_kind or Package.ItemKind.PACKAGE,
            recipient=parsed.recipient or "",
        )
        pkg.save()
        return pkg, f"Recepción en Pepe y Dalda: {pkg.description}"

    if kind in _CARRIER_KINDS:
        # Before _pickup_point: the shop's name would be filed as a home.
        return _apply_carrier(parsed, sent_on)

    point = _pickup_point(parsed.pickup_location)

    if kind == EmailKind.DELIVERY_RETRY:
        # "Lo intentarán de nuevo": the parcel is still out. All it adds is
        # who is carrying it, which lets a Correos Express email that arrives
        # without an order id find its package (see _carrier_package).
        matches = [p for p in _find_packages(parsed)
                   if _RANK[p.state] < _RANK[Package.State.PICKED_UP]]
        for pkg in matches:
            pkg.carrier = parsed.carrier
            pkg.save()
        return (matches[0] if matches else None), f"Intento de entrega fallido ({parsed.carrier}): se reintenta"

    if kind in (EmailKind.ORDERED, EmailKind.ESTIMATE_UPDATED) and parsed.items:
        saved_packages = []
        is_multi = len(parsed.items) > 1
        for item in parsed.items:
            item_order_id = item.order_id or parsed.order_id or ""
            item_loc = item.pickup_location or parsed.pickup_location
            item_point = _pickup_point(item_loc) or point
            if item_point is None:
                continue
            item_est = item.estimated_arrival or parsed.estimated_arrival
            item_est_end = item.estimated_arrival_end or parsed.estimated_arrival_end
            item_title = item.title[:255]
            item_asin = item.asin or ""
            item_image = item.image_url or ""

            pkg = None
            if item_asin:
                pkg = Package.objects.filter(order_id=item_order_id, asin=item_asin).first()
            if pkg is None and item_title:
                pkg = Package.objects.filter(order_id=item_order_id, description=item_title).first()
            if pkg is None and not is_multi:
                matches = Package.objects.filter(order_id=item_order_id)
                unshipped = [p for p in matches if not p.shipment_id]
                pkg = (unshipped or list(matches))[0] if matches else None

            created = False
            if pkg is None:
                pkg = Package(
                    pickup_point=item_point,
                    order_id=item_order_id,
                    state=Package.State.IN_TRANSIT,
                )
                created = True

            pkg.pickup_point = item_point
            if kind == EmailKind.ORDERED:
                pkg.ordered_on = sent_on
            else:
                pkg.ordered_on = pkg.ordered_on or sent_on

            if not pkg.description:
                pkg.description = item_title
            if not pkg.asin and item_asin:
                pkg.asin = item_asin
            if not pkg.image_url and item_image:
                pkg.image_url = item_image
            if item_est:
                pkg.estimated_arrival = item_est
                pkg.estimated_arrival_end = item_est_end

            if is_multi:
                pkg.is_vine = False
                pkg.cost = parsed.total if parsed.total is not None else Decimal("0.00")
            else:
                _apply_cost(pkg, parsed, authoritative=False)

            if (kind == EmailKind.ESTIMATE_UPDATED and not pkg.shipped_on
                    and _could_be_vine(parsed)):
                pkg.is_vine = True

            pkg.save()
            _sync_review_for_package(pkg)
            saved_packages.append(pkg)

        if not saved_packages:
            if point is None:
                return None, "Sin destino identificable: ignorado"

        notes = []
        if is_multi:
            notes.append(f"Pedido de {len(saved_packages)} productos registrado")
        if kind == EmailKind.ORDERED and parsed.payment_review:
            notes.append("Pago en revisión: el pedido aún no tiene fecha")
        if kind == EmailKind.ESTIMATE_UPDATED:
            notes.append("Nueva estimación de entrega")
            if any(p.pk for p in saved_packages):
                notes.append("alta de un Vine en versión preliminar "
                             "(nunca hubo correo de pedido)" if saved_packages[0].is_vine
                             else "alta de un pedido del que nunca llegó el correo")
        return (saved_packages[0] if saved_packages else None), " · ".join(notes)

    if kind in (EmailKind.SHIPPED, EmailKind.OUT_FOR_DELIVERY) and parsed.items:
        saved_packages = []
        order_ids = set(parsed.order_ids) | ({parsed.order_id} if parsed.order_id else set())
        already_matched_pks = set()
        was_any_vine = False

        for item in parsed.items:
            item_asin = item.asin or ""
            item_title = item.title[:255]
            pkg = None
            if item_asin:
                pkg = Package.objects.filter(order_id__in=order_ids, asin=item_asin).exclude(pk__in=already_matched_pks).first()
            if pkg is None and item_title:
                pkg = Package.objects.filter(order_id__in=order_ids, description=item_title).exclude(pk__in=already_matched_pks).first()
            if pkg is None:
                pkg = Package.objects.filter(order_id__in=order_ids, shipment_id="").exclude(pk__in=already_matched_pks).first()
            if pkg is None:
                # If this item already belongs to another tracked package at this destination
                # (e.g. an unlisted sibling in a consolidated delivery from another order),
                # do not create a duplicate package with this email's order ID.
                if point is not None:
                    sibling_qs = Package.objects.filter(pickup_point=point).exclude(order_id__in=order_ids).exclude(pk__in=already_matched_pks)
                    has_sibling = False
                    if item_asin:
                        has_sibling = any(
                            _RANK[p.state] < _RANK[Package.State.PICKED_UP]
                            or (p.actual_arrival and abs((p.actual_arrival - sent_on).days) <= 1)
                            for p in sibling_qs.filter(asin=item_asin)
                        )
                    if not has_sibling and item_title:
                        has_sibling = any(
                            _RANK[p.state] < _RANK[Package.State.PICKED_UP]
                            or (p.actual_arrival and abs((p.actual_arrival - sent_on).days) <= 1)
                            for p in sibling_qs.filter(description=item_title)
                        )
                    if has_sibling:
                        continue
                if point is None:
                    continue
                pkg = Package(
                    pickup_point=point,
                    order_id=parsed.order_id or "",
                    state=Package.State.LAST_MILE if kind == EmailKind.OUT_FOR_DELIVERY else Package.State.IN_TRANSIT,
                )

            if point is not None:
                pkg.pickup_point = point
            if kind == EmailKind.OUT_FOR_DELIVERY:
                pkg.shipped_on = pkg.shipped_on or sent_on
                if _RANK[pkg.state] < _RANK[Package.State.LAST_MILE]:
                    pkg.state = Package.State.LAST_MILE
            else:
                pkg.shipped_on = pkg.shipped_on or sent_on
                pkg.ordered_on = pkg.ordered_on or _missing_order_day(pkg, sent_on)

            if parsed.shipment_id and (not pkg.order_id or pkg.order_id in order_ids):
                pkg.shipment_id = parsed.shipment_id
            if parsed.item_id and (not pkg.order_id or pkg.order_id in order_ids) and not pkg.item_id:
                pkg.item_id = parsed.item_id

            if not pkg.description:
                pkg.description = item_title
            if not pkg.asin and item_asin:
                pkg.asin = item_asin
            if not pkg.image_url and item.image_url:
                pkg.image_url = item.image_url
            if parsed.estimated_arrival:
                pkg.estimated_arrival = parsed.estimated_arrival
                pkg.estimated_arrival_end = parsed.estimated_arrival_end

            if not pkg.order_id or pkg.order_id in order_ids:
                if pkg.is_vine:
                    was_any_vine = True
                _apply_cost(pkg, parsed, authoritative=(kind == EmailKind.SHIPPED))
            pkg.save()
            already_matched_pks.add(pkg.pk)
            _sync_review_for_package(pkg)
            saved_packages.append(pkg)

        if not saved_packages:
            if point is None:
                return None, "Sin destino identificable: ignorado"

        notes = []
        if kind == EmailKind.OUT_FOR_DELIVERY:
            notes.append("En reparto")
        if len(saved_packages) > 1:
            notes.append(f"{len(saved_packages)} productos enviados")
        if kind == EmailKind.SHIPPED and parsed.total:
            first_pkg = saved_packages[0] if saved_packages else None
            if first_pkg and first_pkg.is_vine:
                notes.append(f"Recargo UE de {parsed.total}€ en el envío: sigue siendo Vine")
            elif was_any_vine:
                notes.append(f"Coste real {parsed.total}€ en el envío: desmarcado como Vine")

        return (saved_packages[0] if saved_packages else None), " · ".join(notes)

    if kind in (EmailKind.ORDERED, EmailKind.ESTIMATE_UPDATED,
                EmailKind.SHIPPED, EmailKind.OUT_FOR_DELIVERY):
        matches = _find_packages(parsed)
        pkg = None
        if matches:
            # A shipped notice for an order that already has a *different*
            # shipment is a split order: that box is a new package (new trip).
            if (kind == EmailKind.SHIPPED and parsed.shipment_id
                    and all(p.shipment_id and p.shipment_id != parsed.shipment_id
                            for p in matches)):
                pkg = None
            else:
                unshipped = [p for p in matches if not p.shipment_id]
                pkg = (unshipped or matches)[0]
        if pkg is None:
            if point is None:
                return None, "Sin destino identificable: ignorado"
            pkg = Package(
                pickup_point=point,
                order_id=parsed.order_id or "",
                state=Package.State.LAST_MILE if kind == EmailKind.OUT_FOR_DELIVERY else Package.State.IN_TRANSIT,
            )
        if point is not None:
            pkg.pickup_point = point
        if kind == EmailKind.ORDERED:
            pkg.ordered_on = sent_on
        elif kind == EmailKind.ESTIMATE_UPDATED:
            # Not the day the order was placed — nobody ever tells us that one
            # for a preview item — but it's the only date of the ordered half
            # of the story we'll ever get, so it stands in as one and the ○
            # dot has a day to sit on. Never overwrites a real "Pedido", which
            # may still turn up out of order for a normal re-dated order.
            pkg.ordered_on = pkg.ordered_on or sent_on
        elif kind == EmailKind.OUT_FOR_DELIVERY:
            pkg.shipped_on = pkg.shipped_on or sent_on
            if _RANK[pkg.state] < _RANK[Package.State.LAST_MILE]:
                pkg.state = Package.State.LAST_MILE
        else:
            pkg.shipped_on = pkg.shipped_on or sent_on
            pkg.ordered_on = pkg.ordered_on or _missing_order_day(pkg, sent_on)
        if parsed.shipment_id:
            pkg.shipment_id = parsed.shipment_id
        if parsed.item_id and not pkg.item_id:
            pkg.item_id = parsed.item_id
        _fill(pkg, parsed)
        was_vine = pkg.is_vine
        _apply_cost(pkg, parsed, authoritative=(kind == EmailKind.SHIPPED))
        if (kind == EmailKind.ESTIMATE_UPDATED and not pkg.shipped_on
                and _could_be_vine(parsed)):
            # This template only ever goes out for a Vine item in versión
            # preliminar (user, 2026-07-31), so it settles the flag by itself:
            # there is no total to infer it from, only the item's list price,
            # which says nothing about what was paid. Set after _apply_cost so
            # it wins if Amazon ever adds a total line. The shipped_on guard is
            # for the out-of-order case alone — the Enviado stays authoritative
            # about cost and Vine, as everywhere else. Amazon also sends this
            # to re-date an ordinary order, and one of several products can't
            # be Vine however dateless it is.
            pkg.is_vine = True
        created = pkg.pk is None
        pkg.save()
        notes = []
        if kind == EmailKind.OUT_FOR_DELIVERY:
            notes.append("En reparto")
        if kind == EmailKind.ORDERED and parsed.payment_review:
            # Explains a row born without an estimated arrival: the audit trail
            # has to say Amazon withheld the date, not that we lost it.
            notes.append("Pago en revisión: el pedido aún no tiene fecha")
        if kind == EmailKind.ESTIMATE_UPDATED:
            notes.append("Nueva estimación de entrega")
            if created:
                notes.append("alta de un Vine en versión preliminar "
                             "(nunca hubo correo de pedido)" if pkg.is_vine
                             else "alta de un pedido del que nunca llegó el correo")
        if kind == EmailKind.SHIPPED and parsed.total:
            # A non-zero shipped total is the interesting case: it either
            # refutes Vine (real purchase) or is just the EU import surcharge
            # on a still-free item. Say which, the log is the audit trail.
            if pkg.is_vine:
                notes.append(f"Recargo UE de {parsed.total}€ en el envío: sigue siendo Vine")
            elif was_vine:
                notes.append(f"Coste real {parsed.total}€ en el envío: desmarcado como Vine")
        review_note = _sync_review_for_package(pkg)
        if review_note:
            notes.append(review_note)
        return pkg, " · ".join(notes)

    if kind == EmailKind.ADDRESS_UPDATED:
        # The user re-routed the order on Amazon's site before it shipped, and
        # this email says one useful thing: where it goes now. No state moves —
        # the package is exactly as far along as it was — so this is a pure
        # destination overwrite, from whatever the email names.
        #
        # Amazon only ever allows the move *towards* an address, never onto a
        # locker or counter, so in practice this is how a pickup trip drops off
        # the calendar: the package becomes a home delivery, terminal at
        # `delivered`, with no deadline and no forecast (both hang off the
        # point's kind, so they follow on their own). The handler doesn't
        # encode that rule though — it copies the destination either way, and
        # a redirection between two homes reads identically.
        if point is None:
            return None, "Cambio de dirección sin destino legible: ignorado"
        matches = _find_packages(parsed)
        if not matches:
            # Out-of-order forwarding: the change reached us before the
            # "Pedido" it amends. This template carries the same fields as
            # that one, so the package is created here rather than lost; the
            # later Pedido finds it by order id and fills in the rest.
            matches = [Package(pickup_point=point, order_id=parsed.order_id or "",
                               state=Package.State.IN_TRANSIT)]
        origins = set()
        for pkg in matches:
            if _RANK[pkg.state] >= _RANK[Package.State.PICKED_UP]:
                continue  # already resolved: there's nothing left to redirect
            if pkg.pk and pkg.pickup_point_id != point.pk:
                origins.add(pkg.pickup_point.name)
            pkg.pickup_point = point
            _fill(pkg, parsed)  # the reprinted "Llega el …" is fresher than
            # the one the Pedido gave for the *old* address
            _apply_cost(pkg, parsed, authoritative=False)
            pkg.save()
        # Where it came from is the interesting half of the audit line, but a
        # split order can name several origins and `note` is 255 chars.
        came_from = f"{origins.pop()} → " if len(origins) == 1 else ""
        return matches[0], f"Dirección actualizada: {came_from}{point.name}"[:255]

    if kind == EmailKind.READY_FOR_PICKUP:
        matches = _find_all_packages(parsed, point)
        if not matches:
            if point is None:
                return None, "Listo para recogida sin punto Amazon: ignorado"
            matches = [Package(
                pickup_point=point,
                order_id=parsed.order_id or "",
                shipment_id=parsed.shipment_id or "",
            )]
        updated = 0
        for pkg in matches:
            if _RANK[pkg.state] >= _RANK[Package.State.PICKED_UP]:
                continue  # already resolved; a re-forward must not reopen it
            pkg.state = Package.State.AWAITING_PICKUP
            pkg.actual_arrival = sent_on
            pkg.deadline = parsed.pickup_before  # read, never calculated
            if point is not None:
                pkg.pickup_point = point  # where to actually go, authoritative
            if parsed.pickup_code:
                pkg.pickup_code = parsed.pickup_code
            if parsed.barcode_url:
                pkg.barcode_url = parsed.barcode_url
            _fill(pkg, parsed)
            pkg.save()
            updated += 1
        note = ("" if updated <= 1
                else f"Recogida consolidada: {updated} paquetes actualizados")
        return matches[0], note

    if kind == EmailKind.DELIVERY_ATTEMPT:
        # A home delivery UPS couldn't hand over: diverted to UPS's own
        # office. The email carries neither a deadline nor the office itself
        # — only Amazon's own order-tracking link — so the point dedups by
        # carrier name only (see PickupPoint.Kind.CARRIER); the user fills in
        # carrier_tracking_number by hand once they look it up. Matched like
        # ORDERED/SHIPPED (order/shipment id): a failed attempt is always one
        # already-tracked shipment, never a bundle.
        matches = _find_packages(parsed)
        if not matches:
            if point is None:
                return None, "Intento de entrega sin pedido conocido ni destino: ignorado"
            matches = [Package(pickup_point=point, order_id=parsed.order_id or "")]
        carrier_point, _ = PickupPoint.objects.get_or_create(
            kind=PickupPoint.Kind.CARRIER, name="UPS",
        )
        for pkg in matches:
            if _RANK[pkg.state] >= _RANK[Package.State.PICKED_UP]:
                continue  # already resolved; a re-forward must not reopen it
            pkg.state = Package.State.AWAITING_PICKUP
            pkg.actual_arrival = sent_on
            pkg.carrier = "UPS"
            pkg.pickup_point = carrier_point
            _fill(pkg, parsed)
            pkg.save()
        return matches[0], "Intento de entrega fallido (UPS): a la espera de recogida en su oficina"

    if kind == EmailKind.PICKED_UP:
        matches = _find_packages(parsed)
        picked_day = parsed.picked_up_on or sent_on
        # One scan at the counter/locker hands over *everything* waiting there
        # — the terminal releases every available package at once. And the
        # email is unreliable about what it covers: "Se han recogido 4
        # productos" names a single order. So a pickup confirms the named
        # order(s) *and* sweeps every package still awaiting at that same point.
        targets = [p for p in matches if p.state != Package.State.RETURNED]
        matched_pks = {p.pk for p in targets}
        if point is not None:
            swept = (Package.objects
                     .filter(pickup_point=point, state=Package.State.AWAITING_PICKUP)
                     .exclude(pk__in=matched_pks))
            targets.extend(swept)
        if not targets:
            if point is None:
                return None, "Recogido sin paquete conocido ni punto Amazon: ignorado"
            # Never seen this package and nothing was waiting: keep a lone
            # picked row so the pickup still shows on the calendar.
            pkg = Package(
                pickup_point=point,
                order_id=parsed.order_id or "",
                state=Package.State.PICKED_UP,
                picked_up_on=picked_day,
            )
            _fill(pkg, parsed)
            pkg.save()
            _sync_review_for_package(pkg)
            set_review_due(pkg, picked_day)
            return pkg, ""
        for pkg in targets:
            pkg.state = Package.State.PICKED_UP
            pkg.picked_up_on = picked_day
            _fill(pkg, parsed)
            pkg.save()
            _sync_review_for_package(pkg)
            set_review_due(pkg, picked_day)
        extra = len(targets) - len(matched_pks)
        note = "" if extra <= 0 else f"Recogida en bloque: +{extra} paquete(s) del mismo punto"
        return targets[0], note

    if kind == EmailKind.DELIVERED:
        # Home delivery reaching its destination: terminal, no pickup trip.
        # Unless the destination is Pepe y Dalda's counter, where "entregado"
        # means the opposite — the parcel is now waiting and the trip hasn't
        # happened yet (see below).
        delivered_day = sent_on  # "Entregado hoy" ≈ the email's send day
        matches = _find_all_packages(parsed, point)
        if not matches:
            if point is None:
                return None, "Entregado sin pedido conocido ni destino: ignorado"
            # Default IN_TRANSIT state so the transition below actually runs.
            matches = [Package(pickup_point=point, order_id=parsed.order_id or "")]
        at_shop = False
        for pkg in matches:
            if _RANK[pkg.state] >= _RANK[Package.State.DELIVERED]:
                continue  # already terminal; a re-forward must not reopen it
            if point is not None:
                pkg.pickup_point = point
            # An Amazon order sent to Pepe y Dalda is a home delivery all the
            # way up to here, and then stops being one: the courier hands it
            # over the shop's counter, so what Amazon calls the end of the
            # story is the start of a pickup. Landing it on `delivered` would
            # drop it off the board (terminal, muted 🏠) on the very day it
            # becomes the user's problem — while the shop bills for every day
            # it sits there. So it goes to `awaiting_pickup` instead, with no
            # deadline, exactly like one of the shop's own notices: teal chip
            # walking forward on today with its day count, Monday warning,
            # and the "Ya lo he recogido" button as the only way to close it
            # (no further email is coming — Amazon's lifecycle ended here).
            to_shop = pkg.pickup_point.kind == PickupPoint.Kind.PEPE_Y_DALDA
            at_shop = at_shop or to_shop
            pkg.state = (Package.State.AWAITING_PICKUP if to_shop
                         else Package.State.DELIVERED)
            pkg.actual_arrival = delivered_day
            _fill(pkg, parsed)
            pkg.save()
            # No-ops while it waits at the shop (a review is owed once the
            # package is actually in hand), which is the point: the manual
            # confirmation starts that clock instead, same as it does for a
            # carrier pickup.
            _sync_review_for_package(pkg)
            set_review_due(pkg, delivered_day)
        notes = []
        if at_shop:
            notes.append("Entregado en Pepe y Dalda: pendiente de recoger")
        if len(matches) > 1:
            notes.append(f"Entrega consolidada: {len(matches)} paquetes actualizados")
        return matches[0], " · ".join(notes)

    if kind == EmailKind.NO_LONGER_AVAILABLE:
        # The misleading one: the package usually is still there. Record only.
        matches = _find_packages(parsed)
        pkg = matches[0] if matches else None
        return pkg, "Aviso de devolución registrado; sin cambios (correo engañoso)"

    if kind == EmailKind.PICKUP_REMINDER:
        # A nag that a package is still waiting: the deadline and everything
        # else came from the original "listo para recogida". Record only —
        # re-dating or re-opening from a reminder would be wrong.
        matches = _find_packages(parsed)
        pkg = matches[0] if matches else None
        return pkg, "Recordatorio de recogida: sin cambios"

    if kind == EmailKind.CANCELLED:
        matches = _find_packages(parsed)
        cancelled_day = sent_on or timezone.localdate()
        if not matches:
            if point is None:
                point = PickupPoint.objects.filter(kind=PickupPoint.Kind.HOME).first()
                if not point:
                    point = PickupPoint.objects.create(name="Cancelado", kind=PickupPoint.Kind.HOME)
            pkg = Package(
                pickup_point=point,
                order_id=parsed.order_id or "",
                state=Package.State.CANCELLED,
                cancelled_on=cancelled_day,
            )
            _fill(pkg, parsed)
            pkg.save()
            return pkg, "Pedido cancelado (nuevo registro)"

        for pkg in matches:
            pkg.state = Package.State.CANCELLED
            pkg.cancelled_on = cancelled_day
            _fill(pkg, parsed)
            pkg.save()
            review = getattr(pkg, "review", None)
            if review is not None and review.status == Review.Status.PENDING:
                review.delete()
        return matches[0], "Pedido cancelado"

    if kind == EmailKind.REVIEW_PUBLISHED:
        return _apply_review_published(parsed, sent_on)

    return None, f"Sin regla para {kind.value}"  # unreachable; belt and braces


def _reparse(record, raw):
    """Parse `raw` and apply it onto `record`, clearing any earlier error.

    Shared by first-time ingestion and reprocessing (below). A crash or a
    ParseError is captured on the record — never raised — so one bad email
    never drops or aborts a batch. The caller saves the record.
    """
    record.parse_error = ""
    try:
        parsed = parse_email(raw)
        record.kind = parsed.kind.value
        if parsed.sent_at:
            record.received_at = timezone.make_aware(
                parsed.sent_at, timezone.get_default_timezone()
            )
        with transaction.atomic():
            package, note = _apply(parsed)
        record.package = package
        record.note = note
        record.processed = True
    except ParseError as exc:
        record.parse_error = str(exc)
    except Exception as exc:  # a crash is still never a dropped email
        record.parse_error = f"{type(exc).__name__}: {exc}"


def process_message(raw):
    """One raw RFC822 message (bytes) through the whole pipeline.

    Returns (RawEmail, Outcome): see Outcome for what each one means.
    """
    msg = message_from_bytes(raw, policy=policy.default)
    message_id = (msg.get("Message-ID") or "").strip()
    if not message_id:
        message_id = "sha256:" + hashlib.sha256(raw).hexdigest()
    existing = RawEmail.objects.filter(message_id=message_id).first()
    if existing is not None:
        if not existing.parse_error:
            return existing, Outcome.KNOWN  # applied already; never twice
        # A stored *failure*, on the other hand, is worth another go. It
        # applied no state — a ParseError is raised before `_apply` ever runs,
        # and a crash inside it is rolled back by the atomic block — so
        # re-parsing is not "applying it twice", it's applying it for the
        # first time, with whatever the parser has learned since. That is what
        # makes a parser fix reach history on its own: the worker's next sweep
        # (or the topbar's ⟳) picks it up, instead of leaving it stuck behind
        # the red banner until someone remembers `manage.py reprocess`.
        _reparse(existing, raw)
        existing.save()
        # Still broken ⇒ KNOWN, deliberately: a permanently unparseable email
        # would otherwise shout the same warning into the audit trail every
        # ten minutes, forever. It was logged loudly once, when it first
        # failed, and the red banner keeps standing.
        return existing, Outcome.FIXED if existing.processed else Outcome.KNOWN

    received_at = None
    if msg.get("Date"):
        try:
            received_at = parsedate_to_datetime(msg["Date"])
        except ValueError:
            pass
        if received_at is not None and timezone.is_naive(received_at):
            received_at = timezone.make_aware(received_at)
    try:
        record = RawEmail.objects.create(  # stored before parsing, always
            message_id=message_id,
            subject=(msg.get("Subject") or "")[:255],
            received_at=received_at,
            raw=raw.decode("utf-8", "replace"),
        )
    except IntegrityError:
        # Another sweep stored this same Message-ID between the check above
        # and this insert — two scanners can overlap now that the web has a
        # "procesar ahora" button (scan_now) beside the worker's loop. The
        # row belongs to whoever created it: bail out here, *before* parsing,
        # so the email is never applied twice (a Pepe y Dalda notice, which
        # matches on nothing and always creates a row, would otherwise
        # duplicate).
        existing = RawEmail.objects.filter(message_id=message_id).first()
        if existing is None:  # not the race, then: a real constraint problem
            raise
        return existing, Outcome.KNOWN
    _reparse(record, raw)
    record.save()
    return record, Outcome.NEW


def reprocess_failures():
    """Re-parse every stored RawEmail whose parse previously failed.

    The inbox scan is idempotent by Message-ID, so an email that failed to
    parse once is never retried on later sweeps — even after the parser learns
    its template. This reaches those stuck failures and re-parses them from the
    stored raw bytes (no IMAP, no re-forwarding). A failure applied no state, so
    re-parsing is safe; anything that now parses becomes `processed`, clears its
    red banner, and gets swept from the inbox by the next normal `ingest` run.

    Returns (total, fixed): how many failures were seen, how many now parse.
    """
    failures = list(RawEmail.objects.exclude(parse_error=""))
    fixed = 0
    for record in failures:
        _reparse(record, record.raw.encode("utf-8", "replace"))
        record.save()
        if record.parse_error:
            logger.info("AÚN SIN PARSEAR %r → %s",
                        record.subject[:70], record.parse_error)
        else:
            fixed += 1
            detail = f" · {record.note}" if record.note else ""
            logger.info("REPROCESADO %r → %s%s",
                        record.subject[:70], record.kind or "?", detail)
    logger.info("Reproceso completado: %d fallo(s), %d resuelto(s)",
                len(failures), fixed)
    return len(failures), fixed


def backfill_reviews():
    """One-off: bring `reviews.Review` up to date with everything that
    predates these hooks (2026-07-23) — real packages and successfully
    processed `review_published` RawEmails with nothing to show for them,
    since the old handler for that kind was a no-op. `reprocess_failures()`
    never reaches these: they have no `parse_error`, they parsed fine, they
    just did nothing. Two passes, both idempotent — safe to run more than
    once if new Vine packages or review emails show up before the next
    normal ingest sweep reaches them on its own:

    1. Every already-Vine package with no Review yet gets one (the historical
       backfill remains intentionally limited to Vine packages), `due_on`
       backfilled too if it's already past pickup (`set_review_due`'s rule,
       applied retroactively).
    2. Every stored `review_published` RawEmail that parsed without error
       gets replayed through `_apply` — `_apply_review_published`'s
       `review_id` guard keeps a second run from ever duplicating one.

    Returns {"packages": n, "emails": n} for the command to report.
    """
    backfilled = 0
    for pkg in Package.objects.filter(
        is_vine=True,
        review__isnull=True,
        state__in=[Package.State.PICKED_UP, Package.State.DELIVERED],
    ):
        due_on = (pkg.received_on + timedelta(days=14)) if pkg.received_on else None
        review = Review.objects.create(
            package=pkg,
            product_title=pkg.description or f"Paquete #{pkg.pk}",
            asin=pkg.asin,
            due_on=due_on,
        )
        backfilled += 1
        logger.info("BACKFILL reseña pendiente ← %r", pkg.description or f"Paquete #{pkg.pk}")

    replayed = 0
    emails = RawEmail.objects.filter(kind=EmailKind.REVIEW_PUBLISHED.value, parse_error="")
    for record in emails:
        parsed = parse_email(record.raw.encode("utf-8", "replace"))
        with transaction.atomic():
            _, note = _apply(parsed)
        record.note = note
        record.save(update_fields=["note"])
        replayed += 1
        logger.info("BACKFILL %r → %s", record.subject[:70], note)

    logger.info("Backfill de reseñas completado: %d paquete(s) Vine, %d email(s) reproducido(s)",
                backfilled, replayed)
    return {"packages": backfilled, "emails": replayed}


def _default_connection():
    # A 30 s socket timeout so a stuck mailbox raises instead of hanging the
    # worker silently — a hang would look like "colgado" in the logs.
    return imaplib.IMAP4_SSL(settings.GMAIL_IMAP_HOST, timeout=30)


def _trash(conn, uid, record, stats):
    """Move a processed email to Gmail's Trash via the locale-independent
    X-GM-LABELS extension (adding \\Trash removes it from the inbox). Wrapped
    so a mailbox hiccup logs and continues — trashing must never lose data,
    and the raw email is already saved either way."""
    try:
        status, _ = conn.uid("STORE", uid, "+X-GM-LABELS", "\\Trash")
    except Exception:
        logger.exception("No se pudo mover a la papelera: %r", record.subject)
        return
    if status == "OK":
        stats["trashed"] += 1
        logger.info("Papelera ← %r", record.subject)
    else:
        logger.warning("Papelera rechazada (%s): %r", status, record.subject)


def scan_inbox(connection_factory=_default_connection):
    """Sweep the whole INBOX once and ingest anything new.

    New mail is detected by Message-ID against the database, never by IMAP
    flags. With GMAIL_TRASH_PROCESSED on, processed emails are moved to Trash
    (failures stay put); otherwise the mailbox is opened read-only and left
    untouched. Failures no longer in the inbox are dismissed. Every action is
    logged with a timestamp.
    """
    if not (settings.GMAIL_IMAP_USER and settings.GMAIL_IMAP_APP_PASSWORD):
        raise RuntimeError("GMAIL_IMAP_USER / GMAIL_IMAP_APP_PASSWORD are not set.")

    trash = settings.GMAIL_TRASH_PROCESSED
    stats = {"messages": 0, "new": 0, "fixed": 0, "failed": 0, "trashed": 0,
             "dismissed": 0, "restored": 0}
    seen = set()
    started = timezone.now()
    with connection_factory() as conn:
        conn.login(settings.GMAIL_IMAP_USER, settings.GMAIL_IMAP_APP_PASSWORD)
        status, _ = conn.select("INBOX", readonly=not trash)
        if status != "OK":
            raise RuntimeError("Could not open INBOX")
        status, data = conn.uid("search", None, "ALL")
        if status != "OK":
            raise RuntimeError("UID SEARCH failed")
        uids = data[0].split()
        logger.info(
            "INBOX abierta (%s): %d mensaje(s)",
            "lectura/escritura, papelera activa" if trash else "solo lectura",
            len(uids),
        )
        for uid in uids:
            # PEEK so reading a message never flips its \Seen flag; the only
            # deliberate mailbox change is the Trash move below.
            status, msg_data = conn.uid("fetch", uid, "(BODY.PEEK[])")
            if status != "OK" or not msg_data or msg_data[0] is None:
                logger.warning("UID %s: fetch falló, se omite", uid.decode())
                stats["failed"] += 1
                continue
            stats["messages"] += 1
            record, outcome = process_message(msg_data[0][1])
            seen.add(record.message_id)
            when = timezone.localtime(record.received_at).strftime("%d %b %H:%M") \
                if record.received_at else "fecha ?"
            if outcome == Outcome.NEW and record.parse_error:
                stats["failed"] += 1
                logger.warning(
                    "SIN PARSEAR [%s] %r → %s (se deja en la bandeja)",
                    when, record.subject[:70], record.parse_error,
                )
            elif outcome in (Outcome.NEW, Outcome.FIXED):
                stats["new" if outcome == Outcome.NEW else "fixed"] += 1
                detail = f" · {record.note}" if record.note else ""
                logger.info(
                    "%s [%s] %r → %s%s",
                    "PROCESADO" if outcome == Outcome.NEW else "REPROCESADO",
                    when, record.subject[:70], record.kind or "?", detail,
                )
            else:
                logger.debug("Ya en base de datos: %r", record.subject[:70])
            if trash and record.processed:
                _trash(conn, uid, record, stats)
    # Only after reading every message: an unfetched one is not a removed one.
    if stats["messages"] == len(uids):
        failures = RawEmail.objects.exclude(parse_error="")
        stats["restored"] = failures.filter(
            message_id__in=seen, dismissed=True).update(dismissed=False)
        # created_at guard: an overlapping sweep may store mail newer than our search.
        stats["dismissed"] = failures.filter(
            dismissed=False, created_at__lt=started,
        ).exclude(message_id__in=seen).update(dismissed=True)
        if stats["dismissed"] or stats["restored"]:
            logger.info("Avisos: %d descartado(s) al salir de la bandeja, %d recuperado(s)",
                        stats["dismissed"], stats["restored"])
    logger.info(
        "Escaneo completado: %d en bandeja, %d nuevos, %d reprocesados, "
        "%d sin parsear, %d a papelera",
        len(uids), stats["new"], stats["fixed"], stats["failed"], stats["trashed"],
    )
    return stats


# A manual sweep runs inside a web request, so it gets a tighter socket
# timeout than the worker's 30 s: gunicorn kills a request at 30 s, and a
# mailbox that won't answer should come back as a "no se pudo leer el buzón"
# pill in the topbar, not as a killed worker and a 502.
MANUAL_SCAN_TIMEOUT = 12


def scan_now():
    """One sweep on demand, from the topbar's "procesar ahora" button.

    Exactly the worker's `scan_inbox` — same Trash policy, same idempotency by
    Message-ID — so pressing the button while the loop happens to be mid-sweep
    is harmless: whichever gets to an email first stores it, the other skips
    it (see the IntegrityError guard in process_message for the same-instant
    case). Only the socket timeout differs, plus the log line that marks who
    asked: this one lands in `docker logs harvest-web`, not in the worker's.
    """
    logger.info("Escaneo manual solicitado desde la web")
    return scan_inbox(lambda: imaplib.IMAP4_SSL(
        settings.GMAIL_IMAP_HOST, timeout=MANUAL_SCAN_TIMEOUT))
