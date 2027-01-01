### Skeleton loading states
- What: Show a skeleton placeholder while HTMX content loads, starting with the modals (day, package, stats and review details), which are slow to open; today only the ingest button has an indicator.
- Size: small change.
- Defer: cheap, because it is presentation-only and no other work depends on it.

### Better manual package entry
- What: Rethink and translate the "add package" page, a bare form that is rarely used but is the only way in for alternative-store packages, which send no email. Its title, buttons, field labels and most states are in English, it shows every field at once whatever the pickup point, and it accepts "picked up" without asking for the pickup day. Details are open: discuss them with the user before implementing.
- Size: medium change.
- Defer: cheap, because it is rarely used and no other work depends on it.

### Month view in the README's "How it works"
- What: The "Calendar" point of the README's "How it works" section still describes the month view removed in 1.10 ("month and fortnight views", "Desktop opens on the month", "draw the month as colored dots"). Describe only the fortnight, a grid on desktop and a vertical agenda on phones.
- Size: small change.
- Defer: cheap, because it is documentation-only and no other work depends on it.
