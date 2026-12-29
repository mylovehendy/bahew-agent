## Summary

Describe what changed and why.

## Scope & Impact

- [ ] Server (`src/saas_agent/`)
- [ ] Database migration (`alembic/versions/`) — single head, revision length <= 32, RLS grants via `build_rls_setup_sql()`
- [ ] Admin UI (`admin/`)
- [ ] Client SDKs updated in sync (`sdk/python/`, `sdk/typescript/`, `sdk/android/`, `sdk/swift/`)
- [ ] Docs updated (`README*.md`, `docs/`, `INTEGRATION.md`)
- [ ] No secrets, `.env`, dumps, or private deployment paths included

## Verification

List the commands executed and their results:

- [ ] `ruff check src tests`
- [ ] `alembic heads` & tests
- [ ] SDK tests (if applicable)
- [ ] `admin` build (if applicable)

## Licensing Confirmation

By submitting this pull request, I confirm that I have the rights to submit this original contribution under the applicable terms in [`LICENSE`](LICENSE) and [`CONTRIBUTING.md`](CONTRIBUTING.md):

- Part A (Server, Admin UI, migrations, tooling, docs): Bahew Agent Source Available License 1.0 (including Section 8 contribution grant).
- Part B (Client SDKs under `sdk/*`): Apache License, Version 2.0 (including Section 5).
