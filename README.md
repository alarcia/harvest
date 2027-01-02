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

  <p align="center"><strong>A self-hosted app that turns parcel notification emails into a mobile calendar of what's arriving, waiting, and about to expire, and a to-do list of the product reviews still owed</strong></p>

  <p><a href="https://harvest-demo.alarcia.dev"><strong>Try the live demo</strong></a> (in Spanish, no account needed)</p>

  <p>
    <img width="64%" alt="Harvest calendar, fortnight view on desktop" src="assets/screenshot_desktop.png" />
    &emsp;
    <img width="18%" alt="Harvest calendar, agenda view on a phone" src="assets/screenshot_mobile.png" />
  </p>

</div>

## About

Amazon pickup points hold a parcel for a few days (about 3 at a Locker, 7 at a Counter), and the
deadline hides in one of several emails. Amazon Vine adds another: each product must be reviewed,
and the share reviewed over the last 180 days decides the member's tier.

Harvest reads those emails from a dedicated mailbox and draws each parcel on a calendar, from
order to pickup, so the next trip is obvious at a glance. Each Vine product joins a review
backlog with its due date and a suggested draft, rewritten and published by hand. By destination:

- **Amazon Lockers and Counters**: the "ready for pickup" email carries the real deadline; until
  it arrives, the calendar forecasts one from the estimated arrival and draws it dashed.
- **Home deliveries**: tracked until they land, with no trip and no deadline. A missed delivery
  left at the carrier's office becomes an urgent pickup instead.
- **A local shop used as a delivery address**: its notice emails are parsed too, but nothing
  confirms the pickup, so it is closed by hand from the parcel's card.
- **Any other drop-off point**: no email trail, so it is added by hand.

## How it works

- **Ingestion**: a worker polls the mailbox over IMAP every 10 minutes, and opening the app
  sweeps it too. Each raw email is stored before parsing, matched to its parcel by shipment id,
  then order id, and de-duplicated by `Message-ID`; processed mail moves to Trash. An email the
  parser doesn't recognise is flagged on the calendar and retried on every sweep.
- **Calendar**: month and fortnight views, each parcel a chip on the days that matter; an
  estimate Amazon misses rides on today until the parcel arrives. Tapping a chip opens a card
  with the product photo, destination and pickup barcode. Desktop opens on the month; phones
  open on the fortnight as a vertical agenda and draw the month as colored dots.
- **Reviews**: each product is due 14 days after it arrives. The review screen tracks Vine's
  rolling 180-day window against the 90% target, the 80% floor over the last 90 days with the
  orders it still allows, and a daily goal to meet both in two weeks; it flags reviews posted
  but not confirmed live after 7 days.
- **Manual entry**: the + button adds a parcel no email announces; the Django admin repairs
  data and holds the personal settings (addresses, amounts), keeping them out of the code.

## Calendar alerts

The calendar can show two alerts:

- **Unparsed email**: Harvest received an email it could not understand. The alert shows its
  subject and the parsing error so the message can be investigated; Harvest retries it on the
  next mailbox sweep.
- **Review confirmation missing**: a review marked as approved has not been matched to Amazon's
  confirmation email after 7 days. Amazon usually sends that email within a few days. This alert
  means the confirmation is missing, not necessarily that the review was never submitted. Reviews
  marked as approved already count as written in the Vine window metrics. Check the mailbox and the
  review's status on Amazon. If you know you completed it on time but Amazon will never send the
  confirmation (for example, because the listing was removed), press **«Marcar como publicada»** and
  confirm. Harvest marks that review as published without recording an Amazon confirmation date.

## Stack

- **Django + SQLite**: server-rendered templates with HTMX swaps, so no JavaScript build step.
  Django because it is opinionated: fewer ways to write the same thing keep the code predictable.
  SQLite because the load is trivial and the database is one file, shared by the web and ingest
  containers.
- **IMAP with an App Password** rather than the Gmail API, which in Testing mode expires refresh
  tokens weekly and needs a restricted-scope security assessment to publish. The mailbox is
  dedicated, so a leaked password exposes only parcel emails. `BeautifulSoup` + `dateparser`
  parse each email in a pure function that raises instead of guessing.
- **Docker on a Raspberry Pi**, published through a Cloudflare Tunnel and gated by Cloudflare
  Access, so the app needs no login code beyond the Django admin's. GitHub Actions builds the
  ARM64 image, runs the tests inside it and deploys that same image.

## Public demo

[harvest-demo.alarcia.dev](https://harvest-demo.alarcia.dev) is the same image with
`HARVEST_DEMO=True`: a landing page at `/` and the app at `/demo/`, over invented parcels and
reviews dated around the current day. Each request runs in a transaction that is rolled back, so
the real views answer every button and nothing a visitor does is kept. It has a container of its
own (`demo` in `docker-compose.yml`) with no mailbox, keys, admin or access to the real database.

Opening the private instance without a session leads to the landing page, through a Cloudflare
redirect rule, which runs before Access and is included in the free plan. It answers with a 302,
because browsers remember a 301 and would skip the calendar even with a session:

```
http.host eq "harvest.alarcia.dev" and http.request.uri eq "/" and not http.cookie contains "CF_Authorization="
```

The landing page's «Entrar» link opens `/?entrar`, which the rule lets through to the login.

To run the demo locally, use `HARVEST_DEMO=True uv run python manage.py migrate` and then the same
with `runserver`. It keeps its own database in `/tmp`.

## How it was built

Design, architecture, feature decisions, code review and testing are not delegated. AI coding
agents write most of the implementation, working from those decisions and the rules in
[AGENTS.md](AGENTS.md).

## Versioning

The version shows next to the brand and in a status bar at the foot of the screen
(`Versión 2.0 · 1 de enero de 2027, 19:55 · d2c702a`), with the commit's day and time.
The hash changes on every deploy, so the bar tells whether a change with no visible trace is live.

| Version | Date           | Highlights                                                                       |
| ------- | -------------- | -------------------------------------------------------------------------------- |
| 2.1     | Jan 2027       | Color-coded review tags, and a filter by one or several                          |
| 2.0     | Jan 2027       | Public landing page and a read-only demo with sample data                        |
| 1.12    | Dec 2026       | Reviews follow Vine's rolling 180-day window and its 80% floor                   |
| 1.11    | Dec 2026       | Clearer missing review confirmation alert; mark a review published from it       |
| 1.10    | Dec 2026       | Removed month calendar view; fortnight is now the default                        |
| 1.9     | Dec 2026       | Automatic inbox sweep on app load, dismissable unparsed emails, version stamp    |
| 1.8     | Nov 2026       | Correos Express, tracking by item id, new "review published" email template      |
| 1.7     | Oct–Nov 2026   | Multi-item orders split per item, cancelled and returned packages                |
| 1.6     | Oct 2026       | Grouping by pickup code, "last mile" state, delivery stats modal                 |
| 1.5     | Oct 2026       | Daily review goals and alerts for reviews stuck before publication               |
| 1.4     | Oct 2026       | Reviews redesign: stats banner, product search, mobile bottom navigation         |
| 1.3     | Sep 2026       | Review due dates and the calendar projection engine                              |
| 1.2     | Aug–Sep 2026   | Day detail view, pickup points with map links                                    |
| 1.1     | Aug 2026       | Suggestion polish, copy buttons, Amazon links, image zoom                        |
| 1.0     | Aug 2026       | Suggested review drafts (first release with suggestions)                         |

---

<div align="center">
  <p>Built with ❤️ by <a href="https://github.com/alarcia">alarcia</a></p>
</div>
