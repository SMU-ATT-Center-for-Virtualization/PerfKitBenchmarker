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
"""Lifecycle operations for a scheduler run."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from scheduler import collector
from scheduler import config as config_lib
from scheduler import planner
from scheduler import provisioner as provisioner_lib
from scheduler import store as store_lib
from scheduler.executor import SubprocessWorker, WorkerExecutor, WorkerResult

log = logging.getLogger(__name__)


def workload_fingerprint(config: config_lib.Config) -> str:
  value = {
      'schema': 1,
      'workloads': [w.to_dict() for w in config.workloads],
  }
  return hashlib.sha256(
      config_lib.canonical_json(value).encode('utf-8')
  ).hexdigest()


def _atomic_write(path: Path, text: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_name(path.name + '.tmp')
  with tmp.open('w', encoding='utf-8') as handle:
    handle.write(text)
    handle.flush()
    os.fsync(handle.fileno())
  os.replace(tmp, path)


@dataclass
class RunSummary:
  launched: int
  succeeded: int
  failed_attempts: int
  still_pending: int
  timed_out_launching: bool = False


class Scheduler:
  """Owns one run directory.  Only one controller process may use it at once."""

  def __init__(
      self,
      run_dir: str,
      run_id: str,
      config: config_lib.Config,
      store: store_lib.Store,
      provisioner: provisioner_lib.Provisioner | None = None,
      worker: WorkerExecutor | None = None,
      sleep: Callable[[float], None] = time.sleep,
  ):
    self.run_dir = str(Path(run_dir).resolve())
    self.run_id = run_id
    self.config = config
    self.store = store
    self.provisioner = provisioner or provisioner_lib.GcloudProvisioner(config)
    self.worker = worker or SubprocessWorker(self.run_dir)
    self.sleep = sleep

  @classmethod
  def open(
      cls,
      run_dir: str,
      config_path: str | None = None,
      run_id: str | None = None,
      provisioner: provisioner_lib.Provisioner | None = None,
      worker: WorkerExecutor | None = None,
      sleep: Callable[[float], None] = time.sleep,
  ) -> 'Scheduler':
    root = Path(run_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    snapshot_path = root / 'config.json'
    supplied = config_lib.load_config(config_path) if config_path else None
    if snapshot_path.exists():
      with snapshot_path.open(encoding='utf-8') as handle:
        config = config_lib.config_from_dict(json.load(handle))
      if supplied is not None and supplied.sha256() != config.sha256():
        raise config_lib.ConfigError(
            'configuration differs from the immutable snapshot for this run'
        )
      store = store_lib.Store(str(root / 'state.sqlite3'))
      store.ensure_job_budgets(config.scheduler.max_attempts)
      existing_id = store.get_meta('run_id')
      if not existing_id:
        raise store_lib.StateError('config snapshot exists but state is uninitialized')
      if run_id is not None and run_id != existing_id:
        raise store_lib.StateError(
            f'run directory belongs to {existing_id}, not {run_id}'
        )
      if store.get_meta('config_sha256') != config.sha256():
        raise store_lib.StateError('config snapshot and state database disagree')
      return cls(
          str(root), existing_id, config, store, provisioner, worker, sleep
      )
    if supplied is None:
      raise config_lib.ConfigError(
          '--config is required when initializing a new run directory'
      )
    config = supplied
    run_id = run_id or (
        'r' + time.strftime('%Y%m%d%H%M%S', time.gmtime()) + uuid.uuid4().hex[:4]
    )
    _atomic_write(snapshot_path, config.canonical_json() + '\n')
    store = store_lib.Store(str(root / 'state.sqlite3'))
    jobs = [job.to_row() for job in planner.build_jobs(config)]
    store.initialize(run_id, config, jobs)
    return cls(str(root), run_id, config, store, provisioner, worker, sleep)

  # Recovery --------------------------------------------------------------------

  def recover(self) -> dict:
    result = self.store.recover()
    if result['lost_attempts'] or result['released_leases']:
      log.warning(
          'Recovered in-flight work: %s attempts lost, %s leases released. '
          'Affected VMs were quarantined.',
          result['lost_attempts'],
          result['released_leases'],
      )
    return result

  # Provisioning ----------------------------------------------------------------

  def _delete_dead_vms(self, states: tuple[str, ...]) -> list[str]:
    vms = self.store.list_vms(states=states)
    failures: list[str] = []

    def delete_one(vm: dict) -> None:
      try:
        self.provisioner.delete_vm(vm)
      except Exception as exc:  # pylint: disable=broad-except
        failures.append(f'{vm["name"]}: {exc}')
        self.store.transition_vm(
            vm['id'], (vm['state'],), vm['state'], last_error=str(exc)[:2000]
        )
        return
      self.store.mark_deleted(vm['id'])

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, self.config.scheduler.provision_parallelism)
    ) as pool:
      list(pool.map(delete_one, vms))
    return failures

  def _provision_one(self, vm: dict) -> bool:
    if not self.store.transition_vm(vm['id'], ('planned',), 'provisioning'):
      return False
    region = self.config.region(vm['region'])
    settings = self.config.scheduler
    last_error = 'provisioning failed'
    zone = region.zones[(vm['slot'] - 1) % len(region.zones)]
    zone_index = (vm['slot'] - 1) % len(region.zones)
    for attempt in range(1, settings.provision_attempts + 1):
      self.store.transition_vm(
          vm['id'], ('provisioning',), 'provisioning', zone=zone
      )
      started = time.time()
      try:
        fields = self.provisioner.create_vm(vm, attempt, zone)
      except provisioner_lib.ProvisionError as exc:
        last_error = f'{zone}: {exc}'
        self.store.record_provision_attempt(
            vm['id'], attempt, zone, started, time.time(), False, last_error
        )
        if not exc.retryable or attempt == settings.provision_attempts:
          break
        if not exc.ambiguous:
          zone_index = (zone_index + 1) % len(region.zones)
          zone = region.zones[zone_index]
        log.warning('Provisioning %s in %s failed: %s; retrying', vm['name'], zone, exc)
        self.sleep(settings.provision_retry_seconds * (2 ** (attempt - 1)))
      except Exception as exc:  # pylint: disable=broad-except
        last_error = f'{zone}: {type(exc).__name__}: {exc}'
        self.store.record_provision_attempt(
            vm['id'], attempt, zone, started, time.time(), False, last_error
        )
        break
      else:
        self.store.record_provision_attempt(
            vm['id'], attempt, zone, started, time.time(), True, None
        )
        ok = self.store.transition_vm(
            vm['id'],
            ('provisioning',),
            'ready',
            zone=zone,
            public_ip=fields['public_ip'],
            internal_ip=fields['internal_ip'],
            private_key_path=fields.get('private_key_path'),
            provider_data=fields.get('provider_data', {}),
            image=self.config.gcp.image_family,
            last_error=None,
        )
        if not ok:
          raise store_lib.StateError(f'VM {vm["id"]} disappeared after creation')
        return True
    self.store.transition_vm(
        vm['id'], ('provisioning',), 'failed', last_error=last_error[:2000]
    )
    log.error('Giving up provisioning %s: %s', vm['name'], last_error)
    return False

  def provision(self) -> dict:
    """Creates the pool network and independently provisions every free slot."""
    self.recover()
    # Setup is a shared dependency (network and SSH key).  Capacity faults are
    # deliberately confined to the individual create_vm operations below.
    self.provisioner.setup(self.run_id, self.run_dir)
    cleanup_failures = self._delete_dead_vms(('quarantined', 'failed'))
    created_rows = self.store.ensure_vm_slots(self.run_id, self.config)
    planned = self.store.list_vms(states=('planned',))
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, self.config.scheduler.provision_parallelism)
    ) as pool:
      outcomes = list(pool.map(self._provision_one, planned))
    ready = len(self.store.list_vms(states=('ready',)))
    return {
        'requested_slots_created': len(created_rows),
        'attempted': len(planned),
        'succeeded': sum(1 for outcome in outcomes if outcome),
        'ready_total': ready,
        'cleanup_failures': cleanup_failures,
        'vm_states': self.store.vm_state_counts(),
    }

  # Preparation -----------------------------------------------------------------

  def _prepare_one(self, vm: dict, peers: list[dict]) -> bool:
    if not self.store.mark_preparing(vm['id']):
      return False
    request = {
        'run_id': self.run_id,
        'vm': vm,
        'peers': [
            peer for peer in peers
            if peer['id'] != vm['id'] and peer.get('internal_ip')
        ],
        'workloads': [
            {
                'name': w.name,
                'type': w.type,
                'flags': w.flags,
            }
            for w in self.config.workloads
        ],
    }
    result = self.worker.prepare(
        request, timeout=self.config.scheduler.prepare_timeout_seconds
    )
    if result.success:
      self.store.finish_preparation(vm['id'], workload_fingerprint(self.config))
      return True
    error = result.error or 'preparation failed'
    self.store.finish_preparation(vm['id'], '', error)
    log.error('Preparation failed on %s: %s', vm['name'], error)
    return False

  def prepare(self) -> dict:
    """Prepares every usable VM once, independently of all other VMs."""
    self.recover()
    fingerprint = workload_fingerprint(self.config)
    candidates = [
        vm for vm in self.store.list_vms(states=('ready',))
        if vm['prepared_fingerprint'] != fingerprint
    ]
    peers = self.store.list_vms(states=('ready', 'preparing', 'leased'))
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, self.config.scheduler.prepare_parallelism)
    ) as pool:
      outcomes = list(pool.map(lambda vm: self._prepare_one(vm, peers), candidates))
    return {
        'attempted': len(candidates),
        'succeeded': sum(1 for outcome in outcomes if outcome),
        'ready_prepared': sum(
            1 for vm in self.store.list_vms(states=('ready',))
            if vm['prepared_fingerprint'] == fingerprint
        ),
        'vm_states': self.store.vm_state_counts(),
    }

  # Job execution ---------------------------------------------------------------

  def retry_failed(self) -> dict:
    """Reopens terminal jobs so they can run after a scheduler/code fix."""
    self.recover()
    count = self.store.retry_failed_jobs(self.config.scheduler.max_attempts)
    return {
        'reopened_jobs': count,
        'jobs': self.store.job_state_counts(),
    }

  def _execute_claim(self, claim: dict) -> WorkerResult:
    job = claim['job']
    attempt_id = claim['attempt_id']
    result_dir = Path(self.run_dir) / 'results' / 'attempts'
    result_dir.mkdir(parents=True, exist_ok=True)
    result_path = result_dir / f'attempt-{attempt_id}.json'
    workload = {
        'name': job['workload_name'],
        'type': job['workload_type'],
        'flags': json.loads(job['workload_flags_json']),
    }
    request = {
        'run_id': self.run_id,
        'job_id': job['id'],
        'attempt_id': attempt_id,
        'workload': workload,
        'vm_a': claim['vm_a'],
        'vm_b': claim['vm_b'],
        'result_path': str(result_path),
    }
    timeout = job.get('timeout_seconds') or self.config.scheduler.job_timeout_seconds
    return self.worker.run(request, timeout=timeout)

  def _record_result(self, claim: dict, result: WorkerResult) -> bool:
    attempt_id = claim['attempt_id']
    if result.success:
      path = str(
          Path(self.run_dir) / 'results' / 'attempts' / f'attempt-{attempt_id}.json'
      )
      try:
        info = collector.validate_result_file(path, attempt_id=attempt_id)
        digest = collector.sha256_file(path)
      except Exception as exc:  # pylint: disable=broad-except
        result = WorkerResult(
            success=False, error=f'committed result validation failed: {exc}', vms_clean=False
        )
      else:
        self.store.finish_attempt(
            attempt_id,
            True,
            result_path=path,
            result_sha256=digest,
            result_samples=info['samples'],
            vms_clean=result.vms_clean,
            max_attempts=self.config.scheduler.max_attempts,
        )
        return True
    self.store.finish_attempt(
        attempt_id,
        False,
        error=result.error or 'worker failed',
        max_attempts=self.config.scheduler.max_attempts,
    )
    return False

  def run(self, deadline_seconds: float | None = None) -> RunSummary:
    """Runs jobs until all are terminal or no more can currently be claimed."""
    started = time.monotonic()
    launched = succeeded = failed = 0
    timed_out = False
    futures: dict[concurrent.futures.Future, dict] = {}
    max_workers = self.config.scheduler.max_parallel_jobs
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
      while True:
        while len(futures) < max_workers:
          if deadline_seconds is not None and time.monotonic() - started >= deadline_seconds:
            timed_out = True
            break
          claim = self.store.claim_job(
              self.config.scheduler, workload_fingerprint(self.config)
          )
          if claim is None:
            break
          launched += 1
          future = pool.submit(self._execute_claim, claim)
          futures[future] = claim
        if not futures:
          break
        done, _ = concurrent.futures.wait(
            futures, return_when=concurrent.futures.FIRST_COMPLETED
        )
        for future in done:
          claim = futures.pop(future)
          try:
            result = future.result()
          except Exception as exc:  # pylint: disable=broad-except
            result = WorkerResult(
                success=False,
                error=f'worker process failed: {type(exc).__name__}: {exc}',
            )
          if self._record_result(claim, result):
            succeeded += 1
          else:
            failed += 1
        if timed_out and not futures:
          break
    counts = self.store.job_state_counts()
    return RunSummary(
        launched=launched,
        succeeded=succeeded,
        failed_attempts=failed,
        still_pending=counts.get('pending', 0),
        timed_out_launching=timed_out,
    )

  # Results and publication -----------------------------------------------------

  def collect(self) -> dict:
    return collector.collect(
        self.run_dir, self.run_id, self.config, self.store
    )

  def publish(self, table: str | None = None, runner=subprocess.run) -> dict:
    if self.config.bigquery is None:
      raise config_lib.ConfigError('no bigquery section in the run configuration')
    bq_config = self.config.bigquery
    manifest = self.collect()
    combined = manifest['combined_path']
    schema = manifest['schema_path']
    if table is None:
      safe_run = re.sub(r'[^A-Za-z0-9_]', '_', self.run_id)
      table = f'{bq_config.table_prefix}_{safe_run}'[:1024]
    destination = f'{bq_config.project}:{bq_config.dataset}.{table}'
    command = [
        'bq',
        f'--location={bq_config.location}',
        'load',
        f'--project_id={bq_config.project}',
        '--source_format=NEWLINE_DELIMITED_JSON',
        '--replace',
        destination,
        combined,
        schema,
    ]
    completed = runner(command, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
      raise RuntimeError(
          f'bq load failed ({completed.returncode}): {completed.stderr.strip()}'
      )
    result = {
        'table': destination,
        'manifest': manifest,
        'command': command,
    }
    _atomic_write(
        Path(self.run_dir) / 'results' / 'last_publish.json',
        json.dumps(result, indent=2, sort_keys=True) + '\n',
    )
    return result

  # Teardown --------------------------------------------------------------------

  def destroy(self) -> dict:
    """Deletes VMs independently, then the shared network if all succeeded."""
    vms_to_delete = [
        vm for vm in self.store.list_vms()
        if vm['state'] not in ('planned', 'deleted')
    ]
    failures: list[str] = []

    def delete_one(vm: dict) -> None:
      try:
        self.provisioner.delete_vm(vm)
      except Exception as exc:  # pylint: disable=broad-except
        failures.append(f'{vm["name"]}: {exc}')
        self.store.transition_vm(
            vm['id'], (vm['state'],), vm['state'], last_error=str(exc)[:2000]
        )
        return
      self.store.mark_deleted(vm['id'])

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, self.config.scheduler.provision_parallelism)
    ) as pool:
      list(pool.map(delete_one, vms_to_delete))
    for vm in self.store.list_vms(states=('planned',)):
      self.store.mark_deleted(vm['id'])
    environment_error = None
    if not failures:
      try:
        self.provisioner.destroy_environment(self.run_id)
      except Exception as exc:  # pylint: disable=broad-except
        environment_error = str(exc)
    return {
        'deleted_vms': len(vms_to_delete) - len(failures),
        'vm_failures': failures,
        'environment_error': environment_error,
        'vm_states': self.store.vm_state_counts(),
    }

  def status(self) -> dict:
    return {
        'run_id': self.run_id,
        'run_dir': self.run_dir,
        'config_sha256': self.config.sha256(),
        'workload_fingerprint': workload_fingerprint(self.config),
        'jobs': self.store.job_state_counts(),
        'attempts': self.store.attempt_counts(),
        'vms': self.store.vm_state_counts(),
        'vms_by_region': {
            region.region: self.store.vm_state_counts(region.region)
            for region in self.config.regions
        },
    }
