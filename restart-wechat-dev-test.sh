#!/usr/bin/env bash
set -Eeuo pipefail

SERVICE=wechat-dev-test.service

fail() {
    printf 'restart failed: %s\n' "$1" >&2
    exit 1
}

verify_loaded_environment() {
    local python=$1
    shift
    "$python" -c '
import hashlib
import hmac
import sys
from dotenv import dotenv_values

root_env, rag_env, process_env = sys.argv[1:]
expected = {}
for path in (root_env, rag_env):
    expected.update({key: value for key, value in dotenv_values(path).items() if value is not None})
try:
    with open(process_env, "rb") as env_file:
        raw = env_file.read()
except OSError:
    print("restart failed: cannot read service environment", file=sys.stderr)
    raise SystemExit(1)
actual = {key.decode(): value for key, value in (item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)}
keys = sorted(expected)
if any(key not in actual for key in keys):
    print("restart failed: a configured EnvironmentFile variable is absent from the service", file=sys.stderr)
    raise SystemExit(1)
def fingerprint(values):
    payload = b"\0".join(key.encode() + b"=" + values[key] for key in keys)
    return hashlib.sha256(payload).digest()
expected_bytes = {key: value.encode() for key, value in expected.items()}
if not hmac.compare_digest(fingerprint(expected_bytes), fingerprint(actual)):
    print("restart failed: loaded service environment does not match both .env files", file=sys.stderr)
    raise SystemExit(1)
print("environment_fingerprint=match")
' "$@"
}

restart_service() {
    local repo_root=$1 proc_root=$2
    local root_env="$repo_root/.env" rag_env="$repo_root/rag-poc/.env"
    local python="$repo_root/rag-poc/.venv/bin/python"

    for command in systemctl journalctl curl; do
        command -v "$command" >/dev/null 2>&1 || fail "required command not found: $command"
    done
    [[ -x "$python" ]] || fail "required Python interpreter is missing: $python"

    for path in "$repo_root/wechat-dev-test.service" "$root_env" "$rag_env"; do
        [[ -r "$path" ]] || fail "required service/config file is not readable: $path"
    done

    printf 'Reloading systemd unit definitions...\n'
    systemctl daemon-reload

    need_reload="$(systemctl show "$SERVICE" --property=NeedDaemonReload --value)"
    [[ "$need_reload" == no ]] || fail "systemd still reports NeedDaemonReload=$need_reload"

    environment_files="$(systemctl show "$SERVICE" --property=EnvironmentFiles --value)"
    [[ "$environment_files" == *"$root_env"* ]] || fail 'loaded unit does not include the repository root .env'
    [[ "$environment_files" == *"$rag_env"* ]] || fail 'loaded unit does not include rag-poc/.env'

    previous_main_pid="$(systemctl show "$SERVICE" --property=MainPID --value)"
    [[ "$previous_main_pid" =~ ^[0-9]+$ ]] || fail "unexpected MainPID before restart: ${previous_main_pid:-empty}"
    previous_invocation_id="$(systemctl show "$SERVICE" --property=InvocationID --value)"
    printf 'Restarting %s and re-reading EnvironmentFile values...\n' "$SERVICE"
    systemctl restart "$SERVICE"

    deadline=$((SECONDS + 60))
    while (( SECONDS < deadline )); do
        active="$(systemctl is-active "$SERVICE" 2>/dev/null || true)"
        if [[ "$active" == activating ]]; then
            sleep 1
            continue
        fi
        [[ "$active" == active ]] || fail "service state after restart: ${active:-unknown}"

        invocation_id="$(systemctl show "$SERVICE" --property=InvocationID --value)"
        if [[ -z "$invocation_id" || ( -n "$previous_invocation_id" && "$invocation_id" == "$previous_invocation_id" ) ]]; then
            sleep 1
            continue
        fi

        startup_log="$(journalctl "_SYSTEMD_INVOCATION_ID=$invocation_id" --output=cat --no-pager 2>/dev/null || true)"
        [[ "$startup_log" != *'RAG startup failed'* ]] || fail 'RAG responder initialization failed; inspect journalctl'

        if [[ "$startup_log" == *'Application startup complete.'* ]]; then
            case "$startup_log" in
                *'RAG startup initialized'*) rag_status=initialized ;;
                *'RAG startup disabled'*) rag_status=disabled ;;
                *) fail 'missing RAG startup status for this invocation; inspect journalctl' ;;
            esac
            main_pid="$(systemctl show "$SERVICE" --property=MainPID --value)"
            [[ "$main_pid" =~ ^[1-9][0-9]*$ ]] || fail 'service has no running main process'
            if [[ "$previous_main_pid" != 0 ]]; then
                [[ "$main_pid" != "$previous_main_pid" ]] || fail 'service MainPID did not change after restart'
            fi
            verify_loaded_environment "$python" "$root_env" "$rag_env" "$proc_root/$main_pid/environ" || fail 'service environment verification failed'
            health="$(curl --connect-timeout 1 --max-time 3 --fail --silent http://127.0.0.1:8000/healthz 2>/dev/null || true)"
            if [[ "$health" == ok ]]; then
                printf 'restart verified: service=active pid=%s changed=yes environment=match rag=%s healthz=ok\n' "$main_pid" "$rag_status"
                exit 0
            fi
        fi
        sleep 1
    done

    fail 'service did not complete RAG startup and pass /healthz within 60 seconds; inspect journalctl'
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    if (( EUID != 0 )); then
        fail 'run with sudo: sudo ./restart-wechat-dev-test.sh'
    fi
    repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
    restart_service "$repo_root" /proc
fi
