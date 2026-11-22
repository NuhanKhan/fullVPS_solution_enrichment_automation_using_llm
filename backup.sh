#!/usr/bin/env bash
# Dump the pipeline database from the running db service into backups/.
# Keeps the newest BACKUP_KEEP dumps, 14 by default.
#
# On the server, from the repo folder:
#   ./backup.sh
#
# Against another compose project (for example the local one, from a worktree):
#   COMPOSE_FILE=../../docker-compose.yml COMPOSE_PROJECT_NAME=enrichment_automation_using_llm ./backup.sh

set -euo pipefail

backup_dir="${BACKUP_DIR:-backups}"
keep="${BACKUP_KEEP:-14}"
service="${DB_SERVICE:-db}"

mkdir -p "$backup_dir"

target="$backup_dir/enrichment_$(date +%Y-%m-%d_%H%M%S).sql.gz"
temporary="$target.tmp"
trap 'rm -f -- "$temporary"' EXIT

# POSTGRES_USER and POSTGRES_DB are in the environment of the postgres container
docker compose exec -T "$service" sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' | gzip > "$temporary"

if [ ! -s "$temporary" ]; then
    echo "backup: the dump is empty, $target was not written" >&2
    exit 1
fi
gunzip -t "$temporary"
mv -- "$temporary" "$target"
echo "backup: wrote $target"

# Newest first; everything after the keep limit is deleted
ls -1t "$backup_dir"/enrichment_*.sql.gz | tail -n "+$((keep + 1))" | while IFS= read -r old; do
    rm -f -- "$old"
    echo "backup: removed $old"
done
