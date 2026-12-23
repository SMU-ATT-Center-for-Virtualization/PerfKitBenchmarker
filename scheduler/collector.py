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
"""Validates job results and builds one BigQuery-loadable result file."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from scheduler import config as config_lib
from scheduler import store as store_lib


BIGQUERY_SCHEMA = [
    {'name': 'run_id', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'job_id', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'attempt_id', 'type': 'INTEGER', 'mode': 'REQUIRED'},
    {'name': 'attempt_number', 'type': 'INTEGER', 'mode': 'REQUIRED'},
    {'name': 'workload_name', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'workload_type', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'repetition', 'type': 'INTEGER', 'mode': 'REQUIRED'},
    {'name': 'region_a', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'region_b', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'vm_a', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'vm_b', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'metric', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'value', 'type': 'FLOAT', 'mode': 'REQUIRED'},
    {'name': 'unit', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'timestamp', 'type': 'FLOAT', 'mode': 'REQUIRED'},
    {'name': 'config_sha256', 'type': 'STRING', 'mode': 'REQUIRED'},
    {'name': 'workload_flags', 'type': 'STRING', 'mode': 'NULLABLE'},
    {'name': 'metadata', 'type': 'STRING', 'mode': 'NULLABLE'},
]


def _read_result(path: str, attempt_id: int | None = None) -> dict:
  try:
    with open(path, encoding='utf-8') as handle:
      payload = json.load(handle)
  except (OSError, json.JSONDecodeError) as exc:
    raise ValueError(f'cannot read result {path}: {exc}') from exc
  if not isinstance(payload, dict) or payload.get('schema_version') != 1:
    raise ValueError(f'result {path} has an unsupported schema')
  if attempt_id is not None and payload.get('attempt_id') != attempt_id:
    raise ValueError(f'result {path} belongs to a different attempt')
  samples = payload.get('samples')
  if not isinstance(samples, list) or not samples:
    raise ValueError(f'result {path} contains no samples')
  for index, sample in enumerate(samples):
    if not isinstance(sample, dict):
      raise ValueError(f'result {path} sample {index} is not an object')
    for field in ('metric', 'value', 'unit', 'timestamp'):
      if field not in sample:
        raise ValueError(f'result {path} sample {index} lacks {field}')
  return payload


def validate_result_file(path: str, attempt_id: int | None = None) -> dict:
  payload = _read_result(path, attempt_id=attempt_id)
  return {'samples': len(payload['samples'])}


def sha256_file(path: str) -> str:
  digest = hashlib.sha256()
  with open(path, 'rb') as handle:
    for chunk in iter(lambda: handle.read(1024 * 1024), b''):
      digest.update(chunk)
  return digest.hexdigest()


def _write_atomic(path: Path, content: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_name(path.name + '.tmp')
  with tmp.open('w', encoding='utf-8') as handle:
    handle.write(content)
    handle.flush()
    os.fsync(handle.fileno())
  os.replace(tmp, path)


def collect(
    run_dir: str,
    run_id: str,
    config: config_lib.Config,
    store: store_lib.Store,
) -> dict:
  """Writes combined.jsonl, schema.json, and manifest.json under results/."""
  results_dir = Path(run_dir) / 'results'
  results_dir.mkdir(parents=True, exist_ok=True)
  lines: list[str] = []
  record_count = 0
  committed = store.committed_attempts()
  for attempt in committed:
    path = attempt['result_path']
    if not path or not Path(path).exists():
      raise ValueError(f'missing committed result for job {attempt["job_id"]}')
    if sha256_file(path) != attempt['result_sha256']:
      raise ValueError(f'checksum mismatch for result {path}')
    payload = _read_result(path, attempt_id=attempt['attempt_id'])
    for sample in payload['samples']:
      record = {
          'run_id': run_id,
          'job_id': attempt['job_id'],
          'attempt_id': attempt['attempt_id'],
          'attempt_number': attempt['attempt_number'],
          'workload_name': attempt['workload_name'],
          'workload_type': attempt['workload_type'],
          'repetition': attempt['repetition'],
          'region_a': attempt['region_a'],
          'region_b': attempt['region_b'],
          'vm_a': attempt['vm_a'],
          'vm_b': attempt['vm_b'],
          'metric': str(sample['metric']),
          'value': float(sample['value']),
          'unit': str(sample['unit']),
          'timestamp': float(sample['timestamp']),
          'config_sha256': config.sha256(),
          'workload_flags': attempt['workload_flags_json'],
          'metadata': json.dumps(
              sample.get('metadata', {}), sort_keys=True, default=str
          ),
      }
      lines.append(json.dumps(record, sort_keys=True, default=str))
      record_count += 1

  combined_path = results_dir / 'combined.jsonl'
  combined_text = ('\n'.join(lines) + '\n') if lines else ''
  _write_atomic(combined_path, combined_text)
  schema_path = results_dir / 'schema.json'
  _write_atomic(schema_path, json.dumps(BIGQUERY_SCHEMA, indent=2) + '\n')

  jobs = store.list_jobs()
  job_counts: dict[str, int] = {}
  incomplete = []
  for job in jobs:
    job_counts[job['state']] = job_counts.get(job['state'], 0) + 1
    if job['state'] != 'succeeded':
      incomplete.append({
          'job_id': job['id'],
          'state': job['state'],
          'workload': job['workload_name'],
          'repetition': job['repetition'],
          'region_a': job['region_a'],
          'region_b': job['region_b'],
      })
  usable = {
      'planned', 'provisioning', 'preparing', 'ready', 'leased'
  }
  region_availability = {}
  for region in config.regions:
    vms = store.list_vms(region=region.region)
    usable_count = sum(1 for vm in vms if vm['state'] in usable)
    region_availability[region.region] = {
        'usable': usable_count,
        'requested': region.vm_count,
    }
  manifest = {
      'schema_version': 1,
      'run_id': run_id,
      'config_sha256': config.sha256(),
      'generated_at': time.time(),
      'record_count': record_count,
      'committed_jobs': len(committed),
      'total_jobs': len(jobs),
      'job_states': job_counts,
      'incomplete_jobs': incomplete,
      'regions_without_capacity': sorted(
          name for name, info in region_availability.items()
          if info['usable'] == 0
      ),
      'region_availability': region_availability,
      'combined_path': str(combined_path),
      'combined_sha256': sha256_file(str(combined_path)),
      'schema_path': str(schema_path),
  }
  manifest_path = results_dir / 'manifest.json'
  _write_atomic(manifest_path, json.dumps(manifest, indent=2, sort_keys=True) + '\n')
  return manifest
