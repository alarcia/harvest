### Skeleton loading states
- What: Show a skeleton placeholder while HTMX content loads, starting with the modals (day, package, stats and review details), which are slow to open; today only the ingest button has an indicator.
- Size: small change.
- Defer: cheap, because it is presentation-only and no other work depends on it.
