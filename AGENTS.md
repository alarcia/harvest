# Harvest — agent guide

Self-hosted Django app that turns parcel notification emails into a mobile pickup calendar, plus a product-review tracker.
- `packages/`: IMAP ingestion (`ingest.py`), pure email parser (`parser.py`), calendar (`calendar.py`) and the page shell both apps extend (`base.html`).
- `reviews/`: review backlog and editor; `suggest.py` fetches suggested drafts (`SUGGEST_*` in `.env`).
- `demo/`: public landing page and read-only demo of both apps over sample data (`sample.py`); takes over the URLs when `HARVEST_DEMO=True`.

## Commands
- Setup: `uv sync`, then `cp -n .env.example .env` and keep `DJANGO_DEBUG=True` (without it Django refuses to start or the tests get 301s).
- Run: `uv run python manage.py runserver`. Mailbox: `uv run python manage.py ingest` (also `imap_check`, `imap_dump`, `reprocess`).
- Demo: `HARVEST_DEMO=True uv run python manage.py migrate`, then the same with `runserver`; landing at `/`, app at `/demo/`, its own database in `/tmp`.
- Test: `uv run python manage.py test`; one class: `uv run python manage.py test reviews.tests.ReviewsListViewTests`.

## Decisions
- Django 6 on Python ≥3.12: server-rendered templates, HTMX vendored in `packages/static/`, CSS inside the templates; no JS build step.
- SQLite shared by the `web` and `ingest` containers (`timeout: 20`), schema changes only through migrations; mail over IMAP with an App Password, never the Gmail API.
- Dependencies: stdlib and what `pyproject.toml` already has (suggestions use `urllib`, no vendor SDK); add one with `uv add` only after asking.

## Conventions
- UI text in Spanish, including `verbose_name`, `help_text` and choice labels; code, schema, comments and commits in English.
- Reviews: the app suggests drafts the user rewrites and publishes by hand. Say "suggest" or "suggested draft", never "generate", and don't describe what produces a suggestion.
- Personal data and tunables (addresses, amounts, the suggestion template) live in `packages.Config`, edited in the admin, never in code.
- Amazon Vine's full terms and their change history live in `docs/vine/` (local only, git-ignored; start at `CHANGELOG.md`). Never commit or quote them at length.
- `packages/parser.py` stays pure (no DB, no IMAP) and raises `ParseError` instead of guessing; each new email template gets a fixture and tests (`tests/fixtures/README.md`).
- HTMX views pick fragment or full page with `packages.views.wants_fragment()`; page CSS goes inside the swapped fragment; multi-line template comments need `{% comment %}`.
- Version (`major.minor` in `pyproject.toml`): propose none (fixes, refactors, docs), minor (new user-visible feature) or major (user's call); on a bump, run `uv lock` and add a row to the README version table.

## Rules
- Without an explicit request, don't touch dependencies, applied migrations or `.env`, and never push: a push to `main` deploys to production and runs migrations.
- Ask before anything costly to undo: model changes, deletions, renamed env vars (the Pi's `.env` uses them), security (Cloudflare Access gates the app; only the admin has a login).
- Decide minor things with the simplest option and list them as assumptions in your reply.

## Before finishing
- Run `uv run python manage.py test` and `uv run python manage.py makemigrations --check --dry-run`; for UI changes, also check phone and desktop widths in a browser. Report the results and a version proposal.
- If users will see the change, bring the public demo along. It runs the real views and templates, so only these are updated by hand; report each one as updated or not needed:
  - `demo/sample.py`: rows that show the new model, field, state or kind (`load()` must also delete a new model). A test fails on a field with no data: fill it, or add it to `LEFT_OUT` in `demo/tests.py` if the demo shouldn't show it. It can't see a new state or kind.
  - `demo/views.py` and `demo/urls.py`: a change to the suggestion panel, or a new app.
  - `demo/templates/demo/landing.html`: text or drawn chips that no longer match the app.
  - Images, only if the calendar or the bars around it look different (a new version number doesn't count): `assets/screenshot_desktop.png` (viewport 1280×800 at 2x), `assets/screenshot_mobile.png` (412×915 at 2x, mobile user agent) and `demo/static/demo/og.png` (800×420 at 1.5x). Take all three from the normal app, never the demo, on a scratch `DJANGO_DB_PATH` filled with `demo.sample.load()`, and with `GMAIL_IMAP_USER=` set empty: opening the app sweeps the real mailbox.
