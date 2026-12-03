#!/usr/bin/env bash
# One-time setup of a Google Cloud project for deploy/deploy.sh and the deploy workflow. Safe to run again.
#   GCP_PROJECT=my-project MODEL_BUCKET=my-bucket DVC_BUCKET=finmlops-pipeline-dvc ALERT_EMAILS=a@x.edu,b@x.edu deploy/setup.sh
# It enables the APIs, creates the Artifact Registry repository for the images, and gives a service account exactly
# the roles deploying needs. SERVICE_ACCOUNT reuses an existing one (e.g. the account behind the GCP_SA_KEY secret
# the train workflow already uses); otherwise "finmlops-deployer" is created. Granting access to a bucket in someone
# else's project needs that project's owner to run the bucket lines (or to give you access to do it).
set -euo pipefail

: "${GCP_PROJECT:?set GCP_PROJECT}"
: "${MODEL_BUCKET:?set MODEL_BUCKET, the bucket the champion and registry.json are pushed to}"
REGION="${GCP_REGION:-us-east1}"
REPO="${AR_REPO:-finmlops}"
SA="${SERVICE_ACCOUNT:-finmlops-deployer@$GCP_PROJECT.iam.gserviceaccount.com}"

echo "==> APIs: Cloud Run, Artifact Registry, Cloud Monitoring"
gcloud services enable run.googleapis.com artifactregistry.googleapis.com monitoring.googleapis.com \
  --project "$GCP_PROJECT"

echo "==> Artifact Registry repository $REPO ($REGION)"
gcloud artifacts repositories describe "$REPO" --location "$REGION" --project "$GCP_PROJECT" >/dev/null 2>&1 \
  || gcloud artifacts repositories create "$REPO" --repository-format docker --location "$REGION" \
       --project "$GCP_PROJECT" --description "FinMLOps API and web images"
# every deploy adds an image; keep the newest 5 of each (api, web) so storage doesn't grow forever
cat > /tmp/finmlops-cleanup.json <<'JSON'
[{"name": "keep-newest-5", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 5}},
 {"name": "delete-the-rest", "action": {"type": "Delete"}, "condition": {"tagState": "any", "olderThan": "1d"}}]
JSON
gcloud artifacts repositories set-cleanup-policies "$REPO" --location "$REGION" --project "$GCP_PROJECT" \
  --policy /tmp/finmlops-cleanup.json --no-dry-run --quiet >/dev/null

echo "==> service account $SA"
# an account from another project (e.g. the one behind GCP_SA_KEY) is used as is, never created here
if [[ "$SA" == *"@$GCP_PROJECT.iam.gserviceaccount.com" ]] \
   && ! gcloud iam service-accounts describe "$SA" --project "$GCP_PROJECT" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA%%@*}" --project "$GCP_PROJECT" --display-name "FinMLOps deployer"
fi
# deploy Cloud Run services, push images, act as the runtime account, create the uptime check
for role in roles/run.admin roles/artifactregistry.writer roles/iam.serviceAccountUser roles/monitoring.editor; do
  gcloud projects add-iam-policy-binding "$GCP_PROJECT" --member "serviceAccount:$SA" --role "$role" \
    --condition None --quiet >/dev/null
done

echo "==> read access to the model registry and the news snapshot, and to cache the scored news"
gcloud storage buckets add-iam-policy-binding "gs://${MODEL_BUCKET#gs://}" --member "serviceAccount:$SA" \
  --role roles/storage.objectViewer >/dev/null
# create only: deploy/bundle.sh adds new cached scores, but can't overwrite or delete anything in the bucket
gcloud storage buckets add-iam-policy-binding "gs://${MODEL_BUCKET#gs://}" --member "serviceAccount:$SA" \
  --role roles/storage.objectCreator >/dev/null
if [ -n "${DVC_BUCKET:-}" ]; then
  gcloud storage buckets add-iam-policy-binding "gs://${DVC_BUCKET#gs://}" --member "serviceAccount:$SA" \
    --role roles/storage.objectViewer >/dev/null
fi

# email ALERT_EMAILS (comma-separated) when the API's uptime check fails; the check is made by the first deploy,
# so run this script again after it. Each address and the policy are created once.
CHECK_ID=$(gcloud monitoring uptime list-configs --project "$GCP_PROJECT" --filter "displayName=finmlops-api-health" \
  --format 'value(name.basename())' 2>/dev/null | head -1)
if [ -n "${ALERT_EMAILS:-}" ] && [ -z "$CHECK_ID" ]; then
  echo "==> uptime alert: no uptime check yet; deploy once, then run this script again"
elif [ -n "${ALERT_EMAILS:-}" ]; then
  echo "==> uptime alert to $ALERT_EMAILS"
  CHANNELS=()
  for email in ${ALERT_EMAILS//,/ }; do
    ch=$(gcloud beta monitoring channels list --project "$GCP_PROJECT" --filter "labels.email_address=\"$email\"" \
      --format 'value(name)' | head -1)
    [ -n "$ch" ] || ch=$(gcloud beta monitoring channels create --project "$GCP_PROJECT" --type email \
      --display-name "$email" --channel-labels "email_address=$email" --format 'value(name)')
    CHANNELS+=("$ch")
  done
  if [ -z "$(gcloud alpha monitoring policies list --project "$GCP_PROJECT" \
      --filter 'displayName="FinMLOps API is down"' --format 'value(name)')" ]; then
    # down = failing from 2+ checker regions for 5 minutes; closes itself 30 minutes after it recovers
    cat > /tmp/finmlops-alert.json <<JSON
{"displayName": "FinMLOps API is down", "combiner": "OR", "alertStrategy": {"autoClose": "1800s"},
 "documentation": {"content": "The uptime check on the API's /api/health is failing. See DEPLOY.md, Logs and monitoring."},
 "conditions": [{"displayName": "uptime check failing", "conditionThreshold": {
   "filter": "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" AND resource.type=\"uptime_url\" AND metric.label.check_id=\"$CHECK_ID\"",
   "aggregations": [{"alignmentPeriod": "1200s", "perSeriesAligner": "ALIGN_NEXT_OLDER",
     "crossSeriesReducer": "REDUCE_COUNT_FALSE", "groupByFields": ["resource.label.project_id", "resource.label.host"]}],
   "comparison": "COMPARISON_GT", "thresholdValue": 1, "duration": "300s", "trigger": {"count": 1}}}]}
JSON
    gcloud alpha monitoring policies create --project "$GCP_PROJECT" --policy-from-file /tmp/finmlops-alert.json \
      --notification-channels "$(IFS=,; echo "${CHANNELS[*]}")" >/dev/null
  fi
fi

cat <<EOF

Done. To deploy from GitHub Actions, add to the repo (Settings -> Secrets and variables -> Actions):
  secret    GCP_SA_KEY    a JSON key of $SA
                          (gcloud iam service-accounts keys create key.json --iam-account $SA; never commit it)
  variable  GCP_PROJECT   $GCP_PROJECT
  variable  GCP_REGION    $REGION
  variable  MODEL_BUCKET  ${MODEL_BUCKET#gs://}
To deploy from this machine instead: GCP_PROJECT=$GCP_PROJECT MODEL_BUCKET=${MODEL_BUCKET#gs://} deploy/deploy.sh
EOF
