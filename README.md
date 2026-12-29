# Opskit

Linux server maintenance as code: one CLI, one YAML file per host, one self-contained artifact per host.

Opskit replaces ad-hoc cron scripts (disk cleanup, Docker image pruning, stale processes, health checks, monitoring stack, AI-agent guard rails) with reviewed configuration. A build step merges the configuration and bundles it with the code into a single Python zipapp. The target machine needs only Python 3.10+ and systemd: no pip, no checkout, no agent.

## Why

- **Machines differ only in YAML.** Defaults, a profile per group of machines and a file per host are merged at build time. Unknown keys, duplicate keys, YAML aliases and wrong types are rejected before anything ships.
- **Safe by default.** Every cleanup previews first. `--apply` takes exactly one job, needs root and an installed release, and holds a per-job lock. New hosts start in `observe` mode, where only the health check runs.
- **Reproducible releases.** Artifacts are byte-for-byte reproducible and named by SHA-256. Install, upgrade and rollback switch a symlink atomically; the installer refuses an artifact whose digest or hostname does not match.
- **Drift is visible.** `drift` checks the running release and its systemd units; `doctor` and the 15-minute health job also check every managed file.

## Quick start

Requires Linux with systemd and Python 3.10–3.12. PyYAML is needed only on the build machine.

```bash
git clone https://github.com/khanhlean/Ops-Kit.git && cd Ops-Kit
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 1. Configure: copy the example site and set your hostname
cp -r config/sites/example config/sites/mysite
mv config/sites/mysite/hosts/web-01.yaml "config/sites/mysite/hosts/$(hostname).yaml"
sed -i "s/^hostname: .*/hostname: $(hostname)/" "config/sites/mysite/hosts/$(hostname).yaml"

# 2. Build: prints the SHA-256 and the artifact path
.venv/bin/python build.py "mysite/$(hostname)"

# 3. Try it without root, then install
dist/opskit-mysite-$(hostname).pyz plan
dist/opskit-mysite-$(hostname).pyz status
sudo bash install.sh "dist/opskit-mysite-$(hostname).pyz" <sha256 printed by build>
```

Then render the systemd units, review them and enable the timer:

```bash
sudo /usr/local/lib/opskit/opskit render /root/opskit-units   # the folder must be new
sudo sh -c 'systemd-analyze verify /root/opskit-units/* && install -m 0644 /root/opskit-units/opskit-* /etc/systemd/system/'
sudo systemctl daemon-reload && sudo systemctl enable --now opskit-health.timer
sudo /usr/local/lib/opskit/opskit doctor
```

The host now runs in `observe` mode. To let it clean up, set `mode: manage`, enable one job, rebuild and upgrade.

## Keep your configuration private

Your site files describe real servers (hostnames, paths, alert addresses). Keep them in a separate private repository and point the build at it:

```text
my-servers/                  # private repository
  mysite/
    profiles/web.yaml
    hosts/web-01.yaml
    templates/tasks/my-script.sh   # optional: your own templates for components.files
```

```bash
.venv/bin/python build.py --config-dir ../my-servers mysite/web-01
```

Do not use GitHub's Fork button for this: a fork of a public repository is always public.

## Several servers

Add one file per server under `mysite/hosts/`, share policy through a profile, and build each target:

```bash
.venv/bin/python build.py mysite/web-01
.venv/bin/python build.py mysite/db-01
```

Copy each artifact to its own server. An artifact refuses to install on any other hostname.

## Upgrade and roll back

```bash
sudo /usr/local/lib/opskit/opskit upgrade /root/new.pyz --sha256 <sha256 printed by build>
sudo /usr/local/lib/opskit/opskit files          # what would change in managed files
sudo /usr/local/lib/opskit/opskit files apply    # write them; prints the restart commands to run
sudo /usr/local/lib/opskit/opskit rollback       # back to the previous release
```

If schedules or jobs changed, render and install the units again. `rollback` switches the release only: run `files apply` and reinstall the units afterwards to match it.

## Configuration

```text
config/
  defaults.yaml              # every key, with neutral defaults
  sites/<site>/              # or <config-dir>/<site>/
    profiles/<profile>.yaml  # policy for a group of machines (observe/manage, jobs on)
    hosts/<host>.yaml        # one machine: hostname, services, ports, paths, thresholds
    templates/<group>/<file> # optional: templates of this site only
```

Overlay order is defaults → profile → host. Maps merge recursively, lists replace. A site is one company or environment. Keep secrets out of YAML: files that need them (SMTP password, basic-auth) are created by hand on the host with mode 600, and `doctor` reports them when missing.

Key settings:

| Key | Purpose |
|---|---|
| `namespace` | Tool name on the host: `/usr/local/lib/<ns>`, `/var/lib/<ns>`, units `<ns>-*`, metrics `<ns>_*` |
| `org` | Display name in unit descriptions, reports and Grafana dashboards |
| `mode` | `observe` (health only) or `manage` (enabled jobs get timers) |
| `jobs.<name>` | Schedule and limits of each job, see below |
| `components.monitoring` | VictoriaMetrics, Loki, Grafana and exporters as Docker Compose, or ship to a remote stack |
| `components.ai_guard` | One rule set wired into Claude Code, Codex and agy hooks on production hosts |
| `components.files`, `components.units` | Templates rendered with `@@var@@` values; systemd units from argv, no shell |

Every key and its default is in [config/defaults.yaml](config/defaults.yaml).

## Jobs

| Job | What it does |
|---|---|
| `health` | Checks disk, memory, services, web app, PostgreSQL, TLS, backup age and managed files. The only job on by default |
| `system` | Shrinks the systemd journal, cleans the `apt` or `dnf` package cache |
| `docker` | Removes old image tags but keeps the ones in use; prunes build cache only when the disk is nearly full |
| `ide` | Removes old VS Code Server builds and extensions that nothing uses |
| `runner` | Repacks large Git checkouts of an idle GitHub Actions runner |
| `tmp` | Deletes old temporary folders with a given prefix |
| `retention` | Deletes old files and folders inside the folders you list |
| `pdf` | Stops `wkhtmltopdf` processes that hang (Odoo) |

### Retention

One job for every folder you want kept short. Add a line per folder:

```yaml
mode: manage
jobs:
  retention:
    enabled: true
    paths:
      - {path: /home/alice/backups, days: 7, keep: 3}
      - {path: /srv/app/exports, days: 30}
      - {path: /var/log/app, days: 14, match: '*.log.gz'}
```

- It looks only at what sits directly inside `path`. A folder counts as old when nothing anywhere in it changed for `days`.
- `match` limits the line to names that fit a shell pattern (default `*`). It is case-sensitive; other entries are never touched.
- `keep` protects the newest matching entries whatever their age (default 0).
- It deletes as the owner of `path`, skips links and mount points, and takes at most `limit` entries per run, oldest first.
- It does not know about Git: do not point it at checkouts or worktrees that may hold uncommitted work.
- Preview with `opskit cleanup retention`. Deleted data cannot be recovered.
- It runs daily at 04:30 in the host's `timezone`. Set `calendar` to change the time and `limit` (default 100) to change the batch size.

To switch it on for a host that is already installed: build, `upgrade`, then install its timer.

```bash
sudo /usr/local/lib/opskit/opskit upgrade /root/new.pyz --sha256 <sha256 printed by build>
sudo /usr/local/lib/opskit/opskit render /root/opskit-units   # the folder must be new
sudo sh -c 'install -m 0644 /root/opskit-units/opskit-* /etc/systemd/system/'
sudo systemctl daemon-reload && sudo systemctl enable --now opskit-retention.timer
sudo systemctl start opskit-retention.service   # optional: clean now instead of waiting
```

## Optional parts

Everything below is off until a host enables it, so a plain Linux server needs only the health job.

- **Web app probe:** `http_port` and `http_path` (`/web/health` for Odoo).
- **Monitoring** (needs Docker Compose): one central Grafana stack, other servers ship to it with `remote`. List them in `servers`; set `mail: false` for a test server.
- **Odoo:** exporters in `templates/odoo/`, the `odoo` log format, dashboards for `apps`, and the `pdf` job for stuck `wkhtmltopdf` processes. See [config/sites/example-odoo](config/sites/example-odoo): a production server and a staging server.
- **AI guard:** rules for service names, production branch, database and paths come from YAML; empty settings switch their rule off. It stops mistakes, not a determined agent.

## Commands

| Command | Result |
|---|---|
| `plan`, `render DIR` | Merged configuration as JSON, or systemd service/timer pairs in a new folder |
| `status`, `doctor` | Disk, memory, HTTP, PostgreSQL, services, TLS, backups, legacy schedules, installed timers |
| `cleanup [job]`, `maintenance [job]` | Preview by default; `--apply` runs one job |
| `files [diff\|apply]` | Managed config files: show changes, or write them with a backup |
| `history`, `dashboard`, `metrics` | Recent runs, a static HTML page, Prometheus text |
| `drift`, `upgrade`, `rollback` | Check digest and units, switch release atomically, go back one release |

Exit code 0 means success, 1 means the report contains warnings, 2 means blocked or failed.

## Limits

- The `docker` job only handles tags named `sha-<12 hex>` and `test-sha-<12 hex>`.
- `files apply` never deletes: a file or unit removed from the YAML stays on the host until you remove it.
- VictoriaMetrics, Loki and vmagent listen on 127.0.0.1 without a password, so every local user can read the collected logs and metrics.

## Development

```bash
bash verify.sh   # ruff, unit tests, build every host of every site, systemd-analyze on rendered units
```

Requirements: `pip install -r requirements.txt ruff==0.14.10`. CI runs the same script on Python 3.10 and 3.12. Adding a host that uses existing jobs needs only YAML; a new kind of job needs code and tests in `opskit/` and `tests/`.

## License

[MIT](LICENSE)
