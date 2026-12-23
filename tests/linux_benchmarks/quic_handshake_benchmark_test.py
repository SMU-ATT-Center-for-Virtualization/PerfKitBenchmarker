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
"""Tests for quic_handshake_benchmark."""

import json
import unittest
from unittest import mock

from absl import flags
from absl.testing import absltest
from absl.testing import flagsaver
from perfkitbenchmarker import errors
from perfkitbenchmarker.linux_benchmarks import quic_handshake_benchmark
from perfkitbenchmarker.linux_packages import quiche

FLAGS = flags.FLAGS
if not FLAGS.is_parsed():
  FLAGS.mark_as_parsed()

_CLIENT_RESULT = {
    'status': 'ok',
    'workload': 'handshake',
    'handshake_mode': '0rtt',
    'connections': 4,
    'handshake_count': 3,
    'streams': 1,
    'total_streams': 4,
    'bytes_sent': 256,
    'handshake_latency_mean_seconds': 0.0006,
    'handshake_latency_min_seconds': 0.0004,
    'handshake_latency_p50_seconds': 0.0005,
    'handshake_latency_p90_seconds': 0.0008,
    'handshake_latency_p99_seconds': 0.0009,
    'handshake_latency_max_seconds': 0.001,
    'early_data_attempted': 3,
    'early_data_accepted': 3,
    'early_data_accepted_rate': 100.0,
    'early_data_completion_mean_seconds': 0.0007,
    'early_data_completion_p50_seconds': 0.0006,
    'early_data_completion_p90_seconds': 0.0009,
    'early_data_completion_p99_seconds': 0.001,
    'resumption_attempted': 3,
    'resumption_count': 3,
    'socket_buffer_requested_bytes': 1048576,
    'socket_buffer_effective_receive_bytes': 2097152,
    'socket_buffer_effective_send_bytes': 2097152,
    'quic': {'packets_retransmitted': 0, 'srtt_us': 500},
}
_SERVER_RESULT = {
    'status': 'ok',
    'workload': 'handshake',
    'connections': 4,
    'finished_streams': 4,
    'bytes_received': 256,
}


class CommandBuilderTest(absltest.TestCase):

  def testTotalConnections(self):
    self.assertEqual(quic_handshake_benchmark._TotalConnections('cold', 5), 5)
    self.assertEqual(
        quic_handshake_benchmark._TotalConnections('resumed', 5), 6
    )
    self.assertEqual(quic_handshake_benchmark._TotalConnections('0rtt', 5), 6)

  @flagsaver.flagsaver(
      quic_handshake_iterations=7,
      quic_handshake_payload_bytes=32,
      quic_handshake_socket_buffer_bytes=4096,
      quic_handshake_timeout_seconds=45,
  )
  def testBuildCommands(self):
    server_cmd = quic_handshake_benchmark.BuildHandshakeServerCommand(
        port=4434,
        cert_file='/tmp/cert.pem',
        key_file='/tmp/key.pem',
        mode='0rtt',
        iterations=7,
        payload_bytes=32,
        socket_buffer_bytes=4096,
        timeout_seconds=45,
        ready_file='/tmp/ready',
        output_file='/tmp/server.json',
        log_file='/tmp/server.log',
        binary_path='/opt/pkb/quic_bench',
    )
    self.assertIn('/opt/pkb/quic_bench', server_cmd)
    self.assertIn('--port=4434', server_cmd)
    self.assertIn('--workload=handshake', server_cmd)
    self.assertIn('--handshake_mode=0rtt', server_cmd)
    self.assertIn('--handshake_iterations=7', server_cmd)
    self.assertIn('--handshake_payload_bytes=32', server_cmd)
    self.assertIn('--socket_buffer_bytes=4096', server_cmd)
    self.assertIn('--quic_version=v1', server_cmd)
    self.assertIn(
        'server > /tmp/server.log 2>&1 < /dev/null & echo $!', server_cmd
    )
    client_cmd = quic_handshake_benchmark.BuildHandshakeClientCommand(
        server_ip='10.0.0.2',
        port=4434,
        mode='0rtt',
        iterations=7,
        payload_bytes=32,
        socket_buffer_bytes=4096,
        timeout_seconds=45,
        output_file='/tmp/client.json',
        binary_path='/opt/pkb/quic_bench',
    )
    self.assertIn('--host=10.0.0.2', client_cmd)
    self.assertIn('--server_name=quic-bench.test', client_cmd)
    self.assertIn('--workload=handshake', client_cmd)
    self.assertIn('--handshake_mode=0rtt', client_cmd)
    self.assertIn('--handshake_iterations=7', client_cmd)
    self.assertIn('--handshake_payload_bytes=32', client_cmd)
    self.assertIn('--socket_buffer_bytes=4096', client_cmd)
    self.assertIn('--quic_version=v1', client_cmd)
    self.assertTrue(client_cmd.endswith('--output=/tmp/client.json client'))

  @flagsaver.flagsaver(quic_handshake_quic_version='v2')
  def testBuildCommandsVersionV2(self):
    cmd = quic_handshake_benchmark.BuildHandshakeClientCommand(
        server_ip='10.0.0.2',
        port=4434,
        mode='cold',
        iterations=1,
        payload_bytes=8,
        socket_buffer_bytes=1024,
        timeout_seconds=10,
        output_file='/tmp/c.json',
        quic_version='v2',
    )
    self.assertIn('--quic_version=v2', cmd)

  def testInvalidModeRejected(self):
    with self.assertRaises(flags.IllegalFlagValueError):
      with flagsaver.flagsaver(quic_handshake_modes=['invalid']):
        pass


class SamplesTest(absltest.TestCase):

  @flagsaver.flagsaver(
      quic_handshake_iterations=3,
      quic_handshake_payload_bytes=64,
      quic_handshake_socket_buffer_bytes=1048576,
  )
  def testBuildSamples(self):
    measurement = quic_handshake_benchmark.HandshakeMeasurement(
        mode='0rtt',
        iterations=3,
        elapsed_seconds=1.0,
        client_cpu=quic_handshake_benchmark.qt.CpuDelta(
            used_seconds=0.1, utilization_percent=5.0
        ),
        server_cpu=quic_handshake_benchmark.qt.CpuDelta(
            used_seconds=0.2, utilization_percent=2.0
        ),
        client_result=_CLIENT_RESULT,
        server_result=_SERVER_RESULT,
    )
    samples = quic_handshake_benchmark._BuildSamples(measurement, trial=0)
    by_name = {s.metric: s for s in samples}
    self.assertAlmostEqual(by_name['handshake_latency_mean'].value, 0.6)
    self.assertAlmostEqual(by_name['handshake_latency_p50'].value, 0.5)
    self.assertAlmostEqual(by_name['handshake_latency_p99'].value, 0.9)
    self.assertEqual(by_name['early_data_attempted'].value, 3.0)
    self.assertEqual(by_name['early_data_accepted'].value, 3.0)
    self.assertEqual(by_name['early_data_accepted_rate'].value, 100.0)
    self.assertAlmostEqual(by_name['early_data_completion_p50'].value, 0.6)
    self.assertEqual(by_name['combined_cpu_seconds'].value, 0.30000000000000004)
    self.assertEqual(
        by_name['handshake_latency_mean'].metadata['handshake_mode'], '0rtt'
    )
    self.assertEqual(
        by_name['handshake_latency_mean'].metadata['iterations'], 3
    )


class TrialTest(absltest.TestCase):

  def setUp(self):
    super().setUp()
    self.client_vm = mock.MagicMock()
    self.client_vm.name = 'client'
    self.client_vm.internal_ip = '10.0.0.2'
    self.server_vm = mock.MagicMock()
    self.server_vm.name = 'server'
    self.server_vm.internal_ip = '10.0.0.3'
    stat = quic_handshake_benchmark.qt.ProcStat()
    end_stat = quic_handshake_benchmark.qt.ProcStat(
        user=100, system=20, idle=50, softirq=10
    )
    self.snapshots = [
        (0.0, stat),
        (0.01, stat),
        (1.0, end_stat),
        (1.05, end_stat),
    ]

  @flagsaver.flagsaver(
      quic_handshake_iterations=3,
      quic_handshake_payload_bytes=64,
      quic_handshake_socket_buffer_bytes=1048576,
  )
  def testRunHandshakeTrial(self):
    def server_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(_SERVER_RESULT), ''
      return '4321\n', ''

    def client_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(_CLIENT_RESULT), ''
      return '', ''

    self.server_vm.RemoteCommand.side_effect = server_remote
    self.server_vm.TryRemoteCommand.return_value = True
    self.client_vm.RemoteCommand.side_effect = client_remote
    with mock.patch.object(
        quic_handshake_benchmark,
        '_SnapshotCpu',
        side_effect=self.snapshots,
    ):
      measurement = quic_handshake_benchmark._RunHandshakeTrial(
          self.client_vm,
          self.server_vm,
          '0rtt',
          3,
          '0rtt_0',
          100,
          100,
      )
    self.assertEqual(measurement.mode, '0rtt')
    self.assertEqual(measurement.iterations, 3)
    server_cmds = [
        c.args[0] for c in self.server_vm.RemoteCommand.call_args_list
    ]
    self.assertTrue(any(cmd.startswith('kill -9 4321') for cmd in server_cmds))
    self.assertTrue(any('rm -f' in cmd for cmd in server_cmds))
    client_cmds = [
        c.args[0] for c in self.client_vm.RemoteCommand.call_args_list
    ]
    self.assertTrue(any('--workload=handshake' in cmd for cmd in client_cmds))

  @flagsaver.flagsaver(quic_handshake_iterations=3)
  def testHandshakeCountMismatchRaises(self):
    bad_client = dict(_CLIENT_RESULT)
    bad_client['handshake_count'] = 2

    def server_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(_SERVER_RESULT), ''
      return '4321\n', ''

    def client_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(bad_client), ''
      return '', ''

    self.server_vm.RemoteCommand.side_effect = server_remote
    self.server_vm.TryRemoteCommand.return_value = True
    self.client_vm.RemoteCommand.side_effect = client_remote
    with mock.patch.object(
        quic_handshake_benchmark,
        '_SnapshotCpu',
        side_effect=self.snapshots,
    ):
      with self.assertRaises(errors.Benchmarks.RunError):
        quic_handshake_benchmark._RunHandshakeTrial(
            self.client_vm,
            self.server_vm,
            '0rtt',
            3,
            'bad',
            100,
            100,
        )


class LifecycleTest(absltest.TestCase):

  def _BenchmarkSpec(self):
    client_vm = mock.MagicMock()
    server_vm = mock.MagicMock()
    spec = mock.MagicMock()
    spec.vm_groups = {'client': [client_vm], 'server': [server_vm]}
    return spec, client_vm, server_vm

  def testPrepare(self):
    spec, client_vm, server_vm = self._BenchmarkSpec()
    with mock.patch.object(
        quic_handshake_benchmark.quiche, 'PrepareClientVM'
    ) as mock_prepare_client:
      quic_handshake_benchmark.Prepare(spec)
    server_vm.Install.assert_called_once_with('quiche')
    mock_prepare_client.assert_called_once_with(client_vm)
    server_vm.MoveFile.assert_called_once_with(
        client_vm, quiche.QUICHE_BENCH_PATH, quiche.QUICHE_BENCH_PATH
    )
    server_vm.AllowPort.assert_called_once_with(4434)
    commands = [c.args[0] for c in server_vm.RemoteCommand.call_args_list]
    self.assertTrue(any('openssl req' in cmd for cmd in commands))

  @flagsaver.flagsaver(
      quic_handshake_modes=['cold', '0rtt'],
      quic_handshake_iterations=2,
      quic_handshake_trials=2,
  )
  def testRunAlternatesModeOrder(self):
    spec, _, _ = self._BenchmarkSpec()
    calls = []

    def fake_run(client, server, mode, iterations, tag, client_clk, server_clk):
      del client, server, iterations, client_clk, server_clk
      calls.append((mode, tag))
      return quic_handshake_benchmark.HandshakeMeasurement(
          mode=mode,
          iterations=2,
          elapsed_seconds=1.0,
          client_cpu=quic_handshake_benchmark.qt.CpuDelta(),
          server_cpu=quic_handshake_benchmark.qt.CpuDelta(),
          client_result=_CLIENT_RESULT,
          server_result=_SERVER_RESULT,
      )

    with mock.patch.object(
        quic_handshake_benchmark.qt, 'GetClkTck', return_value=100
    ):
      with mock.patch.object(
          quic_handshake_benchmark,
          '_RunHandshakeTrial',
          side_effect=fake_run,
      ):
        samples = quic_handshake_benchmark.Run(spec)
    self.assertEqual(
        calls,
        [
            ('cold', 'cold_0'),
            ('0rtt', '0rtt_0'),
            ('0rtt', '0rtt_1'),
            ('cold', 'cold_1'),
        ],
    )
    self.assertTrue(samples)

  def testCleanup(self):
    spec, client_vm, server_vm = self._BenchmarkSpec()
    quic_handshake_benchmark.Cleanup(spec)
    server_cmds = [c.args[0] for c in server_vm.RemoteCommand.call_args_list]
    self.assertTrue(any('pkill -x quic_bench' in cmd for cmd in server_cmds))
    client_cmds = [c.args[0] for c in client_vm.RemoteCommand.call_args_list]
    self.assertTrue(any('rm -f' in cmd for cmd in client_cmds))


if __name__ == '__main__':
  unittest.main()
