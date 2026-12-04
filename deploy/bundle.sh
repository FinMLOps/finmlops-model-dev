#!/usr/bin/env bash
# Gets everything the API image bakes in (see Dockerfile.api):
#   1. the champion named in the model registry, gs://$MODEL_BUCKET/models/finbert-sentiment/registry.json -> bundle/
#   2. the news scored by that champion -> outputs/: cached in MODEL_BUCKET per champion and news snapshot, so the
#      news is pulled (DVC) and scored on CPU only the first time; a new snapshot
#      starts from the champion's previous scores, so only new articles are scored
#   3. daily closing prices -> outputs/
# Needs read access to the DVC bucket and read/create access to MODEL_BUCKET (set in the shell or in .env).
#   deploy/bundle.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "==> champion from the model registry"
uv run python -m scripts.deploy pull

export MODEL_DIR="$PWD/bundle/model" REGISTRY_FILE="$PWD/bundle/registry.json"
if uv run python -m scripts.deploy scores get; then
  echo "==> news already scored by this champion (cached)"
else
  uv run python -m scripts.deploy scores previous && echo "==> reusing the champion's previous scores"
  echo "==> scoring the new news with it (CPU)"
  uv run dvc pull data/news.parquet.dvc
  uv run python -m api.server score
  uv run python -m scripts.deploy scores put || echo "warning: couldn't cache the scores; the next deploy scores again"
fi
uv run python -m api.server prices \
  || echo "warning: couldn't get prices from Yahoo Finance; the dashboard hides the price line"
