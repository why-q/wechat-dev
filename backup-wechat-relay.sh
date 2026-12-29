#!/bin/bash
# Offline backup for this host's wechat-relay.service layout.
set -euo pipefail
umask 077
cd /
service=wechat-relay.service
state=var/lib/private/wechat-relay
baseline=root/Work/wechat_dev_test/rag-poc/index_v2
backups=/var/backups/wechat-relay
keys=/etc/wechat-relay-backup-keys

fail() { echo "Backup failed: $*" >&2; exit 1; }
(( EUID == 0 )) || fail 'run with sudo'
for cmd in age age-keygen zstd tar python3 curl flock systemctl; do
    command -v "$cmd" >/dev/null || fail "missing $cmd"
done
exec 9>/run/wechat-relay-backup.lock
flock -n 9 || fail 'backup already running'
systemctl is-active --quiet "$service" || fail 'relay is not active'
[[ $(stat -f -c %T /dev/shm) == tmpfs ]] || fail 'temporary storage must be tmpfs'
for path in "$state"/{library-support.db,.relay-events.jsonl.sqlite3,relay-events.jsonl,models.json,index_v2/docstore.json} \
            "$baseline/docstore.json" etc/wechat-relay.env etc/systemd/system/"$service" etc/nginx/conf.d/wechat_dev_test.conf; do
    [[ -s $path ]] || fail "missing or empty: /$path"
done
[[ -z $(find "$state" "$baseline" -type l -print -quit) ]] || fail 'resolve linked storage before backup'
needed=$(du -sB1 --apparent-size "$state" "$baseline" | awk '{s+=$1} END {printf "%.0f", s*2}')
available=$(df -B1 --output=avail /dev/shm | tail -1)
(( available > needed )) || fail 'not enough temporary space to copy and restore'
# Refuse a partial backup if runtime assets have moved outside the state directory.
python3 - "$(systemctl show -p MainPID --value "$service")" <<'PY'
from pathlib import Path
import sys
for item in Path(f'/proc/{sys.argv[1]}/environ').read_bytes().decode().split('\0'):
    name, _, value = item.partition('=')
    if name in ('SUPPORT_CORPUS_DIR', 'SUPPORT_SEED_ASSETS_DIR', 'SUPPORT_INDEX_DIR'):
        continue  # Read-only mounts; the baseline index is copied separately.
    if name.startswith(('SUPPORT_', 'RELAY_', 'RAG_')) and name.endswith(('_DIR', '_PATH')) and value:
        if not Path(value).resolve().is_relative_to('/var/lib/private/wechat-relay'):
            sys.exit(f'Backup failed: external storage in {name}')
PY
install -d -m 700 "$backups" "$keys"
work=$(mktemp -d /dev/shm/wechat-backup.XXXXXXXX)
restart=0
cleanup() {
    if (( restart )); then systemctl start "$service" || echo 'URGENT: relay restart failed' >&2; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
id=$(date -u +%Y%m%dT%H%M%SZ)
key=$keys/$id.agekey
out=$backups/$id
mkdir "$work/capture" "$work/restore"
age-keygen -o "$key" 2>/dev/null || fail 'cannot create a new backup key'
age-keygen -y "$key" > "$work/recipient"
cp -Lp --parents etc/wechat-relay.env etc/systemd/system/"$service" etc/nginx/conf.d/wechat_dev_test.conf "$work/capture"
cp -a --parents "$baseline" "$work/capture"

# Keep the outage to the state copy. Always restart, including on copy failure.
restart=1
systemctl stop "$service"
[[ $(systemctl show -p Result --value "$service") == success ]] || fail 'unclean stop'
cp -a --parents "$state" "$work/capture"
systemctl start "$service"
restart=0
curl -fsS --retry 10 --retry-connrefused --retry-delay 1 --max-time 4 http://127.0.0.1:8090/healthz -o /dev/null

mkdir "$out"
cd "$out"
file=production.tar.zst.age
tar --numeric-owner --acls --xattrs -C "$work/capture" -cf - . | zstd -q -T2 -c | age -R "$work/recipient" -o "$file.partial"
age -d -i "$key" "$file.partial" | zstd -qd -c | tar --numeric-owner --acls --xattrs -C "$work/restore" -xpf -
diff -qr --no-dereference "$work/capture" "$work/restore" >/dev/null || fail 'restored files differ'
python3 - "$work/restore/$state" <<'PY'
from pathlib import Path
import json, sqlite3, sys
state = Path(sys.argv[1])
for name in ('models.json', 'index_v2/docstore.json', '.seed-state.json'):
    json.loads((state / name).read_bytes())
with (state / 'relay-events.jsonl').open('rb') as log:
    for line in log:
        if line.strip():
            json.loads(line)
for name in ('library-support.db', '.relay-events.jsonl.sqlite3'):
    db = state / name
    with sqlite3.connect(db.as_uri() + '?mode=ro', uri=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            sys.exit(f'Backup failed: empty database {name}')
        if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or conn.execute('PRAGMA foreign_key_check').fetchone():
            sys.exit(f'Backup failed: {name} did not pass SQLite checks')
PY
mv "$file.partial" "$file"
sha256sum "$file" > SHA256SUMS
printf 'Verified backup: %s/%s\nKeep the key separately: %s\n' "$out" "$file" "$key"
