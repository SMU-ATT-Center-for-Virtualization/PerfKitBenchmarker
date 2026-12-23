"""Compatibility tests against the installed PKB ping/netperf modules.

These are skipped when the development environment does not have PKB's Python
dependencies.  They do not contact any VM; upstream Run() functions are
replaced with small fakes that inspect the synthetic benchmark specs.
"""

from __future__ import annotations

import os
import unittest

from scheduler import pkb_adapter


class PkbAdapterTest(unittest.TestCase):

  @classmethod
  def setUpClass(cls):
    try:
      cls.rt = pkb_adapter._runtime()
    except ImportError as exc:
      raise unittest.SkipTest(f'PKB dependencies unavailable: {exc}')

  def vm_record(self, ident, name):
    return {
        'id': ident,
        'name': name,
        'public_ip': '203.0.113.1',
        'internal_ip': '10.10.1.2',
        'ssh_user': 'scheduler',
        'private_key_path': '/does/not/matter',
        'zone': 'us-central1-a',
        'os_type': 'ubuntu2404',
        'machine_type': 'n4-standard-2',
    }

  def test_netperf_package_is_available_for_installation(self):
    from perfkitbenchmarker import linux_packages
    package = linux_packages.PACKAGES['netperf']
    self.assertTrue(callable(package.AptInstall))

  def test_static_vm_is_hashable_for_ping_reachability_cache(self):
    vm = pkb_adapter._make_vm(self.rt, self.vm_record('a', 'vm-a'))
    cache = {vm: True}
    self.assertTrue(cache[vm])

  def test_missing_private_key_fails_fast(self):
    record = self.vm_record('a', 'vm-a')
    record.pop('private_key_path')
    with self.assertRaisesRegex(ValueError, 'no SSH private key path'):
      pkb_adapter._make_vm(self.rt, record)

  def test_run_uses_upstream_functions_with_two_vm_specs(self):
    from perfkitbenchmarker import sample

    seen = []
    orig_ping = self.rt.ping.Run
    orig_netperf = self.rt.netperf.Run
    orig_make_vm = pkb_adapter._make_vm

    class FakeVM:
      def __init__(self, name):
        self.name = name

      def Create(self):
        pass

      def RemoteCommand(self, _):
        return '1\n', ''

    def fake_ping(spec):
      seen.append(('ping', [vm.name for vm in spec.vms]))
      return [sample.Sample('Average Latency', 1.0, 'ms', {})]

    def fake_netperf(spec):
      seen.append(('netperf', [vm.name for vm in spec.vms]))
      return [sample.Sample('TCP_RR_Transaction_Rate', 2.0, 'Trans/s', {})]

    self.rt.ping.Run = fake_ping
    self.rt.netperf.Run = fake_netperf
    pkb_adapter._make_vm = lambda _rt, record: FakeVM(record['name'])
    try:
      ping = pkb_adapter.run({
          'workload': {'name': 'ping', 'type': 'ping',
                       'flags': {'ip_addresses': 'INTERNAL'}},
          'vm_a': self.vm_record('a', 'vm-a'),
          'vm_b': self.vm_record('b', 'vm-b'),
      })
      self.assertEqual(len(ping), 1)
      netperf = pkb_adapter.run({
          'workload': {
              'name': 'rr', 'type': 'netperf',
              'flags': {
                  'ip_addresses': 'INTERNAL',
                  'netperf_benchmarks': ['TCP_RR'],
                  'netperf_test_length': 7,
                  'netperf_num_streams': [1],
              },
          },
          'vm_a': self.vm_record('a', 'vm-a'),
          'vm_b': self.vm_record('b', 'vm-b'),
      })
      self.assertEqual(len(netperf), 2)
      self.assertEqual(seen, [
          ('ping', ['vm-a', 'vm-b']),
          ('netperf', ['vm-a', 'vm-b']),
          ('netperf', ['vm-b', 'vm-a']),
      ])
      self.assertEqual(self.rt.flags.netperf_test_length, 7)
    finally:
      self.rt.ping.Run = orig_ping
      self.rt.netperf.Run = orig_netperf
      pkb_adapter._make_vm = orig_make_vm

  def test_prepare_initializes_once_and_sizes_netserver_for_max_streams(self):
    calls = []
    orig_make_vm = pkb_adapter._make_vm
    orig_install = self.rt.netperf.PrepareNetperf
    orig_client = self.rt.netperf.PrepareClientVM
    orig_server = self.rt.netperf.PrepareServerVM

    class FakeVM:
      ip_address = '203.0.113.1'

      def __init__(self):
        self.initialized = []
        self.created = 0

      def CreateAndBoot(self):
        self.created += 1

      def PrepareAfterBoot(self):
        self.initialized.append('environment')

      def RemoteCommand(self, command):
        calls.append(command)
        return '2\n', ''

    fake = FakeVM()
    pkb_adapter._make_vm = lambda _rt, record: fake
    self.rt.netperf.PrepareNetperf = lambda vm: calls.append('install')
    self.rt.netperf.PrepareClientVM = lambda vm: calls.append('client')
    self.rt.netperf.PrepareServerVM = (
        lambda vm, peer_ips, peer_public: calls.append(('server', peer_ips))
    )
    try:
      pkb_adapter.prepare({
          'vm': self.vm_record('a', 'vm-a'),
          'peers': [self.vm_record('b', 'vm-b')],
          'workloads': [
              {'type': 'netperf', 'flags': {'netperf_num_streams': [1]}},
              {'type': 'netperf', 'flags': {'netperf_num_streams': [2, 4]}},
              {'type': 'ping', 'flags': {}},
          ],
      })
      self.assertEqual(fake.created, 1)
      self.assertEqual(fake.initialized, ['environment'])
      # Boot waiting needs a real PKB run directory (for SSH ControlPath) and
      # flags normally registered by core PKB modules.
      self.assertTrue(self.rt.flags.run_uri)
      self.assertTrue(
          os.path.isdir(self.rt.temp_dir.GetSshConnectionsDir())
      )
      self.assertIn('cluster_boot_test_port_listening', self.rt.flags)
      self.assertIn('startup_script', self.rt.flags)
      self.assertIn('install', calls)
      self.assertIn('client', calls)
      self.assertIn(('server', ['10.10.1.2']), calls)
      self.assertEqual(list(self.rt.flags.netperf_num_streams), [4])
    finally:
      pkb_adapter._make_vm = orig_make_vm
      self.rt.netperf.PrepareNetperf = orig_install
      self.rt.netperf.PrepareClientVM = orig_client
      self.rt.netperf.PrepareServerVM = orig_server


if __name__ == '__main__':
  unittest.main()
