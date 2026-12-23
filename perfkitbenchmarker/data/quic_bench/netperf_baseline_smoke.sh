#!/usr/bin/env bash
# Local loopback check of the pinned netperf TCP_STREAM and UDP_STREAM baseline
# commands, including CPU utilization output.
#
# Usage:
#   NETPERF_BIN=/path/to/netperf NETSERVER_BIN=/path/to/netserver \
#     netperf_baseline_smoke.sh [control-port]
set -euo pipefail

NETPERF_BIN="${NETPERF_BIN:-netperf}"
NETSERVER_BIN="${NETSERVER_BIN:-netserver}"
CONTROL_PORT="${1:-20200}"
TCP_DATA_PORT="$((CONTROL_PORT + 1))"
UDP_DATA_PORT="$((CONTROL_PORT + 3))"
TMPDIR="$(mktemp -d /tmp/netperf-smoke.XXXXXX)"
SERVER_PID=""
cleanup() {
  if [[ -n "${SERVER_PID}" ]]; then
    kill "${SERVER_PID}" 2>/dev/null || true
    wait "${SERVER_PID}" 2>/dev/null || true
  fi
  rm -rf "${TMPDIR}"
}
trap cleanup EXIT

"${NETSERVER_BIN}" -p "${CONTROL_PORT}" -D >"${TMPDIR}/netserver.log" 2>&1 &
SERVER_PID=$!
sleep 1

SELECTORS="THROUGHPUT,THROUGHPUT_UNITS,LOCAL_CPU_UTIL,REMOTE_CPU_UTIL,LOCAL_CPU_PERCENT_USER,LOCAL_CPU_PERCENT_SYSTEM,REMOTE_CPU_PERCENT_USER,REMOTE_CPU_PERCENT_SYSTEM"

"${NETPERF_BIN}" -p "${CONTROL_PORT}" -t OMNI -H 127.0.0.1 -l 2 -c -C -- \
  -T TCP -d STREAM -m 131072 -M 131072 -P ",${TCP_DATA_PORT}" \
  -o "${SELECTORS}" >"${TMPDIR}/tcp.csv"

"${NETPERF_BIN}" -p "${CONTROL_PORT}" -t OMNI -H 127.0.0.1 -l 2 -c -C -- \
  -T UDP -d STREAM -R 1 -m 1250 -M 1250 -P ",${UDP_DATA_PORT}" \
  -o "${SELECTORS}" >"${TMPDIR}/udp.csv"

python3 - "${TMPDIR}/tcp.csv" "${TMPDIR}/udp.csv" <<'PY'
import csv
import sys

for name, path in zip(("TCP_STREAM", "UDP_STREAM"), sys.argv[1:]):
    lines = [line for line in open(path) if line.strip()]
    # The first line is netperf's banner; the CSV header follows it.
    header_index = next(
        i for i, line in enumerate(lines) if line.startswith("Throughput,")
    )
    reader = csv.DictReader(lines[header_index:])
    row = next(reader)
    throughput = float(row["Throughput"])
    local_cpu = float(row["Local CPU Util %"])
    remote_cpu = float(row["Remote CPU Util %"])
    assert throughput > 0, (name, row)
    assert local_cpu >= 0 and remote_cpu >= 0, (name, row)
    print(name, row)
print("NETPERF BASELINE SMOKE TEST PASSED")
PY
