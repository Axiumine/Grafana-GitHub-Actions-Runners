<p align="center">
  <img src="docs/images/logo.svg" alt="Axirunners logo" width="160" height="160">
</p>

# Axirunners

**Axirunners puts your GitHub Actions runners in Grafana.** See which self-hosted runners are busy or offline, which jobs are waiting, **why** each one waits, and how long jobs
queue and run. A small Prometheus exporter and a Grafana dashboard.

![Current state, pending jobs and runners (demo data)](docs/images/overview.png)

## What you get

- **Now:** runners online, busy and offline; jobs running and waiting; the longest wait; jobs no runner can take.
- **Pending jobs:** every job that has not started, with the reason and a link to GitHub.
- **Runners:** organization and repository runners, what each one is running, how busy it has been.
- **History:** queue wait (median and 95th percentile), slowest workflows, runner time and failed runs by repository.
- **Alerts:** runner offline, job waiting too long, job asking for a runner that does not exist, exporter down.

The whole dashboard: [screenshot](docs/images/dashboard.png).

| Why a job waits | Meaning |
|---|---|
| Runners busy | Runners with its labels are online, all occupied. |
| Runners offline | Runners with its labels exist, none is online. |
| No runner matches | No runner the repository may use has all the labels. It will not start by itself. |
| Idle runner available | A matching runner is free. Normal for a moment; suspicious if it lasts. |
| Waiting for approval | An environment or a fork's pull request needs someone to approve it. |
| Concurrency limit | Another run of the same concurrency group goes first. |
| GitHub-hosted queue | Waiting for one of GitHub's machines. |
| No jobs yet | The run is queued and GitHub has created no job for it. |

## How it works

```mermaid
flowchart LR
    subgraph GH["GitHub"]
        APP["GitHub App<br/>read-only, no webhook"]
        API["REST API<br/>runners, runs, jobs"]
    end

    subgraph HOST["Your monitoring server"]
        AX["Axirunners exporter<br/>polls every 30 s<br/>listens on 127.0.0.1:9504"]
        PROM[("Prometheus<br/>keeps the history")]
        GRAF["Grafana<br/>Axirunners dashboard"]
        ALERT["Alertmanager<br/>optional"]
    end

    CHAT["Telegram, e-mail, ..."]

    AX -- "1. signs a JWT, gets a one-hour token" --> APP
    AX -- "2. asks what changed (answers of 'not modified' are free)" --> API
    PROM -- "3. scrapes /metrics every 15 s" --> AX
    GRAF -- "4. runs queries" --> PROM
    PROM -- "5. evaluates the alert rules" --> ALERT
    ALERT -- "6. sends the message" --> CHAT
```

The exporter asks GitHub about runners, runs and jobs and turns the answer into metrics. It keeps nothing on disk: Prometheus stores the numbers, Grafana draws them, and Alertmanager (if you run one) sends the alerts. Nothing reaches your server from outside: the exporter only makes calls to GitHub, so no webhook and no open port are needed.

## Setup

### 1. Create a GitHub App

The exporter only reads. Open this link, replacing `ORG`, and click **Create GitHub App**:

```
https://github.com/organizations/ORG/settings/apps/new?name=ORG-runners-exporter&url=https://github.com/ORG&public=false&webhook_active=false&actions=read&administration=read&metadata=read&organization_self_hosted_runners=read
```

Then **Generate a private key** (a `.pem` file downloads), note the **App ID**, and **Install App** on the
organization. Every installation of the App is watched.

| Permission | Used for |
|---|---|
| Actions: read | workflow runs and jobs |
| Metadata: read | the list of repositories |
| Self-hosted runners: read (organization) | runners and runner groups |
| Administration: read | runners registered on a single repository; leave it out if you have none |

### 2. Run the exporter

Pick one. It listens on port 9504.

**Docker Compose** (put the key in `deploy/app.pem`):

```sh
GITHUB_APP_ID=123456 EXPORTER_UID=$(id -u) docker compose -f deploy/compose.yaml up -d
```

The same image is published as `ghcr.io/axiumine/axirunners-exporter` for amd64 and arm64.

**An Alpine Prometheus server** (OpenRC): installs the exporter, adds the scrape job and the alert rules, and changes
nothing in Prometheus unless the exporter works and `promtool` accepts the new configuration.

```sh
SSH_PORT=22 deploy/install-prometheus-vm.sh user@prometheus.example APP_ID path/to/key.pem
```

**systemd:** see [deploy/axirunners-exporter.service](deploy/axirunners-exporter.service). Needs Python 3.12,
`prometheus_client` and `PyJWT` with `cryptography`.

### 3. Prometheus and Grafana

```yaml
scrape_configs:
  - job_name: axirunners
    scrape_interval: 15s
    static_configs:
      - targets: ["localhost:9504"]
rule_files:
  - rules/axirunners.yml # a copy of alerts/axirunners.rules.yml
```

In Grafana: **Dashboards → New → Import**, upload
[axirunners-dashboard.json](axirunners-dashboard.json), pick your Prometheus data source.

## Settings

| Variable | Default | |
|---|---|---|
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_FILE` | | the GitHub App |
| `GITHUB_TOKEN`, `GITHUB_ORGS` | | instead of an App: a token and a comma-separated list of organizations |
| `GITHUB_API_URL` | `https://api.github.com` | for GitHub Enterprise Server |
| `LISTEN_ADDRESS`, `LISTEN_PORT` | `127.0.0.1`, `9504` | |
| `POLL_INTERVAL` | `30` | seconds between polls of runners and active repositories |
| `SLOW_INTERVAL` | `600` | seconds between polls of quiet repositories |
| `SWEEP_INTERVAL` | `3600` | seconds between searches for old unfinished runs |
| `RESERVE_PERCENT` | `10` | below this share (0 to 90) of GitHub's hourly allowance, only unfinished runs are followed |
| `MAX_REQUESTS_PER_HOUR` | `0` | a limit of your own, below GitHub's: the requests that count in any hour (unchanged 304 answers do not). `0` means only GitHub's limit applies |
| `WORKERS` | `8` | repositories polled at once |
| `LOG_LEVEL` | `INFO` | |

## Good to know

- **The metrics contain names of private repositories, branches and people.** Keep the port off untrusted networks.
- **History starts when the exporter starts.** Nothing that finished earlier is counted, and Prometheus's retention
  decides how far back you can look.
- **Rate limit.** Repositories with something going on (unfinished runs, a push in the last day, a run in the last
  hour, their own runners) are polled every `POLL_INTERVAL`, the others every `SLOW_INTERVAL`. Requests are
  conditional, and GitHub does not count an unchanged answer. Under 10% of the budget only unfinished runs are
  followed. The dashboard shows what is left and when the allowance refills.
- **How big the budget is.** A GitHub App installation gets 5,000 requests per hour, plus 50 for each repository above
  20 (and for each user above 20), up to 12,500; an organization on GitHub Enterprise Cloud gets 15,000. The whole
  allowance refills at once, one hour after the first request of the window. GitHub does not sell more. A normal
  setup uses a small part of it: 100 repositories take about 80 counted requests per hour. When it runs out, GitHub
  answers 403 or 429 and the exporter waits for the refill.
- **You set how much it uses.** Poll less often with `POLL_INTERVAL`, `SLOW_INTERVAL` and `SWEEP_INTERVAL`, keep a
  share back with `RESERVE_PERCENT`, or give the exporter a ceiling of its own with `MAX_REQUESTS_PER_HOUR`. When it
  reaches that ceiling it waits (and shows as down) until its oldest counted request is an hour old. Keep the ceiling
  above the number of repositories: the first poll after a start asks about each one.
- A token shares its hourly budget with everything else you use it for; a GitHub App has its own.

## Metrics

| Metric | Labels |
|---|---|
| `github_runner_info`, `github_runner_online`, `github_runner_busy` | owner, repo, runner (info adds scope, group, os, labels, version) |
| `github_job_pending_since_seconds` | owner, repo, workflow, job_name, branch, event, actor, labels, state, reason, url |
| `github_job_running_since_seconds` | the same without state and reason, plus runner |
| `github_workflow_runs_total` | owner, repo, workflow, conclusion |
| `github_jobs_completed_total` | owner, repo, workflow, runner, conclusion |
| `github_job_queue_seconds`, `github_job_run_seconds` (histograms) | owner, repo, workflow, runner |
| `github_exporter_*`, `github_api_*` | the exporter's own health and API budget |

## Development

```sh
git config core.hooksPath .githooks   # ruff, tests at 100% coverage, dashboard lint, REUSE
uv run pytest
uv run build_dashboard.py             # edit build_dashboard.py, never the JSON
tools/demo_stack.sh up                # Prometheus and Grafana with invented data, http://127.0.0.1:19505
promtool test rules alerts/axirunners.test.yml
```

## License

[GPL-3.0-or-later](LICENSE). Copyright (C) 2026 Giovanni Manzoni.
