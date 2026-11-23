#!/bin/sh
# Grafana must never start with an empty admin or database password: with an empty admin password
# the default admin/admin login stays on, and an empty database password would go to the
# provisioned data source. The image's own start script is /run.sh.
set -eu

if [ -z "${GRAFANA_ADMIN_PASSWORD:-}" ]; then
    echo "grafana: GRAFANA_ADMIN_PASSWORD is empty; set it in .env" >&2
    exit 1
fi

if [ -z "${GRAFANA_DB_PASSWORD:-}" ]; then
    echo "grafana: GRAFANA_DB_PASSWORD is empty; set it in .env" >&2
    exit 1
fi

exec /run.sh "$@"
