#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

die() { echo "production backup error: $*" >&2; exit 1; }

# The last statement is stored in the snapshot, never run against the live DB.
# A truncated stream cannot commit a partial restore.
write_scheduled_database() {
  local db_container=$1 destination=$2
  {
    cat <<'SQL'
\set ON_ERROR_STOP on
BEGIN;
DO $$
BEGIN
  IF current_database() !~ '^pkuba_restore_[a-zA-Z0-9_]+$'
     OR EXISTS (SELECT FROM pg_class WHERE relnamespace = 'public'::regnamespace) THEN
    RAISE EXCEPTION 'An empty, isolated pkuba_restore_* database is required';
  END IF;
END $$;
SQL
    docker exec "$db_container" sh -ec \
      'pg_dump -Fp --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"' || exit 1
    cat <<'SQL'

WITH expired AS (
  UPDATE public.core_archivejob
     SET status='EXPIRED', artifact_key='', expires_at=NULL, discarded_at=now(),
         updated_at=now(), version=version+1
   WHERE status='READY'
   RETURNING id, filename, byte_size, file_sha256
)
INSERT INTO public.core_adminauditlog
  (id, created_at, updated_at, actor_id, action, object_type, object_id, before, after, metadata)
SELECT gen_random_uuid(), now(), now(), NULL, 'ARCHIVE_JOB_EXPIRED', 'ArchiveJob', id,
       jsonb_build_object('filename', filename, 'byte_size', byte_size, 'sha256', file_sha256),
       '{"artifact_retained":false}', '{"reason":"SCHEDULED_BACKUP_RESTORE"}'
  FROM expired;
COMMIT;
SQL
  } | gzip -1 >"$destination" || return 1
  gzip -t "$destination"
}

write_scheduled_snapshot() {
  write_scheduled_database "$db_container" "$backup_dir/database.sql.gz"
  docker run --rm --entrypoint sh \
    -v "$media_volume:/source:ro" -v "$backup_dir:/backup" "$postgres_image" \
    -ec 'set -o pipefail
         tar -C /source -czf /backup/private-media.tar.gz .
         cd /source
         find . -type f -exec sha256sum "{}" "+" | sort -k2 > /backup/private-media.files.sha256'
  tar -tzf "$backup_dir/private-media.tar.gz" >/dev/null

  cat >"$backup_dir/MANIFEST.env" <<EOF
MANIFEST_VERSION=3
ARCHIVE_STAGING=EXCLUDED
RESTORE_READY_JOBS=EXPIRED
BACKUP_KIND=$backup_kind
CREATED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
DATA_PROJECT=$data_project
POSTGRES_IMAGE=$postgres_image
MEDIA_VOLUME=$media_volume
ARCHIVE_VOLUME=$archive_volume
EOF
  (
    cd "$backup_dir"
    payload=(database.sql.gz private-media.tar.gz private-media.files.sha256 MANIFEST.env)
    sha256sum "${payload[@]}" >SHA256SUMS.tmp
    sha256sum --check SHA256SUMS.tmp >/dev/null
    sync -f "${payload[@]}" SHA256SUMS.tmp
    mv -f SHA256SUMS.tmp SHA256SUMS
    sync -f SHA256SUMS
    printf 'MANIFEST_SHA256=%s\nCOMMITTED_AT=%s\n' \
      "$(sha256sum SHA256SUMS | cut -d' ' -f1)" \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >SUCCESS.tmp
    sync -f SUCCESS.tmp
    mv -f SUCCESS.tmp SUCCESS
    sync -f SUCCESS
  )
  sync -f "$backup_dir"
  sync -f "$kind_root"
}

# Only a new, verified point of this kind can authorize its own rotation.
# Old format 1 includes the staging volume. Format 2 belongs to releases.
rotate_scheduled_backups() {
  local current=$1 backup_kind=$2 keep_count=2
  [[ $backup_kind == weekly ]] && keep_count=1
  ionice -c 3 nice -n 19 python3 - "$current" "$backup_kind" "$keep_count" <<'PY'
import hashlib
import re
import sys
from pathlib import Path

current = Path(sys.argv[1])
kind, keep = sys.argv[2], int(sys.argv[3])
root = current.parent
stamp = re.compile(r"[0-9]{8}T[0-9]{6}Z")
common = {"MANIFEST.env", "private-media.tar.gz", "private-media.files.sha256"}
formats = {
    "1": common | {"database.dump", "archive-staging.tar.gz", "archive-staging.files.sha256"},
    "3": common | {"database.sql.gz"},
}


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def verify(path):
    if path.is_symlink() or not path.is_dir() or not stamp.fullmatch(path.name):
        raise SystemExit("unsafe scheduled backup directory")
    entries = list(path.iterdir())
    if any(p.is_symlink() or not p.is_file() for p in entries):
        raise SystemExit("unexpected scheduled backup entry")
    success = (path / "SUCCESS").read_text().splitlines()
    if (len(success) != 2 or success[0] != "MANIFEST_SHA256=" + digest(path / "SHA256SUMS")
            or not re.fullmatch(r"COMMITTED_AT=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", success[1])):
        raise SystemExit("invalid backup commit marker")
    metadata = dict(line.split("=", 1) for line in (path / "MANIFEST.env").read_text().splitlines())
    version = metadata["MANIFEST_VERSION"]
    if metadata["BACKUP_KIND"] != kind or (path == current and version != "3"):
        raise SystemExit("unexpected backup kind or version")
    if version == "3" and (metadata.get("ARCHIVE_STAGING") != "EXCLUDED"
                           or metadata.get("RESTORE_READY_JOBS") != "EXPIRED"):
        raise SystemExit("unexpected staging recovery contract")
    payload = formats[version]
    if {p.name for p in entries} != payload | {"SHA256SUMS", "SUCCESS"}:
        raise SystemExit("unexpected scheduled backup contents")
    expected = {digest(path / name) + "  " + name for name in payload}
    if sorted((path / "SHA256SUMS").read_text().splitlines()) != sorted(expected):
        raise SystemExit("invalid scheduled backup checksums")
    return entries


if kind not in {"daily", "weekly"} or root.name != kind or root.resolve() != root.absolute():
    raise SystemExit("unsafe scheduled backup root")
verify(current)
older = sorted((p for p in root.iterdir() if p != current and stamp.fullmatch(p.name)
                and not p.is_symlink() and (p / "SUCCESS").is_file()), reverse=True)
if older and older[0].name >= current.name:
    raise SystemExit("new backup is not the latest")
# Check every retained point before pruning. Never recurse into unknown content.
checked = [(path, verify(path)) for path in older]
for path, entries in checked[keep - 1:]:
    marker = path / "SUCCESS"
    marker.unlink()
    for entry in entries:
        if entry != marker:
            entry.unlink()
    path.rmdir()
PY
}

# Allow the isolated PostgreSQL regression to exercise the exact dump and retention functions.
if [[ ${BASH_SOURCE[0]} != "$0" ]]; then return 0; fi

[[ ${EUID:-$(id -u)} -eq 0 ]] || die "this command must run as root"
[[ $# -le 1 ]] || die "usage: backup-current-server.sh [daily|weekly]"
backup_kind=${1:-daily}
[[ $backup_kind == daily || $backup_kind == weekly ]] \
  || die "backup kind must be daily or weekly"

config_file=${PKUBA_DEPLOY_CONFIG:-/etc/pkuba-deploy.conf}
if [[ -r $config_file ]]; then
  # Root-owned paths and immutable image references only; never credentials.
  # shellcheck disable=SC1090
  source "$config_file"
fi

deploy_root=${PKUBA_DEPLOY_ROOT:-/opt/pkuba/production/deploy}
state_dir=${PKUBA_DEPLOY_STATE_DIR:-$deploy_root/state}
backup_root=${PKUBA_SCHEDULED_BACKUP_ROOT:-/opt/pkuba/production/backups}
data_project=${PKUBA_DATA_PROJECT:-pkuba-data}
postgres_image=${PKUBA_POSTGRES_IMAGE:-ghcr.io/jiumao2/pkuba-postgres@sha256:18cfe3ef5e6815560c98237d6216d1e5119702fb0f3894c8785dd58b8bbe5d73}
media_volume=${PKUBA_MEDIA_VOLUME:-pkuba-prod-media}
archive_volume=${PKUBA_ARCHIVE_VOLUME:-pkuba-prod-archives}
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

for command_name in cut docker gzip head ionice mkdir mv nice python3 rm sha256sum sync tar; do
  command -v "$command_name" >/dev/null 2>&1 || die "missing command: $command_name"
done
docker compose version >/dev/null 2>&1 || die "Docker Compose is unavailable"
[[ $postgres_image == ghcr.io/jiumao2/pkuba-postgres@sha256:18cfe3ef5e6815560c98237d6216d1e5119702fb0f3894c8785dd58b8bbe5d73 ]] \
  || die "PostgreSQL must use the approved mirrored digest"
[[ -d $state_dir ]] || die "missing deployment state directory"
[[ $media_volume != "$archive_volume" ]] || die "media and staging volumes must be distinct"

lock_helper=${PKUBA_DEPLOY_LOCK_HELPER:-/usr/local/libexec/pkuba/acquire-deploy-lock.py}
[[ -f $lock_helper ]] || lock_helper=$script_dir/acquire-deploy-lock.py
if [[ ${PKUBA_DEPLOY_LOCK_HELD:-0} != 1 ]]; then
  exec env PKUBA_DEPLOY_LOCK_HELD=1 \
    python3 "$lock_helper" --state-dir "$state_dir" --timeout 1800 -- \
    bash "$0" "$backup_kind"
fi

kind_root=$backup_root/$backup_kind
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
backup_dir=$kind_root/$timestamp
mkdir -p "$kind_root"
[[ ! -e $backup_dir ]] || die "backup directory already exists"
mkdir "$backup_dir"

maintenance_file=$state_dir/maintenance.enabled
maintenance_was_present=0
[[ -e $maintenance_file ]] && maintenance_was_present=1
writer_fence=${PKUBA_WRITER_FENCE_COMMAND:-/usr/local/libexec/pkuba/fence-deploy-writers.sh}
[[ -f $writer_fence ]] || writer_fence=$script_dir/fence-deploy-writers.sh
application_start=${PKUBA_APPLICATION_START_COMMAND:-/usr/local/sbin/pkuba-start-current-application}
[[ -f $application_start ]] || application_start=$script_dir/start-current-application.sh

backup_complete=0
on_exit() {
  local status=$?
  trap - EXIT
  if [[ $status -ne 0 || $backup_complete != 1 ]]; then
    touch "$maintenance_file" 2>/dev/null || true
    sync -f "$state_dir" 2>/dev/null || true
    bash "$writer_fence" >/dev/null 2>&1 || true
    echo "Backup failed; maintenance remains enabled and both slots remain fenced." >&2
  fi
  exit "$status"
}
trap on_exit EXIT

touch "$maintenance_file"
sync -f "$state_dir"
bash "$writer_fence" || die "could not fence all application writers"

db_container=$(docker ps -q \
  --filter "label=com.docker.compose.project=$data_project" \
  --filter "label=com.docker.compose.service=db" | head -n 1)
[[ -n $db_container ]] || die "could not find the production PostgreSQL container"
[[ $(docker inspect --format '{{.State.Running}}' "$db_container") == true ]] \
  || die "production PostgreSQL is not running"
docker volume inspect "$media_volume" >/dev/null
docker volume inspect "$archive_volume" >/dev/null

write_scheduled_snapshot

if [[ $maintenance_was_present == 0 ]]; then
  PKUBA_DEPLOY_LOCK_HELD=1 PKUBA_START_UNDER_MAINTENANCE=1 \
    bash "$application_start" \
    || die "backup completed but the authoritative application did not restart"
  rm -f "$maintenance_file"
  sync -f "$state_dir"
fi
backup_complete=1
trap - EXIT

# A rotation failure must not take a healthy application back into maintenance.
if [[ $maintenance_was_present == 0 ]]; then
  rotate_scheduled_backups "$backup_dir" "$backup_kind"
  sync -f "$kind_root"
fi
echo "Production $backup_kind backup completed: $backup_dir"
