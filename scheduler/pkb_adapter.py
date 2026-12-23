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
"""Thin compatibility layer over PKB's ping and netperf benchmarks.

This module runs only inside a worker process.  It does not contain a copy of
either benchmark: commands, parsers, metrics, and metadata come from the
upstream modules.  Pool-wide preparation is done once per VM using their
existing per-VM preparation helpers; jobs call their public Run() functions on
a synthetic two-VM benchmark spec.

If an upstream refactor changes these helpers, worker tests fail and only this
adapter needs updating.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.machinery
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

log = logging.getLogger(__name__)


class _LazyPackageMap(dict):
  """Loads only the requested PKB linux package module on first access."""

  def __missing__(self, key: str):
    module = importlib.import_module(
        f'perfkitbenchmarker.linux_packages.{key}'
    )
    self[key] = module
    return module


def _stub_package(name: str, path: Path) -> None:
  """Lets one benchmark/package module load without PKB's load-everything init."""
  if name in sys.modules:
    return
  module = types.ModuleType(name)
  spec = importlib.machinery.ModuleSpec(name, loader=None, is_package=True)
  spec.submodule_search_locations = [str(path)]
  module.__spec__ = spec
  module.__path__ = [str(path)]
  module.__package__ = name
  sys.modules[name] = module


def _runtime():
  """Imports PKB modules and parses flags once in this process."""
  from absl import flags
  import perfkitbenchmarker

  root = Path(perfkitbenchmarker.__file__).resolve().parent
  # Importing perfkitbenchmarker.linux_benchmarks normally imports every
  # benchmark in the tree.  A worker only needs two modules; avoid startup cost
  # and failures in unrelated benchmarks by giving Python just those package
  # paths.
  _stub_package('perfkitbenchmarker.linux_benchmarks', root / 'linux_benchmarks')
  _stub_package('perfkitbenchmarker.linux_packages', root / 'linux_packages')
  # linux_virtual_machine.Install() looks up package modules through PACKAGES.
  # Populate it lazily so netperf installation works without importing every
  # package in the tree.
  package_stub = sys.modules['perfkitbenchmarker.linux_packages']
  package_stub.INSTALL_DIR = '/opt/pkb'
  package_stub.PACKAGES = _LazyPackageMap()
  from perfkitbenchmarker import benchmark_spec as _benchmark_spec
  from perfkitbenchmarker import static_virtual_machine
  from perfkitbenchmarker import temp_dir
  from perfkitbenchmarker import vm_util
  # linux_virtual_machine.WaitForBootCompletion reads this flag.  It is
  # normally registered as a side effect of PKB loading every benchmark.
  importlib.import_module(
      'perfkitbenchmarker.linux_benchmarks.cluster_boot_benchmark'
  )
  netperf_benchmark = importlib.import_module(
      'perfkitbenchmarker.linux_benchmarks.netperf_benchmark'
  )
  ping_benchmark = importlib.import_module(
      'perfkitbenchmarker.linux_benchmarks.ping_benchmark'
  )

  if not flags.FLAGS.is_parsed():
    # Parsing only the program name leaves all defaults intact.  Workload flags
    # are assigned below, after every module has registered its flags.
    flags.FLAGS(['scheduler_worker'])
  return SimpleNamespace(
      flags=flags.FLAGS,
      svm=static_virtual_machine,
      temp_dir=temp_dir,
      vm_util=vm_util,
      netperf=netperf_benchmark,
      ping=ping_benchmark,
  )


def _configure_run_directory(rt, request: dict, operation: str) -> None:
  """Creates PKB's per-worker SSH/temp directories.

  PKB puts SSH ControlPaths under
  <temp_dir>/runs/<run_uri>/ssh.  Without an initialized run_uri, ssh exits
  before reaching the VM and PKB's boot wait retries indefinitely.  A unique
  URI per worker also avoids sharing a ControlMaster socket across processes.
  """
  seed = ':'.join([
      str(request.get('run_id', '')),
      operation,
      str(request.get('attempt_id', '')),
      str(request.get('vm', {}).get('id', '')),
  ])
  run_uri = hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]
  rt.flags['run_uri'].value = run_uri
  rt.temp_dir.GetRunDirPath.cache_clear()
  rt.vm_util.GenTempDir()


def _set_flags(rt, values: dict[str, Any]) -> None:
  for name, value in values.items():
    if name not in rt.flags:
      raise ValueError(f'unknown PKB flag {name!r}')
    if name == 'netperf_num_streams':
      # Accept scalar, list, and the same comma-separated syntax as the CLI.
      if isinstance(value, str):
        value = [int(part) for part in value.split(',') if part.strip()]
      elif isinstance(value, int):
        value = [value]
    if name == 'netperf_benchmarks' and isinstance(value, str):
      value = [part.strip() for part in value.split(',') if part.strip()]
    rt.flags[name].value = value


_VM_CLASS_CACHE: dict[type, type] = {}


def _hashable_vm_class(base: type) -> type:
  """Adds value hashing to PKB's static VM type.

  PKB's ping benchmark caches reachability in a dict keyed by VM objects.
  StaticVirtualMachine defines __eq__ but no __hash__, so it cannot be used as
  a key.  Keep this workaround local to the scheduler's synthetic VMs.
  """
  if base in _VM_CLASS_CACHE:
    return _VM_CLASS_CACHE[base]

  def _key(vm):
    return (vm.ssh_port, vm.ip_address, vm.internal_ip)

  class HashableStaticVM(base):

    def __eq__(self, other):
      return isinstance(other, base) and _key(self) == _key(other)

    def __hash__(self):
      return hash(_key(self))

  HashableStaticVM.__name__ = f'Scheduler{base.__name__}'
  HashableStaticVM.__qualname__ = HashableStaticVM.__name__
  _VM_CLASS_CACHE[base] = HashableStaticVM
  return HashableStaticVM


def _make_vm(rt, record: dict):
  if not record.get('private_key_path'):
    raise ValueError(
        f'VM {record.get("name", record.get("id", "?"))} has no SSH private '
        'key path; provision a replacement VM'
    )
  spec = rt.svm.StaticVmSpec(
      f'scheduler.{record["id"]}',
      ip_address=record['public_ip'],
      internal_ip=record['internal_ip'],
      internal_ips=[record['internal_ip']],
      user_name=record['ssh_user'],
      ssh_private_key=record['private_key_path'],
      zone=record['zone'],
      os_type=record['os_type'],
      machine_type=record['machine_type'],
  )
  vm_class = _hashable_vm_class(rt.svm.GetStaticVmClass(record['os_type']))
  vm = vm_class(spec)
  vm.name = record['name']
  vm.image = record.get('image')
  return vm


def _spec(vms: list) -> SimpleNamespace:
  # Both upstream Run() functions use .vms; netperf also in some versions uses
  # only the first two.  Giving each VM its own group keeps the synthetic spec
  # consistent with a normal two-VM PKB benchmark.
  groups = {'sending': [vms[0]], 'receiving': [vms[1]]}
  return SimpleNamespace(vms=list(vms), vm_groups=groups)


def _preparation_flags(workloads: list[dict]) -> dict[str, Any]:
  """Flags that affect per-VM setup rather than one benchmark execution."""
  max_streams = 1
  for workload in workloads:
    if workload['type'] != 'netperf':
      continue
    raw = workload.get('flags', {}).get('netperf_num_streams', [1])
    if isinstance(raw, int):
      values = [raw]
    elif isinstance(raw, str):
      values = [int(p) for p in raw.split(',') if p.strip()]
    else:
      values = [int(p) for p in raw]
    if values:
      max_streams = max(max_streams, max(values))
  return {'netperf_num_streams': [max_streams]}


def prepare(request: dict) -> None:
  rt = _runtime()
  _configure_run_directory(rt, request, 'prepare')
  workloads = request['workloads']
  _set_flags(rt, _preparation_flags(workloads))
  vm = _make_vm(rt, request['vm'])
  # Mirror the initialization a normal PKB benchmark performs before
  # Prepare().  This waits for SSH, creates the install directory, and applies
  # the benchmark VM environment once for this VM's pool lifetime.
  vm.CreateAndBoot()
  vm.PrepareAfterBoot()
  peers = request.get('peers', [])
  if any(w['type'] == 'netperf' for w in workloads):
    # These are the same setup steps used by netperf_benchmark.Prepare(), but
    # separated by role so one VM can serve as both client and server for every
    # peer.  The VPC firewall already permits the pool; this starts netserver
    # and installs the client-side script exactly once.
    rt.netperf.PrepareNetperf(vm)
    rt.netperf.PrepareClientVM(vm)
    peer_internal = [p['internal_ip'] for p in peers if p.get('internal_ip')]
    peer_public = next(
        (p['public_ip'] for p in peers if p.get('public_ip')), vm.ip_address
    )
    rt.netperf.PrepareServerVM(vm, peer_internal, peer_public)
    stdout, _ = vm.RemoteCommand('pgrep -c -x netserver || true')
    found = 0
    for line in stdout.splitlines():
      if line.strip().isdigit():
        found = int(line.strip())
        break
    if found < 1:
      raise RuntimeError('netperf preparation did not leave a netserver running')
  # ping has no installation step.  Its AllowIcmp() call is a no-op on a
  # static VM because the scheduler's VPC firewall already permits ICMP.


def _pkb_samples_to_dicts(samples: list) -> list[dict]:
  result = []
  for sample in samples:
    value = getattr(sample, 'asdict', None)
    if value is not None:
      data = sample.asdict()
    else:
      data = {
          'metric': sample.metric,
          'value': sample.value,
          'unit': sample.unit,
          'metadata': sample.metadata,
          'timestamp': sample.timestamp,
      }
    data['value'] = float(data['value'])
    result.append(data)
  return result


def run(request: dict) -> list[dict]:
  rt = _runtime()
  _configure_run_directory(rt, request, 'run')
  workload = request['workload']
  _set_flags(rt, workload.get('flags', {}))
  vm_a = _make_vm(rt, request['vm_a'])
  vm_b = _make_vm(rt, request['vm_b'])
  # The supplied VMs already exist.  Calling Create() only marks the fresh
  # PKB wrappers as created so RemoteCommand/IsReachable will use them; the
  # static VM implementation performs no provisioning.
  vm_a.Create()
  vm_b.Create()
  if workload['type'] == 'ping':
    samples = rt.ping.Run(_spec([vm_a, vm_b]))
  elif workload['type'] == 'netperf':
    # Upstream netperf.Run() is client->server for the first two VMs.  Run both
    # orderings to provide the same directional pairing as the scheduler.
    samples = rt.netperf.Run(_spec([vm_a, vm_b]))
    samples += rt.netperf.Run(_spec([vm_b, vm_a]))
    stdout, _ = vm_a.RemoteCommand('pgrep -c -x netserver || true')
    if not any(line.strip().isdigit() and int(line.strip()) > 0
               for line in stdout.splitlines()):
      raise RuntimeError('netserver is no longer running after netperf job')
  else:
    raise ValueError(f'unknown workload type {workload["type"]!r}')
  if not samples:
    raise RuntimeError('benchmark returned no samples')
  return _pkb_samples_to_dicts(samples)
