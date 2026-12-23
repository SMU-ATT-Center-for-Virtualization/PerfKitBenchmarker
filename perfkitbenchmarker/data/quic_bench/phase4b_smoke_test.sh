#!/usr/bin/env bash
# Local loopback smoke test for QUICHE v1/v2 version selection.
#
# Usage:
#   phase4b_smoke_test.sh [path-to-quic_bench] [port]
set -euo pipefail

BIN="${1:-/tmp/quiche_bench/quic_bench}"
PORT="${2:-4510}"
TMPDIR="$(mktemp -d /tmp/quic-phase4b-smoke.XXXXXX)"
trap 'rm -rf "${TMPDIR}"' EXIT

openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout "${TMPDIR}/key.pem" -out "${TMPDIR}/cert.pem" \
  -subj "/CN=quic-bench.test" \
  -addext "subjectAltName=DNS:quic-bench.test" >/dev/null 2>&1

for version in v1 v2; do
  PORT=$((PORT + 1))
  "${BIN}" --host=127.0.0.1 --port="${PORT}" \
    --cert_file="${TMPDIR}/cert.pem" --key_file="${TMPDIR}/key.pem" \
    --quic_version="${version}" --workload=bulk --connections=1 --streams=1 \
    --timeout_seconds=30 --ready_file="${TMPDIR}/${version}.ready" \
    --output="${TMPDIR}/${version}_server.json" \
    server >"${TMPDIR}/${version}_server.log" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 150); do
    [[ -f "${TMPDIR}/${version}.ready" ]] && break
    if ! kill -0 "${SERVER_PID}" 2>/dev/null; then
      cat "${TMPDIR}/${version}_server.log" >&2
      exit 1
    fi
    sleep 0.1
  done
  "${BIN}" --host=127.0.0.1 --port="${PORT}" \
    --server_name=quic-bench.test --quic_version="${version}" \
    --workload=bulk --connections=1 --streams=1 --duration_seconds=1 \
    --timeout_seconds=30 --output="${TMPDIR}/${version}_client.json" \
    client >"${TMPDIR}/${version}_client.log" 2>&1
  wait "${SERVER_PID}"
done

PORT=$((PORT + 1))
"${BIN}" --host=127.0.0.1 --port="${PORT}" \
  --cert_file="${TMPDIR}/cert.pem" --key_file="${TMPDIR}/key.pem" \
  --quic_version=v2 --workload=handshake --handshake_mode=0rtt \
  --handshake_iterations=2 --handshake_payload_bytes=32 \
  --timeout_seconds=30 --ready_file="${TMPDIR}/hs.ready" \
  --output="${TMPDIR}/hs_server.json" \
  server >"${TMPDIR}/hs_server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 150); do
  [[ -f "${TMPDIR}/hs.ready" ]] && break
  if ! kill -0 "${SERVER_PID}" 2>/dev/null; then
    cat "${TMPDIR}/hs_server.log" >&2
    exit 1
  fi
  sleep 0.1
done
"${BIN}" --host=127.0.0.1 --port="${PORT}" \
  --server_name=quic-bench.test --quic_version=v2 --workload=handshake \
  --handshake_mode=0rtt --handshake_iterations=2 \
  --handshake_payload_bytes=32 --timeout_seconds=30 \
  --output="${TMPDIR}/hs_client.json" client >"${TMPDIR}/hs_client.log" 2>&1
wait "${SERVER_PID}"

python3 - "${TMPDIR}" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
for version, expected in (('v1', 'RFCv1'), ('v2', 'RFCv2')):
  client = json.loads((root / f'{version}_client.json').read_text())
  server = json.loads((root / f'{version}_server.json').read_text())
  assert client['status'] == 'ok' and server['status'] == 'ok', (
      version,
      client,
      server,
  )
  assert client['quic_version'] == expected, (version, client['quic_version'])
  assert server['quic_version'] == expected, (version, server['quic_version'])
  assert client['bytes_sent'] == server['bytes_received']
  assert client['bytes_sent'] > 0
client = json.loads((root / 'hs_client.json').read_text())
server = json.loads((root / 'hs_server.json').read_text())
assert client['status'] == 'ok' and server['status'] == 'ok', (client, server)
assert client['quic_version'] == 'RFCv2', client
assert client['early_data_attempted'] == 2, client
assert client['early_data_accepted'] == 2, client
print('PHASE 4B VERSION SMOKE TEST PASSED')
PY
