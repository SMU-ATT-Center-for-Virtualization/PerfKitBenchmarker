#!/usr/bin/env bash
# Runs a local loopback smoke test of the raw-QUIC quic_bench binary.
#
# Usage:
#   smoke_test.sh [path-to-quic_bench] [port]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${1:-/tmp/quiche_bench/quic_bench}"
PORT="${2:-4433}"
CONNECTIONS="${CONNECTIONS:-1}"
STREAMS="${STREAMS:-1}"
DURATION="${DURATION:-2}"
TMPDIR="$(mktemp -d /tmp/quic-bench-smoke.XXXXXX)"
trap 'rm -rf "${TMPDIR}"' EXIT

openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout "${TMPDIR}/key.pem" -out "${TMPDIR}/cert.pem" \
  -subj "/CN=quic-bench.test" \
  -addext "subjectAltName=DNS:quic-bench.test" >/dev/null 2>&1

"${BIN}" \
  --host=127.0.0.1 --port="${PORT}" \
  --cert_file="${TMPDIR}/cert.pem" --key_file="${TMPDIR}/key.pem" \
  --connections="${CONNECTIONS}" --streams="${STREAMS}" \
  --timeout_seconds=30 \
  --ready_file="${TMPDIR}/ready" --output="${TMPDIR}/server.json" \
  server >"${TMPDIR}/server.log" 2>&1 &
SERVER_PID=$!
trap 'kill "${SERVER_PID}" 2>/dev/null || true; rm -rf "${TMPDIR}"' EXIT

for _ in $(seq 1 200); do
  [[ -f "${TMPDIR}/ready" ]] && break
  if ! kill -0 "${SERVER_PID}" 2>/dev/null; then
    cat "${TMPDIR}/server.log" >&2
    echo "Server exited before becoming ready" >&2
    exit 1
  fi
  sleep 0.1
done
if [[ ! -f "${TMPDIR}/ready" ]]; then
  cat "${TMPDIR}/server.log" >&2
  echo "Timed out waiting for server readiness" >&2
  exit 1
fi

"${BIN}" \
  --host=127.0.0.1 --port="${PORT}" \
  --server_name=quic-bench.test --connections="${CONNECTIONS}" \
  --streams="${STREAMS}" --duration_seconds="${DURATION}" \
  --timeout_seconds=30 \
  --output="${TMPDIR}/client.json" \
  client >"${TMPDIR}/client.log" 2>&1

wait "${SERVER_PID}"

python3 - "${TMPDIR}/client.json" "${TMPDIR}/server.json" <<'PY'
import json
import sys

client_path, server_path = sys.argv[1:]
with open(client_path) as f:
    client = json.load(f)
with open(server_path) as f:
    server = json.load(f)

assert client["status"] == "ok", client
assert server["status"] == "ok", server
assert client["bytes_sent"] > 0, client
assert server["bytes_received"] == client["bytes_sent"], (client, server)
assert client["throughput_mbps"] > 0, client
assert server["throughput_mbps"] > 0, server
assert client["cpu"]["transfer_total_seconds"] >= 0, client
assert server["cpu"]["transfer_total_seconds"] >= 0, server
assert client["quic"]["bytes_sent"] > 0, client
assert server["quic"]["stream_bytes_received"] > 0, server
assert client["connections"] == server["connections"], (client, server)
assert client["workload"] == "bulk", client
assert client["socket_buffer_requested_bytes"] > 0, client
assert client["socket_buffer_effective_receive_bytes"] > 0, client
assert client["streams_acked"] == client["total_streams"], client
assert server["finished_streams"] == server["total_streams"], server
print("client:", json.dumps(client, indent=2, sort_keys=True))
print("server:", json.dumps(server, indent=2, sort_keys=True))
print("SMOKE TEST PASSED")
PY
