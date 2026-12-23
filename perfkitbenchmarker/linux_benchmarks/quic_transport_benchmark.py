# Copyright 2026 PerfKitBenchmarker Authors. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Benchmarks raw QUIC transport against netperf TCP/UDP baselines.

Supports bulk stream throughput (`bulk`, netperf TCP_STREAM/UDP_STREAM) and
request/response latency (`rr`, netperf TCP_RR/UDP_RR), with optional fixed-rate
QUIC pacing, configurable socket buffers, and multi-connection mapping. Both
sides' VM-wide CPU use is sampled from /proc/stat around the same timed
interval.
"""

import csv
import dataclasses
import io
import json
import logging
import posixpath
import re
import time

from absl import flags
from perfkitbenchmarker import background_tasks
from perfkitbenchmarker import configs
from perfkitbenchmarker import data
from perfkitbenchmarker import errors
from perfkitbenchmarker import sample
from perfkitbenchmarker import vm_util
from perfkitbenchmarker.linux_packages import netperf
from perfkitbenchmarker.linux_packages import quiche

FLAGS = flags.FLAGS

BENCHMARK_NAME = 'quic_transport'

BENCHMARK_CONFIG = """
quic_transport:
  description: >
    Compare raw QUIC transport throughput and CPU overhead against bare
    netperf TCP_STREAM and UDP_STREAM baselines.
  vm_groups:
    server:
      os_type: ubuntu2404
      vm_spec: *default_dual_core
    client:
      os_type: ubuntu2404
      vm_spec: *default_dual_core
  flags:
    placement_group_style: closest_supported
    ip_addresses: INTERNAL
"""

_TRANSPORT_CHOICES = ('QUIC', 'TCP', 'UDP')
_WORKLOAD_CHOICES = ('bulk', 'rr')
_QUIC_VERSION_CHOICES = ('v1', 'v2')
_CPU_LIST_PATTERN = re.compile(r'^\d+(-\d+)?(,\d+(-\d+)?)*$')

_QUIC_VERSION = flags.DEFINE_enum(
    'quic_transport_quic_version',
    'v1',
    _QUIC_VERSION_CHOICES,
    'QUIC version to use: v1 (RFC 9000) or v2 (RFC 9369).',
)
_CPU_PINNING = flags.DEFINE_boolean(
    'quic_transport_cpu_pinning',
    False,
    'Pin the benchmark harness and netperf processes to configured CPUs.',
)
_CLIENT_CPU_LIST = flags.DEFINE_string(
    'quic_transport_client_cpu_list',
    '',
    'CPU list for client-side pinning, e.g. "0-1" or "0,2".',
)
_SERVER_CPU_LIST = flags.DEFINE_string(
    'quic_transport_server_cpu_list',
    '',
    'CPU list for server-side pinning, e.g. "0-15".',
)
_NUMA_NODE = flags.DEFINE_integer(
    'quic_transport_numa_node',
    None,
    'Optional NUMA node for client and server process/memory binding.',
    lower_bound=0,
)
_NETEM_DELAY_MS = flags.DEFINE_float(
    'quic_transport_netem_delay_ms',
    0.0,
    'tc netem egress delay in milliseconds (0 disables).',
    lower_bound=0.0,
)
_NETEM_JITTER_MS = flags.DEFINE_float(
    'quic_transport_netem_jitter_ms',
    0.0,
    'tc netem delay jitter in milliseconds.',
    lower_bound=0.0,
)
_NETEM_LOSS_PCT = flags.DEFINE_float(
    'quic_transport_netem_loss_pct',
    0.0,
    'tc netem packet loss percentage.',
    lower_bound=0.0,
    upper_bound=100.0,
)
_NETEM_DUPLICATE_PCT = flags.DEFINE_float(
    'quic_transport_netem_duplicate_pct',
    0.0,
    'tc netem packet duplication percentage.',
    lower_bound=0.0,
    upper_bound=100.0,
)
_NETEM_REORDER_PCT = flags.DEFINE_float(
    'quic_transport_netem_reorder_pct',
    0.0,
    'tc netem packet reordering percentage.',
    lower_bound=0.0,
    upper_bound=100.0,
)
_NETEM_DIRECTION = flags.DEFINE_enum(
    'quic_transport_netem_direction',
    'client_egress',
    ['client_egress', 'server_egress', 'both'],
    'VM egress direction to impair with tc netem.',
)
_PCAP = flags.DEFINE_boolean(
    'quic_transport_pcap',
    False,
    'Capture QUIC trial traffic with tcpdump on both VMs (diagnostic only).',
)

_WORKLOAD = flags.DEFINE_enum(
    'quic_transport_workload',
    'bulk',
    _WORKLOAD_CHOICES,
    'Workload to benchmark: bulk stream or request/response latency.',
)
_REQUEST_BYTES = flags.DEFINE_integer(
    'quic_transport_request_bytes',
    64,
    'Request/response payload size in bytes for the rr workload.',
    lower_bound=1,
)
_QUIC_SOCKET_BUFFER_BYTES = flags.DEFINE_integer(
    'quic_transport_socket_buffer_bytes',
    1024 * 1024,
    'Requested QUIC UDP send/receive socket buffer size in bytes.',
    lower_bound=1,
)
_QUIC_RATE_MBPS = flags.DEFINE_integer(
    'quic_transport_rate_mbps',
    0,
    'Optional fixed QUIC application send rate in Mbits/s (0 disables).',
    lower_bound=0,
)

_TRANSPORTS = flags.DEFINE_list(
    'quic_transport_transports',
    ['QUIC', 'TCP', 'UDP'],
    'Transports to benchmark: QUIC, TCP, and/or UDP (netperf).',
)
_DURATION = flags.DEFINE_integer(
    'quic_transport_duration',
    60,
    'Timed test duration in seconds for each transport trial.',
    lower_bound=1,
)
_WARMUP_DURATION = flags.DEFINE_integer(
    'quic_transport_warmup_duration',
    10,
    'Warmup duration in seconds run once per transport before timed trials.',
    lower_bound=0,
)
_TRIALS = flags.DEFINE_integer(
    'quic_transport_trials',
    3,
    'Number of timed trials per transport.',
    lower_bound=1,
)
_STREAMS = flags.DEFINE_integer(
    'quic_transport_streams',
    1,
    (
        'Number of concurrent streams/connections. For QUIC this is streams on '
        'one connection; for netperf this is parallel netperf processes.'
    ),
    lower_bound=1,
)
_QUIC_CONNECTIONS = flags.DEFINE_integer(
    'quic_transport_quic_connections',
    1,
    'Number of simultaneous QUIC connections to establish from the client.',
    lower_bound=1,
)
_QUIC_STREAMS_PER_CONNECTION = flags.DEFINE_integer(
    'quic_transport_quic_streams_per_connection',
    None,
    (
        'Number of unidirectional streams per QUIC connection. If unset, uses '
        '--quic_transport_streams.'
    ),
    lower_bound=1,
)
_QUIC_CHUNK_BYTES = flags.DEFINE_integer(
    'quic_transport_quic_chunk_bytes',
    128 * 1024,
    'QUIC application payload write size in bytes.',
    lower_bound=1,
)
_CONGESTION_CONTROL_CHOICES = ('cubic', 'reno', 'bbr', 'bbr2', 'bbr3')

_QUIC_CONGESTION_CONTROL = flags.DEFINE_enum(
    'quic_transport_quic_congestion_control',
    'cubic',
    _CONGESTION_CONTROL_CHOICES,
    'QUICHE congestion control algorithm.',
)
_QUIC_CONGESTION_CONTROLS = flags.DEFINE_list(
    'quic_transport_quic_congestion_controls',
    None,
    (
        'Optional list of QUICHE congestion control algorithms to sweep in one '
        'run (overrides --quic_transport_quic_congestion_control).'
    ),
)
_NETPERF_TCP_CONGESTION_CONTROL = flags.DEFINE_enum(
    'quic_transport_netperf_tcp_congestion_control',
    'cubic',
    _CONGESTION_CONTROL_CHOICES,
    'TCP congestion control algorithm for netperf TCP baselines.',
)
_NETPERF_TCP_CONGESTION_CONTROLS = flags.DEFINE_list(
    'quic_transport_netperf_tcp_congestion_controls',
    None,
    (
        'Optional list of netperf TCP congestion control algorithms to sweep '
        'in one run (overrides '
        '--quic_transport_netperf_tcp_congestion_control).'
    ),
)
_STREAM_WINDOW_BYTES = flags.DEFINE_integer(
    'quic_transport_stream_window_bytes',
    16 * 1024 * 1024,
    'Initial QUIC per-stream flow-control window in bytes.',
    lower_bound=1,
)
_CONNECTION_WINDOW_BYTES = flags.DEFINE_integer(
    'quic_transport_connection_window_bytes',
    64 * 1024 * 1024,
    'Initial QUIC connection flow-control window in bytes.',
    lower_bound=1,
)
_MAX_PACKET_SIZE = flags.DEFINE_integer(
    'quic_transport_max_packet_size',
    1250,
    'Initial maximum QUIC UDP payload size in bytes.',
    lower_bound=1200,
    upper_bound=65527,
)
_NETPERF_TCP_SEND_SIZE = flags.DEFINE_integer(
    'quic_transport_netperf_tcp_send_size',
    128 * 1024,
    'netperf TCP_STREAM send size in bytes.',
    lower_bound=1,
)
_NETPERF_UDP_SEND_SIZE = flags.DEFINE_integer(
    'quic_transport_netperf_udp_send_size',
    1250,
    'netperf UDP_STREAM datagram size in bytes.',
    lower_bound=1,
    upper_bound=65507,
)
_QUIC_PORT = flags.DEFINE_integer(
    'quic_transport_port',
    4433,
    'UDP port used by the QUIC server.',
    lower_bound=1,
    upper_bound=65535,
)

flags.register_validator(
    'quic_transport_transports',
    lambda values: bool(values)
    and set(value.strip().upper() for value in values).issubset(
        _TRANSPORT_CHOICES
    ),
    message='quic_transport_transports must contain QUIC, TCP, and/or UDP.',
)


def _IsValidCpuList(value):
  value = (value or '').strip()
  return not value or bool(_CPU_LIST_PATTERN.match(value))


def _ValidateCcSweep(values):
  if values is None:
    return True
  return bool(values) and set(
      value.strip().lower() for value in values
  ).issubset(_CONGESTION_CONTROL_CHOICES)


flags.register_validator(
    'quic_transport_quic_congestion_controls',
    _ValidateCcSweep,
    message=(
        'quic_transport_quic_congestion_controls must contain cubic, '
        'reno, bbr, bbr2, and/or bbr3.'
    ),
)
flags.register_validator(
    'quic_transport_netperf_tcp_congestion_controls',
    _ValidateCcSweep,
    message=(
        'quic_transport_netperf_tcp_congestion_controls must contain '
        'cubic, reno, bbr, bbr2, and/or bbr3.'
    ),
)
flags.register_validator(
    'quic_transport_client_cpu_list',
    _IsValidCpuList,
    message=(
        'quic_transport_client_cpu_list must be a comma-separated CPU '
        'list/range such as "0-1" or "0,2".'
    ),
)
flags.register_validator(
    'quic_transport_server_cpu_list',
    _IsValidCpuList,
    message=(
        'quic_transport_server_cpu_list must be a comma-separated CPU '
        'list/range such as "0-1" or "0,2".'
    ),
)

# Netperf uses command/data port pairs starting at this port. Even ports are
# netserver control ports; the following odd port is the data port.
_NETPERF_PORT_START = 20400
_NETPERF_SCRIPT_PATH = posixpath.join(
    vm_util.VM_TMP_DIR, 'quic_netperf_test.py'
)
_NETPERF_DATA_SCRIPT = 'netperf_test_scripts/netperf_test.py'
_NETPERF_SELECTORS = (
    'THROUGHPUT,THROUGHPUT_UNITS,ELAPSED_TIME,LOCAL_BYTES_SENT,'
    'LOCAL_CPU_UTIL,REMOTE_CPU_UTIL,LOCAL_CPU_PERCENT_USER,'
    'LOCAL_CPU_PERCENT_SYSTEM,REMOTE_CPU_PERCENT_USER,'
    'REMOTE_CPU_PERCENT_SYSTEM,LOCAL_CONG_CONTROL,REMOTE_CONG_CONTROL'
)
_NETPERF_RR_SELECTORS = (
    _NETPERF_SELECTORS
    + ',P50_LATENCY,P90_LATENCY,P99_LATENCY,MIN_LATENCY,MAX_LATENCY'
)
_QUIC_SERVER_NAME = 'quic-bench.test'
_QUIC_ALPN = 'quic-bench/1'


def GetConfig(user_config):
  return configs.LoadConfig(BENCHMARK_CONFIG, user_config, BENCHMARK_NAME)


@dataclasses.dataclass(frozen=True)
class ProcStat:
  """Aggregate CPU jiffies from /proc/stat's 'cpu' line."""

  user: int = 0
  nice: int = 0
  system: int = 0
  idle: int = 0
  iowait: int = 0
  irq: int = 0
  softirq: int = 0
  steal: int = 0


@dataclasses.dataclass(frozen=True)
class CpuDelta:
  """CPU accounting derived from two /proc/stat snapshots."""

  user_seconds: float = 0.0
  system_seconds: float = 0.0
  irq_seconds: float = 0.0
  softirq_seconds: float = 0.0
  steal_seconds: float = 0.0
  used_seconds: float = 0.0
  utilization_percent: float = 0.0


@dataclasses.dataclass(frozen=True)
class NetperfRow:
  """Parsed single-stream netperf OMNI result."""

  throughput_mbps: float = 0.0
  transactions_per_second: float = 0.0
  elapsed_seconds: float = 0.0
  bytes_sent: int = 0
  local_cpu_util: float = 0.0
  remote_cpu_util: float = 0.0
  local_cpu_user: float = 0.0
  local_cpu_system: float = 0.0
  remote_cpu_user: float = 0.0
  remote_cpu_system: float = 0.0
  p50_latency_us: float = 0.0
  p90_latency_us: float = 0.0
  p99_latency_us: float = 0.0
  min_latency_us: float = 0.0
  max_latency_us: float = 0.0
  local_congestion_control: str = ''
  remote_congestion_control: str = ''


@dataclasses.dataclass
class Measurement:
  """One timed transport measurement before conversion to PKB samples."""

  transport: str
  throughput_mbps: float
  delivered_bytes: int
  elapsed_seconds: float
  client_cpu: CpuDelta
  server_cpu: CpuDelta
  native: dict


@dataclasses.dataclass(frozen=True)
class TransportVariant:
  """One transport/algorithm combination to benchmark."""

  transport: str
  quic_congestion_control: str = ''
  tcp_congestion_control: str = ''
  label: str = ''


def ParseProcStat(text):
  """Parses the aggregate 'cpu' line from /proc/stat."""
  for line in text.splitlines():
    fields = line.split()
    if fields and fields[0] == 'cpu':
      try:
        values = [int(value) for value in fields[1:]]
      except ValueError as exc:
        raise ValueError(f'Invalid /proc/stat cpu line: {line!r}') from exc
      values += [0] * (8 - len(values))
      return ProcStat(*values[:8])
  raise ValueError(
      f'No aggregate cpu line found in /proc/stat output: {text!r}'
  )


def GetProcStat(vm):
  """Reads aggregate CPU counters from a VM."""
  stdout, _ = vm.RemoteCommand("grep '^cpu ' /proc/stat")
  return ParseProcStat(stdout)


def GetClkTck(vm):
  """Returns the remote VM's USER_HZ value for converting jiffies to seconds."""
  stdout, _ = vm.RemoteCommand('getconf CLK_TCK')
  try:
    return int(stdout.strip())
  except ValueError as exc:
    raise errors.Benchmarks.PrepareException(
        f'Unable to parse CLK_TCK on {vm.name}: {stdout!r}'
    ) from exc


def ComputeCpuDelta(
    start: ProcStat, end: ProcStat, clock_ticks: int, elapsed_seconds: float
):
  """Computes CPU seconds and utilization from two /proc/stat snapshots."""
  if clock_ticks <= 0:
    raise ValueError(f'clock_ticks must be positive, got {clock_ticks}')
  user = max(0, end.user - start.user)
  nice = max(0, end.nice - start.nice)
  system = max(0, end.system - start.system)
  idle = max(0, end.idle - start.idle)
  iowait = max(0, end.iowait - start.iowait)
  irq = max(0, end.irq - start.irq)
  softirq = max(0, end.softirq - start.softirq)
  steal = max(0, end.steal - start.steal)

  used_ticks = user + nice + system + irq + softirq
  total_ticks = used_ticks + idle + iowait + steal
  used_seconds = used_ticks / clock_ticks
  utilization = (used_ticks / total_ticks) * 100.0 if total_ticks > 0 else 0.0
  # The elapsed argument is accepted for callers that want to derive CPU
  # utilization from wall time; /proc/stat total ticks already includes idle
  # and steal, so utilization above is derived from CPU-time fractions.
  del elapsed_seconds
  return CpuDelta(
      user_seconds=user / clock_ticks,
      system_seconds=system / clock_ticks,
      irq_seconds=irq / clock_ticks,
      softirq_seconds=softirq / clock_ticks,
      steal_seconds=steal / clock_ticks,
      used_seconds=used_seconds,
      utilization_percent=utilization,
  )


def _QuicStreamsPerConnection():
  if _QUIC_STREAMS_PER_CONNECTION.value is not None:
    return _QUIC_STREAMS_PER_CONNECTION.value
  return _STREAMS.value


def _GetQuicCongestionControls():
  """Returns the configured QUIC congestion control algorithms."""
  if _QUIC_CONGESTION_CONTROLS.value is not None:
    return [
        value.strip().lower()
        for value in _QUIC_CONGESTION_CONTROLS.value
        if value.strip()
    ]
  return [_QUIC_CONGESTION_CONTROL.value]


def _GetNetperfTcpCongestionControls():
  """Returns the configured netperf TCP congestion control algorithms."""
  if _NETPERF_TCP_CONGESTION_CONTROLS.value is not None:
    return [
        value.strip().lower()
        for value in _NETPERF_TCP_CONGESTION_CONTROLS.value
        if value.strip()
    ]
  return [_NETPERF_TCP_CONGESTION_CONTROL.value]


def _BuildTransportVariants(transports):
  """Expands transports into congestion-control-specific trial variants."""
  variants = []
  for transport in transports:
    if transport == 'QUIC':
      controls = _GetQuicCongestionControls()
      for cc in controls:
        label = 'quic' if len(controls) == 1 else f'quic_{cc}'
        variants.append(
            TransportVariant(
                transport='QUIC', quic_congestion_control=cc, label=label
            )
        )
    elif transport == 'TCP':
      controls = _GetNetperfTcpCongestionControls()
      for cc in controls:
        label = 'tcp' if len(controls) == 1 else f'tcp_{cc}'
        variants.append(
            TransportVariant(
                transport='TCP', tcp_congestion_control=cc, label=label
            )
        )
    else:
      variants.append(TransportVariant(transport='UDP', label='udp'))
  return variants


def ValidateCpuList(cpu_list):
  """Validates and normalizes a CPU list string."""
  value = (cpu_list or '').strip()
  if value and not _CPU_LIST_PATTERN.match(value):
    raise ValueError(
        f'Invalid CPU list {cpu_list!r}; expected comma-separated CPUs/ranges'
    )
  return value


def BuildAffinityPrefix(cpu_list='', pinning=False, numa_node=None):
  """Builds a taskset/numactl prefix for benchmark commands."""
  cpu = ValidateCpuList(cpu_list)
  if numa_node is not None:
    if cpu:
      return f'numactl --physcpubind={cpu} --membind={numa_node} '
    return f'numactl --cpunodebind={numa_node} --membind={numa_node} '
  if pinning and cpu:
    return f'taskset -c {cpu} '
  return ''


def BuildClientAffinityPrefix():
  return BuildAffinityPrefix(
      _CLIENT_CPU_LIST.value, _CPU_PINNING.value, _NUMA_NODE.value
  )


def BuildServerAffinityPrefix():
  return BuildAffinityPrefix(
      _SERVER_CPU_LIST.value, _CPU_PINNING.value, _NUMA_NODE.value
  )


def BuildNetemSpec(
    delay_ms=0.0,
    jitter_ms=0.0,
    loss_pct=0.0,
    duplicate_pct=0.0,
    reorder_pct=0.0,
):
  """Builds a tc netem parameter string from structured values."""
  values = (delay_ms, jitter_ms, loss_pct, duplicate_pct, reorder_pct)
  if any(value < 0 for value in values):
    raise ValueError('netem values must be non-negative')
  if delay_ms <= 0 < jitter_ms:
    raise ValueError('netem jitter requires a positive delay')
  if delay_ms <= 0 < reorder_pct:
    raise ValueError('netem reorder requires a positive delay')
  parts = []
  if delay_ms > 0:
    if jitter_ms > 0:
      parts.append(f'delay {delay_ms:g}ms {jitter_ms:g}ms')
    else:
      parts.append(f'delay {delay_ms:g}ms')
  if loss_pct > 0:
    parts.append(f'loss {loss_pct:g}%')
  if duplicate_pct > 0:
    parts.append(f'duplicate {duplicate_pct:g}%')
  if reorder_pct > 0:
    parts.append(f'reorder {reorder_pct:g}%')
  return ' '.join(parts)


def GetNetemSpec():
  return BuildNetemSpec(
      delay_ms=_NETEM_DELAY_MS.value,
      jitter_ms=_NETEM_JITTER_MS.value,
      loss_pct=_NETEM_LOSS_PCT.value,
      duplicate_pct=_NETEM_DUPLICATE_PCT.value,
      reorder_pct=_NETEM_REORDER_PCT.value,
  )


_NETEM_MARKER_PATH = posixpath.join(vm_util.VM_TMP_DIR, 'quic_netem_interface')


def GetEgressInterface(vm, peer_ip):
  """Detects the VM interface used to reach peer_ip."""
  stdout, _ = vm.RemoteCommand(
      f'ip -o route get {peer_ip} | '
      "sed -n 's/.* dev \\([^ ]*\\).*/\\1/p' | head -n 1"
  )
  interface = stdout.strip().splitlines()[0].strip() if stdout.strip() else ''
  if not interface or not re.match(r'^[A-Za-z0-9_.:@-]+$', interface):
    raise errors.Benchmarks.RunError(
        f'Unable to detect egress interface on {vm.name} for {peer_ip}: '
        f'{stdout!r}'
    )
  return interface


def ParseRootQdiscKind(text):
  """Extracts the root qdisc kind from `tc qdisc show` output."""
  for line in text.splitlines():
    match = re.match(r'^qdisc\s+(\S+).*\broot\b', line.strip())
    if match:
      return match.group(1)
  return ''


_DEFAULT_ROOT_QDISC_KINDS = frozenset(
    {'noqueue', 'pfifo_fast', 'fq_codel', 'mq', 'pfifo', 'bfifo', 'fq'}
)


def CheckDefaultRootQdisc(vm, interface):
  """Verifies the interface does not have an unexpected custom root qdisc."""
  stdout, _ = vm.RemoteCommand(f'tc qdisc show dev {interface}')
  kind = ParseRootQdiscKind(stdout)
  if kind not in _DEFAULT_ROOT_QDISC_KINDS:
    raise errors.Benchmarks.RunError(
        f'Unexpected root qdisc on {vm.name}/{interface}: {kind or "unknown"}; '
        'refusing to override it with netem'
    )


def ApplyNetem(vm, peer_ip, spec):
  """Applies a tc netem qdisc on the VM egress interface toward peer_ip."""
  if not spec:
    return
  interface = GetEgressInterface(vm, peer_ip)
  CheckDefaultRootQdisc(vm, interface)
  vm.RemoteCommand(f'sudo tc qdisc replace dev {interface} root netem {spec}')
  vm.RemoteCommand(f"printf '%s\\n' {interface} > {_NETEM_MARKER_PATH}")


def ApplyNetemImpairment(client_vm, server_vm):
  """Applies configured netem impairment according to the direction flag."""
  spec = GetNetemSpec()
  if not spec:
    return
  direction = _NETEM_DIRECTION.value
  applied_client = False
  try:
    if direction in ('client_egress', 'both'):
      ApplyNetem(client_vm, server_vm.internal_ip, spec)
      applied_client = True
    if direction in ('server_egress', 'both'):
      ApplyNetem(server_vm, client_vm.internal_ip, spec)
  except Exception:
    if applied_client:
      RemoveNetem(client_vm)
    if direction == 'both':
      RemoveNetem(server_vm)
    raise


def RemoveNetem(vm):
  """Restores the default root qdisc if this benchmark applied netem."""
  stdout, _ = vm.RemoteCommand(
      f'if [ -f {_NETEM_MARKER_PATH} ]; then cat {_NETEM_MARKER_PATH}; fi',
      ignore_failure=True,
  )
  interface = ''
  if stdout:
    interface = stdout.strip().splitlines()[0].strip()
  if interface and re.match(r'^[A-Za-z0-9_.:@-]+$', interface):
    vm.RemoteCommand(
        f'sudo tc qdisc del dev {interface} root', ignore_failure=True
    )
  vm.RemoteCommand(f'rm -f {_NETEM_MARKER_PATH}', ignore_failure=True)


def BuildPcapStartCommand(interface, port, output_file, log_file):
  return (
      f'sudo rm -f {output_file} {log_file}; '
      f'nohup sudo tcpdump -i {interface} -s 0 -U -w {output_file} '
      f'"udp port {port}" > {log_file} 2>&1 < /dev/null & echo $!'
  )


def BuildPcapStopCommand(pid):
  return f'sudo kill -INT {pid}'


def StartPcapCapture(vm, peer_ip, output_file, log_file):
  """Starts tcpdump on the VM for QUIC UDP traffic to peer_ip."""
  interface = GetEgressInterface(vm, peer_ip)
  stdout, _ = vm.RemoteCommand(
      BuildPcapStartCommand(interface, _QUIC_PORT.value, output_file, log_file)
  )
  pid = stdout.strip().splitlines()[-1].strip() if stdout.strip() else ''
  if not pid:
    raise errors.Benchmarks.RunError(
        f'Failed to start pcap capture on {vm.name}: {stdout!r}'
    )
  return pid


def StopPcapCapture(vm, pid):
  if not pid:
    return
  vm.RemoteCommand(BuildPcapStopCommand(pid), ignore_failure=True)
  time.sleep(0.2)
  vm.RemoteCommand(f'sudo kill -9 {pid}', ignore_failure=True)


def BuildQuicServerCommand(
    port,
    cert_file,
    key_file,
    streams,
    timeout_seconds,
    ready_file,
    output_file,
    log_file,
    binary_path=None,
    connections=1,
    workload='bulk',
    request_bytes=64,
    socket_buffer_bytes=1024 * 1024,
    quic_version='v1',
    affinity_prefix='',
    congestion_control=None,
):
  """Builds the shell command that starts the QUIC server in the background."""
  binary = binary_path or quiche.QUICHE_BENCH_PATH
  congestion_control = congestion_control or _QUIC_CONGESTION_CONTROL.value
  return (
      f'rm -f {ready_file} {output_file}; '
      f'nohup {affinity_prefix}{binary} --host=0.0.0.0 --port={port} '
      f'--cert_file={cert_file} --key_file={key_file} '
      f'--connections={connections} --streams={streams} '
      f'--workload={workload} --request_bytes={request_bytes} '
      f'--socket_buffer_bytes={socket_buffer_bytes} '
      f'--congestion_control={congestion_control} '
      f'--quic_version={quic_version} '
      f'--timeout_seconds={timeout_seconds} '
      '--server_grace_seconds=0.5 '
      f'--ready_file={ready_file} --output={output_file} '
      f'server > {log_file} 2>&1 < /dev/null & echo $!'
  )


def BuildQuicClientCommand(
    server_ip,
    port,
    streams,
    duration_seconds,
    timeout_seconds,
    output_file,
    binary_path=None,
    connections=1,
    workload='bulk',
    request_bytes=64,
    socket_buffer_bytes=1024 * 1024,
    rate_mbps=0,
    quic_version='v1',
    affinity_prefix='',
    congestion_control=None,
):
  """Builds the QUIC client command."""
  binary = binary_path or quiche.QUICHE_BENCH_PATH
  congestion_control = congestion_control or _QUIC_CONGESTION_CONTROL.value
  return (
      f'rm -f {output_file}; '
      f'{affinity_prefix}{binary} --host={server_ip} --port={port} '
      f'--server_name={_QUIC_SERVER_NAME} --alpn={_QUIC_ALPN} '
      f'--connections={connections} --streams={streams} '
      f'--workload={workload} --request_bytes={request_bytes} '
      f'--socket_buffer_bytes={socket_buffer_bytes} '
      f'--rate_mbps={rate_mbps} --quic_version={quic_version} '
      f'--duration_seconds={duration_seconds} '
      f'--chunk_bytes={_QUIC_CHUNK_BYTES.value} '
      f'--congestion_control={congestion_control} '
      f'--stream_window_bytes={_STREAM_WINDOW_BYTES.value} '
      f'--connection_window_bytes={_CONNECTION_WINDOW_BYTES.value} '
      f'--max_packet_size={_MAX_PACKET_SIZE.value} '
      f'--timeout_seconds={timeout_seconds} '
      f'--output={output_file} client'
  )


def BuildNetperfCommandTemplate(
    transport,
    server_ip,
    duration_seconds,
    tcp_send_size,
    udp_send_size,
    workload='bulk',
    request_bytes=64,
    tcp_congestion_control='',
):
  """Builds a netperf OMNI command template for netperf_test.py."""
  if workload == 'rr':
    if transport not in ('TCP', 'UDP'):
      raise ValueError(f'Unsupported netperf transport: {transport}')
    test_args = f'-T {transport} -d RR -r {request_bytes},{request_bytes}'
    selectors = _NETPERF_RR_SELECTORS
  elif workload == 'bulk':
    if transport == 'TCP':
      test_args = f'-T TCP -d STREAM -m {tcp_send_size} -M {tcp_send_size}'
    elif transport == 'UDP':
      test_args = f'-T UDP -d STREAM -R 1 -m {udp_send_size} -M {udp_send_size}'
    else:
      raise ValueError(f'Unsupported netperf transport: {transport}')
    selectors = _NETPERF_SELECTORS
  else:
    raise ValueError(f'Unsupported workload: {workload}')
  cc_arg = ''
  if transport == 'TCP' and tcp_congestion_control:
    cc_arg = f' -K {tcp_congestion_control},{tcp_congestion_control}'
  return (
      f'{netperf.NETPERF_PATH} -p {{command_port}} -t OMNI '
      f'-H {server_ip} -l {duration_seconds} -c -C -- '
      f'{test_args}{cc_arg} -P ,{{data_port}} -o {selectors}'
  )


def _MeanField(rows, field):
  if not rows:
    return 0.0
  return sum(row.get(field, 0.0) for row in rows) / len(rows)


def _ParseFloat(value):
  if value is None:
    return 0.0
  value = value.strip()
  if not value:
    return 0.0
  return float(value)


def _ParseInt(value):
  if value is None:
    return 0
  value = value.strip()
  if not value:
    return 0
  return int(float(value))


def ParseNetperfRow(stdout):
  """Parses one netperf OMNI CSV output into a NetperfRow."""
  lines = [line for line in stdout.splitlines() if line.strip()]
  header_index = None
  for index, line in enumerate(lines):
    if line.startswith('Throughput,'):
      header_index = index
      break
  if header_index is None:
    raise errors.Benchmarks.RunError(
        f'Unable to find netperf CSV header in output: {stdout!r}'
    )
  reader = csv.DictReader(io.StringIO('\n'.join(lines[header_index:])))
  try:
    row = next(reader)
  except StopIteration as exc:
    raise errors.Benchmarks.RunError(
        f'Missing netperf CSV data row in output: {stdout!r}'
    ) from exc
  units = (row.get('Throughput Units') or '').strip()
  throughput = _ParseFloat(row.get('Throughput'))
  throughput_mbps = 0.0
  transactions_per_second = 0.0
  if units == '10^6bits/s':
    throughput_mbps = throughput
  elif units == '10^9bits/s':
    throughput_mbps = throughput * 1000.0
  elif units in ('Mbits/s', 'Mbits/sec'):
    throughput_mbps = throughput
  elif units in ('Trans/s', 'Transactions/s'):
    transactions_per_second = throughput
  else:
    raise errors.Benchmarks.RunError(
        f'Unsupported netperf throughput units {units!r} in: {stdout!r}'
    )
  return NetperfRow(
      throughput_mbps=throughput_mbps,
      transactions_per_second=transactions_per_second,
      elapsed_seconds=_ParseFloat(row.get('Elapsed Time (sec)')),
      bytes_sent=_ParseInt(row.get('Local Bytes Sent')),
      local_cpu_util=_ParseFloat(row.get('Local CPU Util %')),
      remote_cpu_util=_ParseFloat(row.get('Remote CPU Util %')),
      local_cpu_user=_ParseFloat(row.get('Local CPU User %')),
      local_cpu_system=_ParseFloat(row.get('Local CPU System %')),
      remote_cpu_user=_ParseFloat(row.get('Remote CPU User %')),
      remote_cpu_system=_ParseFloat(row.get('Remote CPU System %')),
      p50_latency_us=_ParseFloat(
          row.get('50th Percentile Latency Microseconds')
      ),
      p90_latency_us=_ParseFloat(
          row.get('90th Percentile Latency Microseconds')
      ),
      p99_latency_us=_ParseFloat(
          row.get('99th Percentile Latency Microseconds')
      ),
      min_latency_us=_ParseFloat(row.get('Minimum Latency Microseconds')),
      max_latency_us=_ParseFloat(row.get('Maximum Latency Microseconds')),
      local_congestion_control=(
          row.get('Local Congestion Control Algorithm') or ''
      ).strip(),
      remote_congestion_control=(
          row.get('Remote Congestion Control Algorithm') or ''
      ).strip(),
  )


def ParseNetperfScriptOutput(stdout):
  """Parses output from netperf_test.py into a list of NetperfRow."""
  try:
    payload = json.loads(stdout)
  except json.JSONDecodeError as exc:
    raise errors.Benchmarks.RunError(
        f'Unable to parse netperf_test.py JSON output: {stdout!r}'
    ) from exc
  if not isinstance(payload, list) or len(payload) < 3:
    raise errors.Benchmarks.RunError(
        f'Unexpected netperf_test.py output: {stdout!r}'
    )
  stdouts = payload[0]
  stderrs = payload[1]
  return_codes = payload[2]
  rows = []
  for index, (row_stdout, row_stderr, return_code) in enumerate(
      zip(stdouts, stderrs, return_codes)
  ):
    if return_code != 0:
      raise errors.Benchmarks.RunError(
          f'netperf process {index} failed with code {return_code}: '
          f'{row_stderr}'
      )
    rows.append(ParseNetperfRow(row_stdout))
  if not rows:
    raise errors.Benchmarks.RunError('netperf produced no results.')
  return rows


def ParseQuicResult(stdout, role):
  """Parses and validates JSON output from the QUIC harness."""
  try:
    result = json.loads(stdout)
  except json.JSONDecodeError as exc:
    raise errors.Benchmarks.RunError(
        f'Unable to parse QUIC {role} JSON output: {stdout!r}'
    ) from exc
  if result.get('status') != 'ok':
    raise errors.Benchmarks.RunError(
        f'QUIC {role} failed: {result.get("error", result)}'
    )
  return result


def _CleanupRemoteFiles(vm, paths):
  if not paths:
    return
  vm.RemoteCommand('rm -f ' + ' '.join(paths), ignore_failure=True)


def _WaitForFile(vm, path, timeout_seconds, description):
  deadline = time.monotonic() + timeout_seconds
  while time.monotonic() < deadline:
    if vm.TryRemoteCommand(f'test -f {path}'):
      return
    time.sleep(0.2)
  raise errors.Benchmarks.RunError(
      f'Timed out after {timeout_seconds}s waiting for {description} on '
      f'{vm.name}: {path}'
  )


def _SnapshotCpu(vm):
  return time.monotonic(), GetProcStat(vm)


def _RunQuicTrial(
    client_vm,
    server_vm,
    duration_seconds,
    tag,
    client_clk,
    server_clk,
    congestion_control=None,
):
  """Runs one QUIC trial and returns a Measurement."""
  congestion_control = congestion_control or _QUIC_CONGESTION_CONTROL.value
  timeout_seconds = int(duration_seconds + 30)
  server_json = posixpath.join(vm_util.VM_TMP_DIR, f'quic_server_{tag}.json')
  server_ready = posixpath.join(vm_util.VM_TMP_DIR, f'quic_server_{tag}.ready')
  server_log = posixpath.join(vm_util.VM_TMP_DIR, f'quic_server_{tag}.log')
  client_json = posixpath.join(vm_util.VM_TMP_DIR, f'quic_client_{tag}.json')
  server_pcap = posixpath.join(vm_util.VM_TMP_DIR, f'quic_server_{tag}.pcap')
  server_pcap_log = posixpath.join(
      vm_util.VM_TMP_DIR, f'quic_server_{tag}.pcap.log'
  )
  client_pcap = posixpath.join(vm_util.VM_TMP_DIR, f'quic_client_{tag}.pcap')
  client_pcap_log = posixpath.join(
      vm_util.VM_TMP_DIR, f'quic_client_{tag}.pcap.log'
  )
  cert_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'cert.pem')
  key_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'key.pem')

  server_cmd = BuildQuicServerCommand(
      port=_QUIC_PORT.value,
      cert_file=cert_file,
      key_file=key_file,
      connections=_QUIC_CONNECTIONS.value,
      streams=_QuicStreamsPerConnection(),
      workload=_WORKLOAD.value,
      request_bytes=_REQUEST_BYTES.value,
      socket_buffer_bytes=_QUIC_SOCKET_BUFFER_BYTES.value,
      congestion_control=congestion_control,
      quic_version=_QUIC_VERSION.value,
      affinity_prefix=BuildServerAffinityPrefix(),
      timeout_seconds=timeout_seconds,
      ready_file=server_ready,
      output_file=server_json,
      log_file=server_log,
  )
  client_cmd = BuildQuicClientCommand(
      server_ip=server_vm.internal_ip,
      port=_QUIC_PORT.value,
      connections=_QUIC_CONNECTIONS.value,
      streams=_QuicStreamsPerConnection(),
      workload=_WORKLOAD.value,
      request_bytes=_REQUEST_BYTES.value,
      socket_buffer_bytes=_QUIC_SOCKET_BUFFER_BYTES.value,
      rate_mbps=_QUIC_RATE_MBPS.value,
      congestion_control=congestion_control,
      quic_version=_QUIC_VERSION.value,
      affinity_prefix=BuildClientAffinityPrefix(),
      duration_seconds=duration_seconds,
      timeout_seconds=timeout_seconds,
      output_file=client_json,
  )

  server_pid = ''
  server_pcap_pid = ''
  client_pcap_pid = ''
  try:
    stdout, _ = server_vm.RemoteCommand(server_cmd)
    server_pid = stdout.strip().splitlines()[-1] if stdout.strip() else ''
    _WaitForFile(
        server_vm,
        server_ready,
        timeout_seconds=30,
        description='QUIC ready file',
    )
    if _PCAP.value:
      server_pcap_pid = StartPcapCapture(
          server_vm, client_vm.internal_ip, server_pcap, server_pcap_log
      )
      client_pcap_pid = StartPcapCapture(
          client_vm, server_vm.internal_ip, client_pcap, client_pcap_log
      )

    server_start_wall, server_start_stat = _SnapshotCpu(server_vm)
    client_start_wall, client_start_stat = _SnapshotCpu(client_vm)
    client_vm.RemoteCommand(client_cmd, timeout=int(duration_seconds + 90))
    client_end_wall, client_end_stat = _SnapshotCpu(client_vm)
    _WaitForFile(
        server_vm,
        server_json,
        timeout_seconds=int(duration_seconds + 60),
        description='QUIC server result',
    )
    server_end_wall, server_end_stat = _SnapshotCpu(server_vm)

    client_stdout, _ = client_vm.RemoteCommand(f'cat {client_json}')
    server_stdout, _ = server_vm.RemoteCommand(f'cat {server_json}')
    client_result = ParseQuicResult(client_stdout, 'client')
    server_result = ParseQuicResult(server_stdout, 'server')
    if _PCAP.value:
      StopPcapCapture(server_vm, server_pcap_pid)
      server_pcap_pid = ''
      StopPcapCapture(client_vm, client_pcap_pid)
      client_pcap_pid = ''
      server_vm.RemoteCommand(
          f'sudo chmod 644 {server_pcap}', ignore_failure=True
      )
      client_vm.RemoteCommand(
          f'sudo chmod 644 {client_pcap}', ignore_failure=True
      )
      local_dir = vm_util.GetTempDir()
      server_vm.PullFile(local_dir, server_pcap)
      client_vm.PullFile(local_dir, client_pcap)
  except Exception:
    log_stdout, _ = server_vm.RemoteCommand(
        f'cat {server_log}', ignore_failure=True
    )
    if log_stdout:
      logging.error('QUIC server log for %s:\n%s', tag, log_stdout)
    raise
  finally:
    if server_pcap_pid:
      StopPcapCapture(server_vm, server_pcap_pid)
    if client_pcap_pid:
      StopPcapCapture(client_vm, client_pcap_pid)
    if server_pid:
      server_vm.RemoteCommand(f'kill -9 {server_pid}', ignore_failure=True)
    _CleanupRemoteFiles(
        server_vm,
        [
            server_json,
            server_ready,
            server_log,
            server_pcap,
            server_pcap_log,
        ],
    )
    _CleanupRemoteFiles(client_vm, [client_json, client_pcap, client_pcap_log])

  client_bytes = int(client_result.get('bytes_sent', 0))
  server_bytes = int(server_result.get('bytes_received', 0))
  if client_bytes <= 0 or client_bytes != server_bytes:
    raise errors.Benchmarks.RunError(
        f'QUIC byte count mismatch for {tag}: client={client_bytes}, '
        f'server={server_bytes}'
    )
  if _WORKLOAD.value == 'rr':
    client_response_bytes = int(client_result.get('bytes_received', 0))
    server_response_bytes = int(server_result.get('bytes_sent', 0))
    if client_response_bytes <= 0 or (
        client_response_bytes != server_response_bytes
    ):
      raise errors.Benchmarks.RunError(
          f'QUIC RR response byte mismatch for {tag}: '
          f'client={client_response_bytes}, server={server_response_bytes}'
      )
    if int(client_result.get('requests_completed', 0)) <= 0:
      raise errors.Benchmarks.RunError(
          f'QUIC RR completed no requests for {tag}: {client_result}'
      )
  throughput = float(client_result.get('throughput_mbps', 0.0))
  if throughput <= 0:
    raise errors.Benchmarks.RunError(
        f'QUIC throughput was non-positive for {tag}: {client_result}'
    )
  elapsed = max(
      client_end_wall - client_start_wall,
      server_end_wall - server_start_wall,
  )
  return Measurement(
      transport='QUIC',
      throughput_mbps=throughput,
      delivered_bytes=client_bytes,
      elapsed_seconds=elapsed,
      client_cpu=ComputeCpuDelta(
          client_start_stat,
          client_end_stat,
          client_clk,
          client_end_wall - client_start_wall,
      ),
      server_cpu=ComputeCpuDelta(
          server_start_stat,
          server_end_stat,
          server_clk,
          server_end_wall - server_start_wall,
      ),
      native={'client': client_result, 'server': server_result},
  )


def _RunNetperfTrial(
    client_vm,
    server_vm,
    transport,
    duration_seconds,
    tag,
    client_clk,
    server_clk,
    tcp_congestion_control=None,
):
  """Runs one netperf TCP_STREAM or UDP_STREAM trial."""
  del tag
  tcp_congestion_control = (
      tcp_congestion_control or _NETPERF_TCP_CONGESTION_CONTROL.value
  )
  template = BuildNetperfCommandTemplate(
      transport=transport,
      server_ip=server_vm.internal_ip,
      duration_seconds=duration_seconds,
      tcp_send_size=_NETPERF_TCP_SEND_SIZE.value,
      udp_send_size=_NETPERF_UDP_SEND_SIZE.value,
      workload=_WORKLOAD.value,
      request_bytes=_REQUEST_BYTES.value,
      tcp_congestion_control=(
          tcp_congestion_control if transport == 'TCP' else ''
      ),
  )
  remote_cmd = (
      f'{BuildClientAffinityPrefix()}python3 {_NETPERF_SCRIPT_PATH} '
      f'--netperf_cmd="{template}" '
      f'--num_streams={_STREAMS.value} '
      f'--port_start={_NETPERF_PORT_START}'
  )
  server_start_wall, server_start_stat = _SnapshotCpu(server_vm)
  client_start_wall, client_start_stat = _SnapshotCpu(client_vm)
  stdout, _ = client_vm.RemoteCommand(
      remote_cmd, timeout=int(duration_seconds + 90)
  )
  client_end_wall, client_end_stat = _SnapshotCpu(client_vm)
  server_end_wall, server_end_stat = _SnapshotCpu(server_vm)

  rows = ParseNetperfScriptOutput(stdout)
  if transport == 'TCP':
    mismatched = [
        row
        for row in rows
        if (
            row.local_congestion_control
            and row.local_congestion_control != tcp_congestion_control
        )
        or (
            row.remote_congestion_control
            and row.remote_congestion_control != tcp_congestion_control
        )
    ]
    if mismatched:
      raise errors.Benchmarks.RunError(
          'netperf TCP congestion control mismatch for'
          f' {tcp_congestion_control}: {mismatched[0]}'
      )
  elapsed_from_rows = max((row.elapsed_seconds for row in rows), default=0.0)
  elapsed = max(
      elapsed_from_rows,
      client_end_wall - client_start_wall,
      server_end_wall - server_start_wall,
  )
  if _WORKLOAD.value == 'rr':
    transactions_per_second = sum(row.transactions_per_second for row in rows)
    if transactions_per_second <= 0:
      raise errors.Benchmarks.RunError(
          f'netperf {transport} RR transaction rate was non-positive: {rows}'
      )
    throughput = transactions_per_second * _REQUEST_BYTES.value * 8.0 / 1e6
    delivered_bytes = sum(row.bytes_sent for row in rows)
    if delivered_bytes <= 0:
      delivered_bytes = int(
          transactions_per_second * elapsed * _REQUEST_BYTES.value
      )
  else:
    throughput = sum(row.throughput_mbps for row in rows)
    delivered_bytes = sum(row.bytes_sent for row in rows)
    if delivered_bytes <= 0:
      delivered_bytes = int(throughput * 1e6 * elapsed / 8.0)
    if throughput <= 0:
      raise errors.Benchmarks.RunError(
          f'netperf {transport} throughput was non-positive: {rows}'
      )
  return Measurement(
      transport=transport,
      throughput_mbps=throughput,
      delivered_bytes=delivered_bytes,
      elapsed_seconds=elapsed,
      client_cpu=ComputeCpuDelta(
          client_start_stat,
          client_end_stat,
          client_clk,
          client_end_wall - client_start_wall,
      ),
      server_cpu=ComputeCpuDelta(
          server_start_stat,
          server_end_stat,
          server_clk,
          server_end_wall - server_start_wall,
      ),
      native={
          'rows': [dataclasses.asdict(row) for row in rows],
          'congestion_control': (
              tcp_congestion_control if transport == 'TCP' else ''
          ),
      },
  )


def _RunMeasurement(
    client_vm,
    server_vm,
    transport,
    duration_seconds,
    tag,
    client_clk,
    server_clk,
    quic_congestion_control=None,
    tcp_congestion_control=None,
):
  """Runs one trial for the selected transport."""
  if transport == 'QUIC':
    return _RunQuicTrial(
        client_vm,
        server_vm,
        duration_seconds,
        tag,
        client_clk,
        server_clk,
        congestion_control=quic_congestion_control,
    )
  if transport in ('TCP', 'UDP'):
    return _RunNetperfTrial(
        client_vm,
        server_vm,
        transport,
        duration_seconds,
        tag,
        client_clk,
        server_clk,
        tcp_congestion_control=tcp_congestion_control,
    )
  raise ValueError(f'Unsupported transport: {transport}')


def _BuildSamples(measurement, trial):
  """Converts a Measurement into PerfKitBenchmarker samples."""
  netem_spec = GetNetemSpec()
  metadata = {
      'transport': measurement.transport,
      'trial': trial,
      'workload': _WORKLOAD.value,
      'duration_seconds': _DURATION.value,
      'warmup_seconds': _WARMUP_DURATION.value,
      'elapsed_seconds': measurement.elapsed_seconds,
      'streams': _STREAMS.value,
      'quiche_commit': quiche.QUICHE_COMMIT,
      'netperf_commit': netperf.NETPERF_COMMIT,
      'cpu_pinning': _CPU_PINNING.value,
      'client_cpu_list': _CLIENT_CPU_LIST.value or None,
      'server_cpu_list': _SERVER_CPU_LIST.value or None,
      'numa_node': _NUMA_NODE.value,
      'netem_spec': netem_spec or None,
      'netem_direction': _NETEM_DIRECTION.value if netem_spec else None,
      'pcap': _PCAP.value,
  }
  if _WORKLOAD.value == 'rr':
    metadata['request_bytes'] = _REQUEST_BYTES.value
  if measurement.transport == 'QUIC':
    client = measurement.native['client']
    metadata.update({
        'implementation': 'QUICHE',
        'quic_version': client.get('quic_version', 'RFCv1'),
        'requested_quic_version': _QUIC_VERSION.value,
        'congestion_control': client.get(
            'congestion_control', _QUIC_CONGESTION_CONTROL.value
        ),
        'quic_connections': _QUIC_CONNECTIONS.value,
        'quic_streams_per_connection': _QuicStreamsPerConnection(),
        'total_quic_streams': (
            _QUIC_CONNECTIONS.value * _QuicStreamsPerConnection()
        ),
        'chunk_bytes': _QUIC_CHUNK_BYTES.value,
        'max_packet_size': _MAX_PACKET_SIZE.value,
        'stream_window_bytes': _STREAM_WINDOW_BYTES.value,
        'connection_window_bytes': _CONNECTION_WINDOW_BYTES.value,
        'socket_buffer_requested_bytes': _QUIC_SOCKET_BUFFER_BYTES.value,
        'socket_buffer_effective_receive_bytes': client.get(
            'socket_buffer_effective_receive_bytes'
        ),
        'socket_buffer_effective_send_bytes': client.get(
            'socket_buffer_effective_send_bytes'
        ),
        'rate_mbps': _QUIC_RATE_MBPS.value,
    })
  else:
    netperf_test = f'{measurement.transport}_{_WORKLOAD.value.upper()}'
    metadata.update({
        'implementation': 'netperf',
        'netperf_test': netperf_test,
    })
    if _WORKLOAD.value == 'rr':
      metadata['netperf_request_bytes'] = _REQUEST_BYTES.value
    elif measurement.transport == 'TCP':
      metadata['netperf_tcp_send_size'] = _NETPERF_TCP_SEND_SIZE.value
    else:
      metadata['netperf_udp_send_size'] = _NETPERF_UDP_SEND_SIZE.value
    if measurement.transport == 'TCP':
      metadata['netperf_tcp_congestion_control'] = measurement.native.get(
          'congestion_control', _NETPERF_TCP_CONGESTION_CONTROL.value
      )
    metadata['netperf_per_process_cpu'] = measurement.native['rows']
  client_cpu = measurement.client_cpu
  server_cpu = measurement.server_cpu
  combined_cpu_seconds = client_cpu.used_seconds + server_cpu.used_seconds
  gib = measurement.delivered_bytes / (1024.0**3)
  cpu_per_gib = combined_cpu_seconds / gib if gib > 0 else 0.0
  samples = [
      sample.Sample(
          'payload_throughput',
          measurement.throughput_mbps,
          'Mbits/sec',
          metadata,
      ),
      sample.Sample(
          'payload_bytes', measurement.delivered_bytes, 'bytes', metadata
      ),
      sample.Sample(
          'client_cpu_seconds', client_cpu.used_seconds, 'seconds', metadata
      ),
      sample.Sample(
          'server_cpu_seconds', server_cpu.used_seconds, 'seconds', metadata
      ),
      sample.Sample(
          'combined_cpu_seconds', combined_cpu_seconds, 'seconds', metadata
      ),
      sample.Sample(
          'combined_cpu_seconds_per_gib',
          cpu_per_gib,
          'seconds/GiB',
          metadata,
      ),
      sample.Sample(
          'client_cpu_utilization',
          client_cpu.utilization_percent,
          '%',
          metadata,
      ),
      sample.Sample(
          'server_cpu_utilization',
          server_cpu.utilization_percent,
          '%',
          metadata,
      ),
      sample.Sample(
          'client_softirq_seconds',
          client_cpu.softirq_seconds,
          'seconds',
          metadata,
      ),
      sample.Sample(
          'server_softirq_seconds',
          server_cpu.softirq_seconds,
          'seconds',
          metadata,
      ),
      sample.Sample(
          'client_cpu_user_seconds',
          client_cpu.user_seconds,
          'seconds',
          metadata,
      ),
      sample.Sample(
          'client_cpu_system_seconds',
          client_cpu.system_seconds,
          'seconds',
          metadata,
      ),
      sample.Sample(
          'server_cpu_user_seconds',
          server_cpu.user_seconds,
          'seconds',
          metadata,
      ),
      sample.Sample(
          'server_cpu_system_seconds',
          server_cpu.system_seconds,
          'seconds',
          metadata,
      ),
      sample.Sample(
          'client_irq_seconds', client_cpu.irq_seconds, 'seconds', metadata
      ),
      sample.Sample(
          'server_irq_seconds', server_cpu.irq_seconds, 'seconds', metadata
      ),
      sample.Sample(
          'client_steal_seconds',
          client_cpu.steal_seconds,
          'seconds',
          metadata,
      ),
      sample.Sample(
          'server_steal_seconds',
          server_cpu.steal_seconds,
          'seconds',
          metadata,
      ),
  ]
  if measurement.transport == 'QUIC':
    client = measurement.native['client']
    server = measurement.native['server']
    quic_stats = client.get('quic', {})
    samples.extend([
        sample.Sample(
            'quic_client_process_cpu_seconds',
            float(client.get('cpu', {}).get('transfer_total_seconds', 0.0)),
            'seconds',
            metadata,
        ),
        sample.Sample(
            'quic_server_process_cpu_seconds',
            float(server.get('cpu', {}).get('transfer_total_seconds', 0.0)),
            'seconds',
            metadata,
        ),
        sample.Sample(
            'handshake_latency',
            float(client.get('handshake_seconds', 0.0)) * 1000.0,
            'ms',
            metadata,
        ),
        sample.Sample(
            'quic_packets_retransmitted',
            float(quic_stats.get('packets_retransmitted', 0)),
            'packets',
            metadata,
        ),
        sample.Sample(
            'quic_packets_lost',
            float(quic_stats.get('packets_lost', 0)),
            'packets',
            metadata,
        ),
        sample.Sample(
            'quic_srtt',
            float(quic_stats.get('srtt_us', 0)) / 1000.0,
            'ms',
            metadata,
        ),
    ])
    if _WORKLOAD.value == 'rr':
      samples.extend([
          sample.Sample(
              'rr_requests_completed',
              float(client.get('requests_completed', 0)),
              'requests',
              metadata,
          ),
          sample.Sample(
              'rr_requests_per_second',
              float(client.get('requests_per_second', 0.0)),
              'requests/sec',
              metadata,
          ),
          sample.Sample(
              'rr_latency_mean',
              float(client.get('latency_mean_seconds', 0.0)) * 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_min',
              float(client.get('latency_min_seconds', 0.0)) * 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_p50',
              float(client.get('latency_p50_seconds', 0.0)) * 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_p90',
              float(client.get('latency_p90_seconds', 0.0)) * 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_p99',
              float(client.get('latency_p99_seconds', 0.0)) * 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_max',
              float(client.get('latency_max_seconds', 0.0)) * 1000.0,
              'ms',
              metadata,
          ),
      ])
    if _QUIC_RATE_MBPS.value > 0:
      target = float(_QUIC_RATE_MBPS.value)
      error_percent = abs(measurement.throughput_mbps - target) / target * 100.0
      samples.extend([
          sample.Sample('target_throughput', target, 'Mbits/sec', metadata),
          sample.Sample('pacing_error_percent', error_percent, '%', metadata),
      ])
  else:
    rows = measurement.native['rows']
    # Netperf's LOCAL/REMOTE CPU utilization fields report the same
    # whole-system utilization in every parallel process output, so aggregate
    # with the mean rather than a sum.
    row_count = max(1, len(rows))
    samples.extend([
        sample.Sample(
            'netperf_local_cpu_utilization',
            sum(row['local_cpu_util'] for row in rows) / row_count,
            '%',
            metadata,
        ),
        sample.Sample(
            'netperf_remote_cpu_utilization',
            sum(row['remote_cpu_util'] for row in rows) / row_count,
            '%',
            metadata,
        ),
    ])
    if _WORKLOAD.value == 'rr':
      samples.extend([
          sample.Sample(
              'rr_requests_per_second',
              sum(row.get('transactions_per_second', 0.0) for row in rows),
              'requests/sec',
              metadata,
          ),
          sample.Sample(
              'rr_latency_p50',
              _MeanField(rows, 'p50_latency_us') / 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_p90',
              _MeanField(rows, 'p90_latency_us') / 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_p99',
              _MeanField(rows, 'p99_latency_us') / 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_min',
              _MeanField(rows, 'min_latency_us') / 1000.0,
              'ms',
              metadata,
          ),
          sample.Sample(
              'rr_latency_max',
              _MeanField(rows, 'max_latency_us') / 1000.0,
              'ms',
              metadata,
          ),
      ])
  return samples


def Prepare(benchmark_spec):
  """Installs QUICHE/netperf, prepares certificates, and starts netservers."""
  client_vm = benchmark_spec.vm_groups['client'][0]
  server_vm = benchmark_spec.vm_groups['server'][0]
  benchmark_spec.always_call_cleanup = True
  try:
    BuildClientAffinityPrefix()
    BuildServerAffinityPrefix()
    netem_spec = GetNetemSpec()
  except ValueError as exc:
    raise errors.Benchmarks.PrepareException(str(exc)) from exc

  # Build QUICHE once on the server and copy the binary to the client.
  server_vm.Install('quiche')
  quiche.PrepareClientVM(client_vm)
  server_vm.MoveFile(
      client_vm, quiche.QUICHE_BENCH_PATH, quiche.QUICHE_BENCH_PATH
  )
  client_vm.RemoteCommand(f'chmod +x {quiche.QUICHE_BENCH_PATH}')

  background_tasks.RunThreaded(
      lambda vm: vm.Install('netperf'), [client_vm, server_vm]
  )
  extra_packages = []
  if _NUMA_NODE.value is not None:
    extra_packages.append('numactl')
  if _PCAP.value:
    extra_packages.append('tcpdump')
  if netem_spec:
    extra_packages.append('iproute2')
  if extra_packages:
    package_list = ' '.join(extra_packages)
    background_tasks.RunThreaded(
        lambda vm: vm.InstallPackages(package_list), [client_vm, server_vm]
    )
  server_vm.RemoteCommand(f'mkdir -p {vm_util.VM_TMP_DIR}')
  client_vm.RemoteCommand(f'mkdir -p {vm_util.VM_TMP_DIR}')
  client_vm.PushFile(
      data.ResourcePath(_NETPERF_DATA_SCRIPT), _NETPERF_SCRIPT_PATH
  )
  client_vm.RemoteCommand(f'chmod +x {_NETPERF_SCRIPT_PATH}')

  # Generate a self-signed certificate for the QUIC benchmark server.
  cert_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'cert.pem')
  key_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'key.pem')
  server_vm.RemoteCommand(
      'openssl req -x509 -newkey rsa:2048 -nodes -days 1 '
      f'-keyout {key_file} -out {cert_file} '
      f'-subj "/CN={_QUIC_SERVER_NAME}" '
      f'-addext "subjectAltName=DNS:{_QUIC_SERVER_NAME}"'
  )
  server_vm.RemoteCommand(f'chmod 600 {key_file}')

  server_vm.AllowPort(_QUIC_PORT.value)
  max_port = _NETPERF_PORT_START + 2 * max(1, _STREAMS.value)
  server_vm.AllowPort(_NETPERF_PORT_START, max_port)

  # Start one netserver per command port used by netperf_test.py.
  ports = range(
      _NETPERF_PORT_START,
      _NETPERF_PORT_START + 2 * max(1, _STREAMS.value),
      2,
  )
  if any(cc == 'bbr' for cc in _GetNetperfTcpCongestionControls()):
    for vm in (client_vm, server_vm):
      vm.RemoteCommand(
          'sudo modprobe tcp_bbr 2>/dev/null || true', ignore_failure=True
      )
  server_affinity = BuildServerAffinityPrefix()
  start_cmds = ' '.join(
      f'nohup {server_affinity}{netperf.NETSERVER_PATH} -p {port} '
      f'> {vm_util.VM_TMP_DIR}/netserver_{port}.log 2>&1 < /dev/null &'
      for port in ports
  )
  server_vm.RemoteCommand(start_cmds + ' sleep 1')


def Run(benchmark_spec):
  """Runs QUIC and netperf TCP/UDP trials and emits PKB samples."""
  client_vm = benchmark_spec.vm_groups['client'][0]
  server_vm = benchmark_spec.vm_groups['server'][0]
  transports = [transport.strip().upper() for transport in _TRANSPORTS.value]
  variants = _BuildTransportVariants(transports)
  client_clk = GetClkTck(client_vm)
  server_clk = GetClkTck(server_vm)

  ApplyNetemImpairment(client_vm, server_vm)
  samples = []
  if _WARMUP_DURATION.value > 0:
    for variant in variants:
      logging.info(
          'Running %s warmup for %ss', variant.label, _WARMUP_DURATION.value
      )
      _RunMeasurement(
          client_vm,
          server_vm,
          variant.transport,
          _WARMUP_DURATION.value,
          f'warmup_{variant.label}',
          client_clk,
          server_clk,
          quic_congestion_control=variant.quic_congestion_control,
          tcp_congestion_control=variant.tcp_congestion_control,
      )

  for trial in range(_TRIALS.value):
    order = variants if trial % 2 == 0 else list(reversed(variants))
    for variant in order:
      logging.info(
          'Running %s trial %d/%d for %ss',
          variant.label,
          trial + 1,
          _TRIALS.value,
          _DURATION.value,
      )
      measurement = _RunMeasurement(
          client_vm,
          server_vm,
          variant.transport,
          _DURATION.value,
          f'{variant.label}_{trial}',
          client_clk,
          server_clk,
          quic_congestion_control=variant.quic_congestion_control,
          tcp_congestion_control=variant.tcp_congestion_control,
      )
      samples.extend(_BuildSamples(measurement, trial))
  return samples


def Cleanup(benchmark_spec):
  """Stops processes, restores netem, and removes temporary files."""
  client_vm = benchmark_spec.vm_groups['client'][0]
  server_vm = benchmark_spec.vm_groups['server'][0]
  try:
    configured_netem = bool(GetNetemSpec())
  except ValueError:
    configured_netem = False
  if configured_netem:
    RemoveNetem(client_vm)
    RemoveNetem(server_vm)
  if _PCAP.value:
    for vm in (client_vm, server_vm):
      vm.RemoteCommand('sudo pkill -INT -x tcpdump', ignore_failure=True)
      vm.RemoteCommand('sudo pkill -9 -x tcpdump', ignore_failure=True)
  server_vm.RemoteCommand('sudo pkill -x netserver', ignore_failure=True)
  server_vm.RemoteCommand('pkill -x quic_bench', ignore_failure=True)
  server_vm.RemoteCommand(
      f'rm -f {vm_util.VM_TMP_DIR}/quic_server_* '
      f'{vm_util.VM_TMP_DIR}/netserver_*.log',
      ignore_failure=True,
  )
  client_vm.RemoteCommand(
      f'rm -f {vm_util.VM_TMP_DIR}/quic_client_* {_NETPERF_SCRIPT_PATH}',
      ignore_failure=True,
  )
