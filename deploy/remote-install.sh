#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
#
# Runs as root on the Prometheus server (Alpine, OpenRC), from the folder install-prometheus-vm.sh uploads.
# The exporter is installed and must answer first; only then is Prometheus changed, and only if promtool accepts
# the whole new configuration.
set -eu

S=$(cd "$(dirname "$0")" && pwd)
NAME=github-runners-exporter
LIB=/usr/lib/$NAME
ETC=/etc/$NAME
PROM_DIR=${PROM_DIR:-/etc/prometheus}
C=$PROM_DIR/prometheus.yml
PORT=9504

fail() {
    echo "FAILED: $1" >&2
    exit 1
}

[ -e /etc/alpine-release ] || fail "this script is for Alpine Linux"
[ -f "$C" ] || fail "$C not found"
P=$(command -v promtool || echo /usr/local/bin/promtool)
[ -x "$P" ] || fail "promtool not found"
api=$(sed -n 's/^export GITHUB_API_URL=//p' "$S/exporter.env")
wget -q -T 15 -O /dev/null "${api:-https://api.github.com}/meta" || fail "this server cannot reach the GitHub API"
"$P" check rules "$S/github-runners.rules.yml" >/dev/null || fail "promtool rejects the alert rules"

apk add -q --no-progress python3 py3-prometheus-client py3-jwt py3-cryptography || fail "apk add failed"
id github-runners >/dev/null 2>&1 || {
    addgroup -S github-runners
    adduser -S -D -H -h /var/empty -s /sbin/nologin -G github-runners github-runners
}

# What works now is kept until the new version has read GitHub.
keep=$(mktemp -d)
trap 'rm -rf "${keep:?}"' EXIT
trap 'exit 130' HUP INT TERM
update=0
if [ -d "$LIB" ] && [ -f "/etc/init.d/$NAME" ]; then
    update=1
    cp -a "$LIB" "$keep/lib"
    cp -p "/etc/init.d/$NAME" "$keep/init"
    cp -p "/etc/conf.d/$NAME" "$keep/conf"
    [ ! -f "$ETC/app.pem" ] || cp -p "$ETC/app.pem" "$keep/app.pem"
fi

restore() {
    rm -rf "${LIB:?}"
    cp -a "$keep/lib" "$LIB"
    cp -p "$keep/init" "/etc/init.d/$NAME"
    cp -p "$keep/conf" "/etc/conf.d/$NAME"
    [ ! -f "$keep/app.pem" ] || cp -p "$keep/app.pem" "$ETC/app.pem"
    rc-service "$NAME" restart
}

rm -rf "$LIB.new"
mkdir -p "$LIB.new"
cp -r "$S/github_runners_exporter" "$LIB.new/"
chmod -R u=rwX,go=rX "$LIB.new"
rm -rf "$LIB"
mv "$LIB.new" "$LIB"

mkdir -p "$ETC"
chown root:github-runners "$ETC"
chmod 750 "$ETC"
if [ -f "$S/app.pem" ]; then
    install -m 0440 -o root -g github-runners "$S/app.pem" "$ETC/app.pem"
fi
(
    umask 077
    {
        echo "export PYTHONPATH=$LIB PYTHONDONTWRITEBYTECODE=1"
        cat "$S/exporter.env"
    } >"/etc/conf.d/$NAME"
)
install -m 0755 "$S/$NAME.openrc" "/etc/init.d/$NAME"
rc-update add "$NAME" default >/dev/null
rc-service "$NAME" restart

echo "Waiting for the first poll (a large organization takes a minute or two)..."
tries=0
until wget -q -O - "http://127.0.0.1:$PORT/metrics" 2>/dev/null | grep -q '^github_exporter_up{.*} 1\.0$'; do
    tries=$((tries + 1))
    if [ "$tries" -ge "${HEALTH_TRIES:-60}" ]; then
        tail -n 20 "/var/log/$NAME.log" >&2 || true
        if [ "$update" = 1 ]; then
            restore
            fail "the new version cannot read GitHub (log above); the previous one is running again"
        fi
        rc-service "$NAME" stop || true
        rc-update del "$NAME" default >/dev/null || true
        fail "the exporter cannot read GitHub (log above); Prometheus was not changed"
    fi
    sleep 5
done
wget -q -O - "http://127.0.0.1:$PORT/metrics" | grep '^github_exporter_missing_permission' || true

mkdir -p "$PROM_DIR/rules"
[ -e "$C.bak-github-runners" ] || cp -p "$C" "$C.bak-github-runners"
cp -p "$C" "$C.new"
if ! grep -q '^ *- job_name: *["'\'']\{0,1\}github_runners' "$C.new"; then
    # Same indentation as the jobs already there; scrape_configs must be the last section (promtool checks).
    indent=$(sed -n 's/^\( *\)- job_name:.*/\1/p' "$C" | head -n 1)
    {
        echo ""
        echo "$indent- job_name: github_runners"
        echo "$indent  scrape_interval: 15s"
        echo "$indent  scrape_timeout: 10s"
        echo "$indent  static_configs:"
        echo "$indent    - targets: ['127.0.0.1:$PORT']"
    } >>"$C.new"
fi
rules=$PROM_DIR/rules/github-runners.yml
rm -f "$S/rules.before"
[ ! -e "$rules" ] || cp -p "$rules" "$S/rules.before"
install -m 0644 "$S/github-runners.rules.yml" "$rules"
if "$P" check config "$C.new" >/dev/null; then
    mv "$C.new" "$C"
    rc-service prometheus reload
else
    rm -f "$C.new"
    if [ -e "$S/rules.before" ]; then cp -p "$S/rules.before" "$rules"; else rm -f "$rules"; fi
    fail "promtool rejects the new Prometheus configuration; it was not changed"
fi
grep -q 'rules/\*' "$C" || echo "NOTE: add $PROM_DIR/rules/*.yml to rule_files in $C for the alerts to load"
echo "DEPLOYED: exporter running, scrape job github_runners and alert rules loaded"
