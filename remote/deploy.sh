#!/usr/bin/env bash
# Build the page and apply the Terraform. Re-run after any change to either.
#
#   remote/deploy.sh                 # plan and apply
#   remote/deploy.sh -auto-approve   # without the prompt
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
project="${DEX_REMOTE_PROJECT:-dex-remote}"
export PATH="$HOME/google-cloud-sdk/bin:$HOME/.local/bin:$PATH"

# Terraform authenticates as whoever gcloud is signed in as.
GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
export GOOGLE_OAUTH_ACCESS_TOKEN

# What Terraform itself needs before it can enable the rest.
gcloud services enable cloudresourcemanager.googleapis.com serviceusage.googleapis.com \
  storage.googleapis.com --project "$project"

if ! gcloud storage buckets describe "gs://${project}-tfstate" --project "$project" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${project}-tfstate" --project "$project" \
    --location=us-central1 --uniform-bucket-level-access --public-access-prevention
  gcloud storage buckets update "gs://${project}-tfstate" --versioning
fi

# The page builds dex's own viewers from ../web, with the repository's packages.
[ -d "$here/../node_modules/mermaid" ] || (cd "$here/.." && npm ci --no-audit --no-fund >/dev/null)
(cd "$here/web" && npm ci --no-audit --no-fund >/dev/null && npm run build)

cd "$here/terraform"
terraform init -input=false -reconfigure -backend-config="bucket=${project}-tfstate" >/dev/null
# Firebase is added to the project in the console (its terms need a person);
# adopt it rather than trying to create it again.
if ! terraform state list 2>/dev/null | grep -q '^google_firebase_project.this$'; then
  terraform import -input=false -var "project_id=${project}" google_firebase_project.this "projects/${project}" \
    >/dev/null 2>&1 || echo "Firebase is not on ${project} yet: see remote/README.md, First deploy." >&2
fi
# A native game's Apple app registered before it was in Terraform (or by hand): adopt it,
# since Firebase refuses a second app with the same bundle id.
existing_apple=$(curl -fsS -H "Authorization: Bearer ${GOOGLE_OAUTH_ACCESS_TOKEN}" -H "x-goog-user-project: ${project}" \
  "https://firebase.googleapis.com/v1beta1/projects/${project}/iosApps" 2>/dev/null \
  | python3 -c 'import json,sys; [print(a["bundleId"], a["appId"]) for a in json.load(sys.stdin).get("apps", [])]' || true)
while read -r bundle app_id; do
  [ -n "$bundle" ] || continue
  address="google_firebase_apple_app.games[\"${bundle}\"]"
  if ! terraform state list 2>/dev/null | grep -qF "$address"; then
    terraform import -input=false -var "project_id=${project}" "$address" "projects/${project}/iosApps/${app_id}" >/dev/null 2>&1 || true
  fi
done <<< "$existing_apple"
# config.json was once uploaded with the build as well as by `config`: forget that copy (the
# object stays; `config` keeps it), so the apply does not delete what `config` writes.
if terraform state list 2>/dev/null | grep -qF 'google_storage_bucket_object.web["config.json"]'; then
  terraform state rm 'google_storage_bucket_object.web["config.json"]' >/dev/null
fi
terraform apply -input=false -var "project_id=${project}" "$@"

# For `npm run dev` in remote/web: the same config the bucket serves.
gcloud storage cat "gs://${project}-web/config.json" > "$here/web/public/config.json"

# The page on Firebase Hosting — on the authDomain's own domain, where the
# sign-in helper is first-party (README: "The page"; served from the bucket
# the helper is third-party and browsers that partition cross-site storage
# break its sign-in). The CLI uploads dist/ with the deployment's service
# account; Terraform owns the site, the CLI owns the versions.
if [ ! -f "${HOME}/.config/dex/remote-sa.json" ]; then
  echo "Hosting deploy: ${HOME}/.config/dex/remote-sa.json is missing — run setup-local.sh." >&2
  exit 1
fi
cp "$here/web/public/config.json" "$here/web/dist/config.json"
# Hosting serves the same page at every path — its rewrite sends what it does
# not find to index.html — so the copy deployed there must not resolve the
# build's relative URLs against the path: at /ml/chat, ./assets/x.js would be
# asked at /ml/assets/x.js, the rewrite would answer with index.html, and the
# browser would try to run HTML as the script — a blank page. A <base> makes
# the relative URLs (the script, the stylesheet, the shell's config.json
# fetch) resolve from the root, at any depth. The bucket copy keeps the
# build's relative paths — terraform uploaded dist/ before this point, and
# the next build regenerates it; deep links are a Hosting feature, the
# bucket serves one fixed path.
python3 - "$here/web/dist/index.html" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
s = p.read_text()
if "<base " not in s:
    p.write_text(s.replace("<head>", '<head>\n    <base href="/">', 1))
PY
(cd "$here/web" && GOOGLE_APPLICATION_CREDENTIALS="${HOME}/.config/dex/remote-sa.json" \
  npx --yes firebase-tools@16 deploy --only hosting --non-interactive --force)

echo
echo "Page: $(terraform output -raw url)"
echo "Bucket copy: $(terraform output -raw bucket_url)"
