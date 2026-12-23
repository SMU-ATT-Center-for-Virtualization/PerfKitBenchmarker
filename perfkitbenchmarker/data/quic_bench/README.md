# QUIC transport benchmark harness

This directory contains the raw QUIC transport benchmark harness for
PerfKitBenchmarker. It uses Google's QUICHE implementation directly, without
HTTP/3 or QPACK, and supports throughput, request/response latency, handshake,
resumption, and 0-RTT measurements against netperf TCP/UDP baselines.

## Pinned versions

- QUICHE commit: `18c2e90425b9a4b879abf3edd4ae811cd2bd2a15`
- Bazel: `8.2.1`
- Raw QUIC session API: `quic::QuicGenericClientSession` /
  `quic::QuicGenericServerSession` (`webtransport::UnderlyingProtocol::kRawQuic`)
- QUIC versions: RFCv1 (default) and RFCv2 via `--quic_version=v2`
- Default ALPN: `quic-bench/1`

## Files

- `quic_bench.cc`: client/server harness for bulk streams, request/response
  echo, handshake/resumption/0-RTT, pacing, socket buffers, and v1/v2 QUIC.
- `quic_bench.BUILD.bazel`: Bazel `cc_binary` rule appended to the pinned
  QUICHE checkout's `quiche/BUILD.bazel`.
- `build_quiche_bench.sh`: fetches the pinned QUICHE commit, injects the
  harness, builds `//quiche:quic_bench` with `-c opt`, and copies the binary.
- `smoke_test.sh`: generates a self-signed test certificate, runs a loopback
  client/server test, and validates the JSON output.
- `phase4a_smoke_test.sh`: loopback smoke coverage for RR, pacing, configurable
  socket buffers, and cold/resumed/0-RTT handshakes.
- `phase4b_smoke_test.sh`: loopback smoke coverage for QUICHE v1 and v2
  negotiation, including v2 0-RTT handshake validation in the local test
  matrix.
- `phase5_worker_smoke_test.sh`: loopback multi-worker bulk smoke test using
  four workers, uneven connection distribution (2/2/1/1), per-worker server
  ports, and client ready/start barrier synchronization.
- `netperf_baseline_smoke.sh`: verifies the netperf `TCP_STREAM` and
  `UDP_STREAM` commands and CPU utilization fields used for the baseline.

## Build

On Ubuntu, install the build prerequisites:

```bash
sudo apt-get update
sudo apt-get install -y clang lld libicu-dev git curl openssl python3 \
  ca-certificates
```

Build the harness:

```bash
cd perfkitbenchmarker/data/quic_bench
./build_quiche_bench.sh /tmp/quiche_bench/quic_bench
```

Environment overrides:

- `QUICHE_BENCH_WORK_DIR`: checkout/cache directory (default
  `/tmp/quiche_bench`)
- `BAZEL_BIN`: path to an existing Bazel 8.2.1 binary
- `QUICHE_COMMIT`: override the pinned QUICHE commit (not recommended for
  benchmark comparisons)

A cold build on a GCP `n2-standard-8` VM took about 10.7 minutes. The resulting
binary is about 5.5 MB. Build once and copy the binary to the second VM for
measurements.

## Local smoke test

```bash
./smoke_test.sh /tmp/quiche_bench/quic_bench 4433
```

Multi-stream example:

```bash
STREAMS=4 ./smoke_test.sh /tmp/quiche_bench/quic_bench 4440
```

Multi-connection example (4 connections, 2 streams each = 8 streams):

```bash
CONNECTIONS=4 STREAMS=2 ./smoke_test.sh /tmp/quiche_bench/quic_bench 4441
```

Multi-worker barrier smoke example (4 workers with 2/2/1/1 connections and
per-worker server ports):

```bash
./phase5_worker_smoke_test.sh /tmp/quiche_bench/quic_bench 4530
```

The smoke test verifies:

- QUIC handshake succeeds.
- Client `bytes_sent` equals server `bytes_received`.
- Throughput is positive on both sides.
- Process CPU metrics and QUIC transport statistics are present.
- All streams are FIN-acknowledged by the client.

## Two-VM run example

Open the UDP port on the server (for GCP, this may require a firewall rule
allowing `udp:4433` from the client/internal range). Both VMs should run the
same OS image and use the server's **internal IP address**.

On the server VM:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout /tmp/key.pem -out /tmp/cert.pem \
  -subj "/CN=quic-bench.test" \
  -addext "subjectAltName=DNS:quic-bench.test"

./quic_bench \
  --host=0.0.0.0 --port=4433 \
  --cert_file=/tmp/cert.pem --key_file=/tmp/key.pem \
  --streams=1 --timeout_seconds=120 \
  --ready_file=/tmp/quic.ready --output=/tmp/server.json \
  server
```

On the client VM:

```bash
./quic_bench \
  --host=<SERVER_INTERNAL_IP> --port=4433 \
  --server_name=quic-bench.test \
  --streams=1 --duration_seconds=10 --chunk_bytes=131072 \
  --congestion_control=cubic \
  --timeout_seconds=120 --output=/tmp/client.json \
  client
```

The client uses QUICHE's `FakeProofVerifier` with the generated self-signed
certificate. This is intentionally a benchmark-only test setup; it does not
verify the certificate chain.

## Harness options

Run `quic_bench --helpfull` for all flags. Main options:

- `--host`, `--port`
- `--server_name`, `--alpn`
- `--cert_file`, `--key_file` (server)
- `--connections` (default 1)
- `--streams` (per connection)
- `--workload`: `bulk`, `rr`, or `handshake`
- `--quic_version`: `v1` (RFC 9000) or `v2` (RFC 9369)
- `--duration_seconds`
- `--chunk_bytes` (default 128 KiB, matching the existing netperf TCP send size)
- `--request_bytes` (RR request/response payload size; default 64)
- `--socket_buffer_bytes` (requested UDP send/receive buffer size; default
  1 MiB)
- `--rate_mbps` (optional fixed bulk send rate in Mbits/s; 0 disables)
- `--handshake_mode`: `cold`, `resumed`, or `0rtt`
- `--handshake_iterations`, `--handshake_payload_bytes`
- `--congestion_control`: `cubic`, `reno`, `bbr`, `bbr2`, or `bbr3`
- `--stream_window_bytes`, `--connection_window_bytes`
- `--max_packet_size` (default 1250 bytes)
- `--timeout_seconds`
- `--server_grace_seconds` (default 0.5 s after final FIN so ACKs can flush)
- `--output`, `--ready_file`

## JSON output

Both roles emit a single JSON object containing:

- `role`, `status`, `error`, `transport`, `implementation`, `quic_version`,
  `alpn`, `congestion_control`
- stream count, chunk size, packet size, and flow-control window settings
- handshake latency (client)
- durations and payload/wire byte counts
- payload throughput in Mbps
- process CPU user/system/total seconds and context switches, both for the whole
  process and for the transfer phase
- QUIC connection statistics: packet and byte counts, retransmissions, loss,
  RTT, estimated bandwidth, cwnd, and socket drops
- Requested and effective UDP receive/send socket buffer sizes
- RR mode: completed requests, request rate, and mean/min/p50/p90/p99/max
  latency in seconds
- Handshake mode: per-attempt handshake/data-completion latencies, early-data
  attempt/acceptance counts, and resumption flags

QUICHE's current `QuicConnectionStats.stream_bytes_sent` field was observed to
remain zero on the client side, even though `bytes_sent` and the server's
`stream_bytes_received` agree. Use application `bytes_sent` for client payload
accounting; do not rely on client `stream_bytes_sent`.

## PerfKitBenchmarker benchmark (Phase 2)

The benchmark is registered as `quic_transport` in
`perfkitbenchmarker/linux_benchmarks/quic_transport_benchmark.py`, with the
QUICHE build packaged in `perfkitbenchmarker/linux_packages/quiche.py`.
`example_quic_transport.yaml` in this directory is a ready-to-use GCP config.

Run on GCP/Linux with a benchmark config file, for example:

```yaml
quic_transport:
  vm_groups:
    server:
      vm_spec:
        GCP:
          machine_type: n2-standard-8
          zone: us-central1-a
    client:
      vm_spec:
        GCP:
          machine_type: n2-standard-2
          zone: us-central1-a
```

```bash
./pkb.py \
  --project=<project> \
  --cloud=GCP \
  --zones=us-central1-a \
  --benchmarks=quic_transport \
  --benchmark_config_file=/path/to/quic_transport.yaml \
  --quic_transport_duration=30 \
  --quic_transport_warmup_duration=5 \
  --quic_transport_trials=1 \
  --quic_transport_streams=4 \
  --accept_licenses
```

Preparation:

- Builds QUICHE once on the server VM, then copies the `quic_bench` binary to
  the client VM.
- Installs the existing pinned `netperf` package on both VMs and starts
  netperf servers for the configured stream count.
- Generates a self-signed QUIC test certificate on the server.
- Opens the QUIC UDP port (or contiguous multi-worker port range) and netperf
  ports through the provider firewall helper.

Execution:

- Runs one warmup per transport (when warmup duration is non-zero).
- Runs timed trials with transport order reversed on alternating trials.
- For multi-worker QUIC bulk trials, launches one server and client process per
  worker on contiguous ports and uses a shared start-file barrier so all
  workers begin their timed transfers together.
- Samples `/proc/stat` on both VMs around each trial to compute VM-wide CPU
  seconds, user/system/irq/softirq/steal breakdown, utilization, and combined
  CPU seconds per GiB.
- Emits PKB samples for throughput, payload bytes, CPU metrics, QUIC handshake
  latency/retransmissions/loss/SRTT, QUIC process CPU, and netperf's own
  local/remote CPU utilization.

Initial flags include `--quic_transport_transports` (default `QUIC,TCP,UDP`),
`--quic_transport_duration` (default 60), `--quic_transport_warmup_duration`
(default 10), `--quic_transport_trials` (default 3),
`--quic_transport_streams`, `--quic_transport_quic_connections` (default 1),
`--quic_transport_quic_streams_per_connection` (defaults to
`--quic_transport_streams`), QUIC chunk/congestion/window/packet-size controls,
and netperf TCP/UDP payload-size controls.

Multi-worker QUIC bulk execution:
- `--quic_transport_quic_workers` controls the number of independent
  `quic_bench` worker processes used for `workload=bulk`. The default `0`
  selects automatic mode: one worker per configured QUIC connection.
- `--quic_transport_quic_workers=1` preserves a single process/event loop.
- Any explicit count greater than 1 is valid provided it does not exceed
  `--quic_transport_quic_connections`. Connections are partitioned evenly with
  any remainder assigned to the first workers. For example, 6 connections
  with 4 workers yields connection counts `[2, 2, 1, 1]` across workers.
- Multi-worker mode is not supported for `workload=rr`; RR and handshake
  benchmarks remain single-worker.
- Each worker gets an independent server process on a contiguous UDP port
  starting at `--quic_transport_port` (`base + worker_index`), and the
  firewall allows the contiguous worker port range. Pcap captures all worker
  ports using a UDP port range filter.
- Client workers synchronize on per-worker ready files and a shared start file
  so timed bulk transfers begin together. Aggregate throughput/bytes/process
  CPU are summed across workers; VM-wide `/proc/stat` CPU metrics remain
  VM-wide measurements. Handshake latency is the maximum worker handshake
  time, SRTT is packet-weighted across workers, and QUIC packet counters are
  summed.
- With `--quic_transport_rate_mbps` set, the aggregate target is divided
  equally across workers.
- CPU affinity (`taskset`/`numactl`) is inherited by every worker; workers
  share the configured CPU set rather than receiving separate strict CPU
  pins.
- A single QUIC connection with multiple streams still uses one event loop.
  To scale across cores, configure multiple connections and workers, for
  example `--quic_transport_quic_connections=4
  --quic_transport_quic_streams_per_connection=1` (automatic 4 workers), or
  `--quic_transport_quic_connections=6 --quic_transport_quic_workers=4`.

Congestion-control controls:
- `--quic_transport_quic_congestion_control` selects one QUICHE algorithm;
  `--quic_transport_quic_congestion_controls` accepts a list to sweep
  (`cubic,reno,bbr,bbr2,bbr3`) in one run.
- `--quic_transport_netperf_tcp_congestion_control` selects the netperf TCP
  baseline algorithm (default `cubic`);
  `--quic_transport_netperf_tcp_congestion_controls` accepts a list such as
  `cubic,bbr`. The algorithm is passed to netperf via
  `-K local,remote`, and the actual local/remote congestion-control values
  reported by netperf are validated. UDP has no congestion-control algorithm,
  so UDP is always run once as a baseline.

For a fair multi-connection comparison matching netperf's parallel processes,
configure the same number of QUIC connections and netperf streams, with one
stream per QUIC connection, for example:

```bash
--quic_transport_streams=4 \
--quic_transport_quic_connections=4 \
--quic_transport_quic_streams_per_connection=1
```

Warmup is intentionally implemented as a separate short invocation per
transport before the timed trials. It warms the VM CPU, NIC queues, and path,
while keeping warmup traffic and metrics out of the timed connections and
`/proc/stat` windows.

Netperf's `LOCAL_CPU_UTIL`/`REMOTE_CPU_UTIL` values are aggregated as a mean
across parallel process outputs (netperf reports system-wide utilization in
each output, not an independent per-process value). The primary cross-transport
CPU metric remains VM-wide `/proc/stat`.

## Netperf baseline verification

The existing PKB netperf package pins commit
`afc51ff9764741da4ed6702651fba9d9c23f8557`. The baseline commands use OMNI mode
with CPU reporting enabled before the `--` separator:

```text
netperf -p <ctrl> -t OMNI -H <host> -l <seconds> -c -C -- \
  -T TCP -d STREAM -m 131072 -M 131072 -K cubic,cubic -P ,<data> \
  -o THROUGHPUT,THROUGHPUT_UNITS,LOCAL_CPU_UTIL,REMOTE_CPU_UTIL,\
LOCAL_CPU_PERCENT_USER,LOCAL_CPU_PERCENT_SYSTEM,\
REMOTE_CPU_PERCENT_USER,REMOTE_CPU_PERCENT_SYSTEM,\
LOCAL_CONG_CONTROL,REMOTE_CONG_CONTROL
```

For UDP, use `-T UDP -d STREAM -R 1 -m 1250 -M 1250` (and a separate data
port). The pinned netperf build verified these output fields:
`THROUGHPUT`, `THROUGHPUT_UNITS`, `LOCAL_CPU_UTIL`, `REMOTE_CPU_UTIL`, the
local/remote user/system CPU percentage fields, and the local/remote congestion
control algorithm fields. Without `-c -C`, netperf reports `-1.00` for CPU
utilization.

Verify locally with:

```bash
NETPERF_BIN=/path/to/netperf NETSERVER_BIN=/path/to/netserver \
  ./netperf_baseline_smoke.sh 20300
```

## Validation performed

### Phase 2 PKB GCP end-to-end validation

- GCP `us-central1-a`, Ubuntu 24.04, internal IPs, server `n2-standard-16`,
  client `n2-standard-2`.
- The package built QUICHE from source on the server without a prebuilt Bazel
  binary (cold build: ~4m41s), copied the binary to the client, installed the
  existing netperf package on both VMs, and generated the test certificate.
- PKB ran QUIC, TCP_STREAM, and UDP_STREAM for 3 s each with 4 streams,
  1 trial, and warmup disabled (`--quic_transport_warmup_duration=0`).
- Results:
  - QUIC (QUICHE cubic, 4 streams): 572,129,280 bytes delivered;
    ~1525 Mbps payload throughput; ~2.41 ms handshake; 0 retransmits/lost
    packets; `/proc/stat` combined VM CPU ~5.45 s (~10.2 CPU-seconds/GiB).
  - TCP_STREAM (4 netperf processes): ~8858 Mbps aggregate; ~3.34 GB payload;
    `/proc/stat` combined VM CPU ~2.39 s (~0.77 CPU-seconds/GiB).
  - UDP_STREAM (4 netperf processes): ~7617 Mbps aggregate; ~2.91 GB payload;
    `/proc/stat` combined VM CPU ~10.09 s (~3.72 CPU-seconds/GiB); client CPU
    saturated its 2 vCPUs.
- PKB completed cleanup and deleted both VMs and firewall rules after the run.
- The first end-to-end attempt exposed a build-script bug where a caller-set
  but nonexistent `BAZEL_BIN` path skipped the Bazel download; fixed and
  revalidated.

### Phase 4B controls and diagnostics

- **QUIC version selection:** `--quic_transport_quic_version=v1|v2` for
  `quic_transport` and `--quic_handshake_quic_version=v1|v2` for
  `quic_handshake`. The harness enables the requested QUICHE version
  (`QuicEnableVersion`), negotiates it end-to-end, and reports the negotiated
  version.
- **CPU pinning / NUMA:** flags
  `--quic_transport_cpu_pinning`,
  `--quic_transport_client_cpu_list`, `--quic_transport_server_cpu_list`, and
  optional `--quic_transport_numa_node`. Commands use `taskset -c <list>` or
  `numactl --physcpubind/--cpunodebind ... --membind ...`. Affinity applies to
  the QUIC harness processes and to the netperf/netserver process groups
  (netperf workers inherit their parent affinity; per-worker distinct pinning
  is not implemented). Multi-worker QUIC processes each inherit the configured
  CPU set.
- **tc netem impairment:** structured flags
  `--quic_transport_netem_delay_ms`,
  `--quic_transport_netem_jitter_ms`,
  `--quic_transport_netem_loss_pct`,
  `--quic_transport_netem_duplicate_pct`,
  `--quic_transport_netem_reorder_pct`, and
  `--quic_transport_netem_direction=client_egress|server_egress|both`.
  The benchmark detects the VM egress interface toward the peer, refuses to
  overwrite an unexpected custom root qdisc, applies `netem` before warmup,
  and removes it in Cleanup (including partial/failure paths).
- **pcap capture:** `--quic_transport_pcap` installs `tcpdump` on both VMs and
  captures QUIC trial traffic (UDP port filter, or a contiguous UDP port range
  for multi-worker trials) on both client and server. The per-trial `.pcap`
  files are pulled into the PKB run directory as `quic_server_<tag>.pcap` and
  `quic_client_<tag>.pcap`. Capture adds CPU and timing overhead and is
  intended for diagnostics. qlog remains deferred because the pinned QUICHE
  revision has no qlog support.
- **Validation:** local unit/smoke tests cover v1/v2 harness runs, pinning
  prefixes, netem spec/qdisc commands, and pcap start/stop commands.
  - GCP run `quice4b1` (`quic_transport`, QUIC-only) succeeded with QUICHE v2,
    CPU pinning (`client 0-1`, `server 0-3`), NUMA node 0, netem
    `delay 5ms loss 0.5%` in both directions, and pcap capture enabled.
  - Negotiated `RFCv2`; 2 s bulk trial achieved 48.68 Mbits/s with combined
    CPU 23.53 s/GiB, handshake 12.46 ms, 49 lost / 57 retransmitted packets,
    and SRTT 10.14 ms under impairment.
  - Server and client `.pcap` files (13 MB each) were pulled into the run
    directory; metadata recorded version, pinning/NUMA, netem, and pcap flags.
    All temporary GCP resources were deleted.
  - Local `phase4b_smoke_test.sh` validated both v1/RFCv1 and v2/RFCv2 bulk
    transfers, and local v2 0-RTT handshakes succeeded (2/2 early data
    accepted). Pinning/netem/pcap cleanup paths are covered by unit tests.
  - Note: PKB only invokes benchmark `Cleanup` when `always_call_cleanup` is
    set; the benchmark now sets this in `Prepare` so netem/pcap/process cleanup
    runs on successful runs as well as failures.

### Congestion-control sweep validation

GCP run `quiccc1` (`quic_transport`, bulk, QUICHE v1, 4 connections x 1 stream
vs 4 netperf processes, 3 s trials, warmup 1 s, 2 trials) tested all QUIC
congestion controls and TCP cubic/bbr baselines. UDP was run once as a baseline
because UDP has no congestion control. Results (Mbits/s range and mean
combined CPU-s/GiB):

- QUIC cubic: 1770.2 / 2076.6 Mbps; 9.11 / 8.00 CPU-s/GiB.
- QUIC reno: 1575.2 / 1682.1 Mbps; 10.23 / 9.85 CPU-s/GiB.
- QUIC bbr: 2007.5 / 2191.0 Mbps; 8.50 / 7.61 CPU-s/GiB.
- QUIC bbr2: 1584.0 / 2195.7 Mbps; 9.98 / 7.56 CPU-s/GiB.
- QUIC bbr3: 1896.4 / 1887.1 Mbps; 8.70 / 8.68 CPU-s/GiB.
- TCP cubic: 9488.3 / 9313.4 Mbps; 0.851 / 0.702 CPU-s/GiB.
- TCP bbr: 9375.5 / 9744.8 Mbps; 0.834 / 0.782 CPU-s/GiB.
- UDP baseline: 7657.4 / 7588.9 Mbps; 3.16 / 3.43 CPU-s/GiB.

The netperf TCP congestion-control values reported by netperf's local/remote
congestion-control selectors matched the requested values for all runs.

### Multi-worker QUIC bulk validation

- Local `phase5_worker_smoke_test.sh` passed with 4 workers, uneven connection
  distribution `[2, 2, 1, 1]` (6 connections total), server ports
  4530-4533, client ready/start barriers, and aggregate bytes of about
  1.1 GB on loopback.
- GCP run `quicworkers4`: client `n2-standard-2`, server `n2-standard-16`,
  QUICHE v1, BBR, 6 connections x 1 stream, 4 workers, 3 s trials, warmup
  1 s. Both trials succeeded: 2307.8 and 2339.4 Mbps aggregate; client process
  CPU 5.93 and 5.96 CPU-s per 3 s trial (~2 cores), client VM utilization
  85.3% and 86.2% of its 2 vCPUs; server process CPU 4.31 and 4.06 CPU-s;
  zero loss/retransmits. Metadata recorded workers `4`, worker connections
  `[2, 2, 1, 1]`, and worker ports `[4433, 4434, 4435, 4436]`.
- GCP control/scaling runs `quicw8w1` (1 worker) and `quicw8w4` (4 workers):
  client `n2-standard-8`, server `n2-standard-16`, QUICHE v1, BBR,
  4 connections x 1 stream, 3 s trials x 2, warmup 1 s.
  - 1 worker: 1856.3 and 1799.1 Mbps; client process CPU 3.00 and 2.84 CPU-s
    per trial (~1 core); client VM utilization 12.1% and 11.2% (~1 of 8
    vCPUs); server process CPU 2.60 and 2.90 CPU-s.
  - 4 workers: 5846.1 and 6045.0 Mbps; client process CPU 11.92 and 11.77
    CPU-s per trial (~4 cores); client VM utilization 45.8% and 43.1% (~3.6
    of 8 vCPUs); server process CPU 9.62 and 10.99 CPU-s.
  - Four workers delivered about 3.2x the throughput of one worker on the
    same VM configuration, with all four worker processes active on both
    client and server instead of one process pinned to a single core.
- Runs succeeded with 100% PKB success rate, and all temporary GCP instances,
  networks, and firewall rules were deleted after validation.

### Phase 3.5 and Phase 4A additions

- **Configurable socket buffers:** `--quic_transport_socket_buffer_bytes`
  (default 1 MiB) is passed to both QUIC server and client sockets. Requested
  and kernel-effective sizes are recorded. No sysctl changes are made.
- **Request/response latency:** `--quic_transport_workload=rr` switches QUIC to
  bidirectional echo requests and netperf to `TCP_RR`/`UDP_RR`; request size is
  set with `--quic_transport_request_bytes` (default 64). Samples include
  request rate and mean/min/p50/p90/p99/max latency.
- **Fixed-rate pacing:** `--quic_transport_rate_mbps` enables an application
  token-bucket send rate for QUIC bulk streams. Samples include target
  throughput and pacing error; unpaced baselines can be compared at matching
  achieved throughput.
- **Handshake/resumption/0-RTT:** the new `quic_handshake` benchmark runs cold,
  resumed, and 0-RTT modes with `--quic_handshake_modes`,
  `--quic_handshake_iterations` (default 20),
  `--quic_handshake_payload_bytes` (default 64), and
  `--quic_handshake_trials` (default 3). It reports latency percentiles,
  early-data acceptance rate/completion latency, resumption counts, and CPU.
  The server sets a stable application-state context so QUICHE/BoringSSL emits
  0-RTT-capable tickets.

Example RR run:

```bash
pkb.py --benchmarks=quic_transport \
  --quic_transport_workload=rr --quic_transport_request_bytes=64 \
  --quic_transport_streams=4 --quic_transport_quic_connections=4 \
  --quic_transport_quic_streams_per_connection=1
```

Example handshake run:

```bash
pkb.py --benchmarks=quic_handshake \
  --quic_handshake_modes=cold,resumed,0rtt \
  --quic_handshake_iterations=20 --quic_handshake_trials=3
```

Local loopback feature smokes (`phase4a_smoke_test.sh`) validated:
multi-connection RR echo (2 connections x 2 streams, exact request/response
byte counts), pacing at 200 Mbits/s (achieved ~200.2 Mbits/s), configurable
socket buffers (requested 256 KiB, effective 512 KiB), cold/resumed/0-RTT
handshakes (resumed resumption count 4/4; 0-RTT early data accepted 4/4), and
local netperf `TCP_RR`/`UDP_RR` CSV parsing.

GCP Phase 3.5/4A validation (`quice4a1`, both benchmarks SUCCEEDED, 100%
success):
- **RR (`quic_transport`)**: `us-central1-a`, 2 QUIC connections x 1 stream
  vs 2 netperf processes, 2 s trial, 64-byte requests, requested 256 KiB
  socket buffers (effective 512 KiB). QUIC: 24,148 req/s, p50 0.074 ms, p99
  0.118 ms. TCP_RR: 44,901 req/s, p50 0.043 ms, p99 0.078 ms. UDP_RR: 25,014
  req/s, p50 0.059 ms, p99 0.601 ms.
- **Handshakes (`quic_handshake`)**: 5 iterations per mode (cold/resumed/0RTT).
  Cold mean 1.73 ms / p50 1.50 ms; resumed mean 0.75 ms / p50 0.70 ms with
  5/5 resumptions; 0-RTT mean 0.64 ms / p50 0.61 ms with 5/5 early-data
  attempts accepted (100%), early-data completion p50 0.62 ms.
- All temporary GCP resources were deleted by cleanup.

### Phase 3 hardening and deeper GCP validation

- Local multi-connection smoke test passed for 4 QUIC connections x 2 streams
  (8 streams total), as well as the default 1 connection x 1 stream.
- Unit tests expanded to 37 tests, including multi-connection command building,
  stream-per-connection defaults, and averaging netperf CPU output across
  parallel processes.
- Successful GCP run (`quice3e2`, 100% success rate):
  - `us-central1-a`, Ubuntu 24.04, internal IPs; server `n2-standard-16`,
    client `n2-standard-2`.
  - 4 QUIC connections x 1 stream vs 4 netperf processes (fair multi-flow
    mapping), 3 s trials, 1 s warmup, 2 trials, alternating transport order.
  - Trial values:
    - QUIC: 1856.7 and 1570.2 Mbps; combined CPU 8.80 and 10.36 s/GiB;
      handshake 4.24 and 4.64 ms; retransmits 180 and 2571.
    - TCP_STREAM: 8821.6 and 9512.4 Mbps; combined CPU 0.82 and 0.71 s/GiB.
    - UDP_STREAM: 7645.7 and 7042.8 Mbps; combined CPU 3.74 and 4.12 s/GiB.
  - All VMs, networks, firewall rules, and placement group were removed after
    cleanup.
- CPU cross-check against raw `mpstat -o JSON` samples from a 1 s-interval run
  (`quice3e1`) showed client average active CPU ~48.9% and server ~3.8%,
  consistent in magnitude with `/proc/stat` trial utilization (~55% client
  average across active trials, ~4% server).
- Note: PKB's existing generic `--mpstat` trace collector produced truncated
  JSON on stop (its collector command does not expose a PID to stop cleanly).
  The raw mpstat logs were still usable for manual comparison; the QUIC
  benchmark itself uses `/proc/stat` and does not depend on the mpstat trace
  collector.
- Multi-cloud and external-IP/IPv6 validation is still pending: AWS
  credentials were unavailable and the Azure CLI refresh token had expired
  during this phase.

### Phase 0 validation

### Local loopback

- Built with QUICHE commit `18c2e90425b9a4b879abf3edd4ae811cd2bd2a15` and
  Bazel 8.2.1.
- Single-stream 2 s cubic run: ~696.8 MB sent/received, ~2.79 Gbps payload
  throughput on both sides, matching client/server byte counts.
- Multi-stream (4 streams) smoke test passed.
- BBR smoke run passed.
- Netperf pinned-build loopback check passed for `TCP_STREAM` and `UDP_STREAM`
  with non-negative local/remote CPU utilization fields.

### Two-VM GCP test

- Environment: GCP `us-central1-a`, Ubuntu 24.04, internal IP, UDP 4433
  firewall rule; server `n2-standard-8`, client `n2-standard-2`.
- Build on server VM (`n2-standard-8`): ~643.6 s cold build.
- Binary copied server to client; same OS image and runtime libraries.
- Run: 4 streams, 3 s, cubic, 128 KiB chunks.
- Result: 531,365,888 application bytes sent and received (exact match),
  ~1417 Mbps payload throughput on both sides, ~3.65 ms client handshake,
  client transfer CPU ~2.99 s, server transfer CPU ~2.70 s.
- Both temporary VMs and the temporary firewall rule were deleted after the
  validation.

The two-VM run was a connectivity and build-validation spike, not a controlled
QUIC/TCP/UDP comparison. The VMs had different vCPU counts and the client used
nearly all of its 2 vCPUs.

## Known limitations / remaining phases

- The harness supports multiple QUIC connections, unidirectional bulk streams,
  bidirectional request/response streams, and sequential handshake/resumption/
  0-RTT trials. Netperf `streams` uses parallel netperf processes (multiple
  connections); configure QUIC connections/streams explicitly when comparing
  multi-connection runs.
- Warmup runs as a separate invocation per transport rather than inside the
  same QUIC connection (an accepted Phase 3 design decision).
- VM-wide `/proc/stat` snapshots and process CPU from the harness/netperf are
  implemented. UDP socket buffer sizes are configurable, but no automatic
  sysctl tuning/restoration is performed; effective sizes may be clamped by the
  VM's existing socket buffer limits.
- Netperf's local/remote CPU utilization is captured as a secondary comparison
  (mean across parallel processes); the primary cross-transport CPU metric is
  VM-wide `/proc/stat`.
- Deferred/finalization work includes TLS-over-TCP baseline, qlog (requires a
  QUICHE upgrade), AWS/Azure and external-IP/IPv6 validation, and final
  full-matrix validation/documentation. CPU pinning/NUMA, `tc netem`, pcap
  capture, and QUICHE v1/v2 selection are implemented in Phase 4B.
- QUICHE marks this API unstable; pin updates deliberately and re-run smoke
  tests when changing the QUICHE commit.
