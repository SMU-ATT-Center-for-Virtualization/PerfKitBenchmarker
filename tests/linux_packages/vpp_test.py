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
"""Tests for the vpp Linux package helpers."""

import json

from absl import flags
from absl.testing import absltest
from absl.testing import flagsaver
from absl.testing import parameterized
import mock
from perfkitbenchmarker import errors
from perfkitbenchmarker.linux_packages import vpp
from tests import pkb_common_test_case

FLAGS = flags.FLAGS
FLAGS.mark_as_parsed()


def _NicConfig(**overrides):
  values = dict(
      interface='nic1',
      pci_bdf='0000:03:00.0',
      driver='gve',
      numa_node=1,
      ipv4_address='10.0.0.2',
      ipv4_prefixlen=32,
      subnet_cidr='10.0.0.0/24',
      gateway_ip='10.0.0.1',
      gateway_mac='42:01:0a:00:00:01',
      mtu=1460,
  )
  values.update(overrides)
  return vpp.NicConfig(**values)


def _NodeState(**nic_overrides):
  layout = vpp.AllocateCoreLayout(
      numa_node=1,
      cpus=list(range(0, 16)),
      num_workers=4,
      num_ranks=4,
  )
  return vpp.VppNodeState(nic=_NicConfig(**nic_overrides), core_layout=layout)


class CpulistAndCoreLayoutTest(pkb_common_test_case.PkbCommonTestCase):

  def testParseCpulist(self):
    self.assertEqual(
        vpp.ParseCpulist('0-2,8,10-11\n'), [0, 1, 2, 8, 10, 11]
    )

  def testParseCpulistRejectsInvalidRange(self):
    with self.assertRaises(ValueError):
      vpp.ParseCpulist('4-2')

  def testAllocateCoreLayoutDistributesRemainderToLowestRanks(self):
    layout = vpp.AllocateCoreLayout(
        numa_node=1,
        cpus=list(range(0, 16)),
        num_workers=4,
        num_ranks=4,
    )
    self.assertEqual(layout.numa_node, 1)
    self.assertEqual(layout.main_core, 1)
    self.assertEqual(layout.worker_cores, (2, 3, 4, 5))
    self.assertEqual(
        layout.rank_cores,
        ((6, 7, 8), (9, 10, 11), (12, 13), (14, 15)),
    )

  def testAllocateCoreLayoutExcludesCpuZero(self):
    layout = vpp.AllocateCoreLayout(
        numa_node=0,
        cpus=[0, 1, 2, 3],
        num_workers=1,
        num_ranks=1,
    )
    self.assertEqual(layout.main_core, 1)
    self.assertEqual(layout.worker_cores, (2,))
    self.assertEqual(layout.rank_cores, ((3,),))

  def testAllocateCoreLayoutFailsWhenInsufficientCores(self):
    with self.assertRaisesRegex(
        errors.Benchmarks.UnsupportedConfigError, 'requires 4'
    ):
      vpp.AllocateCoreLayout(
          numa_node=0,
          cpus=[0, 1, 2],
          num_workers=1,
          num_ranks=2,
      )

  @mock.patch.object(vpp, 'GetOnlineCpusForNumaNode')
  @mock.patch.object(vpp, 'CaptureNicConfig')
  @mock.patch.object(vpp, 'DiscoverGceNetworkInterfaces')
  def testCaptureNodeState(
      self, discover_interfaces, capture_nic, get_cpus
  ):
    discover_interfaces.return_value = vpp.NetworkInterfaces(
        control='ens7', data='ens8'
    )
    capture_nic.return_value = _NicConfig(interface='ens8')
    get_cpus.return_value = list(range(0, 16))
    state = vpp.CaptureNodeState(
        mock.MagicMock(), num_workers=4, num_ranks=4
    )
    self.assertEqual(state.nic, _NicConfig(interface='ens8'))
    self.assertEqual(state.control_interface, 'ens7')
    self.assertEqual(state.core_layout.worker_cores, (2, 3, 4, 5))
    capture_nic.assert_called_once_with(
        mock.ANY, interface='ens8', interface_index=1
    )
    get_cpus.assert_called_once_with(mock.ANY, 1)


class NicCaptureAndStateTest(pkb_common_test_case.PkbCommonTestCase):

  def testParseIpLinkMacMapWithPredictableNames(self):
    output = (
        '1: lo: <LOOPBACK,UP> mtu 65536 qdisc noqueue state UNKNOWN'
        ' mode DEFAULT group default qlen 1000\\    link/loopback'
        ' 00:00:00:00:00:00 brd 00:00:00:00:00:00\n'
        '2: ens7: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 8896 qdisc mq'
        ' state UP mode DEFAULT group default qlen 1000\\    link/ether'
        ' 42:01:0a:00:02:03 brd ff:ff:ff:ff:ff:ff\n'
        '3: ens8: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 8896 qdisc mq'
        ' state UP mode DEFAULT group default qlen 1000\\    link/ether'
        ' 42:01:0a:00:03:03 brd ff:ff:ff:ff:ff:ff\n'
    )
    self.assertEqual(
        vpp.ParseIpLinkMacMap(output),
        {
            '42:01:0a:00:02:03': 'ens7',
            '42:01:0a:00:03:03': 'ens8',
        },
    )

  def testDiscoverGceNetworkInterfacesByMetadataMac(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        (
            'nic0=42:01:0a:00:02:03\n'
            'nic1=42:01:0a:00:03:03\n',
            '',
        ),
        (
            '1: lo: <LOOPBACK,UP> mtu 65536 qdisc noqueue state UNKNOWN'
            ' mode DEFAULT group default qlen 1000'
            '\\    link/loopback 00:00:00:00:00:00'
            ' brd 00:00:00:00:00:00\n'
            '2: ens7: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 8896'
            ' qdisc mq state UP mode DEFAULT group default qlen 1000'
            '\\    link/ether 42:01:0a:00:02:03'
            ' brd ff:ff:ff:ff:ff:ff\n'
            '3: ens8: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 8896'
            ' qdisc mq state UP mode DEFAULT group default qlen 1000'
            '\\    link/ether 42:01:0a:00:03:03'
            ' brd ff:ff:ff:ff:ff:ff\n',
            '',
        ),
    ]
    interfaces = vpp.DiscoverGceNetworkInterfaces(vm)
    self.assertEqual(interfaces.control, 'ens7')
    self.assertEqual(interfaces.data, 'ens8')

  def testDiscoverGceNetworkInterfacesRejectsMissingMac(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        ('nic0=42:01:0a:00:02:03\nnic1=42:01:0a:00:99:99\n', ''),
        (
            '2: ens7: <BROADCAST> mtu 8896'
            '\\    link/ether 42:01:0a:00:02:03 brd ff:ff:ff:ff:ff:ff\n',
            '',
        ),
    ]
    with self.assertRaisesRegex(
        errors.Setup.InvalidSetupError, 'Unable to match GCE NIC MAC'
    ):
      vpp.DiscoverGceNetworkInterfaces(vm)

  def testCaptureNicConfig(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        (
            '2: nic1    inet 10.0.0.2/32 scope global nic1'
            '\\       valid_lft forever preferred_lft forever\n',
            '',
        ),
        ('0000:03:00.0\n', ''),
        ('gve\n', ''),
        ('1\n', ''),
        ('1460\n', ''),
        ('default via 10.0.0.1 dev nic1 proto dhcp'
         ' src 10.0.0.2 metric 100\n', ''),
        ('255.255.255.0\n', ''),
        ('10.0.0.1 dev nic1 lladdr 42:01:0a:00:00:01 REACHABLE\n', ''),
    ]
    nic = vpp.CaptureNicConfig(vm)
    self.assertEqual(
        nic,
        _NicConfig(),
    )
    self.assertEqual(nic.vpp_interface_name, 'data0')
    self.assertLen(vm.RemoteCommand.call_args_list, 8)

  def testCaptureNicConfigFallsBackFromMinusOneNumaNode(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        ('inet 10.0.0.2/32 scope global nic1\n', ''),
        ('0000:03:00.0\n', ''),
        ('gve\n', ''),
        ('-1\n', ''),
        ('1460\n', ''),
        ('default via 10.0.0.1 dev nic1\n', ''),
        ('10.0.0.0/24\n', ''),
        ('10.0.0.1 dev nic1 lladdr 42:01:0a:00:00:01 STALE\n', ''),
    ]
    nic = vpp.CaptureNicConfig(vm)
    self.assertEqual(nic.numa_node, 0)
    self.assertEqual(nic.subnet_cidr, '10.0.0.0/24')

  def testCaptureNicConfigUsesSubnetRouteWhenNoDefaultRoute(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        (
            '3: ens8    inet 10.0.3.5/32 metric 100 scope global dynamic'
            ' ens8\\       valid_lft 3568sec preferred_lft 3568sec\n',
            '',
        ),
        ('0000:00:08.0\n', ''),
        ('gve\n', ''),
        ('0\n', ''),
        ('8896\n', ''),
        (
            '10.0.3.0/24 via 10.0.3.1 dev ens8 proto dhcp'
            ' src 10.0.3.5 metric 100\n',
            '',
        ),
        ('255.255.255.0\n', ''),
        ('10.0.3.1 dev ens8 lladdr 42:01:0a:00:03:01 REACHABLE\n', ''),
    ]
    nic = vpp.CaptureNicConfig(vm, interface='ens8', interface_index=1)
    self.assertEqual(nic.interface, 'ens8')
    self.assertEqual(nic.ipv4_address, '10.0.3.5')
    self.assertEqual(nic.subnet_cidr, '10.0.3.0/24')
    self.assertEqual(nic.gateway_ip, '10.0.3.1')
    self.assertEqual(nic.mtu, 8896)
    route_cmd = vm.RemoteCommand.call_args_list[5].args[0]
    self.assertIn('route show dev ens8', route_cmd)
    subnetmask_cmd = vm.RemoteCommand.call_args_list[6].args[0]
    self.assertIn('network-interfaces/1/subnetmask', subnetmask_cmd)

  def testCaptureNicConfigFallsBackToMetadataGateway(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        ('inet 10.0.3.5/32 scope global ens8\n', ''),
        ('0000:00:08.0\n', ''),
        ('gve\n', ''),
        ('0\n', ''),
        ('8896\n', ''),
        ('10.0.3.5 dev ens8 proto kernel scope link src 10.0.3.5\n', ''),
        ('255.255.255.0\n', ''),
        ('10.0.3.1\n', ''),
        ('10.0.3.1 dev ens8 lladdr 42:01:0a:00:03:01 REACHABLE\n', ''),
    ]
    nic = vpp.CaptureNicConfig(vm, interface='ens8', interface_index=1)
    self.assertEqual(nic.gateway_ip, '10.0.3.1')
    gateway_cmd = vm.RemoteCommand.call_args_list[7].args[0]
    self.assertIn('network-interfaces/1/gateway', gateway_cmd)

  def testCaptureNicConfigDerivesGatewayFromSubnetCidr(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        ('inet 10.0.3.5/32 scope global ens8\n', ''),
        ('0000:00:08.0\n', ''),
        ('gve\n', ''),
        ('0\n', ''),
        ('8896\n', ''),
        ('', ''),
        ('255.255.255.0\n', ''),
        ('', ''),
        ('10.0.3.1 dev ens8 lladdr 42:01:0a:00:03:01 STALE\n', ''),
    ]
    nic = vpp.CaptureNicConfig(vm, interface='ens8', interface_index=1)
    self.assertEqual(nic.gateway_ip, '10.0.3.1')

  def testParseGatewayFromRoutesPrefersCoveringRoute(self):
    routes = (
        '10.0.9.0/24 via 10.0.9.1 dev ens9 proto dhcp\n'
        '10.0.3.0/24 via 10.0.3.1 dev ens8 proto dhcp\n'
    )
    self.assertEqual(
        vpp.ParseGatewayFromRoutes(routes, '10.0.3.5'), '10.0.3.1'
    )
    self.assertEqual(
        vpp.ParseGatewayFromRoutes(
            'default via 10.0.2.1 dev ens7\n'
            '10.0.3.0/24 via 10.0.3.1 dev ens8\n',
            '10.0.3.5',
        ),
        '10.0.2.1',
    )
    self.assertIsNone(vpp.ParseGatewayFromRoutes('', '10.0.3.5'))

  def testDeriveGatewayFromSubnetCidr(self):
    self.assertEqual(
        vpp.DeriveGatewayFromSubnetCidr('10.0.3.0/24', '10.0.3.5'),
        '10.0.3.1',
    )
    with self.assertRaises(errors.Setup.InvalidSetupError):
      vpp.DeriveGatewayFromSubnetCidr('10.0.3.0/32', '10.0.3.1')

  def testCaptureNicConfigRejectsNonGveNIC(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.side_effect = [
        ('inet 10.0.0.2/32 scope global nic1\n', ''),
        ('0000:03:00.0\n', ''),
        ('virtio_net\n', ''),
    ]
    with self.assertRaisesRegex(
        errors.Setup.InvalidSetupError, 'must be gve-backed'
    ):
      vpp.CaptureNicConfig(vm)

  def testParseSubnetCidrHandlesNetmaskAndCidr(self):
    self.assertEqual(
        vpp.ParseSubnetCidr('255.255.240.0', '10.0.0.2'), '10.0.0.0/20'
    )
    self.assertEqual(
        vpp.ParseSubnetCidr('10.128.0.0/20', '10.128.0.2'),
        '10.128.0.0/20',
    )

  def testSaveAndLoadNodeStateRoundTrip(self):
    state = _NodeState()
    vm = mock.MagicMock()
    vpp.SaveNodeState(vm, state)
    save_cmd = vm.RemoteCommand.call_args.args[0]
    self.assertIn(vpp.NIC1_METADATA_PATH, save_cmd)
    self.assertIn('"pci_bdf": "0000:03:00.0"', save_cmd)
    payload = save_cmd.split("<<'EOF'\n", 1)[1].rsplit('\nEOF', 1)[0]
    self.assertEqual(
        json.loads(payload),
        state.ToDict(),
    )

    vm.RemoteCommand.reset_mock()
    vm.RemoteCommand.return_value = (payload, '')
    loaded = vpp.LoadNodeState(vm)
    self.assertEqual(loaded, state)

  def testLoadNodeStateRejectsMalformedJSON(self):
    vm = mock.MagicMock()
    vm.RemoteCommand.return_value = ('not-json', '')
    with self.assertRaises(errors.Setup.InvalidSetupError):
      vpp.LoadNodeState(vm)


class MtuValidationTest(pkb_common_test_case.PkbCommonTestCase):

  def testBaselineMtuDefaultsToAdvertised(self):
    self.assertEqual(vpp.ValidateBaselineMtu(None, 8896), 8896)

  def testBaselineMtuAllowsAtMostAdvertised(self):
    self.assertEqual(vpp.ValidateBaselineMtu(1460, 1460), 1460)
    self.assertEqual(vpp.ValidateBaselineMtu(1280, 1460), 1280)

  def testBaselineMtuRejectsAboveAdvertised(self):
    with self.assertRaises(errors.Config.InvalidValue):
      vpp.ValidateBaselineMtu(8896, 1460)

  def testVppMtuRejectsAboveAdvertised(self):
    with self.assertRaises(errors.Config.InvalidValue):
      vpp.ValidateVppMtu(8896, 1460)


class TemplateRenderingTest(pkb_common_test_case.PkbCommonTestCase):

  def setUp(self):
    super().setUp()
    self.nic = _NicConfig()
    self.layout = _NodeState().core_layout

  def testStartupTemplate(self):
    rendered = vpp.RenderStartupConfig(
        self.nic, self.layout, rx_queues=2, tx_queues=3
    )
    self.assertIn('main-core 1', rendered)
    self.assertIn('corelist-workers 2,3,4,5', rendered)
    self.assertIn('dev 0000:03:00.0', rendered)
    self.assertIn('name data0', rendered)
    self.assertIn('num-rx-queues 2', rendered)
    self.assertIn('num-tx-queues 3', rendered)
    self.assertIn('no-multi-seg', rendered)
    self.assertIn('no-tx-checksum-offload', rendered)
    self.assertIn('tcp {\n  mtu 1460\n  no-csum-offload\n}', rendered)
    self.assertIn('api-segment {\n  gid vpp\n}', rendered)
    self.assertIn('plugin linux_cp_plugin.so { enable }', rendered)
    self.assertIn('plugin linux_nl_plugin.so { enable }', rendered)
    self.assertIn('use-app-socket-api', rendered)
    self.assertNotIn('no-multi-seg\n    no-tx-checksum-offload', rendered)

  def testBootstrapTemplate(self):
    rendered = vpp.RenderBootstrapConfig(self.nic, mtu=1460)
    self.assertIn('lcp create data0 host-if vpp0', rendered)
    self.assertIn('set interface mtu packet 1460 data0', rendered)
    self.assertIn(
        'set interface ip address data0 10.0.0.2/32',
        rendered,
    )
    self.assertIn(
        'set ip neighbor static data0 10.0.0.1 42:01:0a:00:00:01',
        rendered,
    )
    self.assertIn(
        'ip route add 10.0.0.0/24 via 10.0.0.1 data0',
        rendered,
    )
    self.assertNotIn('0.0.0.0/0', rendered)

  @flagsaver.flagsaver(vpp_ldp_sid_bit=12)
  def testVclAndRunScriptTemplates(self):
    vcl = vpp.RenderVclConfig(fifo_size_mb=8)
    self.assertIn(vpp.VPP_APP_SOCKET_DIR, vcl)
    self.assertIn('app-scope-local', vcl)
    self.assertIn('app-scope-global', vcl)
    self.assertIn('rx-fifo-size 8388608', vcl)
    self.assertIn('tx-fifo-size 8388608', vcl)

    script = vpp.RenderRunScript(
        rank_cores=((6, 7, 8), (9, 10, 11)),
        extra_env={'NCCL_DEBUG': 'INFO'},
        socket_nthreads='1',
    )
    self.assertIn(f'export VCL_CONFIG={vpp.VPP_VCL_CONF_PATH}', script)
    self.assertIn(f'LD_PRELOAD_PATH={vpp.VPP_LDP_PRELOAD_PATH}', script)
    self.assertNotIn('export LD_PRELOAD=', script)
    self.assertIn('export LDP_SID_BIT=12', script)
    self.assertIn('export NCCL_SOCKET_IFNAME=vpp0', script)
    self.assertIn('export NCCL_DEBUG=INFO', script)
    self.assertIn('0) CORE_LIST="6,7,8" ;;', script)
    self.assertIn('1) CORE_LIST="9,10,11" ;;', script)
    self.assertIn(
        'exec taskset -c "${CORE_LIST}" env'
        ' LD_PRELOAD="${LD_PRELOAD_PATH}"',
        script,
    )
    self.assertNotIn('sg vpp', script)


class VppCounterTest(pkb_common_test_case.PkbCommonTestCase):

  SHOW_INTERFACE = """\
              Name               Idx    State  MTU (L3/IPv4)   Counter   Count
VirtualFunctionEthernet0000:03:00.0   1      up          1460
  rx packets                          10
  rx bytes                          1000
  tx packets                          20
  tx bytes                          2000
tap0                                  2      up          1460
  rx packets                           1
  rx bytes                           100
  tx packets                           2
  tx bytes                           200
"""

  def testParseVppInterfaceCounters(self):
    counters = vpp.ParseVppInterfaceCounters(self.SHOW_INTERFACE)
    nic = counters['VirtualFunctionEthernet0000:03:00.0']
    tap = counters['tap0']
    self.assertEqual((nic.rx_bytes, nic.tx_bytes), (1000, 2000))
    self.assertEqual((tap.rx_bytes, tap.tx_bytes), (100, 200))

  def testParseVppSessionCount(self):
    self.assertEqual(vpp.ParseVppSessionCount('Sessions: 42\n'), 42)
    self.assertEqual(
        vpp.ParseVppSessionCount(
            'Sessions:\n'
            '  [0:0:0] 10.0.0.2:1234 -> 10.0.0.3:5678\n'
            '  [0:0:1] 10.0.0.2:1235 -> 10.0.0.3:5679\n'
        ),
        2,
    )
    self.assertEqual(
        vpp.ParseVppSessionCount(
            'Thread 0: no sessions\n'
            'Thread 1: 3 sessions\n'
        ),
        3,
    )
    self.assertEqual(
        vpp.ParseVppSessionCount(
            'Thread 0: active sessions 2 closed 1\n'
            'Thread 1: active sessions 4\n'
        ),
        6,
    )

  def testParseVppPingReceived(self):
    self.assertEqual(
        vpp.ParseVppPingReceived(
            'Statistics: 3 sent, 3 received, 0% packet loss\n'
        ),
        3,
    )
    with self.assertRaises(errors.Setup.InvalidSetupError):
      vpp.ParseVppPingReceived('unexpected ping output')

  def testCheckFastPathAllowsIdleTap0(self):
    before = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                1000, 2000
            ),
            'tap0': vpp.VppInterfaceCounters(100, 200),
        },
        session_count=1,
    )
    after = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                10_001_000, 20_002_000
            ),
            'tap0': vpp.VppInterfaceCounters(101, 200),
        },
        session_count=3,
    )
    deltas = vpp.CheckFastPath(
        before,
        after,
        nic_interface='VirtualFunctionEthernet0000:03:00.0',
    )
    self.assertEqual(
        deltas['VirtualFunctionEthernet0000:03:00.0'].total_bytes,
        30_000_000,
    )
    self.assertEqual(deltas['tap0'].total_bytes, 1)

  def testCheckFastPathAllowsTapNoiseBelowFloor(self):
    before = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                0, 0
            ),
            'tap0': vpp.VppInterfaceCounters(0, 0),
        }
    )
    after = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                10_000_000, 10_000_000
            ),
            'tap0': vpp.VppInterfaceCounters(
                vpp.TAP0_LEAK_FLOOR_BYTES // 2, 0
            ),
        }
    )
    vpp.CheckFastPath(
        before,
        after,
        nic_interface='VirtualFunctionEthernet0000:03:00.0',
    )

  def testCheckFastPathRaisesOnTap0BulkLeak(self):
    before = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                0, 0
            ),
            'tap0': vpp.VppInterfaceCounters(0, 0),
        },
        session_count=1,
    )
    after = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                1_000_000, 1_000_000
            ),
            'tap0': vpp.VppInterfaceCounters(2_000_000, 3_000_000),
        },
        session_count=5,
    )
    with self.assertRaisesRegex(
        errors.Benchmarks.RunError, 'VPP fast-path leak detected'
    ) as ctx:
      vpp.CheckFastPath(
          before,
          after,
          nic_interface='VirtualFunctionEthernet0000:03:00.0',
      )
    self.assertIn('rx_bytes_delta=2000000', str(ctx.exception))
    self.assertIn('sessions_before=1, sessions_after=5', str(ctx.exception))

  def testCheckFastPathRaisesWhenOnlyTap0IsActive(self):
    before = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                0, 0
            ),
            'tap0': vpp.VppInterfaceCounters(0, 0),
        }
    )
    after = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': vpp.VppInterfaceCounters(
                0, 0
            ),
            'tap0': vpp.VppInterfaceCounters(2_000_000, 0),
        }
    )
    with self.assertRaises(errors.Benchmarks.RunError):
      vpp.CheckFastPath(
          before,
          after,
          nic_interface='VirtualFunctionEthernet0000:03:00.0',
      )

  def testCheckFastPathDetectsLinuxCpTapName(self):
    before = vpp.VppSnapshot(
        interfaces={
            'data0': vpp.VppInterfaceCounters(0, 0),
            'tap4096': vpp.VppInterfaceCounters(0, 0),
        }
    )
    after = vpp.VppSnapshot(
        interfaces={
            'data0': vpp.VppInterfaceCounters(1_000_000, 1_000_000),
            'tap4096': vpp.VppInterfaceCounters(2_000_000, 3_000_000),
        }
    )
    with self.assertRaisesRegex(
        errors.Benchmarks.RunError, r'TAP\(tap4096\)'
    ):
      vpp.CheckFastPath(before, after, nic_interface='data0')


class EnsureNicModeTest(pkb_common_test_case.PkbCommonTestCase):

  def setUp(self):
    super().setUp()
    self.vm = mock.MagicMock()
    self.vm.RemoteCommand.return_value = ('', '')
    self.vm.RobustRemoteCommand.return_value = ('', '')
    self.state = _NodeState()

  def _Commands(self):
    return [call.args[0] for call in self.vm.RemoteCommand.call_args_list]

  def testEnsureNicModeRejectsInvalidMode(self):
    with self.assertRaises(ValueError):
      vpp.EnsureNicMode(self.vm, 'bogus', self.state)

  @mock.patch.object(vpp, 'RenderVppConfigs')
  def testEnsureNicModeVppTransitions(self, render_configs):
    def remote(cmd, **_):
      if 'systemctl is-active vpp' in cmd:
        return ('inactive\n', '')
      return ('', '')

    self.vm.RemoteCommand.side_effect = remote
    vpp.EnsureNicMode(self.vm, 'vpp', self.state)

    commands = self._Commands()
    joined = '\n'.join(commands)
    self.assertIn('enable_unsafe_noiommu_mode', joined)
    self.assertIn('hugepages-2048kB/nr_hugepages', joined)
    self.assertIn('driver_override', joined)
    self.assertIn('target=vfio-pci', joined)
    self.assertIn('systemctl start vpp', joined)
    self.assertIn('ip link show dev vpp0', joined)
    self.assertNotIn('nic0', joined)
    render_configs.assert_called_once_with(self.vm, self.state)

  @mock.patch.object(vpp, 'RenderVppConfigs')
  @mock.patch.object(vpp, 'IsVppRunning', return_value=True)
  def testEnsureNicModeVppIsIdempotentWhenRunning(
      self, is_running, render_configs
  ):
    vpp.EnsureNicMode(self.vm, 'vpp', self.state)
    self.assertEqual(
        self._Commands(), ['ip link show dev vpp0 >/dev/null 2>&1']
    )
    render_configs.assert_not_called()
    is_running.assert_called_once_with(self.vm)

  @mock.patch.object(vpp, 'RenderVppConfigs')
  @mock.patch.object(vpp, 'IsVppRunning', return_value=True)
  def testEnsureNicModeVppRestartsWhenActiveButHostInterfaceMissing(
      self, _, render_configs
  ):
    remote_checked = False

    def remote(cmd, **_):
      nonlocal remote_checked
      if (
          cmd == 'ip link show dev vpp0 >/dev/null 2>&1'
          and not remote_checked
      ):
        remote_checked = True
        raise errors.VirtualMachine.RemoteCommandError('no vpp0')
      return ('', '')

    self.vm.RemoteCommand.side_effect = remote
    vpp.EnsureNicMode(self.vm, 'vpp', self.state)
    joined = '\n'.join(self._Commands())
    self.assertIn('systemctl stop vpp', joined)
    self.assertIn('driver_override', joined)
    self.assertIn('systemctl start vpp', joined)
    render_configs.assert_called_once_with(self.vm, self.state)

  @mock.patch.object(vpp, 'IsVppRunning', return_value=True)
  def testEnsureNicModeKernelStopsVppAndRebindsGve(self, is_running):
    vpp.EnsureNicMode(self.vm, 'kernel', self.state)
    joined = '\n'.join(self._Commands())
    self.assertIn('systemctl stop vpp', joined)
    self.assertIn('target=gve', joined)
    self.assertIn('driver_override', joined)
    self.assertIn('ip link set dev nic1 up', joined)
    self.assertIn('mtu 1460', joined)
    self.assertIn('systemctl restart systemd-networkd', joined)

  @mock.patch.object(vpp, 'IsVppRunning', return_value=False)
  def testEnsureNicModeKernelMissingStateStopsVppBestEffort(self, _):
    with mock.patch.object(
        vpp,
        'LoadNodeState',
        side_effect=errors.Setup.InvalidSetupError('missing'),
    ):
      vpp.EnsureNicMode(self.vm, 'kernel')
    joined = '\n'.join(self._Commands())
    self.assertIn('systemctl stop vpp', joined)

  @parameterized.named_parameters(
      ('negative', -1),
      ('zero', 0),
  )
  def testBaselineMtuRejectsNonPositive(self, value):
    with self.assertRaises(errors.Config.InvalidValue):
      vpp.ValidateBaselineMtu(value, 1460)


if __name__ == '__main__':
  absltest.main()
