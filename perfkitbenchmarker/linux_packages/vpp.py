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
"""VPP HostStack + DPDK helpers for the nccl_vpp benchmark.

The package builds VPP from source on the first VM, distributes the produced
packages to the second VM, and provides idempotent host/network state helpers
used by the benchmark lifecycle.
"""

import dataclasses
import ipaddress
import json
import logging
import os
import re
import shlex
import time
from typing import Any, Callable, Mapping, Sequence

from absl import flags
from perfkitbenchmarker import errors
from perfkitbenchmarker import vm_util

FLAGS = flags.FLAGS

VPP_DEFAULT_GIT_REPO = 'https://gerrit.fd.io/r/vpp'
VPP_DEFAULT_GIT_REF = 'v26.10'
VPP_DEFAULT_NUM_WORKERS = 4
VPP_DEFAULT_RX_QUEUES = 1
VPP_DEFAULT_TX_QUEUES = 1
VPP_DEFAULT_MTU = 1460
VPP_DEFAULT_FIFO_SIZE_MB = 8
VPP_DEFAULT_LDP_SID_BIT = 12
VPP_DEFAULT_2M_HUGEPAGES = 2048

NIC0_INTERFACE = 'nic0'
NIC1_INTERFACE = 'nic1'
VPP_HOST_INTERFACE = 'vpp0'
VPP_DATA_INTERFACE_NAME = 'data0'
VPP_TAP_INTERFACE = 'tap0'
NIC1_METADATA_PATH = '/var/tmp/pkb_vpp_nic1.json'
VPP_STARTUP_CONF_PATH = '/etc/vpp/startup.conf'
VPP_BOOTSTRAP_PATH = '/etc/vpp/bootstrap.vpp'
VPP_VCL_CONF_PATH = '/etc/vpp/vcl.conf'
VPP_APP_SOCKET_DIR = '/run/vpp/app_ns_sockets/default'
VPP_LDP_PRELOAD_PATH = '/usr/lib/x86_64-linux-gnu/libvcl_ldpreload.so'
VPP_LDP_UDP_BYPASS_PATH = '/usr/local/lib/libldp_udp_bypass.so'
SYSTEMD_NETWORKD_DROPIN_PATH = '/etc/systemd/network/10-vpp0.network'

TAP0_LEAK_FLOOR_BYTES = 1_000_000
TAP0_LEAK_RATIO = 0.01

_VPP_GIT_REPO = flags.DEFINE_string(
    'vpp_git_repo',
    VPP_DEFAULT_GIT_REPO,
    'Git repository for VPP.',
)
_VPP_GIT_REF = flags.DEFINE_string(
    'vpp_git_ref',
    VPP_DEFAULT_GIT_REF,
    'Git reference (tag, branch, or commit) for VPP.',
)
_VPP_NUM_WORKERS = flags.DEFINE_integer(
    'vpp_num_workers',
    VPP_DEFAULT_NUM_WORKERS,
    'Number of VPP worker cores allocated on the nic1 NUMA node.',
    lower_bound=1,
)
_VPP_RX_QUEUES = flags.DEFINE_integer(
    'vpp_rx_queues',
    VPP_DEFAULT_RX_QUEUES,
    'Number of VPP DPDK RX queues.',
    lower_bound=1,
)
_VPP_TX_QUEUES = flags.DEFINE_integer(
    'vpp_tx_queues',
    VPP_DEFAULT_TX_QUEUES,
    'Number of VPP DPDK TX queues.',
    lower_bound=1,
)
_VPP_MTU = flags.DEFINE_integer(
    'vpp_mtu',
    VPP_DEFAULT_MTU,
    'MTU configured on the VPP and Linux vpp0 interfaces.',
    lower_bound=68,
)
_VPP_FIFO_SIZE_MB = flags.DEFINE_integer(
    'vpp_fifo_size_mb',
    VPP_DEFAULT_FIFO_SIZE_MB,
    'VCL RX/TX FIFO size in MiB.',
    lower_bound=1,
)
_VPP_LDP_SID_BIT = flags.DEFINE_integer(
    'vpp_ldp_sid_bit',
    VPP_DEFAULT_LDP_SID_BIT,
    'Session ID bit value passed to the VCL LD_PRELOAD library.',
    lower_bound=1,
)
_VPP_USE_1G_HUGEPAGES = flags.DEFINE_bool(
    'vpp_use_1g_hugepages',
    False,
    'Reserved for 1G hugepage + isolcpus support. Not implemented in the'
    ' initial delivery.',
)


@dataclasses.dataclass(frozen=True)
class NicConfig:
  """Metadata captured from nic1 before it is bound to VPP."""

  interface: str
  pci_bdf: str
  driver: str
  numa_node: int
  ipv4_address: str
  ipv4_prefixlen: int
  subnet_cidr: str
  gateway_ip: str
  gateway_mac: str
  mtu: int

  @property
  def vpp_interface_name(self) -> str:
    return VPP_DATA_INTERFACE_NAME

  def ToDict(self) -> dict[str, Any]:
    return dataclasses.asdict(self)

  @classmethod
  def FromDict(cls, values: Mapping[str, Any]) -> 'NicConfig':
    return cls(**dict(values))


@dataclasses.dataclass(frozen=True)
class CoreLayout:
  """Deterministic VPP + nccl-tests CPU layout."""

  numa_node: int
  main_core: int
  worker_cores: tuple[int, ...]
  rank_cores: tuple[tuple[int, ...], ...]

  def ToDict(self) -> dict[str, Any]:
    return {
        'numa_node': self.numa_node,
        'main_core': self.main_core,
        'worker_cores': list(self.worker_cores),
        'rank_cores': [list(cores) for cores in self.rank_cores],
    }

  @classmethod
  def FromDict(cls, values: Mapping[str, Any]) -> 'CoreLayout':
    return cls(
        numa_node=int(values['numa_node']),
        main_core=int(values['main_core']),
        worker_cores=tuple(int(c) for c in values['worker_cores']),
        rank_cores=tuple(
            tuple(int(c) for c in cores) for cores in values['rank_cores']
        ),
    )


@dataclasses.dataclass(frozen=True)
class VppNodeState:
  """Persisted per-VM topology and core layout."""

  nic: NicConfig
  core_layout: CoreLayout
  control_interface: str = NIC0_INTERFACE

  def ToDict(self) -> dict[str, Any]:
    return {
        'nic': self.nic.ToDict(),
        'core_layout': self.core_layout.ToDict(),
        'control_interface': self.control_interface,
    }

  @classmethod
  def FromDict(cls, values: Mapping[str, Any]) -> 'VppNodeState':
    return cls(
        nic=NicConfig.FromDict(values['nic']),
        core_layout=CoreLayout.FromDict(values['core_layout']),
        control_interface=values.get('control_interface', NIC0_INTERFACE),
    )


@dataclasses.dataclass(frozen=True)
class NetworkInterfaces:
  """GCE control-plane and data-plane Linux interface names."""

  control: str
  data: str


@dataclasses.dataclass(frozen=True)
class VppInterfaceCounters:
  """Byte counters for one VPP interface."""

  rx_bytes: int = 0
  tx_bytes: int = 0

  @property
  def total_bytes(self) -> int:
    return self.rx_bytes + self.tx_bytes

  def __sub__(self, other: 'VppInterfaceCounters') -> 'VppInterfaceCounters':
    if self.rx_bytes < other.rx_bytes or self.tx_bytes < other.tx_bytes:
      raise errors.Benchmarks.RunError(
          'VPP interface counters decreased; cannot compute delta.'
      )
    return VppInterfaceCounters(
        rx_bytes=self.rx_bytes - other.rx_bytes,
        tx_bytes=self.tx_bytes - other.tx_bytes,
    )

  def ToDict(self) -> dict[str, int]:
    return {
        'rx_bytes': self.rx_bytes,
        'tx_bytes': self.tx_bytes,
        'total_bytes': self.total_bytes,
    }


@dataclasses.dataclass(frozen=True)
class VppSnapshot:
  """VPP interface and session counters at one point in time."""

  interfaces: Mapping[str, VppInterfaceCounters]
  session_count: int = 0


def ParseCpulist(cpulist: str) -> list[int]:
  """Parses a Linux cpulist such as '0-3,8,10-11' into sorted integers."""
  cpus: set[int] = set()
  for token in cpulist.strip().split(','):
    token = token.strip()
    if not token:
      continue
    if '-' in token:
      parts = token.split('-')
      if len(parts) != 2:
        raise ValueError(f'Invalid cpulist range: {token!r}')
      try:
        start, end = int(parts[0]), int(parts[1])
      except ValueError as e:
        raise ValueError(f'Invalid cpulist range: {token!r}') from e
      if start < 0 or end < start:
        raise ValueError(f'Invalid cpulist range: {token!r}')
      cpus.update(range(start, end + 1))
    else:
      try:
        cpu = int(token)
      except ValueError as e:
        raise ValueError(f'Invalid CPU in cpulist: {token!r}') from e
      if cpu < 0:
        raise ValueError(f'Invalid CPU in cpulist: {token!r}')
      cpus.add(cpu)
  return sorted(cpus)


def AllocateCoreLayout(
    numa_node: int,
    cpus: Sequence[int],
    num_workers: int,
    num_ranks: int,
) -> CoreLayout:
  """Allocates VPP main/worker cores and contiguous rank core chunks.

  CPU 0 is always excluded so Linux housekeeping and nic0 remain off the
  VPP/rank cores.

  Args:
    numa_node: NUMA node the CPUs belong to.
    cpus: Online CPUs on that NUMA node.
    num_workers: Number of VPP worker cores.
    num_ranks: Number of nccl-tests rank processes per VM (nccl_slots).

  Returns:
    A CoreLayout with a main core, worker cores, and one CPU chunk per rank.

  Raises:
    ValueError: If num_workers or num_ranks is not positive.
    errors.Benchmarks.UnsupportedConfigError: If there are not enough cores.
  """
  if num_workers < 1:
    raise ValueError('num_workers must be >= 1')
  if num_ranks < 1:
    raise ValueError('num_ranks must be >= 1')
  eligible = sorted({int(cpu) for cpu in cpus if int(cpu) != 0})
  required = 1 + num_workers + num_ranks
  if len(eligible) < required:
    raise errors.Benchmarks.UnsupportedConfigError(
        f'NUMA node {numa_node} has only {len(eligible)} usable cores after'
        f' excluding CPU 0, but VPP + nccl_vpp requires {required}'
        f' (1 main + {num_workers} workers + {num_ranks} ranks).'
    )
  main_core = eligible[0]
  worker_cores = tuple(eligible[1 : 1 + num_workers])
  remaining = eligible[1 + num_workers :]
  base, extra = divmod(len(remaining), num_ranks)
  rank_cores: list[tuple[int, ...]] = []
  offset = 0
  for rank_idx in range(num_ranks):
    size = base + (1 if rank_idx < extra else 0)
    rank_cores.append(tuple(remaining[offset : offset + size]))
    offset += size
  return CoreLayout(
      numa_node=numa_node,
      main_core=main_core,
      worker_cores=worker_cores,
      rank_cores=tuple(rank_cores),
  )


def ParseIpv4Address(output: str) -> tuple[str, int]:
  """Parses an IPv4 address and prefix from `ip -o -4 addr show` output."""
  match = re.search(
      r'\binet\s+(\d{1,3}(?:\.\d{1,3}){3})/(\d{1,2})\b', output
  )
  if not match:
    raise errors.Setup.InvalidSetupError(
        f'Unable to parse IPv4 address from: {output!r}'
    )
  try:
    address = ipaddress.IPv4Address(match.group(1))
  except ipaddress.AddressValueError as e:
    raise errors.Setup.InvalidSetupError(
        f'Invalid IPv4 address in: {output!r}'
    ) from e
  prefixlen = int(match.group(2))
  if not 1 <= prefixlen <= 32:
    raise errors.Setup.InvalidSetupError(
        f'Invalid IPv4 prefix length {prefixlen} in: {output!r}'
    )
  return str(address), prefixlen


def ParseDefaultGateway(output: str) -> str:
  """Parses the IPv4 default gateway from `ip route show default` output."""
  match = re.search(r'\bvia\s+(\d{1,3}(?:\.\d{1,3}){3})\b', output)
  if not match:
    raise errors.Setup.InvalidSetupError(
        f'Unable to parse default gateway from: {output!r}'
    )
  try:
    return str(ipaddress.IPv4Address(match.group(1)))
  except ipaddress.AddressValueError as e:
    raise errors.Setup.InvalidSetupError(
        f'Invalid gateway address in: {output!r}'
    ) from e


def ParseGatewayFromRoutes(
    output: str, ipv4_address: str | None = None
) -> str | None:
  """Parses a gateway from `ip route` output, preferring covering routes.

  Secondary GCE NICs commonly have a subnet route via the gateway but no
  default route. Prefer an explicit default route, then a route whose
  destination network covers the NIC address, then the first route with a
  gateway.
  """
  parsed_routes: list[tuple[str, str]] = []
  for line in output.splitlines():
    line = line.strip()
    if not line:
      continue
    tokens = line.split()
    match = re.search(r'\bvia\s+(\d{1,3}(?:\.\d{1,3}){3})\b', line)
    if not match:
      continue
    try:
      gateway = str(ipaddress.IPv4Address(match.group(1)))
    except ipaddress.AddressValueError as e:
      raise errors.Setup.InvalidSetupError(
          f'Invalid gateway address in route: {line!r}'
      ) from e
    parsed_routes.append((tokens[0], gateway))
  if not parsed_routes:
    return None
  for destination, gateway in parsed_routes:
    if destination == 'default':
      return gateway
  if ipv4_address is not None:
    try:
      address = ipaddress.IPv4Address(ipv4_address)
    except ipaddress.AddressValueError:
      address = None
    if address is not None:
      for destination, gateway in parsed_routes:
        try:
          network = ipaddress.IPv4Network(destination, strict=False)
        except (ipaddress.AddressValueError, ipaddress.NetmaskValueError):
          continue
        if address in network and destination != f'{address}/32':
          return gateway
  return parsed_routes[0][1]


def DeriveGatewayFromSubnetCidr(
    subnet_cidr: str, ipv4_address: str | None = None
) -> str:
  """Derives the GCE subnet gateway (first host address) from its CIDR."""
  try:
    network = ipaddress.IPv4Network(subnet_cidr, strict=False)
  except (ipaddress.AddressValueError, ipaddress.NetmaskValueError) as e:
    raise errors.Setup.InvalidSetupError(
        f'Invalid subnet CIDR: {subnet_cidr!r}'
    ) from e
  if network.num_addresses < 4:
    raise errors.Setup.InvalidSetupError(
        f'Subnet {subnet_cidr!r} is too small to have a GCE gateway.'
    )
  gateway = str(ipaddress.IPv4Address(int(network.network_address) + 1))
  if ipv4_address is not None and gateway == ipv4_address:
    raise errors.Setup.InvalidSetupError(
        f'Derived gateway {gateway} collides with NIC address'
        f' {ipv4_address}.'
    )
  return gateway


def ParseSubnetCidr(raw_subnetmask: str, ipv4_address: str) -> str:
  """Converts a GCE subnetmask value into a canonical IPv4 network CIDR."""
  raw = raw_subnetmask.strip()
  if not raw:
    raise errors.Setup.InvalidSetupError('Empty subnetmask value.')
  try:
    if '/' in raw:
      network = ipaddress.IPv4Network(raw, strict=False)
    else:
      iface = ipaddress.IPv4Interface(f'{ipv4_address}/{raw}')
      network = iface.network
  except (ipaddress.AddressValueError, ipaddress.NetmaskValueError) as e:
    raise errors.Setup.InvalidSetupError(
        f'Unable to parse subnetmask {raw!r} for {ipv4_address}.'
    ) from e
  return str(network)


def ParseGatewayMac(neigh_output: str, gateway_ip: str) -> str:
  """Parses the lladdr for gateway_ip from `ip neigh` output."""
  for line in neigh_output.splitlines():
    line = line.strip()
    if not line or gateway_ip not in line:
      continue
    match = re.search(r'\blladdr\s+([0-9a-fA-F:]{17})\b', line)
    if match:
      return match.group(1)
  raise errors.Setup.InvalidSetupError(
      f'No neighbor entry with lladdr found for gateway {gateway_ip}:'
      f' {neigh_output!r}'
  )


def CaptureNicConfig(
    vm: Any,
    interface: str = NIC1_INTERFACE,
    interface_index: int = 1,
) -> NicConfig:
  """Captures data NIC topology and addressing metadata from a VM."""
  ip_output, _ = vm.RemoteCommand(
      f'ip -o -4 addr show dev {shlex.quote(interface)}'
  )
  ipv4_address, prefixlen = ParseIpv4Address(ip_output)

  bdf_output, _ = vm.RemoteCommand(
      'basename "$(readlink -f'
      f' /sys/class/net/{shlex.quote(interface)}/device)"'
  )
  pci_bdf = bdf_output.strip()
  if not re.fullmatch(
      r'[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]', pci_bdf
  ):
    raise errors.Setup.InvalidSetupError(
        f'Invalid PCI BDF for {interface}: {pci_bdf!r}'
    )

  driver_output, _ = vm.RemoteCommand(
      'basename "$(readlink -f'
      f' /sys/class/net/{shlex.quote(interface)}/device/driver)"'
  )
  driver = driver_output.strip()
  if driver != 'gve':
    raise errors.Setup.InvalidSetupError(
        f'{interface} must be gve-backed before VPP setup; found {driver!r}.'
    )

  numa_output, _ = vm.RemoteCommand(
      f'cat /sys/bus/pci/devices/{shlex.quote(pci_bdf)}/numa_node'
  )
  try:
    numa_node = int(numa_output.strip())
  except ValueError as e:
    raise errors.Setup.InvalidSetupError(
        f'Invalid NUMA node for {interface}: {numa_output!r}'
    ) from e
  if numa_node < 0:
    numa_node = 0

  mtu_output, _ = vm.RemoteCommand(
      f'cat /sys/class/net/{shlex.quote(interface)}/mtu'
  )
  try:
    mtu = int(mtu_output.strip())
  except ValueError as e:
    raise errors.Setup.InvalidSetupError(
        f'Invalid MTU for {interface}: {mtu_output!r}'
    ) from e

  route_output, _ = vm.RemoteCommand(
      f'ip -o -4 route show dev {shlex.quote(interface)}'
  )
  gateway_ip = ParseGatewayFromRoutes(route_output, ipv4_address)

  subnetmask_output, _ = vm.RemoteCommand(
      "curl -fsS -H 'Metadata-Flavor: Google'"
      ' http://metadata.google.internal/computeMetadata/v1/instance/'
      f'network-interfaces/{interface_index}/subnetmask'
  )
  subnet_cidr = ParseSubnetCidr(subnetmask_output, ipv4_address)

  if gateway_ip is None:
    gateway_output, _ = vm.RemoteCommand(
        "curl -fsS -H 'Metadata-Flavor: Google'"
        ' http://metadata.google.internal/computeMetadata/v1/instance/'
        f'network-interfaces/{interface_index}/gateway',
        ignore_failure=True,
    )
    candidate = gateway_output.strip()
    try:
      gateway_ip = (
          str(ipaddress.IPv4Address(candidate)) if candidate else None
      )
    except ipaddress.AddressValueError:
      gateway_ip = None
    if gateway_ip is None:
      gateway_ip = DeriveGatewayFromSubnetCidr(
          subnet_cidr, ipv4_address
      )

  neigh_output, _ = vm.RemoteCommand(
      f'ping -c 1 -W 1 -I {shlex.quote(interface)}'
      f' {shlex.quote(gateway_ip)} >/dev/null 2>&1 || true;'
      f' ip -o neigh show dev {shlex.quote(interface)}'
  )
  gateway_mac = ParseGatewayMac(neigh_output, gateway_ip)

  return NicConfig(
      interface=interface,
      pci_bdf=pci_bdf,
      driver=driver,
      numa_node=numa_node,
      ipv4_address=ipv4_address,
      ipv4_prefixlen=prefixlen,
      subnet_cidr=subnet_cidr,
      gateway_ip=gateway_ip,
      gateway_mac=gateway_mac,
      mtu=mtu,
  )


def GetOnlineCpusForNumaNode(vm: Any, numa_node: int) -> list[int]:
  """Returns online CPUs for a NUMA node."""
  output, _ = vm.RemoteCommand(
      f'cat /sys/devices/system/node/node{numa_node}/cpulist'
  )
  return ParseCpulist(output)


def ParseIpLinkMacMap(output: str) -> dict[str, str]:
  """Maps lower-case MAC addresses to Linux interface names."""
  mapping: dict[str, str] = {}
  for line in output.splitlines():
    match = re.match(
        r'^\d+:\s+([^:@\s]+)(?:@\S+)?:\s+.*\blink/ether\s+'
        r'([0-9a-fA-F:]{17})\b',
        line,
    )
    if match:
      mapping[match.group(2).lower()] = match.group(1)
  return mapping


def DiscoverGceNetworkInterfaces(vm: Any) -> NetworkInterfaces:
  """Discovers Linux interface names for GCE nic0 and nic1 by MAC."""
  metadata_output, _ = vm.RemoteCommand(
      "for i in 0 1; do"
      " printf 'nic%s=' \"$i\";"
      " curl -fsS -H 'Metadata-Flavor: Google'"
      ' http://metadata.google.internal/computeMetadata/v1/instance/'
      "network-interfaces/$i/mac;"
      ' echo;'
      ' done'
  )
  metadata_macs: dict[str, str] = {}
  for line in metadata_output.splitlines():
    if '=' not in line:
      continue
    key, value = line.split('=', 1)
    key = key.strip()
    value = value.strip().lower()
    if key in ('nic0', 'nic1') and value:
      metadata_macs[key] = value
  missing_metadata = [
      key for key in ('nic0', 'nic1') if key not in metadata_macs
  ]
  if missing_metadata:
    raise errors.Setup.InvalidSetupError(
        'Unable to read GCE NIC MAC addresses from metadata; missing '
        f'{missing_metadata}. Output: {metadata_output!r}'
    )
  link_output, _ = vm.RemoteCommand('ip -o link show')
  mac_to_interface = ParseIpLinkMacMap(link_output)
  missing_links = [
      f'{key}={mac}'
      for key, mac in metadata_macs.items()
      if mac not in mac_to_interface
  ]
  if missing_links:
    raise errors.Setup.InvalidSetupError(
        'Unable to match GCE NIC MAC addresses to Linux interfaces; missing '
        f'{missing_links}. ip link output: {link_output!r}'
    )
  control = mac_to_interface[metadata_macs['nic0']]
  data = mac_to_interface[metadata_macs['nic1']]
  if control == data:
    raise errors.Setup.InvalidSetupError(
        f'GCE nic0 and nic1 resolved to the same Linux interface: {data!r}.'
    )
  return NetworkInterfaces(control=control, data=data)


def CaptureNodeState(
    vm: Any, num_workers: int, num_ranks: int
) -> VppNodeState:
  """Captures NIC metadata and computes the NUMA-local core layout."""
  interfaces = DiscoverGceNetworkInterfaces(vm)
  nic = CaptureNicConfig(vm, interface=interfaces.data, interface_index=1)
  cpus = GetOnlineCpusForNumaNode(vm, nic.numa_node)
  layout = AllocateCoreLayout(
      nic.numa_node, cpus, num_workers=num_workers, num_ranks=num_ranks
  )
  return VppNodeState(
      nic=nic,
      core_layout=layout,
      control_interface=interfaces.control,
  )


def SaveNodeState(
    vm: Any,
    state: VppNodeState,
    path: str = NIC1_METADATA_PATH,
) -> None:
  """Persists VppNodeState as JSON on the VM."""
  payload = json.dumps(state.ToDict(), sort_keys=True)
  cmd = (
      f'sudo mkdir -p {shlex.quote(os.path.dirname(path))} &&'
      f' sudo tee {shlex.quote(path)} >/dev/null <<\'EOF\'\n'
      f'{payload}\n'
      'EOF'
  )
  vm.RemoteCommand(cmd)


def LoadNodeState(
    vm: Any, path: str = NIC1_METADATA_PATH
) -> VppNodeState:
  """Loads persisted VppNodeState from the VM."""
  stdout, _ = vm.RemoteCommand(f'cat {shlex.quote(path)}')
  try:
    payload = json.loads(stdout)
    return VppNodeState.FromDict(payload)
  except (ValueError, TypeError, KeyError) as e:
    raise errors.Setup.InvalidSetupError(
        f'Unable to parse persisted VPP state at {path}: {e}'
    ) from e


def ValidateBaselineMtu(
    baseline_mtu: int | None, advertised_mtu: int
) -> int:
  """Returns the effective baseline MTU, validating it against VPC MTU."""
  if baseline_mtu is None:
    return advertised_mtu
  if baseline_mtu <= 0:
    raise errors.Config.InvalidValue(
        f'--nccl_vpp_baseline_mtu must be positive; got {baseline_mtu}.'
    )
  if baseline_mtu > advertised_mtu:
    raise errors.Config.InvalidValue(
        f'--nccl_vpp_baseline_mtu ({baseline_mtu}) exceeds nic1 advertised'
        f' VPC MTU ({advertised_mtu}).'
    )
  return baseline_mtu


def ValidateVppMtu(vpp_mtu: int, advertised_mtu: int) -> int:
  """Validates the VPP MTU against the nic1 advertised VPC MTU."""
  if vpp_mtu <= 0:
    raise errors.Config.InvalidValue(
        f'--vpp_mtu must be positive; got {vpp_mtu}.'
    )
  if vpp_mtu > advertised_mtu:
    raise errors.Config.InvalidValue(
        f'--vpp_mtu ({vpp_mtu}) exceeds nic1 advertised VPC MTU'
        f' ({advertised_mtu}).'
    )
  return vpp_mtu


def ParseVppInterfaceCounters(
    output: str,
) -> dict[str, VppInterfaceCounters]:
  """Parses byte counters from `vppctl show interface` output.

  Supports both the common VPP layout where counters are indented under each
  interface and a compact layout where an interface line is followed by
  counter columns.
  """
  raw: dict[str, dict[str, int]] = {}
  current: str | None = None
  header_tokens = {'Name', 'Counter', 'Count'}
  for line in output.splitlines():
    if not line.strip():
      continue
    rx_tx_match = re.search(
        r'\b(rx|tx)\s+bytes\s+(\d+)\b', line, flags=re.IGNORECASE
    )
    if rx_tx_match and current is not None:
      direction = rx_tx_match.group(1).lower()
      raw.setdefault(current, {'rx_bytes': 0, 'tx_bytes': 0})
      raw[current][f'{direction}_bytes'] = int(rx_tx_match.group(2))
      continue
    if line[0].isspace():
      continue
    tokens = line.split()
    if not tokens or tokens[0] in header_tokens:
      continue
    if tokens[0].lower() in {'rx', 'tx', 'drops', 'ip4', 'ip6'}:
      continue
    current = tokens[0]
    raw.setdefault(current, {'rx_bytes': 0, 'tx_bytes': 0})
  return {
      name: VppInterfaceCounters(
          rx_bytes=values['rx_bytes'], tx_bytes=values['tx_bytes']
      )
      for name, values in raw.items()
  }


def ParseVppSessionCount(output: str) -> int:
  """Parses the number of active sessions from `vppctl show session`."""
  summary = re.search(
      r'(?im)^\s*(?:active\s+)?sessions?\s*[:=]\s*(\d+)\s*$', output
  )
  if summary:
    return int(summary.group(1))
  thread_counts = re.findall(
      r'(?im)^\s*Thread\s+\d+:\s+'
      r'(?:active\s+sessions\s+)?(\d+)(?:\s+sessions?)?'
      r'(?:\s+closed\s+\d+)?\s*$',
      output,
  )
  if thread_counts:
    return sum(int(count) for count in thread_counts)
  table_rows = re.findall(r'^\s*\[[0-9:]+\]', output, flags=re.MULTILINE)
  return len(table_rows)


def ComputeCounterDeltas(
    before: Mapping[str, VppInterfaceCounters],
    after: Mapping[str, VppInterfaceCounters],
) -> dict[str, VppInterfaceCounters]:
  """Computes per-interface byte deltas between two snapshots."""
  names = set(before) | set(after)
  deltas: dict[str, VppInterfaceCounters] = {}
  for name in sorted(names):
    deltas[name] = after.get(name, VppInterfaceCounters()) - before.get(
        name, VppInterfaceCounters()
    )
  return deltas


def ShouldFailTap0Leak(
    nic_delta: VppInterfaceCounters,
    tap0_delta: VppInterfaceCounters,
    floor_bytes: int = TAP0_LEAK_FLOOR_BYTES,
    ratio: float = TAP0_LEAK_RATIO,
) -> bool:
  """Returns True when tap0 carried bulk/fallback traffic."""
  tap_bytes = tap0_delta.total_bytes
  if tap_bytes <= floor_bytes:
    return False
  nic_bytes = nic_delta.total_bytes
  if nic_bytes <= 0:
    return True
  return tap_bytes > ratio * nic_bytes


def CheckFastPath(
    before: VppSnapshot,
    after: VppSnapshot,
    nic_interface: str,
    tap_interface: str | None = None,
    floor_bytes: int = TAP0_LEAK_FLOOR_BYTES,
    ratio: float = TAP0_LEAK_RATIO,
) -> dict[str, VppInterfaceCounters]:
  """Validates that bulk data stayed on the VPP HostStack fast path.

  Args:
    before: Snapshot before the nccl-tests invocation.
    after: Snapshot after the nccl-tests invocation.
    nic_interface: VPP name of the physical NIC interface.
    tap_interface: Optional VPP name of the Linux-CP TAP interface. When
      omitted, every `tap*` interface is included in the leak check.
    floor_bytes: Ignore tap traffic at or below this byte count.
    ratio: Maximum allowed tap/NIC byte ratio above the floor.

  Returns:
    Per-interface counter deltas.

  Raises:
    errors.Benchmarks.RunError: If a Linux-CP tap carried bulk/fallback
      traffic.
  """
  deltas = ComputeCounterDeltas(before.interfaces, after.interfaces)
  nic_delta = deltas.get(nic_interface, VppInterfaceCounters())
  if tap_interface is not None:
    tap_names = [tap_interface]
  else:
    names = set(before.interfaces) | set(after.interfaces)
    tap_names = sorted(name for name in names if name.startswith('tap'))
  tap_delta = VppInterfaceCounters(
      rx_bytes=sum(
          deltas.get(name, VppInterfaceCounters()).rx_bytes
          for name in tap_names
      ),
      tx_bytes=sum(
          deltas.get(name, VppInterfaceCounters()).tx_bytes
          for name in tap_names
      ),
  )
  if ShouldFailTap0Leak(nic_delta, tap_delta, floor_bytes, ratio):
    tap_label = ','.join(tap_names) if tap_names else 'none'
    raise errors.Benchmarks.RunError(
        'VPP fast-path leak detected: bulk traffic traversed'
        f' {tap_label}.'
        f' NIC({nic_interface}) rx_bytes_delta={nic_delta.rx_bytes},'
        f' tx_bytes_delta={nic_delta.tx_bytes};'
        f' TAP({tap_label}) rx_bytes_delta={tap_delta.rx_bytes},'
        f' tx_bytes_delta={tap_delta.tx_bytes};'
        f' sessions_before={before.session_count},'
        f' sessions_after={after.session_count}.'
    )
  return deltas


def BuildStartupContext(
    nic: NicConfig,
    layout: CoreLayout,
    rx_queues: int | None = None,
    tx_queues: int | None = None,
) -> dict[str, Any]:
  """Builds the context for startup.conf.j2."""
  return {
      'main_core': layout.main_core,
      'worker_cores_csv': ','.join(str(c) for c in layout.worker_cores),
      'pci_bdf': nic.pci_bdf,
      'vpp_interface_name': nic.vpp_interface_name,
      'rx_queues': (
          FLAGS.vpp_rx_queues if rx_queues is None else rx_queues
      ),
      'tx_queues': (
          FLAGS.vpp_tx_queues if tx_queues is None else tx_queues
      ),
      'mtu': FLAGS.vpp_mtu,
  }


def BuildBootstrapContext(
    nic: NicConfig, mtu: int | None = None
) -> dict[str, Any]:
  """Builds the context for bootstrap.vpp.j2."""
  return {
      'vpp_interface_name': nic.vpp_interface_name,
      'host_interface': VPP_HOST_INTERFACE,
      'mtu': FLAGS.vpp_mtu if mtu is None else mtu,
      'ipv4_address': nic.ipv4_address,
      'ipv4_prefixlen': nic.ipv4_prefixlen,
      'gateway_ip': nic.gateway_ip,
      'gateway_mac': nic.gateway_mac,
      'subnet_cidr': nic.subnet_cidr,
  }


def BuildVclContext(
    fifo_size_mb: int | None = None,
) -> dict[str, Any]:
  """Builds the context for vcl.conf.j2."""
  return {
      'app_socket_dir': VPP_APP_SOCKET_DIR,
      'fifo_size_mb': (
          FLAGS.vpp_fifo_size_mb if fifo_size_mb is None else fifo_size_mb
      ),
  }


def RenderStartupConfig(
    nic: NicConfig,
    layout: CoreLayout,
    rx_queues: int | None = None,
    tx_queues: int | None = None,
) -> str:
  """Renders VPP startup.conf."""
  return vm_util.ReadAndRenderJinja2Template(
      'vpp/startup.conf.j2',
      **BuildStartupContext(nic, layout, rx_queues, tx_queues),
  )


def RenderBootstrapConfig(
    nic: NicConfig, mtu: int | None = None
) -> str:
  """Renders VPP bootstrap.vpp."""
  return vm_util.ReadAndRenderJinja2Template(
      'vpp/bootstrap.vpp.j2', **BuildBootstrapContext(nic, mtu)
  )


def RenderVclConfig(fifo_size_mb: int | None = None) -> str:
  """Renders VCL config."""
  return vm_util.ReadAndRenderJinja2Template(
      'vpp/vcl.conf.j2', **BuildVclContext(fifo_size_mb)
  )


def GetVclLdPreloadPath(vm: Any) -> str:
  """Locates libvcl_ldpreload.so on the VM."""
  stdout, _ = vm.RemoteCommand(
      'ls /usr/lib/*/libvcl_ldpreload.so'
      ' /usr/lib/*/libvcl_ldpreload.so.* 2>/dev/null'
      ' | head -n 1',
      ignore_failure=True,
  )
  path = stdout.strip().splitlines()[0].strip() if stdout.strip() else ''
  if not path:
    raise errors.Benchmarks.PrepareException(
        'Unable to locate libvcl_ldpreload.so under /usr/lib.'
    )
  return path


def EnsureLdpUdpBypassShim(vm: Any) -> None:
  """Builds the UDP-passthrough preload shim used ahead of libvcl_ldpreload."""
  source = vm_util.ReadAndRenderJinja2Template('vpp/ldp_udp_bypass.c')
  remote_source = '/tmp/pkb_ldp_udp_bypass.c'
  vm_util.CreateRemoteFile(vm, source, remote_source)
  vm.RemoteCommand(
      'gcc -shared -fPIC -O2 -o /tmp/pkb_ldp_udp_bypass.so'
      f' {shlex.quote(remote_source)} -ldl &&'
      ' sudo install -m 0755 /tmp/pkb_ldp_udp_bypass.so'
      f' {shlex.quote(VPP_LDP_UDP_BYPASS_PATH)}'
  )


def RenderRunScript(
    rank_cores: Sequence[Sequence[int]],
    extra_env: Mapping[str, str] | None = None,
    socket_nthreads: str = '1',
    ldp_sid_bit: int | None = None,
    ldp_preload_path: str = VPP_LDP_PRELOAD_PATH,
) -> str:
  """Renders the per-rank LD_PRELOAD/taskset wrapper script."""
  return vm_util.ReadAndRenderJinja2Template(
      'vpp/run_nccl_ldp.sh.j2',
      vcl_config_path=VPP_VCL_CONF_PATH,
      ldp_preload_path=ldp_preload_path,
      ldp_sid_bit=(
          FLAGS.vpp_ldp_sid_bit if ldp_sid_bit is None else ldp_sid_bit
      ),
      socket_ifname=VPP_HOST_INTERFACE,
      socket_nthreads=socket_nthreads,
      extra_env={
          key: shlex.quote(str(value))
          for key, value in (extra_env or {}).items()
      },
      rank_cores=[list(cores) for cores in rank_cores],
  )


def RenderVppConfigs(vm: Any, state: VppNodeState) -> None:
  """Renders VPP configs locally and installs them on the VM."""
  tmp_startup = '/tmp/pkb_vpp_startup.conf'
  tmp_bootstrap = '/tmp/pkb_vpp_bootstrap.vpp'
  tmp_vcl = '/tmp/pkb_vpp_vcl.conf'
  vm.RenderTemplate(
      'vpp/startup.conf.j2',
      tmp_startup,
      BuildStartupContext(state.nic, state.core_layout),
  )
  vm.RenderTemplate(
      'vpp/bootstrap.vpp.j2',
      tmp_bootstrap,
      BuildBootstrapContext(state.nic),
  )
  vm.RenderTemplate('vpp/vcl.conf.j2', tmp_vcl, BuildVclContext())
  vm.RemoteCommand(
      'sudo install -d /etc/vpp &&'
      f' sudo install -m 0644 {shlex.quote(tmp_startup)}'
      f' {shlex.quote(VPP_STARTUP_CONF_PATH)} &&'
      f' sudo install -m 0644 {shlex.quote(tmp_bootstrap)}'
      f' {shlex.quote(VPP_BOOTSTRAP_PATH)} &&'
      f' sudo install -m 0644 {shlex.quote(tmp_vcl)}'
      f' {shlex.quote(VPP_VCL_CONF_PATH)}'
  )


def EnsureVfioNoiommu(vm: Any) -> None:
  """Loads vfio-pci with unsafe no-IOMMU mode enabled."""
  vm.RemoteCommand(
      'sudo modprobe vfio-pci &&'
      ' echo 1 | sudo tee'
      ' /sys/module/vfio/parameters/enable_unsafe_noiommu_mode >/dev/null'
  )


def EnsureHugePages(
    vm: Any,
    numa_node: int,
    count: int = VPP_DEFAULT_2M_HUGEPAGES,
) -> None:
  """Allocates 2 MiB hugepages on the nic1 NUMA node."""
  vm.RemoteCommand(
      f'echo {int(count)} | sudo tee'
      f' /sys/devices/system/node/node{numa_node}/hugepages/'
      'hugepages-2048kB/nr_hugepages >/dev/null'
  )


def BindNicToDriver(vm: Any, pci_bdf: str, driver: str) -> None:
  """Idempotently binds a PCI device to vfio-pci or gve."""
  if driver not in ('vfio-pci', 'gve'):
    raise ValueError(f'Unsupported NIC driver: {driver!r}')
  bdf = shlex.quote(pci_bdf)
  target = shlex.quote(driver)
  cmd = (
      'set -e;'
      f' bdf={bdf}; target={target};'
      ' if [ -e /sys/bus/pci/devices/$bdf/driver ]; then'
      ' cur=$(basename "$(readlink -f /sys/bus/pci/devices/$bdf/driver)");'
      ' if [ "$cur" = "$target" ]; then exit 0; fi;'
      ' echo "$bdf" | sudo tee'
      ' /sys/bus/pci/devices/$bdf/driver/unbind >/dev/null;'
      ' fi;'
      ' echo "$target" | sudo tee'
      ' /sys/bus/pci/devices/$bdf/driver_override >/dev/null;'
      ' echo "$bdf" | sudo tee'
      ' /sys/bus/pci/drivers/$target/bind >/dev/null;'
      ' echo "" | sudo tee'
      ' /sys/bus/pci/devices/$bdf/driver_override >/dev/null'
  )
  vm.RemoteCommand(cmd)


def IsVppRunning(vm: Any) -> bool:
  """Returns whether the vpp systemd service is active."""
  stdout, _ = vm.RemoteCommand('systemctl is-active vpp || true')
  return stdout.strip() == 'active'


def StopVpp(vm: Any) -> None:
  vm.RemoteCommand('sudo systemctl stop vpp || true')


def StartVpp(vm: Any) -> None:
  vm.RemoteCommand('sudo systemctl start vpp')


def WaitForVpp(vm: Any) -> None:
  vm.RemoteCommand(
      'for i in $(seq 1 30); do'
      ' if systemctl is-active --quiet vpp &&'
      ' sudo vppctl show version >/dev/null 2>&1; then exit 0; fi;'
      ' sleep 1; done; exit 1'
  )


def ParseVppPingReceived(output: str) -> int:
  """Parses the number of received packets from `vppctl ping` output."""
  match = re.search(
      r'(\d+)\s+sent,\s*(\d+)\s+received', output, flags=re.IGNORECASE
  )
  if not match:
    raise errors.Setup.InvalidSetupError(
        f'Unable to parse vppctl ping output: {output!r}'
    )
  return int(match.group(2))


def RunVppPing(
    vm: Any,
    target_ip: str,
    repeat: int = 3,
    source_interface: str = VPP_DATA_INTERFACE_NAME,
) -> str:
  """Runs a VPP CLI ping and requires at least one reply."""
  stdout, _ = vm.RemoteCommand(
      f'sudo vppctl ping {shlex.quote(target_ip)}'
      f' source {shlex.quote(source_interface)} repeat {int(repeat)}'
  )
  received = ParseVppPingReceived(stdout)
  if received <= 0:
    diagnostics, _ = vm.RemoteCommand(
        'sudo vppctl show interface address;'
        ' sudo vppctl show interface;'
        f' sudo vppctl show ip fib {shlex.quote(target_ip)};'
        ' sudo vppctl show ip neighbor;'
        ' sudo vppctl show errors',
        ignore_failure=True,
    )
    raise errors.Benchmarks.PrepareException(
        f'VPP ping to {target_ip} received no replies: {stdout!r}\n'
        f'VPP diagnostics:\n{diagnostics}'
    )
  return stdout


def _VppDiagnostics(vm: Any) -> str:
  """Collects recent VPP service and application logs for diagnostics."""
  stdout, _ = vm.RemoteCommand(
      'sudo journalctl -u vpp -n 80 --no-pager 2>&1 || true;'
      ' sudo tail -n 80 /var/log/vpp/vpp.log 2>&1 || true',
      ignore_failure=True,
  )
  return stdout


def VerifyVppBootstrap(vm: Any, state: VppNodeState) -> None:
  """Verifies bootstrap.vpp and Linux-CP host interface state."""
  nic = state.nic
  expected_address = f'{nic.ipv4_address}/{nic.ipv4_prefixlen}'
  check_cmd = (
      'for i in $(seq 1 30); do '
      'sudo vppctl show interface address 2>/dev/null'
      f" | grep -qF {shlex.quote(expected_address)} && "
      'sudo vppctl show ip fib 2>/dev/null'
      f" | grep -qF {shlex.quote(nic.subnet_cidr)} && "
      'sudo vppctl show ip neighbor 2>/dev/null'
      f" | grep -qF {shlex.quote(nic.gateway_ip)} && "
      f'ip -o -4 addr show dev {VPP_HOST_INTERFACE} 2>/dev/null'
      f" | grep -qF {shlex.quote(expected_address)} && "
      'exit 0; sleep 1; done; exit 1'
  )
  try:
    vm.RemoteCommand(check_cmd)
  except errors.VirtualMachine.RemoteCommandError as e:
    show_output, _ = vm.RemoteCommand(
        'sudo vppctl show interface address;'
        ' sudo vppctl show interface;'
        ' sudo vppctl show ip fib;'
        ' sudo vppctl show ip neighbor;'
        f' ip -o -4 addr show dev {VPP_HOST_INTERFACE} 2>&1 || true',
        ignore_failure=True,
    )
    logs = _VppDiagnostics(vm)
    raise errors.Benchmarks.PrepareException(
        'VPP bootstrap did not apply the expected interface address, route,'
        ' static gateway neighbor, and Linux vpp0 address.\nShow output:\n'
        f'{show_output}\nVPP diagnostics:\n{logs}'
    ) from e


def EnsureVclAppSocketPermissions(vm: Any) -> None:
  """Makes the VPP app-socket API reachable by non-root vpp group users."""
  vm.RemoteCommand(
      'for i in $(seq 1 30); do'
      f' [ -S {shlex.quote(VPP_APP_SOCKET_DIR)} ] && exit 0;'
      ' sleep 1; done; exit 1'
  )
  vm.RemoteCommand(
      'sudo chgrp vpp /run/vpp /run/vpp/app_ns_sockets 2>/dev/null || true;'
      ' sudo chmod 0775 /run/vpp /run/vpp/app_ns_sockets 2>/dev/null || true;'
      f' sudo chgrp vpp {shlex.quote(VPP_APP_SOCKET_DIR)} &&'
      f' sudo chmod 0666 {shlex.quote(VPP_APP_SOCKET_DIR)}'
  )


def RestoreNicKernelState(vm: Any, nic: NicConfig) -> None:
  """Brings nic1 back up under Linux after rebinding to gve."""
  vm.RemoteCommand(
      f'sudo ip link set dev {shlex.quote(nic.interface)} up &&'
      f' sudo ip link set dev {shlex.quote(nic.interface)} mtu {nic.mtu} &&'
      ' sudo systemctl restart systemd-networkd || true'
  )


def PrepareHostForVpp(vm: Any, state: VppNodeState) -> None:
  """Applies one-time host configuration for VPP on a VM."""
  EnsureVfioNoiommu(vm)
  EnsureHugePages(vm, state.nic.numa_node)
  vm.RemoteCommand(
      'if ! getent group vpp >/dev/null; then'
      ' sudo groupadd --system vpp; fi;'
      ' if ! getent passwd vpp >/dev/null; then'
      ' sudo useradd --system --no-create-home --home-dir /run/vpp'
      ' --shell /usr/sbin/nologin --gid vpp vpp; fi;'
      ' sudo usermod -aG vpp "$(id -un)"'
  )
  dropin = (
      '[Match]\n'
      f'Name={VPP_HOST_INTERFACE}\n\n'
      '[Link]\n'
      'Unmanaged=yes\n'
  )
  vm.RemoteCommand(
      f'printf %s {shlex.quote(dropin)} |'
      f' sudo tee {shlex.quote(SYSTEMD_NETWORKD_DROPIN_PATH)} >/dev/null &&'
      ' sudo systemctl reload systemd-networkd || true'
  )


def EnsureNicMode(
    vm: Any,
    mode: str,
    state: VppNodeState | None = None,
) -> None:
  """Idempotently switches nic1 between kernel and VPP modes."""
  if mode not in ('kernel', 'vpp'):
    raise ValueError(f'Unsupported NIC mode: {mode!r}')
  if state is None:
    try:
      state = LoadNodeState(vm)
    except errors.Setup.InvalidSetupError:
      if mode == 'vpp':
        raise
      StopVpp(vm)
      return
  nic = state.nic
  if mode == 'vpp':
    if IsVppRunning(vm):
      try:
        vm.RemoteCommand(
            f'ip link show dev {VPP_HOST_INTERFACE} >/dev/null 2>&1'
        )
        return
      except errors.VirtualMachine.RemoteCommandError:
        # VPP may have been auto-started by its package with a default
        # config that has not created the Linux-CP interface yet.
        StopVpp(vm)
    EnsureVfioNoiommu(vm)
    EnsureHugePages(vm, nic.numa_node)
    BindNicToDriver(vm, nic.pci_bdf, 'vfio-pci')
    RenderVppConfigs(vm, state)
    try:
      StartVpp(vm)
      WaitForVpp(vm)
      vm.RemoteCommand(
          'for i in $(seq 1 30); do'
          f' ip link show dev {VPP_HOST_INTERFACE} >/dev/null 2>&1 &&'
          ' exit 0;'
          ' sleep 1; done; exit 1'
      )
      VerifyVppBootstrap(vm, state)
      EnsureVclAppSocketPermissions(vm)
    except errors.VirtualMachine.RemoteCommandError as e:
      logs = _VppDiagnostics(vm)
      raise errors.Benchmarks.PrepareException(
          f'VPP bring-up failed: {e}\nVPP diagnostics:\n{logs}'
      ) from e
    return

  if IsVppRunning(vm):
    StopVpp(vm)
  BindNicToDriver(vm, nic.pci_bdf, 'gve')
  RestoreNicKernelState(vm, nic)


def _RunWithAptRetries(
    vm: Any,
    action: Callable[[], Any],
    description: str,
    attempts: int = 5,
) -> Any:
  """Runs an operation with bounded retries for transient apt mirror errors."""
  last_error: Exception | None = None
  for attempt in range(attempts):
    try:
      return action()
    except errors.VirtualMachine.RemoteCommandError as e:
      last_error = e
      if attempt + 1 >= attempts:
        break
      delay = min(10 * (attempt + 1), 60)
      logging.warning(
          'Remote operation failed (attempt %d/%d) while trying to %s;'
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


def BuildPackages(vm: Any) -> None:
  """Builds VPP and bundled DPDK packages on a VM."""
  repo = shlex.quote(FLAGS.vpp_git_repo)
  ref = shlex.quote(FLAGS.vpp_git_ref)
  vm.RobustRemoteCommand(
      f'[ -d vpp ] || git clone {repo} vpp',
      timeout=3600,
  )
  vm.RobustRemoteCommand(
      f'cd vpp && git fetch --tags && git checkout {ref}',
      timeout=3600,
  )
  _RunWithAptRetries(
      vm,
      lambda: vm.RobustRemoteCommand(
          'sudo rm -rf /var/lib/apt/lists/* &&'
          ' sudo apt-get -o Acquire::ForceIPv4=true'
          ' -o Acquire::Retries=3 update &&'
          ' cd vpp && UNATTENDED=y make install-dep',
          timeout=3600,
      ),
      'install VPP apt dependencies',
  )
  _RunWithAptRetries(
      vm,
      lambda: vm.RobustRemoteCommand(
          'cd vpp && make install-ext-deps',
          timeout=7200,
      ),
      'build VPP external dependencies',
  )
  vm.RobustRemoteCommand(
      'cd vpp && make build-release',
      timeout=7200,
  )
  vm.RobustRemoteCommand(
      'cd vpp && make pkg-deb',
      timeout=3600,
  )


def DistributeAndInstall(build_vm: Any, target_vm: Any) -> None:
  """Installs VPP .deb artifacts on both VMs, copying them to the target."""
  build_vm.RobustRemoteCommand(
      'rm -rf /tmp/vpp-debs-out && mkdir -p /tmp/vpp-debs-out &&'
      ' cp vpp/build-root/*.deb /tmp/vpp-debs-out/ &&'
      ' find vpp/build -name "vpp-ext-deps*.deb"'
      ' -exec cp {} /tmp/vpp-debs-out/ \\;',
      timeout=3600,
  )
  _RunWithAptRetries(
      build_vm,
      lambda: build_vm.RobustRemoteCommand(
          'sudo DEBIAN_FRONTEND=noninteractive apt-get install -y'
          ' /tmp/vpp-debs-out/*.deb',
          timeout=3600,
      ),
      'install VPP packages on build VM',
  )
  target_vm.RemoteCommand('rm -rf /tmp/vpp-debs && mkdir -p /tmp/vpp-debs')
  build_vm.MoveFile(target_vm, '/tmp/vpp-debs-out/*.deb', '/tmp/vpp-debs/')
  _RunWithAptRetries(
      target_vm,
      lambda: target_vm.RobustRemoteCommand(
          'sudo rm -rf /var/lib/apt/lists/* &&'
          ' sudo apt-get -o Acquire::ForceIPv4=true'
          ' -o Acquire::Retries=3 update &&'
          ' sudo DEBIAN_FRONTEND=noninteractive'
          ' apt-get install -y /tmp/vpp-debs/*.deb',
          timeout=3600,
      ),
      'install VPP packages on target VM',
  )
