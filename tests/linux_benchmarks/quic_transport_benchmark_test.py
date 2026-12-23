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
"""Tests for quic_transport_benchmark."""

import json
import re
import unittest
from unittest import mock

from absl import flags
from absl.testing import absltest
from absl.testing import flagsaver
from perfkitbenchmarker import errors
from perfkitbenchmarker.linux_benchmarks import quic_transport_benchmark
from perfkitbenchmarker.linux_packages import quiche

FLAGS = flags.FLAGS
FLAGS.mark_as_parsed()

_NETPERF_OUTPUT = """\
OMNI Send TEST from 0.0.0.0 (0.0.0.0) port 0 AF_INET to 10.0.0.2 () port 20401 AF_INET : histogram : interval : demo
Throughput,Throughput Units,Elapsed Time (sec),Local Bytes Sent,Local CPU Util %,Remote CPU Util %,Local CPU User %,Local CPU System %,Remote CPU User %,Remote CPU System %
1000.50,10^6bits/s,2.00,250125000,50.00,45.00,30.00,15.00,28.00,12.00
"""

_NETPERF_RR_OUTPUT = """\
OMNI Send TEST from 0.0.0.0 (0.0.0.0) port 0 AF_INET to 10.0.0.2 () port 20401 AF_INET
Throughput,Throughput Units,Elapsed Time (sec),Local Bytes Sent,Local CPU Util %,Remote CPU Util %,Local CPU User %,Local CPU System %,Remote CPU User %,Remote CPU System %,50th Percentile Latency Microseconds,90th Percentile Latency Microseconds,99th Percentile Latency Microseconds,Minimum Latency Microseconds,Maximum Latency Microseconds
12000.0,Trans/s,2.00,2400000,40.00,35.00,20.00,20.00,18.00,17.00,75.0,110.0,250.0,50.0,400.0
"""

_QUIC_CLIENT_RESULT = {
    'status': 'ok',
    'bytes_sent': 100000000,
    'throughput_mbps': 800.0,
    'handshake_seconds': 0.004,
    'quic': {
        'packets_retransmitted': 3,
        'packets_lost': 1,
        'srtt_us': 250,
    },
}
_QUIC_SERVER_RESULT = {
    'status': 'ok',
    'bytes_received': 100000000,
    'throughput_mbps': 800.0,
}


class ProcStatTest(absltest.TestCase):

  def testParseProcStat(self):
    text = 'cpu  100 20 30 400 50 6 7 8 9 10\ncpu0 50 10 15 200 25 3 4 4 5 5\n'
    stat = quic_transport_benchmark.ParseProcStat(text)
    self.assertEqual(stat.user, 100)
    self.assertEqual(stat.nice, 20)
    self.assertEqual(stat.system, 30)
    self.assertEqual(stat.idle, 400)
    self.assertEqual(stat.iowait, 50)
    self.assertEqual(stat.irq, 6)
    self.assertEqual(stat.softirq, 7)
    self.assertEqual(stat.steal, 8)

  def testParseProcStatMissingCpuLineRaises(self):
    with self.assertRaises(ValueError):
      quic_transport_benchmark.ParseProcStat('cpu0 1 2 3 4\n')

  def testParseProcStatPadsShortLine(self):
    stat = quic_transport_benchmark.ParseProcStat('cpu 1 2 3 4\n')
    self.assertEqual(stat.softirq, 0)
    self.assertEqual(stat.steal, 0)

  def testComputeCpuDelta(self):
    start = quic_transport_benchmark.ProcStat(
        user=100,
        nice=10,
        system=20,
        idle=500,
        iowait=50,
        irq=5,
        softirq=10,
        steal=5,
    )
    end = quic_transport_benchmark.ProcStat(
        user=300,
        nice=20,
        system=60,
        idle=900,
        iowait=70,
        irq=15,
        softirq=30,
        steal=10,
    )
    delta = quic_transport_benchmark.ComputeCpuDelta(
        start, end, clock_ticks=100, elapsed_seconds=2.0
    )
    self.assertAlmostEqual(delta.user_seconds, 2.0)
    self.assertAlmostEqual(delta.system_seconds, 0.4)
    self.assertAlmostEqual(delta.softirq_seconds, 0.2)
    self.assertAlmostEqual(delta.steal_seconds, 0.05)
    self.assertAlmostEqual(delta.used_seconds, 2.0 + 0.1 + 0.4 + 0.1 + 0.2)
    # used=280 ticks; total=705 ticks including idle/iowait/steal.
    self.assertAlmostEqual(delta.utilization_percent, 280.0 / 705.0 * 100.0)

  def testComputeCpuDeltaRejectsNonPositiveClockTicks(self):
    stat = quic_transport_benchmark.ProcStat()
    with self.assertRaises(ValueError):
      quic_transport_benchmark.ComputeCpuDelta(stat, stat, 0, 1.0)

  def testGetProcStat(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.return_value = ('cpu 1 2 3 4 5 6 7 8\n', '')
    stat = quic_transport_benchmark.GetProcStat(vm)
    self.assertEqual(stat.user, 1)
    self.assertEqual(stat.steal, 8)

  def testGetClkTck(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.return_value = ('100\n', '')
    self.assertEqual(quic_transport_benchmark.GetClkTck(vm), 100)

  def testGetClkTckParseError(self):
    vm = mock.MagicMock()
    vm.name = 'server'
    vm.RemoteCommand.return_value = ('not-a-number\n', '')
    with self.assertRaises(errors.Benchmarks.PrepareException):
      quic_transport_benchmark.GetClkTck(vm)


class CommandBuilderTest(absltest.TestCase):

  def testInvalidTransportRejected(self):
    with self.assertRaises(flags.IllegalFlagValueError):
      with flagsaver.flagsaver(quic_transport_transports=['SCTP']):
        pass

  @flagsaver.flagsaver(
      quic_transport_quic_chunk_bytes=65536,
      quic_transport_quic_congestion_control='bbr',
      quic_transport_stream_window_bytes=12345,
      quic_transport_connection_window_bytes=67890,
      quic_transport_max_packet_size=1200,
  )
  def testBuildQuicCommands(self):
    server_cmd = quic_transport_benchmark.BuildQuicServerCommand(
        port=4433,
        cert_file='/tmp/cert.pem',
        key_file='/tmp/key.pem',
        streams=4,
        timeout_seconds=30,
        ready_file='/tmp/ready',
        output_file='/tmp/server.json',
        log_file='/tmp/server.log',
        binary_path='/opt/pkb/quic_bench',
    )
    self.assertIn('/opt/pkb/quic_bench', server_cmd)
    self.assertIn('--port=4433', server_cmd)
    self.assertIn('--cert_file=/tmp/cert.pem', server_cmd)
    self.assertIn('--key_file=/tmp/key.pem', server_cmd)
    self.assertIn('--connections=1', server_cmd)
    self.assertIn('--streams=4', server_cmd)
    self.assertIn('--ready_file=/tmp/ready', server_cmd)
    self.assertIn('--output=/tmp/server.json', server_cmd)
    self.assertIn(
        'server > /tmp/server.log 2>&1 < /dev/null & echo $!', server_cmd
    )

    client_cmd = quic_transport_benchmark.BuildQuicClientCommand(
        server_ip='10.0.0.2',
        port=4433,
        streams=4,
        duration_seconds=10,
        timeout_seconds=40,
        output_file='/tmp/client.json',
        binary_path='/opt/pkb/quic_bench',
    )
    self.assertIn('--host=10.0.0.2', client_cmd)
    self.assertIn('--server_name=quic-bench.test', client_cmd)
    self.assertIn('--alpn=quic-bench/1', client_cmd)
    self.assertIn('--connections=1', client_cmd)
    self.assertIn('--streams=4', client_cmd)
    self.assertIn('--duration_seconds=10', client_cmd)
    self.assertIn('--chunk_bytes=65536', client_cmd)
    self.assertIn('--congestion_control=bbr', client_cmd)
    self.assertIn('--stream_window_bytes=12345', client_cmd)
    self.assertIn('--connection_window_bytes=67890', client_cmd)
    self.assertIn('--max_packet_size=1200', client_cmd)
    self.assertTrue(client_cmd.endswith('--output=/tmp/client.json client'))

  @flagsaver.flagsaver(
      quic_transport_workload='rr',
      quic_transport_request_bytes=128,
      quic_transport_socket_buffer_bytes=4096,
      quic_transport_rate_mbps=250,
  )
  def testBuildQuicRrCommands(self):
    server_cmd = quic_transport_benchmark.BuildQuicServerCommand(
        port=4433,
        cert_file='/tmp/cert.pem',
        key_file='/tmp/key.pem',
        connections=2,
        streams=3,
        workload='rr',
        request_bytes=128,
        socket_buffer_bytes=4096,
        timeout_seconds=30,
        ready_file='/tmp/ready',
        output_file='/tmp/server.json',
        log_file='/tmp/server.log',
    )
    client_cmd = quic_transport_benchmark.BuildQuicClientCommand(
        server_ip='10.0.0.2',
        port=4433,
        connections=2,
        streams=3,
        workload='rr',
        request_bytes=128,
        socket_buffer_bytes=4096,
        rate_mbps=250,
        duration_seconds=10,
        timeout_seconds=40,
        output_file='/tmp/client.json',
    )
    self.assertIn(
        '--workload=rr --request_bytes=128 --socket_buffer_bytes=4096',
        server_cmd,
    )
    self.assertIn(
        '--workload=rr --request_bytes=128 --socket_buffer_bytes=4096 '
        '--rate_mbps=250',
        client_cmd,
    )

  def testBuildAffinityPrefix(self):
    self.assertEqual(
        quic_transport_benchmark.BuildAffinityPrefix('0-1', True),
        'taskset -c 0-1 ',
    )
    self.assertEqual(
        quic_transport_benchmark.BuildAffinityPrefix('0,2', False), ''
    )
    self.assertEqual(
        quic_transport_benchmark.BuildAffinityPrefix('', False, 1),
        'numactl --cpunodebind=1 --membind=1 ',
    )
    self.assertEqual(
        quic_transport_benchmark.BuildAffinityPrefix('0-1', True, 1),
        'numactl --physcpubind=0-1 --membind=1 ',
    )
    with self.assertRaises(ValueError):
      quic_transport_benchmark.ValidateCpuList('not-a-list')

  def testInvalidCpuListFlagRejected(self):
    with self.assertRaises(flags.IllegalFlagValueError):
      with flagsaver.flagsaver(quic_transport_client_cpu_list='bad'):
        pass

  def testBuildNetemSpec(self):
    self.assertEqual(
        quic_transport_benchmark.BuildNetemSpec(
            delay_ms=10,
            jitter_ms=2,
            loss_pct=1,
            duplicate_pct=0.5,
            reorder_pct=25,
        ),
        'delay 10ms 2ms loss 1% duplicate 0.5% reorder 25%',
    )
    self.assertEqual(quic_transport_benchmark.BuildNetemSpec(), '')
    with self.assertRaises(ValueError):
      quic_transport_benchmark.BuildNetemSpec(jitter_ms=1)
    with self.assertRaises(ValueError):
      quic_transport_benchmark.BuildNetemSpec(reorder_pct=1)
    with self.assertRaises(ValueError):
      quic_transport_benchmark.BuildNetemSpec(loss_pct=-1)

  def testParseRootQdiscKind(self):
    self.assertEqual(
        quic_transport_benchmark.ParseRootQdiscKind(
            'qdisc fq_codel 0: root refcnt 2\n'
        ),
        'fq_codel',
    )
    self.assertEqual(
        quic_transport_benchmark.ParseRootQdiscKind(
            'qdisc mq 0: root\nqdisc fq_codel 0: parent :1\n'
        ),
        'mq',
    )
    self.assertEqual(quic_transport_benchmark.ParseRootQdiscKind(''), '')

  def testGetEgressInterface(self):
    vm = mock.MagicMock()
    vm.name = 'client'
    vm.RemoteCommand.return_value = ('eth0\n', '')
    self.assertEqual(
        quic_transport_benchmark.GetEgressInterface(vm, '10.0.0.2'), 'eth0'
    )

  @flagsaver.flagsaver(quic_transport_quic_version='v2')
  def testBuildQuicVersionAndAffinityCommands(self):
    server_cmd = quic_transport_benchmark.BuildQuicServerCommand(
        port=4433,
        cert_file='/tmp/cert.pem',
        key_file='/tmp/key.pem',
        streams=1,
        timeout_seconds=30,
        ready_file='/tmp/ready',
        output_file='/tmp/server.json',
        log_file='/tmp/server.log',
        quic_version='v2',
        affinity_prefix='taskset -c 0-1 ',
    )
    self.assertIn('nohup taskset -c 0-1 ', server_cmd)
    self.assertIn('--quic_version=v2', server_cmd)
    client_cmd = quic_transport_benchmark.BuildQuicClientCommand(
        server_ip='10.0.0.2',
        port=4433,
        streams=1,
        duration_seconds=1,
        timeout_seconds=30,
        output_file='/tmp/client.json',
        quic_version='v2',
        affinity_prefix='numactl --cpunodebind=0 --membind=0 ',
    )
    self.assertIn('numactl --cpunodebind=0 --membind=0 ', client_cmd)
    self.assertIn('--quic_version=v2', client_cmd)

  def testApplyAndRemoveNetem(self):
    vm = mock.MagicMock()
    vm.name = 'client'
    vm.RemoteCommand.side_effect = [
        ('eth0\n', ''),
        ('qdisc fq_codel 0: root refcnt 2\n', ''),
        ('', ''),
        ('', ''),
    ]
    quic_transport_benchmark.ApplyNetem(vm, '10.0.0.2', 'delay 5ms loss 1%')
    cmds = [c.args[0] for c in vm.RemoteCommand.call_args_list]
    self.assertTrue(
        any(
            'tc qdisc replace dev eth0 root netem delay 5ms loss 1%' in cmd
            for cmd in cmds
        )
    )
    self.assertTrue(
        any('quic_netem_interface' in cmd and 'printf' in cmd for cmd in cmds)
    )
    vm.RemoteCommand.reset_mock()
    vm.RemoteCommand.side_effect = [
        ('eth0\n', ''),
        ('', ''),
        ('', ''),
    ]
    quic_transport_benchmark.RemoveNetem(vm)
    cmds = [c.args[0] for c in vm.RemoteCommand.call_args_list]
    self.assertTrue(
        any('sudo tc qdisc del dev eth0 root' in cmd for cmd in cmds)
    )
    self.assertTrue(
        any('rm -f' in cmd and 'quic_netem_interface' in cmd for cmd in cmds)
    )

  def testUnexpectedRootQdiscRefused(self):
    vm = mock.MagicMock()
    vm.name = 'client'
    vm.RemoteCommand.side_effect = [
        ('eth0\n', ''),
        ('qdisc tbf 1: root refcnt 2\n', ''),
    ]
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ApplyNetem(vm, '10.0.0.2', 'loss 1%')

  @mock.patch.object(quic_transport_benchmark.time, 'sleep')
  def testPcapCommands(self, mock_sleep):
    del mock_sleep
    vm = mock.MagicMock()
    vm.name = 'client'
    vm.RemoteCommand.side_effect = [('eth0\n', ''), ('1234\n', '')]
    pid = quic_transport_benchmark.StartPcapCapture(
        vm, '10.0.0.2', '/tmp/x.pcap', '/tmp/x.log'
    )
    self.assertEqual(pid, '1234')
    start_cmd = vm.RemoteCommand.call_args_list[1].args[0]
    self.assertIn('tcpdump', start_cmd)
    self.assertIn('udp port 4433', start_cmd)
    vm.RemoteCommand.reset_mock()
    vm.RemoteCommand.side_effect = None
    vm.RemoteCommand.return_value = ('', '')
    quic_transport_benchmark.StopPcapCapture(vm, pid)
    cmds = [c.args[0] for c in vm.RemoteCommand.call_args_list]
    self.assertIn('sudo kill -INT 1234', cmds)
    self.assertIn('sudo kill -9 1234', cmds)

  def testBuildNetperfTcpCongestionControlTemplate(self):
    tcp_cmd = quic_transport_benchmark.BuildNetperfCommandTemplate(
        'TCP', '10.0.0.2', 5, 131072, 1250, tcp_congestion_control='bbr'
    )
    self.assertIn('-T TCP -d STREAM -m 131072 -M 131072 -K bbr,bbr', tcp_cmd)
    udp_cmd = quic_transport_benchmark.BuildNetperfCommandTemplate(
        'UDP', '10.0.0.2', 5, 131072, 1250, tcp_congestion_control='bbr'
    )
    self.assertNotIn('-K ', udp_cmd)

  @flagsaver.flagsaver(
      quic_transport_quic_congestion_controls=['cubic', 'bbr'],
      quic_transport_netperf_tcp_congestion_controls=['cubic', 'bbr'],
  )
  def testBuildTransportVariantsSweep(self):
    variants = quic_transport_benchmark._BuildTransportVariants(
        ['QUIC', 'TCP', 'UDP']
    )
    self.assertEqual(
        [(v.transport, v.label) for v in variants],
        [
            ('QUIC', 'quic_cubic'),
            ('QUIC', 'quic_bbr'),
            ('TCP', 'tcp_cubic'),
            ('TCP', 'tcp_bbr'),
            ('UDP', 'udp'),
        ],
    )
    self.assertEqual(
        [v.quic_congestion_control for v in variants[:2]], ['cubic', 'bbr']
    )
    self.assertEqual(
        [v.tcp_congestion_control for v in variants[2:4]], ['cubic', 'bbr']
    )

  def testInvalidCcSweepRejected(self):
    with self.assertRaises(flags.IllegalFlagValueError):
      with flagsaver.flagsaver(
          quic_transport_quic_congestion_controls=['cubic', 'bogus']
      ):
        pass

  def testBuildQuicClientBackgroundBarrierCommand(self):
    cmd = quic_transport_benchmark.BuildQuicClientBackgroundCommand(
        server_ip='10.0.0.2',
        port=4434,
        streams=2,
        duration_seconds=5,
        timeout_seconds=40,
        output_file='/tmp/client_w1.json',
        log_file='/tmp/client_w1.log',
        connections=2,
        ready_file='/tmp/client_w1.ready',
        start_file='/tmp/quic_start',
        binary_path='/opt/pkb/quic_bench',
    )
    self.assertIn('nohup /opt/pkb/quic_bench ', cmd)
    self.assertIn('--connections=2 --streams=2', cmd)
    self.assertIn('--port=4434', cmd)
    self.assertIn('--ready_file=/tmp/client_w1.ready', cmd)
    self.assertIn('--start_file=/tmp/quic_start', cmd)
    self.assertIn('--output=/tmp/client_w1.json client', cmd)
    self.assertTrue(
        cmd.endswith('> /tmp/client_w1.log 2>&1 < /dev/null & echo $!')
    )

  @flagsaver.flagsaver(
      quic_transport_workload='bulk',
      quic_transport_quic_connections=6,
      quic_transport_quic_workers=0,
  )
  def testResolveQuicWorkersAuto(self):
    self.assertEqual(quic_transport_benchmark.ResolveQuicWorkers(), 6)

  @flagsaver.flagsaver(
      quic_transport_workload='bulk',
      quic_transport_quic_connections=6,
      quic_transport_quic_workers=4,
  )
  def testResolveQuicWorkersExplicit(self):
    self.assertEqual(quic_transport_benchmark.ResolveQuicWorkers(), 4)

  @flagsaver.flagsaver(
      quic_transport_workload='bulk',
      quic_transport_quic_connections=6,
      quic_transport_quic_workers=8,
  )
  def testResolveQuicWorkersRejectsMoreThanConnections(self):
    with self.assertRaises(ValueError):
      quic_transport_benchmark.ResolveQuicWorkers()

  @flagsaver.flagsaver(
      quic_transport_workload='rr',
      quic_transport_quic_connections=4,
      quic_transport_quic_workers=0,
  )
  def testResolveQuicWorkersRrStaysSingleWorker(self):
    self.assertEqual(quic_transport_benchmark.ResolveQuicWorkers(), 1)

  @flagsaver.flagsaver(
      quic_transport_workload='rr',
      quic_transport_quic_connections=4,
      quic_transport_quic_workers=2,
  )
  def testResolveQuicWorkersRrRejectsMultiWorker(self):
    with self.assertRaises(ValueError):
      quic_transport_benchmark.ResolveQuicWorkers()

  def testPartitionQuicConnections(self):
    self.assertEqual(
        quic_transport_benchmark.PartitionQuicConnections(6, 4),
        [2, 2, 1, 1],
    )
    self.assertEqual(
        quic_transport_benchmark.PartitionQuicConnections(5, 2), [3, 2]
    )
    self.assertEqual(
        quic_transport_benchmark.PartitionQuicConnections(4, 4), [1, 1, 1, 1]
    )
    with self.assertRaises(ValueError):
      quic_transport_benchmark.PartitionQuicConnections(2, 3)

  def testGetQuicWorkerPorts(self):
    self.assertEqual(
        quic_transport_benchmark.GetQuicWorkerPorts(3, base_port=4433),
        [4433, 4434, 4435],
    )
    with self.assertRaises(ValueError):
      quic_transport_benchmark.GetQuicWorkerPorts(2, base_port=65535)

  def testBuildPcapPortRangeCommand(self):
    cmd = quic_transport_benchmark.BuildPcapStartCommand(
        'eth0', [4433, 4434, 4435], '/tmp/x.pcap', '/tmp/x.log'
    )
    self.assertIn('"udp portrange 4433-4435"', cmd)

  def testBuildNetperfRrTemplate(self):
    cmd = quic_transport_benchmark.BuildNetperfCommandTemplate(
        'TCP',
        '10.0.0.2',
        5,
        131072,
        1250,
        workload='rr',
        request_bytes=64,
    )
    self.assertIn('-T TCP -d RR -r 64,64', cmd)
    self.assertIn('P50_LATENCY', cmd)
    self.assertIn('P90_LATENCY', cmd)
    udp_cmd = quic_transport_benchmark.BuildNetperfCommandTemplate(
        'UDP',
        '10.0.0.2',
        5,
        131072,
        1250,
        workload='rr',
        request_bytes=64,
    )
    self.assertIn('-T UDP -d RR -r 64,64', udp_cmd)

  @flagsaver.flagsaver(
      quic_transport_streams=3,
      quic_transport_quic_streams_per_connection=None,
  )
  def testQuicStreamsPerConnectionDefaultsToStreams(self):
    self.assertEqual(quic_transport_benchmark._QuicStreamsPerConnection(), 3)

  @flagsaver.flagsaver(
      quic_transport_streams=4,
      quic_transport_quic_connections=4,
      quic_transport_quic_streams_per_connection=1,
  )
  def testBuildQuicMultiConnectionCommands(self):
    self.assertEqual(quic_transport_benchmark._QuicStreamsPerConnection(), 1)
    server_cmd = quic_transport_benchmark.BuildQuicServerCommand(
        port=4433,
        cert_file='/tmp/cert.pem',
        key_file='/tmp/key.pem',
        connections=4,
        streams=1,
        timeout_seconds=30,
        ready_file='/tmp/ready',
        output_file='/tmp/server.json',
        log_file='/tmp/server.log',
    )
    client_cmd = quic_transport_benchmark.BuildQuicClientCommand(
        server_ip='10.0.0.2',
        port=4433,
        connections=4,
        streams=1,
        duration_seconds=10,
        timeout_seconds=40,
        output_file='/tmp/client.json',
    )
    self.assertIn('--connections=4 --streams=1', server_cmd)
    self.assertIn('--connections=4 --streams=1', client_cmd)

  def testBuildNetperfCommandTemplateTcp(self):
    cmd = quic_transport_benchmark.BuildNetperfCommandTemplate(
        'TCP', '10.0.0.2', 5, 131072, 1250
    )
    self.assertIn('-p {command_port}', cmd)
    self.assertIn('-t OMNI', cmd)
    self.assertIn('-H 10.0.0.2', cmd)
    self.assertIn('-l 5', cmd)
    self.assertIn('-c -C --', cmd)
    self.assertIn('-T TCP -d STREAM', cmd)
    self.assertIn('-m 131072 -M 131072', cmd)
    self.assertIn('-P ,{data_port}', cmd)
    self.assertIn('LOCAL_CPU_UTIL', cmd)

  def testBuildNetperfCommandTemplateUdp(self):
    cmd = quic_transport_benchmark.BuildNetperfCommandTemplate(
        'UDP', '10.0.0.2', 5, 131072, 1250
    )
    self.assertIn('-T UDP -d STREAM -R 1', cmd)
    self.assertIn('-m 1250 -M 1250', cmd)
    self.assertIn('REMOTE_CPU_UTIL', cmd)


class ParserTest(absltest.TestCase):

  def testParseNetperfRow(self):
    row = quic_transport_benchmark.ParseNetperfRow(_NETPERF_OUTPUT)
    self.assertAlmostEqual(row.throughput_mbps, 1000.5)
    self.assertAlmostEqual(row.elapsed_seconds, 2.0)
    self.assertEqual(row.bytes_sent, 250125000)
    self.assertAlmostEqual(row.local_cpu_util, 50.0)
    self.assertAlmostEqual(row.remote_cpu_util, 45.0)
    self.assertAlmostEqual(row.local_cpu_user, 30.0)
    self.assertAlmostEqual(row.local_cpu_system, 15.0)
    self.assertAlmostEqual(row.remote_cpu_user, 28.0)
    self.assertAlmostEqual(row.remote_cpu_system, 12.0)

  def testParseNetperfRrRow(self):
    row = quic_transport_benchmark.ParseNetperfRow(_NETPERF_RR_OUTPUT)
    self.assertAlmostEqual(row.transactions_per_second, 12000.0)
    self.assertEqual(row.throughput_mbps, 0.0)
    self.assertAlmostEqual(row.p50_latency_us, 75.0)
    self.assertAlmostEqual(row.p99_latency_us, 250.0)
    self.assertAlmostEqual(row.max_latency_us, 400.0)

  def testParseNetperfRowBadUnits(self):
    bad = _NETPERF_OUTPUT.replace('10^6bits/s', 'bits/fortnight')
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ParseNetperfRow(bad)

  def testParseNetperfRowMissingHeader(self):
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ParseNetperfRow('no csv here\n')

  def testParseNetperfScriptOutput(self):
    payload = ([_NETPERF_OUTPUT], [''], [0], 1.0, 1.1)
    rows = quic_transport_benchmark.ParseNetperfScriptOutput(
        json.dumps(payload)
    )
    self.assertLen(rows, 1)
    self.assertAlmostEqual(rows[0].throughput_mbps, 1000.5)

  def testParseNetperfScriptOutputFailure(self):
    payload = ([_NETPERF_OUTPUT], ['bad'], [1], 1.0, 1.1)
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ParseNetperfScriptOutput(json.dumps(payload))

  def testParseNetperfScriptOutputInvalidJson(self):
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ParseNetperfScriptOutput('not json')

  def testParseQuicResult(self):
    result = quic_transport_benchmark.ParseQuicResult(
        json.dumps(_QUIC_CLIENT_RESULT), 'client'
    )
    self.assertEqual(result['bytes_sent'], 100000000)

  def testParseQuicResultErrorStatus(self):
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ParseQuicResult(
          json.dumps({'status': 'error', 'error': 'boom'}), 'client'
      )

  def testParseQuicResultInvalidJson(self):
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ParseQuicResult('{', 'server')


class AggregateQuicResultsTest(absltest.TestCase):

  def testAggregateQuicWorkerResults(self):
    client_results = [
        {
            'connections': 2,
            'streams': 1,
            'total_streams': 2,
            'throughput_mbps': 100.0,
            'bytes_sent': 1000,
            'handshake_seconds': 0.01,
            'duration_seconds': 1.0,
            'transfer_duration_seconds': 1.1,
            'streams_acked': 2,
            'socket_buffer_requested_bytes': 1024,
            'socket_buffer_effective_receive_bytes': 2048,
            'socket_buffer_effective_send_bytes': 4096,
            'cpu': {
                'transfer_total_seconds': 0.5,
                'process_total_seconds': 1.0,
            },
            'quic': {
                'packets_received': 10,
                'packets_retransmitted': 1,
                'packets_lost': 0,
                'srtt_us': 100.0,
            },
        },
        {
            'connections': 1,
            'streams': 1,
            'total_streams': 1,
            'throughput_mbps': 200.0,
            'bytes_sent': 2000,
            'handshake_seconds': 0.02,
            'duration_seconds': 1.2,
            'transfer_duration_seconds': 1.2,
            'streams_acked': 1,
            'socket_buffer_requested_bytes': 1024,
            'socket_buffer_effective_receive_bytes': 4096,
            'socket_buffer_effective_send_bytes': 8192,
            'cpu': {
                'transfer_total_seconds': 0.3,
                'process_total_seconds': 0.8,
            },
            'quic': {
                'packets_received': 30,
                'packets_retransmitted': 2,
                'packets_lost': 1,
                'srtt_us': 200.0,
            },
        },
    ]
    server_results = [
        {
            'connections': 2,
            'streams': 1,
            'total_streams': 2,
            'accepted_streams': 2,
            'finished_streams': 2,
            'bytes_received': 1000,
            'throughput_mbps': 100.0,
            'socket_buffer_effective_receive_bytes': 2048,
            'socket_buffer_effective_send_bytes': 4096,
            'cpu': {'transfer_total_seconds': 0.4},
            'quic': {
                'packets_received': 10,
                'packets_lost': 0,
                'srtt_us': 100.0,
            },
        },
        {
            'connections': 1,
            'streams': 1,
            'total_streams': 1,
            'accepted_streams': 1,
            'finished_streams': 1,
            'bytes_received': 2000,
            'throughput_mbps': 200.0,
            'socket_buffer_effective_receive_bytes': 8192,
            'socket_buffer_effective_send_bytes': 16384,
            'cpu': {'transfer_total_seconds': 0.2},
            'quic': {
                'packets_received': 30,
                'packets_lost': 1,
                'srtt_us': 200.0,
            },
        },
    ]
    client, server = quic_transport_benchmark.AggregateQuicWorkerResults(
        client_results, server_results
    )
    self.assertEqual(client['connections'], 3)
    self.assertEqual(client['total_streams'], 3)
    self.assertEqual(client['bytes_sent'], 3000)
    self.assertEqual(client['throughput_mbps'], 300.0)
    self.assertEqual(client['streams_acked'], 3)
    self.assertEqual(client['handshake_seconds'], 0.02)
    self.assertEqual(client['duration_seconds'], 1.2)
    self.assertEqual(client['transfer_duration_seconds'], 1.2)
    self.assertEqual(client['socket_buffer_effective_receive_bytes'], 2048)
    self.assertEqual(client['socket_buffer_effective_send_bytes'], 4096)
    self.assertEqual(client['cpu']['transfer_total_seconds'], 0.8)
    self.assertEqual(client['cpu']['process_total_seconds'], 1.8)
    self.assertEqual(client['quic']['packets_received'], 40)
    self.assertEqual(client['quic']['packets_retransmitted'], 3)
    self.assertEqual(client['quic']['packets_lost'], 1)
    self.assertAlmostEqual(
        client['quic']['srtt_us'], (100.0 * 10 + 200.0 * 30) / 40.0
    )
    self.assertEqual(server['connections'], 3)
    self.assertEqual(server['bytes_received'], 3000)
    self.assertEqual(server['finished_streams'], 3)
    self.assertAlmostEqual(server['cpu']['transfer_total_seconds'], 0.6)
    self.assertEqual(server['quic']['packets_lost'], 1)

  def testValidateQuicWorkerResultsMismatch(self):
    clients = [
        {'bytes_sent': 100, 'throughput_mbps': 10.0},
        {'bytes_sent': 200, 'throughput_mbps': 20.0},
    ]
    servers = [
        {'bytes_received': 100},
        {'bytes_received': 199},
    ]
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ValidateQuicWorkerResults(
          'bad', clients, servers
      )

  def testValidateQuicWorkerResultsCountMismatch(self):
    with self.assertRaises(errors.Benchmarks.RunError):
      quic_transport_benchmark.ValidateQuicWorkerResults(
          'bad',
          [{'bytes_sent': 100, 'throughput_mbps': 10.0}],
          [],
      )

  def testValidateQuicWorkerResultsTotals(self):
    clients = [
        {'bytes_sent': 100, 'throughput_mbps': 10.0},
        {'bytes_sent': 200, 'throughput_mbps': 20.0},
    ]
    servers = [{'bytes_received': 100}, {'bytes_received': 200}]
    total_bytes, total_throughput = (
        quic_transport_benchmark.ValidateQuicWorkerResults(
            'ok', clients, servers
        )
    )
    self.assertEqual(total_bytes, 300)
    self.assertEqual(total_throughput, 30.0)


class BuildSamplesTest(absltest.TestCase):

  @flagsaver.flagsaver(
      quic_transport_duration=5,
      quic_transport_warmup_duration=1,
      quic_transport_streams=2,
      quic_transport_quic_connections=2,
      quic_transport_quic_streams_per_connection=1,
      quic_transport_quic_chunk_bytes=65536,
  )
  def testBuildQuicSamples(self):
    measurement = quic_transport_benchmark.Measurement(
        transport='QUIC',
        throughput_mbps=800.0,
        delivered_bytes=1024**3,
        elapsed_seconds=5.0,
        client_cpu=quic_transport_benchmark.CpuDelta(
            used_seconds=1.0, softirq_seconds=0.1, utilization_percent=20.0
        ),
        server_cpu=quic_transport_benchmark.CpuDelta(
            used_seconds=2.0, softirq_seconds=0.2, utilization_percent=40.0
        ),
        native={
            'client': _QUIC_CLIENT_RESULT,
            'server': _QUIC_SERVER_RESULT,
        },
    )
    samples = quic_transport_benchmark._BuildSamples(measurement, trial=0)
    by_name = {s.metric: s for s in samples}
    self.assertEqual(by_name['payload_throughput'].value, 800.0)
    self.assertEqual(by_name['payload_throughput'].unit, 'Mbits/sec')
    self.assertEqual(by_name['combined_cpu_seconds'].value, 3.0)
    self.assertEqual(by_name['combined_cpu_seconds_per_gib'].value, 3.0)
    self.assertEqual(by_name['handshake_latency'].value, 4.0)
    self.assertEqual(by_name['quic_packets_retransmitted'].value, 3.0)
    self.assertEqual(by_name['quic_packets_lost'].value, 1.0)
    self.assertEqual(by_name['quic_srtt'].value, 0.25)
    self.assertEqual(
        by_name['payload_throughput'].metadata['transport'], 'QUIC'
    )
    self.assertEqual(
        by_name['payload_throughput'].metadata['congestion_control'], 'cubic'
    )
    self.assertEqual(
        by_name['payload_throughput'].metadata['quic_connections'], 2
    )
    self.assertEqual(
        by_name['payload_throughput'].metadata['quic_streams_per_connection'], 1
    )
    self.assertEqual(
        by_name['payload_throughput'].metadata['total_quic_streams'], 2
    )

  @flagsaver.flagsaver(
      quic_transport_quic_version='v2',
      quic_transport_cpu_pinning=True,
      quic_transport_client_cpu_list='0-1',
      quic_transport_server_cpu_list='0-3',
      quic_transport_numa_node=0,
      quic_transport_netem_delay_ms=10,
      quic_transport_netem_loss_pct=1,
      quic_transport_netem_direction='both',
      quic_transport_pcap=True,
  )
  def testBuildSamplesPhase4bMetadata(self):
    client = dict(_QUIC_CLIENT_RESULT)
    client['quic_version'] = 'RFCv2'
    measurement = quic_transport_benchmark.Measurement(
        transport='QUIC',
        throughput_mbps=800.0,
        delivered_bytes=1024**3,
        elapsed_seconds=5.0,
        client_cpu=quic_transport_benchmark.CpuDelta(used_seconds=1.0),
        server_cpu=quic_transport_benchmark.CpuDelta(used_seconds=0.5),
        native={'client': client, 'server': _QUIC_SERVER_RESULT},
    )
    samples = quic_transport_benchmark._BuildSamples(measurement, trial=0)
    metadata = samples[0].metadata
    self.assertEqual(metadata['requested_quic_version'], 'v2')
    self.assertEqual(metadata['quic_version'], 'RFCv2')
    self.assertTrue(metadata['cpu_pinning'])
    self.assertEqual(metadata['client_cpu_list'], '0-1')
    self.assertEqual(metadata['server_cpu_list'], '0-3')
    self.assertEqual(metadata['numa_node'], 0)
    self.assertEqual(metadata['netem_spec'], 'delay 10ms loss 1%')
    self.assertEqual(metadata['netem_direction'], 'both')
    self.assertTrue(metadata['pcap'])

  @flagsaver.flagsaver(
      quic_transport_workload='rr',
      quic_transport_request_bytes=64,
      quic_transport_socket_buffer_bytes=4096,
  )
  def testBuildQuicRrSamples(self):
    client = {
        'status': 'ok',
        'bytes_sent': 6400,
        'bytes_received': 6400,
        'throughput_mbps': 2.56,
        'response_throughput_mbps': 2.56,
        'requests_completed': 100,
        'requests_per_second': 40.0,
        'latency_mean_seconds': 0.0002,
        'latency_min_seconds': 0.0001,
        'latency_p50_seconds': 0.00018,
        'latency_p90_seconds': 0.0003,
        'latency_p99_seconds': 0.0005,
        'latency_max_seconds': 0.0007,
        'handshake_seconds': 0.004,
        'socket_buffer_requested_bytes': 4096,
        'socket_buffer_effective_receive_bytes': 8192,
        'socket_buffer_effective_send_bytes': 8192,
        'quic': {},
    }
    server = {
        'status': 'ok',
        'bytes_received': 6400,
        'bytes_sent': 6400,
        'throughput_mbps': 2.56,
    }
    measurement = quic_transport_benchmark.Measurement(
        transport='QUIC',
        throughput_mbps=2.56,
        delivered_bytes=6400,
        elapsed_seconds=2.5,
        client_cpu=quic_transport_benchmark.CpuDelta(
            used_seconds=0.5, utilization_percent=10.0
        ),
        server_cpu=quic_transport_benchmark.CpuDelta(
            used_seconds=0.25, utilization_percent=5.0
        ),
        native={'client': client, 'server': server},
    )
    samples = quic_transport_benchmark._BuildSamples(measurement, trial=0)
    by_name = {s.metric: s for s in samples}
    self.assertAlmostEqual(by_name['rr_latency_mean'].value, 0.2)
    self.assertAlmostEqual(by_name['rr_latency_p50'].value, 0.18)
    self.assertAlmostEqual(by_name['rr_latency_p99'].value, 0.5)
    self.assertEqual(by_name['rr_requests_completed'].value, 100.0)
    self.assertEqual(by_name['rr_requests_per_second'].value, 40.0)
    self.assertEqual(by_name['payload_throughput'].metadata['workload'], 'rr')
    self.assertEqual(
        by_name['payload_throughput'].metadata['request_bytes'], 64
    )
    self.assertEqual(
        by_name['payload_throughput'].metadata[
            'socket_buffer_effective_receive_bytes'
        ],
        8192,
    )

  @flagsaver.flagsaver(
      quic_transport_workload='rr', quic_transport_request_bytes=64
  )
  def testBuildNetperfRrSamples(self):
    row = quic_transport_benchmark.ParseNetperfRow(_NETPERF_RR_OUTPUT)
    measurement = quic_transport_benchmark.Measurement(
        transport='TCP',
        throughput_mbps=12.0,
        delivered_bytes=2400000,
        elapsed_seconds=2.0,
        client_cpu=quic_transport_benchmark.CpuDelta(used_seconds=0.5),
        server_cpu=quic_transport_benchmark.CpuDelta(used_seconds=0.25),
        native={'rows': [quic_transport_benchmark.dataclasses.asdict(row)]},
    )
    samples = quic_transport_benchmark._BuildSamples(measurement, trial=1)
    by_name = {s.metric: s for s in samples}
    self.assertEqual(by_name['rr_requests_per_second'].value, 12000.0)
    self.assertAlmostEqual(by_name['rr_latency_p50'].value, 0.075)
    self.assertAlmostEqual(by_name['rr_latency_max'].value, 0.4)
    self.assertEqual(by_name['payload_throughput'].metadata['workload'], 'rr')

  @flagsaver.flagsaver(
      quic_transport_workload='bulk', quic_transport_rate_mbps=500
  )
  def testBuildPacingSamples(self):
    client = dict(_QUIC_CLIENT_RESULT)
    client['throughput_mbps'] = 495.0
    measurement = quic_transport_benchmark.Measurement(
        transport='QUIC',
        throughput_mbps=495.0,
        delivered_bytes=1024**3,
        elapsed_seconds=5.0,
        client_cpu=quic_transport_benchmark.CpuDelta(used_seconds=1.0),
        server_cpu=quic_transport_benchmark.CpuDelta(used_seconds=0.5),
        native={'client': client, 'server': _QUIC_SERVER_RESULT},
    )
    samples = quic_transport_benchmark._BuildSamples(measurement, trial=0)
    by_name = {s.metric: s for s in samples}
    self.assertEqual(by_name['target_throughput'].value, 500.0)
    self.assertAlmostEqual(by_name['pacing_error_percent'].value, 1.0)

  def testBuildNetperfSamples(self):
    row = quic_transport_benchmark.ParseNetperfRow(_NETPERF_OUTPUT)
    measurement = quic_transport_benchmark.Measurement(
        transport='TCP',
        throughput_mbps=row.throughput_mbps,
        delivered_bytes=row.bytes_sent,
        elapsed_seconds=2.0,
        client_cpu=quic_transport_benchmark.CpuDelta(
            used_seconds=0.5, softirq_seconds=0.05, utilization_percent=10.0
        ),
        server_cpu=quic_transport_benchmark.CpuDelta(
            used_seconds=0.25, softirq_seconds=0.02, utilization_percent=5.0
        ),
        native={
            'rows': [
                quic_transport_benchmark.dataclasses.asdict(row),
                quic_transport_benchmark.dataclasses.asdict(row),
            ]
        },
    )
    samples = quic_transport_benchmark._BuildSamples(measurement, trial=1)
    by_name = {s.metric: s for s in samples}
    self.assertEqual(by_name['payload_throughput'].value, 1000.5)
    self.assertEqual(by_name['netperf_local_cpu_utilization'].value, 50.0)
    self.assertEqual(by_name['netperf_remote_cpu_utilization'].value, 45.0)
    self.assertEqual(by_name['combined_cpu_seconds'].value, 0.75)
    self.assertEqual(by_name['payload_throughput'].metadata['transport'], 'TCP')
    self.assertEqual(by_name['payload_throughput'].metadata['trial'], 1)
    self.assertNotIn('handshake_latency', by_name)


class TrialRunnerTest(absltest.TestCase):

  def setUp(self):
    super().setUp()
    self.client_vm = mock.MagicMock()
    self.client_vm.name = 'client'
    self.client_vm.internal_ip = '10.0.0.2'
    self.server_vm = mock.MagicMock()
    self.server_vm.name = 'server'
    self.server_vm.internal_ip = '10.0.0.3'

  def testRunQuicTrial(self):
    def server_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(_QUIC_SERVER_RESULT), ''
      return '4321\n', ''

    def client_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(_QUIC_CLIENT_RESULT), ''
      return '', ''

    self.server_vm.RemoteCommand.side_effect = server_remote
    self.server_vm.TryRemoteCommand.return_value = True
    self.client_vm.RemoteCommand.side_effect = client_remote
    stat = quic_transport_benchmark.ProcStat(
        user=0, system=0, idle=0, softirq=0
    )
    end_stat = quic_transport_benchmark.ProcStat(
        user=100, system=20, idle=50, softirq=10
    )
    snapshots = [
        (0.0, stat),  # server start
        (0.01, stat),  # client start
        (3.01, end_stat),  # client end
        (3.05, end_stat),  # server end
    ]
    with mock.patch.object(
        quic_transport_benchmark, '_SnapshotCpu', side_effect=snapshots
    ):
      measurement = quic_transport_benchmark._RunQuicTrial(
          self.client_vm,
          self.server_vm,
          duration_seconds=3,
          tag='test',
          client_clk=100,
          server_clk=100,
      )
    self.assertEqual(measurement.transport, 'QUIC')
    self.assertEqual(measurement.throughput_mbps, 800.0)
    self.assertEqual(measurement.delivered_bytes, 100000000)
    self.assertAlmostEqual(measurement.client_cpu.used_seconds, 1.3)
    self.assertGreater(measurement.client_cpu.utilization_percent, 0.0)
    # Cleanup kills the server PID and removes temporary files.
    server_cmds = [
        c.args[0] for c in self.server_vm.RemoteCommand.call_args_list
    ]
    self.assertTrue(any(cmd.startswith('kill -9 4321') for cmd in server_cmds))
    self.assertTrue(any('rm -f' in cmd for cmd in server_cmds))

  def testRunQuicTrialByteMismatchRaises(self):
    bad_server = dict(_QUIC_SERVER_RESULT)
    bad_server['bytes_received'] = 999

    def server_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(bad_server), ''
      return '4321\n', ''

    def client_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(_QUIC_CLIENT_RESULT), ''
      return '', ''

    self.server_vm.RemoteCommand.side_effect = server_remote
    self.server_vm.TryRemoteCommand.return_value = True
    self.client_vm.RemoteCommand.side_effect = client_remote
    stat = quic_transport_benchmark.ProcStat()
    with mock.patch.object(
        quic_transport_benchmark,
        '_SnapshotCpu',
        side_effect=[(0.0, stat), (0.0, stat), (1.0, stat), (1.0, stat)],
    ):
      with self.assertRaises(errors.Benchmarks.RunError):
        quic_transport_benchmark._RunQuicTrial(
            self.client_vm,
            self.server_vm,
            1,
            'bad',
            100,
            100,
        )

  @flagsaver.flagsaver(
      quic_transport_workload='bulk',
      quic_transport_streams=1,
      quic_transport_quic_connections=6,
      quic_transport_quic_streams_per_connection=1,
      quic_transport_quic_workers=4,
      quic_transport_duration=1,
  )
  def testRunQuicMultiWorkerTrial(self):
    worker_connections = [2, 2, 1, 1]
    server_launch_commands = []
    client_launch_commands = []

    def make_client_result(index):
      return {
          'status': 'ok',
          'transport': 'QUIC',
          'implementation': 'QUICHE',
          'workload': 'bulk',
          'quic_version': 'RFCv1',
          'congestion_control': 'cubic',
          'connections': worker_connections[index],
          'streams': 1,
          'total_streams': worker_connections[index],
          'bytes_sent': 1000 * (index + 1),
          'throughput_mbps': 100.0 * (index + 1),
          'duration_seconds': 1.0,
          'transfer_duration_seconds': 1.0,
          'streams_acked': worker_connections[index],
          'handshake_seconds': 0.01 * (index + 1),
          'socket_buffer_requested_bytes': 1024 * 1024,
          'socket_buffer_effective_receive_bytes': 212992,
          'socket_buffer_effective_send_bytes': 212992,
          'cpu': {
              'transfer_total_seconds': 0.5 + 0.1 * index,
              'process_total_seconds': 1.0,
          },
          'quic': {
              'packets_received': 10 * (index + 1),
              'packets_retransmitted': index,
              'packets_lost': 0,
              'srtt_us': 100.0 * (index + 1),
          },
      }

    def make_server_result(index):
      return {
          'status': 'ok',
          'transport': 'QUIC',
          'implementation': 'QUICHE',
          'workload': 'bulk',
          'quic_version': 'RFCv1',
          'congestion_control': 'cubic',
          'connections': worker_connections[index],
          'streams': 1,
          'total_streams': worker_connections[index],
          'accepted_streams': worker_connections[index],
          'finished_streams': worker_connections[index],
          'bytes_received': 1000 * (index + 1),
          'throughput_mbps': 100.0 * (index + 1),
          'socket_buffer_effective_receive_bytes': 212992,
          'socket_buffer_effective_send_bytes': 212992,
          'cpu': {'transfer_total_seconds': 0.4 + 0.1 * index},
          'quic': {
              'packets_received': 10 * (index + 1),
              'packets_lost': 0,
              'srtt_us': 100.0 * (index + 1),
          },
      }

    def worker_index_from_path(cmd):
      match = re.search(r'_w(\d+)\.json$', cmd)
      self.assertIsNotNone(match, cmd)
      return int(match.group(1))

    def server_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        if cmd.endswith('.log'):
          return '', ''
        return json.dumps(make_server_result(worker_index_from_path(cmd))), ''
      if (
          cmd.startswith('rm -f') or cmd.startswith('kill -9')
      ) and 'nohup' not in cmd:
        return '', ''
      server_launch_commands.append(cmd)
      return f'{3000 + len(server_launch_commands)}\n', ''

    def client_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        if cmd.endswith('.log'):
          return '', ''
        return json.dumps(make_client_result(worker_index_from_path(cmd))), ''
      if (
          cmd.startswith('rm -f')
          or cmd.startswith('kill -9')
          or cmd.startswith('touch ')
      ) and 'nohup' not in cmd:
        return '', ''
      client_launch_commands.append(cmd)
      return '\n'.join(str(4000 + i) for i in range(4)) + '\n', ''

    self.server_vm.RemoteCommand.side_effect = server_remote
    self.server_vm.TryRemoteCommand.return_value = True
    self.client_vm.RemoteCommand.side_effect = client_remote
    self.client_vm.TryRemoteCommand.return_value = True
    stat = quic_transport_benchmark.ProcStat()
    end_stat = quic_transport_benchmark.ProcStat(user=100, idle=100)
    with mock.patch.object(
        quic_transport_benchmark,
        '_SnapshotCpu',
        side_effect=[
            (0.0, stat),
            (0.0, stat),
            (1.0, end_stat),
            (1.0, end_stat),
        ],
    ):
      measurement = quic_transport_benchmark._RunQuicTrial(
          self.client_vm,
          self.server_vm,
          duration_seconds=1,
          tag='workers',
          client_clk=100,
          server_clk=100,
      )

    self.assertEqual(measurement.transport, 'QUIC')
    self.assertEqual(measurement.throughput_mbps, 1000.0)
    self.assertEqual(measurement.delivered_bytes, 10000)
    self.assertEqual(measurement.native['workers'], 4)
    self.assertEqual(measurement.native['worker_connections'], [2, 2, 1, 1])
    self.assertEqual(
        measurement.native['worker_ports'], [4433, 4434, 4435, 4436]
    )
    self.assertEqual(
        measurement.native['client']['cpu']['transfer_total_seconds'], 2.6
    )
    self.assertEqual(
        measurement.native['server']['cpu']['transfer_total_seconds'], 2.2
    )
    self.assertEqual(measurement.native['client']['handshake_seconds'], 0.04)
    self.assertLen(server_launch_commands, 4)
    self.assertEqual(
        [cmd.split('--port=')[1].split()[0] for cmd in server_launch_commands],
        ['4433', '4434', '4435', '4436'],
    )
    self.assertEqual(
        sum('--connections=2' in cmd for cmd in server_launch_commands), 2
    )
    self.assertEqual(
        sum('--connections=1' in cmd for cmd in server_launch_commands), 2
    )
    self.assertLen(client_launch_commands, 1)
    launch = client_launch_commands[0]
    for port in (4433, 4434, 4435, 4436):
      self.assertIn(f'--port={port}', launch)
    self.assertEqual(launch.count('--start_file='), 4)
    self.assertIn('--ready_file=', launch)

    samples = quic_transport_benchmark._BuildSamples(measurement, trial=0)
    by_name = {s.metric: s for s in samples}
    self.assertEqual(by_name['payload_throughput'].value, 1000.0)
    self.assertEqual(by_name['quic_client_process_cpu_seconds'].value, 2.6)
    self.assertEqual(by_name['quic_server_process_cpu_seconds'].value, 2.2)
    self.assertEqual(by_name['handshake_latency'].value, 40.0)
    metadata = by_name['payload_throughput'].metadata
    self.assertEqual(metadata['quic_workers'], 4)
    self.assertEqual(metadata['quic_worker_connections'], [2, 2, 1, 1])
    self.assertEqual(metadata['quic_worker_ports'], [4433, 4434, 4435, 4436])

    cleanup_cmds = [
        c.args[0] for c in self.client_vm.RemoteCommand.call_args_list
    ]
    for pid in (4000, 4001, 4002, 4003):
      self.assertTrue(any(f'kill -9 {pid}' in cmd for cmd in cleanup_cmds))

  @flagsaver.flagsaver(
      quic_transport_workload='rr',
      quic_transport_request_bytes=64,
      quic_transport_socket_buffer_bytes=4096,
  )
  def testRunQuicRrTrial(self):
    client_result = {
        'status': 'ok',
        'bytes_sent': 640,
        'bytes_received': 640,
        'throughput_mbps': 1.0,
        'requests_completed': 10,
        'requests_per_second': 10.0,
        'latency_mean_seconds': 0.0002,
        'latency_p50_seconds': 0.0002,
        'latency_p99_seconds': 0.0005,
        'handshake_seconds': 0.004,
        'quic': {},
    }
    server_result = {
        'status': 'ok',
        'bytes_received': 640,
        'bytes_sent': 640,
        'throughput_mbps': 1.0,
    }

    def server_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(server_result), ''
      return '4321\n', ''

    def client_remote(cmd, **kwargs):
      del kwargs
      if cmd.startswith('cat '):
        return json.dumps(client_result), ''
      return '', ''

    self.server_vm.RemoteCommand.side_effect = server_remote
    self.server_vm.TryRemoteCommand.return_value = True
    self.client_vm.RemoteCommand.side_effect = client_remote
    stat = quic_transport_benchmark.ProcStat()
    end_stat = quic_transport_benchmark.ProcStat(user=100, idle=100)
    with mock.patch.object(
        quic_transport_benchmark,
        '_SnapshotCpu',
        side_effect=[
            (0.0, stat),
            (0.0, stat),
            (1.0, end_stat),
            (1.0, end_stat),
        ],
    ):
      measurement = quic_transport_benchmark._RunQuicTrial(
          self.client_vm,
          self.server_vm,
          duration_seconds=1,
          tag='rr',
          client_clk=100,
          server_clk=100,
      )
    self.assertEqual(measurement.transport, 'QUIC')
    self.assertEqual(measurement.delivered_bytes, 640)
    client_cmds = [
        c.args[0] for c in self.client_vm.RemoteCommand.call_args_list
    ]
    self.assertTrue(
        any(
            '--workload=rr' in cmd and '--request_bytes=64' in cmd
            for cmd in client_cmds
        )
    )

  def testRunNetperfTrial(self):
    payload = ([_NETPERF_OUTPUT], [''], [0], 1.0, 1.1)
    self.client_vm.RemoteCommand.return_value = (json.dumps(payload), '')
    stat = quic_transport_benchmark.ProcStat()
    with mock.patch.object(
        quic_transport_benchmark,
        '_SnapshotCpu',
        side_effect=[(0.0, stat), (0.0, stat), (2.0, stat), (2.0, stat)],
    ):
      measurement = quic_transport_benchmark._RunNetperfTrial(
          self.client_vm,
          self.server_vm,
          'TCP',
          2,
          'tcp',
          100,
          100,
      )
    self.assertEqual(measurement.transport, 'TCP')
    self.assertAlmostEqual(measurement.throughput_mbps, 1000.5)
    self.assertEqual(measurement.delivered_bytes, 250125000)
    self.assertEqual(measurement.native['rows'][0]['throughput_mbps'], 1000.5)
    cmd = self.client_vm.RemoteCommand.call_args.args[0]
    self.assertIn('--netperf_cmd=', cmd)
    self.assertIn('-c -C --', cmd)
    self.assertIn('--num_streams=1', cmd)

  @flagsaver.flagsaver(
      quic_transport_workload='rr', quic_transport_request_bytes=64
  )
  def testRunNetperfRrTrial(self):
    payload = ([_NETPERF_RR_OUTPUT], [''], [0], 1.0, 1.1)
    self.client_vm.RemoteCommand.return_value = (json.dumps(payload), '')
    stat = quic_transport_benchmark.ProcStat()
    with mock.patch.object(
        quic_transport_benchmark,
        '_SnapshotCpu',
        side_effect=[(0.0, stat), (0.0, stat), (2.0, stat), (2.0, stat)],
    ):
      measurement = quic_transport_benchmark._RunNetperfTrial(
          self.client_vm,
          self.server_vm,
          'TCP',
          2,
          'tcp_rr',
          100,
          100,
      )
    self.assertEqual(measurement.transport, 'TCP')
    self.assertAlmostEqual(measurement.throughput_mbps, 6.144)
    self.assertEqual(measurement.delivered_bytes, 2400000)
    self.assertEqual(
        measurement.native['rows'][0]['transactions_per_second'], 12000.0
    )
    cmd = self.client_vm.RemoteCommand.call_args.args[0]
    self.assertIn('-d RR -r 64,64', cmd)

  def testWaitForFileTimeout(self):
    vm = mock.MagicMock()
    vm.name = 'server'
    vm.TryRemoteCommand.return_value = False
    with mock.patch.object(
        quic_transport_benchmark.time, 'monotonic', side_effect=[0, 0.1, 2]
    ):
      with mock.patch.object(quic_transport_benchmark.time, 'sleep'):
        with self.assertRaises(errors.Benchmarks.RunError):
          quic_transport_benchmark._WaitForFile(vm, '/tmp/x', 1, 'result')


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
        quic_transport_benchmark.quiche, 'PrepareClientVM'
    ) as mock_prepare_client:
      with mock.patch.object(
          quic_transport_benchmark.data,
          'ResourcePath',
          return_value='/local/netperf_test.py',
      ):
        with mock.patch.object(
            quic_transport_benchmark.background_tasks,
            'RunThreaded',
            side_effect=lambda fn, vms: [fn(vm) for vm in vms],
        ):
          quic_transport_benchmark.Prepare(spec)
    server_vm.Install.assert_any_call('quiche')
    client_vm.Install.assert_any_call('netperf')
    server_vm.Install.assert_any_call('netperf')
    mock_prepare_client.assert_called_once_with(client_vm)
    server_vm.MoveFile.assert_called_once_with(
        client_vm, quiche.QUICHE_BENCH_PATH, quiche.QUICHE_BENCH_PATH
    )
    client_vm.PushFile.assert_called_once_with(
        '/local/netperf_test.py',
        quic_transport_benchmark._NETPERF_SCRIPT_PATH,
    )
    allow_calls = [c.args for c in server_vm.AllowPort.call_args_list]
    self.assertIn((4433,), allow_calls)
    self.assertTrue(any(args[0] == 20400 for args in allow_calls))
    commands = [c.args[0] for c in server_vm.RemoteCommand.call_args_list]
    self.assertTrue(any('openssl req' in cmd for cmd in commands))
    self.assertTrue(any('netserver' in cmd for cmd in commands))
    self.assertTrue(spec.always_call_cleanup)

  @flagsaver.flagsaver(
      quic_transport_quic_connections=6,
      quic_transport_quic_workers=4,
  )
  def testPrepareAllowsQuicWorkerPortRange(self):
    spec, client_vm, server_vm = self._BenchmarkSpec()
    with mock.patch.object(quic_transport_benchmark.quiche, 'PrepareClientVM'):
      with mock.patch.object(
          quic_transport_benchmark.data,
          'ResourcePath',
          return_value='/local/netperf_test.py',
      ):
        with mock.patch.object(
            quic_transport_benchmark.background_tasks,
            'RunThreaded',
            side_effect=lambda fn, vms: [fn(vm) for vm in vms],
        ):
          quic_transport_benchmark.Prepare(spec)
    allow_calls = [c.args for c in server_vm.AllowPort.call_args_list]
    self.assertIn((4433, 4436), allow_calls)

  @flagsaver.flagsaver(
      quic_transport_quic_connections=6,
      quic_transport_quic_workers=8,
  )
  def testPrepareRejectsTooManyWorkers(self):
    spec, _, _ = self._BenchmarkSpec()
    with self.assertRaises(errors.Benchmarks.PrepareException):
      quic_transport_benchmark.Prepare(spec)

  @flagsaver.flagsaver(quic_transport_netem_delay_ms=5)
  def testCleanupRemovesNetem(self):
    spec, client_vm, server_vm = self._BenchmarkSpec()
    with mock.patch.object(
        quic_transport_benchmark, 'RemoveNetem'
    ) as mock_remove_netem:
      quic_transport_benchmark.Cleanup(spec)
    mock_remove_netem.assert_has_calls(
        [mock.call(client_vm), mock.call(server_vm)]
    )

  @flagsaver.flagsaver(
      quic_transport_transports=['QUIC', 'TCP'],
      quic_transport_duration=5,
      quic_transport_warmup_duration=1,
      quic_transport_trials=2,
  )
  def testRunWarmupAndAlternatingTrials(self):
    spec, _, _ = self._BenchmarkSpec()
    calls = []

    def fake_run(
        client,
        server,
        transport,
        duration,
        tag,
        client_clk,
        server_clk,
        **kwargs,
    ):
      del client, server, client_clk, server_clk, kwargs
      calls.append((transport, duration, tag))
      return quic_transport_benchmark.Measurement(
          transport=transport,
          throughput_mbps=100.0,
          delivered_bytes=1024**3,
          elapsed_seconds=float(duration),
          client_cpu=quic_transport_benchmark.CpuDelta(used_seconds=0.5),
          server_cpu=quic_transport_benchmark.CpuDelta(used_seconds=0.5),
          native={
              'client': _QUIC_CLIENT_RESULT,
              'server': _QUIC_SERVER_RESULT,
              'rows': [
                  quic_transport_benchmark.dataclasses.asdict(
                      quic_transport_benchmark.ParseNetperfRow(_NETPERF_OUTPUT)
                  )
              ],
          },
      )

    with mock.patch.object(
        quic_transport_benchmark, 'GetClkTck', return_value=100
    ):
      with mock.patch.object(
          quic_transport_benchmark, '_RunMeasurement', side_effect=fake_run
      ):
        samples = quic_transport_benchmark.Run(spec)
    self.assertEqual(
        calls,
        [
            ('QUIC', 1, 'warmup_quic'),
            ('TCP', 1, 'warmup_tcp'),
            ('QUIC', 5, 'quic_0'),
            ('TCP', 5, 'tcp_0'),
            ('TCP', 5, 'tcp_1'),
            ('QUIC', 5, 'quic_1'),
        ],
    )
    self.assertTrue(samples)

  def testCleanup(self):
    spec, client_vm, server_vm = self._BenchmarkSpec()
    quic_transport_benchmark.Cleanup(spec)
    server_cmds = [c.args[0] for c in server_vm.RemoteCommand.call_args_list]
    self.assertTrue(any('pkill -x netserver' in cmd for cmd in server_cmds))
    self.assertTrue(any('pkill -x quic_bench' in cmd for cmd in server_cmds))
    client_cmds = [c.args[0] for c in client_vm.RemoteCommand.call_args_list]
    self.assertTrue(any('rm -f' in cmd for cmd in client_cmds))


if __name__ == '__main__':
  unittest.main()
