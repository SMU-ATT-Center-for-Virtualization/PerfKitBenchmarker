"""Tests for the scheduler core using fake cloud and benchmark operations."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from scheduler import config as config_lib
from scheduler import controller
from scheduler import planner
from scheduler import provisioner as provisioner_lib
from scheduler.executor import WorkerResult
from scheduler import store as store_lib


def make_config(
    regions=('us-central1', 'europe-west1'),
    vm_count=1,
    repetitions=1,
    max_parallel=2,
    per_region=1,
    max_attempts=1,
    rules=None,
):
  raw_regions = []
  for index, region in enumerate(regions):
    raw_regions.append({
        'region': region,
        'zones': [f'{region}-a', f'{region}-b'],
        'vm_count': vm_count,
    })
  return config_lib.config_from_dict({
      'provider': 'gcp',
      'gcp': {
          'project': 'test-project',
          'machine_type': 'n4-standard-2',
          'image_family': 'ubuntu-2404-lts-amd64',
          'image_project': 'ubuntu-os-cloud',
          'os_type': 'ubuntu2404',
          'ssh_user': 'scheduler',
      },
      'regions': raw_regions,
      'workloads': [{
          'name': 'ping',
          'type': 'ping',
          'repetitions': repetitions,
          'flags': {'ip_addresses': 'INTERNAL'},
      }],
      'scheduler': {
          'max_parallel_jobs': max_parallel,
          'max_jobs_per_region': per_region,
          'max_attempts': max_attempts,
          'provision_retry_seconds': 0,
          'concurrency_rules': rules or [],
      },
  })


class FakeProvisioner:
  def __init__(self):
    self.fail_regions = set()
    self.created = []
    self.deleted = []
    self.environment_destroyed = False
    self.lock = threading.Lock()
    self.counter = 0

  def setup(self, run_id, run_dir):
    pass

  def create_vm(self, vm, attempt, zone):
    name = vm['name']
    if vm['region'] in self.fail_regions:
      if attempt == 0:
        raise AssertionError('attempts are one-based')
      raise provisioner_lib.ProvisionError('stockout', retryable=True)
    with self.lock:
      self.counter += 1
      number = self.counter
      self.created.append(name)
    return {
        'public_ip': f'203.0.113.{number}',
        'internal_ip': f'10.10.{number}.2',
        'private_key_path': '/tmp/fake-scheduler-key',
        'provider_data': {'zone': zone, 'name': name},
    }

  def delete_vm(self, vm):
    with self.lock:
      self.deleted.append((vm['name'], vm['state']))

  def destroy_environment(self, run_id):
    self.environment_destroyed = True


class FakeWorker:
  def __init__(self, run_hook=None, delay=0.0):
    self.prepared = []
    self.requests = []
    self.run_hook = run_hook
    self.delay = delay
    self.lock = threading.Lock()
    self.active = set()
    self.active_jobs = 0
    self.max_active = 0
    self.overlaps = []

  def prepare(self, request, timeout):
    self.prepared.append(request['vm']['id'])
    return WorkerResult(True, vms_clean=True)

  def run(self, request, timeout):
    self.requests.append(request)
    vms = {request['vm_a']['id'], request['vm_b']['id']}
    with self.lock:
      if self.active & vms:
        self.overlaps.append(vms)
      self.active |= vms
      self.active_jobs += 1
      self.max_active = max(self.max_active, self.active_jobs)
    try:
      if self.delay:
        time.sleep(self.delay)
      result = None
      if self.run_hook is not None:
        result = self.run_hook(request)
      if result is None:
        path = request['result_path']
        with open(path, 'w', encoding='utf-8') as handle:
          json.dump({
              'schema_version': 1,
              'run_id': request['run_id'],
              'job_id': request['job_id'],
              'attempt_id': request['attempt_id'],
              'samples': [
                  {
                      'metric': 'Latency',
                      'value': 1.0,
                      'unit': 'ms',
                      'timestamp': 1.0,
                      'metadata': {'ip_type': 'INTERNAL'},
                  }
              ],
          }, handle)
        result = WorkerResult(True, vms_clean=True)
      return result
    finally:
      with self.lock:
        self.active -= vms
        self.active_jobs -= 1


class SchedulerCoreTest(unittest.TestCase):

  def write_config(self, path, config):
    snapshot = path / 'snapshot.yaml'
    # JSON is valid YAML and avoids depending on PyYAML's dump formatting here.
    snapshot.write_text(json.dumps(config.to_dict()), encoding='utf-8')
    return str(snapshot)

  def new_scheduler_with_config(self, config, provisioner=None, worker=None):
    tempdir = tempfile.TemporaryDirectory()
    self.addCleanup(tempdir.cleanup)
    root = Path(tempdir.name)
    provisioner = provisioner or FakeProvisioner()
    worker = worker or FakeWorker()
    config_path = self.write_config(root, config)
    sched = controller.Scheduler.open(
        str(root / 'run'),
        config_path=config_path,
        run_id='run-1',
        provisioner=provisioner,
        worker=worker,
        sleep=lambda _: None,
    )
    self.addCleanup(sched.store.close)
    return sched, provisioner, worker

  def test_plan_bidirectional_pairs_independent_of_capacity(self):
    config = make_config(regions=('a-region', 'b-region', 'c-region'), vm_count=1)
    jobs = planner.build_jobs(config)
    pairs = {tuple(sorted((job.region_a, job.region_b))) for job in jobs}
    self.assertEqual(
        pairs,
        {
            ('a-region', 'b-region'),
            ('a-region', 'c-region'),
            ('b-region', 'c-region'),
        },
    )
    # IDs are stable for identical configuration.
    self.assertEqual(
        [job.id for job in jobs],
        [job.id for job in planner.build_jobs(config)],
    )

  def test_partial_capacity_does_not_block_other_pairs(self):
    config = make_config(
        regions=('a-region', 'b-region', 'c-region'), vm_count=1
    )
    prov = FakeProvisioner()
    prov.fail_regions.add('c-region')
    worker = FakeWorker()
    sched, _, _ = self.new_scheduler_with_config(config, prov, worker)
    sched.recover()
    provisioned = sched.provision()
    self.assertEqual(provisioned['succeeded'], 2)
    for vm in sched.store.list_vms(states=('ready',)):
      self.assertEqual(vm['private_key_path'], '/tmp/fake-scheduler-key')
    prepared = sched.prepare()
    self.assertEqual(prepared['succeeded'], 2)
    summary = sched.run()
    self.assertEqual(summary.succeeded, 1)
    self.assertEqual(summary.still_pending, 2)
    manifest = sched.collect()
    self.assertEqual(manifest['committed_jobs'], 1)
    self.assertEqual(manifest['regions_without_capacity'], ['c-region'])
    self.assertEqual(len(manifest['incomplete_jobs']), 2)

    # Capacity appears later.  Only the missing region is provisioned and the
    # remaining jobs use the already prepared VMs and the new one.
    prov.fail_regions.clear()
    sched.recover()
    provisioned = sched.provision()
    self.assertEqual(provisioned['succeeded'], 1)
    prepared = sched.prepare()
    self.assertEqual(prepared['attempted'], 1)
    summary = sched.run()
    self.assertEqual(summary.succeeded, 2)
    self.assertEqual(summary.still_pending, 0)
    manifest = sched.collect()
    self.assertEqual(manifest['committed_jobs'], 3)
    self.assertEqual(manifest['record_count'], 3)
    self.assertEqual(len(worker.prepared), 3)

  def test_vm_exclusivity_under_concurrency(self):
    config = make_config(
        regions=('a-region', 'b-region'),
        vm_count=2,
        repetitions=4,
        max_parallel=4,
        per_region=2,
    )
    worker = FakeWorker(delay=0.05)
    sched, _, _ = self.new_scheduler_with_config(config, worker=worker)
    sched.recover()
    sched.provision()
    sched.prepare()
    summary = sched.run()
    self.assertEqual(summary.succeeded, 4)
    self.assertFalse(worker.overlaps)
    self.assertEqual(len(worker.requests), 4)
    # Two VMs per region and four jobs allow at least some parallelism without
    # ever sharing either endpoint.
    self.assertGreaterEqual(worker.max_active, 2)

  def test_failed_vms_are_quarantined_and_job_retried_on_replacements(self):
    config = make_config(max_attempts=2)
    attempts = {'count': 0}

    def hook(request):
      attempts['count'] += 1
      if attempts['count'] == 1:
        return WorkerResult(False, error='netperf failed', vms_clean=False)
      path = request['result_path']
      with open(path, 'w', encoding='utf-8') as handle:
        json.dump({
            'schema_version': 1,
            'run_id': request['run_id'],
            'job_id': request['job_id'],
            'attempt_id': request['attempt_id'],
            'samples': [{
                'metric': 'm', 'value': 2, 'unit': 'u',
                'timestamp': 2, 'metadata': {},
            }],
        }, handle)
      return WorkerResult(True, vms_clean=True)

    worker = FakeWorker(hook)
    prov = FakeProvisioner()
    sched, _, _ = self.new_scheduler_with_config(config, prov, worker)
    sched.recover()
    sched.provision()
    sched.prepare()
    first = sched.run()
    self.assertEqual(first.failed_attempts, 1)
    self.assertEqual(first.still_pending, 1)
    self.assertEqual(sched.store.vm_state_counts().get('quarantined'), 2)
    self.assertNotIn('ready', sched.store.vm_state_counts())

    # Top up and retry.  The failed VMs must be deleted before replacement;
    # the successful attempt is the only one selected for publication.
    sched.recover()
    prov_result = sched.provision()
    self.assertEqual(prov_result['succeeded'], 2)
    self.assertTrue(all(state == 'quarantined' for _, state in prov.deleted))
    sched.prepare()
    second = sched.run()
    self.assertEqual(second.succeeded, 1)
    manifest = sched.collect()
    self.assertEqual(manifest['committed_jobs'], 1)
    self.assertEqual(manifest['record_count'], 1)
    attempts_for_job = sched.store.all_attempts()
    self.assertEqual(len(attempts_for_job), 2)
    self.assertEqual(
        [a['state'] for a in attempts_for_job], ['failed', 'succeeded']
    )

  def test_recovery_quarantines_inflight_vms(self):
    config = make_config(max_attempts=2)
    sched, _, _ = self.new_scheduler_with_config(config)
    sched.recover()
    sched.provision()
    sched.prepare()
    claim = sched.store.claim_job(
        config.scheduler, controller.workload_fingerprint(config)
    )
    self.assertIsNotNone(claim)
    recovered = sched.recover()
    self.assertEqual(recovered['lost_attempts'], 1)
    self.assertEqual(sched.store.vm_state_counts().get('quarantined'), 2)
    self.assertEqual(sched.store.all_attempts()[0]['state'], 'lost')
    self.assertEqual(sched.store.job_state_counts()['pending'], 1)

  def test_a_job_cannot_be_claimed_twice_concurrently(self):
    config = make_config(
        regions=('a-region', 'b-region'),
        vm_count=2,
        repetitions=1,
        max_parallel=2,
        per_region=2,
    )
    sched, _, _ = self.new_scheduler_with_config(config)
    sched.recover()
    sched.provision()
    sched.prepare()
    first = sched.store.claim_job(
        config.scheduler, controller.workload_fingerprint(config)
    )
    second = sched.store.claim_job(
        config.scheduler, controller.workload_fingerprint(config)
    )
    self.assertIsNotNone(first)
    self.assertIsNone(second)

  def test_concurrency_rule_limits_matching_pairs(self):
    config = make_config(
        regions=('a-region', 'b-region'),
        vm_count=2,
        repetitions=2,
        max_parallel=2,
        per_region=2,
        rules=[{
            'name': 'only-one-at-a-time',
            'regions_a': ['a-region'],
            'regions_b': ['b-region'],
            'max_concurrent': 1,
        }],
    )
    sched, _, _ = self.new_scheduler_with_config(config)
    sched.recover()
    sched.provision()
    sched.prepare()
    first = sched.store.claim_job(
        config.scheduler, controller.workload_fingerprint(config)
    )
    second = sched.store.claim_job(
        config.scheduler, controller.workload_fingerprint(config)
    )
    self.assertIsNotNone(first)
    self.assertIsNone(second)

  def test_collect_excludes_failed_attempts_and_destroy_is_idempotent(self):
    config = make_config(max_attempts=1)
    worker = FakeWorker(
        lambda request: WorkerResult(False, error='boom', vms_clean=False)
    )
    sched, prov, _ = self.new_scheduler_with_config(config, worker=worker)
    sched.recover()
    sched.provision()
    sched.prepare()
    sched.run()
    manifest = sched.collect()
    self.assertEqual(manifest['record_count'], 0)
    self.assertEqual(manifest['committed_jobs'], 0)
    self.assertEqual(sched.store.job_state_counts(), {'failed': 1})
    retried = sched.retry_failed()
    self.assertEqual(retried['reopened_jobs'], 1)
    self.assertEqual(retried['jobs'], {'pending': 1})
    result = sched.destroy()
    self.assertEqual(result['vm_failures'], [])
    self.assertIsNone(result['environment_error'])
    self.assertTrue(prov.environment_destroyed)
    # A second destroy has no VMs to delete but can idempotently remove the
    # environment again.
    sched.destroy()
    self.assertEqual(sched.store.vm_state_counts().get('deleted'), 2)

  def test_publish_performs_one_load_of_combined_file(self):
    def config_with_bq():
      raw = json.loads(make_config().canonical_json())
      raw['bigquery'] = {
          'project': 'billing-project',
          'dataset': 'benchmarks',
          'table_prefix': 'scheduled',
          'location': 'US',
      }
      return config_lib.config_from_dict(raw)

    config = config_with_bq()
    sched, _, _ = self.new_scheduler_with_config(config)
    sched.recover()
    sched.provision()
    sched.prepare()
    sched.run()
    calls = []

    class Runner:
      @staticmethod
      def __call__(command, **kwargs):
        calls.append((command, kwargs))
        return type('Result', (), {'returncode': 0, 'stderr': ''})()

    result = sched.publish(runner=Runner())
    self.assertEqual(len(calls), 1)
    command = calls[0][0]
    self.assertIn('load', command)
    self.assertIn('--replace', command)
    self.assertTrue(command[-2].endswith('combined.jsonl'))
    self.assertEqual(result['manifest']['record_count'], 1)


if __name__ == '__main__':
  unittest.main()
