#!/usr/bin/env bash
# Local loopback smoke test for RR, pacing, socket buffers, and handshakes.
#
# Usage:
#   phase4a_smoke_test.sh [path-to-quic_bench]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${1:-/tmp/quiche_bench/quic_bench}"
TMPDIR="$(mktemp -d /tmp/quic-phase4a-smoke.XXXXXX)"
PORT=4490
trap 'rm -rf "${TMPDIR}"' EXIT

openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout "${TMPDIR}/key.pem" -out "${TMPDIR}/cert.pem" \
  -subj "/CN=quic-bench.test" \
  -addext "subjectAltName=DNS:quic-bench.test" >/dev/null 2>&1

run_case() {
  local name="$1"
  local server_args="$2"
  local client_args="$3"
  PORT=$((PORT + 1))
  "${BIN}" --host=127.0.0.1 --port="${PORT}" \
    --cert_file="${TMPDIR}/cert.pem" --key_file="${TMPDIR}/key.pem" \
    ${server_args} --timeout_seconds=30 \
    --ready_file="${TMPDIR}/${name}.ready" \
    --output="${TMPDIR}/${name}_server.json" \
    server >"${TMPDIR}/${name}_server.log" 2>&1 &
  local server_pid=$!
  for _ in $(seq 1 150); do
    [[ -f "${TMPDIR}/${name}.ready" ]] && break
    if ! kill -0 "${server_pid}" 2>/dev/null; then
      cat "${TMPDIR}/${name}_server.log" >&2
      echo "Server exited before becoming ready for ${name}" >&2
      exit 1
    fi
    sleep 0.1
  done
  "${BIN}" --host=127.0.0.1 --port="${PORT}" \
    --server_name=quic-bench.test ${client_args} --timeout_seconds=30 \
    --output="${TMPDIR}/${name}_client.json" client \
    >"${TMPDIR}/${name}_client.log" 2>&1
  wait "${server_pid}"
}

run_case rr \
  "--workload=rr --connections=2 --streams=2 --request_bytes=128" \
  "--workload=rr --connections=2 --streams=2 --request_bytes=128 --duration_seconds=1"
run_case pace \
  "--workload=bulk --connections=1 --streams=1 --socket_buffer_bytes=262144" \
  "--workload=bulk --connections=1 --streams=1 --socket_buffer_bytes=262144 --duration_seconds=1 --rate_mbps=200 --chunk_bytes=65536"
for mode in cold resumed 0rtt; do
  run_case "hs_${mode}" \
    "--workload=handshake --handshake_mode=${mode} --handshake_iterations=4 --handshake_payload_bytes=32" \
    "--workload=handshake --handshake_mode=${mode} --handshake_iterations=4 --handshake_payload_bytes=32"
done

python3 - "${TMPDIR}" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])


def load(name, role):
  return json.loads((root / f'{name}_{role}.json').read_text())


client, server = load('rr', 'client'), load('rr', 'server')
assert client['status'] == 'ok' and server['status'] == 'ok', (client, server)
assert client['bytes_sent'] == server['bytes_received']
assert client['bytes_received'] == server['bytes_sent']
assert client['requests_completed'] > 0 and server['finished_streams'] == 4

client, server = load('pace', 'client'), load('pace', 'server')
assert client['status'] == 'ok' and server['status'] == 'ok', (client, server)
assert client['socket_buffer_requested_bytes'] == 262144
assert client['socket_buffer_effective_receive_bytes'] > 0
assert 180 <= client['throughput_mbps'] <= 220, client['throughput_mbps']

for mode in ('cold', 'resumed', '0rtt'):
  client, server = load(f'hs_{mode}', 'client'), load(f'hs_{mode}', 'server')
  assert client['status'] == 'ok' and server['status'] == 'ok', (
      mode,
      client,
      server,
  )
  assert client['handshake_count'] == 4
  assert server['finished_streams'] == 4 + (0 if mode == 'cold' else 1)
  assert client['bytes_sent'] == server['bytes_received']
  if mode == 'resumed':
    assert client['resumption_count'] == 4, client
  if mode == '0rtt':
    assert client['early_data_attempted'] == 4, client
    assert client['early_data_accepted'] == 4, client
print('PHASE 3.5/4A SMOKE TESTS PASSED')
PY
