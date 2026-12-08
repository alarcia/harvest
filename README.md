<div align="center">

  <h1><img src="assets/logo.png" alt="Harvest logo" height="40" valign="middle"> Harvest</h1>

  <p>
    <a href="https://www.djangoproject.com/"><img src="https://img.shields.io/badge/Django-092E20?logo=django&logoColor=white" alt="Django" /></a>
    <a href="https://htmx.org/"><img src="https://img.shields.io/badge/HTMX-3D72D7?logo=htmx&logoColor=white" alt="HTMX" /></a>
    <a href="https://www.sqlite.org/"><img src="https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white" alt="SQLite" /></a>
    <a href="https://www.docker.com/"><img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white" alt="Docker" /></a>
    <a href="https://github.com/features/actions"><img src="https://img.shields.io/badge/GitHub_Actions-2088FF?logo=githubactions&logoColor=white" alt="GitHub Actions" /></a>
    <a href="https://www.cloudflare.com/"><img src="https://img.shields.io/badge/Cloudflare-F38020?logo=cloudflare&logoColor=white" alt="Cloudflare" /></a>
  </p>

  <p align="center"><strong>A self-hosted calendar that turns parcel notification emails into a mobile view of what's arriving, waiting, and about to expire</strong></p>

  <p>
    <img height="420" alt="Harvest desktop calendar view" src="https://github.com/user-attachments/assets/d2b715d9-34e2-48c1-a5ae-b345c752af41" />
    <img height="420" alt="Harvest mobile calendar view" src="assets/screenshot_mobile.png" />
  </p>

</div>

## About

Harvest tracks parcels from the moment they're ordered to the day they're collected. A
dedicated mailbox receives the delivery notification emails; an IMAP worker parses them and
follows each parcel through its lifecycle — ordered, shipped, ready for pickup, collected —
rendered as a mobile-first calendar, so the next pickup trip is obvious at a glance.

Three kinds of destination are handled distinctly:

- **Amazon pickup points** (Lockers and Counters) — the "ready for pickup" email carries a hard
  deadline, read straight from the message and never estimated.
- **Home deliveries** — tracked until they land; no trip and no deadline, delivery is the
  terminal state.
- **Non-Amazon drop-off points** — no email trail, so these are logged by hand.

## How it works

- **Ingestion** — a worker polls the mailbox over IMAP on a loop. Every raw email is stored
  before parsing, matched to its parcel by order and shipment id, and de-duplicated by
  `Message-ID`. Processed mail is moved to Trash so the inbox self-cleans; anything the parser
  doesn't recognise is flagged on the calendar rather than dropped. Because the scan is
  idempotent, a parser fix can be replayed over stored failures with `manage.py reprocess`.
  Every action is logged with a timestamp.
- **Calendar** — a month / fortnight / week view built from server-rendered templates and HTMX
  fragment swaps, with no JavaScript build step. Each parcel is a chip on the days that matter;
  tapping a day opens it enlarged in a modal, and each chip a card with the product name, photo,
  destination, and a link to the pickup barcode. Fortnight is the default view; on phones it
  renders as a vertical agenda and the month as a dot map, so chips stay readable and tappable.
- **Manual entry** — handled by the Django admin, which doubles as the data-repair safety net.

## Stack

- **Backend** — Django + SQLite, server-rendered templates, HTMX for interactivity without a
  build step. Chosen for being opinionated: fewer ways to write the same thing keeps the code
  predictable and reviewable.
- **Ingestion** — IMAP with an App Password rather than the Gmail API, which in "Testing" mode
  expires refresh tokens weekly and would require a restricted-scope security assessment to
  publish. `BeautifulSoup` + `dateparser` do the parsing; it's written as a pure function and
  tested against real email fixtures kept out of version control.
- **Infrastructure** — Docker (a web container and an ingest worker) on a Raspberry Pi,
  published through a Cloudflare Tunnel and gated by Cloudflare Access. GitHub Actions builds,
  tests and deploys.

## Versioning

The version shows next to the "Harvest." brand and in a thin status bar that is always visible
at the foot of the screen (`Versión 1.9 · diciembre de 2026 · 835fc8e`). Hover over the bar to
see the full commit hash and the exact commit time. The hash changes on every deploy, so the
bar tells you whether a change that leaves no other visible trace is already live.

- **Version**: set by hand in `pyproject.toml` (then `uv lock`). A new block of features bumps
  the minor version. Fixes and small tweaks keep the current version; the hash tells deploys
  apart.
- **Commit and date**: the image has no `.git`, so the deploy workflow passes them to
  `docker build` as `GIT_SHA` / `GIT_DATE`. A local run asks git directly.

| Version | Date           | Highlights                                                                       |
| ------- | -------------- | -------------------------------------------------------------------------------- |
| 1.9     | Dec 2026       | Automatic inbox sweep on app load, dismissable unparsed emails, version stamp    |
| 1.8     | Nov 2026       | Correos Express, tracking by item id, new "review published" email template      |
| 1.7     | Oct–Nov 2026   | Multi-item orders split per item, cancelled and returned packages                |
| 1.6     | Oct 2026       | Grouping by pickup code, "last mile" state, delivery stats modal                 |
| 1.5     | Oct 2026       | Daily review goals and alerts for reviews stuck before publication               |
| 1.4     | Oct 2026       | Reviews redesign: stats banner, product search, mobile bottom navigation         |
| 1.3     | Sep 2026       | Review due dates and the calendar projection engine                              |
| 1.2     | Aug–Sep 2026   | Day detail view, pickup points with map links                                    |
| 1.1     | Aug 2026       | Suggestion polish, copy buttons, Amazon links, image zoom                        |
| 1.0     | Aug 2026       | AI-assisted review drafts (first release with suggestions)                       |

## Calendar vocabulary

Each parcel renders as one or more chips, keyed by a rendering `kind` that maps onto its
lifecycle state — several kinds share one state, drawn differently by how the day relates to
the deadline:

| Chip        | Rendered as               | Lifecycle state   |
| ----------- | ------------------------- | ----------------- |
| `ordered`   | hollow dot                | in transit        |
| `shipped`   | filled dot                | in transit        |
| `estimated` | dashed box                | in transit        |
| `waiting`   | filled box                | awaiting pickup   |
| `deadline`  | red box (last safe day)   | awaiting pickup   |
| `leaves`    | red dashed box (may go)   | awaiting pickup   |
| `picked`    | muted ✓                   | picked up         |
| `delivered` | muted 🏠                   | delivered (home)  |

On a phone the month view draws these same kinds as color-coded dots (hollow = on the way,
filled = waiting, red = hurry, muted = done); reading happens in the agenda-style fortnight
view or by tapping a day.

---

<div align="center">
  <p>Built with ❤️ by <a href="https://github.com/alarcia">alarcia</a></p>
</div>
