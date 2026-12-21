#!/usr/bin/env bash
#
# takeover.sh: bring the services back on the cold standby. Runs ON the standby, as root.
#
#   sudo ./takeover.sh --dry-run                                   # pull, refresh, check; start nothing
#   sudo ./takeover.sh --primary-is-down                           # the real takeover
#   sudo ./takeover.sh --primary-is-down --pass-file /root/offsite.pass    # encrypted (.gpg) secrets bundle
#
# Why it refuses a real run without --primary-is-down: the standby carries the
# same tunnel credentials and the same API keys as the primary. With both
# alive, the tunnel would split live traffic between two hosts, a bot would
# answer every message twice, and a scheduler would publish the same posts
# twice. Only a person can confirm the primary is really down and will stay
# down, so the flag is that person's signature.
#
# The secrets bundle sits next to the data bundles, in the private, versioned
# bucket, as a plain .tar.gz or a gpg-encrypted .tar.gz.gpg. Only the encrypted
# form needs --pass-file. Its passphrase lives in a password manager that does
# NOT depend on the homelab (no circular dependency): write it to a root-only
# file, run this, delete the file. The bundle is chosen before anything is
# pulled, so a run that needs the passphrase and lacks it stops with nothing
# changed.
#
# Steps:
#   1. Pull the newest bundle of every family from S3 (same region: no egress)
#      and check it. A damaged one stops the run with nothing changed.
#   2. Unpack the secrets bundle (an encrypted one is decrypted first) and put
#      back each service's .env and the tunnel credentials. On --dry-run the
#      bundle is only named, never downloaded: a rehearsal host holds no live
#      secret.
#   3. Refresh each service's data from its bundle.
#   4. HOLD every scheduled job that is already due ("held-failover"). A
#      scheduler started from a snapshot would otherwise publish everything
#      that was pending when the snapshot was taken, including what the primary
#      already published since. Held jobs are released by a person, one by one.
#      On --dry-run, every live API key is also stripped from the job store.
#   5. Remove the rehearsal block from /etc/hosts, start the services and the
#      tunnel, and print what answers.
set -euo pipefail

BUCKET="${BUCKET:-example-offsite-bucket}"
REGION="${REGION:-us-east-1}"
APPS=/srv/apps                       # where each service lives on the standby
STAGE=/srv/takeover
SERVICE_USER=svc
FAMILIES=(app-a app-b)               # data bundles the services need
SERVICES=(app-a app-b scheduler)     # systemd units, installed but disabled
JOB_STORES=("$APPS/app-a/data/scheduled-jobs.json")
HEALTH_URLS=(http://127.0.0.1:3001/api/health http://127.0.0.1:3002/healthz)

log() { printf '[%s] %s\n' "$(date +%T)" "$*"; }

# The secrets bundle to restore, from `aws s3 ls` of bundles/secrets/ on stdin.
# A bundle's name starts with its date (YYYY-MM-DD), and the newest date wins.
# On the same date the plain form (.tar.gz) wins over the encrypted one
# (.tar.gz.gpg), since it needs no passphrase. Any other name is ignored.
# Prints nothing and fails when no bundle is listed.
pick_secrets_bundle() {
  LC_ALL=C awk '
    $4 ~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]/ && $4 ~ /\.tar\.gz(\.gpg)?$/ {
      key = substr($4, 1, 10) ($4 ~ /\.gpg$/ ? 0 : 1) $4
      if (key > best) { best = key; name = $4 }
    }
    END { if (name == "") exit 1; print name }'
}

# Before anything is pulled: which secrets bundle this run restores, and in
# which form. Only the gpg form needs --pass-file, and a real run without
# it stops here, with nothing changed yet.
choose_secrets_bundle() {
  SECRETS_BUNDLE="$(aws s3 ls "s3://$BUCKET/bundles/secrets/" --region "$REGION" | pick_secrets_bundle)" \
    || { echo "no secrets bundle under s3://$BUCKET/bundles/secrets/" >&2; return 1; }
  if [[ "$SECRETS_BUNDLE" != *.gpg ]]; then
    log "secrets bundle: $SECRETS_BUNDLE (plain)"
  elif (( DRY )); then
    log "secrets bundle: $SECRETS_BUNDLE (encrypted, gpg: a real takeover needs --pass-file)"
  elif [[ -s "$PASS_FILE" ]]; then
    log "secrets bundle: $SECRETS_BUNDLE (encrypted, gpg)"
  else
    echo "refusing: the secrets bundle $SECRETS_BUNDLE is encrypted (gpg): pass --pass-file with its passphrase" >&2
    return 2
  fi
}

# Step 1, one family: download the bundle, unpack it and check it against the
# SHA256SUMS that backups/backup_snapshot.sh puts in every snapshot. A bundle
# that fails stops the run here, before step 3 replaces the standby's copy.
# (`tar ... && rm ...` would not stop it: `set -e` ignores a failure on the
# left of `&&`.) Sets SNAPSHOT to the unpacked snapshot directory.
pull_family() {
  local fam="$1" obj="$2" dir="$STAGE/$1"
  rm -rf "${STAGE:?}/$fam"; mkdir -p "$dir"
  aws s3 cp "s3://$BUCKET/bundles/$fam/$obj" "$dir/" --region "$REGION" --only-show-errors || return 1
  if ! tar -xf "$dir/$obj" -C "$dir"; then
    damaged "$fam" "$obj" "it does not unpack"; return 1
  fi
  rm -f "$dir/$obj"
  SNAPSHOT="$(find "$dir" -mindepth 1 -maxdepth 1 -type d | sort | tail -1)"
  if [[ -z "$SNAPSHOT" ]]; then
    damaged "$fam" "$obj" "there is no snapshot directory in it"; return 1
  elif [[ ! -f "$SNAPSHOT/SHA256SUMS" ]]; then
    log "  $fam: no SHA256SUMS in $obj, contents not verified"
  elif ! (cd "$SNAPSHOT" && sha256sum --check --quiet --strict SHA256SUMS); then
    damaged "$fam" "$obj" "its files do not match SHA256SUMS"; return 1
  fi
}

damaged() {
  echo "stopping: bundles/$1/$2 is damaged: $3. Nothing on this host was changed." >&2
  echo "Move that object out of bundles/$1/ and run this again to use the bundle before it." >&2
}

# Step 2. The downloaded archive is deleted once unpacked, and also when
# unpacking fails. On --dry-run nothing is downloaded at all.
restore_secrets() {
  local bundle="$1" archive="$STAGE/secrets.tar.gz" rc=0 f svc_home
  if (( DRY )); then
    log "  dry run: not downloading or unpacking $bundle"
    return 0
  fi
  if [[ "$bundle" == *.gpg ]]; then archive+=.gpg; fi
  rm -rf "${STAGE:?}/secrets"
  aws s3 cp "s3://$BUCKET/bundles/secrets/$bundle" "$archive" --region "$REGION" --only-show-errors
  if [[ "$bundle" == *.gpg ]]; then
    gpg --batch --yes --passphrase-file "$PASS_FILE" -d "$archive" | tar -xz -C "$STAGE" || rc=$?
  else
    tar -xzf "$archive" -C "$STAGE" || rc=$?
  fi
  rm -f "$archive"
  (( rc == 0 )) || return "$rc"
  (cd "$STAGE/secrets/env" && find . -type f) | while read -r f; do
    install -D -o "$SERVICE_USER" -g "$SERVICE_USER" -m 600 "$STAGE/secrets/env/$f" "$APPS/${f#./}"
    log "  restored ${f#./}"
  done
  svc_home="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
  install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 700 "$svc_home/.cloudflared"
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 600 "$STAGE"/secrets/tunnel/*.json "$svc_home/.cloudflared/"
}

# Sourced (the tests do): define the functions above and stop here.
[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0

PASS_FILE=""; DOWN=0; DRY=0
while (( $# )); do
  case "$1" in
    --pass-file) PASS_FILE="${2:-}"; shift 2 ;;
    --primary-is-down) DOWN=1; shift ;;
    --dry-run) DRY=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ "$(id -u)" == 0 ]] || { echo "run as root" >&2; exit 2; }
if (( ! DRY )); then
  (( DOWN )) || { echo "refusing: pass --primary-is-down once you have confirmed the primary is really down" >&2; exit 2; }
fi
t0=$SECONDS
umask 077

choose_secrets_bundle || exit $?

log "1/5 pulling the newest bundles from s3://$BUCKET/bundles/"
newest() {
  aws s3 ls "s3://$BUCKET/bundles/$1/" --region "$REGION" | awk '{print $4}' | grep -v '^$' | sort | tail -1
}
declare -A DIR
mkdir -p "$STAGE"
for fam in "${FAMILIES[@]}"; do
  obj="$(newest "$fam")"
  [[ -n "$obj" ]] || { log "  no bundle for $fam"; exit 1; }
  pull_family "$fam" "$obj"
  DIR[$fam]="$SNAPSHOT"
  log "  $fam <- $obj"
done

log "2/5 secrets"
restore_secrets "$SECRETS_BUNDLE"

log "3/5 data"
for fam in "${FAMILIES[@]}"; do
  rsync -a --delete "${DIR[$fam]}/data/" "$APPS/$fam/data/"
  log "  $fam data refreshed ($(find "$APPS/$fam/data" -type f | wc -l) files)"
done
chown -R "$SERVICE_USER:$SERVICE_USER" "$APPS"

log "4/5 holding scheduled jobs that are already due"
for store in "${JOB_STORES[@]}"; do
  DRY=$DRY python3 - "$store" <<'PY'
import datetime as dt, json, os, sys
path = sys.argv[1]
doc = json.load(open(path))
jobs = doc['jobs'] if isinstance(doc, dict) else doc
now = dt.datetime.now(dt.timezone.utc)
held = 0
for job in jobs:
    if job.get('status') in ('pending', 'running'):
        at = dt.datetime.fromisoformat(str(job.get('scheduledAt', '')).replace('Z', '+00:00'))
        if at <= now:
            job['status'], job['heldAt'] = 'held-failover', now.isoformat()
            held += 1
    if os.environ.get('DRY') == '1':
        job.pop('apiKey', None)       # a rehearsal host never carries a live key
json.dump(doc, open(path, 'w'), indent=2)
pending = sum(1 for j in jobs if j.get('status') == 'pending')
print(f'  {os.path.basename(path)}: {held} due job(s) held, {pending} still pending')
PY
done

if (( DRY )); then
  log "dry run done in $(( SECONDS - t0 ))s: nothing started, rehearsal block kept"
  exit 0
fi

log "5/5 starting"
sed -i '/^# BEGIN REHEARSAL-BLOCK/,/^# END REHEARSAL-BLOCK/d' /etc/hosts
systemctl daemon-reload
systemctl enable --now "${SERVICES[@]}" cloudflared
sleep 8
for url in "${HEALTH_URLS[@]}"; do
  printf '  %-40s %s\n' "$url" "$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$url")"
done
for unit in "${SERVICES[@]}" cloudflared; do
  printf '  %-20s %s\n' "$unit" "$(systemctl is-active "$unit")"
done
log "takeover finished in $(( SECONDS - t0 ))s. Review the held-failover jobs before releasing any."
