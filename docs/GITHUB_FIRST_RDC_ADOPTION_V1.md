# GitHub-first / RDC fallback v1 - SUPERSEDED

**Status:** SUPERSEDED by owner decision 2026-12-22. Kept only as a historical record.

The GitHub-first / RDC fallback v1 contract (`rozkalnsandris/ops-workflows@4e89b75d7f496dfb43fd9c1eb10a995fad53fdd8`, local adapter formerly `.github/github-first-rdc-v1.json`) no longer applies to Hermes Deals.

**Current rule:** Muse is the primary operator (No. 1) for Hermes Deals, and all GitHub work for this repository goes through the Raspberry Pi 5 (`git`/`gh` in `~/muse-work/hermes-deals`). See the "RPi5-first" section in `AGENTS.md` and the active local adapter `.github/rpi5-first-v1.json`.

Hermes Deals stricter live-safety exclusions (production DB/schema, retained/source observations, Review/publication, collectors, runtime/replay/APPLY, scheduler/systemd, host/container, credentials, Cloudflare, deployment) remain unchanged: those classes still require an explicit owner task, a pre-change snapshot/audit, targeted verification, and a post-change canary.
