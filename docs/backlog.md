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

### Landing page and demo in English
- What: Offer the public landing page (link preview included) and the demo in English as well as Spanish. The private app stays in Spanish for now. The landing page has its own template, but the demo renders the app's own templates and labels, with no translation support yet, so those texts must become translatable without changing what the private app shows; the sample data needs English too. Details are open, such as how a visitor gets or picks the language: discuss them with the user before implementing.
- Size: large change; the landing page alone is a small one and can go first.
- Defer: cheap, because no other work depends on it, though every new text in the app adds to what must be translated.

### More informative email notifications
- What: Make notifications larger and show them on the right on desktop, like email notifications. Show one notification per email with what happened, rather than only a total such as "X new emails". Each notification should stay visible for at least 5 seconds by default, then dismiss itself; include an X to dismiss it immediately and a circular progress indicator showing the remaining time. Dismissing a notification with the X removes it completely.
- Size: small change.
- Defer: cheap, because it is presentation-only and no other work depends on it.
