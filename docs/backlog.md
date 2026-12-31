### Skeleton loading states
- What: Show a skeleton placeholder while HTMX content loads, starting with the modals (day, package, stats and review details), which are slow to open; today only the ingest button has an indicator.
- Size: small change.
- Defer: cheap, because it is presentation-only and no other work depends on it.

### Demo mode
- What: Let anyone try Harvest without hosting it or having data of their own, so it works as a portfolio piece for people who want to see how it works. Details are open: discuss them with the user before implementing.
- Size: large change.
- Defer: cheap, because no other work depends on it.
