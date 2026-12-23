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
"""Benchmarks raw QUIC handshake, resumption, and 0-RTT establishment."""

import dataclasses
import logging
import posixpath
import time

from absl import flags
from perfkitbenchmarker import configs
from perfkitbenchmarker import errors
from perfkitbenchmarker import sample
from perfkitbenchmarker import vm_util
from perfkitbenchmarker.linux_benchmarks import quic_transport_benchmark as qt
from perfkitbenchmarker.linux_packages import quiche

FLAGS = flags.FLAGS

BENCHMARK_NAME = 'quic_handshake'

BENCHMARK_CONFIG = """
quic_handshake:
  description: >
    Measure raw QUIC cold handshake, session resumption, and 0-RTT latency
    with the pinned QUICHE harness.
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

_MODE_CHOICES = ('cold', 'resumed', '0rtt')

_MODES = flags.DEFINE_list(
    'quic_handshake_modes',
    ['cold', 'resumed', '0rtt'],
    'Handshake modes to benchmark: cold, resumed, and/or 0rtt.',
)
_QUIC_VERSION = flags.DEFINE_enum(
    'quic_handshake_quic_version',
    'v1',
    ['v1', 'v2'],
    'QUIC version to use: v1 (RFC 9000) or v2 (RFC 9369).',
)
_ITERATIONS = flags.DEFINE_integer(
    'quic_handshake_iterations',
    20,
    'Measured handshakes per mode per trial.',
    lower_bound=1,
)
_PAYLOAD_BYTES = flags.DEFINE_integer(
    'quic_handshake_payload_bytes',
    64,
    'Payload bytes sent on one stream per handshake connection.',
    lower_bound=1,
)
_TRIALS = flags.DEFINE_integer(
    'quic_handshake_trials',
    3,
    'Number of timed trials per handshake mode.',
    lower_bound=1,
)
_PORT = flags.DEFINE_integer(
    'quic_handshake_port',
    4434,
    'UDP port used by the QUIC handshake server.',
    lower_bound=1,
    upper_bound=65535,
)
_SOCKET_BUFFER_BYTES = flags.DEFINE_integer(
    'quic_handshake_socket_buffer_bytes',
    1024 * 1024,
    'Requested QUIC UDP send/receive socket buffer size in bytes.',
    lower_bound=1,
)
_TIMEOUT_SECONDS = flags.DEFINE_integer(
    'quic_handshake_timeout_seconds',
    120,
    'Harness timeout in seconds for each handshake trial.',
    lower_bound=1,
)

flags.register_validator(
    'quic_handshake_modes',
    lambda values: bool(values)
    and set(value.strip().lower() for value in values).issubset(_MODE_CHOICES),
    message='quic_handshake_modes must contain cold, resumed, and/or 0rtt.',
)

_QUIC_SERVER_NAME = 'quic-bench.test'
_QUIC_ALPN = 'quic-bench/1'


def GetConfig(user_config):
  return configs.LoadConfig(BENCHMARK_CONFIG, user_config, BENCHMARK_NAME)


@dataclasses.dataclass
class HandshakeMeasurement:
  """One handshake trial before conversion to PKB samples."""

  mode: str
  iterations: int
  elapsed_seconds: float
  client_cpu: qt.CpuDelta
  server_cpu: qt.CpuDelta
  client_result: dict
  server_result: dict


def _TotalConnections(mode, iterations):
  return iterations + (0 if mode == 'cold' else 1)


def BuildHandshakeServerCommand(
    port,
    cert_file,
    key_file,
    mode,
    iterations,
    payload_bytes,
    socket_buffer_bytes,
    timeout_seconds,
    ready_file,
    output_file,
    log_file,
    binary_path=None,
    quic_version='v1',
):
  """Builds the shell command that starts the handshake server."""
  binary = binary_path or quiche.QUICHE_BENCH_PATH
  return (
      f'rm -f {ready_file} {output_file}; '
      f'nohup {binary} --host=0.0.0.0 --port={port} '
      f'--cert_file={cert_file} --key_file={key_file} '
      '--workload=handshake '
      f'--handshake_mode={mode} --handshake_iterations={iterations} '
      f'--handshake_payload_bytes={payload_bytes} '
      f'--socket_buffer_bytes={socket_buffer_bytes} '
      f'--quic_version={quic_version} '
      f'--timeout_seconds={timeout_seconds} '
      '--server_grace_seconds=0.5 '
      f'--ready_file={ready_file} --output={output_file} '
      f'server > {log_file} 2>&1 < /dev/null & echo $!'
  )


def BuildHandshakeClientCommand(
    server_ip,
    port,
    mode,
    iterations,
    payload_bytes,
    socket_buffer_bytes,
    timeout_seconds,
    output_file,
    binary_path=None,
    quic_version='v1',
):
  """Builds the QUIC handshake client command."""
  binary = binary_path or quiche.QUICHE_BENCH_PATH
  return (
      f'rm -f {output_file}; '
      f'{binary} --host={server_ip} --port={port} '
      f'--server_name={_QUIC_SERVER_NAME} --alpn={_QUIC_ALPN} '
      '--workload=handshake '
      f'--handshake_mode={mode} --handshake_iterations={iterations} '
      f'--handshake_payload_bytes={payload_bytes} '
      f'--socket_buffer_bytes={socket_buffer_bytes} '
      f'--quic_version={quic_version} '
      f'--timeout_seconds={timeout_seconds} '
      f'--output={output_file} client'
  )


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
  return time.monotonic(), qt.GetProcStat(vm)


def _RunHandshakeTrial(
    client_vm,
    server_vm,
    mode,
    iterations,
    tag,
    client_clk,
    server_clk,
):
  """Runs one handshake mode trial and returns a HandshakeMeasurement."""
  timeout_seconds = _TIMEOUT_SECONDS.value
  total_connections = _TotalConnections(mode, iterations)
  server_json = posixpath.join(
      vm_util.VM_TMP_DIR, f'quic_handshake_server_{tag}.json'
  )
  server_ready = posixpath.join(
      vm_util.VM_TMP_DIR, f'quic_handshake_server_{tag}.ready'
  )
  server_log = posixpath.join(
      vm_util.VM_TMP_DIR, f'quic_handshake_server_{tag}.log'
  )
  client_json = posixpath.join(
      vm_util.VM_TMP_DIR, f'quic_handshake_client_{tag}.json'
  )
  cert_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'cert.pem')
  key_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'key.pem')

  server_cmd = BuildHandshakeServerCommand(
      port=_PORT.value,
      cert_file=cert_file,
      key_file=key_file,
      mode=mode,
      iterations=iterations,
      payload_bytes=_PAYLOAD_BYTES.value,
      socket_buffer_bytes=_SOCKET_BUFFER_BYTES.value,
      quic_version=_QUIC_VERSION.value,
      timeout_seconds=timeout_seconds,
      ready_file=server_ready,
      output_file=server_json,
      log_file=server_log,
  )
  client_cmd = BuildHandshakeClientCommand(
      server_ip=server_vm.internal_ip,
      port=_PORT.value,
      mode=mode,
      iterations=iterations,
      payload_bytes=_PAYLOAD_BYTES.value,
      socket_buffer_bytes=_SOCKET_BUFFER_BYTES.value,
      quic_version=_QUIC_VERSION.value,
      timeout_seconds=timeout_seconds,
      output_file=client_json,
  )

  server_pid = ''
  try:
    stdout, _ = server_vm.RemoteCommand(server_cmd)
    server_pid = stdout.strip().splitlines()[-1] if stdout.strip() else ''
    _WaitForFile(server_vm, server_ready, 30, 'handshake ready file')

    server_start_wall, server_start_stat = _SnapshotCpu(server_vm)
    client_start_wall, client_start_stat = _SnapshotCpu(client_vm)
    client_vm.RemoteCommand(client_cmd, timeout=timeout_seconds + 60)
    client_end_wall, client_end_stat = _SnapshotCpu(client_vm)
    _WaitForFile(
        server_vm,
        server_json,
        timeout_seconds=timeout_seconds + 30,
        description='handshake server result',
    )
    server_end_wall, server_end_stat = _SnapshotCpu(server_vm)

    client_stdout, _ = client_vm.RemoteCommand(f'cat {client_json}')
    server_stdout, _ = server_vm.RemoteCommand(f'cat {server_json}')
    client_result = qt.ParseQuicResult(client_stdout, 'client')
    server_result = qt.ParseQuicResult(server_stdout, 'server')
  except Exception:
    log_stdout, _ = server_vm.RemoteCommand(
        f'cat {server_log}', ignore_failure=True
    )
    if log_stdout:
      logging.error('QUIC handshake server log for %s:\n%s', tag, log_stdout)
    raise
  finally:
    if server_pid:
      server_vm.RemoteCommand(f'kill -9 {server_pid}', ignore_failure=True)
    _CleanupRemoteFiles(server_vm, [server_json, server_ready, server_log])
    _CleanupRemoteFiles(client_vm, [client_json])

  if int(client_result.get('handshake_count', 0)) != iterations:
    raise errors.Benchmarks.RunError(
        f'Handshake count mismatch for {tag}: expected {iterations}, '
        f'got {client_result.get("handshake_count")}'
    )
  if int(server_result.get('finished_streams', -1)) != total_connections:
    raise errors.Benchmarks.RunError(
        f'Server handshake stream count mismatch for {tag}: expected '
        f'{total_connections}, got {server_result.get("finished_streams")}'
    )
  client_bytes = int(client_result.get('bytes_sent', 0))
  server_bytes = int(server_result.get('bytes_received', 0))
  if client_bytes != server_bytes or client_bytes <= 0:
    raise errors.Benchmarks.RunError(
        f'Handshake payload byte mismatch for {tag}: client={client_bytes}, '
        f'server={server_bytes}'
    )
  elapsed = max(
      client_end_wall - client_start_wall,
      server_end_wall - server_start_wall,
  )
  return HandshakeMeasurement(
      mode=mode,
      iterations=iterations,
      elapsed_seconds=elapsed,
      client_cpu=qt.ComputeCpuDelta(
          client_start_stat,
          client_end_stat,
          client_clk,
          client_end_wall - client_start_wall,
      ),
      server_cpu=qt.ComputeCpuDelta(
          server_start_stat,
          server_end_stat,
          server_clk,
          server_end_wall - server_start_wall,
      ),
      client_result=client_result,
      server_result=server_result,
  )


def _BuildSamples(measurement, trial):
  """Converts a HandshakeMeasurement into PKB samples."""
  client = measurement.client_result
  server = measurement.server_result
  metadata = {
      'transport': 'QUIC',
      'implementation': 'QUICHE',
      'workload': 'handshake',
      'handshake_mode': measurement.mode,
      'trial': trial,
      'iterations': measurement.iterations,
      'connections': client.get('connections'),
      'handshake_payload_bytes': _PAYLOAD_BYTES.value,
      'requested_quic_version': _QUIC_VERSION.value,
      'quic_version': client.get('quic_version', 'RFCv1'),
      'socket_buffer_requested_bytes': _SOCKET_BUFFER_BYTES.value,
      'socket_buffer_effective_receive_bytes': client.get(
          'socket_buffer_effective_receive_bytes'
      ),
      'socket_buffer_effective_send_bytes': client.get(
          'socket_buffer_effective_send_bytes'
      ),
      'quiche_commit': quiche.QUICHE_COMMIT,
      'elapsed_seconds': measurement.elapsed_seconds,
  }
  latency_metrics = [
      ('handshake_latency_mean', 'handshake_latency_mean_seconds'),
      ('handshake_latency_min', 'handshake_latency_min_seconds'),
      ('handshake_latency_p50', 'handshake_latency_p50_seconds'),
      ('handshake_latency_p90', 'handshake_latency_p90_seconds'),
      ('handshake_latency_p99', 'handshake_latency_p99_seconds'),
      ('handshake_latency_max', 'handshake_latency_max_seconds'),
  ]
  samples = []
  for metric, key in latency_metrics:
    samples.append(
        sample.Sample(
            metric, float(client.get(key, 0.0)) * 1000.0, 'ms', metadata
        )
    )
  early_attempted = int(client.get('early_data_attempted', 0))
  early_accepted = int(client.get('early_data_accepted', 0))
  samples.extend([
      sample.Sample(
          'early_data_attempted',
          float(early_attempted),
          'handshakes',
          metadata,
      ),
      sample.Sample(
          'early_data_accepted',
          float(early_accepted),
          'handshakes',
          metadata,
      ),
      sample.Sample(
          'early_data_accepted_rate',
          float(client.get('early_data_accepted_rate', 0.0)),
          '%',
          metadata,
      ),
      sample.Sample(
          'resumption_attempted',
          float(client.get('resumption_attempted', 0)),
          'handshakes',
          metadata,
      ),
      sample.Sample(
          'resumption_count',
          float(client.get('resumption_count', 0)),
          'handshakes',
          metadata,
      ),
  ])
  if early_attempted > 0:
    samples.extend([
        sample.Sample(
            'early_data_completion_mean',
            float(client.get('early_data_completion_mean_seconds', 0.0))
            * 1000.0,
            'ms',
            metadata,
        ),
        sample.Sample(
            'early_data_completion_p50',
            float(client.get('early_data_completion_p50_seconds', 0.0))
            * 1000.0,
            'ms',
            metadata,
        ),
        sample.Sample(
            'early_data_completion_p90',
            float(client.get('early_data_completion_p90_seconds', 0.0))
            * 1000.0,
            'ms',
            metadata,
        ),
        sample.Sample(
            'early_data_completion_p99',
            float(client.get('early_data_completion_p99_seconds', 0.0))
            * 1000.0,
            'ms',
            metadata,
        ),
    ])
  client_cpu = measurement.client_cpu
  server_cpu = measurement.server_cpu
  combined = client_cpu.used_seconds + server_cpu.used_seconds
  samples.extend([
      sample.Sample(
          'client_cpu_seconds', client_cpu.used_seconds, 'seconds', metadata
      ),
      sample.Sample(
          'server_cpu_seconds', server_cpu.used_seconds, 'seconds', metadata
      ),
      sample.Sample('combined_cpu_seconds', combined, 'seconds', metadata),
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
  ])
  quic_stats = client.get('quic', {})
  samples.extend([
      sample.Sample(
          'quic_packets_retransmitted',
          float(quic_stats.get('packets_retransmitted', 0)),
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
  del server
  return samples


def Prepare(benchmark_spec):
  """Installs QUICHE and prepares certificates for handshake trials."""
  client_vm = benchmark_spec.vm_groups['client'][0]
  server_vm = benchmark_spec.vm_groups['server'][0]
  benchmark_spec.always_call_cleanup = True
  server_vm.Install('quiche')
  quiche.PrepareClientVM(client_vm)
  server_vm.MoveFile(
      client_vm, quiche.QUICHE_BENCH_PATH, quiche.QUICHE_BENCH_PATH
  )
  client_vm.RemoteCommand(f'chmod +x {quiche.QUICHE_BENCH_PATH}')
  server_vm.RemoteCommand(f'mkdir -p {vm_util.VM_TMP_DIR}')
  client_vm.RemoteCommand(f'mkdir -p {vm_util.VM_TMP_DIR}')

  cert_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'cert.pem')
  key_file = posixpath.join(quiche.QUICHE_BENCH_DIR, 'key.pem')
  server_vm.RemoteCommand(
      'openssl req -x509 -newkey rsa:2048 -nodes -days 1 '
      f'-keyout {key_file} -out {cert_file} '
      f'-subj "/CN={_QUIC_SERVER_NAME}" '
      f'-addext "subjectAltName=DNS:{_QUIC_SERVER_NAME}"'
  )
  server_vm.RemoteCommand(f'chmod 600 {key_file}')
  server_vm.AllowPort(_PORT.value)


def Run(benchmark_spec):
  """Runs cold, resumed, and 0-RTT handshake trials."""
  client_vm = benchmark_spec.vm_groups['client'][0]
  server_vm = benchmark_spec.vm_groups['server'][0]
  modes = [mode.strip().lower() for mode in _MODES.value]
  client_clk = qt.GetClkTck(client_vm)
  server_clk = qt.GetClkTck(server_vm)
  samples = []
  for trial in range(_TRIALS.value):
    order = modes if trial % 2 == 0 else list(reversed(modes))
    for mode in order:
      tag = f'{mode}_{trial}'
      logging.info(
          'Running %s handshake trial %d/%d with %d iterations',
          mode,
          trial + 1,
          _TRIALS.value,
          _ITERATIONS.value,
      )
      measurement = _RunHandshakeTrial(
          client_vm,
          server_vm,
          mode,
          _ITERATIONS.value,
          tag,
          client_clk,
          server_clk,
      )
      samples.extend(_BuildSamples(measurement, trial))
  return samples


def Cleanup(benchmark_spec):
  """Stops quic_bench processes and removes temporary files."""
  client_vm = benchmark_spec.vm_groups['client'][0]
  server_vm = benchmark_spec.vm_groups['server'][0]
  server_vm.RemoteCommand('pkill -x quic_bench', ignore_failure=True)
  server_vm.RemoteCommand(
      f'rm -f {vm_util.VM_TMP_DIR}/quic_handshake_server_*',
      ignore_failure=True,
  )
  client_vm.RemoteCommand(
      f'rm -f {vm_util.VM_TMP_DIR}/quic_handshake_client_*',
      ignore_failure=True,
  )
