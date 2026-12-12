#!/usr/bin/env bash

# pywrangler-deploy.sh
export WORKER_DIR="$(realpath "$(dirname "$0")/..")"

bash -c "cd $WORKER_DIR; uv run pywrangler deploy"
