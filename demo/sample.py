"""The demo's sample data: invented parcels and reviews at public places in
Madrid. Only the main cases, so the calendar opens with no alerts and little on
today.

`load` replaces the whole database, which is why settings.py gives the demo a
file of its own. Every date is counted from `today`.
"""

from datetime import datetime, time, timedelta
from urllib.parse import quote

from django.db import transaction
from django.templatetags.static import static
from django.utils import timezone

from packages.models import Package, PickupPoint, RawEmail
from reviews.models import REVIEW_GRACE_DAYS, Review, ReviewTag

Kind, State, Status = PickupPoint.Kind, Package.State, Review.Status

# key: (kind, name, what the map link searches for)
POINTS = {
    "counter": (Kind.AMAZON_COUNTER, "Amazon Counter - Atocha", "Estación de Atocha"),
    "locker": (Kind.AMAZON_LOCKER, "Amazon Locker - Moncloa", "Intercambiador de Moncloa"),
    "home": (Kind.HOME, "Casa", "Plaza de Olavide"),
    "shop": (Kind.PEPE_Y_DALDA, "Tienda del barrio", "Plaza del Dos de Mayo"),
}

# (picture, name, what the owner noted while using it)
PRODUCTS = [
    ("🎧", "Auriculares inalámbricos con cancelación de ruido",
     "Se oyen muy bien y la batería dura dos días. La funda se raya enseguida."),
    ("☕", "Cafetera italiana para inducción, 6 tazas",
     "El café sale con cuerpo y la base calienta por igual. El mango quema un poco."),
    ("🔦", "Linterna frontal recargable por USB-C",
     "Alumbra de sobra para caminar de noche. El botón es pequeño si llevas guantes."),
    ("🎒", "Mochila de senderismo de 30 litros",
     "Reparte bien el peso y tiene bolsillos donde hacen falta. La funda de lluvia va justa."),
    ("🍳", "Sartén antiadherente de 28 cm",
     "No se pega nada y se limpia en un momento. Pesa más de lo que esperaba."),
    ("🪴", "Maceta con autorriego para interior",
     "La planta aguanta dos semanas sin regar. El nivel del agua cuesta de ver."),
    ("🧦", "Calcetines térmicos, 5 pares",
     "Abrigan y no aprietan. Después de varios lavados han encogido un poco."),
    ("⌨️", "Teclado mecánico compacto",
     "Las teclas tienen buen tacto y ocupa muy poco. Hace ruido en una oficina compartida."),
    ("💡", "Bombilla inteligente regulable",
     "Se configura en un minuto y la luz cálida es agradable. La app pide demasiados permisos."),
    ("🧹", "Aspirador de mano sin cable",
     "Recoge bien las migas y el pelo del perro. El depósito se llena pronto."),
    ("🪛", "Destornilladores de precisión, 24 puntas",
     "Las puntas encajan bien y el estuche es cómodo. El imán podría tener más fuerza."),
    ("🍶", "Botella térmica de acero, 750 ml",
     "Mantiene el agua fría todo el día. No cabe en el portavasos del coche."),
    ("🖱️", "Ratón vertical ergonómico",
     "Me ha quitado la molestia de la muñeca. Cuesta un par de días acostumbrarse."),
    ("📚", "Atril plegable para libros y tableta",
     "Sujeta bien los libros gruesos. Las pinzas tapan un poco la esquina de la página."),
    ("🐶", "Cama lavable para perro",
     "Se lava a máquina sin perder la forma. Da una talla menos de lo que indica."),
    ("🎨", "Acuarelas de 36 colores",
     "Los colores se mezclan bien y cunden. El pincel que incluyen es muy básico."),
    ("⏰", "Despertador con luz de amanecer",
     "Despierta de forma mucho más amable. El manual solo viene en inglés."),
    ("🧳", "Organizadores de maleta, 6 piezas",
     "La maleta queda ordenada y cabe más ropa. Una cremallera se atasca a veces."),
    ("🔌", "Regleta con cuatro puertos USB",
     "Carga el portátil y el móvil a la vez. El cable se queda algo corto."),
    ("🌂", "Paraguas plegable antiviento",
     "Ha aguantado un par de días de viento fuerte. Cerrado abulta bastante."),
    ("🧲", "Soporte magnético para el coche",
     "No se mueve ni en los baches. La rejilla tiene que ser horizontal."),
    ("🎲", "Juego de mesa cooperativo",
     "Las partidas son cortas y enganchan. Con dos jugadores pierde gracia."),
]

# tag: the products whose reviews carry it. Some have two, half have none.
TAGS = {
    "Cocina": (1, 4, 11),
    "Tecnología": (0, 2, 7, 8, 12, 18),
    "Aire libre": (2, 3, 11, 19),
}

# stars: (headline, closing line)
VERDICTS = {
    1: ("No lo recomiendo", "No volvería a comprarlo."),
    2: ("Esperaba más", "Para lo que promete, se queda corto."),
    3: ("Cumple, sin más", "Hace su función, aunque hay opciones mejores."),
    4: ("Muy buena compra", "Con algún detalle por mejorar, lo recomiendo."),
    5: ("Justo lo que buscaba", "Lo recomiendo sin dudarlo."),
}


def suggestion(rating, notes):
    """(headline, text) of a review with those stars and notes."""
    headline, closing = VERDICTS[rating]
    parts = ("Lo he usado durante dos semanas.", notes.strip(), closing)
    return headline, " ".join(filter(None, parts))


def _picture(emoji):
    return "data:image/svg+xml," + quote(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<text x="50" y="56" font-size="64" text-anchor="middle" '
        f'dominant-baseline="middle">{emoji}</text></svg>'
    )


@transaction.atomic
def load(today):
    for model in (RawEmail, Review, ReviewTag, Package, PickupPoint):
        model.objects.all().delete()

    points = {
        key: PickupPoint.objects.create(
            kind=kind, name=name,
            maps_url="https://www.google.com/maps/search/?api=1&query=" + quote(f"{place}, Madrid"),
        )
        for key, (kind, name, place) in POINTS.items()
    }

    def day(offset):
        return today + timedelta(days=offset)

    def parcel(product, point, state, *, vine=False, **fields):
        """`fields` are the model's own; a number is a day counted from today."""
        emoji, name, _ = PRODUCTS[product]
        number = Package.objects.count() + 1
        fields.setdefault("order_id", f"400-{number:07d}-{number:07d}")
        return Package.objects.create(
            pickup_point=points[point], state=state, is_vine=vine,
            description=name, image_url=_picture(emoji),
            **{key: day(value) if isinstance(value, int) else value
               for key, value in fields.items()},
        )

    def delivered(product, received, *, vine=True):
        return parcel(product, "home", State.DELIVERED, vine=vine, ordered_on=received - 5,
                      shipped_on=received - 4, estimated_arrival=received, actual_arrival=received)

    def review(package, status=Status.PENDING, **fields):
        return Review.objects.create(
            package=package, product_title=package.description, status=status,
            due_on=package.received_on + timedelta(days=REVIEW_GRACE_DAYS), **fields)

    def written(package, product, rating, approved_on, published_on=None):
        headline, text = suggestion(rating, PRODUCTS[product][2])
        return review(package, Status.PUBLISHED if published_on else Status.APPROVED,
                      title=headline, text=text, rating=rating,
                      approved_on=approved_on, published_on=published_on)

    def email(package, kind, day, hour):
        RawEmail.objects.create(
            message_id=f"{kind}-{package.pk}@demo", package=package, kind=kind, processed=True,
            received_at=timezone.make_aware(datetime.combine(day, time(hour, 10))))

    # Waiting to be picked up: the one in the landing page's letter, and one at a
    # shop that never sends a pickup email, to be closed by hand.
    parcel(7, "locker", State.AWAITING_PICKUP, ordered_on=-4, shipped_on=-3,
           estimated_arrival=0, actual_arrival=0, deadline=3,
           pickup_code="482913", barcode_url=static("demo/barcode.svg"))
    parcel(21, "shop", State.AWAITING_PICKUP, actual_arrival=-3, recipient="Lucía", order_id="")

    # On their way: out for delivery, shipped, and just ordered.
    parcel(1, "home", State.LAST_MILE, ordered_on=-3, shipped_on=-1, estimated_arrival=0)
    parcel(0, "counter", State.IN_TRANSIT, vine=True,
           ordered_on=-3, shipped_on=-2, estimated_arrival=1)
    parcel(16, "home", State.IN_TRANSIT, vine=True, ordered_on=-1, estimated_arrival=4)

    # Just received, still to be tried out.
    for product in (4, 10):
        review(parcel(product, "counter", State.PICKED_UP, vine=True, ordered_on=-8, shipped_on=-7,
                      estimated_arrival=-4, actual_arrival=-4, picked_up_on=-2))
    review(delivered(8, -3, vine=False))

    # Reviews at every other stage: overdue, with notes only (the one to ask a
    # suggestion for), drafted, and sent today.
    review(delivered(2, -16))
    review(parcel(5, "counter", State.PICKED_UP, vine=True, ordered_on=-14, shipped_on=-13,
                  estimated_arrival=-10, actual_arrival=-10, picked_up_on=-9),
           notes=PRODUCTS[5][2], rating=4)
    headline, text = suggestion(5, PRODUCTS[13][2])
    review(delivered(13, -11), Status.DRAFT,
           notes=PRODUCTS[13][2], title=headline, text=text, rating=5)
    written(delivered(9, -14), 9, 4, day(0))

    # Seven months of history, for the statistics and the earlier review window.
    for i in range(120):
        product = i % len(PRODUCTS)
        point = ("home", "counter", "locker", "home", "home", "counter")[i % 6]
        ordered = -28 - i * 3 // 2
        arrived = ordered + (3, 4, 4, 5)[i % 4]
        dates = {"ordered_on": ordered, "shipped_on": ordered + 1,
                 "estimated_arrival": ordered + 4, "actual_arrival": arrived}
        received = arrived
        if points[point].is_home:
            package = parcel(product, point, State.DELIVERED, vine=i % 8 != 7, **dates)
            email(package, "out_for_delivery", day(arrived), 8)
            email(package, "delivered", day(arrived), 11 + i % 8)
        else:
            received += i % 3
            package = parcel(product, point, State.PICKED_UP, vine=i % 8 != 7,
                             picked_up_on=received, **dates)
        written(package, product, (5, 4, 5, 3, 4, 5, 2, 5, 4)[i % 9],
                day(received + 6), day(received + 7 + i % 3))

    for name, products in TAGS.items():
        ReviewTag.objects.create(name=name).reviews.set(
            Review.objects.filter(product_title__in=[PRODUCTS[i][1] for i in products]))
