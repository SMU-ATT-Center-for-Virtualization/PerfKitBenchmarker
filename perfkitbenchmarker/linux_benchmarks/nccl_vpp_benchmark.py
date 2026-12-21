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
"""Two-node NCCL benchmark over VPP HostStack with an optional TCP baseline."""

import dataclasses
import logging
import re
import shlex
import time
from typing import Any, Callable, Mapping, Sequence

from absl import flags
from perfkitbenchmarker import configs
from perfkitbenchmarker import errors
from perfkitbenchmarker import sample
from perfkitbenchmarker import vm_util
from perfkitbenchmarker.linux_benchmarks import nccl_benchmark
from perfkitbenchmarker.linux_packages import (  # pylint: disable=unused-import
    nccl,
)
from perfkitbenchmarker.linux_packages import (  # pylint: disable=unused-import
    openmpi,
)
from perfkitbenchmarker.linux_packages import vpp
from perfkitbenchmarker.providers.gcp import (  # pylint: disable=unused-import
    flags as gcp_flags,
)

FLAGS = flags.FLAGS

BENCHMARK_NAME = 'nccl_vpp'
BENCHMARK_CONFIG = """
nccl_vpp:
  description: >
    Runs two-node NCCL tests over VPP HostStack/LD_PRELOAD on G2 VMs,
    with an optional tuned kernel-TCP baseline.
  vm_groups:
    default:
      vm_count: 2
      os_type: ubuntu2404
      vm_spec:
        GCP:
          machine_type: g2-standard-48
          boot_disk_size: 512
  flags:
    placement_group_style: closest_supported
    gce_nic_types: GVNIC,GVNIC
    gce_nic_queue_counts: default,default
    cuda_toolkit_version: '12.6'
    openmpi_enable_shared: true
    nccl_mpi_home: /usr
    nccl_slots: 4
    nccl_ngpus: 1
"""

_NCCL_VPP_RUN_KERNEL_BASELINE = flags.DEFINE_bool(
    'nccl_vpp_run_kernel_baseline',
    False,
    'Run the tuned kernel-TCP baseline before the VPP HostStack phase.',
)
_NCCL_VPP_BASELINE_MTU = flags.DEFINE_integer(
    'nccl_vpp_baseline_mtu',
    None,
    'Kernel-TCP baseline MTU. Defaults to nic1 VPC-advertised MTU.',
)
_NCCL_VPP_BASELINE_RMEM_MAX = flags.DEFINE_integer(
    'nccl_vpp_baseline_rmem_max',
    None,
    'Optional net.core.rmem_max override for kernel-TCP baseline.',
)
_NCCL_VPP_BASELINE_WMEM_MAX = flags.DEFINE_integer(
    'nccl_vpp_baseline_wmem_max',
    None,
    'Optional net.core.wmem_max override for kernel-TCP baseline.',
)
_NCCL_VPP_BASELINE_TCP_RMEM = flags.DEFINE_string(
    'nccl_vpp_baseline_tcp_rmem',
    None,
    'Optional net.ipv4.tcp_rmem override, e.g. "4096 87380 6291456".',
)
_NCCL_VPP_BASELINE_TCP_WMEM = flags.DEFINE_string(
    'nccl_vpp_baseline_tcp_wmem',
    None,
    'Optional net.ipv4.tcp_wmem override, e.g. "4096 16384 4194304".',
)
_NCCL_VPP_BASELINE_CONGESTION_CONTROL = flags.DEFINE_string(
    'nccl_vpp_baseline_congestion_control',
    None,
    'Optional net.ipv4.tcp_congestion_control value for kernel baseline.',
)
_NCCL_VPP_BASELINE_BUSY_POLL = flags.DEFINE_integer(
    'nccl_vpp_baseline_busy_poll',
    None,
    'Optional net.core.busy_poll and net.core.busy_read value.',
)
_NCCL_VPP_BASELINE_SOCKET_NTHREADS = flags.DEFINE_integer(
    'nccl_vpp_baseline_socket_nthreads',
    None,
    'Optional NCCL_SOCKET_NTHREADS override for kernel-TCP baseline.',
)
_NCCL_VPP_BASELINE_NSOCKS_PERTHREAD = flags.DEFINE_integer(
    'nccl_vpp_baseline_nsocks_perthread',
    None,
    'Optional NCCL_NSOCKS_PERTHREAD override for kernel-TCP baseline.',
)
_NCCL_VPP_BASELINE_EXTRA_PARAMS = flags.DEFINE_list(
    'nccl_vpp_baseline_extra_params',
    [],
    'Additional NCCL environment variables as KEY=VAL for kernel baseline.',
)
_NCCL_VPP_IPERF_PREFLIGHT = flags.DEFINE_bool(
    'nccl_vpp_iperf_preflight',
    True,
    'Run optional iperf3 LDP preflight before the VPP HostStack phase.',
)
_NCCL_VPP_NVIDIA_DRIVER_MAJOR = flags.DEFINE_string(
    'nccl_vpp_nvidia_driver_major',
    '580',
    'NVIDIA driver major version installed from Ubuntu apt packages.',
)

TRANSPORT_KERNEL_TCP = 'kernel_tcp'
TRANSPORT_VPP_LDP = 'vpp_hoststack_ldp'

HOSTFILE = 'NCCL_VPP_HOSTFILE'
_WRAPPER_PATH = '/opt/pkb/run_nccl_ldp.sh'
_NVIDIA_DRIVER_PACKAGE_TEMPLATE = 'nvidia-headless-{version}-server'
_NVIDIA_UTILS_PACKAGE_TEMPLATE = 'nvidia-utils-{version}-server'
_APT_TIMEOUT = 3600

_G2_GPU_COUNTS = {
    'g2-standard-4': 1,
    'g2-standard-8': 1,
    'g2-standard-12': 1,
    'g2-standard-16': 1,
    'g2-standard-24': 2,
    'g2-standard-32': 1,
    'g2-standard-48': 4,
    'g2-standard-96': 8,
}

BASELINE_SYSCTL_KEYS = (
    'net.core.rmem_max',
    'net.core.wmem_max',
    'net.ipv4.tcp_rmem',
    'net.ipv4.tcp_wmem',
    'net.ipv4.tcp_congestion_control',
    'net.core.busy_poll',
    'net.core.busy_read',
)

_SYSCTL_KEY_RE = re.compile(r'^[a-z0-9_.]+$')
_TCP_MEM_RE = re.compile(r'^\d+\s+\d+\s+\d+$')
_CONGESTION_CONTROL_RE = re.compile(r'^[A-Za-z0-9_]+$')
_ENV_KEY_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

_SAMPLE_LINE_RE = re.compile(
    r'# nThread (?P<nThread>\d+) '
    r'nGpus (?P<nGpus>\d+) '
    r'minBytes (?P<minBytes>\d+) '
    r'maxBytes (?P<maxBytes>\d+) '
    r'step: (?P<step>\S+) '
    r'warmup iters: (?P<warmup_iters>\d+) '
    r'iters: (?P<iters>\d+) '
    r'agg iters: (?P<agg_iters>\d+) '
    r'validation: (?P<validation>\d+) '
    r'graph: (?P<graph>\d+)\s*'
)
_METADATA_COLUMNS = (
    'size',
    'count',
    'nccl_type',
    'out_of_place_time',
    'out_of_place_algbw',
    'out_of_place_busbw',
    'out_of_place_error',
    'in_place_time',
    'in_place_algbw',
    'in_place_busbw',
    'in_place_error',
)
_SAMPLE_NAMES = {
    'Out of place algorithm bandwidth': 'out_of_place_algbw',
    'Out of place bus bandwidth': 'out_of_place_busbw',
    'In place algorithm bandwidth': 'in_place_algbw',
    'In place bus bandwidth': 'in_place_busbw',
}


@dataclasses.dataclass(frozen=True)
class BaselineState:
  """Saved per-VM kernel-TCP baseline state."""

  mtu: int
  sysctls: dict[str, str]


def GetConfig(user_config: Mapping[Any, Any]) -> Mapping[Any, Any]:
  """Load and return the NCCL VPP benchmark config."""
  return configs.LoadConfig(BENCHMARK_CONFIG, user_config, BENCHMARK_NAME)


def _GetMachineType(benchmark_config: Any) -> str:
  try:
    group = benchmark_config.vm_groups['default']
    machine_type = group.vm_spec.machine_type
  except (AttributeError, KeyError, TypeError) as e:
    raise errors.Config.InvalidValue(
        'nccl_vpp requires a default VM group with a GCP machine_type.'
    ) from e
  if not machine_type:
    raise errors.Config.InvalidValue('nccl_vpp requires a GCP machine_type.')
  return machine_type


def _GpuCountFromMachineType(machine_type: str) -> int:
  if machine_type not in _G2_GPU_COUNTS:
    raise errors.Config.InvalidValue(
        'nccl_vpp supports only G2 machine types; got'
        f' {machine_type!r}.'
    )
  return _G2_GPU_COUNTS[machine_type]


def CheckPrerequisites(benchmark_config: Any) -> None:
  """Validates flags and GCE topology before provisioning."""
  subnet_names = list(FLAGS.gce_subnet_name or [])
  if len(subnet_names) != 2:
    raise errors.Config.InvalidValue(
        'nccl_vpp requires exactly two pre-created subnets via'
        f' --gce_subnet_name=CTRL,DATA; got {subnet_names!r}.'
    )
  nic_types = [str(v).upper() for v in (FLAGS.gce_nic_types or [])]
  if len(nic_types) != 2 or nic_types != ['GVNIC', 'GVNIC']:
    raise errors.Config.InvalidValue(
        'nccl_vpp requires --gce_nic_types=GVNIC,GVNIC.'
    )
  queue_counts = list(FLAGS.gce_nic_queue_counts or [])
  if len(queue_counts) != 2:
    raise errors.Config.InvalidValue(
        'nccl_vpp requires --gce_nic_queue_counts=default,default.'
    )
  if not FLAGS.openmpi_enable_shared:
    raise errors.Setup.InvalidFlagConfigurationError(
        'nccl_vpp requires --openmpi_enable_shared=True so nccl-tests links'
        ' against shared OpenMPI.'
    )
  if FLAGS.nccl_mpi_home.rstrip('/') != '/usr':
    raise errors.Setup.InvalidFlagConfigurationError(
        'nccl_vpp requires --nccl_mpi_home=/usr to match the OpenMPI'
        ' --prefix=/usr source install.'
    )
  if FLAGS.cuda_toolkit_version != '12.6':
    raise errors.Config.InvalidValue(
        'nccl_vpp on Ubuntu 24.04 requires --cuda_toolkit_version=12.6.'
    )
  if not re.fullmatch(
      r'\d+', str(FLAGS.nccl_vpp_nvidia_driver_major or '').strip()
  ):
    raise errors.Config.InvalidValue(
        '--nccl_vpp_nvidia_driver_major must be a numeric major version,'
        f' got {FLAGS.nccl_vpp_nvidia_driver_major!r}.'
    )
  if FLAGS.vpp_use_1g_hugepages:
    raise errors.Benchmarks.UnsupportedConfigError(
        '--vpp_use_1g_hugepages=True is not supported in this initial'
        ' delivery; use the default 2MB hugepages.'
    )
  if FLAGS.nccl_slots < 1 or FLAGS.nccl_ngpus < 1:
    raise errors.Config.InvalidValue(
        '--nccl_slots and --nccl_ngpus must both be positive.'
    )
  machine_type = _GetMachineType(benchmark_config)
  gpu_count = _GpuCountFromMachineType(machine_type)
  if FLAGS.nccl_slots * FLAGS.nccl_ngpus > gpu_count:
    raise errors.Config.InvalidValue(
        f'--nccl_slots ({FLAGS.nccl_slots}) * --nccl_ngpus'
        f' ({FLAGS.nccl_ngpus}) exceeds {machine_type} GPU count'
        f' ({gpu_count}).'
    )
  # Validate optional baseline tuning values before any remote command runs.
  BuildBaselineSysctlOverrides()
  ParseKeyValueParams(
      FLAGS.nccl_vpp_baseline_extra_params,
      '--nccl_vpp_baseline_extra_params',
  )


def _ValidateTwoVms(vms: Sequence[Any]) -> None:
  if len(vms) != 2:
    raise errors.Benchmarks.UnsupportedConfigError(
        f'nccl_vpp requires exactly two VMs; got {len(vms)}.'
    )


def RenderHostfile(vms: Sequence[Any], slots: int) -> str:
  """Renders an OpenMPI hostfile using control-plane internal IPs."""
  if slots < 1:
    raise errors.Config.InvalidValue(
        f'nccl_vpp hostfile slots must be positive; got {slots}.'
    )
  return ''.join(f'{vm.internal_ip} slots={slots}\n' for vm in vms)


def _CreateHostfile(vms: Sequence[Any], slots: int) -> None:
  contents = RenderHostfile(vms, slots)
  logging.info('Writing %s:\n%s', HOSTFILE, contents.rstrip())
  with vm_util.NamedTemporaryFile(mode='w') as machine_file:
    machine_file.write(contents)
    machine_file.close()
    vms[0].PushFile(machine_file.name, HOSTFILE)


def ParseKeyValueParams(
    params: Sequence[str] | None, flag_name: str = 'params'
) -> dict[str, str]:
  """Parses KEY=VAL strings into an ordered dict with validation."""
  result: dict[str, str] = {}
  for item in params or []:
    if not item:
      continue
    if '=' not in item:
      raise errors.Config.InvalidValue(
          f'{flag_name} entry {item!r} must be in KEY=VALUE form.'
      )
    key, value = item.split('=', 1)
    key = key.strip()
    value = value.strip()
    if not key or not _ENV_KEY_RE.match(key):
      raise errors.Config.InvalidValue(
          f'{flag_name} entry has invalid environment key: {key!r}.'
      )
    result[key] = value
  return result


def BuildPhaseEnvironment(
    base_params: Sequence[str] | None,
    transport: str,
    baseline_socket_nthreads: int | None = None,
    baseline_nsocks_perthread: int | None = None,
    baseline_extra_params: Sequence[str] | None = None,
    socket_ifname: str | None = None,
) -> dict[str, str]:
  """Builds the environment map for a baseline or VPP run.

  Generic nccl_extra_params apply to both phases. Baseline-specific flags
  override generic values, followed by baseline_extra_params (last wins).
  For the VPP phase, NCCL_SOCKET_NTHREADS defaults to 1 unless generic
  parameters explicitly set it.
  """
  if transport not in (TRANSPORT_KERNEL_TCP, TRANSPORT_VPP_LDP):
    raise ValueError(f'Unsupported transport: {transport!r}')
  env = ParseKeyValueParams(base_params, '--nccl_extra_params')
  if transport == TRANSPORT_KERNEL_TCP:
    env.setdefault('NCCL_NET', 'Socket')
    if socket_ifname is not None:
      env.setdefault('NCCL_SOCKET_IFNAME', socket_ifname)
    if baseline_socket_nthreads is not None:
      env['NCCL_SOCKET_NTHREADS'] = str(baseline_socket_nthreads)
    if baseline_nsocks_perthread is not None:
      env['NCCL_NSOCKS_PERTHREAD'] = str(baseline_nsocks_perthread)
    env.update(
        ParseKeyValueParams(
            baseline_extra_params,
            '--nccl_vpp_baseline_extra_params',
        )
    )
  else:
    env.setdefault('NCCL_SOCKET_NTHREADS', '1')
  return env


def BuildBaselineSysctlOverrides() -> dict[str, str]:
  """Builds and validates sysctl overrides from dedicated baseline flags."""
  overrides: dict[str, str] = {}
  rmem_max = FLAGS.nccl_vpp_baseline_rmem_max
  if rmem_max is not None:
    if rmem_max <= 0:
      raise errors.Config.InvalidValue(
          '--nccl_vpp_baseline_rmem_max must be positive.'
      )
    overrides['net.core.rmem_max'] = str(rmem_max)
  wmem_max = FLAGS.nccl_vpp_baseline_wmem_max
  if wmem_max is not None:
    if wmem_max <= 0:
      raise errors.Config.InvalidValue(
          '--nccl_vpp_baseline_wmem_max must be positive.'
      )
    overrides['net.core.wmem_max'] = str(wmem_max)
  for flag_name, key, value in (
      (
          '--nccl_vpp_baseline_tcp_rmem',
          'net.ipv4.tcp_rmem',
          FLAGS.nccl_vpp_baseline_tcp_rmem,
      ),
      (
          '--nccl_vpp_baseline_tcp_wmem',
          'net.ipv4.tcp_wmem',
          FLAGS.nccl_vpp_baseline_tcp_wmem,
      ),
  ):
    if value is not None:
      normalized = ' '.join(value.split())
      if not _TCP_MEM_RE.match(normalized):
        raise errors.Config.InvalidValue(
            f'{flag_name} must contain three integers; got {value!r}.'
        )
      overrides[key] = normalized
  congestion = FLAGS.nccl_vpp_baseline_congestion_control
  if congestion is not None:
    if not _CONGESTION_CONTROL_RE.match(congestion):
      raise errors.Config.InvalidValue(
          '--nccl_vpp_baseline_congestion_control contains invalid'
          f' characters: {congestion!r}.'
      )
    overrides['net.ipv4.tcp_congestion_control'] = congestion
  busy_poll = FLAGS.nccl_vpp_baseline_busy_poll
  if busy_poll is not None:
    if busy_poll < 0:
      raise errors.Config.InvalidValue(
          '--nccl_vpp_baseline_busy_poll must be non-negative.'
      )
    overrides['net.core.busy_poll'] = str(busy_poll)
    overrides['net.core.busy_read'] = str(busy_poll)
  return overrides


def ReadSysctls(
    vm: Any, keys: Sequence[str] = BASELINE_SYSCTL_KEYS
) -> dict[str, str]:
  """Reads sysctl values via one remote command."""
  cmd = '; '.join(
      f'printf "%s=" {shlex.quote(key)}; sysctl -n {shlex.quote(key)}'
      for key in keys
  )
  stdout, _ = vm.RemoteCommand(cmd)
  values: dict[str, str] = {}
  for line in stdout.splitlines():
    if '=' not in line:
      continue
    key, value = line.split('=', 1)
    values[key.strip()] = value.strip()
  missing = [key for key in keys if key not in values]
  if missing:
    raise errors.Setup.InvalidSetupError(
        f'Unable to read sysctl values: {missing}.'
    )
  return values


def WriteSysctls(vm: Any, values: Mapping[str, str]) -> None:
  """Writes sysctl values with sudo."""
  if not values:
    return
  commands = []
  for key, value in sorted(values.items()):
    if not _SYSCTL_KEY_RE.match(key):
      raise errors.Config.InvalidValue(f'Invalid sysctl key: {key!r}.')
    commands.append(
        'sudo sysctl -w'
        f' {shlex.quote(f"{key}={value}")}'
    )
  vm.RemoteCommand(' && '.join(commands))


def SetInterfaceMtu(
    vm: Any, mtu: int, interface: str = vpp.NIC1_INTERFACE
) -> None:
  vm.RemoteCommand(
      f'sudo ip link set dev {shlex.quote(interface)} mtu {int(mtu)}'
  )


def CaptureBaselineState(
    vm: Any, interface: str = vpp.NIC1_INTERFACE
) -> BaselineState:
  """Saves original nic1 MTU and kernel TCP sysctls."""
  stdout, _ = vm.RemoteCommand(
      f'cat /sys/class/net/{shlex.quote(interface)}/mtu'
  )
  try:
    mtu = int(stdout.strip())
  except ValueError as e:
    raise errors.Setup.InvalidSetupError(
        f'Invalid nic1 MTU value: {stdout!r}'
    ) from e
  return BaselineState(mtu=mtu, sysctls=ReadSysctls(vm))


def ApplyBaselineTuning(
    vm: Any,
    baseline_mtu: int,
    sysctl_overrides: Mapping[str, str],
    interface: str = vpp.NIC1_INTERFACE,
) -> None:
  """Applies baseline MTU and sysctl overrides."""
  SetInterfaceMtu(vm, baseline_mtu, interface)
  WriteSysctls(vm, sysctl_overrides)


def RestoreBaselineState(
    vm: Any,
    state: BaselineState,
    interface: str = vpp.NIC1_INTERFACE,
) -> None:
  """Restores saved baseline MTU and sysctls."""
  SetInterfaceMtu(vm, state.mtu, interface)
  WriteSysctls(vm, state.sysctls)


def RunWithBaselineTuning(
    vm: Any,
    baseline_mtu: int,
    sysctl_overrides: Mapping[str, str],
    run_fn: Callable[[], Any],
    interface: str = vpp.NIC1_INTERFACE,
) -> Any:
  """Applies baseline tuning, runs run_fn, and always restores state."""
  state = CaptureBaselineState(vm, interface)
  try:
    ApplyBaselineTuning(vm, baseline_mtu, sysctl_overrides, interface)
    return run_fn()
  finally:
    RestoreBaselineState(vm, state, interface)


def MakeSamplesFromOutput(
    metadata: Mapping[str, Any], output: str
) -> list[sample.Sample]:
  """Creates PKB samples from nccl-tests output."""
  header_match = _SAMPLE_LINE_RE.search(output)
  if not header_match:
    raise errors.Benchmarks.RunError(
        'Unable to find nccl-tests header in output.'
    )
  base_metadata = dict(metadata)
  base_metadata.update(header_match.groupdict())
  rank_matches = re.findall(r'(Rank\s+\d+) (.*)', output)
  base_metadata.update({rank: device for rank, device in rank_matches})
  samples: list[sample.Sample] = []
  row_matches = re.findall(
      re.compile(
          r'^\s*'
          r'(\d+)\s+'
          r'(\d+)\s+'
          r'(\w+)\s+'
          r'[^1-9]+'
          r'-?\d+\s+'
          r'(\d+(?:\.\d+)?)\s+'
          r'(\d+(?:\.\d+)?)\s+'
          r'(\d+(?:\.\d+)?)\s+'
          r'(\S+)\s+'
          r'(\d+(?:\.\d+)?)\s+'
          r'(\d+(?:\.\d+)?)\s+'
          r'(\d+(?:\.\d+)?)\s+'
          r'(\S+)',
          re.MULTILINE,
      ),
      output,
  )
  max_out_of_place_algbw = 0.0
  for row in row_matches:
    row_metadata = dict(zip(_METADATA_COLUMNS, row))
    row_metadata.update(base_metadata)
    for metric, metadata_key in sorted(_SAMPLE_NAMES.items()):
      samples.append(
          sample.Sample(
              metric,
              float(row_metadata[metadata_key]),
              'GB/s',
              dict(row_metadata),
          )
      )
    max_out_of_place_algbw = max(
        max_out_of_place_algbw,
        float(row_metadata['out_of_place_algbw']),
    )
  avg_match = re.search(r'Avg bus bandwidth\s*:\s*([0-9.]+)', output)
  if not avg_match:
    raise errors.Benchmarks.RunError(
        'Unable to find Avg bus bandwidth in nccl-tests output.'
    )
  samples.append(
      sample.Sample(
          'avg_busbw',
          float(avg_match.group(1)),
          'GB/s',
          dict(base_metadata),
      )
  )
  samples.append(
      sample.Sample(
          'max_out_of_place_algbw',
          max_out_of_place_algbw * 8,
          'Gbps',
          dict(base_metadata),
      )
  )
  return samples


def BuildMpiCommand(
    operation: str,
    slots: int,
    hostfile: str,
    transport: str,
    wrapper_path: str,
    env: Mapping[str, str],
    oob_interface: str = vpp.NIC0_INTERFACE,
    data_interface: str = vpp.NIC1_INTERFACE,
) -> str:
  """Builds a two-node mpirun command for an nccl-tests operation."""
  if transport == TRANSPORT_KERNEL_TCP:
    btl_if = data_interface
    rank_command = f'nccl-tests/build/{operation}_perf'
  elif transport == TRANSPORT_VPP_LDP:
    btl_if = vpp.VPP_HOST_INTERFACE
    rank_command = f'{wrapper_path} nccl-tests/build/{operation}_perf'
  else:
    raise ValueError(f'Unsupported transport: {transport!r}')
  env_flags = ' '.join(
      f'-x {key}={shlex.quote(value)}' for key, value in sorted(env.items())
  )
  nccl_args = (
      f'--minbytes {FLAGS.nccl_minbytes}'
      f' --maxbytes {FLAGS.nccl_maxbytes}'
      f' --stepfactor {FLAGS.nccl_stepfactor}'
      f' --ngpus {FLAGS.nccl_ngpus}'
      f' --check {int(FLAGS.nccl_check)}'
      f' --nthreads {FLAGS.nccl_nthreads}'
      f' --iters {FLAGS.nccl_iters}'
  )
  pmix_mca = ''
  if transport == TRANSPORT_VPP_LDP:
    # Ranks run with LDP preloaded; force PMIx over Unix sockets so its
    # localhost control connection is not intercepted by VCL.
    pmix_mca = ' --mca orte_pmix_server_usock_connections 1'
  return (
      f'{shlex.quote(FLAGS.nccl_mpi)}'
      f' --hostfile {shlex.quote(hostfile)}'
      ' --mca pml ^cm,ucx'
      ' --mca btl tcp,self'
      f' --mca oob_tcp_if_include {shlex.quote(oob_interface)}'
      f' --mca btl_tcp_if_include {shlex.quote(btl_if)}'
      f'{pmix_mca}'
      ' --bind-to none'
      f' -N {slots}'
      f' {env_flags}'
      f' {rank_command} {nccl_args}'
  )


def CreateMetadataDict() -> dict[str, Any]:
  """Returns common metadata for nccl_vpp samples."""
  return {
      'slots': FLAGS.nccl_slots,
      'minbytes': FLAGS.nccl_minbytes,
      'maxbytes': FLAGS.nccl_maxbytes,
      'stepfactor': FLAGS.nccl_stepfactor,
      'ngpus': FLAGS.nccl_ngpus,
      'check': FLAGS.nccl_check,
      'nthreads': FLAGS.nccl_nthreads,
      'iters': FLAGS.nccl_iters,
      'cuda_toolkit_version': FLAGS.cuda_toolkit_version,
      'openmpi_enable_shared': FLAGS.openmpi_enable_shared,
      'nccl_mpi_home': FLAGS.nccl_mpi_home,
      'nccl_version': FLAGS.nccl_version,
      'vpp_git_ref': FLAGS.vpp_git_ref,
      'vpp_num_workers': FLAGS.vpp_num_workers,
      'vpp_rx_queues': FLAGS.vpp_rx_queues,
      'vpp_tx_queues': FLAGS.vpp_tx_queues,
      'vpp_mtu': FLAGS.vpp_mtu,
  }


def _GetInstalledNvidiaDriverVersion(vm: Any) -> str:
  """Returns the installed NVIDIA driver version, or an empty string."""
  stdout, _ = vm.RemoteCommand(
      'sudo nvidia-smi --query-gpu=driver_version --format=csv,noheader',
      ignore_failure=True,
  )
  lines = [line.strip() for line in stdout.splitlines() if line.strip()]
  return lines[0] if lines else ''


def _WaitForNvidiaSmi(vm: Any) -> bool:
  """Waits briefly for the NVIDIA driver to become usable."""
  for attempt in range(3):
    if vm.TryRemoteCommand('sudo nvidia-smi >/dev/null 2>&1'):
      return True
    if attempt < 2:
      vm.RemoteCommand(
          'sudo modprobe nvidia || true', ignore_failure=True
      )
      vm.RemoteCommand(
          'sudo modprobe nvidia_uvm || true', ignore_failure=True
      )
      time.sleep(5)
  return False


def _RunAptWithRetries(
    vm: Any, cmd: str, description: str, attempts: int = 4
) -> None:
  """Runs an apt command with bounded retries for transient mirror errors."""
  last_error: Exception | None = None
  for attempt in range(attempts):
    try:
      vm.RemoteCommand(cmd, timeout=_APT_TIMEOUT)
      return
    except errors.VirtualMachine.RemoteCommandError as e:
      last_error = e
      if attempt + 1 >= attempts:
        break
      delay = min(5 * (attempt + 1), 20)
      logging.warning(
          'apt command failed (attempt %d/%d) while trying to %s;'
          ' retrying in %d seconds: %s',
          attempt + 1,
          attempts,
          description,
          delay,
          e,
      )
      time.sleep(delay)
  raise errors.Benchmarks.PrepareException(
      f'Failed to {description}. Error: {last_error}'
  ) from last_error


def _InstallNvidiaDriver(vm: Any) -> None:
  """Installs an Ubuntu 24.04-compatible NVIDIA headless driver via apt."""
  requested_major = str(FLAGS.nccl_vpp_nvidia_driver_major).strip()
  if vm.TryRemoteCommand('sudo nvidia-smi >/dev/null 2>&1'):
    installed_version = _GetInstalledNvidiaDriverVersion(vm)
    if installed_version.split('.', 1)[0] == requested_major:
      logging.info(
          'NVIDIA driver %s already installed and matches major %s.',
          installed_version,
          requested_major,
      )
      vm.RemoteCommand('sudo nvidia-smi -pm 1', ignore_failure=True)
      return

  driver_package = _NVIDIA_DRIVER_PACKAGE_TEMPLATE.format(
      version=requested_major
  )
  utils_package = _NVIDIA_UTILS_PACKAGE_TEMPLATE.format(
      version=requested_major
  )
  package_list = ' '.join([
      'build-essential',
      'dkms',
      'dwarves',
      'pciutils',
      '"linux-headers-$(uname -r)"',
      shlex.quote(driver_package),
      shlex.quote(utils_package),
  ])
  _RunAptWithRetries(
      vm,
      'sudo apt-get -o Acquire::ForceIPv4=true'
      ' -o Acquire::Retries=3 update',
      'update apt package indexes',
      attempts=5,
  )
  install_cmd = (
      'sudo DEBIAN_FRONTEND=noninteractive apt-get'
      ' -o Acquire::ForceIPv4=true -o Acquire::Retries=3'
      f' install -y {package_list}'
  )
  _RunAptWithRetries(
      vm,
      install_cmd,
      f'install NVIDIA driver packages: {package_list}',
  )

  if not _WaitForNvidiaSmi(vm):
    raise errors.Benchmarks.PrepareException(
        f'Installed NVIDIA packages {package_list}, but nvidia-smi is not'
        ' usable. Check /var/log/dkms and kernel headers for'
        f' `uname -r` (currently Ubuntu kernel).'
    )
  installed_version = _GetInstalledNvidiaDriverVersion(vm)
  if installed_version.split('.', 1)[0] != requested_major:
    raise errors.Benchmarks.PrepareException(
        f'Expected NVIDIA driver major {requested_major} after installing'
        f' {package_list}, but nvidia-smi reported'
        f' {installed_version!r}.'
    )
  vm.RemoteCommand('sudo nvidia-smi -pm 1', ignore_failure=True)


def _PrepareNodeState(vm: Any) -> vpp.VppNodeState:
  state = vpp.CaptureNodeState(
      vm,
      num_workers=FLAGS.vpp_num_workers,
      num_ranks=FLAGS.nccl_slots,
  )
  vpp.ValidateVppMtu(FLAGS.vpp_mtu, state.nic.mtu)
  vpp.ValidateBaselineMtu(FLAGS.nccl_vpp_baseline_mtu, state.nic.mtu)
  vpp.SaveNodeState(vm, state)
  return state


def Prepare(benchmark_spec: Any) -> None:
  """Prepares both VMs for kernel-TCP and VPP HostStack runs."""
  benchmark_spec.always_call_cleanup = True
  vms = benchmark_spec.vms
  _ValidateTwoVms(vms)
  states: list[vpp.VppNodeState] = []
  for vm in vms:
    _RunAptWithRetries(
        vm,
        'sudo rm -rf /var/lib/apt/lists/* &&'
        ' sudo apt-get -o Acquire::ForceIPv4=true'
        ' -o Acquire::Retries=3 update &&'
        ' sudo DEBIAN_FRONTEND=noninteractive apt-get'
        ' -o Acquire::ForceIPv4=true install -y'
        ' curl iputils-ping iperf3',
        'install base packages (curl iputils-ping iperf3)',
    )
    states.append(_PrepareNodeState(vm))
  for vm in vms:
    _InstallNvidiaDriver(vm)
  for vm in vms:
    vm.AuthenticateVm()
    vm.Install('nccl_tests')
  _CreateHostfile(vms, FLAGS.nccl_slots)
  vpp.BuildPackages(vms[0])
  vpp.DistributeAndInstall(vms[0], vms[1])
  for vm in vms:
    vpp.EnsureLdpUdpBypassShim(vm)
  for vm, state in zip(vms, states):
    vpp.PrepareHostForVpp(vm, state)
  if not FLAGS.nccl_vpp_run_kernel_baseline:
    for vm, state in zip(vms, states):
      vpp.EnsureNicMode(vm, 'vpp', state)


def _BaselineMtu(states: Sequence[vpp.VppNodeState]) -> int:
  advertised = {state.nic.mtu for state in states}
  if len(advertised) != 1:
    raise errors.Benchmarks.UnsupportedConfigError(
        'Both VMs must have the same nic1 VPC-advertised MTU for the'
        f' kernel-TCP baseline; got {sorted(advertised)}.'
    )
  return vpp.ValidateBaselineMtu(
      FLAGS.nccl_vpp_baseline_mtu, next(iter(advertised))
  )


def _InstallWrapperScript(
    vm: Any, state: vpp.VppNodeState, env: Mapping[str, str]
) -> str:
  extra_env = {
      key: value
      for key, value in env.items()
      if key not in ('NCCL_SOCKET_NTHREADS',)
  }
  extra_env.setdefault('PMIX_MCA_ptl', '^tcp')
  ldp_preload_path = (
      f'{vpp.VPP_LDP_UDP_BYPASS_PATH}:{vpp.GetVclLdPreloadPath(vm)}'
  )
  script = vpp.RenderRunScript(
      state.core_layout.rank_cores,
      extra_env=extra_env,
      socket_nthreads=env.get('NCCL_SOCKET_NTHREADS', '1'),
      ldp_preload_path=ldp_preload_path,
  )
  vm_util.CreateRemoteFile(vm, script, _WRAPPER_PATH)
  vm.RemoteCommand(f'chmod +x {shlex.quote(_WRAPPER_PATH)}')
  return _WRAPPER_PATH


def _RunIperf3LdpPreflight(
    master_vm: Any, server_vm: Any, server_ip: str, port: int = 5201
) -> None:
  """Runs a short iperf3 client/server check through VCL LD_PRELOAD."""
  # iperf3 uses select()/FD_SET(). Keep VCL virtual descriptors below
  # FD_SETSIZE (1024) so glibc's fortify checks do not abort the client.
  preflight_sid_bit = min(FLAGS.vpp_ldp_sid_bit, 9)
  env = (
      f'VCL_CONFIG={shlex.quote(vpp.VPP_VCL_CONF_PATH)}'
      f' LD_PRELOAD={shlex.quote(vpp.GetVclLdPreloadPath(server_vm))}'
      f' LDP_SID_BIT={preflight_sid_bit}'
      ' LDP_DEBUG=1 VCL_DEBUG=1'
  )
  server_inner = (
      f'nohup env {env} iperf3 -4 -s -B {shlex.quote(server_ip)}'
      f' -p {port}'
      ' > /tmp/pkb_iperf3_server.log 2>&1 < /dev/null & echo $!'
  )
  try:
    stdout, _ = server_vm.RemoteCommand(
        f'sg vpp -c {shlex.quote(server_inner)}'
    )
    pid = stdout.strip().splitlines()[-1].strip() if stdout.strip() else ''
    if not pid.isdigit():
      raise errors.Benchmarks.PrepareException(
          f'Unable to start iperf3 LDP server; pid output: {stdout!r}'
      )
    time.sleep(2)
    client_inner = (
        f'env {env} iperf3 -4 -c {shlex.quote(server_ip)}'
        f' -p {port} -t 2'
    )
    try:
      client_stdout, _ = master_vm.RemoteCommand(
          f'sg vpp -c {shlex.quote(client_inner)}', timeout=15
      )
    except (
        errors.VirtualMachine.RemoteCommandError,
        errors.VmUtil.IssueCommandTimeoutError,
    ) as e:
      diag = _CaptureIperfPreflightDiagnostics(master_vm, server_vm)
      raise errors.Benchmarks.PrepareException(
          f'iperf3 LDP preflight failed: {e}\nDiagnostics:\n{diag}'
      ) from e
    if 'Bitrate' not in client_stdout and 'bits/sec' not in client_stdout:
      diag = _CaptureIperfPreflightDiagnostics(master_vm, server_vm)
      raise errors.Benchmarks.PrepareException(
          'iperf3 LDP preflight produced no throughput output:'
          f' {client_stdout!r}\nDiagnostics:\n{diag}'
      )
  finally:
    if 'pid' in locals() and pid.isdigit():
      server_vm.RemoteCommand(
          f'kill {pid} || true', ignore_failure=True
      )


def _CaptureIperfPreflightDiagnostics(
    master_vm: Any, server_vm: Any
) -> str:
  """Collects VCL/VPP diagnostics for a failed iperf3 LDP preflight."""
  sections: list[str] = []
  for label, vm in (('server', server_vm), ('client', master_vm)):
    log_file = (
        'cat /tmp/pkb_iperf3_server.log 2>&1 || true'
        if label == 'server'
        else 'true'
    )
    stdout, _ = vm.RemoteCommand(
        f'{log_file};'
        ' sudo vppctl show session verbose 2>&1;'
        ' sudo vppctl show errors 2>&1;'
        ' sudo vppctl show interface 2>&1',
        ignore_failure=True,
    )
    sections.append(f'=== {label} ===\n{stdout}')
  return '\n'.join(sections)


def RunPreflight(
    vms: Sequence[Any], states: Sequence[vpp.VppNodeState]
) -> None:
  """Verifies VPP data-plane reachability and optional iperf3 LDP."""
  for source_vm, target_state in (
      (vms[0], states[1]),
      (vms[1], states[0]),
  ):
    try:
      vpp.RunVppPing(source_vm, target_state.nic.ipv4_address)
    except errors.Benchmarks.PrepareException as e:
      if not FLAGS.nccl_vpp_iperf_preflight:
        raise
      logging.warning(
          'VPP CLI ICMP ping preflight failed; continuing to the TCP'
          ' iperf3 LDP preflight: %s',
          e,
      )
  if FLAGS.nccl_vpp_iperf_preflight:
    _RunIperf3LdpPreflight(
        vms[0], vms[1], states[1].nic.ipv4_address
    )


def CaptureVppSnapshot(vm: Any) -> vpp.VppSnapshot:
  """Captures VPP interface/session counters from a VM."""
  interfaces_output, _ = vm.RemoteCommand('sudo vppctl show interface')
  sessions_output, _ = vm.RemoteCommand('sudo vppctl show session')
  return vpp.VppSnapshot(
      interfaces=vpp.ParseVppInterfaceCounters(interfaces_output),
      session_count=vpp.ParseVppSessionCount(sessions_output),
  )


def Run(benchmark_spec: Any) -> list[sample.Sample]:
  """Runs optional kernel-TCP baseline and the VPP HostStack phase."""
  vms = benchmark_spec.vms
  _ValidateTwoVms(vms)
  states = [vpp.LoadNodeState(vm) for vm in vms]
  samples: list[sample.Sample] = []
  base_params = (
      list(FLAGS.nccl_extra_params)
      + list(FLAGS.nccl_extra_params_spaceseplist)
  )

  if FLAGS.nccl_vpp_run_kernel_baseline:
    for vm, state in zip(vms, states):
      vpp.EnsureNicMode(vm, 'kernel', state)
    baseline_mtu = _BaselineMtu(states)
    sysctl_overrides = BuildBaselineSysctlOverrides()
    baseline_states = [
        CaptureBaselineState(vm, interface=state.nic.interface)
        for vm, state in zip(vms, states)
    ]
    baseline_env = BuildPhaseEnvironment(
        base_params,
        TRANSPORT_KERNEL_TCP,
        baseline_socket_nthreads=FLAGS.nccl_vpp_baseline_socket_nthreads,
        baseline_nsocks_perthread=FLAGS.nccl_vpp_baseline_nsocks_perthread,
        baseline_extra_params=FLAGS.nccl_vpp_baseline_extra_params,
        socket_ifname=states[0].nic.interface,
    )
    try:
      for vm, state in zip(vms, states):
        ApplyBaselineTuning(
            vm,
            baseline_mtu,
            sysctl_overrides,
            interface=state.nic.interface,
        )
      for operation in FLAGS.nccl_operations:
        cmd = BuildMpiCommand(
            operation,
            slots=FLAGS.nccl_slots,
            hostfile=HOSTFILE,
            transport=TRANSPORT_KERNEL_TCP,
            wrapper_path='',
            env=baseline_env,
            oob_interface=states[0].control_interface,
            data_interface=states[0].nic.interface,
        )
        for iteration in range(FLAGS.nccl_num_runs):
          stdout, _ = vms[0].RobustRemoteCommand(cmd)
          metadata = CreateMetadataDict()
          metadata.update({
              'transport': TRANSPORT_KERNEL_TCP,
              'operation': operation,
              'run_iteration': iteration,
              'baseline_mtu': baseline_mtu,
              'baseline_sysctl_overrides': sysctl_overrides,
              'baseline_env': baseline_env,
          })
          samples.extend(MakeSamplesFromOutput(metadata, stdout))
          if iteration + 1 < FLAGS.nccl_num_runs:
            time.sleep(FLAGS.nccl_seconds_between_runs)
    finally:
      for vm, state, saved in zip(vms, states, baseline_states):
        RestoreBaselineState(
            vm, saved, interface=state.nic.interface
        )

  for vm, state in zip(vms, states):
    vpp.EnsureNicMode(vm, 'vpp', state)
  vpp_env = BuildPhaseEnvironment(base_params, TRANSPORT_VPP_LDP)
  for vm, state in zip(vms, states):
    _InstallWrapperScript(vm, state, vpp_env)
  RunPreflight(vms, states)

  for operation in FLAGS.nccl_operations:
    cmd = BuildMpiCommand(
        operation,
        slots=FLAGS.nccl_slots,
        hostfile=HOSTFILE,
        transport=TRANSPORT_VPP_LDP,
        wrapper_path=_WRAPPER_PATH,
        env=vpp_env,
        oob_interface=states[0].control_interface,
    )
    for iteration in range(FLAGS.nccl_num_runs):
      before = [CaptureVppSnapshot(vm) for vm in vms]
      stdout, _ = vms[0].RobustRemoteCommand(cmd)
      after = [CaptureVppSnapshot(vm) for vm in vms]
      counter_deltas: dict[str, dict[str, int]] = {}
      session_counts: dict[str, dict[str, int]] = {}
      for idx, (vm, state, pre, post) in enumerate(
          zip(vms, states, before, after)
      ):
        deltas = vpp.CheckFastPath(
            pre,
            post,
            nic_interface=state.nic.vpp_interface_name,
        )
        counter_deltas[f'vm{idx}'] = {
            name: counters.ToDict()
            for name, counters in deltas.items()
        }
        session_counts[f'vm{idx}'] = {
            'before': pre.session_count,
            'after': post.session_count,
        }
      metadata = CreateMetadataDict()
      metadata.update({
          'transport': TRANSPORT_VPP_LDP,
          'operation': operation,
          'run_iteration': iteration,
          'vpp_env': vpp_env,
          'vpp_counter_deltas': counter_deltas,
          'vpp_session_counts': session_counts,
      })
      samples.extend(MakeSamplesFromOutput(metadata, stdout))
      if iteration + 1 < FLAGS.nccl_num_runs:
        time.sleep(FLAGS.nccl_seconds_between_runs)
  return samples


def Cleanup(benchmark_spec: Any) -> None:
  """Stops VPP and restores nic1 to kernel mode on both VMs."""
  for vm in getattr(benchmark_spec, 'vms', []):
    try:
      vpp.EnsureNicMode(vm, 'kernel')
    except Exception:  # pylint: disable=broad-except
      logging.exception('Failed to restore nic1 to kernel mode on %s.', vm)
