#!/usr/bin/env bash
# Dump the pipeline database from the running db service into backups/.
#
#   ./backup.sh              the nightly backup, keeps the newest BACKUP_KEEP (14)
#   ./backup.sh before-025   a backup by hand with a label, keeps the newest BACKUP_KEEP_MANUAL (5)
#
# The two kinds are counted apart, so backups by hand never push out the nightly ones.
#
# Against another compose project (for example the local one, from a worktree):
#   COMPOSE_FILE=../../docker-compose.yml COMPOSE_PROJECT_NAME=enrichment_automation_using_llm ./backup.sh

set -euo pipefail

backup_dir="${BACKUP_DIR:-backups}"
service="${DB_SERVICE:-db}"
stamp="$(date +%Y-%m-%d_%H%M%S)"

if [ "$#" -eq 0 ]; then
    prefix="enrichment"
    keep="${BACKUP_KEEP:-14}"
    name="enrichment_$stamp.sql.gz"
elif [[ "$1" =~ ^[a-z0-9-]+$ ]]; then
    prefix="manual"
    keep="${BACKUP_KEEP_MANUAL:-5}"
    name="manual_${stamp}_$1.sql.gz"
else
    echo "backup: a label may only hold small letters, digits and dashes" >&2
    exit 1
fi

mkdir -p "$backup_dir"

target="$backup_dir/$name"
temporary="$target.tmp"
trap 'rm -f -- "$temporary"' EXIT

# POSTGRES_USER and POSTGRES_DB are in the environment of the postgres container
docker compose exec -T "$service" sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' | gzip > "$temporary"

gunzip -t "$temporary"
# An empty dump still makes a gzip file of 20 bytes, so the content is what counts
if [ "$(gunzip -c "$temporary" | wc -c)" -eq 0 ]; then
    echo "backup: the dump is empty, $target was not written" >&2
    exit 1
fi
mv -- "$temporary" "$target"
echo "backup: wrote $target"

# Newest first; everything after the keep limit is deleted
ls -1t "$backup_dir/${prefix}_"*.sql.gz | tail -n "+$((keep + 1))" | while IFS= read -r old; do
    rm -f -- "$old"
    echo "backup: removed $old"
done
