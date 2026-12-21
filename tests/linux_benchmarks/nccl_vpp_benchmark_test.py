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
"""Tests for the nccl_vpp benchmark."""

import os

from absl import flags
from absl.testing import absltest
from absl.testing import flagsaver
from absl.testing import parameterized
import mock
from perfkitbenchmarker import errors
from perfkitbenchmarker.linux_benchmarks import nccl_vpp_benchmark
from perfkitbenchmarker.linux_packages import vpp
from tests import pkb_common_test_case

FLAGS = flags.FLAGS
FLAGS.mark_as_parsed()


def _BenchmarkConfig(machine_type: str = 'g2-standard-48'):
  return mock.Mock(
      vm_groups={
          'default': mock.Mock(
              vm_spec=mock.Mock(machine_type=machine_type)
          )
      }
  )


def _RequiredFlags(**overrides):
  values = dict(
      gce_subnet_name=['ctrl-subnet', 'data-subnet'],
      gce_nic_types=['GVNIC', 'GVNIC'],
      gce_nic_queue_counts=['default', 'default'],
      openmpi_enable_shared=True,
      nccl_mpi_home='/usr',
      cuda_toolkit_version='12.6',
      vpp_use_1g_hugepages=False,
      nccl_slots=4,
      nccl_ngpus=1,
      nccl_vpp_baseline_mtu=None,
      nccl_vpp_baseline_rmem_max=None,
      nccl_vpp_baseline_wmem_max=None,
      nccl_vpp_baseline_tcp_rmem=None,
      nccl_vpp_baseline_tcp_wmem=None,
      nccl_vpp_baseline_congestion_control=None,
      nccl_vpp_baseline_busy_poll=None,
      nccl_vpp_baseline_socket_nthreads=None,
      nccl_vpp_baseline_nsocks_perthread=None,
      nccl_vpp_baseline_extra_params=[],
      nccl_vpp_run_kernel_baseline=False,
      nccl_vpp_iperf_preflight=True,
      nccl_vpp_nvidia_driver_major='580',
  )
  values.update(overrides)
  return values


def _SysctlValues():
  return {
      'net.core.rmem_max': '212992',
      'net.core.wmem_max': '212992',
      'net.ipv4.tcp_rmem': '4096 131072 6291456',
      'net.ipv4.tcp_wmem': '4096 16384 4194304',
      'net.ipv4.tcp_congestion_control': 'cubic',
      'net.core.busy_poll': '0',
      'net.core.busy_read': '0',
  }


def _SysctlOutput(values):
  return ''.join(f'{key}={value}\n' for key, value in values.items())


class ConfigAndPrerequisiteTest(pkb_common_test_case.PkbCommonTestCase):

  def testGetConfigDefaults(self):
    config = nccl_vpp_benchmark.GetConfig({})
    vm_group = config['vm_groups']['default']
    gcp_spec = vm_group['vm_spec']['GCP']
    self.assertEqual(vm_group['vm_count'], 2)
    self.assertEqual(vm_group['os_type'], 'ubuntu2404')
    self.assertEqual(gcp_spec['machine_type'], 'g2-standard-48')
    self.assertEqual(gcp_spec['boot_disk_size'], 512)
    self.assertNotIn('image_family', gcp_spec)
    self.assertNotIn('image_project', gcp_spec)
    flags_dict = config['flags']
    self.assertEqual(
        flags_dict['placement_group_style'], 'closest_supported'
    )
    self.assertEqual(flags_dict['gce_nic_types'], 'GVNIC,GVNIC')
    self.assertEqual(flags_dict['gce_nic_queue_counts'], 'default,default')
    self.assertEqual(flags_dict['cuda_toolkit_version'], '12.6')
    self.assertTrue(flags_dict['openmpi_enable_shared'])
    self.assertEqual(flags_dict['nccl_mpi_home'], '/usr')
    self.assertEqual(flags_dict['nccl_slots'], 4)
    self.assertEqual(flags_dict['nccl_ngpus'], 1)

  @flagsaver.flagsaver(**_RequiredFlags())
  def testCheckPrerequisitesAcceptsDefaultG2(self):
    nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(
      nccl_slots=2, nccl_ngpus=1
  ))
  def testCheckPrerequisitesAcceptsG2Standard24(self):
    nccl_vpp_benchmark.CheckPrerequisites(
        _BenchmarkConfig('g2-standard-24')
    )

  @parameterized.named_parameters(
      ('none', []),
      ('one', ['ctrl-subnet']),
      ('three', ['ctrl', 'data', 'extra']),
  )
  def testCheckPrerequisitesRejectsWrongSubnetCount(self, subnets):
    with flagsaver.flagsaver(**_RequiredFlags(gce_subnet_name=subnets)):
      with self.assertRaisesRegex(
          errors.Config.InvalidValue, 'exactly two pre-created subnets'
      ):
        nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(
      gce_nic_types=['GVNIC', 'VIRTIO_NET']
  ))
  def testCheckPrerequisitesRejectsWrongNicTypes(self):
    with self.assertRaises(errors.Config.InvalidValue):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  def testFlagValidatorRejectsMismatchedNicAndQueueCounts(self):
    with self.assertRaises(flags.IllegalFlagValueError):
      with flagsaver.flagsaver(
          **_RequiredFlags(gce_nic_queue_counts=['default'])
      ):
        pass

  @flagsaver.flagsaver(**_RequiredFlags(openmpi_enable_shared=False))
  def testCheckPrerequisitesRejectsStaticOpenMpi(self):
    with self.assertRaises(errors.Setup.InvalidFlagConfigurationError):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(nccl_mpi_home='/opt/openmpi'))
  def testCheckPrerequisitesRejectsNonUsrMpiHome(self):
    with self.assertRaises(errors.Setup.InvalidFlagConfigurationError):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(cuda_toolkit_version='11.6'))
  def testCheckPrerequisitesRejectsLegacyCuda(self):
    with self.assertRaises(errors.Config.InvalidValue):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(vpp_use_1g_hugepages=True))
  def testCheckPrerequisitesRejects1GHugepages(self):
    with self.assertRaises(errors.Benchmarks.UnsupportedConfigError):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(nccl_slots=8, nccl_ngpus=1))
  def testCheckPrerequisitesRejectsTooManyRanks(self):
    with self.assertRaisesRegex(errors.Config.InvalidValue, 'exceeds'):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(
      nccl_slots=1, nccl_ngpus=2
  ))
  def testCheckPrerequisitesAcceptsMultiGpuPerRank(self):
    nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  @flagsaver.flagsaver(**_RequiredFlags(
      nccl_vpp_baseline_tcp_rmem='not-three-ints'
  ))
  def testCheckPrerequisitesRejectsInvalidTcpRmem(self):
    with self.assertRaises(errors.Config.InvalidValue):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())

  def testCheckPrerequisitesRejectsNonG2MachineType(self):
    with flagsaver.flagsaver(**_RequiredFlags()):
      with self.assertRaises(errors.Config.InvalidValue):
        nccl_vpp_benchmark.CheckPrerequisites(
            _BenchmarkConfig('n2-standard-8')
        )

  @flagsaver.flagsaver(**_RequiredFlags(
      nccl_vpp_nvidia_driver_major='abc'
  ))
  def testCheckPrerequisitesRejectsNonNumericDriverMajor(self):
    with self.assertRaises(errors.Config.InvalidValue):
      nccl_vpp_benchmark.CheckPrerequisites(_BenchmarkConfig())


class OutputAndEnvironmentTest(pkb_common_test_case.PkbCommonTestCase):

  def testMakeSamplesFromOutput(self):
    path = os.path.join(
        os.path.dirname(__file__), '..', 'data', 'nccl_output.txt'
    )
    with open(path) as fp:
      output = fp.read()
    samples = nccl_vpp_benchmark.MakeSamplesFromOutput(
        {
            'transport': nccl_vpp_benchmark.TRANSPORT_VPP_LDP,
            'operation': 'all_reduce',
        },
        output,
    )
    self.assertLen(samples, 46)
    first = samples[0]
    self.assertEqual(first.metric, 'In place algorithm bandwidth')
    self.assertAlmostEqual(first.value, 0.39)
    self.assertEqual(first.unit, 'GB/s')
    self.assertEqual(
        first.metadata['transport'], nccl_vpp_benchmark.TRANSPORT_VPP_LDP
    )
    self.assertEqual(first.metadata['operation'], 'all_reduce')
    self.assertEqual(first.metadata['nThread'], '1')
    self.assertIn('Rank  0', first.metadata)
    avg = next(s for s in samples if s.metric == 'avg_busbw')
    self.assertAlmostEqual(avg.value, 0.565546)
    max_bw = next(
        s for s in samples if s.metric == 'max_out_of_place_algbw'
    )
    self.assertAlmostEqual(max_bw.value, 0.63 * 8)
    self.assertEqual(max_bw.unit, 'Gbps')

  def testMakeSamplesFromOutputRejectsMissingHeader(self):
    with self.assertRaises(errors.Benchmarks.RunError):
      nccl_vpp_benchmark.MakeSamplesFromOutput({}, 'no header here')

  def testEnvironmentPrecedence(self):
    base = ['NCCL_DEBUG=INFO', 'NCCL_SOCKET_NTHREADS=4']
    vpp_env = nccl_vpp_benchmark.BuildPhaseEnvironment(
        base, nccl_vpp_benchmark.TRANSPORT_VPP_LDP
    )
    self.assertEqual(
        vpp_env,
        {'NCCL_DEBUG': 'INFO', 'NCCL_SOCKET_NTHREADS': '4'},
    )
    default_vpp_env = nccl_vpp_benchmark.BuildPhaseEnvironment(
        ['NCCL_DEBUG=INFO'], nccl_vpp_benchmark.TRANSPORT_VPP_LDP
    )
    self.assertEqual(default_vpp_env['NCCL_SOCKET_NTHREADS'], '1')

    baseline_env = nccl_vpp_benchmark.BuildPhaseEnvironment(
        base,
        nccl_vpp_benchmark.TRANSPORT_KERNEL_TCP,
        baseline_socket_nthreads=2,
        baseline_nsocks_perthread=3,
        baseline_extra_params=[
            'NCCL_SOCKET_NTHREADS=8',
            'NCCL_DEBUG=WARN',
        ],
    )
    self.assertEqual(baseline_env['NCCL_SOCKET_NTHREADS'], '8')
    self.assertEqual(baseline_env['NCCL_NSOCKS_PERTHREAD'], '3')
    self.assertEqual(baseline_env['NCCL_DEBUG'], 'WARN')

    dedicated_env = nccl_vpp_benchmark.BuildPhaseEnvironment(
        base,
        nccl_vpp_benchmark.TRANSPORT_KERNEL_TCP,
        baseline_socket_nthreads=2,
        baseline_nsocks_perthread=3,
    )
    self.assertEqual(dedicated_env['NCCL_SOCKET_NTHREADS'], '2')
    self.assertEqual(dedicated_env['NCCL_NSOCKS_PERTHREAD'], '3')

  def testEnvironmentRejectsMalformedExtraParams(self):
    with self.assertRaises(errors.Config.InvalidValue):
      nccl_vpp_benchmark.BuildPhaseEnvironment(
          [],
          nccl_vpp_benchmark.TRANSPORT_KERNEL_TCP,
          baseline_extra_params=['MISSING_EQUALS'],
      )

  def testBaselineEnvironmentSetsDynamicSocketInterface(self):
    env = nccl_vpp_benchmark.BuildPhaseEnvironment(
        [],
        nccl_vpp_benchmark.TRANSPORT_KERNEL_TCP,
        socket_ifname='ens8',
    )
    self.assertEqual(env['NCCL_NET'], 'Socket')
    self.assertEqual(env['NCCL_SOCKET_IFNAME'], 'ens8')

    overridden = nccl_vpp_benchmark.BuildPhaseEnvironment(
        ['NCCL_SOCKET_IFNAME=custom0'],
        nccl_vpp_benchmark.TRANSPORT_KERNEL_TCP,
        socket_ifname='ens8',
    )
    self.assertEqual(overridden['NCCL_SOCKET_IFNAME'], 'custom0')

  @flagsaver.flagsaver(**_RequiredFlags(nccl_vpp_iperf_preflight=False))
  def testRunPreflightPingsPeerDataAddresses(self):
    vms = [mock.MagicMock(), mock.MagicMock()]
    states = [
        mock.Mock(nic=mock.Mock(ipv4_address='10.0.3.5')),
        mock.Mock(nic=mock.Mock(ipv4_address='10.0.3.6')),
    ]
    with mock.patch.object(vpp, 'RunVppPing') as run_ping:
      nccl_vpp_benchmark.RunPreflight(vms, states)
    run_ping.assert_has_calls([
        mock.call(vms[0], '10.0.3.6'),
        mock.call(vms[1], '10.0.3.5'),
    ])

  @flagsaver.flagsaver(**_RequiredFlags(nccl_vpp_iperf_preflight=True))
  @mock.patch.object(nccl_vpp_benchmark, '_RunIperf3LdpPreflight')
  @mock.patch.object(vpp, 'RunVppPing')
  def testRunPreflightRunsIperf3WhenEnabled(self, _, run_iperf):
    vms = [mock.MagicMock(), mock.MagicMock()]
    states = [
        mock.Mock(nic=mock.Mock(ipv4_address='10.0.3.5')),
        mock.Mock(nic=mock.Mock(ipv4_address='10.0.3.6')),
    ]
    nccl_vpp_benchmark.RunPreflight(vms, states)
    run_iperf.assert_called_once_with(vms[0], vms[1], '10.0.3.6')

  @flagsaver.flagsaver(**_RequiredFlags(nccl_vpp_iperf_preflight=True))
  def testRunPreflightContinuesToIperfWhenPingBlocked(self):
    vms = [mock.MagicMock(), mock.MagicMock()]
    states = [
        mock.Mock(nic=mock.Mock(ipv4_address='10.0.3.5')),
        mock.Mock(nic=mock.Mock(ipv4_address='10.0.3.6')),
    ]
    ping_error = errors.Benchmarks.PrepareException('ICMP blocked')
    with mock.patch.object(
        vpp, 'RunVppPing', side_effect=ping_error
    ) as run_ping, mock.patch.object(
        nccl_vpp_benchmark, '_RunIperf3LdpPreflight'
    ) as run_iperf:
      nccl_vpp_benchmark.RunPreflight(vms, states)
    self.assertEqual(run_ping.call_count, 2)
    run_iperf.assert_called_once_with(vms[0], vms[1], '10.0.3.6')

  @flagsaver.flagsaver(**_RequiredFlags())
  def testRenderHostfileUsesControlPlaneIps(self):
    vms = [
        mock.Mock(internal_ip='10.0.2.10'),
        mock.Mock(internal_ip='10.0.2.11'),
    ]
    rendered = nccl_vpp_benchmark.RenderHostfile(vms, slots=2)
    self.assertEqual(
        rendered,
        '10.0.2.10 slots=2\n10.0.2.11 slots=2\n',
    )

  @flagsaver.flagsaver(**_RequiredFlags())
  def testMpiCommandSeparatesControlAndDataPlanes(self):
    baseline_cmd = nccl_vpp_benchmark.BuildMpiCommand(
        'all_reduce',
        slots=4,
        hostfile=nccl_vpp_benchmark.HOSTFILE,
        transport=nccl_vpp_benchmark.TRANSPORT_KERNEL_TCP,
        wrapper_path='',
        env={'NCCL_DEBUG': 'INFO'},
    )
    self.assertIn('--mca oob_tcp_if_include nic0', baseline_cmd)
    self.assertIn('--mca btl_tcp_if_include nic1', baseline_cmd)
    self.assertIn('-N 4', baseline_cmd)
    self.assertIn('nccl-tests/build/all_reduce_perf', baseline_cmd)
    self.assertIn('-x NCCL_DEBUG=INFO', baseline_cmd)

    vpp_cmd = nccl_vpp_benchmark.BuildMpiCommand(
        'all_gather',
        slots=4,
        hostfile=nccl_vpp_benchmark.HOSTFILE,
        transport=nccl_vpp_benchmark.TRANSPORT_VPP_LDP,
        wrapper_path='run_nccl_ldp.sh',
        env={'NCCL_SOCKET_NTHREADS': '1'},
    )
    self.assertIn('--mca oob_tcp_if_include nic0', vpp_cmd)
    self.assertIn('--mca btl_tcp_if_include vpp0', vpp_cmd)
    self.assertIn(
        '--mca orte_pmix_server_usock_connections 1', vpp_cmd
    )
    self.assertIn(
        'run_nccl_ldp.sh nccl-tests/build/all_gather_perf', vpp_cmd
    )

    dynamic_cmd = nccl_vpp_benchmark.BuildMpiCommand(
        'all_reduce',
        slots=4,
        hostfile=nccl_vpp_benchmark.HOSTFILE,
        transport=nccl_vpp_benchmark.TRANSPORT_KERNEL_TCP,
        wrapper_path='',
        env={'NCCL_DEBUG': 'INFO'},
        oob_interface='ens7',
        data_interface='ens8',
    )
    self.assertIn('--mca oob_tcp_if_include ens7', dynamic_cmd)
    self.assertIn('--mca btl_tcp_if_include ens8', dynamic_cmd)
    self.assertNotIn('--mca oob_tcp_if_include nic0', dynamic_cmd)
    self.assertNotIn('--mca btl_tcp_if_include nic1', dynamic_cmd)


class BaselineTuningTest(pkb_common_test_case.PkbCommonTestCase):

  def testReadAndWriteSysctls(self):
    vm = mock.MagicMock()
    values = _SysctlValues()
    vm.RemoteCommand.return_value = (_SysctlOutput(values), '')
    self.assertEqual(
        nccl_vpp_benchmark.ReadSysctls(vm), values
    )
    read_cmd = vm.RemoteCommand.call_args.args[0]
    for key in nccl_vpp_benchmark.BASELINE_SYSCTL_KEYS:
      self.assertIn(key, read_cmd)

    vm.RemoteCommand.reset_mock()
    nccl_vpp_benchmark.WriteSysctls(vm, {'net.core.rmem_max': '1048576'})
    write_cmd = vm.RemoteCommand.call_args.args[0]
    self.assertIn('sudo sysctl -w net.core.rmem_max=1048576', write_cmd)

  def testApplyAndRestoreBaselineState(self):
    vm = mock.MagicMock()
    state = nccl_vpp_benchmark.BaselineState(
        mtu=1500, sysctls=_SysctlValues()
    )
    nccl_vpp_benchmark.ApplyBaselineTuning(
        vm, 1460, {'net.core.rmem_max': '1048576'}
    )
    apply_cmds = [
        call.args[0] for call in vm.RemoteCommand.call_args_list
    ]
    self.assertIn('sudo ip link set dev nic1 mtu 1460', apply_cmds[0])
    self.assertIn('net.core.rmem_max=1048576', apply_cmds[1])

    vm.RemoteCommand.reset_mock()
    nccl_vpp_benchmark.RestoreBaselineState(vm, state)
    restore_cmds = [
        call.args[0] for call in vm.RemoteCommand.call_args_list
    ]
    self.assertIn('sudo ip link set dev nic1 mtu 1500', restore_cmds[0])
    self.assertIn('net.core.rmem_max=212992', restore_cmds[1])

  def testRunWithBaselineTuningRestoresOnFailure(self):
    vm = mock.MagicMock()
    original = _SysctlValues()
    commands = []

    def remote(cmd, **_):
      commands.append(cmd)
      if cmd.startswith('cat /sys/class/net/nic1/mtu'):
        return ('1500\n', '')
      if cmd.startswith('printf'):
        return (_SysctlOutput(original), '')
      return ('', '')

    vm.RemoteCommand.side_effect = remote
    with self.assertRaisesRegex(RuntimeError, 'boom'):
      nccl_vpp_benchmark.RunWithBaselineTuning(
          vm,
          baseline_mtu=1460,
          sysctl_overrides={'net.core.rmem_max': '1048576'},
          run_fn=lambda: (_ for _ in ()).throw(RuntimeError('boom')),
      )
    self.assertIn('sudo ip link set dev nic1 mtu 1460', commands)
    self.assertIn('sudo ip link set dev nic1 mtu 1500', commands)
    restore_cmd = commands[-1]
    self.assertIn('net.core.rmem_max=212992', restore_cmd)
    self.assertIn('net.ipv4.tcp_congestion_control=cubic', restore_cmd)

  def testRunWithBaselineTuningReturnsResult(self):
    vm = mock.MagicMock()
    original = _SysctlValues()

    def remote(cmd, **_):
      if cmd.startswith('cat /sys/class/net/nic1/mtu'):
        return ('1500\n', '')
      if cmd.startswith('printf'):
        return (_SysctlOutput(original), '')
      return ('', '')

    vm.RemoteCommand.side_effect = remote
    self.assertEqual(
        nccl_vpp_benchmark.RunWithBaselineTuning(
            vm,
            baseline_mtu=1460,
            sysctl_overrides={},
            run_fn=lambda: 'ok',
        ),
        'ok',
    )

  @flagsaver.flagsaver(**_RequiredFlags(
      nccl_vpp_baseline_rmem_max=1048576,
      nccl_vpp_baseline_tcp_rmem='4096  131072  6291456',
      nccl_vpp_baseline_congestion_control='bbr',
      nccl_vpp_baseline_busy_poll=50,
  ))
  def testBuildBaselineSysctlOverrides(self):
    overrides = nccl_vpp_benchmark.BuildBaselineSysctlOverrides()
    self.assertEqual(overrides['net.core.rmem_max'], '1048576')
    self.assertEqual(
        overrides['net.ipv4.tcp_rmem'], '4096 131072 6291456'
    )
    self.assertEqual(
        overrides['net.ipv4.tcp_congestion_control'], 'bbr'
    )
    self.assertEqual(overrides['net.core.busy_poll'], '50')
    self.assertEqual(overrides['net.core.busy_read'], '50')

  @flagsaver.flagsaver(**_RequiredFlags(
      nccl_vpp_baseline_busy_poll=-1
  ))
  def testBuildBaselineSysctlOverridesRejectsNegativeBusyPoll(self):
    with self.assertRaises(errors.Config.InvalidValue):
      nccl_vpp_benchmark.BuildBaselineSysctlOverrides()


class LifecycleTest(pkb_common_test_case.PkbCommonTestCase):

  def testBaselineMtuValidationAgainstAdvertisedNicMtu(self):
    states = [
        mock.Mock(nic=mock.Mock(mtu=1460)),
        mock.Mock(nic=mock.Mock(mtu=1460)),
    ]
    with flagsaver.flagsaver(**_RequiredFlags(
        nccl_vpp_baseline_mtu=1460
    )):
      self.assertEqual(
          nccl_vpp_benchmark._BaselineMtu(states), 1460
      )
    with flagsaver.flagsaver(**_RequiredFlags(
        nccl_vpp_baseline_mtu=8896
    )):
      with self.assertRaises(errors.Config.InvalidValue):
        nccl_vpp_benchmark._BaselineMtu(states)

  @flagsaver.flagsaver(**_RequiredFlags())
  def testBaselineMtuRejectsMismatchedAdvertisedMtu(self):
    states = [
        mock.Mock(nic=mock.Mock(mtu=1460)),
        mock.Mock(nic=mock.Mock(mtu=8896)),
    ]
    with self.assertRaises(errors.Benchmarks.UnsupportedConfigError):
      nccl_vpp_benchmark._BaselineMtu(states)

  @flagsaver.flagsaver(**_RequiredFlags())
  def testInstallNvidiaDriverSkipsMatchingInstalledDriver(self):
    vm = mock.MagicMock()
    vm.TryRemoteCommand.return_value = True
    vm.RemoteCommand.return_value = ('580.178.04\n', '')
    nccl_vpp_benchmark._InstallNvidiaDriver(vm)
    commands = [call.args[0] for call in vm.RemoteCommand.call_args_list]
    self.assertTrue(
        any('nvidia-smi --query-gpu=driver_version' in cmd for cmd in commands)
    )
    self.assertFalse(any('apt-get' in cmd for cmd in commands))
    self.assertIn('sudo nvidia-smi -pm 1', commands[-1])

  @flagsaver.flagsaver(**_RequiredFlags())
  @mock.patch('time.sleep')
  def testInstallNvidiaDriverInstallsAptPackages(self, unused_sleep):
    vm = mock.MagicMock()
    vm.TryRemoteCommand.side_effect = [False, True]

    def remote(cmd, **_):
      if 'nvidia-smi --query-gpu=driver_version' in cmd:
        return ('580.178.04\n', '')
      return ('', '')

    vm.RemoteCommand.side_effect = remote
    nccl_vpp_benchmark._InstallNvidiaDriver(vm)
    commands = [call.args[0] for call in vm.RemoteCommand.call_args_list]
    joined = '\n'.join(commands)
    self.assertIn('apt-get -o Acquire::ForceIPv4=true', joined)
    self.assertIn('nvidia-headless-580-server', joined)
    self.assertIn('nvidia-utils-580-server', joined)
    self.assertIn('linux-headers-$(uname -r)', joined)
    self.assertIn('dwarves', joined)
    self.assertIn('sudo nvidia-smi -pm 1', joined)

  @flagsaver.flagsaver(**_RequiredFlags())
  @mock.patch('time.sleep')
  def testInstallNvidiaDriverFailsWhenNvidiaSmiUnavailable(self, _):
    vm = mock.MagicMock()
    vm.TryRemoteCommand.return_value = False
    vm.RemoteCommand.return_value = ('', '')
    with self.assertRaisesRegex(
        errors.Benchmarks.PrepareException, 'nvidia-smi is not usable'
    ):
      nccl_vpp_benchmark._InstallNvidiaDriver(vm)

  @flagsaver.flagsaver(**_RequiredFlags())
  @mock.patch('time.sleep')
  def testInstallNvidiaDriverFailsWhenAptInstallFails(self, _):
    vm = mock.MagicMock()
    vm.TryRemoteCommand.return_value = False

    def remote(cmd, **_):
      if 'install -y' in cmd:
        raise errors.VirtualMachine.RemoteCommandError('apt failed')
      return ('', '')

    vm.RemoteCommand.side_effect = remote
    with self.assertRaisesRegex(
        errors.Benchmarks.PrepareException,
        'Failed to install NVIDIA driver packages',
    ):
      nccl_vpp_benchmark._InstallNvidiaDriver(vm)

  def testPrepareRejectsWrongNodeCount(self):
    spec = mock.MagicMock()
    spec.vms = [mock.MagicMock()]
    with self.assertRaises(errors.Benchmarks.UnsupportedConfigError):
      nccl_vpp_benchmark.Prepare(spec)
    self.assertTrue(spec.always_call_cleanup)

  def testCleanupRestoresKernelModeOnBothVms(self):
    spec = mock.MagicMock()
    spec.vms = [mock.MagicMock(), mock.MagicMock()]
    with mock.patch.object(vpp, 'EnsureNicMode') as ensure_nic_mode:
      nccl_vpp_benchmark.Cleanup(spec)
    ensure_nic_mode.assert_has_calls([
        mock.call(spec.vms[0], 'kernel'),
        mock.call(spec.vms[1], 'kernel'),
    ])

  def testFastPathLeakEnforcementIsRunError(self):
    before = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': (
                vpp.VppInterfaceCounters(0, 0)
            ),
            'tap0': vpp.VppInterfaceCounters(0, 0),
        }
    )
    after = vpp.VppSnapshot(
        interfaces={
            'VirtualFunctionEthernet0000:03:00.0': (
                vpp.VppInterfaceCounters(1_000, 1_000)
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


if __name__ == '__main__':
  absltest.main()
