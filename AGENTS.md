# AGENTS.md – opskit

One maintenance CLI (`opskit`) for any Linux server. Machines differ **only in YAML**. Read [README](README.md) for commands and configuration.

## Where a change goes

First question: *does every machine need it, or just one?*

| Change | Place |
|---|---|
| Value of one machine (services, ports, paths, thresholds, unit names) | `config/sites/<site>/hosts/<host>.yaml` |
| Policy for a group of machines (observe or manage, enabled jobs) | `config/sites/<site>/profiles/<profile>.yaml` |
| New setting a host may need | Key with a safe default in `config/defaults.yaml`, validation in `opskit/config.py`, test in `tests/test_policy.py` |
| New kind of job or probe | Code in `opskit/` plus a test |
| Monitoring stack | `components.monitoring` in the host YAML; rendering in `opskit/components.py`, `templates/monitoring/` |
| Shared dashboards and alerts | `opskit/dashboards.py`, `opskit/alerts.py` (run at build time; every query filters or groups by `host`). Alerts of one site: `components.monitoring.alerts` |
| Script, exporter or config file of a service | `templates/<group>/<file>` with `@@var@@` for every host value, declared in `components.files` |
| Schedule or background service | `components.units` (argv, no shell). No new cron jobs |

Application support is optional: Odoo lives in `templates/odoo/`, the `odoo` log format and the `apps` of a monitored server. A host that does not name it gets none of it. The core must keep working for a server with no Odoo, PostgreSQL or nginx.

Real servers belong in a private folder outside this repository (`build.py --config-dir DIR <site>/<host>`), with their own `templates/` when needed. A site template may not reuse the name of a built-in one.

## Invariants

- YAML is data: no shell commands, no interpolation. An unknown key or wrong type makes `load()` fail.
- Secrets live in root-only files on the host; the repository holds their paths at most.
- New hosts start with `mode: observe`. Enable a writing job only after the old schedule for it is gone (`legacy_cron`, `legacy_markers`).
- The CLI never restarts services and never deletes outside its declared jobs. `files apply` prints the commands to run.
- Only the installed release, on its own host, may write (`--apply`, `files apply`).
- No company names, domains or hosts in this repository. Put yours in `.private-names` (git-ignored, one regular expression per line): `tests/test_private_names.py` then fails if one slips in.

## Before you finish

`bash verify.sh` exits 0 (ruff, tests, build of every host, `systemd-analyze verify`). Tests use `config/sites/example-odoo`; keep it working as documentation too.
