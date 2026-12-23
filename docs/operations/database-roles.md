# Production database roles (least privilege)

Since 2026-12-23 the household API does **not** connect to PostgreSQL as
the database superuser. This is the implemented core of issue #20; the
historical V08 shadow-migration ceremony is intentionally not built.

## Roles

| Role | Purpose | Rights |
| --- | --- | --- |
| `hermes_deals` | Owner / migrations only | Superuser, owns all objects. Never used by the running API. |
| `hermes_app` | The API (`DATABASE_URL` in the API env file) | `LOGIN`, no superuser/createdb/createrole. `SELECT, INSERT, UPDATE, DELETE` on all application tables; `SELECT` only on `alembic_version`. No DDL, no `TRUNCATE`. |

`ALTER DEFAULT PRIVILEGES FOR ROLE hermes_deals` grants the same table
rights to `hermes_app` for tables created by future migrations, so a
migration does not need a manual re-grant.

Authentication: connections over the Docker network use
`scram-sha-256` (the `host all all all` pg_hba line). Loopback inside
the database container is `trust` by design of the image setup and is
not reachable from other containers.

## Where the credentials live

- API (app role): `DATABASE_URL` in
  `/etc/rozkalns-simple-deployer/private/hermes-deals-api.env`.
- Migrations (owner role): `DATABASE_URL` in
  `/etc/rozkalns-simple-deployer/private/hermes-deals-admin.env`
  (root-only, not attached to any service).

Note: values in these env files are quoted ();
strip the quotes when extracting the URL for a shell command.

## Running a migration

Production deploys never run migrations (see the release skill). When a
new Alembic revision must be applied, run it deliberately with the
admin URL, e.g. in a one-off container built from the current
production image with the admin env file, then deploy as usual. Verify
afterwards that `alembic_version` equals the target head and that the
API (as `hermes_app`) still passes its smoke checks.

## Rollback

Point the API env `DATABASE_URL` back to the owner role (backup of the
pre-split env file: `hermes-deals-api.env.bak-20261223` next to the env
file) and recreate the API. The `hermes_app` role can stay in place.
