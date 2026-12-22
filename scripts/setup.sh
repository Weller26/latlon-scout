#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

WITH_OSM=false
WITH_LANGFUSE=false

usage() {
    cat <<'EOF'
Usage: ./scripts/setup.sh [options]

Options:
  --with-osm       Download and import the local OSM SQLite catalog (requires osmium-tool).
  --with-langfuse  Generate langfuse/.env with random secrets (if it does not exist).
  -h, --help       Show this help message.
EOF
}

for arg in "$@"; do
    case "$arg" in
        --with-osm) WITH_OSM=true ;;
        --with-langfuse) WITH_LANGFUSE=true ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            usage >&2
            exit 1
            ;;
    esac
done

echo "==> Setting up Python virtual environment"
if command -v uv >/dev/null 2>&1; then
    if [[ ! -d .venv ]]; then
        uv venv --python 3.12
    fi
    uv pip install -r requirements.txt
else
    if ! command -v python3 >/dev/null 2>&1; then
        echo "Error: install python3 (3.12+) or uv first." >&2
        exit 1
    fi
    if [[ ! -d .venv ]]; then
        python3 -m venv .venv
    fi
    .venv/bin/python -m pip install --upgrade pip
    .venv/bin/python -m pip install -r requirements.txt
fi

echo "==> Checking .env"
if [[ -f .env ]]; then
    echo "    .env already exists; leaving it untouched."
else
    (
        umask 077
        cp .env.example .env
    )
    chmod 600 .env
    echo "    Created .env from .env.example (mode 600)."
    echo "    Edit .env and set LLM_API_KEY, MODEL (and optionally 2GIS_API_KEY)."
fi

if [[ "$WITH_OSM" == true ]]; then
    echo "==> Downloading and importing OSM catalog"
    if ! command -v osmium >/dev/null 2>&1; then
        echo "Error: osmium-tool is not installed. Install it first (e.g. sudo apt install osmium-tool)." >&2
        exit 1
    fi
    .venv/bin/python -m app.osm_import --download
elif [[ ! -f data/ekb/ekb-objects.sqlite3 ]]; then
    echo "==> Note: data/ekb/ekb-objects.sqlite3 not found."
    echo "    Without it, the agent falls back to Overpass (organizations only)."
    echo "    To build the local catalog later: install osmium-tool and run ./scripts/setup.sh --with-osm"
else
    echo "==> Local OSM catalog found at data/ekb/ekb-objects.sqlite3"
fi

if [[ "$WITH_LANGFUSE" == true ]]; then
    echo "==> Checking langfuse/.env"
    if [[ -f langfuse/.env ]]; then
        echo "    langfuse/.env already exists; leaving it untouched."
    else
        .venv/bin/python - <<'PY'
import os
import secrets
from pathlib import Path

pg_password = secrets.token_hex(24)
minio_password = secrets.token_hex(24)
content = "\n".join([
    "# Langfuse",
    "NEXTAUTH_URL=http://localhost:3000",
    f"NEXTAUTH_SECRET={secrets.token_hex(32)}",
    f"SALT={secrets.token_hex(32)}",
    f"ENCRYPTION_KEY={secrets.token_hex(32)}",
    "TELEMETRY_ENABLED=false",
    "# Set to true after creating the initial admin user in production:",
    "LANGFUSE_DISABLE_SIGNUP_ONBOARDING=false",
    "",
    "# PostgreSQL",
    f"POSTGRES_PASSWORD={pg_password}",
    f"DATABASE_URL=postgresql://postgres:{pg_password}@postgres:5432/postgres",
    "",
    "# ClickHouse",
    f"CLICKHOUSE_PASSWORD={secrets.token_hex(24)}",
    "",
    "# Redis",
    f"REDIS_AUTH={secrets.token_hex(24)}",
    "",
    "# MinIO",
    f"MINIO_ROOT_PASSWORD={minio_password}",
    f"LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY={minio_password}",
    f"LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY={minio_password}",
    f"LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY={minio_password}",
    "",
])
target = Path("langfuse/.env")
fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(content)
PY
        echo "    Generated langfuse/.env with random secrets (mode 600)."
        echo "    Start Langfuse with: docker compose -f langfuse/docker-compose.yml --env-file langfuse/.env up -d"
    fi
fi