#!/usr/bin/env bash
# Local loopback smoke test for multi-worker QUIC bulk transfers and barriers.
#
# Usage:
#   phase5_worker_smoke_test.sh [path-to-quic_bench] [base-port]
set -euo pipefail

BIN="${1:-/tmp/quiche_bench/quic_bench}"
PORT="${2:-4530}"
WORKERS=4
CONNECTIONS_PER_WORKER=(2 2 1 1)
TMPDIR="$(mktemp -d /tmp/quic-phase5-smoke.XXXXXX)"
SERVER_PIDS=()
CLIENT_PIDS=()
cleanup() {
  for pid in "${CLIENT_PIDS[@]:-}"; do
    kill "${pid}" 2>/dev/null || true
  done
  for pid in "${SERVER_PIDS[@]:-}"; do
    kill "${pid}" 2>/dev/null || true
  done
  rm -rf "${TMPDIR}"
}
trap cleanup EXIT

openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout "${TMPDIR}/key.pem" -out "${TMPDIR}/cert.pem" \
  -subj "/CN=quic-bench.test" \
  -addext "subjectAltName=DNS:quic-bench.test" >/dev/null 2>&1

START_FILE="${TMPDIR}/start"
for ((index = 0; index < WORKERS; index++)); do
  port=$((PORT + index))
  connections="${CONNECTIONS_PER_WORKER[$index]}"
  "${BIN}" --host=127.0.0.1 --port="${port}" \
    --cert_file="${TMPDIR}/cert.pem" --key_file="${TMPDIR}/key.pem" \
    --workload=bulk --connections="${connections}" --streams=1 \
    --timeout_seconds=30 \
    --ready_file="${TMPDIR}/server_w${index}.ready" \
    --output="${TMPDIR}/server_w${index}.json" \
    server >"${TMPDIR}/server_w${index}.log" 2>&1 &
  SERVER_PIDS+=("$!")
done

for ((index = 0; index < WORKERS; index++)); do
  for _ in $(seq 1 200); do
    [[ -f "${TMPDIR}/server_w${index}.ready" ]] && break
    if ! kill -0 "${SERVER_PIDS[$index]}" 2>/dev/null; then
      cat "${TMPDIR}/server_w${index}.log" >&2
      exit 1
    fi
    sleep 0.1
  done
  if [[ ! -f "${TMPDIR}/server_w${index}.ready" ]]; then
    cat "${TMPDIR}/server_w${index}.log" >&2
    exit 1
  fi
done

for ((index = 0; index < WORKERS; index++)); do
  port=$((PORT + index))
  connections="${CONNECTIONS_PER_WORKER[$index]}"
  "${BIN}" --host=127.0.0.1 --port="${port}" \
    --server_name=quic-bench.test --workload=bulk \
    --connections="${connections}" --streams=1 --duration_seconds=1 \
    --timeout_seconds=30 \
    --ready_file="${TMPDIR}/client_w${index}.ready" \
    --start_file="${START_FILE}" \
    --output="${TMPDIR}/client_w${index}.json" \
    client >"${TMPDIR}/client_w${index}.log" 2>&1 &
  CLIENT_PIDS+=("$!")
done

for ((index = 0; index < WORKERS; index++)); do
  for _ in $(seq 1 200); do
    [[ -f "${TMPDIR}/client_w${index}.ready" ]] && break
    if ! kill -0 "${CLIENT_PIDS[$index]}" 2>/dev/null; then
      cat "${TMPDIR}/client_w${index}.log" >&2
      exit 1
    fi
    sleep 0.1
  done
  if [[ ! -f "${TMPDIR}/client_w${index}.ready" ]]; then
    cat "${TMPDIR}/client_w${index}.log" >&2
    exit 1
  fi
done

# No client should finish before the shared start barrier is released.
sleep 0.3
for ((index = 0; index < WORKERS; index++)); do
  if [[ -f "${TMPDIR}/client_w${index}.json" ]]; then
    echo "Worker ${index} finished before start file" >&2
    exit 1
  fi
done

touch "${START_FILE}"
for pid in "${CLIENT_PIDS[@]}"; do
  wait "${pid}"
done
for pid in "${SERVER_PIDS[@]}"; do
  wait "${pid}"
done

python3 - "${TMPDIR}" "${WORKERS}" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
workers = int(sys.argv[2])
connection_counts = [2, 2, 1, 1]
total_bytes = 0
for index in range(workers):
  client = json.loads((root / f'client_w{index}.json').read_text())
  server = json.loads((root / f'server_w{index}.json').read_text())
  assert client['status'] == 'ok' and server['status'] == 'ok', (
      index,
      client,
      server,
  )
  assert client['bytes_sent'] == server['bytes_received'], (index, client, server)
  assert client['bytes_sent'] > 0, (index, client)
  assert client['throughput_mbps'] > 0, (index, client)
  assert client['connections'] == connection_counts[index], (index, client)
  assert server['connections'] == connection_counts[index], (index, server)
  total_bytes += client['bytes_sent']
assert total_bytes > 0, total_bytes
print(
    f'PHASE 5 MULTI-WORKER SMOKE TEST PASSED: workers={workers} '
    f'bytes={total_bytes}'
)
PY
