#!/usr/bin/env bash
# Deploys Market Pulse to Google Cloud Run, start to finish (the deploy workflow runs this same script):
#   1. bundle the champion from the model registry and score the news with it (deploy/bundle.sh)
#   2. build the API and web images and push them to Artifact Registry
#   3. deploy the API, then the web app pointed at it
#   4. smoke-test both live services, and make sure an uptime check watches the API
# One-time project setup first: deploy/setup.sh. Step-by-step guide: DEPLOY.md.
#   GCP_PROJECT=my-project MODEL_BUCKET=my-bucket deploy/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

: "${GCP_PROJECT:?set GCP_PROJECT, the Google Cloud project to deploy to}"
REGION="${GCP_REGION:-us-east1}"
REPO="${AR_REPO:-finmlops}"
API="${API_SERVICE:-finmlops-api}"
WEB="${WEB_SERVICE:-finmlops-web}"
TAG="${TAG:-$(git rev-parse --short HEAD)}"
IMAGES="$REGION-docker.pkg.dev/$GCP_PROJECT/$REPO"
WHERE=(--region "$REGION" --project "$GCP_PROJECT")

deploy/bundle.sh

echo "==> building and pushing the images (tag $TAG)"
gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet
# api:latest is only a build cache (deploys use $TAG): BuildKit reuses its layers, so a deploy without a uv.lock
# change doesn't download PyTorch again. The very first build finds no cache and builds everything.
export DOCKER_BUILDKIT=1
# --platform: Cloud Run runs only x86 images; on an Apple Silicon Mac, Docker emulates x86 for the build.
# --provenance=false: push one image per deploy (no attestation or manifest list), so the cleanup policy in
# deploy/setup.sh (newest 5) counts deploys, not pieces of them
docker build --platform linux/amd64 --provenance=false -f Dockerfile.api --cache-from "$IMAGES/api:latest" --build-arg BUILDKIT_INLINE_CACHE=1 \
  -t "$IMAGES/api:$TAG" -t "$IMAGES/api:latest" .
docker build --platform linux/amd64 --provenance=false -t "$IMAGES/web:$TAG" web
docker push --all-tags "$IMAGES/api"
docker push "$IMAGES/web:$TAG"

echo "==> deploying the API ($API)"
# the site's address, so the API's / can point at it (empty on the very first deploy)
WEB_URL=$(gcloud run services describe "$WEB" "${WHERE[@]}" --format 'value(status.url)' 2>/dev/null || true)
# 2 GiB holds FinBERT on CPU, startup CPU boost loads it faster; MIN_INSTANCES=1 removes cold starts but costs more
gcloud run deploy "$API" --image "$IMAGES/api:$TAG" "${WHERE[@]}" --allow-unauthenticated --quiet \
  --port 8080 --memory 2Gi --cpu 2 --cpu-boost --concurrency 8 --timeout 120 \
  --min-instances "${MIN_INSTANCES:-0}" --max-instances 3 --set-env-vars "SITE_URL=$WEB_URL" \
  --labels "app=finmlops,commit=$TAG"
API_URL=$(gcloud run services describe "$API" "${WHERE[@]}" --format 'value(status.url)')

echo "==> deploying the web app ($WEB), pointed at $API_URL"
gcloud run deploy "$WEB" --image "$IMAGES/web:$TAG" "${WHERE[@]}" --allow-unauthenticated --quiet \
  --port 8080 --memory 512Mi --cpu 1 --max-instances 3 --set-env-vars "API_URL=$API_URL" \
  --labels "app=finmlops,commit=$TAG"
WEB_URL=$(gcloud run services describe "$WEB" "${WHERE[@]}" --format 'value(status.url)')

echo "==> smoke test"
uv run python -m scripts.deploy check "$API_URL" "$WEB_URL"

echo "==> uptime check on $API_URL/api/health (Cloud Monitoring)"
CHECK="$API-health"
if [ -z "$(gcloud monitoring uptime list-configs --project "$GCP_PROJECT" --filter "displayName=$CHECK" --format 'value(name)' 2>/dev/null)" ]; then
  gcloud monitoring uptime create "$CHECK" --project "$GCP_PROJECT" --resource-type uptime-url \
    --resource-labels "host=${API_URL#https://},project_id=$GCP_PROJECT" --protocol https --path /api/health --period 5 \
    || echo "warning: couldn't create the uptime check; add it in the console (DEPLOY.md, Monitoring)"
fi

echo "deployed: site $WEB_URL  ·  API $API_URL"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  { echo "api_url=$API_URL"; echo "web_url=$WEB_URL"; } >> "$GITHUB_OUTPUT"
fi
