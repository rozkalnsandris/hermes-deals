<!-- BEGIN HERMES-DEALS-CODEX-MANAGED -->
## Hermes Deals working agreements

- This repository is the self-built Hermes Deals grocery-deals system. Do not replace it with KitchenOwl, Mealie, Bring, KaufDA, MeinProspekt, or another aggregator/product.
- Priority retailers are Lidl and Netto Marken-Discount; ALDI Nord and EDEKA remain supported comparison sources.
- Work evidence-first: inspect current code, current Git diff/status, latest relevant runtime evidence, and tests before proposing a change.
- Keep facts, hypotheses, and assumptions separate. Never claim a retailer/source problem is solved without fresh runtime/log evidence.
- Preserve immutable source observations and provenance. A parsed offer must remain traceable to the source snapshot/observation that produced it.
- Do not fabricate offers, prices, validity, store identity, region identity, or product mappings to make tests pass.
- Treat retailer store, region/warehouse, zone, URL parameters, cookies/localStorage, and server responses as separate evidence. In particular, do not infer a Lidl branch from a numeric region id alone and do not hard-code a store/region binding without source evidence.
- Prefer the smallest coherent fix. Do not perform broad rewrites or file splitting merely because a file is large; refactor only when it improves a verified boundary and preserves behavior with tests.
- Before Web presentation, UI architecture, client-state, or realtime-transport work, read `docs/WEB_ARCHITECTURE.md` and `.github/web-architecture-v1.json`; they are the canonical Web contract.
- The canonical Web target is `FastAPI + PostgreSQL + Jinja + HTMX + semantic HTML + plain CSS + minimal Vanilla JS + SSE + Cloudflare Access/Tunnel`. Existing Vanilla-JS/CSS UI and deterministic Node build tooling are migration implementation details, not authority to introduce a SPA, offline application state, a Node production application runtime, or WebSocket-default architecture. Changing those boundaries requires an explicit owner architecture decision and synchronized canonical-contract updates.
- Before schema or persistence changes, inspect the current Alembic head and persistence invariants. Never edit an already-applied migration in place.
- Production writes/deploys require an explicit task, a pre-change snapshot/audit, targeted verification, and a post-change canary. Never use destructive cleanup as a shortcut.
- Run focused tests for the changed area first. At a release/deploy gate, run the repository's established full regression suite and report exact pass/fail counts.
- When browser/source investigation is needed, prefer Playwright CLI because it is context-efficient. Use a named/persistent session when cookies or store-selection state matter; inspect requests, cookies, localStorage/sessionStorage, redirects, and final rendered state.
- Save temporary browser traces/snapshots under `.codex/evidence/`; do not commit session secrets or authenticated storage state.
- Finish each task with: changed files, commands/tests run, evidence observed, unresolved uncertainty, and the next smallest safe step.
- Use the `hermes-deals` skill for retailer-source audits, parser changes, persistence changes, production gates, and B15/B15B Lidl work.
<!-- END HERMES-DEALS-CODEX-MANAGED -->

## RPi5-first - Muse is the primary operator (owner decision 2026-12-22)

Owner decision, 2026-12-22: **Muse is now the primary operator (No. 1) for Hermes Deals and carries work through end to end.** Local adapter: `.github/rpi5-first-v1.json`; routing: `.github/start-mode-routing.json` (`rpi5_first`). This section supersedes the former GitHub-first / RDC fallback v1 contract. That contract, its consumer adapter `.github/github-first-rdc-v1.json` and its adoption workflow are retired; `docs/GITHUB_FIRST_RDC_ADOPTION_V1.md` is kept only as a superseded historical record.

- All GitHub work for this repository goes through the **Raspberry Pi 5**: SSH to the RPi5 and use `git`/`gh` in the clean clone `~/muse-work/hermes-deals` (`gh` on the RPi5 is signed in as `rozkalnsandris` with repo scope, so pushes, PRs and CI checks need no separate connector approval cards). Do not touch the owner's own checkout `~/hermes-deals`. Run `git fetch` first and verify the branch HEAD matches GitHub before working.
- The Muse GitHub connector is a fallback only if the RPi5 route technically fails; if it is used, tell the owner.
- GitHub remains the canonical record for issues, PRs, CI and reviews - accessed through `gh` on the RPi5, not through a separate connector session.
- Merge: Muse may merge a PR itself when its CI is fully green, then reports the result.
- An owner task authorizes carrying it through end to end, including deploy and host changes on the RPi5, without separate per-fix approval. Report what was done. After a successful LIVE/deploy, run a separate post-live check as its own step and report it separately.
- This is an operator/transport rule only. It does not change the evidence-first, provenance, persistence or STRICT live-safety rules in this file: production writes/deploys still require an explicit owner task, a pre-change snapshot/audit, targeted verification, and a post-change canary.

## Startup command routing

Read `.github/start-mode-routing.json` before selecting a startup/continuation mode.

- Bare `START`, `START hermes-deals`, `turpini`, or equivalent continuation means normal **FAST-LANE v2.2**. FAST is the safe discovery/audit/non-FULL continuation lane; it is not the preferred implementation authority and does not activate `AUTO-RUN FULL`.
- For a concrete implementation issue with a usable Definition of Done, the preferred operator lane is `AUTO-RUN FULL hermes-deals #<positive issue number>`.
- Activate `GITHUB-ONLY` only when the owner explicitly includes `GITHUB-ONLY` (or the documented `git hub only` spelling) in the current command.
- Activate `LIVE-ALL` only when the owner explicitly includes `LIVE-ALL` in the current command.
- Activate `AUTO-RUN FULL` only from the exact explicit form `AUTO-RUN FULL hermes-deals #<positive issue number>` and then read `.github/auto-run-full-v2.json` plus `docs/AUTO_RUN_FULL_V2.md`.
- Never infer an explicit mode from `.github/start-github-only.json`, deploy-queue state, handoff/issue continuity, executor availability, historical chat mode, controller state, or a prior authorization receipt.
- Continuity evidence may affect lane selection only after command mode has been selected; it must never rewrite the command mode itself.

<!-- BEGIN AUTO-RUN-FULL-V2-MANAGED -->
## AUTO-RUN FULL v2 — Hermes Deals

Canonical machine contract: `.github/auto-run-full-v2.json`. Human contract: `docs/AUTO_RUN_FULL_V2.md`. Durable controller: issue `#814`.

`AUTO-RUN FULL hermes-deals #<issue>` is the normal implementation lane and one explicit issue-specific owner decision for **source work plus merge** inside the target issue's frozen Definition of Done. It is not repository-wide blanket authority.

Activation must freshly read repository rules, routing/policy, the exact open target issue, current `main`, overlapping PR/CI/review state, relevant dependencies, and controller #814. It must persist an owner-identity `rozkalns.auto-run-full-authorization.v2` receipt on the target issue before source mutation. The receipt freezes the issue DoD, source actions, merge authority, retry semantics, and explicit exclusions; later issue edits cannot silently widen authority.

Preferred activation write order remains **authorization receipt → post-receipt main revalidation → controller activation → source work**. The existing post-receipt main-stability barrier remains mandatory before branch/source/commit/PR/merge authority becomes usable. Main-only drift before source may use immutable same-scope superseding receipts; three consecutive stabilization failures enter `PAUSED_EXTERNAL`. Scope/rule/trust-boundary drift remains fail-closed.

Within the stable frozen source envelope, routine source analysis, branch/commit/push, PR creation/update, CI waiting/inspection, review ingestion, scope-preserving corrections, ordinary merge-conflict correction, exact-head merge, post-merge read-only verification, and final GitHub receipts are technical steps and do not require another owner nudge.

GitHub event-triggered ChatGPT Work is the preferred low-latency resume path for supported PR activity. The hourly `Deals AUTO-RUN` Scheduled Task remains the durable watchdog/fallback. Neither resume path creates new authority.

The explicit AUTO-RUN FULL command is merge authority only for the canonical PR implementing that exact frozen source issue. V2 prefers GitHub native auto-merge only after the **final exact current head** has passed fresh diff/scope review, required CI, actionable-review convergence and mergeability checks. Do not arm auto-merge early on an unreviewed/mutable head. A changed head voids prior merge readiness and requires fresh review/checks before auto-merge may be enabled again. Repository rulesets remain authoritative; no bypass, force merge, reset, rebase, force-push or history rewrite is allowed. If repository auto-merge capability is unavailable, direct exact-head merge is only a fallback after the same final readiness gate.

Hermes Deals STRICT live boundaries remain separately explicit. AUTO-RUN FULL by itself does **not** authorize production deploy, production DB write/migration, Review/publication write, retained/source-evidence mutation, runtime/replay/APPLY execution, live collector/source execution with write effects, scheduler/systemd/host/container mutation, secrets/credentials/permission or trust-boundary changes, Cloudflare/DNS/Access/infrastructure mutation, or arbitrary SSH/sudo/shell authority. If the issue DoD requires such a class, source work may converge and merge, then controller state becomes `PAUSED_OWNER_LIVE_GATE` until the repository's separate exact live authorization is provided.

Only one Hermes Deals AUTO-RUN issue may be active at a time. `turpini` is resume-only for an already-active run and never creates or broadens authority. Session ending, CI waiting/failure, review findings, and ordinary merge conflicts are not owner gates. Platform-required connected-app approval is persisted as `PAUSED_PLATFORM_APPROVAL`. Three materially identical failed attempts without a new safe hypothesis terminate as `STOP_ERROR`.

No provider LLM API key, token-billed fallback, automatic paid-credit purchase, Codex requirement, or Copilot requirement is allowed by this mode.
<!-- END AUTO-RUN-FULL-V2-MANAGED -->

<!-- BEGIN FAST-LANE-V2.2-MANAGED -->
## FAST-LANE v2.2 Composite

Read `docs/FAST_LANE_V2_2.md` as the active local FAST contract.

**Primary rule:** the human approves the **RISK / DECISION**; automation executes the **TECHNICAL STEPS**.

- FAST is the safe discovery, audit and non-FULL continuation lane. Use it when scope/risk/DoD still needs to be established or the owner has not issued an explicit FULL command.
- `START`, `turpini`, or equivalent continuation may carry safe source-only work from fresh canonical GitHub state through branch, implementation, focused tests, commit/push, Draft PR, CI/review and up to two scope-preserving corrections until Ready.
- FAST may batch **2-5 closely related same-risk work items** when they form one coherent acceptance story and do not cross a persistence/runtime/production boundary.
- Use selective CI by changed-file classification and a stable `FAST-LANE Merge Gate`. Required checks must not depend on a workflow being skipped entirely by top-level path filters.
- Normal FAST delivery has at most two owner gates: explicit **MERGE**, then one bounded **COMPOSITE LIVE** only when a live mutation is actually required. A valid explicit AUTO-RUN FULL command is a separate mode and does not change bare FAST semantics.
- CI polling, diff inspection, GET/preflight, evidence refresh, checkout discovery, build preparation, candidate verification and reconciliation are technical automation steps, not owner gates.
- Composite Live must bind exact Git SHA, exact target, allowed mutation categories, practical limits, explicit exclusions and expected baseline. Revalidate immediately before the first live write and STOP on drift.
- Authorization is consumed at the first authorized mutation. Any later error, ambiguity or drift requires evidence preservation and STOP; no automatic retry, rollback, cleanup, reset, rebase or alternate mutation path unless explicitly pre-authorized.
- **STRICT** includes runtime/replay execution, retained-evidence writes, production database writes/migrations, deploy, scheduler/systemd, host/container mutation, secrets/credentials, Cloudflare mutation, scraper/runtime activation, and equivalent live authority.
- Produce one complete Ready receipt and one final live receipt when live mutation occurs. Put any remaining owner decision visibly at the end under `ACTION REQUIRED` with exact copyable input when needed.
- Normal FAST merge remains explicit owner authority. Merge never authorizes deployment, migration or runtime mutation.

Hermes Deals local safety semantics remain stricter where stated.
<!-- END FAST-LANE-V2.2-MANAGED -->

<!-- BEGIN GITHUB-ONLY-LIVE-ALL-V1-MANAGED -->
## GITHUB-ONLY / LIVE-ALL v1

Canonical shared contract: `rozkalnsandris/ops-workflows/docs/GITHUB_ONLY_LIVE_ALL.md` with machine invariants in `policy/github-only-live-all-v1.json`.

- `GITHUB-ONLY` (including `git hub only`) means fresh canonical GitHub state, safe source/test/docs work, and rollout preparation up to but not including the first production/runtime/live mutation.
- Persist deferred rollout state as public-safe `[DEPLOY-QUEUE]` issues in `rozkalnsandris/ops-workflows`; chat or memory is never the queue.
- Merge remains separately explicit. Neither `GITHUB-ONLY` nor `LIVE-ALL` authorizes merge.
- A GitHub write whose deterministic side effect runs a production/runtime mutation counts as live work and must not run under `GITHUB-ONLY`.
- Queue `READY` requires the final exact deployable SHA, exact target/entrypoint/preflight/verification/allowed mutations and no outstanding separate prerequisite owner gate.
- `LIVE-ALL` snapshots only open `READY` items present at command start, freshly revalidates exact SHA/target/baseline and may execute only ordinary predeclared rollout mutations that this repository already permits inside the exact authorization envelope.
- Runtime/replay execution, retained-evidence writes, production DB writes/migrations, scheduler/systemd, host/container mutation beyond the exact reviewed rollout, secrets/credentials, Cloudflare infrastructure mutation and scraper/runtime activation remain separately gated where the repository-local contract requires it.
- After any selected live mutation starts, error/ambiguity requires public-safe evidence preservation and STOP of the remaining batch; no automatic retry/rollback/cleanup/reset/rebase/alternate mutation path unless explicitly pre-authorized.
- Hermes Deals local persistence/runtime/production safety semantics remain authoritative and stricter where applicable.
<!-- END GITHUB-ONLY-LIVE-ALL-V1-MANAGED -->

<!-- BEGIN START-GITHUB-ONLY-V1-MANAGED -->
## START_GITHUB_ONLY_V1 deterministic bootstrap amendment

Startup contract: `rozkalnsandris/ops-workflows/docs/START_GITHUB_ONLY_V1.md`.
Repository manifest: `.github/start-github-only.json`.

- `START <repository> GITHUB-ONLY` refreshes local rules/handoff, the pinned shared policy and START contract, current default branch/governance capability, active PRs, active issues/dependencies, and relevant deploy-queue items before selecting the manifest-defined canonical lane.
- Revalidate mutable GitHub state immediately before every state-dependent write.
- The absence of an open issue alone is NOT a STOP condition. Do not invent speculative work.
- If declared tie-breakers cannot resolve equally authoritative lanes, report `AMBIGUOUS_CANONICAL_LANE` instead of choosing arbitrarily.
- Final routing is one of `READY_FOR_MERGE`, `PARKED`, `STOP_ERROR`, `NEW_SCOPE_OR_RISK`, `AMBIGUOUS_CANONICAL_LANE`, or `IDLE`.
- `PARKED` is session-only. **EXECUTOR** availability is session capability, not **READY** rollout eligibility.
- Executor unavailability alone must not change `READY` to `BLOCKED`; use `BLOCKED` only for rollout eligibility or contract failure.
- Repository-local stricter persistence, runtime, production and evidence rules remain authoritative.
<!-- END START-GITHUB-ONLY-V1-MANAGED -->

<!-- BEGIN AGENT-WORK-CYCLE-V1-MANAGED -->
## Agent Work Cycle v1

Shared governance contract: `rozkalnsandris/ops-workflows/docs/AGENT_WORK_CYCLE_V1.md` with machine invariants in `policy/agent-work-cycle-v1.json`. Repository-local rules remain authoritative and may be stricter.

### Canonical state and minimum-sufficient retrieval

- GitHub is canonical for mutable source, branch, SHA, issue/PR, CI/review and authorization-continuity state. Never reuse mutable state from chat history without a fresh read.
- `START hermes-deals` uses the repository-local startup routing. Bootstrap only enough state to identify one current work item/lane/gate: current `AGENTS.md`/rules, canonical handoff or continuation when present, current default-branch SHA, and only the issue/PR state required by that lane.
- For a current PR, inspect only the current exact head, required checks, reviews and unresolved threads unless a failure or conflict requires deeper evidence.
- `SYNC hermes-deals` is incremental refresh of the current lane, not a repo-wide audit. Re-read a handoff only when continuation may have changed or is ambiguous.
- `turpini` resumes the same scope with incremental retrieval. It never creates MERGE, LIVE, retry, rollback, cleanup, credential, permission or runtime authority.
- Do not enumerate unrelated work or historical CI/log/comment/review history during normal START/SYNC. Broaden retrieval only demand-driven or under an explicit repository-local audit mode such as `AUDIT-HANDOFF`.

### Work execution and owner gates

- Prefer the smallest coherent fix and carry safe source/docs/tests/policy work through Draft PR, exact-head CI/review convergence and Ready when repository-local rules permit it.
- Technical intermediate steps such as CI polling, exact-head/diff checks, read-only preflight, evidence refresh and scope-preserving correction are not owner gates.
- MERGE remains an explicit owner decision unless a repository-local explicitly activated FULL mode already grants issue-scoped merge authority. Merge never implies LIVE/deploy authority.
- LIVE/deploy/runtime/credential/permission/production-data mutations require the separate exact authorization defined by repository-local rules.
- Authorization is consumed at the first authorized mutation. After mutation begins, any error, timeout, drift, ambiguity or authorization uncertainty is fail-closed: collect only necessary read-only evidence and STOP. No retry, rollback, cleanup or alternate mutation without fresh explicit authority unless it was pre-authorized.

### Terminal response — exact next command

Every user-visible work-cycle response that ends or pauses repository work must finish with exactly one copy-pasteable command as the final actionable content. That final operator command — including `ACTION REQUIRED` authorization, `NEXT COMMAND`, `MERGE`, `AUTHORIZE`, `START`, `SYNC`, `turpini`, or any equivalent exact owner command — must be the sole content of its own fenced `text` code block. Never emit the final command as prose, inline code, a list item, a quote, or unfenced/plain text.

Keep owner commands compact: do not repeat standing safety exclusions, routine fresh-state checks, or fail-closed clauses already imposed by this repository/shared policy. Include only the operation, scope/target, and exact binding or exception needed for the decision. Preserve a full immutable SHA and any required target/risk/recovery binding when exact identity or authority requires it; use a longer form only when additional authority must be explicit.

- Use `ACTION REQUIRED` only for a genuine owner authorization/decision gate; never manufacture a gate merely to satisfy this presentation rule.
- When a real owner gate exists, output the exact authorization command with current issue/PR identifiers and exact SHA/target bindings where applicable.
- When no owner gate exists and mutable GitHub/external state must be refreshed, output `SYNC hermes-deals`.
- When no owner gate exists and same-scope safe technical continuation is immediately available, output `turpini`.
- When the current outcome is complete and no same-scope continuation remains, output `START hermes-deals`.
- Give exactly one recommended command, not a menu. The response-format contract never grants authority by itself.
<!-- END AGENT-WORK-CYCLE-V1-MANAGED -->
