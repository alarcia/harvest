"""Parser regression net: every fixture is a real Amazon.es email.

The .eml files under tests/fixtures/ are the archetypes of every known
communication, dumped read-only from the dedicated inbox (`imap_dump`). The
day Amazon changes a template, these tests are what says which extraction
broke — keep one fixture per template, and add one whenever a new template
shows up.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from unittest import SkipTest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from reviews.models import Review

from .ingest import (
    MANUAL_SCAN_TIMEOUT,
    Outcome,
    _sync_review_for_package,
    backfill_reviews,
    process_message,
    reprocess_failures,
    scan_inbox,
    scan_now,
)
from .models import Config, Package, PickupPoint, RawEmail, normalize_maps_url
from .parser import EmailKind, ParseError, _resolve_date, parse_email
from .views import _estimate_line, _estimate_note, _marks

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def fixture(name):
    # The .eml files are gitignored (personal data), so a checkout without any
    # (the deploy's CI run, a fresh clone) skips the tests built on them. One
    # missing from a folder that holds the rest is still an error.
    if not any(FIXTURES.glob("*.eml")):
        raise SkipTest("no .eml fixtures in this checkout")
    return (FIXTURES / name).read_bytes()


_PEPE_SIGNATURE = ("Juguetes Pepe y Dalda // c/Regència d'Urgell, 17 "
                   "// La Seu d'Urgell")


def _pepe_email(subject, body_line, *, forwarded=True,
                to="Javier Alarcia <javier@example.invalid>",
                signature=_PEPE_SIGNATURE):
    """A Pepe y Dalda notice, shaped like the real one (fixture 142).

    Only one real sample exists so far — a letter, hand-forwarded, addressed
    with "para ti" — so the variations the user says are coming (parcels,
    ones for his wife) and the automatic-forward shape are synthesized from
    that template rather than guessed at when they arrive. `forwarded` draws
    the Gmail quote block a hand-forward carries; without it the message is
    what the automatic forwarding delivers: original headers, no block.
    """
    msg = EmailMessage()
    msg["Subject"] = f"Fwd: {subject}" if forwarded else subject
    msg["Message-ID"] = f"<pepe-{abs(hash((subject, body_line, to)))}@example.com>"
    msg["To"] = "Viner Harvest <viner2552@gmail.com>" if forwarded else to
    # The forward's own date: two days after the shop sent it, which is
    # exactly why the block below has to win over this header.
    msg["Date"] = ("Sat, 25 Jul 2026 15:35:08 +0200" if forwarded
                   else "Thu, 23 Jul 2026 17:46:00 +0200")
    block = (
        "<div>---------- Forwarded message ---------</div>"
        "<div class='gmail_attr'>De: <strong>Pepe y Dalda</strong> "
        "&lt;pepeydalda@gmail.com&gt;<br>"
        "Date: jue, 23 jul 2026 a las 17:46<br>"
        f"Subject: {subject}<br>"
        f"To: {to.replace('<', '&lt;').replace('>', '&gt;')}<br></div>"
    ) if forwarded else ""
    msg.set_content(
        f"<div>{block}<div><div>{body_line}</div>"
        "<div>(Os recordamos el PAGO EN EFECTIVO al recoger los paquetes)</div>"
        f"<div><b>{signature.split('//')[0].strip()}</b>"
        f"<font> // {' // '.join(signature.split('//')[1:]).strip()}</font></div>"
        "<div>Horario:</div><div>Lunes cerrado.</div></div></div>",
        subtype="html",
    )
    return msg.as_bytes()


def _amazon_email(headline, destination, *, subject=None,
                  order_id="404-9182736-4501122", arrives="Llega el lunes",
                  total="0.00", item="ONES Funda Magnética para Galaxy S26",
                  asin="B0F1PEPE01", extra_items=(), shipment_id=None,
                  sent="Mon, 27 Jul 2026 09:00:00 +0200"):
    """One Amazon lifecycle email, shaped like the real ones (fixtures
    006/007/021): the headline that names the template, the arrival line, the
    destination line right above "Pedido n.º", the item anchor and the total.

    Synthesized rather than dumped because the case it exists for — an order
    addressed to Pepe y Dalda's counter — has no fixture yet: the destination
    line is the only thing that says a package went there, and waiting for
    one to arrive in production is exactly how it would go unnoticed. Every
    field a real email carries is in the same shape here, so the parser reads
    it the same way; only the destination varies between tests.

    `extra_items` — (title, asin) pairs — puts more products in the same
    email, which is what makes an order too big to be Vine; `arrives=None`
    drops the arrival line, as the payment-review template does.
    """
    msg = EmailMessage()
    msg["Subject"] = subject or headline
    msg["Message-ID"] = f"<amz-{abs(hash((headline, destination, order_id, sent)))}@example.com>"
    msg["To"] = "Viner Harvest <viner2552@gmail.com>"
    msg["Date"] = sent
    body = [f"<div>{headline}</div>"]
    if arrives:
        body.append(f"<div>{arrives}</div>")
    body.append(f"<div>{destination}</div>")
    body.append(f"<div>Pedido n.º</div><div>{order_id}</div>")
    for title, item_asin in ((item, asin), *extra_items):
        body.append(
            f'<a href="https://www.amazon.es/dp/{item_asin}/ref=fed_asin_title">'
            f'<img src="https://m.media-amazon.com/images/I/x.jpg" alt="{title}"></a>'
        )
    if shipment_id:
        body.append(
            f'<a href="https://www.amazon.es/progress-tracker/package?_encoding=UTF8&amp;orderId={order_id}&amp;packageIndex=0&amp;shipmentId={shipment_id}">Seguimiento</a>'
        )
    if total is not None:
        body.append(f"<div>Total {total} €</div>")
    msg.set_content(f"<div>{''.join(body)}</div>", subtype="html")
    return msg.as_bytes()


def _tu_opinion_email(message_id):
    """Build a synthetic 'Tu opinión ya está publicada' review notification."""
    msg = EmailMessage()
    msg["Subject"] = "Fwd: Gracias por tu opinión sobre Producto de prueba... en Amazon"
    msg["Message-ID"] = message_id
    msg.set_content(
        "<p>Tu opinión ya está publicada</p>"
        '<a href="https://www.amazon.es/gp/r.html?M=urn:rtn:msg:20261128230940'
        '&U=https%3A%2F%2Fwww.amazon.es%2Fdp%2FB0NEWPROD1%2Fref%3Dcm_rv_eml_rv0_dp">'
        '<img alt="Producto de prueba" src="https://example.com/p.jpg"></a>'
        '<img src="https://example.com/star_lightmode_5.png">'
        "<p>Tu opinión</p>"
        "<p>Muy buen producto</p>"
        "<p>Cumple perfectamente y tiene buen acabado...</p>"
        '<a href="https://www.amazon.es/gp/f.html?M=urn:rtn:msg:20261128230940'
        '&U=https%3A%2F%2Fwww.amazon.es%2Freview%2FRNEWREVIEW123%2Fref%3Dcm_rv_eml_rv0_rv">'
        "Ver tu opinión completa</a>"
        '<a href="https://www.amazon.es/review/review-your-purchases?asins=B0OTHER999">'
        '<img alt="Otro producto" src="https://example.com/other.jpg"></a>'
        "<p>Amazon.es es un nombre comercial muy largo que no debe entrar en el extracto.</p>",
        subtype="html",
    )
    return msg.as_bytes()


# How Amazon renders a saved address: a label the user chose, then the town
# and the province ("Rosa - Can Salgot (lliça D'amunt), Barcelona"). The
# shop's is the same shape with its street in it — the only tell that the
# parcel is going to a counter and not to somebody's door.
_PEPE_DESTINATION = "Javier - c/Regència d'Urgell, 17, La Seu d'Urgell"
_HOME_DESTINATION = "Rosa - Can Salgot (lliça D'amunt), Barcelona"


class FakeIMAP:
    """Enough of imaplib.IMAP4_SSL to drive scan_inbox in tests. Records
    STORE calls so a test can assert exactly which UIDs were trashed."""

    def __init__(self, messages):
        self.messages = dict(messages)  # {uid:int -> raw:bytes}
        self.stored = []  # [(uid:int, item:str, value:str)]
        self.readonly = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        return ("OK", [b""])

    def select(self, mailbox, readonly=False):
        self.readonly = readonly
        return ("OK", [str(len(self.messages)).encode()])

    def uid(self, command, *args):
        cmd = command.upper()
        if cmd == "SEARCH":
            return ("OK", [b" ".join(str(u).encode() for u in self.messages)])
        if cmd == "FETCH":
            uid = int(args[0])
            return ("OK", [(b"1 (BODY[] {})", self.messages[uid])])
        if cmd == "STORE":
            self.stored.append((int(args[0]), args[1], args[2]))
            return ("OK", [b""])
        return ("OK", [b""])


class ParseEmailTests(SimpleTestCase):
    def test_ordered(self):
        parsed = parse_email(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        self.assertEqual(parsed.kind, EmailKind.ORDERED)
        self.assertEqual(parsed.order_id, "403-0477954-5913111")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 1))
        # "Llega el lunes", sent Wednesday July 1st -> Monday July 6th.
        self.assertEqual(parsed.estimated_arrival, date(2026, 7, 6))
        self.assertEqual(parsed.total, Decimal("0.00"))
        self.assertEqual(parsed.asin, "B0GXK1FPTY")
        self.assertTrue(
            parsed.item_title.startswith("Cargador Inalámbrico Magnético 25W")
        )
        self.assertTrue(
            parsed.pickup_location.startswith("Amazon Counter - Les Mesures")
        )
        self.assertTrue(parsed.subject.startswith("Pedido:"))  # "Fwd: " stripped

    def test_shipped(self):
        parsed = parse_email(fixture("007-fwd-enviado-cargador-inalambrico.eml"))
        self.assertEqual(parsed.kind, EmailKind.SHIPPED)
        self.assertEqual(parsed.order_id, "403-0477954-5913111")
        self.assertEqual(parsed.shipment_id, "TnzBz0Vk4")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 2))
        self.assertEqual(parsed.estimated_arrival, date(2026, 7, 6))
        self.assertEqual(parsed.total, Decimal("0.00"))

    def test_ready_for_pickup(self):
        parsed = parse_email(
            fixture("008-fwd-paquete-listo-para-recogida-recoger-en-amazon-counter-le.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.READY_FOR_PICKUP)
        self.assertEqual(parsed.order_id, "403-0477954-5913111")
        self.assertEqual(parsed.shipment_id, "TnzBz0Vk4")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 6))
        # "Recoge antes del 13 de julio" -> the literal "antes del" day; the
        # calendar derives the last safe day (the 12th) itself.
        self.assertEqual(parsed.pickup_before, date(2026, 7, 13))
        self.assertEqual(parsed.pickup_code, "376126")
        self.assertIn("Les Mesures", parsed.pickup_location)
        self.assertTrue(
            parsed.barcode_url.startswith(
                "https://m.media-amazon.com/images/G/01/barcodes/"
            )
        )

    def test_picked_up(self):
        parsed = parse_email(
            fixture("009-fwd-se-ha-recogido-cargador-inalambrico-magnetico-25w-con-us.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.PICKED_UP)
        self.assertEqual(parsed.order_id, "403-0477954-5913111")
        # "Recogido hoy", sent July 8th.
        self.assertEqual(parsed.picked_up_on, date(2026, 7, 8))

    def test_review_published(self):
        parsed = parse_email(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.REVIEW_PUBLISHED)
        self.assertEqual(parsed.asin, "B0GXK1FPTY")
        self.assertEqual(parsed.review_id, "R1IUNF3PY66WHI")

    def test_review_published_new_template_fixture(self):
        parsed = parse_email(
            fixture("1070-fwd-gracias-por-tu-opinion-sobre-4-pares-calcetines-navid-en.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.REVIEW_PUBLISHED)
        self.assertEqual(parsed.asin, "B0HGLK7P93")
        self.assertEqual(parsed.review_id, "RRS4Z72R0KCN1")
        self.assertEqual(parsed.review_headline, "Bonitos y buen detalle para regalar")
        self.assertEqual(parsed.review_rating, 4)
        self.assertTrue(parsed.review_excerpt.endswith("y siempre..."))

    def test_review_published_tu_opinion_template(self):
        parsed = parse_email(_tu_opinion_email("<review-tu-opinion@example.com>"))
        self.assertEqual(parsed.kind, EmailKind.REVIEW_PUBLISHED)
        self.assertEqual(len(parsed.items), 1)
        self.assertEqual(parsed.asin, "B0NEWPROD1")
        self.assertEqual(parsed.item_title, "Producto de prueba")
        self.assertEqual(parsed.review_id, "RNEWREVIEW123")
        self.assertEqual(parsed.review_headline, "Muy buen producto")
        self.assertEqual(parsed.review_rating, 5)
        self.assertEqual(parsed.review_excerpt, "Cumple perfectamente y tiene buen acabado...")

    def test_no_longer_available(self):
        parsed = parse_email(
            fixture("011-fwd-ya-no-esta-disponible-para-su-recogida-lvjkes-bolso-band.eml")
        )
        # The misleading one: parsed and recognized, but ingestion must never
        # auto-expire or mark returned on it (the package is usually still there).
        self.assertEqual(parsed.kind, EmailKind.NO_LONGER_AVAILABLE)
        self.assertEqual(parsed.order_id, "403-2373187-4267548")
        self.assertEqual(parsed.shipment_id, "TnVb0WV5H")

    def test_cancelled_email(self):
        eml = _amazon_email(
            "Tu producto se ha cancelado",
            "Amazon Counter - Les Mesures",
            subject="Producto cancelado para tu Amazon.es pedido n.º 404-9182736-4501122",
            order_id="404-9182736-4501122",
            arrives=None,
            total=None,
        )
        parsed = parse_email(eml)
        self.assertEqual(parsed.kind, EmailKind.CANCELLED)
        self.assertEqual(parsed.order_id, "404-9182736-4501122")

    def test_out_for_delivery(self):
        parsed = parse_email(
            fixture("012-fwd-llega-hoy-necesitas-una-contrasena-temporal-para-tu-entr.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.OUT_FOR_DELIVERY)
        self.assertEqual(parsed.order_id, "403-4159988-6701146")
        # "Llega hoy", sent May 12th.
        self.assertEqual(parsed.estimated_arrival, date(2026, 5, 12))
        self.assertEqual(parsed.temp_password, "273030")
        # A home delivery, not a pickup point — the destination line still
        # lands in pickup_location; whether it becomes a row is ingestion's call.
        self.assertIsNotNone(parsed.pickup_location)
        self.assertFalse(parsed.pickup_location.startswith("Amazon"))

    def test_out_for_delivery_subject_matches(self):
        eml = (
            b"From: auto-confirm@amazon.es\r\n"
            b"Subject: En reparto: Auriculares Bluetooth\r\n"
            b"Message-ID: <test-out-1@amazon.es>\r\n"
            b"Date: Wed, 14 Oct 2026 09:00:00 +0200\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n\r\n"
            b"<html><body><p>Pedido n. 403-1111111-1111111</p>"
            b"<p>Llega hoy</p></body></html>"
        )
        parsed = parse_email(eml)
        self.assertEqual(parsed.kind, EmailKind.OUT_FOR_DELIVERY)

    def test_ordered_paid_to_locker(self):
        # A non-Vine purchase — and its email *still* prints "Total 0.00€"
        # (settled with gift balance?), so the total alone can't prove Vine.
        parsed = parse_email(fixture("016-fwd-pedido-intex-64761-colchon.eml"))
        self.assertEqual(parsed.kind, EmailKind.ORDERED)
        self.assertEqual(parsed.order_id, "408-3509044-1782749")
        self.assertEqual(parsed.sent_at.date(), date(2026, 6, 20))
        # "Llega mañana", sent June 20th.
        self.assertEqual(parsed.estimated_arrival, date(2026, 6, 21))
        self.assertEqual(parsed.total, Decimal("0.00"))
        self.assertTrue(
            parsed.pickup_location.startswith("Amazon Locker - plato")
        )
        self.assertEqual(len(parsed.items), 1)
        self.assertEqual(parsed.asin, "B07XQNPKPB")
        self.assertEqual(
            parsed.image_url,
            "https://m.media-amazon.com/images/I/61LHU0-P3OL._SS90_.jpg",
        )

    def test_ordered_several_items_held_for_payment(self):
        # A new shape of "Pedido" (fixture 180, real): two products in one
        # order, and **no arrival line at all** — Amazon is holding it until
        # the payment goes through, so it promises no day. The order still has
        # to be recorded; the date arrives with the "Enviado" later.
        parsed = parse_email(
            fixture("180-fwd-pedido-amazon-basics-almohadillas-y-1-productos-mas.eml"))
        self.assertEqual(parsed.kind, EmailKind.ORDERED)
        self.assertEqual(parsed.order_id, "405-4911339-6273128")
        self.assertTrue(parsed.payment_review)
        self.assertIsNone(parsed.estimated_arrival)
        self.assertEqual(len(parsed.items), 2)
        self.assertEqual(parsed.total, Decimal("40.48"))

    def test_split_venue_line_is_rejoined(self):
        # That same template breaks the venue across three lines ("Amazon
        # Counter - Les Mesures," / "AVDA SALORIA, 30" / "BAJO, LA SEU
        # D´URGELL, 25700"). Rejoined, it is the exact string every other
        # template prints in one — prefix and postal code included, which is
        # what keeps it from being read as somebody's home address.
        split = parse_email(
            fixture("180-fwd-pedido-amazon-basics-almohadillas-y-1-productos-mas.eml"))
        whole = parse_email(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        self.assertEqual(split.pickup_location, whole.pickup_location)

    def test_dateless_order_without_payment_review_fails_loudly(self):
        # The waiver covers the one case Amazon explains in the email. A
        # "Pedido" that simply stopped printing "Llega el …" is a template
        # change and has to keep tripping the red banner.
        with self.assertRaisesMessage(ParseError, "estimated_arrival"):
            parse_email(_amazon_email("¡Gracias por tu pedido!",
                                      _HOME_DESTINATION, arrives=None))

    def test_send_time_is_read_in_local_time(self):
        # Amazon stamps its tracking token in UTC and every day Harvest paints
        # is local. This order was placed at 00:49 Madrid time — 22:49 UTC the
        # day before — so reading the token literally would date it to the 29th.
        parsed = parse_email(
            fixture("180-fwd-pedido-amazon-basics-almohadillas-y-1-productos-mas.eml"))
        self.assertEqual(parsed.sent_at, datetime(2026, 7, 30, 0, 49, 26))

    def test_ordered_arrival_window(self):
        # Newer Pedido template gives a delivery window instead of a single
        # day: "Llegada entre el 24 de julio y el 28 de julio". The start is
        # the estimate proper; the end rides alongside it so the card can word
        # the window instead of pretending the first day was a promise.
        parsed = parse_email(
            fixture("023-fwd-pedido-veebmys-correa-movil-llegada-entre-fechas.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.ORDERED)
        self.assertEqual(parsed.order_id, "404-4372144-5150738")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 20))
        self.assertEqual(parsed.estimated_arrival, date(2026, 7, 24))
        self.assertEqual(parsed.estimated_arrival_end, date(2026, 7, 28))
        self.assertTrue(
            parsed.pickup_location.startswith("Amazon Counter - Les Mesures")
        )

    def test_single_day_arrival_has_no_window(self):
        # The common template names one day: nothing to word as a range, so
        # the end stays None rather than echoing the start.
        parsed = parse_email(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        self.assertEqual(parsed.estimated_arrival, date(2026, 7, 6))
        self.assertIsNone(parsed.estimated_arrival_end)

    def test_arrival_window_end_resolves_against_its_start(self):
        # A window may cross a month — or the new year. Resolving its end
        # against the email's send time would put "3 de enero" back in the
        # year the window began; anchoring it to the start can't.
        sent = datetime(2026, 12, 28, 9, 0)
        self.assertEqual(_resolve_date("30 de diciembre", sent), date(2026, 12, 30))
        self.assertEqual(
            _resolve_date("3 de enero", date(2026, 12, 30)), date(2027, 1, 3)
        )

    def test_ready_for_pickup_locker_consolidated(self):
        # One locker slot, two items, and two order numbers: the body says
        # "Pedido n.º 407-..." while the links reference 404-....
        parsed = parse_email(
            fixture("017-fwd-paquete-listo-para-recogida-recoger-en-amazon-locker-ceb.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.READY_FOR_PICKUP)
        self.assertEqual(parsed.order_id, "407-2753653-0825928")
        self.assertEqual(
            parsed.order_ids,
            frozenset({"407-2753653-0825928", "404-1931433-1428321"}),
        )
        self.assertEqual(parsed.shipment_id, "TnnxzlRZ9")
        self.assertEqual(parsed.pickup_before, date(2026, 7, 16))
        self.assertEqual(parsed.pickup_code, "488940")
        self.assertTrue(
            parsed.pickup_location.startswith("Amazon Locker - cebolla")
        )
        self.assertEqual(
            [item.title[:14] for item in parsed.items],
            ["Bonsenkitchen ", "XOKUWU Funda c"],
        )
        self.assertTrue(
            parsed.barcode_url.startswith(
                "https://m.media-amazon.com/images/G/01/barcodes/"
            )
        )

    def test_shipped_paid_order_reveals_real_price(self):
        # The colchón's *Enviado* email is the first to print the real amount
        # (its Pedido, fixture 016, said 0.00€) — this is what refutes Vine.
        parsed = parse_email(fixture("019-fwd-enviado-intex-64761-colchon.eml"))
        self.assertEqual(parsed.kind, EmailKind.SHIPPED)
        self.assertEqual(parsed.order_id, "408-3509044-1782749")
        self.assertEqual(parsed.total, Decimal("19.98"))
        self.assertEqual(parsed.shipment_id, "TgvslGX9H")

    def test_shipped_vine_with_eu_import_surcharge(self):
        # A Vine item from a seller outside the EU: the Pedido printed 0.00€,
        # the Enviado prints the bare import surcharge (3.63€) — still free
        # in the sense that matters, still owes a review. See Config.means_vine.
        parsed = parse_email(
            fixture("106-enviado-ones-funda-magnetica-para-galaxy-s26-recargo-ue.eml"))
        self.assertEqual(parsed.kind, EmailKind.SHIPPED)
        self.assertEqual(parsed.order_id, "404-2171566-7826720")
        self.assertEqual(parsed.total, Decimal("3.63"))

    def test_picked_up_multi_product(self):
        # "Se han recogido 4 productos": same body headline as the single
        # case, but names only one order though four were handed over.
        parsed = parse_email(fixture("018-fwd-se-han-recogido-4-productos.eml"))
        self.assertEqual(parsed.kind, EmailKind.PICKED_UP)
        self.assertEqual(parsed.order_id, "404-5168905-2457920")
        self.assertEqual(parsed.picked_up_on, date(2026, 7, 4))
        self.assertIn("Les Mesures", parsed.pickup_location)

    def test_shipped_home_delivery(self):
        # Real auto-forwarded email (no "Fwd:"): shipped to a home address,
        # not an Amazon pickup point.
        parsed = parse_email(fixture("020-enviado-kalvica-11-pares-pendientes.eml"))
        self.assertEqual(parsed.kind, EmailKind.SHIPPED)
        self.assertEqual(parsed.order_id, "404-5385257-6763515")
        # Destination is a home address, not an Amazon pickup point.
        self.assertIsNotNone(parsed.pickup_location)
        self.assertFalse(parsed.pickup_location.startswith("Amazon"))
        # "Llega el viernes", sent 2026-07-13 (Monday) -> Friday the 17th.
        self.assertEqual(parsed.estimated_arrival, date(2026, 7, 17))

    def test_delivered_home(self):
        # Real "Entregado" email: "¡Tu paquete se ha entregado!" to a home
        # address — the terminal state for home deliveries. Confirms the
        # DELIVERED headline that was previously only inferred.
        parsed = parse_email(
            fixture("021-fwd-entregado-1-producto-n-o-de-pedido-404-7963783-4668345.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.DELIVERED)
        self.assertEqual(parsed.order_id, "404-7963783-4668345")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 13))  # "Entregado hoy"
        # Delivered to a home address, not an Amazon pickup point.
        self.assertIsNotNone(parsed.pickup_location)
        self.assertFalse(parsed.pickup_location.startswith("Amazon"))

    def test_pickup_reminder(self):
        # "Recordatorio: Paquete en espera de recogida" — a nag that a package
        # is still waiting. Recognized as its own kind so it never trips the
        # unknown-email alarm, and ingestion drives no transition from it.
        parsed = parse_email(
            fixture("022-recordatorio-paquete-en-espera-de-recogida.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.PICKUP_REMINDER)
        self.assertEqual(parsed.order_id, "407-2753653-0825928")

    def test_delivery_attempt_ups(self):
        # "Intento de entrega" — UPS couldn't hand a home delivery over and
        # held it at its own office. The email carries the destination and
        # order/shipment ids but, unlike READY_FOR_PICKUP, neither a deadline
        # nor the office itself — only Amazon's own tracking link (real UPS
        # tracking number is nowhere in the email, confirmed against the raw
        # source; the user reads it off Amazon's own order page by hand).
        parsed = parse_email(
            fixture("107-intento-de-entrega-ones-funda-magnetica-para.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.DELIVERY_ATTEMPT)
        self.assertEqual(parsed.order_id, "404-2171566-7826720")
        self.assertEqual(parsed.shipment_id, "TCl8Nkz09")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 23))
        self.assertIsNone(parsed.pickup_before)
        self.assertIsNone(parsed.pickup_code)
        self.assertFalse(parsed.pickup_location.startswith("Amazon"))
        self.assertTrue(parsed.item_title.startswith("ONES Funda Magnética"))
        self.assertEqual(parsed.asin, "B0GL7ZD86T")

    def test_address_updated(self):
        # "Dirección de envío actualizada": the user re-routed the order on
        # Amazon's site before it shipped. Same body as a Pedido bar the
        # headline — venue line above "Pedido n.º", total, "Llega el …" — and
        # the destination line is the whole news.
        parsed = parse_email(
            fixture("173-direccion-de-envio-actualizada-surphy-correa-cruzada.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.ADDRESS_UPDATED)
        self.assertEqual(parsed.order_id, "404-0161243-5927529")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 31))
        self.assertEqual(
            parsed.pickup_location, "Rosa - Can Salgot (lliça D'amunt), Barcelona"
        )
        # "Llega el miércoles", sent Friday July 31st -> Wednesday August 5th.
        self.assertEqual(parsed.estimated_arrival, date(2026, 8, 5))
        self.assertIsNone(parsed.shipment_id)  # not shipped yet, by definition
        self.assertEqual(parsed.total, Decimal("0.00"))
        self.assertTrue(parsed.item_title.startswith("SURPHY Correa Cruzada"))

    def test_address_updated_without_a_destination_fails_loudly(self):
        # The destination line is the only thing this email exists to say, so
        # a layout change that hides it must reach the banner, not apply a
        # silent no-op.
        msg = EmailMessage()
        msg["Subject"] = 'Dirección de envío actualizada: "Algún producto..."'
        msg["Message-ID"] = "<moved@example.com>"
        msg["Date"] = "Fri, 31 Jul 2026 13:22:54 +0200"
        msg.set_content(
            "<p>Dirección de envío actualizada</p>"
            "<p>Pedido n.º</p><p>404-0161243-5927529</p>",
            subtype="html",
        )
        with self.assertRaisesMessage(ParseError, "missing") as ctx:
            parse_email(msg.as_bytes())
        self.assertIn("pickup_location", str(ctx.exception))

    def test_estimate_updated(self):
        # "Actualización de la estimación de entrega": how a Vine item ordered
        # in *versión preliminar* enters Harvest. The product had no Amazon
        # listing when it was requested, so no "Pedido" email was ever sent —
        # this one is its equivalent, and it carries everything that matters
        # bar the total (the "34 99 €" beside the photo is the item's list
        # price, not what was paid, so there is no "Total …" line to read).
        parsed = parse_email(
            fixture("175-actualizacion-estimacion-entrega-braun-depiladora.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.ESTIMATE_UPDATED)
        self.assertEqual(parsed.order_id, "404-5253910-1146762")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 31))
        # "Llegará el martes, 4 de agosto de 2026" — this template words the
        # arrival in the future tense and spells the day out in full.
        self.assertEqual(parsed.estimated_arrival, date(2026, 8, 4))
        self.assertIsNone(parsed.estimated_arrival_end)
        self.assertIsNone(parsed.total)  # no order total on this template
        self.assertIsNone(parsed.shipment_id)  # not shipped yet, by definition
        self.assertEqual(parsed.pickup_location, "Marina - La Seu d'Urgell, Lleida")
        self.assertTrue(parsed.item_title.startswith("Braun Mini Depiladora"))
        self.assertEqual(parsed.asin, "B0H1CWKZ8J")

    def test_estimate_updated_delivery_delay(self):
        # A delivery delay notification ("Actualización de entrega: “…”",
        # "Tu paquete llega con retraso", "Se estima que llegará el 4 de septiembre")
        # is another phrasing of ESTIMATE_UPDATED.
        parsed = parse_email(
            fixture("313-actualizacion-de-entrega-despertador-amanecer.eml")
        )
        self.assertEqual(parsed.kind, EmailKind.ESTIMATE_UPDATED)
        self.assertEqual(parsed.order_id, "407-9708753-0364306")
        self.assertEqual(parsed.shipment_id, "TGNKS0JPw")
        self.assertEqual(parsed.sent_at.date(), date(2026, 8, 31))
        self.assertEqual(parsed.estimated_arrival, date(2026, 9, 4))
        self.assertIsNone(parsed.estimated_arrival_end)
        self.assertEqual(parsed.pickup_location, "Charo - Torrevieja, Alicante")
        self.assertTrue(parsed.item_title.startswith("Despertador Amanecer"))
        self.assertEqual(parsed.asin, "B0H32DSDDK")

    def test_estimate_updated_without_the_item_fails_loudly(self):
        # This email creates the package outright, so a layout change that
        # hides the item block must reach the banner: the fallback description
        # would otherwise echo this subject's boilerplate ("Actualización de
        # la estimación de entrega de tu pedido…") as the product name.
        msg = EmailMessage()
        msg["Subject"] = ("Actualización de la estimación de entrega de tu pedido "
                          "de Amazon.com con número 404-5253910-1146762")
        msg["Message-ID"] = "<estimate@example.com>"
        msg["Date"] = "Fri, 31 Jul 2026 01:27:24 +0200"
        msg.set_content(
            "<p>Actualización sobre la fecha estimada de entrega</p>"
            "<p>Llegará el martes, 4 de agosto de 2026</p>"
            "<p>Marina - La Seu d'Urgell, Lleida</p>"
            "<p>Pedido n.º</p><p>404-5253910-1146762</p>",
            subtype="html",
        )
        with self.assertRaisesMessage(ParseError, "missing") as ctx:
            parse_email(msg.as_bytes())
        self.assertIn("item_title", str(ctx.exception))

    def test_future_tense_arrival_keeps_a_delivery_window_whole(self):
        # No real sample yet: every window seen so far is worded "Llegada
        # entre el 24 y el 28 de julio" (fixture 023). Since the arrival line
        # now also reads "Llegará el …", the two must not collide — a window
        # in the future tense has to stay a window rather than be swallowed as
        # one very long single-day phrase.
        msg = EmailMessage()
        msg["Subject"] = "Actualización de la estimación de entrega"
        msg["Message-ID"] = "<estimate-window@example.com>"
        msg["Date"] = "Fri, 31 Jul 2026 01:27:24 +0200"
        msg.set_content(
            "<p>Actualización sobre la fecha estimada de entrega</p>"
            "<p>Llegará entre el 4 de agosto y el 7 de agosto</p>"
            "<p>Marina - La Seu d'Urgell, Lleida</p>"
            "<p>Pedido n.º</p><p>404-5253910-1146762</p>"
            '<a href="/dp/B0H1CWKZ8J?ref_=fed_asin_title">'
            '<img alt="Braun Mini Depiladora" src="x.jpg"></a>',
            subtype="html",
        )
        parsed = parse_email(msg.as_bytes())
        self.assertEqual(parsed.estimated_arrival, date(2026, 8, 4))
        self.assertEqual(parsed.estimated_arrival_end, date(2026, 8, 7))

    def test_delivery_attempt_other_carrier_stays_unrecognized(self):
        # Only UPS is handled for now (user's explicit ask, 2026-07-23): a
        # different carrier's equivalent notice must keep tripping the
        # unrecognized-email banner rather than being guessed at.
        msg = EmailMessage()
        msg["Subject"] = 'Intento de entrega: "Otro producto..."'
        msg["Message-ID"] = "<seur-attempt@example.com>"
        msg.set_content(
            "<p>Se ha intentado realizar tu entrega</p>"
            "<p>Lamentablemente, SEUR no ha podido realizar la entrega y te "
            "la ha dejado en su oficina para que la recojas.</p>",
            subtype="html",
        )
        with self.assertRaisesMessage(ParseError, "Unrecognized email type"):
            parse_email(msg.as_bytes())

    def test_store_reception_letter(self):
        # Pepe y Dalda, the toy shop that doubles as a delivery address: one
        # email, sent when the thing is already on the counter. No order id,
        # no product, no deadline — what it does carry is parcel-or-letter,
        # who to ask for, and the day, which is the whole calendar entry.
        parsed = parse_email(fixture("142-fwd-recepcion-carta.eml"))
        self.assertEqual(parsed.kind, EmailKind.STORE_RECEPTION)
        self.assertEqual(parsed.item_kind, "letter")
        self.assertEqual(parsed.item_count, 1)
        self.assertEqual(parsed.recipient, "Javier")
        self.assertIn("Pepe y Dalda", parsed.pickup_location)
        self.assertIn("Regència d'Urgell", parsed.pickup_location)
        self.assertIsNone(parsed.order_id)
        self.assertIsNone(parsed.pickup_before)
        # The shop embeds no tracking token, so the send time is recovered
        # from the forwarding block — the Date header is the forward's own,
        # two days late, and would file the whole entry on the wrong day.
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 23))

    def test_store_reception_parcel_for_someone_else(self):
        # No fixture yet — every real one so far is a letter addressed with
        # "para ti" (user, 2026-07-25: parcels and ones for his wife are
        # coming). Synthesized from the real template's wording so the two
        # unseen variations are covered before they land: the plural count,
        # and a recipient the email names outright instead of "ti".
        parsed = parse_email(_pepe_email(
            "Recepción de paquete",
            "Hola: Hemos recibido 2 paquetes para Marina.",
        ))
        self.assertEqual(parsed.kind, EmailKind.STORE_RECEPTION)
        self.assertEqual(parsed.item_kind, "package")
        self.assertEqual(parsed.item_count, 2)
        self.assertEqual(parsed.recipient, "Marina")

    def test_store_reception_falls_back_to_the_addressee(self):
        # "para ti" names nobody, so the person to ask for at the counter is
        # whoever the shop emailed — read off the To: header when there's no
        # forwarding block to read it from (i.e. an automatic forward).
        parsed = parse_email(_pepe_email(
            "Recepción carta",
            "Hola: Hemos recibido 1 carta para ti.",
            forwarded=False,
            to="Marina Alarcia <marina@example.com>",
        ))
        self.assertEqual(parsed.recipient, "Marina")
        self.assertEqual(parsed.sent_at.date(), date(2026, 7, 23))

    def test_store_reception_without_a_name_leaves_the_recipient_empty(self):
        # A bare address is not a name: better an empty field (editable, and
        # the card simply drops the row) than asking for "Javier99" at the
        # counter.
        parsed = parse_email(_pepe_email(
            "Recepción carta",
            "Hola: Hemos recibido 1 carta para ti.",
            forwarded=False,
            to="javier99@example.invalid",
        ))
        self.assertIsNone(parsed.recipient)
        self.assertEqual(parsed.item_kind, "letter")

    def test_reception_lookalike_from_another_sender_fails_loudly(self):
        # The reception phrase alone doesn't prove it's that shop. Another
        # store wording it the same way must trip the banner rather than be
        # filed under Pepe y Dalda — same one-sender-at-a-time rule as the
        # UPS delivery attempt.
        with self.assertRaisesMessage(ParseError, "missing") as ctx:
            parse_email(_pepe_email(
                "Recepción de paquete",
                "Hola: Hemos recibido 1 paquete para ti.",
                forwarded=False,
                signature="Papelería Vilaró // c/Mayor, 3",
            ))
        self.assertIn("pickup_location", str(ctx.exception))

    def test_unknown_template_fails_loudly(self):
        msg = EmailMessage()
        msg["Subject"] = "Oferta especial solo hoy"
        msg["Message-ID"] = "<junk@example.com>"
        msg.set_content("Grandes descuentos", subtype="html")
        with self.assertRaisesMessage(ParseError, "Unrecognized email type"):
            parse_email(msg.as_bytes())

    def test_recognized_template_missing_fields_fails_loudly(self):
        # A ready-for-pickup where Amazon omitted required fields like deadline
        # and location: the parse must fail naming the gaps, not half-succeed.
        msg = EmailMessage()
        msg["Subject"] = "Paquete listo para recogida"
        msg["Message-ID"] = "<incomplete@example.com>"
        msg["Date"] = "Mon, 6 Jul 2026 10:47:22 +0200"
        msg.set_content(
            "<p>El paquete está listo para su recogida</p>", subtype="html"
        )
        with self.assertRaisesMessage(ParseError, "missing") as ctx:
            parse_email(msg.as_bytes())
        self.assertIn("pickup_before", str(ctx.exception))
        self.assertIn("pickup_location", str(ctx.exception))

    def test_ready_for_pickup_without_pickup_code(self):
        # Amazon Counter notification omitting both the text code and barcode
        msg = EmailMessage()
        msg["Subject"] = "Paquete listo para recogida: recoger en Amazon Counter - Les Mesures antes del 12 de noviembre"
        msg["Message-ID"] = "<no-code@example.com>"
        msg["Date"] = "Thu, 5 Nov 2026 11:42:14 +0000"
        msg.set_content(
            "<html><body>"
            "<p>El paquete está listo para su recogida</p>"
            "<p>Recoge antes del 12 de noviembre</p>"
            "<p>Amazon Counter - Les Mesures AVDA SALORIA, 30 BAJO LLEIDA , 25700</p>"
            "<p>Pedido n.º 402-8238811-4873113</p>"
            "</body></html>",
            subtype="html",
        )
        parsed = parse_email(msg.as_bytes())
        self.assertEqual(parsed.kind, EmailKind.READY_FOR_PICKUP)
        self.assertEqual(parsed.order_id, "402-8238811-4873113")
        self.assertEqual(parsed.pickup_before, date(2026, 11, 12))
        self.assertIsNone(parsed.pickup_code)
        self.assertIsNone(parsed.barcode_url)


class IngestTests(TestCase):
    """Fixture bytes in, database rows out — no IMAP involved."""

    def test_full_lifecycle_collapses_into_one_package(self):
        for name in (
            "006-fwd-pedido-cargador-inalambrico.eml",
            "007-fwd-enviado-cargador-inalambrico.eml",
            "008-fwd-paquete-listo-para-recogida-recoger-en-amazon-counter-le.eml",
            "009-fwd-se-ha-recogido-cargador-inalambrico-magnetico-25w-con-us.eml",
        ):
            record, outcome = process_message(fixture(name))
            self.assertEqual(outcome, Outcome.NEW)
            self.assertTrue(record.processed, record.parse_error)

        self.assertEqual(Package.objects.count(), 1)
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.PICKED_UP)
        self.assertEqual(pkg.order_id, "403-0477954-5913111")
        self.assertEqual(pkg.shipment_id, "TnzBz0Vk4")
        self.assertEqual(pkg.ordered_on, date(2026, 7, 1))
        self.assertEqual(pkg.shipped_on, date(2026, 7, 2))
        self.assertEqual(pkg.actual_arrival, date(2026, 7, 6))
        self.assertEqual(pkg.deadline, date(2026, 7, 13))
        self.assertEqual(pkg.picked_up_on, date(2026, 7, 8))
        self.assertEqual(pkg.pickup_code, "376126")
        self.assertTrue(pkg.is_vine)
        self.assertTrue(pkg.description.startswith("Cargador Inalámbrico"))
        self.assertTrue(pkg.image_url.startswith("https://m.media-amazon.com/"))
        self.assertTrue(pkg.barcode_url.startswith("https://m.media-amazon.com/"))
        # The "Se ha recogido" email is treated as final truth: the pickup
        # got confirmed without any manual step.
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.AMAZON_COUNTER)

    def test_ordered_window_stores_both_ends(self):
        record, _ = process_message(
            fixture("023-fwd-pedido-veebmys-correa-movil-llegada-entre-fechas.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.estimated_arrival, date(2026, 7, 24))
        self.assertEqual(pkg.estimated_arrival_end, date(2026, 7, 28))

    def test_shipping_notice_clears_a_delivery_window(self):
        # A "Pedido" that gave a window, then the "Enviado", which always
        # names one firm day. The window has to go with it: left behind, the
        # card would keep offering a range the newer date contradicts.
        point = PickupPoint.objects.create(
            name="Amazon Counter - Les Mesures", kind=PickupPoint.Kind.AMAZON_COUNTER
        )
        Package.objects.create(
            pickup_point=point, order_id="407-2023163-0562738",
            state=Package.State.IN_TRANSIT, description="EHEYCIGA Escalera",
            estimated_arrival=date(2026, 7, 16),
            estimated_arrival_end=date(2026, 7, 20),
        )
        record, _ = process_message(
            fixture("046-enviado-eheyciga-escalera-perros-4.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.estimated_arrival, date(2026, 7, 18))
        self.assertIsNone(pkg.estimated_arrival_end)

    def test_idempotent_by_message_id(self):
        raw = fixture("006-fwd-pedido-cargador-inalambrico.eml")
        _, first = process_message(raw)
        _, second = process_message(raw)
        self.assertEqual(first, Outcome.NEW)
        self.assertEqual(second, Outcome.KNOWN)  # applied once, never twice
        self.assertEqual(Package.objects.count(), 1)
        self.assertEqual(RawEmail.objects.count(), 1)

    def test_a_stored_failure_is_reparsed_but_a_success_never_is(self):
        # Idempotency guards successes, not failures: a failure applied no
        # state (the ParseError is raised before `_apply` ever runs), so
        # re-parsing it is applying it for the first time, not twice.
        raw = fixture("006-fwd-pedido-cargador-inalambrico.eml")
        with patch("packages.ingest.parse_email",
                   side_effect=ParseError("Unrecognized email type")):
            record, outcome = process_message(raw)
        self.assertEqual(outcome, Outcome.NEW)
        self.assertFalse(record.processed)

        record, outcome = process_message(raw)
        self.assertEqual(outcome, Outcome.FIXED)
        self.assertEqual(record.parse_error, "")
        self.assertEqual(Package.objects.count(), 1)

        # Now that it *is* applied, it goes back to being untouchable.
        record, outcome = process_message(raw)
        self.assertEqual(outcome, Outcome.KNOWN)
        self.assertEqual(Package.objects.count(), 1)  # never applied twice
        self.assertEqual(RawEmail.objects.count(), 1)

    def test_reparsing_a_failure_never_duplicates_a_matchless_package(self):
        # The dangerous shape, if the "no state was applied" reasoning were
        # ever wrong: a Pepe y Dalda notice matches on nothing and always
        # creates a row, so a double-apply means two packages for one letter.
        raw = _pepe_email("Recepción carta", "Hemos recibido 1 carta para ti")
        with patch("packages.ingest.parse_email",
                   side_effect=ParseError("Unrecognized email type")):
            process_message(raw)
        self.assertEqual(Package.objects.count(), 0)

        process_message(raw)
        process_message(raw)
        self.assertEqual(Package.objects.count(), 1)

    def test_ready_alone_creates_awaiting_package(self):
        # The Locker Cebolla case: the first email the app ever sees for
        # this package is already the pickup notice.
        record, _ = process_message(
            fixture("017-fwd-paquete-listo-para-recogida-recoger-en-amazon-locker-ceb.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg.deadline, date(2026, 7, 16))
        self.assertEqual(pkg.pickup_code, "488940")
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.AMAZON_LOCKER)
        self.assertIn("Bonsenkitchen", pkg.description)
        self.assertIn("XOKUWU", pkg.description)  # both bundled items named

    def test_store_reception_creates_an_awaiting_package(self):
        # Pepe y Dalda's whole lifecycle in one email: it's already on the
        # counter, so the row starts (and stays) in awaiting_pickup, with no
        # deadline — the shop just holds it, charging a little more as the
        # days pass, which Harvest deliberately doesn't model.
        record, _ = process_message(fixture("142-fwd-recepcion-carta.eml"))
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.PEPE_Y_DALDA)
        self.assertEqual(pkg.actual_arrival, date(2026, 7, 23))
        self.assertIsNone(pkg.deadline)
        self.assertEqual(pkg.item_kind, Package.ItemKind.LETTER)
        self.assertEqual(pkg.recipient, "Javier")
        self.assertEqual(pkg.description, "Carta para Javier")
        # No order number to build one from, so no Amazon link on the card.
        self.assertEqual(pkg.amazon_tracking_url, "")

    def test_store_receptions_are_separate_packages_at_one_point(self):
        # Nothing in these emails identifies a delivery, so each notice is
        # its own row — one thing to go and fetch — but they all share the
        # single shop row, which dedups by kind and survives a reworded
        # signature.
        process_message(fixture("142-fwd-recepcion-carta.eml"))
        process_message(_pepe_email(
            "Recepción de paquete",
            "Hola: Hemos recibido 2 paquetes para Marina.",
            signature="Pepe y Dalda // Regència d'Urgell 17",
        ))
        self.assertEqual(Package.objects.count(), 2)
        point = PickupPoint.objects.get(kind=PickupPoint.Kind.PEPE_Y_DALDA)
        self.assertEqual(point.packages.count(), 2)
        parcel = Package.objects.get(item_kind=Package.ItemKind.PACKAGE)
        self.assertEqual(parcel.description, "2 paquetes para Marina")
        self.assertEqual(parcel.recipient, "Marina")

    def test_delivery_attempt_transitions_existing_home_package(self):
        # Real 2026-07-23 case: a home delivery already tracked in_transit
        # (its Pedido/Enviado already seen) that UPS couldn't hand over —
        # same package, now awaiting pickup at UPS's office instead of
        # landing at home.
        home = PickupPoint.objects.create(
            name="Rosa - Can Salgot (lliça D'amunt), Barcelona",
            kind=PickupPoint.Kind.HOME,
        )
        pkg = Package.objects.create(
            pickup_point=home, order_id="404-2171566-7826720",
            shipment_id="TCl8Nkz09", description="ONES Funda Magnética",
            state=Package.State.IN_TRANSIT,
            estimated_arrival=date(2026, 8, 5),
        )
        record, _ = process_message(
            fixture("107-intento-de-entrega-ones-funda-magnetica-para.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        self.assertEqual(Package.objects.count(), 1)  # same package
        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg.actual_arrival, date(2026, 7, 23))
        self.assertEqual(pkg.carrier, "UPS")
        self.assertEqual(pkg.carrier_tracking_number, "")  # not in the email
        self.assertEqual(pkg.carrier_tracking_url, "")  # blank until filled in
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.CARRIER)
        self.assertEqual(pkg.pickup_point.name, "UPS")
        self.assertIsNone(pkg.deadline)  # never provided; never guessed
        # Amazon's own order-tracking page — simplified from the email's
        # click-tracking redirect, built from the order/shipment ids alone —
        # is the only way left to check status, so it's always offered here.
        self.assertEqual(
            pkg.amazon_tracking_url,
            "https://www.amazon.es/progress-tracker/package"
            "?_encoding=UTF8&orderId=404-2171566-7826720"
            "&packageIndex=0&shipmentId=TCl8Nkz09&noPtRedirect=1&nodl=1",
        )

    def test_delivery_attempt_alone_creates_awaiting_package(self):
        # The email arrives before any Pedido/Enviado ever did (edge case,
        # out-of-order forwarding) — still lands as an awaiting-pickup row.
        record, _ = process_message(
            fixture("107-intento-de-entrega-ones-funda-magnetica-para.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.CARRIER)
        self.assertEqual(pkg.order_id, "404-2171566-7826720")
        self.assertTrue(pkg.description.startswith("ONES Funda Magnética"))

    def test_amazon_tracking_url_offered_for_every_amazon_package(self):
        # It's no longer a carrier-only escape hatch: any Amazon package, in
        # any state, links to its own tracker (it opens the Amazon app).
        point = PickupPoint.objects.create(
            name="Amazon Counter - Test", kind=PickupPoint.Kind.AMAZON_COUNTER,
        )
        pkg = Package.objects.create(
            pickup_point=point, order_id="404-1111111-1111111",
            shipment_id="AAAA111111", state=Package.State.AWAITING_PICKUP,
        )
        self.assertEqual(
            pkg.amazon_tracking_url,
            "https://www.amazon.es/progress-tracker/package"
            "?_encoding=UTF8&orderId=404-1111111-1111111"
            "&packageIndex=0&shipmentId=AAAA111111&noPtRedirect=1&nodl=1",
        )

    def test_amazon_tracking_url_with_item_id(self):
        point = PickupPoint.objects.create(
            name="Amazon Locker - Test", kind=PickupPoint.Kind.AMAZON_LOCKER,
        )
        pkg = Package.objects.create(
            pickup_point=point, order_id="407-2753653-0825928",
            item_id="pgpgnqkstnkpwo",
            state=Package.State.PICKED_UP,
        )
        self.assertEqual(
            pkg.amazon_tracking_url,
            "https://www.amazon.es/progress-tracker/package"
            "?itemId=pgpgnqkstnkpwo&orderId=407-2753653-0825928&_encoding=UTF8&noPtRedirect=1&nodl=1",
        )

    def test_amazon_tracking_url_without_shipment_or_item_id_is_empty(self):
        # Without shipment_id or item_id, Amazon progress-tracker returns an error banner;
        # amazon_tracking_url returns "" so the card shows "Ver pedido en Amazon" instead.
        point = PickupPoint.objects.create(
            name="Amazon Locker - Test", kind=PickupPoint.Kind.AMAZON_LOCKER,
        )
        pkg = Package.objects.create(
            pickup_point=point, order_id="407-2753653-0825928",
            state=Package.State.PICKED_UP,
        )
        self.assertEqual(pkg.amazon_tracking_url, "")

    def test_alt_store_package_has_no_amazon_link(self):
        # Manual, non-Amazon rows: no order number, nothing to link to.
        point = PickupPoint.objects.create(
            name="Tienda alternativa", kind=PickupPoint.Kind.ALT_STORE,
        )
        pkg = Package.objects.create(
            pickup_point=point, state=Package.State.AWAITING_PICKUP,
        )
        self.assertEqual(pkg.amazon_tracking_url, "")

    def test_delivery_attempt_other_carrier_email_is_flagged(self):
        # Mirrors test_unparseable_email_is_stored_and_flagged: a non-UPS
        # delivery-attempt notice must surface the red banner, same as any
        # other email type ingestion doesn't yet understand.
        msg = EmailMessage()
        msg["Subject"] = 'Intento de entrega: "Otro producto..."'
        msg["Message-ID"] = "<seur-attempt-ingest@example.com>"
        msg.set_content(
            "<p>Se ha intentado realizar tu entrega</p>"
            "<p>Lamentablemente, SEUR no ha podido realizar la entrega y te "
            "la ha dejado en su oficina para que la recojas.</p>",
            subtype="html",
        )
        record, outcome = process_message(msg.as_bytes())
        self.assertEqual(outcome, Outcome.NEW)
        self.assertFalse(record.processed)
        self.assertIn("Unrecognized", record.parse_error)
        self.assertEqual(Package.objects.count(), 0)

    def test_return_notice_drives_no_transition(self):
        process_message(
            fixture("008-fwd-paquete-listo-para-recogida-recoger-en-amazon-counter-le.eml")
        )
        record, _ = process_message(
            fixture("011-fwd-ya-no-esta-disponible-para-su-recogida-lvjkes-bolso-band.eml")
        )
        self.assertTrue(record.processed)
        self.assertIn("engañoso", record.note)
        # The unrelated awaiting package is untouched, and the notice's own
        # order (never seen before) creates nothing.
        self.assertEqual(Package.objects.count(), 1)
        self.assertEqual(
            Package.objects.get().state, Package.State.AWAITING_PICKUP
        )

    def test_home_delivery_tracked_as_last_mile(self):
        # A home delivery ("En reparto" to a relative's address) is tracked
        # as last_mile at a HOME point, no pickup trip.
        record, _ = process_message(
            fixture("012-fwd-llega-hoy-necesitas-una-contrasena-temporal-para-tu-entr.eml")
        )
        self.assertTrue(record.processed)
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.LAST_MILE)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.HOME)
        self.assertEqual(pkg.estimated_arrival, date(2026, 5, 12))  # "Llega hoy"

    def test_out_for_delivery_transitions_in_transit_to_last_mile(self):
        home = PickupPoint.objects.create(name="Casa", kind=PickupPoint.Kind.HOME)
        pkg = Package.objects.create(
            pickup_point=home, order_id="403-4159988-6701146",
            state=Package.State.IN_TRANSIT,
        )
        process_message(
            fixture("012-fwd-llega-hoy-necesitas-una-contrasena-temporal-para-tu-entr.eml")
        )
        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.LAST_MILE)

    def test_shipped_does_not_downgrade_last_mile(self):
        home = PickupPoint.objects.create(name="Casa", kind=PickupPoint.Kind.HOME)
        pkg = Package.objects.create(
            pickup_point=home, order_id="408-7650369-0268310",
            state=Package.State.LAST_MILE,
        )
        process_message(fixture("020-enviado-kalvica-11-pares-pendientes.eml"))
        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.LAST_MILE)

    def test_home_delivery_shipped_tracked_in_transit(self):
        # A real auto-forwarded "Enviado" email shipped to a home address.
        process_message(fixture("020-enviado-kalvica-11-pares-pendientes.eml"))
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.HOME)
        self.assertEqual(pkg.estimated_arrival, date(2026, 7, 17))  # "Llega el viernes"
        self.assertTrue(pkg.description.startswith("KALVICA"))

    def test_estimate_update_alone_creates_a_vine_package(self):
        # The real 2026-07-31 case: a Vine item in versión preliminar, which
        # generates no "Pedido" email at all. This is the package's first and
        # only word before it ships, so it has to create the row — in transit,
        # with the arrival it prints — or the package stays invisible.
        record, _ = process_message(
            fixture("175-actualizacion-estimacion-entrega-braun-depiladora.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.order_id, "404-5253910-1146762")
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)
        self.assertEqual(pkg.estimated_arrival, date(2026, 8, 4))
        # Stands in for the "Pedido" date nobody ever sent, so the ○ dot has a
        # day to sit on.
        self.assertEqual(pkg.ordered_on, date(2026, 7, 31))
        self.assertIsNone(pkg.shipped_on)
        self.assertTrue(pkg.description.startswith("Braun Mini Depiladora"))
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.HOME)
        # Vine outright: this template only ever goes out for a Vine item, and
        # it carries no total to work the flag out from.
        self.assertTrue(pkg.is_vine)
        self.assertEqual(pkg.cost, 0)
        # The row exists immediately, but the page keeps it hidden while in transit.
        self.assertEqual(Review.objects.count(), 1)
        self.assertIn("Vine en versión preliminar", record.note)

    def test_estimate_update_refreshes_a_known_order(self):
        # The same template also re-dates an ordinary order. Then it's an
        # update, not a birth: one row, a fresher arrival, and the real
        # "Pedido" day left alone.
        point = PickupPoint.objects.create(
            name="Marina - La Seu d'Urgell, Lleida", kind=PickupPoint.Kind.HOME,
        )
        pkg = Package.objects.create(
            pickup_point=point, order_id="404-5253910-1146762",
            description="Braun Mini Depiladora", state=Package.State.IN_TRANSIT,
            ordered_on=date(2026, 7, 25), estimated_arrival=date(2026, 7, 30),
        )
        process_message(
            fixture("175-actualizacion-estimacion-entrega-braun-depiladora.eml")
        )
        self.assertEqual(Package.objects.count(), 1)  # same package
        pkg.refresh_from_db()
        self.assertEqual(pkg.estimated_arrival, date(2026, 8, 4))
        self.assertEqual(pkg.ordered_on, date(2026, 7, 25))  # the real one wins
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)

    def test_delivery_delay_updates_estimated_arrival(self):
        # When a delivery delay notice arrives for an existing package in transit,
        # its estimated_arrival is updated to the newly announced date.
        point = PickupPoint.objects.create(
            name="Charo - Torrevieja, Alicante", kind=PickupPoint.Kind.HOME,
        )
        pkg = Package.objects.create(
            pickup_point=point, order_id="407-9708753-0364306",
            shipment_id="TGNKS0JPw",
            description="Despertador Amanecer", state=Package.State.IN_TRANSIT,
            ordered_on=date(2026, 8, 20), estimated_arrival=date(2026, 8, 30),
        )
        process_message(
            fixture("313-actualizacion-de-entrega-despertador-amanecer.eml")
        )
        self.assertEqual(Package.objects.count(), 1)
        pkg.refresh_from_db()
        self.assertEqual(pkg.estimated_arrival, date(2026, 9, 4))
        self.assertEqual(pkg.ordered_on, date(2026, 8, 20))
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)

    def test_estimate_update_never_undoes_a_shipped_price(self):
        # Out-of-order forwarding, the one case where the Vine rule could do
        # damage: the "Enviado" already priced this package at 19.98€ and
        # unmarked it. The shipped total stays authoritative, here as
        # everywhere else — the flag is only ever assumed *before* shipping.
        point = PickupPoint.objects.create(
            name="Marina - La Seu d'Urgell, Lleida", kind=PickupPoint.Kind.HOME,
        )
        pkg = Package.objects.create(
            pickup_point=point, order_id="404-5253910-1146762",
            state=Package.State.IN_TRANSIT, shipped_on=date(2026, 7, 30),
            cost=Decimal("19.98"), is_vine=False,
        )
        process_message(
            fixture("175-actualizacion-estimacion-entrega-braun-depiladora.eml")
        )
        pkg.refresh_from_db()
        self.assertFalse(pkg.is_vine)
        self.assertEqual(pkg.cost, Decimal("19.98"))

    def test_address_change_moves_a_pickup_to_a_home_delivery(self):
        # The real 2026-07-31 case: an order heading for the Counter, re-routed
        # to a relative's address. Same row, new destination — and with it, no
        # trip and no deadline any more, since both hang off the point's kind.
        counter = PickupPoint.objects.create(
            name="Amazon Counter - Les Mesures", kind=PickupPoint.Kind.AMAZON_COUNTER,
            location_key="25700",
        )
        pkg = Package.objects.create(
            pickup_point=counter, order_id="404-0161243-5927529",
            description="SURPHY Correa Cruzada", state=Package.State.IN_TRANSIT,
            estimated_arrival=date(2026, 8, 3),
        )
        record, _ = process_message(
            fixture("173-direccion-de-envio-actualizada-surphy-correa-cruzada.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        self.assertEqual(Package.objects.count(), 1)  # same package
        pkg.refresh_from_db()
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.HOME)
        self.assertEqual(
            pkg.pickup_point.name, "Rosa - Can Salgot (lliça D'amunt), Barcelona"
        )
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)  # no state moves
        # The email reprints a fresher estimate than the one the Pedido gave
        # for the old address.
        self.assertEqual(pkg.estimated_arrival, date(2026, 8, 5))
        self.assertIsNone(pkg.deadline)
        self.assertIn("Dirección actualizada", record.note)

    def test_address_change_between_two_homes(self):
        # The other direction the user gets: home → home. Nothing but the
        # destination row changes; Amazon never re-routes *onto* a locker.
        old = PickupPoint.objects.create(
            name="Charo - Torrevieja, Alicante", kind=PickupPoint.Kind.HOME,
        )
        pkg = Package.objects.create(
            pickup_point=old, order_id="404-0161243-5927529",
            state=Package.State.IN_TRANSIT,
        )
        process_message(
            fixture("173-direccion-de-envio-actualizada-surphy-correa-cruzada.eml")
        )
        self.assertEqual(Package.objects.count(), 1)
        pkg.refresh_from_db()
        self.assertEqual(
            pkg.pickup_point.name, "Rosa - Can Salgot (lliça D'amunt), Barcelona"
        )
        # The home point is reused, never duplicated, when it's already known.
        self.assertEqual(
            PickupPoint.objects.filter(kind=PickupPoint.Kind.HOME).count(), 2
        )

    def test_address_change_alone_creates_the_package(self):
        # Out-of-order forwarding: the redirection lands before the "Pedido"
        # it amends. The template carries the same fields, so the package is
        # created here rather than lost.
        record, _ = process_message(
            fixture("173-direccion-de-envio-actualizada-surphy-correa-cruzada.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.order_id, "404-0161243-5927529")
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.HOME)
        self.assertEqual(pkg.estimated_arrival, date(2026, 8, 5))
        self.assertTrue(pkg.description.startswith("SURPHY Correa Cruzada"))
        self.assertTrue(pkg.is_vine)  # 0.00€, assumed until an Enviado refutes it

    def test_address_change_never_redirects_a_resolved_package(self):
        # A re-forward or a `reprocess` run must not move a package that has
        # already been picked up: the trip happened, wherever the email says.
        counter = PickupPoint.objects.create(
            name="Amazon Counter - Les Mesures", kind=PickupPoint.Kind.AMAZON_COUNTER,
            location_key="25700",
        )
        pkg = Package.objects.create(
            pickup_point=counter, order_id="404-0161243-5927529",
            state=Package.State.PICKED_UP, picked_up_on=date(2026, 7, 30),
        )
        process_message(
            fixture("173-direccion-de-envio-actualizada-surphy-correa-cruzada.eml")
        )
        pkg.refresh_from_db()
        self.assertEqual(pkg.pickup_point, counter)
        self.assertEqual(pkg.state, Package.State.PICKED_UP)

    def test_delivered_transitions_existing_home_package(self):
        # A home package already in transit; the real "Entregado" email for
        # its order takes it to the terminal state — same row, not a new one.
        point = PickupPoint.objects.create(
            name="Home address", kind=PickupPoint.Kind.HOME,
        )
        Package.objects.create(
            pickup_point=point, order_id="404-7963783-4668345",
            description="A home-delivered item", state=Package.State.IN_TRANSIT,
        )
        process_message(
            fixture("021-fwd-entregado-1-producto-n-o-de-pedido-404-7963783-4668345.eml")
        )
        self.assertEqual(Package.objects.count(), 1)  # same package
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.DELIVERED)
        self.assertEqual(pkg.actual_arrival, date(2026, 7, 13))  # "Entregado hoy"

    def test_delivered_email_alone_creates_delivered_package(self):
        record, _ = process_message(
            fixture("021-fwd-entregado-1-producto-n-o-de-pedido-404-7963783-4668345.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.DELIVERED)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.HOME)
        self.assertEqual(pkg.actual_arrival, date(2026, 7, 13))

    def test_delivered_home_consolidates_two_orders(self):
        # A consolidated notification can print more than one order and
        # shipment id (proven for PICKED_UP by the real fixture 018, which
        # names two orders but only one shipment id) — the same template
        # habit is plausible for a consolidated DELIVERED. The parser only
        # ever captured a single `shipment_id` (the first one seen in the
        # HTML), and the old matching narrowed to just that shipment —
        # silently leaving whichever order's shipment id wasn't first still
        # `in_transit`. Both must transition, regardless of which shipment
        # came first. (The real 2026-07-18 incident this whole area of code
        # was fixed for turned out to be the harder sibling case below,
        # where the second order's id never appears in the email at all —
        # this test guards the "id present but not first" half of it.)
        home = PickupPoint.objects.create(
            name="Rosa - Can Salgot, Barcelona", kind=PickupPoint.Kind.HOME,
        )
        first = Package.objects.create(
            pickup_point=home, order_id="404-1111111-1111111",
            shipment_id="AAAA111111", description="6-in-1 Hot Air Brush & Hair Dryer",
            state=Package.State.IN_TRANSIT,
        )
        second = Package.objects.create(
            pickup_point=home, order_id="404-2222222-2222222",
            shipment_id="BBBB222222", description="Otro producto",
            state=Package.State.IN_TRANSIT,
        )
        msg = EmailMessage()
        msg["Subject"] = "Entregado: 2 productos"
        msg["Message-ID"] = "<two-orders-delivered@example.com>"
        msg.set_content(
            "<h2>¡Tu paquete se ha entregado!</h2>"
            "<p>Entregado hoy</p>"
            "<p>El pedido ha sido entregado en la dirección indicada.</p>"
            "<p>Rosa - Can Salgot, Barcelona</p>"
            "<p>Pedido n.º 404-1111111-1111111</p>"
            '<a href="https://www.amazon.es/gp/r.html?M=urn:rtn:msg:20260718150100'
            '&U=https%3A%2F%2Fwww.amazon.es%2Fprogress-tracker%2Fpackage%3ForderId'
            '%3D404-1111111-1111111%26shipmentId%3DAAAA111111">Seguimiento</a>'
            "<p>Pedido n.º 404-2222222-2222222</p>"
            '<a href="https://www.amazon.es/gp/r.html?M=urn:rtn:msg:20260718150100'
            '&U=https%3A%2F%2Fwww.amazon.es%2Fprogress-tracker%2Fpackage%3ForderId'
            '%3D404-2222222-2222222%26shipmentId%3DBBBB222222">Seguimiento</a>',
            subtype="html",
        )
        record, _ = process_message(msg.as_bytes())
        self.assertTrue(record.processed, record.parse_error)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.state, Package.State.DELIVERED)
        self.assertEqual(second.state, Package.State.DELIVERED)
        self.assertEqual(first.actual_arrival, date(2026, 7, 18))
        self.assertEqual(second.actual_arrival, date(2026, 7, 18))
        self.assertIn("2 paquetes", record.note)

    def test_delivered_home_rescues_unlisted_sibling_by_asin(self):
        # The actual 2026-07-18 incident, replayed from the real emails
        # (fixtures 013/046/059/064): two independent home orders — a dog
        # ramp (407-2023163-0562738) and a hair dryer bought minutes apart —
        # delivered by Amazon in the same visit. The consolidated "En
        # reparto"/"Entregado" emails picture *both* items but only ever
        # print the dog ramp's own "Pedido n.º" and tracking link; the hair
        # dryer's order id never appears in either email's text at all, so
        # no amount of order/shipment id matching can find it. Its ASIN
        # (B0H33JF6HM, from the photo link) and shared destination are the
        # only thread back to its package — confirmed by hand in the admin
        # afterwards, this test is what keeps it from recurring.
        process_message(fixture("013-pedido-eheyciga-escalera-perros-4.eml"))
        process_message(fixture("046-enviado-eheyciga-escalera-perros-4.eml"))
        dog_ramp = Package.objects.get(order_id="407-2023163-0562738")
        home = dog_ramp.pickup_point
        self.assertEqual(home.kind, PickupPoint.Kind.HOME)

        hair_dryer = Package.objects.create(
            pickup_point=home, order_id="407-1111111-1111111",
            asin="B0H33JF6HM", description="6-in-1 Hot Air Brush & Hair Dryer",
            state=Package.State.IN_TRANSIT,
        )

        # "En reparto" (OUT_FOR_DELIVERY) only ever touches the named order —
        # by design (see _find_packages) it must NOT rescue the sibling yet.
        process_message(
            fixture("059-en-reparto-6-in-1-hot-air-brush-hair-y-1-productos-mas.eml")
        )
        hair_dryer.refresh_from_db()
        self.assertEqual(hair_dryer.state, Package.State.IN_TRANSIT)

        record, _ = process_message(
            fixture("064-entregado-6-in-1-hot-air-brush-hair-y-1-producto-mas.eml")
        )
        self.assertTrue(record.processed, record.parse_error)

        dog_ramp.refresh_from_db()
        hair_dryer.refresh_from_db()
        self.assertEqual(dog_ramp.state, Package.State.DELIVERED)
        self.assertEqual(hair_dryer.state, Package.State.DELIVERED)
        self.assertEqual(hair_dryer.actual_arrival, date(2026, 7, 18))

    def test_ready_for_pickup_consolidates_two_orders(self):
        # Same root cause as the home-delivery case above, one step earlier
        # in the lifecycle: a "listo para recogida" notification can also
        # bundle boxes from two different orders/shipments arriving at the
        # same locker/counter together.
        point = PickupPoint.objects.create(
            name="Amazon Locker - Test, Barcelona",
            kind=PickupPoint.Kind.AMAZON_LOCKER,
        )
        first = Package.objects.create(
            pickup_point=point, order_id="404-3333333-3333333",
            shipment_id="CCCC333333", description="Producto uno",
            state=Package.State.IN_TRANSIT,
        )
        second = Package.objects.create(
            pickup_point=point, order_id="404-4444444-4444444",
            shipment_id="DDDD444444", description="Producto dos",
            state=Package.State.IN_TRANSIT,
        )
        msg = EmailMessage()
        msg["Subject"] = "Paquete listo para recogida"
        msg["Message-ID"] = "<two-orders-ready@example.com>"
        msg.set_content(
            "<p>El paquete está listo para su recogida</p>"
            "<p>antes del 20 de julio</p>"
            "<p>El código de recogida es 123456</p>"
            "<p>Amazon Locker - Test, Barcelona</p>"
            "<p>Pedido n.º 404-3333333-3333333</p>"
            '<a href="https://www.amazon.es/gp/r.html?M=urn:rtn:msg:20260718090000'
            '&U=https%3A%2F%2Fwww.amazon.es%2Fprogress-tracker%2Fpackage%3ForderId'
            '%3D404-3333333-3333333%26shipmentId%3DCCCC333333">Seguimiento</a>'
            "<p>Pedido n.º 404-4444444-4444444</p>"
            '<a href="https://www.amazon.es/gp/r.html?M=urn:rtn:msg:20260718090000'
            '&U=https%3A%2F%2Fwww.amazon.es%2Fprogress-tracker%2Fpackage%3ForderId'
            '%3D404-4444444-4444444%26shipmentId%3DDDDD444444">Seguimiento</a>',
            subtype="html",
        )
        record, _ = process_message(msg.as_bytes())
        self.assertTrue(record.processed, record.parse_error)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(second.state, Package.State.AWAITING_PICKUP)
        self.assertIn("2 paquetes", record.note)

    def test_review_creates_no_row(self):
        record, _ = process_message(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        self.assertTrue(record.processed)
        self.assertEqual(Package.objects.count(), 0)

    def test_unparseable_email_is_stored_and_flagged(self):
        msg = EmailMessage()
        msg["Subject"] = "Oferta especial solo hoy"
        msg["Message-ID"] = "<junk@example.com>"
        msg.set_content("Grandes descuentos", subtype="html")
        record, outcome = process_message(msg.as_bytes())
        self.assertEqual(outcome, Outcome.NEW)
        self.assertFalse(record.processed)
        self.assertIn("Unrecognized", record.parse_error)
        self.assertEqual(Package.objects.count(), 0)

    def test_paid_order_assumed_vine_then_refuted_by_shipped(self):
        # Pedido prints 0.00€ → assumed Vine; the Enviado prints 19.98€ →
        # refuted. Both emails are the same order (408-…).
        process_message(fixture("016-fwd-pedido-intex-64761-colchon.eml"))
        pkg = Package.objects.get()
        self.assertTrue(pkg.is_vine)
        self.assertEqual(pkg.cost, Decimal("0.00"))

        record, _ = process_message(fixture("019-fwd-enviado-intex-64761-colchon.eml"))
        self.assertEqual(Package.objects.count(), 1)  # same package, not a new one
        pkg.refresh_from_db()
        self.assertFalse(pkg.is_vine)
        self.assertEqual(pkg.cost, Decimal("19.98"))
        self.assertEqual(pkg.shipment_id, "TgvslGX9H")
        self.assertIn("Vine", record.note)

    def test_eu_import_surcharge_keeps_vine(self):
        # Real case (order 404-2171566-7826720): Pedido 0.00€ → assumed Vine;
        # the Enviado prints 3.63€, which is only the EU import duty the
        # non-EU seller passes on — the item itself is still free, so the
        # package stays Vine (and keeps owing a review) instead of being
        # refuted like the colchón above.
        process_message(fixture("095-pedido-ones-funda-magnetica-para-galaxy-s26.eml"))
        pkg = Package.objects.get()
        self.assertTrue(pkg.is_vine)

        record, _ = process_message(
            fixture("106-enviado-ones-funda-magnetica-para-galaxy-s26-recargo-ue.eml"))
        self.assertEqual(Package.objects.count(), 1)
        pkg.refresh_from_db()
        self.assertTrue(pkg.is_vine)
        self.assertEqual(pkg.cost, Decimal("3.63"))  # what was really charged
        self.assertIn("Recargo UE", record.note)
        self.assertEqual(Review.objects.filter(package=pkg).count(), 1)  # created with Pedido

    def test_eu_import_surcharge_amount_comes_from_config(self):
        # The figure is legislation: it changes, so it lives in the database.
        # Raise it and the old amount stops meaning Vine.
        config = Config.load()
        config.eu_import_surcharge = Decimal("4.50")
        config.save()
        process_message(
            fixture("106-enviado-ones-funda-magnetica-para-galaxy-s26-recargo-ue.eml"))
        pkg = Package.objects.get()
        self.assertFalse(pkg.is_vine)
        self.assertEqual(pkg.cost, Decimal("3.63"))

    def test_shipped_first_out_of_order_does_not_get_reflagged(self):
        # Enviado processed before its Pedido (re-forward / racing delivery):
        # the real price must survive the later 0.00€ Pedido.
        process_message(fixture("019-fwd-enviado-intex-64761-colchon.eml"))
        process_message(fixture("016-fwd-pedido-intex-64761-colchon.eml"))
        pkg = Package.objects.get()
        self.assertFalse(pkg.is_vine)
        self.assertEqual(pkg.cost, Decimal("19.98"))

    def test_genuine_vine_stays_vine_through_shipping(self):
        process_message(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        process_message(fixture("007-fwd-enviado-cargador-inalambrico.eml"))
        pkg = Package.objects.get()
        self.assertTrue(pkg.is_vine)  # shipped email also 0.00€
        self.assertEqual(pkg.cost, Decimal("0.00"))

    def test_order_held_for_payment_records_only_the_order_day(self):
        # The whole news of that email is "this order exists, on this day":
        # rows in transit, the ○ on the day it was placed and nothing else
        # on the board — no estimate to draw, hence no deadline forecast
        # hanging off one either. The counter it's headed to is still read.
        record, _ = process_message(
            fixture("180-fwd-pedido-amazon-basics-almohadillas-y-1-productos-mas.eml"))
        self.assertEqual(Package.objects.count(), 2)
        for pkg in Package.objects.all():
            self.assertEqual(pkg.state, Package.State.IN_TRANSIT)
            self.assertEqual(pkg.ordered_on, date(2026, 7, 30))
            self.assertIsNone(pkg.estimated_arrival)
            self.assertIsNone(pkg.deadline)
            self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.AMAZON_COUNTER)
            self.assertEqual(pkg.cost, Decimal("40.48"))
            self.assertFalse(pkg.is_vine)
            self.assertEqual(_marks(pkg, date(2026, 8, 2)),
                             [(date(2026, 7, 30), "ordered", "")])
        self.assertIn("Pago en revisión", record.note)

    def test_split_venue_line_lands_on_the_known_counter(self):
        # Same physical counter as the fixture-006 order, written across three
        # lines instead of one: it must dedup onto that same point, not turn
        # into a second one (and a HOME one at that, which has no deadline and
        # hides the package from the pickup sweep).
        process_message(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        process_message(
            fixture("180-fwd-pedido-amazon-basics-almohadillas-y-1-productos-mas.eml"))
        self.assertEqual(PickupPoint.objects.count(), 1)
        self.assertEqual(PickupPoint.objects.get().kind,
                         PickupPoint.Kind.AMAZON_COUNTER)

    def test_multi_item_order_is_never_vine(self):
        # Vine is requested one item at a time, so an order carrying two
        # products is a paid order whatever its total says — and this one says
        # 0.00€, which on a single-item order is exactly what "Vine" looks
        # like. No Enviado is coming to refute it, so the item count has to.
        process_message(_amazon_email(
            "¡Gracias por tu pedido!", _HOME_DESTINATION, total="0.00",
            extra_items=[("svet Mantel Antimanchas Tacto Tela", "B0H26JP26F")]))
        self.assertEqual(Package.objects.count(), 2)
        for pkg in Package.objects.all():
            self.assertFalse(pkg.is_vine)
            self.assertEqual(pkg.cost, Decimal("0.00"))  # still what was charged

    def test_multi_item_estimate_update_is_never_vine(self):
        # The estimate-update template flags Vine outright — it only goes out
        # for versión preliminar — but Amazon sends the same one to re-date an
        # ordinary order, and one of several products is never Vine.
        process_message(_amazon_email(
            "Actualización sobre la fecha estimada de entrega", _HOME_DESTINATION,
            total=None,
            extra_items=[("svet Mantel Antimanchas Tacto Tela", "B0H26JP26F")]))
        self.assertEqual(Package.objects.count(), 2)
        for pkg in Package.objects.all():
            self.assertFalse(pkg.is_vine)

    def test_pickup_sweeps_whole_point(self):
        # A package is awaiting at the Les Mesures counter (its Ready email).
        process_message(
            fixture("008-fwd-paquete-listo-para-recogida-recoger-en-amazon-counter-le.eml")
        )
        cargador = Package.objects.get()
        self.assertEqual(cargador.state, Package.State.AWAITING_PICKUP)

        # "Se han recogido 4 productos" names a *different* order (404-…) and
        # never mentions the cargador — but everything at that counter goes
        # home in one scan, so the cargador is marked picked too.
        record, _ = process_message(
            fixture("018-fwd-se-han-recogido-4-productos.eml")
        )
        cargador.refresh_from_db()
        self.assertEqual(cargador.state, Package.State.PICKED_UP)
        self.assertEqual(cargador.picked_up_on, date(2026, 7, 4))
        self.assertIn("bloque", record.note)

    def test_pickup_does_not_sweep_a_different_point(self):
        # The Locker Cebolla package must be untouched by a Counter pickup.
        process_message(
            fixture("017-fwd-paquete-listo-para-recogida-recoger-en-amazon-locker-ceb.eml")
        )
        process_message(fixture("018-fwd-se-han-recogido-4-productos.eml"))
        cebolla = Package.objects.get(pickup_point__name__startswith="Amazon Locker - cebolla")
        self.assertEqual(cebolla.state, Package.State.AWAITING_PICKUP)

    def test_same_venue_across_templates_shares_one_pickup_point(self):
        # The "Pedido" line and the "Entregado" line spell the Les Mesures
        # counter differently (comma placement, city vs. province name) but
        # are the same physical counter (postal code 25700). They must
        # collapse into one PickupPoint, not two — both so the "Add package"
        # dropdown doesn't show duplicates and so a later pickup-sweep at
        # this counter (matched by PickupPoint FK) catches every package
        # waiting there, whichever template created its row.
        process_message(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        process_message(
            fixture("008-fwd-paquete-listo-para-recogida-recoger-en-amazon-counter-le.eml")
        )
        self.assertEqual(
            PickupPoint.objects.filter(kind=PickupPoint.Kind.AMAZON_COUNTER).count(), 1
        )

    def test_pickup_reminder_drives_no_transition(self):
        # The cebolla locker package is awaiting pickup (its Ready email).
        process_message(
            fixture("017-fwd-paquete-listo-para-recogida-recoger-en-amazon-locker-ceb.eml")
        )
        # A reminder about that very package arrives days later — a nag, no new
        # information. It must leave the state and deadline exactly as they were.
        record, _ = process_message(
            fixture("022-recordatorio-paquete-en-espera-de-recogida.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        self.assertIn("Recordatorio", record.note)
        self.assertEqual(Package.objects.count(), 1)  # no new row
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg.deadline, date(2026, 7, 16))  # unchanged

    def test_reprocess_failures_reparses_a_now_known_template(self):
        # An email that failed under an older parser is stuck: the idempotent
        # scan never retries it. Simulate that stale failure, then reprocess.
        raw = fixture("022-recordatorio-paquete-en-espera-de-recogida.eml")
        from email import message_from_bytes, policy
        mid = message_from_bytes(raw, policy=policy.default).get("Message-ID")
        RawEmail.objects.create(
            message_id=mid, subject="Recordatorio: Paquete en espera…",
            raw=raw.decode("utf-8", "replace"),
            parse_error="Unrecognized email type", processed=False,
        )

        total, fixed = reprocess_failures()
        self.assertEqual((total, fixed), (1, 1))
        record = RawEmail.objects.get(message_id=mid)
        self.assertEqual(record.parse_error, "")  # banner clears
        self.assertTrue(record.processed)
        self.assertEqual(record.kind, "pickup_reminder")

    def test_reprocess_leaves_genuine_failures_flagged(self):
        # A truly unknown email stays flagged after a reprocess — never silently
        # cleared just because we retried it.
        msg = EmailMessage()
        msg["Subject"] = "Oferta especial solo hoy"
        msg["Message-ID"] = "<still-junk@example.com>"
        msg.set_content("Grandes descuentos", subtype="html")
        process_message(msg.as_bytes())

        total, fixed = reprocess_failures()
        self.assertEqual((total, fixed), (1, 0))
        self.assertTrue(
            RawEmail.objects.get(message_id="<still-junk@example.com>").parse_error
        )

    def test_nameless_delivered_email_leaves_description_blank(self):
        # "Entregado: 1 producto | N.º de pedido …" names no product and there
        # are no item links: the description is left blank (the calendar shows a
        # "desconocido" placeholder) rather than echoing the subject boilerplate.
        process_message(
            fixture("021-fwd-entregado-1-producto-n-o-de-pedido-404-7963783-4668345.eml")
        )
        pkg = Package.objects.get()
        self.assertEqual(pkg.description, "")

    # ---- R1: reviews follow the packages that owe them ----

    def test_pedido_creates_review_but_due_date_waits_until_pickup(self):
        process_message(fixture("016-fwd-pedido-intex-64761-colchon.eml"))
        pkg = Package.objects.get()
        self.assertTrue(pkg.is_vine)
        review = Review.objects.get(package=pkg)
        self.assertEqual(review.status, Review.Status.PENDING)
        self.assertIsNone(review.due_on)

        # Mark picked up -> the existing row becomes dated now.
        pkg.state = Package.State.PICKED_UP
        pkg.picked_up_on = date(2026, 7, 10)
        pkg.save()
        _sync_review_for_package(pkg)

        review.refresh_from_db()
        self.assertEqual(review.package_id, pkg.pk)
        self.assertEqual(review.status, Review.Status.PENDING)
        self.assertEqual(review.asin, pkg.asin)
        self.assertEqual(review.product_title, pkg.description)
        self.assertEqual(review.due_on, date(2026, 7, 24))

    def test_vine_refuted_keeps_the_review_as_a_non_vine_order(self):
        process_message(fixture("016-fwd-pedido-intex-64761-colchon.eml"))
        pkg = Package.objects.get()
        self.assertEqual(Review.objects.count(), 1)

        process_message(fixture("019-fwd-enviado-intex-64761-colchon.eml"))
        self.assertEqual(Review.objects.count(), 1)
        self.assertEqual(Review.objects.get(package=pkg).status, Review.Status.PENDING)

    def test_vine_refuted_keeps_review_the_user_already_touched(self):
        process_message(fixture("016-fwd-pedido-intex-64761-colchon.eml"))
        pkg = Package.objects.get()
        pkg.state = Package.State.PICKED_UP
        pkg.picked_up_on = date(2026, 7, 10)
        pkg.save()
        _sync_review_for_package(pkg)
        review = Review.objects.get()
        review.notes = "Ya lo estoy probando"
        review.save()

        process_message(fixture("019-fwd-enviado-intex-64761-colchon.eml"))
        # Refuted as Vine, but the row survives — it's the user's now.
        self.assertEqual(Review.objects.count(), 1)
        pkg.refresh_from_db()
        self.assertFalse(pkg.is_vine)

    def test_non_vine_pedido_creates_review_before_receipt(self):
        process_message(
            fixture("180-fwd-pedido-amazon-basics-almohadillas-y-1-productos-mas.eml")
        )
        self.assertEqual(Package.objects.count(), 2)
        pkg = Package.objects.first()
        self.assertFalse(pkg.is_vine)
        review = Review.objects.get(package=pkg)
        self.assertEqual(review.status, Review.Status.PENDING)
        self.assertIsNone(review.due_on)
        self.assertFalse(Review.objects.received().filter(pk=review.pk).exists())

        pkg.state = Package.State.PICKED_UP
        pkg.picked_up_on = date(2026, 8, 3)
        pkg.save()
        _sync_review_for_package(pkg)

        review.refresh_from_db()
        self.assertTrue(Review.objects.received().filter(pk=review.pk).exists())
        self.assertEqual(review.due_on, date(2026, 8, 17))

    def test_genuine_vine_review_not_duplicated_across_lifecycle(self):
        process_message(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        self.assertEqual(Review.objects.count(), 1)  # created with the order
        process_message(fixture("007-fwd-enviado-cargador-inalambrico.eml"))
        self.assertEqual(Review.objects.count(), 1)  # still in transit, hidden

        process_message(fixture("008-fwd-paquete-listo-para-recogida-recoger-en-amazon-counter-le.eml"))
        self.assertEqual(Review.objects.count(), 1)  # awaiting pickup, hidden

        process_message(fixture("009-fwd-se-ha-recogido-cargador-inalambrico-magnetico-25w-con-us.eml"))
        self.assertEqual(Review.objects.count(), 1)  # same row, now visible

    def test_pickup_sets_review_due_on_14_days_out(self):
        for name in (
            "006-fwd-pedido-cargador-inalambrico.eml",
            "007-fwd-enviado-cargador-inalambrico.eml",
            "008-fwd-paquete-listo-para-recogida-recoger-en-amazon-counter-le.eml",
            "009-fwd-se-ha-recogido-cargador-inalambrico-magnetico-25w-con-us.eml",
        ):
            process_message(fixture(name))
        review = Review.objects.get()
        self.assertEqual(review.due_on, date(2026, 7, 22))  # picked up 2026-07-08 + 14

    def test_review_published_creates_review_when_none_pending(self):
        record, _ = process_message(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        self.assertTrue(record.processed, record.parse_error)
        review = Review.objects.get()
        self.assertEqual(review.status, Review.Status.PUBLISHED)
        self.assertEqual(review.asin, "B0GXK1FPTY")
        self.assertEqual(review.review_id, "R1IUNF3PY66WHI")
        self.assertEqual(review.title, "Carga rápido y los imanes agarran bien")
        self.assertEqual(review.rating, 4)
        self.assertTrue(review.text.endswith("ideal para..."))
        self.assertFalse(review.text_is_complete)  # only ever an excerpt
        self.assertIsNone(review.package)  # no matching package was ever seen

    def test_review_published_closes_matching_pending_review(self):
        process_message(fixture("006-fwd-pedido-cargador-inalambrico.eml"))
        pkg = Package.objects.get()
        pkg.state = Package.State.PICKED_UP
        pkg.picked_up_on = date(2026, 7, 8)
        pkg.save()
        _sync_review_for_package(pkg)
        review = Review.objects.get()
        self.assertEqual(review.status, Review.Status.PENDING)

        process_message(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        self.assertEqual(Review.objects.count(), 1)  # same row, not a second one
        review.refresh_from_db()
        self.assertEqual(review.status, Review.Status.PUBLISHED)
        self.assertEqual(review.package_id, pkg.pk)
        self.assertEqual(review.review_id, "R1IUNF3PY66WHI")

    def test_review_published_new_template_closes_pending_review(self):
        review = Review.objects.create(
            product_title="Producto de prueba", asin="B0NEWPROD1",
            status=Review.Status.PENDING,
        )
        record, _ = process_message(
            _tu_opinion_email("<review-tu-opinion-ingest@example.com>")
        )
        self.assertTrue(record.processed, record.parse_error)
        self.assertEqual(Package.objects.count(), 0)
        review.refresh_from_db()
        self.assertEqual(review.status, Review.Status.PUBLISHED)
        self.assertEqual(review.review_id, "RNEWREVIEW123")
        self.assertEqual(review.title, "Muy buen producto")
        self.assertEqual(review.rating, 5)
        self.assertEqual(review.text, "Cumple perfectamente y tiene buen acabado...")
        self.assertFalse(review.text_is_complete)
        self.assertEqual(review.published_on, date(2026, 11, 29))

    def test_review_published_prefers_approved_over_pending(self):
        pending = Review.objects.create(
            product_title="otro", asin="B0GXK1FPTY", status=Review.Status.PENDING,
        )
        approved = Review.objects.create(
            product_title="Cargador Inalámbrico (mío)", asin="B0GXK1FPTY",
            status=Review.Status.APPROVED, title="Mi propio título", rating=5,
        )
        process_message(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        approved.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(approved.status, Review.Status.PUBLISHED)
        self.assertEqual(approved.title, "Mi propio título")  # never overwritten
        self.assertEqual(pending.status, Review.Status.PENDING)  # untouched

    def test_late_review_email_matches_manually_published_row(self):
        review = Review.objects.create(
            product_title="Cargador Inalámbrico (mío)", asin="B0GXK1FPTY",
            status=Review.Status.PUBLISHED, approved_on=date(2026, 11, 20),
        )
        process_message(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        self.assertEqual(Review.objects.count(), 1)
        review.refresh_from_db()
        self.assertEqual(review.review_id, "R1IUNF3PY66WHI")
        self.assertIsNotNone(review.published_on)

    def test_review_published_closes_a_draft_keeping_the_users_own_text(self):
        # The point of writing the draft in Harvest: when the confirmation
        # email lands, the corpus gets the whole review the user wrote, not
        # the truncated excerpt the email carries.
        pending = Review.objects.create(
            product_title="otro", asin="B0GXK1FPTY", status=Review.Status.PENDING,
        )
        draft = Review.objects.create(
            product_title="Cargador Inalámbrico (mío)", asin="B0GXK1FPTY",
            status=Review.Status.DRAFT, title="Mi propio título", rating=5,
            text="El texto entero, escrito a mano y sin cortar.",
        )
        process_message(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        draft.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(draft.status, Review.Status.PUBLISHED)
        self.assertEqual(draft.title, "Mi propio título")
        self.assertEqual(draft.text, "El texto entero, escrito a mano y sin cortar.")
        self.assertTrue(draft.text_is_complete)
        self.assertEqual(pending.status, Review.Status.PENDING)  # the empty one is left alone

    def test_review_published_is_idempotent(self):
        process_message(
            fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        )
        self.assertEqual(Review.objects.count(), 1)
        # A stray re-forward of the very same confirmation must not duplicate it.
        msg = EmailMessage()
        msg["Subject"] = "Re-fwd"
        msg["Message-ID"] = "<second-copy@example.com>"
        raw = fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        from email import message_from_bytes, policy
        body = message_from_bytes(raw, policy=policy.default).get_body(
            preferencelist=("html", "plain"))
        msg.set_content(body.get_content(), subtype="html")
        record, _ = process_message(msg.as_bytes())
        self.assertEqual(Review.objects.count(), 1)
        self.assertIn("ya registrada", record.note)

    def test_home_delivery_creates_pending_review_for_vine(self):
        point = PickupPoint.objects.create(name="Mi Casa", kind=PickupPoint.Kind.HOME)
        pkg = Package.objects.create(
            pickup_point=point, description="Producto Vine Domicilio", asin="B0HOMEVINE",
            is_vine=True, state=Package.State.IN_TRANSIT,
        )
        self.assertEqual(Review.objects.count(), 0)

        # Process a home delivery email (DELIVERED)
        msg = EmailMessage()
        msg["Subject"] = "Entregado: Producto Vine Domicilio"
        msg["Date"] = "Wed, 15 Jul 2026 10:00:00 +0200"
        msg["Message-ID"] = "<delivered-home@example.com>"
        msg.set_content(f"Entregado hoy\nASIN: B0HOMEVINE\n{point.name}")
        
        # Or test via model transition + _sync_review_for_package directly
        pkg.state = Package.State.DELIVERED
        pkg.actual_arrival = date(2026, 7, 15)
        pkg.save()
        _sync_review_for_package(pkg)

        review = Review.objects.get(package=pkg)
        self.assertEqual(review.status, Review.Status.PENDING)
        self.assertEqual(review.due_on, date(2026, 7, 29))  # 15 Jul + 14 days

    def test_home_delivery_package_save_sets_existing_review_due_on(self):
        point = PickupPoint.objects.create(name="Casa", kind=PickupPoint.Kind.HOME)
        pkg = Package.objects.create(
            pickup_point=point, description="Calcetines", asin="B0CALCETINES",
            is_vine=True, state=Package.State.IN_TRANSIT,
        )
        review = Review.objects.create(
            package=pkg, product_title=pkg.description, asin=pkg.asin,
            status=Review.Status.PENDING, due_on=None,
        )
        # Admin or manual edit setting package to DELIVERED with actual_arrival
        pkg.state = Package.State.DELIVERED
        pkg.actual_arrival = date(2026, 8, 14)
        pkg.save()

        review.refresh_from_db()
        self.assertEqual(review.due_on, date(2026, 8, 28))

    def test_home_delivery_package_save_preserves_custom_due_on(self):
        point = PickupPoint.objects.create(name="Casa", kind=PickupPoint.Kind.HOME)
        pkg = Package.objects.create(
            pickup_point=point, description="Custom Due Product", asin="B0CUSTOM",
            is_vine=True, state=Package.State.IN_TRANSIT,
        )
        custom_date = date(2026, 10, 1)
        review = Review.objects.create(
            package=pkg, product_title=pkg.description, asin=pkg.asin,
            status=Review.Status.PENDING, due_on=custom_date,
        )
        pkg.state = Package.State.DELIVERED
        pkg.actual_arrival = date(2026, 8, 14)
        pkg.save()

        review.refresh_from_db()
        self.assertEqual(review.due_on, custom_date)

    def test_confirm_pickup_creates_pending_review_for_vine(self):
        point = PickupPoint.objects.create(name="UPS Office", kind=PickupPoint.Kind.CARRIER)
        pkg = Package.objects.create(
            pickup_point=point, description="Producto Carrier Vine", asin="B0CARRIERVINE",
            is_vine=True, state=Package.State.AWAITING_PICKUP, actual_arrival=date(2026, 7, 10),
        )
        self.assertEqual(Review.objects.count(), 0)

        # User confirms manual pickup via confirm_pickup view
        response = self.client.post(
            reverse("confirm_pickup", args=[pkg.pk]),
            {"picked_up_on": "2026-07-12"},
        )
        self.assertEqual(response.status_code, 200)

        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.PICKED_UP)
        review = Review.objects.get(package=pkg)
        self.assertEqual(review.status, Review.Status.PENDING)
        self.assertEqual(review.due_on, date(2026, 7, 26))  # 12 Jul + 14 days

    def test_multi_item_order_creates_separate_packages(self):
        # A multi-item order must create individual packages for each product,
        # never grouping them with '+' into a single row.
        msg_bytes = _amazon_email(
            "¡Gracias por tu pedido!",
            "Amazon Counter - Les Mesures AVDA SALORIA, 30 BAJO LLEIDA , 25700",
            order_id="408-1111111-1111111",
            item="Producto Alpha",
            asin="B000ALPHA1",
            extra_items=[
                ("Producto Beta", "B000BETA02"),
                ("Producto Gamma", "B000GAMMA3"),
            ],
        )
        record, _ = process_message(msg_bytes)
        self.assertTrue(record.processed)
        self.assertEqual(Package.objects.count(), 3)
        asins = set(Package.objects.values_list("asin", flat=True))
        self.assertEqual(asins, {"B000ALPHA1", "B000BETA02", "B000GAMMA3"})
        for pkg in Package.objects.all():
            self.assertNotIn("+", pkg.description)
            self.assertEqual(pkg.order_id, "408-1111111-1111111")
            self.assertFalse(pkg.is_vine)

    def test_multi_item_shipped_updates_all_items_with_shipment(self):
        # When products ship together in the same box, each package gets the
        # shipment_id without losing its individual description.
        order_bytes = _amazon_email(
            "¡Gracias por tu pedido!",
            "Amazon Counter - Les Mesures AVDA SALORIA, 30 BAJO LLEIDA , 25700",
            order_id="408-2222222-2222222",
            item="Organizador Consola",
            asin="B000SPIGEN",
            extra_items=[("Bandeja Silicona", "B000LANTU0")],
        )
        process_message(order_bytes)
        self.assertEqual(Package.objects.count(), 2)

        ship_msg = EmailMessage()
        ship_msg["Subject"] = "Enviado: Organizador Consola y 1 producto más"
        ship_msg["Message-ID"] = "<shipped-multi@example.com>"
        ship_msg["Date"] = "Wed, 14 Oct 2026 10:00:00 +0200"
        ship_msg.set_content(
            "<div>Tu paquete se ha enviado</div>"
            "<div>Llega el jueves, 15 de octubre</div>"
            "<div>Amazon Counter - Les Mesures AVDA SALORIA, 30 BAJO LLEIDA , 25700</div>"
            "<div>Pedido n.º</div><div>408-2222222-2222222</div>"
            '<a href="https://www.amazon.es/track?orderId=408-2222222-2222222&shipmentId=TcRdZ1MrY">Track</a>'
            '<a href="https://www.amazon.es/dp/B000SPIGEN/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/x.jpg" alt="Organizador Consola"></a>'
            '<a href="https://www.amazon.es/dp/B000LANTU0/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/y.jpg" alt="Bandeja Silicona"></a>',
            subtype="html",
        )
        process_message(ship_msg.as_bytes())

        p1 = Package.objects.get(asin="B000SPIGEN")
        p2 = Package.objects.get(asin="B000LANTU0")
        self.assertEqual(p1.shipment_id, "TcRdZ1MrY")
        self.assertEqual(p2.shipment_id, "TcRdZ1MrY")
        self.assertEqual(p1.description, "Organizador Consola")
        self.assertEqual(p2.description, "Bandeja Silicona")
        self.assertNotIn("+", p1.description)
        self.assertNotIn("+", p2.description)

    def test_split_shipment_ready_for_pickup_isolation(self):
        # In a split order, when box 1 arrives at the counter, box 2 (still in transit)
        # must not be marked awaiting_pickup.
        point = PickupPoint.objects.create(name="Counter Test", kind=PickupPoint.Kind.AMAZON_COUNTER, location_key="25700")
        pkg1 = Package.objects.create(
            pickup_point=point, order_id="408-3333333-3333333", shipment_id="BOX111",
            description="Box 1 Item", asin="B000BOX111", state=Package.State.IN_TRANSIT,
        )
        pkg2 = Package.objects.create(
            pickup_point=point, order_id="408-3333333-3333333", shipment_id="BOX222",
            description="Box 2 Item", asin="B000BOX222", state=Package.State.IN_TRANSIT,
        )

        ready_msg = EmailMessage()
        ready_msg["Subject"] = "Paquete listo para recogida"
        ready_msg["Message-ID"] = "<ready-box1@example.com>"
        ready_msg["Date"] = "Wed, 14 Oct 2026 14:00:00 +0200"
        ready_msg.set_content(
            "<h2>Listo para recogida</h2>"
            "<p>El paquete está listo para su recogida</p>"
            "<p>El código de recogida es 998877</p>"
            "<p>Amazon Counter - Test, 25700</p>"
            "<p>antes del 20 de octubre</p>"
            "<p>Pedido n.º 408-3333333-3333333</p>"
            '<a href="https://www.amazon.es/track?orderId=408-3333333-3333333&shipmentId=BOX111">Track</a>'
            '<a href="https://www.amazon.es/dp/B000BOX111/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/x.jpg" alt="Box 1 Item"></a>',
            subtype="html",
        )
        process_message(ready_msg.as_bytes())

        pkg1.refresh_from_db()
        pkg2.refresh_from_db()
        self.assertEqual(pkg1.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg1.pickup_code, "998877")
        self.assertEqual(pkg2.state, Package.State.IN_TRANSIT)
        self.assertEqual(pkg2.pickup_code, "")

    def test_consolidated_ready_for_pickup_updates_multiple_shipments(self):
        # When products from different shipments or orders arrive together at the
        # same pickup point and Amazon sends a single consolidated ready email
        # that only names one shipment_id in the tracking URL, all pictured items
        # must transition to awaiting_pickup.
        point = PickupPoint.objects.create(name="Counter Test", kind=PickupPoint.Kind.AMAZON_COUNTER, location_key="25700")
        pkg1 = Package.objects.create(
            pickup_point=point, order_id="408-1111111-1111111", shipment_id="BOX111",
            description="Item One", asin="B000ITEM01", state=Package.State.IN_TRANSIT,
        )
        pkg2 = Package.objects.create(
            pickup_point=point, order_id="408-2222222-2222222", shipment_id="BOX222",
            description="Item Two", asin="B000ITEM02", state=Package.State.IN_TRANSIT,
        )

        ready_msg = EmailMessage()
        ready_msg["Subject"] = "Paquete listo para recogida"
        ready_msg["Message-ID"] = "<ready-multi-shipments@example.com>"
        ready_msg["Date"] = "Thu, 15 Oct 2026 10:28:28 +0200"
        ready_msg.set_content(
            "<h2>Listo para recogida</h2>"
            "<p>El paquete está listo para su recogida</p>"
            "<p>El código de recogida es 785720</p>"
            "<p>Amazon Counter - Test, 25700</p>"
            "<p>antes del 22 de octubre</p>"
            "<p>Pedido n.º 408-1111111-1111111</p>"
            '<a href="https://www.amazon.es/track?orderId=408-1111111-1111111&shipmentId=BOX111">Track</a>'
            '<a href="https://www.amazon.es/dp/B000ITEM01/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/x.jpg" alt="Item One"></a>'
            '<a href="https://www.amazon.es/dp/B000ITEM02/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/y.jpg" alt="Item Two"></a>',
            subtype="html",
        )
        record, _ = process_message(ready_msg.as_bytes())
        self.assertTrue(record.processed)
        self.assertIn("2 paquetes actualizados", record.note)

        pkg1.refresh_from_db()
        pkg2.refresh_from_db()
        self.assertEqual(pkg1.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg1.pickup_code, "785720")
        self.assertEqual(pkg1.actual_arrival, date(2026, 10, 15))
        self.assertEqual(pkg1.deadline, date(2026, 10, 22))

        self.assertEqual(pkg2.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg2.pickup_code, "785720")
        self.assertEqual(pkg2.actual_arrival, date(2026, 10, 15))
        self.assertEqual(pkg2.deadline, date(2026, 10, 22))

    def test_consolidated_out_for_delivery_does_not_duplicate_sibling_order(self):
        # When two separate orders to the same destination are out for delivery
        # together, Amazon sends an "En reparto" email naming only the first order
        # while picturing items from both. The second item must NOT spawn a duplicate
        # package under the first order's id.
        home = PickupPoint.objects.create(name="Rosa - Can Salgot, Barcelona", kind=PickupPoint.Kind.HOME)
        pkg1 = Package.objects.create(
            pickup_point=home, order_id="408-1111111-1111111", shipment_id="BOX111",
            description="Item One", asin="B000ITEM01", state=Package.State.IN_TRANSIT,
            is_vine=True,
        )
        pkg2 = Package.objects.create(
            pickup_point=home, order_id="408-2222222-2222222", shipment_id="BOX222",
            description="Item Two", asin="B000ITEM02", state=Package.State.IN_TRANSIT,
            is_vine=True,
        )
        _sync_review_for_package(pkg1)
        _sync_review_for_package(pkg2)
        self.assertEqual(Review.objects.count(), 2)

        out_msg = EmailMessage()
        out_msg["Subject"] = "En reparto: Item One y 1 producto más"
        out_msg["Message-ID"] = "<out-multi-orders@example.com>"
        out_msg["Date"] = "Wed, 22 Oct 2026 10:00:00 +0200"
        out_msg.set_content(
            "<h2>En reparto</h2>"
            "<p>Llega hoy</p>"
            "<p>El paquete está en reparto</p>"
            "<p>Rosa - Can Salgot, Barcelona</p>"
            "<p>Pedido n.º 408-1111111-1111111</p>"
            '<a href="https://www.amazon.es/track?orderId=408-1111111-1111111&shipmentId=BOX111">Track</a>'
            '<a href="https://www.amazon.es/dp/B000ITEM01/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/x.jpg" alt="Item One"></a>'
            '<a href="https://www.amazon.es/dp/B000ITEM02/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/y.jpg" alt="Item Two"></a>',
            subtype="html",
        )
        record, _ = process_message(out_msg.as_bytes())
        self.assertTrue(record.processed)
        self.assertEqual(Package.objects.count(), 2)
        self.assertEqual(Review.objects.count(), 2)

        pkg1.refresh_from_db()
        pkg2.refresh_from_db()
        self.assertEqual(pkg1.state, Package.State.LAST_MILE)
        self.assertEqual(pkg2.state, Package.State.IN_TRANSIT)
        self.assertEqual(pkg2.order_id, "408-2222222-2222222")
        self.assertTrue(pkg2.is_vine)

        deliv_msg = EmailMessage()
        deliv_msg["Subject"] = "Entregado: Item One y 1 producto más"
        deliv_msg["Message-ID"] = "<deliv-multi-orders@example.com>"
        deliv_msg["Date"] = "Wed, 22 Oct 2026 12:00:00 +0200"
        deliv_msg.set_content(
            "<h2>¡Tu paquete se ha entregado!</h2>"
            "<p>Rosa - Can Salgot, Barcelona</p>"
            "<p>Pedido n.º 408-1111111-1111111</p>"
            '<a href="https://www.amazon.es/track?orderId=408-1111111-1111111&shipmentId=BOX111">Track</a>'
            '<a href="https://www.amazon.es/dp/B000ITEM01/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/x.jpg" alt="Item One"></a>'
            '<a href="https://www.amazon.es/dp/B000ITEM02/ref=fed_asin_title">'
            '<img src="https://m.media-amazon.com/images/I/y.jpg" alt="Item Two"></a>',
            subtype="html",
        )
        record2, _ = process_message(deliv_msg.as_bytes())
        self.assertTrue(record2.processed)
        self.assertEqual(Package.objects.count(), 2)
        self.assertEqual(Review.objects.count(), 2)

        pkg1.refresh_from_db()
        pkg2.refresh_from_db()
        self.assertEqual(pkg1.state, Package.State.DELIVERED)
        self.assertEqual(pkg2.state, Package.State.DELIVERED)
        self.assertTrue(pkg1.is_vine)
        self.assertTrue(pkg2.is_vine)



class PepeAddressTests(SimpleTestCase):
    """`Config.is_pepe_address`: the whole judgement about whether an Amazon
    destination line is really the shop's counter. Fragment matching, folded,
    against a list the user owns — because the exact wording Amazon prints
    for a saved address isn't knowable in advance."""

    def _config(self, addresses="Regència d'Urgell\nPepe y Dalda"):
        return Config(pepe_addresses=addresses)

    def test_the_street_is_recognized_however_it_is_spelled(self):
        # Three hands type this address (the user's, Amazon's, the shop's)
        # and they disagree on every accent and apostrophe in it.
        for line in ("Javier - c/Regència d'Urgell, 17, La Seu d'Urgell",
                     "Javier - C/REGENCIA D´URGELL 17, LA SEU D´URGELL",
                     "Casa - Regencia d’Urgell 17, Lleida",
                     "Pepe y Dalda - La Seu d'Urgell, Lleida"):
            self.assertTrue(self._config().is_pepe_address(line), line)

    def test_an_ordinary_home_address_is_not_the_shop(self):
        for line in ("Rosa - Can Salgot (lliça D'amunt), Barcelona",
                     "Charo - Torrevieja, Alicante",
                     # The town the shop is in, and the same apostrophe: near
                     # miss on purpose, since a relative lives there too.
                     "Marina - La Seu d'Urgell, Lleida"):
            self.assertFalse(self._config().is_pepe_address(line), line)

    def test_an_empty_list_matches_nothing(self):
        # The failure mode worth guarding: a blank (or whitespace-only) marker
        # is a substring of every line, so it would file every home delivery
        # as a trip to the shop.
        for addresses in ("", "   ", "\n\n  \n"):
            config = self._config(addresses)
            self.assertFalse(config.is_pepe_address(_HOME_DESTINATION), addresses)
            self.assertFalse(config.is_pepe_address(_PEPE_DESTINATION), addresses)

    def test_no_destination_at_all_is_not_the_shop(self):
        self.assertFalse(self._config().is_pepe_address(None))
        self.assertFalse(self._config().is_pepe_address(""))


class AmazonToPepeYDaldaTests(TestCase):
    """An Amazon order addressed to Pepe y Dalda's counter (user, 2026-07-31).

    The two worlds meet: it's an ordinary Amazon shipment — Pedido, Enviado,
    Entregado, Vine flag and all — but it lands where the shop's own parcels
    land, so it's a Pepe y Dalda package from the first email to the trip,
    and Amazon's "Entregado" is the start of that trip, not the end of the
    story."""

    ORDERED = "Gracias por tu pedido"
    SHIPPED = "Tu paquete se ha enviado"
    DELIVERED = "¡Tu paquete se ha entregado!"

    def _delivered(self, destination=_PEPE_DESTINATION, shipment_id="TcRdZ1MrY", **kwargs):
        return _amazon_email(self.DELIVERED, destination, arrives=None,
                             total=None, shipment_id=shipment_id, **kwargs)

    def test_an_order_to_the_shop_is_a_pepe_package_from_the_first_email(self):
        record, _ = process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.PEPE_Y_DALDA)
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)
        self.assertEqual(pkg.estimated_arrival, date(2026, 8, 3))  # "Llega el lunes"
        # Not filed as a relative's door on the way past.
        self.assertFalse(
            PickupPoint.objects.filter(kind=PickupPoint.Kind.HOME).exists())
        # Vine reads exactly as it does anywhere else: 0.00€ on the Pedido is
        # assumed Vine until an Enviado says otherwise.
        self.assertTrue(pkg.is_vine)

    def test_the_delivery_email_parks_it_on_the_counter(self):
        # The whole point: Amazon says "entregado" and means "handed over the
        # counter", so the trip is still owed. Landing on `delivered` would
        # mute the package and drop it off the board on the very day it
        # starts costing the user money.
        process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        process_message(_amazon_email(self.SHIPPED, _PEPE_DESTINATION,
                                       arrives="Llega el martes"))
        record, _ = process_message(self._delivered())
        self.assertTrue(record.processed, record.parse_error)
        self.assertEqual(Package.objects.count(), 1)  # one row all the way
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.AWAITING_PICKUP)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.PEPE_Y_DALDA)
        self.assertEqual(pkg.actual_arrival, date(2026, 7, 27))
        self.assertIsNone(pkg.deadline)  # the shop just holds it, forever
        self.assertIn("Pepe y Dalda", record.note)

    def test_a_delivery_anywhere_else_is_still_terminal(self):
        # Regression guard: the new branch must not touch the ordinary home
        # delivery, which really does end at the door.
        record, _ = process_message(self._delivered(_HOME_DESTINATION))
        self.assertTrue(record.processed, record.parse_error)
        pkg = Package.objects.get()
        self.assertEqual(pkg.state, Package.State.DELIVERED)
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.HOME)
        self.assertEqual(record.note, "")

    def test_a_re_forwarded_delivery_never_reopens_a_collected_package(self):
        process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        process_message(self._delivered())
        pkg = Package.objects.get()
        pkg.state = Package.State.PICKED_UP
        pkg.picked_up_on = date(2026, 7, 29)
        pkg.save()

        RawEmail.objects.all().delete()  # as if the mail came round again
        process_message(self._delivered())
        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.PICKED_UP)
        self.assertEqual(pkg.picked_up_on, date(2026, 7, 29))

    def test_it_shares_the_one_shop_row_with_the_shops_own_notices(self):
        # Both worlds land on the single PEPE_Y_DALDA point, which keeps the
        # shop's own signature as its name — that's the address the card
        # shows, and Amazon's rendering of it is not it.
        process_message(fixture("142-fwd-recepcion-carta.eml"))
        process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        self.assertEqual(
            PickupPoint.objects.filter(kind=PickupPoint.Kind.PEPE_Y_DALDA).count(), 1)
        self.assertEqual(Package.objects.count(), 2)  # a letter and an order
        point = PickupPoint.objects.get(kind=PickupPoint.Kind.PEPE_Y_DALDA)
        self.assertIn("Regència", point.name)
        self.assertEqual(point.packages.count(), 2)

    def test_it_keeps_its_amazon_tracking_link(self):
        # It's an Amazon order wherever it lands, and the tracker is the only
        # way to see where it actually is. The order id is what proves it —
        # the shop's own notices carry none, so they still get no link.
        process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        pkg = Package.objects.get()
        self.assertEqual(pkg.order_id, "404-9182736-4501122")
        pkg.item_id = "pgpgnqkstnkpwo"
        self.assertEqual(
            pkg.amazon_tracking_url,
            "https://www.amazon.es/progress-tracker/package"
            "?itemId=pgpgnqkstnkpwo&orderId=404-9182736-4501122&_encoding=UTF8&noPtRedirect=1&nodl=1",
        )

    def test_the_vine_review_waits_for_the_actual_pickup(self):
        # Delivery to the shop is not receipt: the row exists, but the reviews
        # page keeps it hidden while the product is still on the counter.
        process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        process_message(self._delivered())
        review = Review.objects.get()
        self.assertFalse(Review.objects.received().filter(pk=review.pk).exists())

        pkg = Package.objects.get()
        today = timezone.localdate()
        self.client.post(reverse("confirm_pickup", args=[pkg.pk]),
                         {"picked_up_on": today.isoformat()})
        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.PICKED_UP)
        review = Review.objects.get(package=pkg)
        self.assertEqual(review.due_on, today + timedelta(days=14))

    def test_a_redirection_to_the_shop_reclassifies_the_package(self):
        # The user re-routes an order to the shop after placing it: same row,
        # new destination, and with it a new category.
        process_message(_amazon_email(self.ORDERED, _HOME_DESTINATION))
        record, _ = process_message(_amazon_email(
            "Dirección de envío actualizada", _PEPE_DESTINATION,
            arrives="Llega el miércoles"))
        self.assertTrue(record.processed, record.parse_error)
        self.assertEqual(Package.objects.count(), 1)
        pkg = Package.objects.get()
        self.assertEqual(pkg.pickup_point.kind, PickupPoint.Kind.PEPE_Y_DALDA)
        self.assertEqual(pkg.state, Package.State.IN_TRANSIT)

    def test_the_address_list_is_editable_without_a_deploy(self):
        # The recovery path, and the reason this lives in the database: the
        # day Amazon words the destination line differently, the fix is one
        # admin field, not a release.
        config = Config.load()
        config.pepe_addresses = "Joguines Pepe & Dalda"
        config.save()
        process_message(_amazon_email(
            self.ORDERED, "Javier - Joguines Pepe & Dalda, La Seu d'Urgell"))
        self.assertEqual(Package.objects.get().pickup_point.kind,
                         PickupPoint.Kind.PEPE_Y_DALDA)

    def test_an_empty_address_list_leaves_every_delivery_at_home(self):
        config = Config.load()
        config.pepe_addresses = ""
        config.save()
        process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        self.assertEqual(Package.objects.get().pickup_point.kind,
                         PickupPoint.Kind.HOME)

    def test_the_board_reads_it_as_a_pepe_y_dalda_pickup(self):
        # End to end: teal chip walking on today (no deadline to go red
        # about), the shop's closing days on the card, the manual close — and
        # no "Tipo" row, since Amazon never sends letters and that question
        # only makes sense on one of the shop's own notices.
        process_message(_amazon_email(self.ORDERED, _PEPE_DESTINATION))
        process_message(self._delivered())
        pkg = Package.objects.get()

        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertIn(b'class="pkg src-pepe is-waiting', html)
        # No muted 🏠 anywhere: the trailing quote keeps this off the
        # stylesheet, which names every kind whether it's drawn or not.
        self.assertNotIn(b'is-delivered"', html)

        card = self.client.get(reverse("package_detail", args=[pkg.pk])).content
        self.assertIn(reverse("confirm_pickup", args=[pkg.pk]).encode(), card)
        self.assertIn("seguimiento en Amazon".encode(), card)
        self.assertIn(b"Pepe y Dalda", card)
        self.assertNotIn(b"<b>Tipo</b>", card)


class BackfillReviewsTests(TestCase):
    """The one-off that catches real data up to R1 (2026-07-23): Vine
    packages ingested before the hooks existed, and review_published emails
    that were correctly parsed but, under the old no-op handler, produced
    nothing."""

    def test_backfills_pending_review_for_pre_existing_vine_package(self):
        point = PickupPoint.objects.create(
            name="Amazon Locker - Test", kind=PickupPoint.Kind.AMAZON_LOCKER,
        )
        pkg = Package.objects.create(
            pickup_point=point, description="Viejo paquete Vine", asin="B0OLDVINE1",
            is_vine=True, state=Package.State.PICKED_UP,
            picked_up_on=date(2026, 6, 1),
        )
        result = backfill_reviews()
        self.assertEqual(result["packages"], 1)
        review = Review.objects.get(package=pkg)
        self.assertEqual(review.status, Review.Status.PENDING)
        self.assertEqual(review.due_on, date(2026, 6, 15))  # picked up + 14

    def test_backfill_is_idempotent(self):
        point = PickupPoint.objects.create(
            name="Amazon Locker - Test", kind=PickupPoint.Kind.AMAZON_LOCKER,
        )
        Package.objects.create(
            pickup_point=point, description="Viejo paquete Vine", is_vine=True,
            state=Package.State.PICKED_UP, picked_up_on=date(2026, 6, 1),
        )
        backfill_reviews()
        result = backfill_reviews()
        self.assertEqual(result["packages"], 0)  # already has one, second pass no-ops
        self.assertEqual(Review.objects.count(), 1)

    def test_backfill_replays_stranded_review_published_emails(self):
        raw = fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        RawEmail.objects.create(
            message_id="<stranded@example.com>", subject="Gracias por tu reseña",
            raw=raw.decode("utf-8", "replace"), processed=True,
            kind="review_published", note="Reseña publicada: sin acción de calendario",
        )
        result = backfill_reviews()
        self.assertEqual(result["emails"], 1)
        review = Review.objects.get()
        self.assertEqual(review.status, Review.Status.PUBLISHED)
        self.assertEqual(review.review_id, "R1IUNF3PY66WHI")
        record = RawEmail.objects.get(message_id="<stranded@example.com>")
        self.assertNotIn("sin acción", record.note)

    def test_backfill_replay_is_idempotent(self):
        raw = fixture("010-fwd-gracias-por-su-resena-de-cargador-inalambrico-mag-en-ama.eml")
        RawEmail.objects.create(
            message_id="<stranded-2@example.com>", subject="Gracias por tu reseña",
            raw=raw.decode("utf-8", "replace"), processed=True,
            kind="review_published", note="Reseña publicada: sin acción de calendario",
        )
        backfill_reviews()
        backfill_reviews()
        self.assertEqual(Review.objects.count(), 1)


def _junk_email(subject="Newsletter", mid="<junk-scan@example.com>"):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["Message-ID"] = mid
    msg.set_content("<p>Nada que procesar</p>", subtype="html")
    return msg.as_bytes()


@override_settings(
    GMAIL_IMAP_USER="viner@example.com",
    GMAIL_IMAP_APP_PASSWORD="app-password",
)
class ScanInboxTests(TestCase):
    """scan_inbox against a fake mailbox: idempotency and the Trash policy."""

    @override_settings(GMAIL_TRASH_PROCESSED=True)
    def test_processed_trashed_failures_kept(self):
        good = fixture("006-fwd-pedido-cargador-inalambrico.eml")
        bad = _junk_email()
        fake = FakeIMAP([(11, good), (22, bad)])

        stats = scan_inbox(connection_factory=lambda: fake)

        self.assertEqual(stats["new"], 1)  # only the parseable one
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["trashed"], 1)
        # Read-write session, and only the processed UID got the \Trash label.
        self.assertFalse(fake.readonly)
        trashed = [uid for uid, item, _ in fake.stored if item == "+X-GM-LABELS"]
        self.assertEqual(trashed, [11])
        # The unparseable one stays in the inbox and is flagged for the banner.
        self.assertTrue(
            RawEmail.objects.get(message_id="<junk-scan@example.com>").parse_error
        )

    @override_settings(GMAIL_TRASH_PROCESSED=True)
    def test_idempotent_scan_trashes_leftover_without_reprocessing(self):
        good = fixture("006-fwd-pedido-cargador-inalambrico.eml")
        # First scan ingests and trashes; imagine the trash didn't take and the
        # message is still there on the next sweep.
        scan_inbox(connection_factory=lambda: FakeIMAP([(11, good)]))
        second = FakeIMAP([(11, good)])
        stats = scan_inbox(connection_factory=lambda: second)

        self.assertEqual(stats["new"], 0)  # not reprocessed
        self.assertEqual(Package.objects.count(), 1)  # no duplicate
        # Still swept out of the inbox on the retry.
        self.assertEqual(
            [uid for uid, item, _ in second.stored if item == "+X-GM-LABELS"], [11]
        )

    @override_settings(GMAIL_TRASH_PROCESSED=True)
    def test_a_sweep_reprocesses_a_stored_failure_after_a_parser_fix(self):
        """The whole point of retrying failures (2026-07-31): deploying a
        parser fix is enough, the next sweep — worker or the topbar's ⟳ —
        clears the banner on its own. `manage.py reprocess` stays as the
        instant, no-IMAP version, not as the only way."""
        raw = fixture("006-fwd-pedido-cargador-inalambrico.eml")
        # Before the fix: the parser doesn't know this template. It's stored,
        # flagged, and left in the inbox.
        with patch("packages.ingest.parse_email",
                   side_effect=ParseError("Unrecognized email type")):
            first = FakeIMAP([(11, raw)])
            stats = scan_inbox(connection_factory=lambda: first)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(first.stored, [])  # kept, so the failure is visible
        self.assertEqual(Package.objects.count(), 0)  # a failure applies nothing

        # Deployed. The next sweep re-parses it in place — same row, no
        # re-forwarding, no IMAP round trip beyond the one it was doing anyway.
        second = FakeIMAP([(11, raw)])
        stats = scan_inbox(connection_factory=lambda: second)

        self.assertEqual(stats["fixed"], 1)
        self.assertEqual(stats["new"], 0)  # not new mail, and counted apart
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(RawEmail.objects.count(), 1)  # re-parsed, not re-stored
        record = RawEmail.objects.get()
        self.assertEqual(record.parse_error, "")  # banner clears
        self.assertTrue(record.processed)
        self.assertEqual(Package.objects.count(), 1)
        # And now that it's resolved, the same sweep sweeps it out of the inbox.
        self.assertEqual(
            [uid for uid, item, _ in second.stored if item == "+X-GM-LABELS"], [11]
        )

    @override_settings(GMAIL_TRASH_PROCESSED=True)
    def test_a_failure_that_still_does_not_parse_stays_quiet_and_stays_put(self):
        # Retrying every sweep must not turn a permanently unparseable email
        # (a newsletter that slipped in) into a warning every ten minutes: it
        # shouts once, when it first fails, then counts as KNOWN.
        bad = _junk_email()
        scan_inbox(connection_factory=lambda: FakeIMAP([(22, bad)]))
        second = FakeIMAP([(22, bad)])

        stats = scan_inbox(connection_factory=lambda: second)

        self.assertEqual(stats["failed"], 0)  # not re-counted
        self.assertEqual(stats["fixed"], 0)
        self.assertEqual(stats["new"], 0)
        self.assertEqual(second.stored, [])  # still in the inbox, still flagged
        self.assertTrue(RawEmail.objects.get().parse_error)

    def test_removing_a_failure_from_the_inbox_dismisses_it_and_back_restores(self):
        bad = _junk_email()
        scan_inbox(connection_factory=lambda: FakeIMAP([(22, bad)]))

        stats = scan_inbox(connection_factory=lambda: FakeIMAP([]))

        self.assertEqual(stats["dismissed"], 1)
        self.assertTrue(RawEmail.objects.get().dismissed)  # kept, only hidden

        stats = scan_inbox(connection_factory=lambda: FakeIMAP([(23, bad)]))

        self.assertEqual(stats["restored"], 1)
        self.assertFalse(RawEmail.objects.get().dismissed)

    def test_an_incomplete_sweep_dismisses_nothing(self):
        scan_inbox(connection_factory=lambda: FakeIMAP([(22, _junk_email())]))
        broken = FakeIMAP([(11, fixture("006-fwd-pedido-cargador-inalambrico.eml"))])
        real_uid = broken.uid
        broken.uid = lambda cmd, *args: (
            ("NO", [None]) if cmd == "fetch" else real_uid(cmd, *args))

        stats = scan_inbox(connection_factory=lambda: broken)

        self.assertEqual(stats["dismissed"], 0)
        self.assertFalse(RawEmail.objects.get().dismissed)

    @override_settings(GMAIL_TRASH_PROCESSED=False)
    def test_readonly_mode_never_touches_mailbox(self):
        good = fixture("006-fwd-pedido-cargador-inalambrico.eml")
        fake = FakeIMAP([(11, good)])

        stats = scan_inbox(connection_factory=lambda: fake)

        self.assertEqual(stats["new"], 1)
        self.assertEqual(stats["trashed"], 0)
        self.assertTrue(fake.readonly)
        self.assertEqual(fake.stored, [])  # nothing moved or flagged

    def test_two_sweeps_at_the_same_instant_apply_an_email_once(self):
        """The web's "procesar ahora" button and the worker's loop can now
        collide on the very same email. The Message-ID pre-check can't see an
        insert another connection hasn't committed yet, so the unique
        constraint is the real guard — and the loser must bail out *before*
        parsing: a Pepe y Dalda notice matches on nothing and always creates a
        row, so applying it twice means two packages for one letter."""
        raw = _pepe_email("Recepción carta", "Hemos recibido 1 carta para ti")
        real_create = RawEmail.objects.create

        def racing_create(**kwargs):
            # The other sweep gets there between our pre-check and our insert.
            real_create(**kwargs)
            raise IntegrityError("UNIQUE constraint failed: packages_rawemail.message_id")

        with patch.object(RawEmail.objects, "create", side_effect=racing_create):
            record, outcome = process_message(raw)

        self.assertEqual(outcome, Outcome.KNOWN)  # not ours to parse
        self.assertEqual(RawEmail.objects.count(), 1)
        self.assertEqual(record, RawEmail.objects.get())
        self.assertEqual(Package.objects.count(), 0)  # applied by the winner only


@override_settings(
    GMAIL_IMAP_USER="viner@example.com",
    GMAIL_IMAP_APP_PASSWORD="app-password",
    # The two full-page renders below draw the topbar's {% static %} logo,
    # which needs a collectstatic manifest this environment doesn't have.
    STORAGES={
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class ManualIngestTests(TestCase):
    """The topbar's ⟳ — an inbox sweep on demand, for the email that just
    landed and shouldn't have to wait for the worker's next cycle.

    The sweep itself is the worker's, already covered by ScanInboxTests. What's
    under test here is the button: that it's reachable from both sections, that
    it never runs on a GET, the one-line answer it leaves, and whether it asks
    the view behind it to refresh."""

    def test_the_calendar_offers_the_button(self):
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn(reverse("ingest_now"), html)
        self.assertIn('id="ingest-status"', html)

    def test_the_reviews_page_offers_it_too(self):
        # Shared topbar, and an ingest sweep can create or close a review.
        html = self.client.get(reverse("reviews_list")).content.decode()
        self.assertIn(reverse("ingest_now"), html)

    def test_a_get_never_sweeps(self):
        # A sweep talks IMAP and moves mail to Trash, so it stays behind POST:
        # no prefetch, crawl or stray link ever triggers one.
        with patch("packages.views.scan_now") as scan:
            response = self.client.get(reverse("ingest_now"))
        self.assertEqual(response.status_code, 405)
        scan.assert_not_called()

    def test_new_mail_is_reported_and_the_view_refreshes(self):
        stats = {"messages": 3, "new": 2, "fixed": 0, "failed": 0, "trashed": 2,
                 "dismissed": 0, "restored": 0}
        with patch("packages.views.scan_now", return_value=stats):
            response = self.client.post(reverse("ingest_now"))
        self.assertContains(response, "2 correos nuevos")
        # The grid behind the topbar is now stale: same trigger the manual
        # pickup fires, so it refetches itself in place.
        self.assertEqual(response["HX-Trigger"], "package-updated")

    def test_a_single_email_is_counted_in_the_singular(self):
        stats = {"messages": 1, "new": 1, "fixed": 0, "failed": 0, "trashed": 1,
                 "dismissed": 0, "restored": 0}
        with patch("packages.views.scan_now", return_value=stats):
            response = self.client.post(reverse("ingest_now"))
        self.assertContains(response, "1 correo nuevo")

    def test_nothing_new_says_so_and_leaves_the_view_alone(self):
        stats = {"messages": 0, "new": 0, "fixed": 0, "failed": 0, "trashed": 0,
                 "dismissed": 0, "restored": 0}
        with patch("packages.views.scan_now", return_value=stats):
            response = self.client.post(reverse("ingest_now"))
        self.assertContains(response, "Sin correos nuevos")
        self.assertFalse(response.has_header("HX-Trigger"))  # nothing changed

    def test_reprocessed_mail_is_reported_apart_from_new_mail(self):
        # Pressing ⟳ right after deploying a parser fix is exactly how the
        # user reaches for the button, so "sin correos nuevos" — technically
        # true, nothing new arrived — would read as "nothing happened".
        stats = {"messages": 1, "new": 0, "fixed": 1, "failed": 0, "trashed": 1,
                 "dismissed": 0, "restored": 0}
        with patch("packages.views.scan_now", return_value=stats):
            response = self.client.post(reverse("ingest_now"))
        self.assertContains(response, "1 correo reprocesado")
        self.assertNotContains(response, "bad")  # a fix isn't an error
        self.assertEqual(response["HX-Trigger"], "package-updated")  # banner clears

    def test_unparseable_mail_shows_up_on_the_pill_and_refreshes(self):
        # The red banner spells out what broke; the pill just points at it,
        # which is why the refresh has to happen for a failure too.
        stats = {"messages": 2, "new": 1, "fixed": 0, "failed": 1, "trashed": 1,
                 "dismissed": 0, "restored": 0}
        with patch("packages.views.scan_now", return_value=stats):
            response = self.client.post(reverse("ingest_now"))
        self.assertContains(response, "1 correo nuevo · 1 sin procesar")
        self.assertContains(response, "bad")  # in danger red
        self.assertEqual(response["HX-Trigger"], "package-updated")

    def test_a_mailbox_that_is_down_never_breaks_the_page(self):
        with patch("packages.views.scan_now", side_effect=OSError("timed out")):
            response = self.client.post(reverse("ingest_now"))
        self.assertContains(response, "No se pudo leer el buzón")
        self.assertFalse(response.has_header("HX-Trigger"))

    @override_settings(GMAIL_IMAP_USER="", GMAIL_IMAP_APP_PASSWORD="")
    def test_without_credentials_it_says_so_instead_of_trying(self):
        with patch("packages.views.scan_now") as scan:
            response = self.client.post(reverse("ingest_now"))
        scan.assert_not_called()
        self.assertContains(response, "Buzón sin configurar")

    def test_opening_the_app_sweeps_once_on_load(self):
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn(f'hx-post="{reverse("ingest_now")}?auto=1" hx-trigger="load"', html)

    def test_the_sweep_on_opening_stays_quiet_when_nothing_changed(self):
        stats = {"messages": 0, "new": 0, "fixed": 0, "failed": 0, "trashed": 0,
                 "dismissed": 0, "restored": 0}
        with patch("packages.views.scan_now", return_value=stats):
            response = self.client.post(reverse("ingest_now") + "?auto=1")
        self.assertEqual(response.content, b"")
        self.assertFalse(response.has_header("HX-Trigger"))

    def test_the_sweep_on_opening_still_reports_news(self):
        stats = {"messages": 1, "new": 1, "fixed": 0, "failed": 0, "trashed": 1,
                 "dismissed": 0, "restored": 0}
        with patch("packages.views.scan_now", return_value=stats):
            response = self.client.post(reverse("ingest_now") + "?auto=1")
        self.assertContains(response, "1 correo nuevo")
        self.assertEqual(response["HX-Trigger"], "package-updated")

    @override_settings(GMAIL_IMAP_USER="", GMAIL_IMAP_APP_PASSWORD="")
    def test_the_sweep_on_opening_is_silent_without_credentials(self):
        with patch("packages.views.scan_now") as scan:
            response = self.client.post(reverse("ingest_now") + "?auto=1")
        scan.assert_not_called()
        self.assertEqual(response.content, b"")

    def test_scan_now_is_the_worker_sweep_with_a_tighter_timeout(self):
        # Same scan_inbox, so the same ingestion — only the socket timeout
        # differs, so a stuck mailbox answers sooner than it does the worker.
        fake = FakeIMAP([(11, fixture("006-fwd-pedido-cargador-inalambrico.eml"))])
        with patch("packages.ingest.imaplib.IMAP4_SSL", return_value=fake) as imap:
            stats = scan_now()
        self.assertEqual(stats["new"], 1)
        self.assertEqual(Package.objects.count(), 1)
        self.assertEqual(imap.call_args.kwargs["timeout"], MANUAL_SCAN_TIMEOUT)
        self.assertLess(MANUAL_SCAN_TIMEOUT, 30)


class EstimateWordingTests(SimpleTestCase):
    """The card's "Llegada estimada" sentence and the chip's parenthetical,
    pinned at fixed dates so the actual Spanish is under test.

    Both read the same two fields (the estimate and, when the email gave a
    window, its end) against today, and neither may ever claim more than the
    email did — the whole point is that the user doesn't drive to a counter on
    the strength of a date Amazon already missed."""

    START, END = date(2026, 7, 24), date(2026, 7, 28)

    def _pkg(self, start=START, end=None):
        return Package(estimated_arrival=start, estimated_arrival_end=end)

    def test_single_day_still_ahead(self):
        line = _estimate_line(self._pkg(), date(2026, 7, 22))
        self.assertEqual(line, "viernes 24 de julio")
        self.assertEqual(_estimate_note(self._pkg(), date(2026, 7, 22)), "")

    def test_single_day_missed(self):
        today = date(2026, 7, 25)
        self.assertEqual(_estimate_line(self._pkg(), today),
                         "se esperaba el viernes 24 de julio · con retraso")
        self.assertEqual(_estimate_note(self._pkg(), today), "con retraso")

    def test_window_still_ahead_names_both_ends(self):
        pkg = self._pkg(end=self.END)
        self.assertEqual(
            _estimate_line(pkg, date(2026, 7, 22)),
            "entre el viernes 24 de julio y el martes 28 de julio",
        )
        # On the first day of the window it's still a promise, not a delay.
        self.assertEqual(_estimate_line(pkg, self.START),
                         "entre el viernes 24 de julio y el martes 28 de julio")
        self.assertEqual(_estimate_note(pkg, self.START), "")

    def test_window_already_running_counts_from_today(self):
        pkg = self._pkg(end=self.END)
        today = date(2026, 7, 25)
        self.assertEqual(_estimate_line(pkg, today), "entre hoy y el martes 28 de julio")
        self.assertEqual(_estimate_note(pkg, today), "hasta el 28 jul")

    def test_window_overrun_switches_to_the_past_tense(self):
        pkg = self._pkg(end=self.END)
        today = date(2026, 7, 29)
        self.assertEqual(
            _estimate_line(pkg, today),
            "se esperaba entre el viernes 24 de julio y el martes 28 de julio · con retraso",
        )
        self.assertEqual(_estimate_note(pkg, today), "con retraso")

    def test_window_across_two_months_keeps_the_month_on_both_ends(self):
        # "entre el 28 y el 2" would read as a day already gone: the month is
        # never dropped, in the sentence or in the chip's parenthetical.
        pkg = self._pkg(date(2026, 7, 28), date(2026, 8, 2))
        today = date(2026, 7, 30)
        self.assertEqual(_estimate_line(pkg, today), "entre hoy y el domingo 2 de agosto")
        self.assertEqual(_estimate_note(pkg, today), "hasta el 2 ago")

    def test_no_estimate_says_nothing(self):
        self.assertEqual(_estimate_line(Package(), date(2026, 7, 25)), "")
        self.assertEqual(_estimate_note(Package(), date(2026, 7, 25)), "")


class MapsUrlNormalizationTests(SimpleTestCase):
    def test_empty_or_none(self):
        self.assertEqual(normalize_maps_url(""), "")
        self.assertEqual(normalize_maps_url(None), "")
        self.assertEqual(normalize_maps_url("   "), "")

    def test_already_clean_search_url(self):
        url = "https://www.google.com/maps/search/?api=1&query=42.3551436,1.4561642"
        self.assertEqual(normalize_maps_url(url), url)

    def test_already_clean_search_url_with_place_id(self):
        url = "https://www.google.com/maps/search/?api=1&query=CARLIN%20LA%20SEU&query_place_id=ChIJYzPNj5DtpRIRjNKz3EEGMok"
        self.assertEqual(normalize_maps_url(url), url)

    def test_directions_url_converts_to_search_url(self):
        url = "https://www.google.com/maps/dir/?api=1&destination=42.3551436,1.4561642"
        self.assertEqual(
            normalize_maps_url(url),
            "https://www.google.com/maps/search/?api=1&query=42.3551436,1.4561642",
        )

    def test_dirty_directions_url_with_origin_and_hex_id(self):
        url = (
            "https://www.google.com/maps/dir/37.9669299,-0.7039628/"
            "CARLIN+LA+SEU,+Avinguda+del+Sal%C3%B2ria,+30,+25700+La+Seu+d'Urgell,+Lleida/"
            "@40.1682172,0.5233692,7z/data=!3m1!4b1!4m10!4m9!1m1!4e1!1m5!1m1!"
            "0x12a5ed908fcd3363:0x89320641dcb3d28c!2m2!1d1.4561642!2d42.3551436!3e0"
        )
        self.assertEqual(
            normalize_maps_url(url),
            "https://www.google.com/maps/search/?api=1&query=CARLIN%20LA%20SEU&query_place_id=ChIJYzPNj5DtpRIRjNKz3EEGMok",
        )

    def test_place_url_with_hex_id_and_name(self):
        url = (
            "https://www.google.com/maps/place/CARLIN+LA+SEU/@42.3551475,1.4535893,17z/data="
            "!3m1!4b1!4m6!3m5!1s0x12a5ed908fcd3363:0x89320641dcb3d28c!8m2!3d42.3551436!4d1.4561642"
            "!16s%2Fg%2F11fm6krtj6?entry=ttu&g_ep=EgoyMDI2MTAxMy4wIKXMDSoASAFQAw%3D%3D"
        )
        self.assertEqual(
            normalize_maps_url(url),
            "https://www.google.com/maps/search/?api=1&query=CARLIN%20LA%20SEU&query_place_id=ChIJYzPNj5DtpRIRjNKz3EEGMok",
        )

    def test_direct_place_id(self):
        self.assertEqual(
            normalize_maps_url("ChIJYzPNj5DtpRIRjNKz3EEGMok", default_label="Les Mesures"),
            "https://www.google.com/maps/search/?api=1&query=Les%20Mesures&query_place_id=ChIJYzPNj5DtpRIRjNKz3EEGMok",
        )

    def test_direct_hex_pair(self):
        self.assertEqual(
            normalize_maps_url("0x12a5ed908fcd3363:0x89320641dcb3d28c", default_label="Les Mesures"),
            "https://www.google.com/maps/search/?api=1&query=Les%20Mesures&query_place_id=ChIJYzPNj5DtpRIRjNKz3EEGMok",
        )

    def test_place_url_without_place_id_falls_back_to_coordinates(self):
        url = "https://www.google.com/maps/place/CARLIN/@42.3551436,1.4561642,17z/data=..."
        self.assertEqual(
            normalize_maps_url(url),
            "https://www.google.com/maps/search/?api=1&query=42.3551436,1.4561642",
        )

    def test_raw_coordinates_string(self):
        self.assertEqual(
            normalize_maps_url("42.3551436, 1.4561642"),
            "https://www.google.com/maps/search/?api=1&query=42.3551436,1.4561642",
        )

    @patch("urllib.request.urlopen")
    def test_short_share_link_expansion(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = (
            "https://www.google.com/maps/place/Descanso+Perfecto+-+C%2F+Orihuela/@37.9774514,-0.6877038,17z/"
            "data=!3m1!4b1!4m6!3m5!1s0xd63a948cc430bf7:0xec6d3f780c759c24!8m2!3d37.9774472!4d-0.6851289"
        )
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        short_url = "https://maps.app.goo.gl/BaS7v94ekvJqSncUA"
        self.assertEqual(
            normalize_maps_url(short_url),
            "https://www.google.com/maps/search/?api=1&query=Descanso%20Perfecto%20-%20C/%20Orihuela&query_place_id=ChIJ9wtDzEipYw0RJJx1DHg_bew",
        )


class CalendarViewTests(TestCase):
    """The calendar's rendering rules: the unknown-item placeholder and the one
    consolidated chip that stands in for a day's whole pickup haul."""

    def _point(self, name, kind, display_name="", maps_url=""):
        return PickupPoint.objects.create(
            name=name, kind=kind, display_name=display_name, maps_url=maps_url
        )

    def _picked(self, point, description, day):
        return Package.objects.create(
            pickup_point=point, state=Package.State.PICKED_UP,
            picked_up_on=day, description=description,
        )

    def _awaiting(self, point, description, deadline=None):
        return Package.objects.create(
            pickup_point=point, state=Package.State.AWAITING_PICKUP,
            description=description, deadline=deadline,
        )

    def _delivered(self, point, description, day):
        return Package.objects.create(
            pickup_point=point, state=Package.State.DELIVERED,
            actual_arrival=day, description=description,
        )

    def test_last_mile_chip_renders_with_is_last_mile_and_en_reparto_tag(self):
        point = self._point("Amazon Locker - Test", PickupPoint.Kind.AMAZON_LOCKER)
        today = timezone.localdate()
        Package.objects.create(
            pickup_point=point,
            description="Altavoz Portátil",
            state=Package.State.LAST_MILE,
            estimated_arrival=today,
            shipped_on=today - timedelta(days=2),
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertIn(b"is-last_mile", html)
        self.assertIn("En reparto".encode(), html)

    def test_carrier_pickup_gets_the_action_needed_chip(self):
        # A UPS delivery attempt (PickupPoint.Kind.CARRIER) has no known
        # deadline, but must never look like the calm, business-as-usual
        # "waiting" chip a normal Amazon/alt-store pickup gets — it needs an
        # active trip today (user, 2026-07-24).
        carrier = self._point("UPS", PickupPoint.Kind.CARRIER)
        pkg = Package.objects.create(
            pickup_point=carrier, state=Package.State.AWAITING_PICKUP,
            description="ONES Funda Magnética", carrier="UPS",
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertIn(b'is-action_needed"', html)
        self.assertNotIn(b'is-waiting"', html)
        self.assertIn("Recoger ya".encode(), html)

        detail = self.client.get(reverse("package_detail", args=[pkg.pk])).content
        self.assertIn("Recoger ya en el transportista".encode(), detail)

    def test_alt_store_awaiting_pickup_keeps_the_calm_waiting_chip(self):
        # Regression guard: the alt store also has no deadline, but it's mild
        # (a per-package €1, more after a while) — it must keep the original
        # passive "waiting" chip, not the carrier's louder one.
        store = self._point("Tienda de juguetes", PickupPoint.Kind.ALT_STORE)
        Package.objects.create(
            pickup_point=store, state=Package.State.AWAITING_PICKUP,
            description="Juguete",
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertIn(b'is-waiting"', html)
        self.assertNotIn(b'is-action_needed"', html)

    def test_pepe_y_dalda_chip_walks_forward_in_its_own_colour(self):
        # No deadline to go red about, so the urgency is the chip itself:
        # redrawn on today every day it isn't collected, with a note saying
        # how long it's been sitting there (user, 2026-07-25). And its own
        # source colour — Pepe y Dalda is a category beside Amazon and
        # "Otros", not a flavour of either.
        today = timezone.localdate()
        shop = self._point("Juguetes Pepe y Dalda · c/Regència d'Urgell, 17",
                           PickupPoint.Kind.PEPE_Y_DALDA)
        Package.objects.create(
            pickup_point=shop, state=Package.State.AWAITING_PICKUP,
            description="Carta para Marina", recipient="Marina",
            item_kind=Package.ItemKind.LETTER,
            actual_arrival=today - timedelta(days=3),
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        # The chip itself, not just the stylesheet that travels with it: its
        # own hue, and not the "Otros" bucket's.
        self.assertIn(b'class="pkg src-pepe is-waiting', html)
        self.assertNotIn(b'class="pkg src-store', html)
        # The day count — except on a Monday, when the shop is shut and the
        # note says so instead (its own test, below). Reading `today` and
        # then asserting a fixed note made this fail every Monday.
        self.assertIn(b"Listo (cerrado hoy)" if today.weekday() == 0
                       else b"Listo (3 d\xc3\xadas)", html)
        # Drawn on today, not on the day it arrived three days ago.
        day = self.client.get(
            reverse("day_detail", args=[today.isoformat()])).content
        self.assertIn("Carta para Marina".encode(), day)

    def test_freshly_arrived_deadline_less_package_says_no_days(self):
        # Day one: the chip's own position says everything, so the note stays
        # out of the way until there's something to nag about.
        today = timezone.localdate()
        shop = self._point("Pepe y Dalda", PickupPoint.Kind.PEPE_Y_DALDA)
        Package.objects.create(
            pickup_point=shop, state=Package.State.AWAITING_PICKUP,
            description="Paquete para Javier", actual_arrival=today,
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertIn(b"src-pepe", html)
        self.assertNotIn(b"d\xc3\xadas)", html)

    def _pepe_waiting(self, arrived_days_ago=2):
        shop = self._point("Juguetes Pepe y Dalda · c/Regència d'Urgell, 17",
                           PickupPoint.Kind.PEPE_Y_DALDA, display_name="Pepe y Dalda")
        return Package.objects.create(
            pickup_point=shop, state=Package.State.AWAITING_PICKUP,
            description="Carta para Marina", recipient="Marina",
            item_kind=Package.ItemKind.LETTER,
            actual_arrival=timezone.localdate() - timedelta(days=arrived_days_ago),
        )

    def _on_monday(self):
        """The board as it looks on a Monday. The Pepe chip always rides on
        today, so the shop's closing day is reached by moving "today", not by
        navigating the calendar."""
        monday = timezone.localdate()
        monday += timedelta(days=(7 - monday.weekday()) % 7 or 7)
        return monday

    def test_pepe_y_dalda_chip_warns_on_the_monday_it_is_shut(self):
        # The trap day (user, 2026-07-25): the chip still says "Listo", so
        # without a mark on it the calendar plans a trip to a shuttered door.
        # The day count gives way — how long it's waited is a nudge, "you
        # can't fetch it today" is a fact, and only one fits on a chip.
        pkg = self._pepe_waiting()
        monday = self._on_monday()
        with patch("packages.views.timezone.localdate", return_value=monday):
            html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
            card = self.client.get(
                reverse("package_detail", args=[pkg.pk])).content
        # The chip's own class, not the stylesheet that travels with it.
        self.assertIn(b"is-waiting pkg-closed", html)
        self.assertIn(b"Listo (cerrado hoy)", html)
        self.assertNotIn(b"d\xc3\xadas)", html)  # the count stepped aside
        self.assertIn("⚠ Hoy es lunes: Pepe y Dalda está cerrado.".encode(), card)

    def test_pepe_y_dalda_chip_is_calm_the_rest_of_the_week(self):
        pkg = self._pepe_waiting()
        tuesday = self._on_monday() + timedelta(days=1)
        with patch("packages.views.timezone.localdate", return_value=tuesday):
            html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
            card = self.client.get(
                reverse("package_detail", args=[pkg.pk])).content
        self.assertNotIn(b"is-waiting pkg-closed", html)
        self.assertNotIn(b"cerrado hoy", html)
        # The card still says when the shop shuts — quietly, no warning box.
        self.assertIn("Pepe y Dalda cierra los domingos y los lunes.".encode(), card)
        self.assertNotIn(b'class="modal-note warn"', card)

    def test_a_collected_package_gets_no_closing_warning(self):
        # Nothing left to plan: the shop's hours are trivia on a done row.
        shop = self._point("Juguetes Pepe y Dalda", PickupPoint.Kind.PEPE_Y_DALDA)
        monday = self._on_monday()
        pkg = Package.objects.create(
            pickup_point=shop, state=Package.State.PICKED_UP,
            description="Carta para Marina", picked_up_on=monday)
        with patch("packages.views.timezone.localdate", return_value=monday):
            html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
            card = self.client.get(
                reverse("package_detail", args=[pkg.pk])).content
        self.assertNotIn(b"is-waiting pkg-closed", html)
        self.assertNotIn(b"cerrado", card)

    def test_a_monday_never_warns_about_any_other_point(self):
        # The closing day belongs to one shop, not to the calendar.
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        store = self._point("Otra tienda", PickupPoint.Kind.ALT_STORE)
        monday = self._on_monday()
        for point in (counter, store):
            Package.objects.create(
                pickup_point=point, state=Package.State.AWAITING_PICKUP,
                description="Algo", actual_arrival=monday - timedelta(days=1))
        with patch("packages.views.timezone.localdate", return_value=monday):
            html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertNotIn(b"is-waiting pkg-closed", html)
        self.assertIn(b"Listo (1 d\xc3\xada)", html)

    def test_pepe_y_dalda_card_names_the_type_and_the_recipient(self):
        # The two things the notice carries that nothing else does — and the
        # recipient is what has to be said out loud at the counter.
        shop = self._point("Juguetes Pepe y Dalda · c/Regència d'Urgell, 17",
                           PickupPoint.Kind.PEPE_Y_DALDA)
        pkg = Package.objects.create(
            pickup_point=shop, state=Package.State.AWAITING_PICKUP,
            description="Carta para Marina", recipient="Marina",
            item_kind=Package.ItemKind.LETTER,
        )
        html = self.client.get(
            reverse("package_detail", args=[pkg.pk])).content
        self.assertIn(b"Tipo", html)
        self.assertIn(b"Carta", html)
        self.assertIn(b"Destinatario", html)
        self.assertIn(b"Marina", html)
        # The shop's own signature is the point label, address included.
        self.assertIn("Regència".encode(), html)

    def test_amazon_card_never_asks_parcel_or_letter(self):
        # Every non-Pepe row would answer "Paquete", which is noise.
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = Package.objects.create(
            pickup_point=counter, state=Package.State.AWAITING_PICKUP,
            description="Funda de móvil",
        )
        html = self.client.get(
            reverse("package_detail", args=[pkg.pk])).content
        self.assertNotIn(b"<b>Tipo</b>", html)

    def test_display_name_replaces_the_full_venue_name_on_the_card(self):
        # The stored name is the email's own wording and stays verbatim
        # (ingestion matches venues by it); the card prints the short name the
        # user wrote in the admin instead.
        counter = self._point(
            "Amazon Counter - Les Mesures AVDA SALORIA, 30 BAJO LLEIDA , 25700",
            PickupPoint.Kind.AMAZON_COUNTER)
        counter.display_name = "Les Mesures"
        counter.save()
        pkg = Package.objects.create(
            pickup_point=counter, state=Package.State.AWAITING_PICKUP,
            description="Funda de móvil",
        )
        html = self.client.get(
            reverse("package_detail", args=[pkg.pk])).content
        self.assertIn(b"Les Mesures", html)
        self.assertNotIn(b"AVDA SALORIA", html)

    def test_without_a_display_name_the_full_name_still_shows(self):
        home = self._point("Rosa - Can Salgot, Barcelona", PickupPoint.Kind.HOME)
        pkg = self._delivered(home, "Rampa para perro", timezone.localdate())
        html = self.client.get(
            reverse("package_detail", args=[pkg.pk])).content
        self.assertIn("Entrega a domicilio · Rosa - Can Salgot, Barcelona".encode(),
                      html)

    def test_display_name_reaches_the_prefixed_labels_too(self):
        # The kind prefix ("Entrega a domicilio · …") is rendering, so it
        # wraps the short name like it wraps the long one.
        home = self._point("Rosa - Can Salgot (lliça D'amunt), Barcelona",
                           PickupPoint.Kind.HOME)
        home.display_name = "Casa de Rosa"
        home.save()
        pkg = self._delivered(home, "Rampa para perro", timezone.localdate())
        html = self.client.get(
            reverse("package_detail", args=[pkg.pk])).content
        self.assertIn("Entrega a domicilio · Casa de Rosa".encode(), html)
        self.assertNotIn("lliça D".encode(), html)

    def test_same_day_same_point_pickups_collapse_into_one_chip(self):
        # Two things picked up the same day, at the same point: they become
        # one "N productos" recap chip that opens the consolidated card.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        self._picked(counter, "Mantel de flores", today)
        self._picked(counter, "Funda de móvil", today)

        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-picked"'), 1)  # one chip, not two
        self.assertIn(b"2 productos", html)
        self.assertIn(reverse("picked_detail", args=[today.isoformat(), counter.pk]).encode(), html)
        self.assertEqual(html.count(b'data-skeleton="recap"'), 1)  # its card is narrower

    def test_same_day_different_point_pickups_stay_separate(self):
        # Two different pickup points on the same day stay separate chips,
        # exactly like deliveries to different homes.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        locker = self._point("Amazon Locker - cebolla",
                             PickupPoint.Kind.AMAZON_LOCKER)
        pkg1 = self._picked(counter, "Mantel de flores", today)
        pkg2 = self._picked(locker, "Funda de móvil", today)

        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-picked"'), 2)
        self.assertIn(reverse("package_detail", args=[pkg1.pk]).encode(), html)
        self.assertIn(reverse("package_detail", args=[pkg2.pk]).encode(), html)
        self.assertNotIn(b"productos", html)

    def test_single_pickup_keeps_its_own_chip(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = self._picked(counter, "Mantel de flores", today)

        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-picked"'), 1)
        # A lone pickup still opens its own single-package card, not the recap.
        self.assertIn(reverse("package_detail", args=[pkg.pk]).encode(), html)
        self.assertNotIn(
            reverse("picked_detail", args=[today.isoformat()]).encode(), html)

    def test_picked_detail_lists_every_item_of_the_day(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        locker = self._point("Amazon Locker - cebolla",
                             PickupPoint.Kind.AMAZON_LOCKER)
        pkg1 = self._picked(counter, "Mantel de flores", today)
        pkg2 = self._picked(locker, "Funda de móvil", today)

        # 1-arg URL returns all items of that day across points
        html = self.client.get(
            reverse("picked_detail", args=[today.isoformat()])).content
        self.assertIn(b"Mantel de flores", html)
        self.assertIn("Funda de móvil".encode(), html)
        self.assertIn(reverse("package_detail", args=[pkg1.pk]).encode(), html)
        self.assertIn(reverse("package_detail", args=[pkg2.pk]).encode(), html)

        # 2-arg URL returns only items for that pickup point
        html_counter = self.client.get(
            reverse("picked_detail", args=[today.isoformat(), counter.pk])).content
        self.assertIn(b"Mantel de flores", html_counter)
        self.assertNotIn("Funda de móvil".encode(), html_counter)
        self.assertIn(b"Les Mesures", html_counter)

    def _delivered(self, point, description, day):
        return Package.objects.create(
            pickup_point=point, state=Package.State.DELIVERED,
            actual_arrival=day, description=description,
        )

    def test_same_day_same_address_deliveries_collapse_into_one_chip(self):
        # Two boxes landing at the same home the same day fold into one
        # "N productos" recap chip, same as the pickup recap.
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        self._delivered(home, "Mantel de flores", today)
        self._delivered(home, "Funda de móvil", today)

        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-delivered"'), 1)
        self.assertIn(b"2 productos", html)
        self.assertIn(
            reverse("delivered_detail", args=[today.isoformat(), home.pk]).encode(), html)

    def test_same_day_different_address_deliveries_stay_separate(self):
        # Two homes getting packages the same day is rare, and each is a
        # different person to tell what arrived — unlike pickups, these must
        # NOT fold into a single recap chip.
        today = timezone.localdate()
        home1 = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        home2 = self._point("Padres - Mataró", PickupPoint.Kind.HOME)
        pkg1 = self._delivered(home1, "Mantel de flores", today)
        pkg2 = self._delivered(home2, "Funda de móvil", today)

        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-delivered"'), 2)
        self.assertIn(reverse("package_detail", args=[pkg1.pk]).encode(), html)
        self.assertIn(reverse("package_detail", args=[pkg2.pk]).encode(), html)
        self.assertNotIn(b"productos", html)

    def test_delivered_detail_lists_every_item_of_the_address(self):
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        pkg1 = self._delivered(home, "Mantel de flores", today)
        pkg2 = self._delivered(home, "Funda de móvil", today)

        html = self.client.get(
            reverse("delivered_detail", args=[today.isoformat(), home.pk])).content
        self.assertIn(b"Mantel de flores", html)
        self.assertIn("Funda de móvil".encode(), html)
        self.assertIn(b"Can Salgot", html)
        self.assertIn(reverse("package_detail", args=[pkg1.pk]).encode(), html)
        self.assertIn(reverse("package_detail", args=[pkg2.pk]).encode(), html)

    def test_picked_up_package_detail_card_content(self):
        # A picked-up package modal must display its status as Recogido,
        # its Vine badge (if applicable), full description, expandable image,
        # tracking/order/product links, and must NOT show active prompts like
        # 'En el punto desde', 'Recoger antes del', or 'Ver código de barras'.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = Package.objects.create(
            pickup_point=counter,
            state=Package.State.PICKED_UP,
            picked_up_on=today,
            actual_arrival=today,
            deadline=today + timedelta(days=7),
            barcode_url="https://amazon.es/barcode/test",
            description="Altavoces Bluetooth Portátiles",
            is_vine=True,
            image_url="https://images-amazon.com/images/speaker.jpg",
            order_id="404-1234567-8901234",
            shipment_id="D01-9876543-2109876",
            asin="B08XYZ1234",
        )

        response = self.client.get(reverse("package_detail", args=[pkg.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content

        # Product details & status
        self.assertIn("Altavoces Bluetooth Portátiles".encode(), html)
        self.assertIn(b"Estado", html)
        self.assertIn(b"Recogido", html)
        self.assertIn(b"vine-badge", html)
        self.assertIn(b"Vine", html)
        self.assertIn(b"speaker.jpg", html)
        self.assertIn(b"modal-thumb", html)

        # Amazon links
        self.assertIn(b"404-1234567-8901234", html)
        self.assertIn(b"B08XYZ1234", html)
        self.assertIn(b"progress-tracker/package", html)
        self.assertIn(b"D01-9876543-2109876", html)

        # No active pickup prompts
        self.assertNotIn("En el punto desde".encode(), html)
        self.assertNotIn("Recoger antes del".encode(), html)
        self.assertNotIn("Ver código de barras de recogida".encode(), html)

    def test_package_detail_tracking_and_order_links_differ_with_item_id(self):
        # When an order has item_id, "Ver seguimiento" points to the item tracker
        # and "Ver pedido" points to order-details.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = Package.objects.create(
            pickup_point=counter,
            state=Package.State.IN_TRANSIT,
            description="FUTEI Fundas de Cojín",
            order_id="402-3956676-2679555",
            item_id="pgpgnqkstnkpwo",
            shipment_id="",
            estimated_arrival=today,
        )

        response = self.client.get(reverse("package_detail", args=[pkg.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()

        tracking_url_html = f"https://www.amazon.es/progress-tracker/package?itemId={pkg.item_id}&amp;orderId={pkg.order_id}&amp;_encoding=UTF8&amp;noPtRedirect=1&amp;nodl=1"
        order_url_html = f"https://www.amazon.es/gp/your-account/order-details?orderID={pkg.order_id}&amp;nodl=1"

        self.assertIn(tracking_url_html, html)
        self.assertIn(order_url_html, html)
        self.assertNotEqual(tracking_url_html, order_url_html)
        self.assertEqual(
            pkg.amazon_tracking_url,
            f"https://www.amazon.es/progress-tracker/package?itemId={pkg.item_id}&orderId={pkg.order_id}&_encoding=UTF8&noPtRedirect=1&nodl=1",
        )

    def test_package_detail_without_shipment_or_item_id_omits_tracking_link(self):
        # When neither shipment_id nor item_id exists, tracking is unavailable on Amazon
        # and would throw an error banner; the modal only renders "Ver pedido en Amazon".
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = Package.objects.create(
            pickup_point=counter,
            state=Package.State.IN_TRANSIT,
            description="FUTEI Fundas de Cojín",
            order_id="402-3956676-2679555",
            shipment_id="",
            item_id="",
            estimated_arrival=today,
        )

        response = self.client.get(reverse("package_detail", args=[pkg.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()

        self.assertNotIn("Ver seguimiento en Amazon", html)
        self.assertIn("Ver pedido en Amazon", html)

    def test_unknown_item_shows_placeholder_not_boilerplate(self):
        # A delivered package whose only name is the "N productos | N.º de
        # pedido …" subject boilerplate: the chip shows a clean placeholder and
        # never leaks the order number as if it were a product name.
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        Package.objects.create(
            pickup_point=home, state=Package.State.DELIVERED, actual_arrival=today,
            description="Entregado: 1 producto | N.º de pedido 404-7963783-4668345",
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertIn("Producto desconocido".encode(), html)
        self.assertNotIn(b"404-7963783-4668345", html)

    def test_ship_and_arrive_today_merges_into_one_shipped_chip(self):
        # "Enviado hoy, llega hoy": shipping fact and estimated arrival on the
        # same day become a single "Enviado (llega hoy)" chip — one mark, but
        # the arrival is still spelled out where the user looks for it.
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        Package.objects.create(
            pickup_point=home, state=Package.State.IN_TRANSIT,
            description="ivvi Pill Pockets", shipped_on=today,
            estimated_arrival=today,
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-shipped"'), 1)
        self.assertEqual(html.count(b'is-estimated"'), 0)
        self.assertIn(b"(llega hoy)", html)

    def test_ship_today_arrive_later_keeps_both_marks(self):
        # The normal case: shipped today, arrives in a few days — the dot and
        # the dashed box sit on different days, both worth showing.
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        Package.objects.create(
            pickup_point=home, state=Package.State.IN_TRANSIT,
            description="Colchón", shipped_on=today,
            estimated_arrival=today + timedelta(days=3),
        )
        html = self.client.get(reverse("home") + "?view=fortnight", HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-shipped"'), 1)
        self.assertEqual(html.count(b'is-estimated"'), 1)

    def test_missed_estimate_rides_on_today(self):
        # Amazon named a day and missed it. The package is still on its way,
        # so the dashed box moves to today instead of sitting in the past,
        # where it would be both false and out of sight (the board is read
        # forwards). The note keeps it from reading as "llega hoy".
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        promised = today - timedelta(days=2)
        Package.objects.create(
            pickup_point=home, state=Package.State.IN_TRANSIT,
            description="Veebmys Correa", estimated_arrival=promised,
        )
        stale = self.client.get(
            reverse("day_detail", args=[promised.isoformat()])).content
        self.assertNotIn(b"is-estimated", stale)

        html = self.client.get(
            reverse("day_detail", args=[today.isoformat()])).content
        self.assertIn(b"is-estimated", html)
        self.assertIn("(con retraso)".encode(), html)

    def test_running_window_rides_on_today_with_its_end(self):
        # Inside a delivery window: the chip is on today, but says how much
        # slack is left, so a trip isn't planned on the strength of it.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        end = today + timedelta(days=3)
        Package.objects.create(
            pickup_point=counter, state=Package.State.IN_TRANSIT,
            description="Veebmys Correa", estimated_arrival=today - timedelta(days=1),
            estimated_arrival_end=end,
        )
        html = self.client.get(
            reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertIn("is-estimated", html)
        self.assertIn(f"(hasta el {date_format(end, 'j b')})", html)

    def test_deadline_preview_moves_with_a_missed_estimate(self):
        # The forecast hangs off the arrival day we currently believe. Left on
        # the missed estimate it would paint red dashed boxes in the past —
        # the same incongruence, one step down the chain.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        Package.objects.create(
            pickup_point=counter, state=Package.State.IN_TRANSIT,
            description="Veebmys Correa", estimated_arrival=today - timedelta(days=10),
        )
        stale = self.client.get(reverse(
            "day_detail", args=[(today - timedelta(days=3)).isoformat()])).content
        self.assertNotIn(b"is-leaves_estimated", stale)

        html = self.client.get(reverse(
            "day_detail", args=[(today + timedelta(days=7)).isoformat()])).content
        self.assertIn(b"is-leaves_estimated", html)

    def test_shipped_today_with_a_missed_estimate_keeps_two_chips(self):
        # The "Enviado (llega hoy)" merge is about a promise landing on the
        # day it shipped. An estimate that only reached today by slipping is a
        # weaker statement and keeps its own chip to say so.
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        Package.objects.create(
            pickup_point=home, state=Package.State.IN_TRANSIT,
            description="Colchón", shipped_on=today,
            estimated_arrival=today - timedelta(days=1),
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertEqual(html.count(b'is-shipped"'), 1)
        self.assertEqual(html.count(b'is-estimated"'), 1)
        self.assertNotIn("(llega hoy)".encode(), html)

    def test_package_detail_spells_out_the_delivery_window(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = Package.objects.create(
            pickup_point=counter, state=Package.State.IN_TRANSIT,
            description="Veebmys Correa", estimated_arrival=today + timedelta(days=1),
            estimated_arrival_end=today + timedelta(days=5),
        )
        html = self.client.get(
            reverse("package_detail", args=[pkg.pk])).content.decode()
        self.assertIn("Llegada estimada", html)
        self.assertIn(f"y el {date_format(today + timedelta(days=5), r'l j \d\e F')}",
                      html)

    def test_in_transit_counter_previews_deadline_and_leaves(self):
        # Before the real "Entregado" email, an in-transit Counter package
        # forecasts its last-safe day and "se va" day from the estimated
        # arrival plus the observed 7-day grace (see _PREVIEW_GRACE_DAYS).
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        arrival = today + timedelta(days=2)
        Package.objects.create(
            pickup_point=counter, state=Package.State.IN_TRANSIT,
            description="Cargador", estimated_arrival=arrival,
        )
        last_safe = arrival + timedelta(days=6)
        leaves = arrival + timedelta(days=7)

        html = self.client.get(
            reverse("day_detail", args=[last_safe.isoformat()])).content
        self.assertIn(b'is-deadline_estimated"', html)
        self.assertIn("Último día (estimado)".encode(), html)

        html = self.client.get(
            reverse("day_detail", args=[leaves.isoformat()])).content
        self.assertIn(b'is-leaves_estimated"', html)
        self.assertIn("Se va (estimado)".encode(), html)

    def test_in_transit_locker_previews_deadline_and_leaves(self):
        # Same forecast, but a Locker's observed grace is 3 days, not 7.
        today = timezone.localdate()
        locker = self._point("Amazon Locker - cebolla",
                             PickupPoint.Kind.AMAZON_LOCKER)
        arrival = today + timedelta(days=2)
        Package.objects.create(
            pickup_point=locker, state=Package.State.IN_TRANSIT,
            description="Funda de móvil", estimated_arrival=arrival,
        )
        last_safe = arrival + timedelta(days=2)
        leaves = arrival + timedelta(days=3)

        html = self.client.get(
            reverse("day_detail", args=[last_safe.isoformat()])).content
        self.assertIn(b'is-deadline_estimated"', html)

        html = self.client.get(
            reverse("day_detail", args=[leaves.isoformat()])).content
        self.assertIn(b'is-leaves_estimated"', html)

    def test_home_and_alt_store_get_no_deadline_preview(self):
        # Neither ever has a real deadline, so forecasting one would be
        # actively misleading — no preview chips at all, on any day.
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        store = self._point("Juguetería", PickupPoint.Kind.ALT_STORE)
        arrival = today + timedelta(days=2)
        Package.objects.create(
            pickup_point=home, state=Package.State.IN_TRANSIT,
            description="Mantel", estimated_arrival=arrival,
        )
        Package.objects.create(
            pickup_point=store, state=Package.State.IN_TRANSIT,
            description="Puzzle", estimated_arrival=arrival,
        )
        for offset in range(0, 10):
            day = arrival + timedelta(days=offset)
            html = self.client.get(
                reverse("day_detail", args=[day.isoformat()])).content
            self.assertNotIn(b"is-deadline_estimated", html)
            self.assertNotIn(b"is-leaves_estimated", html)

    def test_preview_disappears_once_the_real_deadline_lands(self):
        # Once the "Entregado" email arrives (awaiting_pickup, real deadline
        # set), the forecast is superseded, not stacked alongside the real
        # waiting/deadline/leaves marks.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        Package.objects.create(
            pickup_point=counter, state=Package.State.AWAITING_PICKUP,
            description="Cargador", estimated_arrival=today - timedelta(days=1),
            actual_arrival=today, deadline=today + timedelta(days=7),
        )
        html = self.client.get(
            reverse("day_detail", args=[today.isoformat()])).content
        self.assertNotIn(b"is-deadline_estimated", html)
        self.assertNotIn(b"is-leaves_estimated", html)

    def test_package_detail_shows_preview_deadline_while_in_transit(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        arrival = today + timedelta(days=2)
        pkg = Package.objects.create(
            pickup_point=counter, state=Package.State.IN_TRANSIT,
            description="Cargador", estimated_arrival=arrival,
        )
        html = self.client.get(
            reverse("package_detail", args=[pkg.pk])).content.decode()
        self.assertIn("previsión", html)

    def test_calendar_always_uses_fortnight(self):
        # The retired month view and unknown view parameters fall back to the fortnight.
        phone = self.client.get(
            reverse("home"), HTTP_HX_REQUEST="true",
            HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 16; SM-S936B) Mobile Safari")
        self.assertIn(b"view-fortnight", phone.content)
        desktop = self.client.get(reverse("home"), HTTP_HX_REQUEST="true")
        self.assertIn(b"view-fortnight", desktop.content)
        self.assertIn(
            f"{reverse('home')}?view=fortnight&amp;anchor=".encode(),
            desktop.content,
        )
        stale = self.client.get(reverse("home") + "?view=month",
                                HTTP_HX_REQUEST="true")
        self.assertIn(b"view-fortnight", stale.content)
        self.assertNotIn(b"view-month", stale.content)
        explicit_desktop = self.client.get(reverse("home") + "?view=fortnight",
                                           HTTP_HX_REQUEST="true")
        self.assertIn(b"view-fortnight", explicit_desktop.content)

    def test_week_view_falls_back_to_default_view(self):
        # The week view has been retired; requesting it falls back safely.
        res_mobile = self.client.get(reverse("home") + "?view=week", HTTP_HX_REQUEST="true", HTTP_USER_AGENT="Mobile")
        self.assertIn(b"view-fortnight", res_mobile.content)
        self.assertNotIn(b"view-week", res_mobile.content)
        res_desktop = self.client.get(reverse("home") + "?view=week", HTTP_HX_REQUEST="true")
        self.assertIn(b"view-fortnight", res_desktop.content)
        self.assertNotIn(b"view-week", res_desktop.content)

    def test_calendar_view_selector_is_removed(self):
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertNotIn("cal-views", html)
        self.assertNotIn(">Mes</button>", html)

    def test_calendar_banner_shows_stuck_approved_reviews(self):
        # A review approved > 7 days ago surfaces in the calendar's parse-alert banner.
        today = timezone.localdate()
        review = Review.objects.create(
            product_title="Zapatillas Deportivas Retro",
            status=Review.Status.APPROVED,
            approved_on=today - timedelta(days=8),
        )
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertIn('<div class="parse-alert"', html)
        self.assertIn("Necesita revisión: falta el email de confirmación de Amazon", html)
        self.assertIn("Zapatillas Deportivas Retro", html)
        self.assertIn("reseña enviada hace 8 días", html)
        self.assertIn("email de confirmación suele llegar en 2 o 3 días", html)
        self.assertIn("Marcar como publicada", html)
        # The app's own confirmation modal, never the browser's confirm().
        self.assertIn(
            f'hx-get="{reverse("review_mark_published", args=[review.pk])}"', html,
        )
        self.assertNotIn("hx-confirm", html)
        self.assertNotIn(
            f'hx-get="{reverse("review_detail", args=[review.pk])}"', html,
        )

    def test_calendar_banner_clears_when_review_is_published(self):
        today = timezone.localdate()
        review = Review.objects.create(
            product_title="Zapatillas Deportivas Retro",
            status=Review.Status.APPROVED,
            approved_on=today - timedelta(days=8),
        )
        # Initially visible
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertIn("Zapatillas Deportivas Retro", html)
        self.assertIn('<div class="parse-alert"', html)

        # Marked as published
        review.status = Review.Status.PUBLISHED
        review.published_on = today
        review.save()

        # Banner clears
        html_cleared = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertNotIn('<div class="parse-alert"', html_cleared)
        self.assertNotIn("Zapatillas Deportivas Retro", html_cleared)

    @override_settings(STORAGES={
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })
    def test_brand_links_to_home(self):
        # The brand title in the topbar is an anchor pointing to the home page with HTMX swap.
        html = self.client.get(reverse("home")).content.decode()
        home_url = reverse("home")
        self.assertIn(f'<a class="brand" href="{home_url}"', html)

    @override_settings(
        STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
    )
    def test_scroll_calendar_to_today_script_rendered(self):
        # On phone fortnight view, auto-scroll script is rendered in base.html
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn("scrollCalendarToToday", html)
        self.assertIn("max-width: 699.98px", html)
        self.assertIn("calGrid.scrollTop = todayEl.offsetTop", html)

    def test_cal_grid_has_position_relative(self):
        # .cal-grid must have position: relative so todayEl.offsetTop is relative to it
        frag = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertIn("position: relative", frag)

    def test_day_number_badge_does_not_shrink(self):
        # .day .num must have flex-shrink: 0 and aspect-ratio: 1 so today's circle badge
        # doesn't get squished vertically when day cells are tightly packed with chips.
        frag = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertIn("flex-shrink: 0", frag)
        self.assertIn("aspect-ratio: 1", frag)

    def test_day_cell_opens_the_day_modal(self):
        # A day with chips carries the day-detail URL: the whole cell is the
        # tap target that blows the day up into the modal.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        self._picked(counter, "Mantel de flores", today)
        html = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertIn(reverse("day_detail", args=[today.isoformat()]).encode(), html)

    def test_fortnight_view_truncates_chips_with_more_indicator(self):
        # When a day in fortnight view has > 8 chips, chips from the 8th onwards
        # get .pkg-extra and a "+N más" button is shown.
        today = timezone.localdate()
        point = self._point("Fnac", PickupPoint.Kind.ALT_STORE)
        for i in range(10):
            Package.objects.create(
                pickup_point=point, state=Package.State.IN_TRANSIT,
                estimated_arrival=today, description=f"Producto {i}",
            )
        html = self.client.get(
            reverse("home") + "?view=fortnight", HTTP_HX_REQUEST="true"
        ).content.decode()
        self.assertIn("+3 más", html)
        self.assertIn('class="pkg pkg-more"', html)
        self.assertIn("pkg-extra", html.split("</style>")[1])

    def test_day_detail_lists_chips_with_a_way_back(self):
        # The day modal names the day's packages, and each chip's URL carries
        # from_day so the package card can draw its ‹ back to the day.
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = self._picked(counter, "Mantel de flores", today)
        html = self.client.get(
            reverse("day_detail", args=[today.isoformat()])).content
        self.assertIn("Mantel de flores".encode(), html)
        want = f"{reverse('package_detail', args=[pkg.pk])}?from_day={today.isoformat()}"
        self.assertIn(want.encode(), html)

    def test_day_detail_shows_pickup_point_and_home_emoji(self):
        today = timezone.localdate()
        locker = self._point("Amazon Locker - Bismuto",
                             PickupPoint.Kind.AMAZON_LOCKER,
                             display_name="Bismuto (Habaneras)")
        home = self._point("Charo - Torrevieja, Alicante",
                           PickupPoint.Kind.HOME,
                           display_name="Charo, Torrevieja")
        Package.objects.create(pickup_point=locker, description="Nebalia Pack de 2 Medias",
                               state=Package.State.IN_TRANSIT, estimated_arrival=today)
        Package.objects.create(pickup_point=home, description="Cargador Inalámbrico Coche",
                               state=Package.State.IN_TRANSIT, estimated_arrival=today)

        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertIn("Bismuto (Habaneras)", html)
        self.assertIn("🏠 Charo, Torrevieja", html)
        self.assertIn("pkg-meta", html)
        self.assertIn("pkg-name", html)

    def test_day_detail_rejects_a_bad_date(self):
        self.assertEqual(self.client.get("/day/not-a-date/").status_code, 404)

    def test_day_detail_shows_pickup_summary(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures")
        pepe = self._point("Pepe y Dalda", PickupPoint.Kind.PEPE_Y_DALDA)

        # 2 packages awaiting pickup at Les Mesures, 1 at Pepe y Dalda
        self._awaiting(counter, "Filtro de agua 1", today)
        self._awaiting(counter, "Filtro de agua 2", today)
        self._awaiting(pepe, "Libro de historietas", today)

        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertIn("Por recoger:", html)
        self.assertIn("2</b> Les Mesures", html)
        self.assertIn("1</b> Pepe y Dalda", html)

    def test_day_detail_summary_keeps_pending_pickups_out_of_estimates(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures")
        pepe = self._point("Pepe y Dalda", PickupPoint.Kind.PEPE_Y_DALDA)
        home = self._point("Casa", PickupPoint.Kind.HOME)

        # Two forecast products share one physical package; an already
        # arrived package remains only in the pickup summary. Deadline and
        # departure chips on the same day are not estimate-summary entries.
        Package.objects.create(pickup_point=counter, state=Package.State.IN_TRANSIT,
                               description="Filtro A", estimated_arrival=today,
                               pickup_code="897406")
        Package.objects.create(pickup_point=counter, state=Package.State.IN_TRANSIT,
                               description="Filtro B", estimated_arrival=today,
                               pickup_code="897406")
        self._awaiting(counter, "Último día", deadline=today + timedelta(days=1))
        self._awaiting(counter, "Se va", deadline=today)
        Package.objects.create(pickup_point=pepe, state=Package.State.AWAITING_PICKUP,
                               description="Libro", actual_arrival=today)

        # Home arrivals are outside the pickup-point summary.
        Package.objects.create(pickup_point=home, state=Package.State.IN_TRANSIT,
                               description="Casa prevista", estimated_arrival=today)
        self._delivered(home, "Casa entregada", today)

        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertIn("Por recoger:", html)
        self.assertIn("Pepe y Dalda", html.split("Por recoger:", 1)[1].split("</div>", 1)[0])
        estimates = html.split("Estimados:", 1)[1].split("</div>", 1)[0]
        self.assertIn("<b>1</b> <span class=\"summary-prod-note\">(2 productos)</span> Les Mesures", estimates)
        self.assertNotIn("Pepe y Dalda", estimates)
        self.assertNotIn("Casa", estimates)
        self.assertEqual(html.count('<div class="day-summary">'), 1)
        self.assertEqual(html.count('<div class="day-summary-line'), 2)

    def test_day_detail_hides_estimate_summary_without_a_forecast(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        home = self._point("Casa", PickupPoint.Kind.HOME)

        # A home forecast/delivery and a pickup deadline are not arrival
        # summary entries for a pickup point.
        Package.objects.create(pickup_point=home, state=Package.State.IN_TRANSIT,
                               description="Casa prevista", estimated_arrival=today)
        self._delivered(home, "Casa entregada", today)
        Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                               description="Ya en el punto", deadline=today + timedelta(days=1))

        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertNotIn("Estimados:", html)

    def test_day_detail_pickup_summary_ignores_home_and_picked(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures")
        home_pt = self._point("Casa", PickupPoint.Kind.HOME)

        # 1 picked up package at counter, 1 awaiting home delivery
        self._picked(counter, "Paquete recogido", today)
        self._delivered(home_pt, "Paquete a domicilio", today)

        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertNotIn("Por recoger:", html)

    def test_day_detail_shows_pickup_summary_maps_link(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures",
                              maps_url="https://www.google.com/maps/search/?api=1&query=42.3551436,1.4561642")
        self._awaiting(counter, "Filtro de agua", today)
        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertIn("Por recoger:", html)
        self.assertIn('href="https://www.google.com/maps/search/?api=1&amp;query=42.3551436,1.4561642"', html)
        self.assertIn('target="_blank"', html)
        self.assertIn('class="pickup-point-link"', html)
        self.assertIn('title="Ver en Google Maps"', html)
        self.assertIn("Les Mesures ↗</a>", html)

    def test_day_detail_shows_pickup_summary_with_grouped_packages(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures")
        # 3 products in one package (same pickup code), 1 individual product
        Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                               description="Producto A", deadline=today, pickup_code="897406")
        Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                               description="Producto B", deadline=today, pickup_code="897406")
        Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                               description="Producto C", deadline=today, pickup_code="897406")
        Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                               description="Producto D", deadline=today, pickup_code="123456")

        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertIn("Por recoger:", html)
        self.assertIn("<b>2</b>", html)
        self.assertIn("(4 productos)", html)
        self.assertIn("Les Mesures", html)

    def test_day_detail_groups_packages_sharing_pickup_code(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures")
        p1 = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                    description="Adviento Calendario", deadline=today, pickup_code="897406")
        p2 = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                    description="Llavero Coche", deadline=today, pickup_code="897406")
        p3 = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                    description="Cortadores Galleta", deadline=today, pickup_code="897406")
        p4 = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                    description="Alfombrilla Carga", deadline=today, pickup_code="999888")

        html = self.client.get(reverse("day_detail", args=[today.isoformat()])).content.decode()
        self.assertIn("pkg-group", html)
        self.assertIn("Paquete conjunto · 3 productos", html)
        self.assertIn("897406", html)
        self.assertIn("Adviento Calendario", html)
        self.assertIn("Llavero Coche", html)
        self.assertIn("Cortadores Galleta", html)
        self.assertIn("Alfombrilla Carga", html)

    def test_package_detail_shows_shared_sibling_packages(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures")
        p1 = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                    description="Adviento Calendario", deadline=today, pickup_code="897406")
        p2 = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                    description="Llavero Coche", deadline=today, pickup_code="897406")
        p3 = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                    description="Cortadores Galleta", deadline=today, pickup_code="897406")

        html = self.client.get(reverse("package_detail", args=[p1.pk]),
                               {"from_day": today.isoformat()}).content.decode()
        self.assertIn("modal-shared-box", html)
        self.assertIn("Mismo paquete", html)
        self.assertIn("Llavero Coche", html)
        self.assertIn("Cortadores Galleta", html)
        # It shouldn't list itself among the siblings
        self.assertNotIn("shared-box-item\">Adviento Calendario", html)
        self.assertIn(f"from_day={today.isoformat()}", html)

    def test_package_detail_no_shared_box_when_single_package(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures")
        pkg = Package.objects.create(pickup_point=counter, state=Package.State.AWAITING_PICKUP,
                                     description="Solo Paquete", deadline=today, pickup_code="555666")
        html = self.client.get(reverse("package_detail", args=[pkg.pk])).content.decode()
        self.assertNotIn("modal-shared-box", html)

    def test_package_detail_shows_maps_link(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER,
                              display_name="Les Mesures",
                              maps_url="https://www.google.com/maps/search/?api=1&query=42.3551436,1.4561642")
        pkg = self._awaiting(counter, "Filtro de agua", today)
        html = self.client.get(reverse("package_detail", args=[pkg.pk])).content.decode()
        self.assertIn('class="point-maps-link"', html)
        self.assertIn('href="https://www.google.com/maps/search/?api=1&amp;query=42.3551436,1.4561642"', html)
        self.assertIn('title="Ver en Google Maps"', html)
        self.assertNotIn("Cómo llegar en Google Maps ↗", html)

    def test_pickuppoint_save_normalizes_maps_url(self):
        dirty = (
            "https://www.google.com/maps/dir/37.9669299,-0.7039628/"
            "CARLIN/@40.1,0.5,7z/data=!3m1!4b1!4m10!4m9!1m1!4e1!1m5!1m1!1s0x0:0x0"
            "!2m2!1d1.4561642!2d42.3551436"
        )
        point = PickupPoint.objects.create(
            name="Test Point", kind=PickupPoint.Kind.AMAZON_COUNTER, maps_url=dirty
        )
        point.refresh_from_db()
        self.assertEqual(
            point.maps_url,
            "https://www.google.com/maps/search/?api=1&query=42.3551436,1.4561642",
        )

    def test_pickuppoint_save_normalizes_place_id(self):
        point = PickupPoint.objects.create(
            name="Amazon Counter - Les Mesures",
            display_name="Les Mesures",
            kind=PickupPoint.Kind.AMAZON_COUNTER,
            maps_url="ChIJYzPNj5DtpRIRjNKz3EEGMok",
        )
        point.refresh_from_db()
        self.assertEqual(
            point.maps_url,
            "https://www.google.com/maps/search/?api=1&query=Les%20Mesures&query_place_id=ChIJYzPNj5DtpRIRjNKz3EEGMok",
        )

    def test_pickuppoint_save_normalizes_full_maps_url(self):
        raw_url = (
            "https://www.google.com/maps/place/CARLIN+LA+SEU/@42.3551475,1.4535893,17z/data="
            "!3m1!4b1!4m6!3m5!1s0x12a5ed908fcd3363:0x89320641dcb3d28c!8m2!3d42.3551436!4d1.4561642"
            "!16s%2Fg%2F11fm6krtj6?entry=ttu&g_ep=EgoyMDI2MTAxMy4wIKXMDSoASAFQAw%3D%3D"
        )
        point = PickupPoint.objects.create(
            name="Amazon Counter - Les Mesures",
            display_name="Les Mesures",
            kind=PickupPoint.Kind.AMAZON_COUNTER,
            maps_url=raw_url,
        )
        point.refresh_from_db()
        self.assertEqual(
            point.maps_url,
            "https://www.google.com/maps/search/?api=1&query=CARLIN%20LA%20SEU&query_place_id=ChIJYzPNj5DtpRIRjNKz3EEGMok",
        )

    def test_package_detail_from_day_offers_the_way_back(self):
        today = timezone.localdate()
        counter = self._point("Amazon Counter - Les Mesures",
                              PickupPoint.Kind.AMAZON_COUNTER)
        pkg = self._picked(counter, "Mantel de flores", today)
        with_back = self.client.get(reverse("package_detail", args=[pkg.pk]),
                                    {"from_day": today.isoformat()}).content
        self.assertIn(reverse("day_detail", args=[today.isoformat()]).encode(),
                      with_back)
        bare = self.client.get(reverse("package_detail", args=[pkg.pk])).content
        self.assertNotIn(b"modal-prev", bare)

    def test_shipped_sorts_before_estimated_on_a_shared_day(self):
        # Two different packages marking the same day: the certain "Enviado"
        # must read before the "Estimado" guess.
        today = timezone.localdate()
        home = self._point("Rosa - Can Salgot", PickupPoint.Kind.HOME)
        Package.objects.create(
            pickup_point=home, state=Package.State.IN_TRANSIT,
            description="Recién enviado", shipped_on=today,
        )
        Package.objects.create(
            pickup_point=home, state=Package.State.IN_TRANSIT,
            description="Solo estimado", estimated_arrival=today,
        )
        html = self.client.get(
            reverse("home"), HTTP_HX_REQUEST="true").content.decode()
        self.assertLess(html.index("is-shipped"), html.index("is-estimated"))

    @override_settings(STORAGES={
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })  # the full-page branch renders the topbar's {% static %} logo, which
        # needs a collectstatic manifest this dev/test environment doesn't have
    def test_history_restore_request_gets_the_full_page_not_a_fragment(self):
        # htmx tags a post-cache-miss browser-back request with HX-Request
        # too, but replaces the *whole document* with the response — serving
        # it the bare #app-view fragment renders as raw, chromeless HTML.
        fragment = self.client.get(reverse("home"), HTTP_HX_REQUEST="true").content
        self.assertNotIn(b"<!doctype html>", fragment)

        restored = self.client.get(
            reverse("home"), HTTP_HX_REQUEST="true",
            HTTP_HX_HISTORY_RESTORE_REQUEST="true").content
        self.assertIn(b"<!doctype html>", restored)
        self.assertIn(b"app-topbar", restored)
        self.assertIn(b"app-bottombar", restored)
        self.assertIn(b"https://www.amazon.es/vine/vine-items?queue=potluck", restored)


class ManualPickupTests(TestCase):
    """The manual "ya lo he recogido" confirmation: the way out for the one
    pickup no email ever closes — a home delivery that failed and got
    diverted to a carrier's office, which leaves Amazon's lifecycle for good
    ("Entregado" on their side, nothing more ever sent)."""

    def setUp(self):
        self.today = timezone.localdate()
        self.carrier = PickupPoint.objects.create(
            name="UPS", kind=PickupPoint.Kind.CARRIER)
        self.pkg = Package.objects.create(
            pickup_point=self.carrier, state=Package.State.AWAITING_PICKUP,
            description="ONES Funda Magnética", carrier="UPS",
            actual_arrival=self.today - timedelta(days=3),
        )

    def _elsewhere(self, kind):
        point = PickupPoint.objects.create(name=f"Punto {kind}", kind=kind)
        return Package.objects.create(
            pickup_point=point, state=Package.State.AWAITING_PICKUP,
            description="Otro paquete")

    def test_carrier_pickup_offers_the_button(self):
        html = self.client.get(
            reverse("package_detail", args=[self.pkg.pk])).content
        self.assertIn(reverse("confirm_pickup", args=[self.pkg.pk]).encode(), html)

    def test_pepe_y_dalda_pickup_offers_the_button(self):
        # The shop's other no-email half: it says when something arrives and
        # never again, so the row only closes when the user says so.
        shop = PickupPoint.objects.create(
            name="Juguetes Pepe y Dalda", kind=PickupPoint.Kind.PEPE_Y_DALDA)
        pkg = Package.objects.create(
            pickup_point=shop, state=Package.State.AWAITING_PICKUP,
            description="Carta para Marina",
            actual_arrival=self.today - timedelta(days=2))
        html = self.client.get(reverse("package_detail", args=[pkg.pk])).content
        self.assertIn(reverse("confirm_pickup", args=[pkg.pk]).encode(), html)

        response = self.client.post(
            reverse("confirm_pickup", args=[pkg.pk]),
            {"picked_up_on": (self.today - timedelta(days=1)).isoformat()})
        pkg.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(pkg.state, Package.State.PICKED_UP)
        self.assertEqual(pkg.picked_up_on, self.today - timedelta(days=1))

    def test_alt_store_pickup_offers_the_button(self):
        # Alternative stores generate no pickup emails, so they can also be
        # confirmed manually from the card.
        store = PickupPoint.objects.create(
            name="Fnac", kind=PickupPoint.Kind.ALT_STORE)
        pkg = Package.objects.create(
            pickup_point=store, state=Package.State.AWAITING_PICKUP,
            description="Libro",
            actual_arrival=self.today - timedelta(days=2))
        html = self.client.get(reverse("package_detail", args=[pkg.pk])).content
        self.assertIn(reverse("confirm_pickup", args=[pkg.pk]).encode(), html)

        response = self.client.post(
            reverse("confirm_pickup", args=[pkg.pk]),
            {"picked_up_on": (self.today - timedelta(days=1)).isoformat()})
        pkg.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(pkg.state, Package.State.PICKED_UP)
        self.assertEqual(pkg.picked_up_on, self.today - timedelta(days=1))

    def test_alt_store_pickup_without_arrival_date_can_be_confirmed(self):
        store = PickupPoint.objects.create(
            name="Fnac", kind=PickupPoint.Kind.ALT_STORE)
        pkg = Package.objects.create(
            pickup_point=store, state=Package.State.AWAITING_PICKUP,
            description="Libro")
        html = self.client.get(reverse("confirm_pickup", args=[pkg.pk])).content
        self.assertNotIn(b'min="', html)
        response = self.client.post(
            reverse("confirm_pickup", args=[pkg.pk]),
            {"picked_up_on": self.today.isoformat()})
        self.assertEqual(response.status_code, 200)
        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.PICKED_UP)
        self.assertEqual(pkg.picked_up_on, self.today)

    def test_every_other_pickup_stays_email_driven(self):
        # Amazon locker/counter closes itself from the "Se ha recogido" email,
        # and home delivery is not a pickup trip: none offer the manual button.
        for kind in (PickupPoint.Kind.AMAZON_LOCKER,
                     PickupPoint.Kind.AMAZON_COUNTER,
                     PickupPoint.Kind.HOME):
            other = self._elsewhere(kind)
            url = reverse("confirm_pickup", args=[other.pk])
            html = self.client.get(
                reverse("package_detail", args=[other.pk])).content
            self.assertNotIn(url.encode(), html, kind)
            self.assertEqual(self.client.get(url).status_code, 404, kind)

    def test_terminal_package_offers_nothing_to_confirm(self):
        self.pkg.state = Package.State.PICKED_UP
        self.pkg.save()
        html = self.client.get(
            reverse("package_detail", args=[self.pkg.pk])).content
        self.assertNotIn(reverse("confirm_pickup", args=[self.pkg.pk]).encode(), html)
        # And the URL itself is closed, not just hidden.
        self.assertEqual(
            self.client.get(reverse("confirm_pickup", args=[self.pkg.pk])).status_code,
            404)

    def test_get_asks_for_the_day_without_changing_anything(self):
        html = self.client.get(
            reverse("confirm_pickup", args=[self.pkg.pk])).content
        self.assertIn(b'name="picked_up_on"', html)
        self.assertIn(f'value="{self.today.isoformat()}"'.encode(), html)
        # Bounded by the input too: never the future, never before it arrived.
        self.assertIn(f'max="{self.today.isoformat()}"'.encode(), html)
        self.assertIn(f'min="{self.pkg.actual_arrival.isoformat()}"'.encode(), html)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.AWAITING_PICKUP)

    def test_confirming_a_past_day_files_the_pickup_on_that_day(self):
        # The whole point of the dialog: picked up yesterday, confirmed today.
        yesterday = self.today - timedelta(days=1)
        response = self.client.post(
            reverse("confirm_pickup", args=[self.pkg.pk]),
            {"picked_up_on": yesterday.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.PICKED_UP)
        self.assertEqual(self.pkg.picked_up_on, yesterday)
        # The card comes back updated, and the stale chip behind it refreshes.
        self.assertIn(b"Recogido", response.content)
        self.assertEqual(response["HX-Trigger"], "package-updated")

        html = self.client.get(
            reverse("home") + f"?anchor={yesterday.isoformat()}",
            HTTP_HX_REQUEST="true",
        ).content
        self.assertIn(b'is-picked"', html)
        self.assertNotIn(b'is-action_needed"', html)

    def test_a_future_day_is_refused(self):
        response = self.client.post(
            reverse("confirm_pickup", args=[self.pkg.pk]),
            {"picked_up_on": (self.today + timedelta(days=1)).isoformat()})
        self.assertIn("futuro".encode(), response.content)
        self.assertNotIn("HX-Trigger", response)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.AWAITING_PICKUP)

    def test_a_day_before_it_arrived_is_refused(self):
        response = self.client.post(
            reverse("confirm_pickup", args=[self.pkg.pk]),
            {"picked_up_on": (self.pkg.actual_arrival - timedelta(days=1)).isoformat()})
        self.assertIn("todavía no estaba".encode(), response.content)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.AWAITING_PICKUP)

    def test_confirming_starts_the_review_clock(self):
        # A Vine pickup owes a review 14 days later, whether the email or the
        # user reported it (see ingest.set_review_due).
        self.pkg.is_vine = True
        self.pkg.save()
        Review.objects.create(package=self.pkg, product_title=self.pkg.description)
        self.client.post(reverse("confirm_pickup", args=[self.pkg.pk]),
                         {"picked_up_on": self.today.isoformat()})
        review = Review.objects.get(package=self.pkg)
        self.assertEqual(review.due_on, self.today + timedelta(days=14))

    def test_confirming_one_package_never_sweeps_the_point(self):
        # Unlike the email pickup, which sweeps the whole point because the
        # email is unreliable about its own scope: a tap on one card is not.
        # It matters most here: a CARRIER point dedups by carrier name, so two
        # failed deliveries share one "UPS" row while sitting in two different
        # physical offices (see PickupPoint.Kind.CARRIER).
        other = Package.objects.create(
            pickup_point=self.carrier, state=Package.State.AWAITING_PICKUP,
            description="Otro intento fallido", carrier="UPS")
        self.client.post(reverse("confirm_pickup", args=[self.pkg.pk]),
                         {"picked_up_on": self.today.isoformat()})
        other.refresh_from_db()
        self.assertEqual(other.state, Package.State.AWAITING_PICKUP)


class ManualArrivalTests(TestCase):
    """The manual "ya ha llegado" confirmation: for packages in transit with delay
    (such as home deliveries that never received an "entregado" email)."""

    def setUp(self):
        self.today = timezone.localdate()
        self.home = PickupPoint.objects.create(
            name="Rosa - Can Salgot", kind=PickupPoint.Kind.HOME)
        self.pkg = Package.objects.create(
            pickup_point=self.home, state=Package.State.IN_TRANSIT,
            description="Cargador USB",
            ordered_on=self.today - timedelta(days=5),
            shipped_on=self.today - timedelta(days=3),
            estimated_arrival=self.today - timedelta(days=1),
        )

    def test_delayed_in_transit_offers_the_button(self):
        html = self.client.get(
            reverse("package_detail", args=[self.pkg.pk])).content
        self.assertIn(reverse("confirm_arrival", args=[self.pkg.pk]).encode(), html)
        self.assertIn("Ya ha llegado".encode(), html)

    def test_not_delayed_in_transit_offers_nothing_to_confirm(self):
        self.pkg.estimated_arrival = self.today
        self.pkg.save()
        html = self.client.get(
            reverse("package_detail", args=[self.pkg.pk])).content
        self.assertNotIn(reverse("confirm_arrival", args=[self.pkg.pk]).encode(), html)
        self.assertEqual(
            self.client.get(reverse("confirm_arrival", args=[self.pkg.pk])).status_code,
            404)

    def test_running_window_offers_nothing_to_confirm(self):
        self.pkg.estimated_arrival = self.today - timedelta(days=1)
        self.pkg.estimated_arrival_end = self.today + timedelta(days=2)
        self.pkg.save()
        html = self.client.get(
            reverse("package_detail", args=[self.pkg.pk])).content
        self.assertNotIn(reverse("confirm_arrival", args=[self.pkg.pk]).encode(), html)
        self.assertEqual(
            self.client.get(reverse("confirm_arrival", args=[self.pkg.pk])).status_code,
            404)

    def test_expired_window_offers_the_button(self):
        self.pkg.estimated_arrival = self.today - timedelta(days=4)
        self.pkg.estimated_arrival_end = self.today - timedelta(days=1)
        self.pkg.save()
        html = self.client.get(
            reverse("package_detail", args=[self.pkg.pk])).content
        self.assertIn(reverse("confirm_arrival", args=[self.pkg.pk]).encode(), html)

    def test_terminal_or_awaiting_package_offers_nothing(self):
        for state in (Package.State.DELIVERED, Package.State.AWAITING_PICKUP, Package.State.PICKED_UP):
            self.pkg.state = state
            self.pkg.save()
            html = self.client.get(
                reverse("package_detail", args=[self.pkg.pk])).content
            self.assertNotIn(reverse("confirm_arrival", args=[self.pkg.pk]).encode(), html)
            self.assertEqual(
                self.client.get(reverse("confirm_arrival", args=[self.pkg.pk])).status_code,
                404)

    def test_get_asks_for_the_day_without_changing_anything(self):
        html = self.client.get(
            reverse("confirm_arrival", args=[self.pkg.pk])).content
        self.assertIn(b'name="actual_arrival"', html)
        self.assertIn(f'value="{self.today.isoformat()}"'.encode(), html)
        self.assertIn(f'max="{self.today.isoformat()}"'.encode(), html)
        self.assertIn(f'min="{self.pkg.shipped_on.isoformat()}"'.encode(), html)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.IN_TRANSIT)

    def test_confirming_arrival_sets_actual_arrival_and_delivered(self):
        yesterday = self.today - timedelta(days=1)
        response = self.client.post(
            reverse("confirm_arrival", args=[self.pkg.pk]),
            {"actual_arrival": yesterday.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.DELIVERED)
        self.assertEqual(self.pkg.actual_arrival, yesterday)
        self.assertIn(b"Entregado", response.content)
        self.assertEqual(response["HX-Trigger"], "package-updated")

        # Calendar reflects the delivered status on that day
        html = self.client.get(
            reverse("home") + f"?anchor={yesterday.isoformat()}",
            HTTP_HX_REQUEST="true",
        ).content
        self.assertIn(b'is-delivered"', html)

    def test_a_future_day_is_refused(self):
        response = self.client.post(
            reverse("confirm_arrival", args=[self.pkg.pk]),
            {"actual_arrival": (self.today + timedelta(days=1)).isoformat()})
        self.assertIn("futuro".encode(), response.content)
        self.assertNotIn("HX-Trigger", response)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.IN_TRANSIT)

    def test_a_day_before_shipping_is_refused(self):
        response = self.client.post(
            reverse("confirm_arrival", args=[self.pkg.pk]),
            {"actual_arrival": (self.pkg.shipped_on - timedelta(days=1)).isoformat()})
        self.assertIn("no se había enviado".encode(), response.content)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.IN_TRANSIT)

    def test_a_day_before_ordering_without_shipping_is_refused(self):
        self.pkg.shipped_on = None
        self.pkg.save()
        response = self.client.post(
            reverse("confirm_arrival", args=[self.pkg.pk]),
            {"actual_arrival": (self.pkg.ordered_on - timedelta(days=1)).isoformat()})
        self.assertIn("no se había pedido".encode(), response.content)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.state, Package.State.IN_TRANSIT)

    def test_confirming_starts_the_review_clock(self):
        self.pkg.is_vine = True
        self.pkg.save()
        Review.objects.create(package=self.pkg, product_title=self.pkg.description)
        yesterday = self.today - timedelta(days=1)
        self.client.post(reverse("confirm_arrival", args=[self.pkg.pk]),
                         {"actual_arrival": yesterday.isoformat()})
        review = Review.objects.get(package=self.pkg)
        self.assertEqual(review.due_on, yesterday + timedelta(days=14))

    def test_confirming_one_package_never_affects_another(self):
        other = Package.objects.create(
            pickup_point=self.home, state=Package.State.IN_TRANSIT,
            description="Otro paquete en camino",
            estimated_arrival=self.today - timedelta(days=2))
        self.client.post(reverse("confirm_arrival", args=[self.pkg.pk]),
                         {"actual_arrival": self.today.isoformat()})
        other.refresh_from_db()
        self.assertEqual(other.state, Package.State.IN_TRANSIT)


class ResponsivenessTests(TestCase):
    """A tap is answered while the sweep fired on opening the app still runs."""

    def test_the_web_server_handles_requests_in_parallel(self):
        # gunicorn's default is one request at a time: every tap queued behind
        # the mailbox.
        command = (settings.BASE_DIR / "Dockerfile").read_text().splitlines()[-1]
        self.assertRegex(command, r"gunicorn .*--threads ([2-9]|\d\d)")

    @override_settings(STORAGES={
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })
    def test_both_apps_carry_the_modal_skeleton(self):
        for name in ("home", "reviews_list"):
            with self.subTest(name):
                self.assertContains(self.client.get(reverse(name)),
                                    '<template id="modal-skeleton">', count=1)


class StatsTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.point = PickupPoint.objects.create(
            name="Amazon Counter - Les Mesures",
            display_name="Les Mesures",
            kind=PickupPoint.Kind.AMAZON_COUNTER,
        )

    def test_stats_button_in_calendar(self):
        response = self.client.get(reverse("home"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'class="cal-stats-btn"', response.content)
        self.assertIn(b'hx-disabled-elt="this"', response.content)
        self.assertContains(response, f'hx-get="{reverse("stats_modal")}"', count=1)
        self.assertContains(response, 'data-skeleton="tall"', count=1)
        # Computed on the tap, never in the background of every calendar load.
        self.assertNotContains(response, 'hx-trigger="load"')

    def test_stats_modal_empty_database(self):
        response = self.client.get(reverse("stats_modal"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "packages/_stats_modal.html")
        self.assertIn("Estadísticas de envíos".encode(), response.content)
        self.assertIn("Volumen de pedidos".encode(), response.content)
        self.assertIn("Velocidad entre estados".encode(), response.content)

    def test_stats_computation_with_data(self):
        from .stats import get_delivery_stats

        now = timezone.now()
        pkg = Package.objects.create(
            pickup_point=self.point,
            description="Paquete Test",
            ordered_on=self.today - timedelta(days=5),
            shipped_on=self.today - timedelta(days=3),
            estimated_arrival=self.today - timedelta(days=1),
            actual_arrival=self.today - timedelta(days=1),
            picked_up_on=self.today,
            state=Package.State.PICKED_UP,
        )
        RawEmail.objects.create(
            message_id="msg-ord-1",
            kind="ordered",
            package=pkg,
            received_at=now - timedelta(hours=120),
        )
        RawEmail.objects.create(
            message_id="msg-shp-1",
            kind="shipped",
            package=pkg,
            received_at=now - timedelta(hours=72),
        )
        RawEmail.objects.create(
            message_id="msg-ofd-1",
            kind="out_for_delivery",
            package=pkg,
            received_at=now - timedelta(hours=28),
        )
        RawEmail.objects.create(
            message_id="msg-ready-1",
            kind="ready_for_pickup",
            package=pkg,
            received_at=now - timedelta(hours=24),
        )
        RawEmail.objects.create(
            message_id="msg-pck-1",
            kind="picked_up",
            package=pkg,
            received_at=now - timedelta(hours=4),
        )

        stats = get_delivery_stats()
        self.assertEqual(stats["volume"]["total"], 1)
        self.assertEqual(stats["velocity"]["ordered_to_shipped"]["count"], 1)
        self.assertEqual(stats["velocity"]["shipped_to_arrival"]["count"], 1)
        self.assertEqual(stats["velocity"]["last_mile_to_arrival"]["count"], 1)
        self.assertEqual(stats["velocity"]["waiting_to_pickup"]["count"], 1)
        self.assertEqual(stats["velocity"]["cycle_total"]["count"], 1)
        self.assertAlmostEqual(stats["velocity"]["ordered_to_shipped"]["mean"], 48.0, places=1)
        self.assertAlmostEqual(stats["velocity"]["last_mile_to_arrival"]["mean"], 4.0, places=1)
        self.assertEqual(stats["punctuality"]["on_time"], 1)
        self.assertEqual(stats["punctuality"]["on_time_pct"], 100)
        self.assertEqual(len(stats["destinations"]), 1)
        self.assertEqual(stats["destinations"][0]["name"], "Les Mesures")

        response = self.client.get(reverse("stats_modal"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Les Mesures".encode(), response.content)
        self.assertIn("4,0 h".encode(), response.content)


class CancelledAndReturnedPackageTests(TestCase):
    def test_cancelled_email_marks_package_cancelled_and_cleans_pending_review(self):
        point = PickupPoint.objects.create(name="Counter", kind=PickupPoint.Kind.AMAZON_COUNTER)
        pkg = Package.objects.create(
            pickup_point=point,
            order_id="404-9182736-4501122",
            state=Package.State.IN_TRANSIT,
            ordered_on=date(2026, 10, 13),
            estimated_arrival=date(2026, 10, 23),
            is_vine=True,
            description="Bolso",
        )
        review = Review.objects.create(
            package=pkg,
            product_title="Bolso",
            status=Review.Status.PENDING,
        )
        eml = _amazon_email(
            "Tu producto se ha cancelado",
            "Amazon Counter - Les Mesures",
            subject="Producto cancelado para tu Amazon.es pedido n.º 404-9182736-4501122",
            order_id="404-9182736-4501122",
            arrives=None,
            total=None,
            sent="Fri, 23 Oct 2026 09:00:00 +0200",
        )
        record, outcome = process_message(eml)
        self.assertEqual(outcome, Outcome.NEW)
        pkg.refresh_from_db()
        self.assertEqual(pkg.state, Package.State.CANCELLED)
        self.assertEqual(pkg.cancelled_on, date(2026, 10, 23))
        self.assertFalse(Review.objects.filter(pk=review.pk).exists())

    def test_marks_for_cancelled_and_returned_packages(self):
        point = PickupPoint.objects.create(name="Counter", kind=PickupPoint.Kind.AMAZON_COUNTER)
        pkg_cancelled = Package.objects.create(
            pickup_point=point,
            order_id="404-1111111-1111111",
            state=Package.State.CANCELLED,
            ordered_on=date(2026, 10, 13),
            cancelled_on=date(2026, 10, 23),
        )
        pkg_returned = Package.objects.create(
            pickup_point=point,
            order_id="404-2222222-2222222",
            state=Package.State.RETURNED,
            ordered_on=date(2026, 10, 10),
            returned_on=date(2026, 10, 20),
        )
        self.assertEqual(_marks(pkg_cancelled, date(2026, 10, 25)),
                         [(date(2026, 10, 23), "cancelled", "")])
        self.assertEqual(_marks(pkg_returned, date(2026, 10, 25)),
                         [(date(2026, 10, 20), "returned", "")])


class AppVersionTests(TestCase):
    @override_settings(STORAGES={
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })
    def test_topbar_and_status_bar_show_version_time_and_short_hash(self):
        stamp = {'version': '1.9', 'commit': '835fc8e4badff98db54712ff42bee05af19f1b13',
                 'date': datetime.fromisoformat('2026-12-08T13:05:00+00:00')}
        with patch('harvest.version.APP_VERSION', stamp):
            html = self.client.get(reverse('home')).content.decode()
        self.assertIn('v1.9', html)
        # Commit time shown in Madrid (UTC+1).
        self.assertIn('Versión 1.9 · 8 de diciembre de 2026, 14:05 · 835fc8e\n', html)


