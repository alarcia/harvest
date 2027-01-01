### Skeleton loading states
- What: Show a skeleton placeholder while HTMX content loads, starting with the modals (day, package, stats and review details), which are slow to open; today only the ingest button has an indicator.
- Size: small change.
- Defer: cheap, because it is presentation-only and no other work depends on it.

### Demo mode
- What: Let anyone try Harvest without hosting it or having data of their own, so it works as a portfolio piece for people who want to see how it works. Details are open: discuss them with the user before implementing.
- Size: large change.
- Defer: cheap, because no other work depends on it.

### Better manual package entry
- What: Rethink and translate the "add package" page, a bare form that is rarely used but is the only way in for alternative-store packages, which send no email. Its title, buttons, field labels and most states are in English, it shows every field at once whatever the pickup point, and it accepts "picked up" without asking for the pickup day. Details are open: discuss them with the user before implementing.
- Size: medium change.
- Defer: cheap, because it is rarely used and no other work depends on it.
