#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REMOTE_HOST="${TEAM_HUB_REMOTE_HOST:-niulai}"
REMOTE_DIR="${TEAM_HUB_REMOTE_DIR:-/mnt/dolphinfs/ssd_pool/docker/user/hadoop-aipnlp/3A/multimodal/yaxinluo/team-agent-hub}"

echo "[deploy] ensuring remote directory on ${REMOTE_HOST}:${REMOTE_DIR}"
ssh "$REMOTE_HOST" "mkdir -p '$REMOTE_DIR'"

echo "[deploy] syncing clean repo files via rsync (excluding .git, data, logs, secrets)"
rsync -avz --delete \
  --exclude '.git/' \
  --exclude 'data/' \
  --exclude 'runs/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude '*.pyo' \
  --exclude '*.log' \
  --exclude '*.pid' \
  --exclude '.DS_Store' \
  --exclude '.pytest_cache/' \
  --exclude '.venv/' \
  --exclude 'venv/' \
  "$REPO_ROOT/" "${REMOTE_HOST}:${REMOTE_DIR}/"

echo "[deploy] restarting persistent service on ${REMOTE_HOST}"
ssh "$REMOTE_HOST" "chmod +x '$REMOTE_DIR/run_server.sh' '$REMOTE_DIR/scripts/t3_bridge.py' && bash '$REMOTE_DIR/run_server.sh' restart"
