#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
#
# A throwaway Prometheus and Grafana filled with demo data, to look at the dashboard and take screenshots.
#   tools/demo_stack.sh up     Grafana on http://127.0.0.1:19505 (admin/admin), Prometheus on :19504; GRAFANA_PORT, PROM_PORT
#   tools/demo_stack.sh down
set -eu

cd "$(dirname "$0")/.."
NET=ghr-demo
PROM_PORT=${PROM_PORT:-19504}
GRAFANA_PORT=${GRAFANA_PORT:-19505}
PROMETHEUS_IMAGE=${PROMETHEUS_IMAGE:-prom/prometheus:v3.14.0}
GRAFANA_IMAGE=${GRAFANA_IMAGE:-grafana/grafana:13.4.0}

down() {
    docker rm -f ghr-demo-grafana ghr-demo-prometheus >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
}

if [ "${1:-}" = down ]; then
    down
    exit 0
fi
if [ "${1:-}" != up ]; then
    echo "usage: $0 up|down" >&2
    exit 2
fi

down
# Backfilled data has no staleness markers: a short look-back keeps finished jobs from lingering as ghosts.
mkdir -p .demo
rm -rf ./.demo/tsdb
mkdir .demo/tsdb
uv run python -m tools.demo backfill --out .demo/demo.om
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/.demo:/demo" --entrypoint promtool "$PROMETHEUS_IMAGE" \
    tsdb create-blocks-from openmetrics /demo/demo.om /demo/tsdb >/dev/null

cat >.demo/prometheus.yml <<'CONFIG'
global:
  scrape_interval: 15s
CONFIG
cat >.demo/datasource.yml <<'CONFIG'
apiVersion: 1
datasources:
  - name: Prometheus
    uid: prom-demo
    type: prometheus
    url: http://ghr-demo-prometheus:9090
    isDefault: true
CONFIG

docker network create "$NET" >/dev/null
docker run -d --name ghr-demo-prometheus --network "$NET" --user "$(id -u):$(id -g)" \
    -p "127.0.0.1:$PROM_PORT:9090" -v "$PWD/.demo:/demo" "$PROMETHEUS_IMAGE" \
    --config.file=/demo/prometheus.yml --storage.tsdb.path=/demo/tsdb --storage.tsdb.retention.time=30d \
    --query.lookback-delta=30s >/dev/null
docker run -d --name ghr-demo-grafana --network "$NET" -p "127.0.0.1:$GRAFANA_PORT:3000" \
    -e GF_AUTH_ANONYMOUS_ENABLED=true -e GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer \
    -v "$PWD/.demo/datasource.yml:/etc/grafana/provisioning/datasources/demo.yml:ro" "$GRAFANA_IMAGE" >/dev/null

tries=0
until curl -fsS "http://127.0.0.1:$GRAFANA_PORT/api/health" >/dev/null 2>&1; do
    tries=$((tries + 1))
    [ "$tries" -lt 90 ] || { echo "Grafana did not start" >&2; exit 1; }
    sleep 1
done
uv run python -m tools.import_local github-runners-dashboard.json --grafana "http://127.0.0.1:$GRAFANA_PORT"
