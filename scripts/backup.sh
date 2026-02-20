#!/usr/bin/env bash
# ============================================================
# AutoWiki RAG — Backup Script
# ============================================================
# Run via cron: 0 3 * * * /opt/autowiki-rag/scripts/backup.sh
#
# Backs up:
#   - All PostgreSQL databases (pg_dump)
#   - Outline file storage
#   - Docker volumes metadata
#
# Retention: configurable via BACKUP_RETENTION_DAYS
# ============================================================

set -euo pipefail

# Configuration
COMPOSE_DIR="${COMPOSE_DIR:-/opt/autowiki-rag}"
BACKUP_ROOT="${BACKUP_DIR:-/data/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-30}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_DIR="${BACKUP_ROOT}/${TIMESTAMP}"

# Load env
if [ -f "${COMPOSE_DIR}/.env" ]; then
    set -a
    source "${COMPOSE_DIR}/.env"
    set +a
fi

PG_USER="${POSTGRES_USER:-autowiki_admin}"
PG_CONTAINER="autowiki-postgres"

echo "=== AutoWiki Backup — ${TIMESTAMP} ==="

# Create backup directory
mkdir -p "${BACKUP_DIR}"

# --- PostgreSQL Dumps ---
echo "[1/4] Dumping PostgreSQL databases..."

for db in outline autowiki authentik openwebui; do
    echo "  Dumping ${db}..."
    docker exec "${PG_CONTAINER}" pg_dump \
        -U "${PG_USER}" \
        --format=custom \
        --compress=6 \
        "${db}" > "${BACKUP_DIR}/${db}.dump" 2>/dev/null || {
        echo "  WARNING: Failed to dump ${db} (may not exist yet)"
    }
done

# --- Outline File Storage ---
echo "[2/4] Backing up Outline file storage..."
docker cp autowiki-outline:/var/lib/outline/data "${BACKUP_DIR}/outline-files" 2>/dev/null || {
    echo "  WARNING: Could not backup Outline files"
}

# --- Volume list for reference ---
echo "[3/4] Recording volume information..."
docker volume ls --filter name=autowiki | tee "${BACKUP_DIR}/volumes.txt"

# --- Compress ---
echo "[4/4] Compressing backup..."
cd "${BACKUP_ROOT}"
tar -czf "${TIMESTAMP}.tar.gz" "${TIMESTAMP}/"
rm -rf "${TIMESTAMP}/"

BACKUP_SIZE=$(du -sh "${TIMESTAMP}.tar.gz" | cut -f1)
echo "  Backup: ${BACKUP_ROOT}/${TIMESTAMP}.tar.gz (${BACKUP_SIZE})"

# --- Cleanup old backups ---
echo "Cleaning up backups older than ${RETENTION_DAYS} days..."
find "${BACKUP_ROOT}" -name "*.tar.gz" -mtime "+${RETENTION_DAYS}" -delete -print

echo "=== Backup complete ==="
