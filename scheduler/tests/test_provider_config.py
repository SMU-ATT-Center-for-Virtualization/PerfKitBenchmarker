"""Tests for configuration validation and GCP command construction."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scheduler import config as config_lib
from scheduler import provisioner


class ConfigTest(unittest.TestCase):

  def test_example_config_is_valid(self):
    path = Path(__file__).resolve().parent.parent / 'example.yaml'
    config = config_lib.load_config(path)
    self.assertEqual(config.provider, 'gcp')
    self.assertGreaterEqual(len(config.regions), 2)
    self.assertEqual(config.gcp.os_type, 'ubuntu2404')
    self.assertIsNotNone(config.bigquery)

  def test_netperf_smoke_config_is_valid(self):
    path = Path(__file__).resolve().parent.parent / 'netperf_tcp_rr_smoke.yaml'
    config = config_lib.load_config(path)
    self.assertEqual(len(config.regions), 5)
    self.assertTrue(all(region.vm_count == 2 for region in config.regions))
    self.assertEqual(config.workloads[0].type, 'netperf')
    self.assertEqual(config.workloads[0].flags['netperf_benchmarks'], ['TCP_RR'])
    self.assertIsNone(config.bigquery)

  def test_zone_must_belong_to_region(self):
    with self.assertRaises(config_lib.ConfigError):
      config_lib.config_from_dict({
          'gcp': {
              'project': 'p', 'machine_type': 'm', 'image_family': 'f',
              'image_project': 'i', 'os_type': 'ubuntu2404',
          },
          'regions': [
              {'region': 'us-central1', 'zones': ['europe-west1-b'],
               'vm_count': 1},
              {'region': 'europe-west1', 'zones': ['europe-west1-b'],
               'vm_count': 1},
          ],
          'workloads': [{'name': 'p', 'type': 'ping'}],
      })


class FakeRunner:

  def __init__(self):
    self.calls = []

  def run(self, args, timeout=None):
    self.calls.append(list(args))
    joined = ' '.join(args)
    if 'describe' in args:
      return provisioner.CommandResult(
          1, '', 'ERROR: not found'
      )
    if 'instances create' in joined:
      # gcloud returns a one-element array for instances create.
      return provisioner.CommandResult(
          0,
          json.dumps([{
              'name': 'vm-1',
              'zone': 'projects/p/zones/us-central1-a',
              'networkInterfaces': [{
                  'networkIP': '10.10.1.2',
                  'accessConfigs': [{'natIP': '203.0.113.10'}],
              }],
          }]),
          '',
      )
    return provisioner.CommandResult(0, '', '')


class GcloudProvisionerTest(unittest.TestCase):

  def setUp(self):
    tempdir = tempfile.TemporaryDirectory()
    self.addCleanup(tempdir.cleanup)
    self.run_dir = tempdir.name
    ssh_dir = Path(self.run_dir) / 'ssh'
    ssh_dir.mkdir(parents=True)
    (ssh_dir / 'id_ed25519').write_text('private', encoding='utf-8')
    (ssh_dir / 'id_ed25519.pub').write_text(
        'ssh-ed25519 AAAA test', encoding='utf-8'
    )
    raw = json.loads(config_lib.load_config(
        Path(__file__).resolve().parent.parent / 'example.yaml'
    ).canonical_json())
    raw['gcp']['ssh_source_ranges'] = ['198.51.100.0/24']
    raw['regions'] = raw['regions'][:2]
    raw['gcp'].pop('subnet_cidrs', None)
    self.config = config_lib.config_from_dict(raw)

  def test_setup_creates_pool_network_and_firewalls(self):
    runner = FakeRunner()
    prov = provisioner.GcloudProvisioner(self.config, runner=runner)
    prov.setup('run-abc', self.run_dir)
    text = '\n'.join(' '.join(call) for call in runner.calls)
    self.assertIn('networks create', text)
    self.assertIn('subnets create', text)
    self.assertIn('--subnet-mode=custom', text)
    self.assertIn('--allow=tcp,udp,icmp', text)
    self.assertIn('--allow=tcp:22', text)
    # gcloud treats --action and --allow as mutually exclusive.
    self.assertNotIn('--action', text)
    self.assertEqual(text.count('--source-ranges'), 2)
    self.assertIn('198.51.100.0/24', text)

  def test_create_vm_uses_pool_network_and_returns_addresses(self):
    runner = FakeRunner()
    prov = provisioner.GcloudProvisioner(self.config, runner=runner)
    prov.setup('run-abc', self.run_dir)
    prov._wait_for_ssh = lambda ip: None
    vm = {
        'id': 'id1', 'region': 'us-central1', 'zone': 'us-central1-a',
        'name': 'sched-vm-1',
    }
    fields = prov.create_vm(vm, 1, 'us-central1-a')
    self.assertEqual(fields['public_ip'], '203.0.113.10')
    self.assertEqual(fields['internal_ip'], '10.10.1.2')
    self.assertEqual(
        fields['private_key_path'], str(Path(self.run_dir) / 'ssh/id_ed25519')
    )
    create_call = next(
        call for call in runner.calls
        if 'instances' in call and 'create' in call
    )
    joined = ' '.join(create_call)
    self.assertIn('--network sched-run-abc', joined)
    self.assertIn('--subnet sched-us-central1-', joined)
    self.assertIn('ssh-keys=scheduler:', joined)
    self.assertIn('sched-run=', joined)

  def test_destroy_environment_removes_firewalls_subnets_then_network(self):
    runner = FakeRunner()
    prov = provisioner.GcloudProvisioner(self.config, runner=runner)
    prov.destroy_environment('run-abc')
    deletes = [
        call for call in runner.calls if 'delete' in call
    ]
    self.assertTrue(deletes)
    self.assertIn('firewall-rules', deletes[0])
    self.assertIn('networks', deletes[-1])
    self.assertNotIn('firewall-rules', deletes[-1])

  def test_delete_retries_transient_http_error(self):
    class FlakyDeleteRunner:

      def __init__(self):
        self.calls = 0

      def run(self, args, timeout=None):
        self.calls += 1
        if self.calls == 1:
          return provisioner.CommandResult(
              1, '', 'ERROR: Could not fetch resource: Error 502 (Server Error)'
          )
        return provisioner.CommandResult(0, '', '')

    runner = FlakyDeleteRunner()
    prov = provisioner.GcloudProvisioner(
        self.config, runner=runner, delete_retry_delay=0
    )
    prov.delete_vm({
        'id': 'id1', 'name': 'vm-1', 'zone': 'us-central1-a',
        'state': 'failed',
    })
    self.assertEqual(runner.calls, 2)


if __name__ == '__main__':
  unittest.main()
