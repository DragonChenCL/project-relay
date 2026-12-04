#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d "${TMPDIR:-/tmp}/relay-test.XXXXXXXX")
py=${RELAY_PYTHON:-python3}
port=${RELAY_TEST_PORT:-18457}
base="http://127.0.0.1:$port"
pid=
finish(){ if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi; if [[ "$work" == "${TMPDIR:-/tmp}"/relay-test.* && -d "$work" ]]; then rm -rf -- "$work"; fi; }
trap finish EXIT
"$py" tests/deploy.py
"$py" tests/schema.py
"$py" tests/authorization.py
"$py" tests/entries.py
"$py" tests/access.py
"$py" tests/tasks.py
"$py" tests/claims.py
"$py" tests/agent_admin.py
"$py" tests/mcp_features.py
"$py" -c 'import socket,sys; s=socket.socket(); s.bind(("127.0.0.1",int(sys.argv[1])))' "$port"
umask 077
"$py" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$work/admin-key"
export RELAY_DB="$work/relay.db" RELAY_HOST="127.0.0.1:$port" RELAY_ORIGIN="$base" RELAY_ADMIN_FILE="$work/admin-key"
"$py" -m uvicorn relay:app --host 127.0.0.1 --port "$port" --no-access-log > "$work/service.log" 2>&1 &
pid=$!
for i in $(seq 1 30); do curl -qfsS "$base/healthz" >/dev/null 2>&1 && break; sleep 0.2; done
if ! RELAY_TEST_URL="$base" RELAY_TEST_ADMIN="$work/admin-key" "$py" tests/check.py; then
    "${py}" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text()[-4000:])' "$work/service.log"
    exit 1
fi
RELAY_TEST_URL="$base" RELAY_TEST_ADMIN="$work/admin-key" "$py" tests/trash.py
RELAY_TEST_URL="$base" RELAY_TEST_ADMIN="$work/admin-key" "$py" tests/agents.py
if [ "${RELAY_CDP_TEST:-0}" = 1 ]; then
    RELAY_TEST_URL="$base" RELAY_TEST_ADMIN="$work/admin-key" node tests/browser-cdp.mjs
fi
if [ "${RELAY_BROWSER_TEST:-0}" = 1 ]; then
    RELAY_TEST_URL="$base" RELAY_TEST_ADMIN="$work/admin-key" xvfb-run -a -s '-screen 0 1440x1100x24 -nolisten tcp' "$py" tests/browser.py
fi
