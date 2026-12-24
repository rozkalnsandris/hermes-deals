# Hermes Deals — working agreements

This repository is the self-built Hermes Deals grocery-deals system for one
household in Dortmund. Do not replace it with KitchenOwl, Mealie, Bring,
KaufDA, MeinProspekt, or another aggregator/product.

Retailers: Netto Marken-Discount, Lidl, EDEKA Patzer, ALDI Nord and
Kaufland Aplerbeck (see `config/sources.json`). The household UI is the
north-star UI under `/ui/home` (FastAPI + PostgreSQL + Jinja); it is the
only UI — the legacy W3/W4 browser UI was deleted on 2026-12-24.

## Working rules

- Work evidence-first: inspect current code, current Git diff/status,
  latest relevant runtime evidence, and tests before proposing a change.
- Keep facts, hypotheses, and assumptions separate. Never claim a
  retailer/source problem is solved without fresh runtime/log evidence.
- Preserve immutable source observations and provenance. A parsed offer
  must remain traceable to the source snapshot/observation that produced it.
- Do not fabricate offers, prices, validity, store identity, region
  identity, or product mappings to make tests pass.
- Treat retailer store, region/warehouse, zone, URL parameters,
  cookies/localStorage, and server responses as separate evidence. In
  particular, do not infer a Lidl branch from a numeric region id alone
  and do not hard-code a store/region binding without source evidence.
- Prefer the smallest coherent fix. Do not perform broad rewrites or file
  splitting merely because a file is large; refactor only when it improves
  a verified boundary and preserves behavior with tests.
- Before schema or persistence changes, inspect the current Alembic head
  and persistence invariants. Never edit an already-applied migration in
  place. Production migrations run with the admin DATABASE_URL (the app
  role has no DDL rights).
- Production deploys roll out via the SIMPLE-DEPLOY pipeline on merge to
  main; the production API container is created from the deployer's own
  compose spec, never by running `docker compose up` from a checkout.

## RPi5-first — Muse is the primary operator (owner decision 2026-12-22)

Owner decision, 2026-12-22: **Muse is now the primary operator (No. 1)
for Hermes Deals and carries work through end to end.** Local adapter:
`.github/rpi5-first-v1.json`; routing: `rpi5_first`.

- All GitHub work for this repository goes through the **Raspberry Pi 5**:
  SSH to the RPi5 and use `git`/`gh` in the clean clone
  `~/muse-work/hermes-deals` (`gh` on the RPi5 is signed in as
  `rozkalnsandris` with repo scope, so pushes, PRs and CI checks need no
  separate connector approval cards). Do not touch the owner's own
  checkout `~/hermes-deals`. Run `git fetch` first and verify the branch
  HEAD matches GitHub before working.
- The Muse GitHub connector is a fallback only if the RPi5 route
  technically fails; if it is used, tell the owner.
- GitHub remains the canonical record for issues, PRs, CI and reviews —
  accessed through `gh` on the RPi5, not through a separate connector
  session.
- Merge: Muse may merge a PR itself when its CI is fully green, then
  reports the result.
- An owner task authorizes carrying it through end to end, including
  deploy and host changes on the RPi5, without separate per-fix approval.
  Report what was done. After a successful LIVE/deploy, run a separate
  post-live check as its own step and report it separately.
- This is an operator/transport rule only. It does not change the
  evidence-first, provenance, persistence or live-safety rules above:
  production writes/deploys still require an explicit owner task,
  targeted verification, and a post-change check.
