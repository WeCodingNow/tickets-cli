# Tickets

This project tracks long-running, ordered work in `.tickets/` — one markdown
file per ticket, `TODO.md` as the ledger. The `tickets` skill owns the
format, the states and the procedures; invoke it or run its `tickets` script
before touching anything there.

- Ticketed work is taken, never invented ad hoc: take only what is takeable,
  resolve the dependencies, and commit the claim — the whole dependency
  batch — before any other work.
- New long-running work becomes a ticket in `backlog` instead of a loose
  TODO note.
- Never leave a ticket `inprogress` when the session ends: finish, block or
  release it first.

<!-- tickets-version: {{version}} -->
