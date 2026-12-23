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
"""Configuration for the pool scheduler.

The configuration is deliberately independent of PKB's BenchmarkConfig.  PKB is
used to implement workloads, not to define the lifecycle of a multi-region
pool.  A canonical copy is stored with each run and cannot be changed later.
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
  """Raised when a scheduler configuration is invalid."""


_NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]*$')
_REGION_RE = re.compile(r'^[a-z][a-z0-9-]*[a-z0-9]$')


@dataclass(frozen=True)
class GcpConfig:
  project: str
  machine_type: str
  image_family: str
  image_project: str
  os_type: str
  ssh_user: str = 'scheduler'
  boot_disk_size_gb: int = 50
  ssh_source_ranges: tuple[str, ...] = ('0.0.0.0/0',)
  subnet_cidrs: dict[str, str] = field(default_factory=dict)
  service_account: str | None = None
  scopes: tuple[str, ...] = ()
  network_name: str | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
        'project': self.project,
        'machine_type': self.machine_type,
        'image_family': self.image_family,
        'image_project': self.image_project,
        'os_type': self.os_type,
        'ssh_user': self.ssh_user,
        'boot_disk_size_gb': self.boot_disk_size_gb,
        'ssh_source_ranges': list(self.ssh_source_ranges),
        'subnet_cidrs': dict(self.subnet_cidrs),
        'service_account': self.service_account,
        'scopes': list(self.scopes),
        'network_name': self.network_name,
    }


@dataclass(frozen=True)
class RegionConfig:
  region: str
  zones: tuple[str, ...]
  vm_count: int

  def to_dict(self) -> dict[str, Any]:
    return {
        'region': self.region,
        'zones': list(self.zones),
        'vm_count': self.vm_count,
    }


@dataclass(frozen=True)
class WorkloadConfig:
  name: str
  type: str
  repetitions: int = 1
  flags: dict[str, Any] = field(default_factory=dict)
  timeout_seconds: int | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
        'name': self.name,
        'type': self.type,
        'repetitions': self.repetitions,
        'flags': self.flags,
        'timeout_seconds': self.timeout_seconds,
    }


@dataclass(frozen=True)
class ConcurrencyRule:
  name: str
  regions_a: tuple[str, ...]
  regions_b: tuple[str, ...]
  max_concurrent: int

  def to_dict(self) -> dict[str, Any]:
    return {
        'name': self.name,
        'regions_a': list(self.regions_a),
        'regions_b': list(self.regions_b),
        'max_concurrent': self.max_concurrent,
    }


@dataclass(frozen=True)
class SchedulerConfig:
  max_parallel_jobs: int = 8
  max_jobs_per_region: int = 2
  max_attempts: int = 2
  job_timeout_seconds: int = 1800
  prepare_timeout_seconds: int = 900
  provision_attempts: int = 3
  provision_retry_seconds: float = 30.0
  provision_parallelism: int = 8
  prepare_parallelism: int = 4
  concurrency_rules: tuple[ConcurrencyRule, ...] = ()

  def to_dict(self) -> dict[str, Any]:
    return {
        'max_parallel_jobs': self.max_parallel_jobs,
        'max_jobs_per_region': self.max_jobs_per_region,
        'max_attempts': self.max_attempts,
        'job_timeout_seconds': self.job_timeout_seconds,
        'prepare_timeout_seconds': self.prepare_timeout_seconds,
        'provision_attempts': self.provision_attempts,
        'provision_retry_seconds': self.provision_retry_seconds,
        'provision_parallelism': self.provision_parallelism,
        'prepare_parallelism': self.prepare_parallelism,
        'concurrency_rules': [r.to_dict() for r in self.concurrency_rules],
    }


@dataclass(frozen=True)
class BigQueryConfig:
  project: str
  dataset: str
  table_prefix: str = 'scheduler_results'
  location: str = 'US'

  def to_dict(self) -> dict[str, Any]:
    return {
        'project': self.project,
        'dataset': self.dataset,
        'table_prefix': self.table_prefix,
        'location': self.location,
    }


@dataclass(frozen=True)
class Config:
  provider: str
  gcp: GcpConfig
  regions: tuple[RegionConfig, ...]
  workloads: tuple[WorkloadConfig, ...]
  scheduler: SchedulerConfig
  bigquery: BigQueryConfig | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
        'provider': self.provider,
        'gcp': self.gcp.to_dict(),
        'regions': [r.to_dict() for r in self.regions],
        'workloads': [w.to_dict() for w in self.workloads],
        'scheduler': self.scheduler.to_dict(),
        'bigquery': self.bigquery.to_dict() if self.bigquery else None,
    }

  def canonical_json(self) -> str:
    return json.dumps(self.to_dict(), sort_keys=True, separators=(',', ':'))

  def sha256(self) -> str:
    return hashlib.sha256(self.canonical_json().encode('utf-8')).hexdigest()

  def region(self, name: str) -> RegionConfig:
    for region in self.regions:
      if region.region == name:
        return region
    raise KeyError(name)


def canonical_json(value: Any) -> str:
  return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _require_mapping(value: Any, where: str) -> dict[str, Any]:
  if not isinstance(value, dict):
    raise ConfigError(f'{where} must be a mapping')
  return value


def _require_string(mapping: dict[str, Any], key: str, where: str) -> str:
  value = mapping.get(key)
  if not isinstance(value, str) or not value.strip():
    raise ConfigError(f'{where}.{key} must be a non-empty string')
  return value.strip()


def _positive_int(mapping: dict[str, Any], key: str, default: int | None,
                  where: str) -> int:
  value = mapping.get(key, default)
  if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
    raise ConfigError(f'{where}.{key} must be a positive integer')
  return value


def _parse_cidrs(values: Any, where: str) -> tuple[str, ...]:
  if not isinstance(values, (list, tuple)) or not values:
    raise ConfigError(f'{where} must be a non-empty list')
  result = []
  for value in values:
    try:
      result.append(str(ipaddress.ip_network(value, strict=False)))
    except ValueError as exc:
      raise ConfigError(f'{where} contains an invalid CIDR: {value}') from exc
  return tuple(result)


def _parse_workload(raw: Any, index: int) -> WorkloadConfig:
  item = _require_mapping(raw, f'workloads[{index}]')
  where = f'workloads[{index}]'
  name = _require_string(item, 'name', where)
  if not _NAME_RE.match(name):
    raise ConfigError(f'{where}.name contains invalid characters')
  workload_type = _require_string(item, 'type', where)
  if workload_type not in ('ping', 'netperf'):
    raise ConfigError(f'{where}.type must be ping or netperf')
  repetitions = _positive_int(item, 'repetitions', 1, where)
  flags = item.get('flags', {})
  if not isinstance(flags, dict):
    raise ConfigError(f'{where}.flags must be a mapping')
  timeout = item.get('timeout_seconds')
  if timeout is not None and (
      not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0
  ):
    raise ConfigError(f'{where}.timeout_seconds must be a positive integer')
  return WorkloadConfig(
      name=name,
      type=workload_type,
      repetitions=repetitions,
      flags=copy.deepcopy(flags),
      timeout_seconds=timeout,
  )


def _parse_regions(raw: Any) -> tuple[RegionConfig, ...]:
  if not isinstance(raw, list) or not raw:
    raise ConfigError('regions must be a non-empty list')
  regions: list[RegionConfig] = []
  seen = set()
  for index, entry in enumerate(raw):
    where = f'regions[{index}]'
    item = _require_mapping(entry, where)
    region = _require_string(item, 'region', where)
    if not _REGION_RE.match(region):
      raise ConfigError(f'{where}.region is not a valid region name')
    if region in seen:
      raise ConfigError(f'duplicate region {region}')
    seen.add(region)
    zones = item.get('zones')
    if (not isinstance(zones, list) or not zones or
        any(not isinstance(zone, str) or not zone for zone in zones)):
      raise ConfigError(f'{where}.zones must be a non-empty list of strings')
    for zone in zones:
      if not zone.startswith(region + '-'):
        raise ConfigError(f'{where}.zones contains {zone}, which is not in {region}')
    vm_count = _positive_int(item, 'vm_count', 1, where)
    regions.append(RegionConfig(region, tuple(zones), vm_count))
  if len(regions) < 2:
    raise ConfigError('at least two regions are required')
  return tuple(regions)


def _parse_gcp(raw: Any) -> GcpConfig:
  item = _require_mapping(raw, 'gcp')
  project = _require_string(item, 'project', 'gcp')
  machine_type = _require_string(item, 'machine_type', 'gcp')
  image_family = _require_string(item, 'image_family', 'gcp')
  image_project = _require_string(item, 'image_project', 'gcp')
  os_type = _require_string(item, 'os_type', 'gcp')
  ssh_user = item.get('ssh_user', 'scheduler')
  if not isinstance(ssh_user, str) or not ssh_user:
    raise ConfigError('gcp.ssh_user must be a non-empty string')
  ranges = _parse_cidrs(
      item.get('ssh_source_ranges', ['0.0.0.0/0']), 'gcp.ssh_source_ranges'
  )
  subnet_cidrs = item.get('subnet_cidrs', {})
  if not isinstance(subnet_cidrs, dict):
    raise ConfigError('gcp.subnet_cidrs must be a mapping')
  parsed_subnets: dict[str, str] = {}
  for region, cidr in subnet_cidrs.items():
    try:
      parsed_subnets[str(region)] = str(
          ipaddress.ip_network(str(cidr), strict=False)
      )
    except ValueError as exc:
      raise ConfigError(f'invalid subnet CIDR for {region}: {cidr}') from exc
  scopes = item.get('scopes', [])
  if not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
    raise ConfigError('gcp.scopes must be a list of strings')
  service_account = item.get('service_account')
  if service_account is not None and not isinstance(service_account, str):
    raise ConfigError('gcp.service_account must be a string or null')
  network_name = item.get('network_name')
  if network_name is not None and not isinstance(network_name, str):
    raise ConfigError('gcp.network_name must be a string or null')
  return GcpConfig(
      project=project,
      machine_type=machine_type,
      image_family=image_family,
      image_project=image_project,
      os_type=os_type,
      ssh_user=ssh_user,
      boot_disk_size_gb=_positive_int(item, 'boot_disk_size_gb', 50, 'gcp'),
      ssh_source_ranges=ranges,
      subnet_cidrs=parsed_subnets,
      service_account=service_account,
      scopes=tuple(scopes),
      network_name=network_name,
  )


def _parse_scheduler(raw: Any) -> SchedulerConfig:
  item = _require_mapping(raw or {}, 'scheduler')
  rules: list[ConcurrencyRule] = []
  raw_rules = item.get('concurrency_rules', [])
  if not isinstance(raw_rules, list):
    raise ConfigError('scheduler.concurrency_rules must be a list')
  names = set()
  for index, raw_rule in enumerate(raw_rules):
    where = f'scheduler.concurrency_rules[{index}]'
    rule = _require_mapping(raw_rule, where)
    name = _require_string(rule, 'name', where)
    if name in names:
      raise ConfigError(f'duplicate concurrency rule name {name}')
    names.add(name)
    regions_a = rule.get('regions_a')
    regions_b = rule.get('regions_b')
    if (not isinstance(regions_a, list) or not regions_a or
        any(not isinstance(r, str) for r in regions_a)):
      raise ConfigError(f'{where}.regions_a must be a non-empty list')
    if regions_b is None:
      regions_b = regions_a
    if (not isinstance(regions_b, list) or not regions_b or
        any(not isinstance(r, str) for r in regions_b)):
      raise ConfigError(f'{where}.regions_b must be a non-empty list')
    rules.append(
        ConcurrencyRule(
            name=name,
            regions_a=tuple(regions_a),
            regions_b=tuple(regions_b),
            max_concurrent=_positive_int(rule, 'max_concurrent', None, where),
        )
    )
  retry_seconds = item.get('provision_retry_seconds', 30.0)
  if not isinstance(retry_seconds, (int, float)) or retry_seconds < 0:
    raise ConfigError('scheduler.provision_retry_seconds must be non-negative')
  return SchedulerConfig(
      max_parallel_jobs=_positive_int(item, 'max_parallel_jobs', 8, 'scheduler'),
      max_jobs_per_region=_positive_int(
          item, 'max_jobs_per_region', 2, 'scheduler'
      ),
      max_attempts=_positive_int(item, 'max_attempts', 2, 'scheduler'),
      job_timeout_seconds=_positive_int(
          item, 'job_timeout_seconds', 1800, 'scheduler'
      ),
      prepare_timeout_seconds=_positive_int(
          item, 'prepare_timeout_seconds', 900, 'scheduler'
      ),
      provision_attempts=_positive_int(
          item, 'provision_attempts', 3, 'scheduler'
      ),
      provision_retry_seconds=float(retry_seconds),
      provision_parallelism=_positive_int(
          item, 'provision_parallelism', 8, 'scheduler'
      ),
      prepare_parallelism=_positive_int(
          item, 'prepare_parallelism', 4, 'scheduler'
      ),
      concurrency_rules=tuple(rules),
  )


def _parse_bigquery(raw: Any) -> BigQueryConfig | None:
  if raw is None:
    return None
  item = _require_mapping(raw, 'bigquery')
  return BigQueryConfig(
      project=_require_string(item, 'project', 'bigquery'),
      dataset=_require_string(item, 'dataset', 'bigquery'),
      table_prefix=item.get('table_prefix', 'scheduler_results'),
      location=item.get('location', 'US'),
  )


def config_from_dict(raw: Any) -> Config:
  root = _require_mapping(raw, 'config')
  provider = root.get('provider', 'gcp')
  if provider != 'gcp':
    raise ConfigError('only the gcp provider is implemented')
  regions = _parse_regions(root.get('regions'))
  workloads = root.get('workloads')
  if not isinstance(workloads, list) or not workloads:
    raise ConfigError('workloads must be a non-empty list')
  parsed_workloads = tuple(
      _parse_workload(workload, i) for i, workload in enumerate(workloads)
  )
  names = [w.name for w in parsed_workloads]
  if len(names) != len(set(names)):
    raise ConfigError('workload names must be unique')
  region_names = {r.region for r in regions}
  gcp = _parse_gcp(root.get('gcp'))
  for region in gcp.subnet_cidrs:
    if region not in region_names:
      raise ConfigError(f'gcp.subnet_cidrs refers to unknown region {region}')
  return Config(
      provider=provider,
      gcp=gcp,
      regions=regions,
      workloads=parsed_workloads,
      scheduler=_parse_scheduler(root.get('scheduler')),
      bigquery=_parse_bigquery(root.get('bigquery')),
  )


def load_config(path: str | Path) -> Config:
  path = Path(path)
  try:
    with path.open('r', encoding='utf-8') as handle:
      raw = yaml.safe_load(handle)
  except (OSError, yaml.YAMLError) as exc:
    raise ConfigError(f'could not read {path}: {exc}') from exc
  return config_from_dict(raw)
