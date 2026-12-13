#!/usr/bin/env bash
# Only invoked with the disposable PostgreSQL fixture from test-slot-forwarded-proto.
set -Eeuo pipefail
script_dir=$(cd "$(dirname "$0")" && pwd)
source "$script_dir/backup-current-server.sh"
db_container=$1
[[ $db_container =~ ^pkuba-slot-proto-db-[0-9]+$ ]]
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
postgres_image=postgres:17-alpine
media_volume=$fixture/media
archive_volume=$fixture/archives
data_project=isolated-test
mkdir "$media_volume" "$archive_volume" "$fixture/restored"
echo original >"$media_volume/image.jpg"
echo export >"$archive_volume/temporary.zip"

query() {
  docker exec "$db_container" psql -X -v ON_ERROR_STOP=1 -U pkuba -At -d "$1" -c "$2"
}

backup_kind=daily
kind_root=$fixture/daily
backup_dir=$kind_root/20261214T201500Z
mkdir -p "$backup_dir"
write_scheduled_snapshot
[[ ! -e $backup_dir/archive-staging.tar.gz && ! -e $backup_dir/archive-staging.files.sha256 ]]
grep -Fxq ARCHIVE_STAGING=EXCLUDED "$backup_dir/MANIFEST.env"
tar -xzf "$backup_dir/private-media.tar.gz" -C "$fixture/restored"
cmp "$media_volume/image.jpg" "$fixture/restored/image.jpg"
(cd "$fixture/restored" && sha256sum --check "$backup_dir/private-media.files.sha256")
[[ ! -e $fixture/restored/temporary.zip && -f $archive_volume/temporary.zip ]]

# A failed pg_dump must not be masked by successful gzip or append a COMMIT.
if (docker() { return 1; }; write_scheduled_database "$db_container" "$fixture/failed.gz"); then
  die "database dump failed but the writer reported success"
fi
if gzip -dc "$fixture/failed.gz" | grep -Fxq 'COMMIT;'; then exit 1; fi

target=pkuba_restore_scheduled
restore() {
  gzip -dc "$backup_dir/database.sql.gz" | docker exec -i "$db_container" \
    psql -X -q -v ON_ERROR_STOP=1 -U pkuba -d "$1"
}
docker exec "$db_container" createdb -U pkuba "$target"
restore "$target"
if restore "$target" 2>/dev/null || restore postgres 2>/dev/null; then
  die "must reject occupied or non-restore databases"
fi
[[ $(query pkuba "SELECT count(*) FROM core_archivejob WHERE status='READY' AND artifact_key<>''") == 1 ]]
[[ $(query "$target" "SELECT count(*) FROM core_archivejob WHERE status='READY'") == 0 ]]
[[ $(query "$target" "SELECT count(*) FROM core_archivejob j JOIN core_adminauditlog a
  ON j.id=a.object_id WHERE j.status='EXPIRED' AND j.artifact_key='' AND j.expires_at IS NULL
  AND j.discarded_at IS NOT NULL AND j.confirmed_saved_at IS NULL AND a.action='ARCHIVE_JOB_EXPIRED'
  AND a.metadata->>'reason'='SCHEDULED_BACKUP_RESTORE' AND a.before->>'sha256'=j.file_sha256") == 1 ]]
[[ $(query "$target" "SELECT count(*) FROM core_archivejob WHERE status='DISCARDED'") == 1 ]]
[[ $(query "$target" 'SELECT count(*) FROM core_adminauditlog') == \
   $(query pkuba 'SELECT count(*)+1 FROM core_adminauditlog') ]]
[[ $(query "$target" 'SELECT count(*) FROM django_migrations') == \
   $(query pkuba 'SELECT count(*) FROM django_migrations') ]]

legacy_point() (
  mkdir -p "$1"
  cd "$1"
  printf 'MANIFEST_VERSION=1\nBACKUP_KIND=%s\n' "$backup_kind" >MANIFEST.env
  touch database.dump private-media.tar.gz private-media.files.sha256 \
    archive-staging.tar.gz archive-staging.files.sha256
  sha256sum MANIFEST.env database.dump private-media.* archive-staging.* >SHA256SUMS
  printf 'MANIFEST_SHA256=%s\nCOMMITTED_AT=2026-12-13T00:00:00Z\n' \
    "$(sha256sum SHA256SUMS | cut -d' ' -f1)" >SUCCESS
)

# Corruption and incomplete markers must never cost a previous good point.
old=$kind_root/20261211T031500Z
last=$kind_root/20261213T031500Z
legacy_point "$old"
legacy_point "$last"
mkdir "$kind_root/20261212T031500Z"
ln -s "$last" "$kind_root/20261210T031500Z"
mv "$backup_dir/SUCCESS" "$fixture/marker"
if rotate_scheduled_backups "$backup_dir" daily 2>/dev/null; then exit 1; fi
mv "$fixture/marker" "$backup_dir/SUCCESS"
cp "$backup_dir/database.sql.gz" "$fixture/saved"
echo damage >>"$backup_dir/database.sql.gz"
if rotate_scheduled_backups "$backup_dir" daily 2>/dev/null; then exit 1; fi
mv "$fixture/saved" "$backup_dir/database.sql.gz"
touch "$old/unrelated"
if rotate_scheduled_backups "$backup_dir" daily 2>/dev/null; then exit 1; fi
[[ -f $old/SUCCESS && -f $last/SUCCESS ]]
rm "$old/unrelated"
rotate_scheduled_backups "$backup_dir" daily
[[ ! -e $old && -f $last/SUCCESS && -f $backup_dir/SUCCESS ]]
[[ -d $kind_root/20261212T031500Z && -L $kind_root/20261210T031500Z ]]

backup_kind=weekly
kind_root=$fixture/weekly
backup_dir=$kind_root/20261219T201500Z
mkdir -p "$backup_dir"
write_scheduled_snapshot
legacy_point "$kind_root/20261213T041500Z"
rotate_scheduled_backups "$backup_dir" weekly
[[ ! -e $kind_root/20261213T041500Z && -f $backup_dir/SUCCESS && -f $last/SUCCESS ]]
echo "Scheduled snapshot, isolated restore, audit and 2+1 retention checks passed."
