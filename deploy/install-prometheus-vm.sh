#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
#
# Install or update the exporter on an Alpine Prometheus server. Run it in your own terminal: ssh and doas ask for
# their passwords there, and nothing is stored.
#   [SSH_PORT=22] deploy/install-prometheus-vm.sh USER@HOST APP_ID PRIVATE_KEY.pem
set -eu

usage="usage: [SSH_PORT=22] $0 USER@HOST APP_ID PRIVATE_KEY.pem"
[ $# -eq 3 ] || { echo "$usage" >&2; exit 2; }
host=$1
app_id=$2
key=$3
case $app_id in
    '' | *[!A-Za-z0-9.]*) echo "APP_ID must be the number or client id from the App's page" >&2; exit 2 ;;
esac
[ -r "$key" ] || { echo "cannot read the private key file $key" >&2; exit 2; }

root=$(cd "$(dirname "$0")/.." && pwd)
remote=github-runners-deploy
umask 077
work=$(mktemp -d)
ssh_run() {
    ssh -p "${SSH_PORT:-22}" -o ControlPath="$work/s" "$@"
}
cleanup() {
    ssh_run -o BatchMode=yes "$host" "rm -rf $remote" 2>/dev/null || true
    ssh_run -O exit "$host" 2>/dev/null || true
    rm -rf "${work:?}"
}
trap cleanup EXIT
# dash runs the EXIT trap only on a normal exit: turn signals into one, so the key never stays behind.
trap 'exit 130' HUP INT TERM

stage=$work/stage
mkdir -p "$stage/github_runners_exporter"
cp "$root"/github_runners_exporter/*.py "$stage/github_runners_exporter/"
cp "$root/deploy/remote-install.sh" "$root/deploy/github-runners-exporter.openrc" "$stage/"
cp "$root/alerts/github-runners.rules.yml" "$stage/"
cp "$key" "$stage/app.pem"
{
    echo "export GITHUB_APP_ID=$app_id"
    echo "export GITHUB_APP_PRIVATE_KEY_FILE=/etc/github-runners-exporter/app.pem"
} >"$stage/exporter.env"

echo "== SSH password for $host"
ssh_run -fNM "$host"
tar -C "$stage" -cf - . | ssh_run "$host" "umask 077; rm -rf $remote && mkdir $remote && tar -C $remote -xf -"
echo "== doas password"
ssh_run -t "$host" "doas sh $remote/remote-install.sh"
