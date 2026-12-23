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
"""Provider operations, deliberately separate from PKB benchmark runs.

The GCP implementation uses the installed gcloud CLI, just as PKB's GCP
provider does.  Provisioning one VM never invokes a PKB benchmark, so a failure
cannot cause PKB to tear down the other VMs in the pool.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from scheduler import config as config_lib


class ProvisionError(RuntimeError):
  def __init__(
      self, message: str, *, retryable: bool = True, ambiguous: bool = False
  ):
    super().__init__(message)
    self.retryable = retryable
    # True when a create may have succeeded despite an error/timeout.  Retrying
    # must then stay in the same zone so the instance can be found and adopted,
    # and teardown knows where to look for it.
    self.ambiguous = ambiguous


@dataclass
class CommandResult:
  returncode: int
  stdout: str
  stderr: str


class CommandRunner:
  def run(
      self, args: list[str], *, timeout: float | None = None
  ) -> CommandResult:
    try:
      completed = subprocess.run(
          args,
          capture_output=True,
          text=True,
          timeout=timeout,
          check=False,
      )
    except subprocess.TimeoutExpired as exc:
      raise ProvisionError(
          f'command timed out after {timeout}s: {args[0]} {args[1:3]}',
          retryable=True,
          ambiguous=True,
      ) from exc
    except OSError as exc:
      raise ProvisionError(f'could not run {args[0]}: {exc}', retryable=False) from exc
    return CommandResult(
        completed.returncode, completed.stdout, completed.stderr
    )


class Provisioner(Protocol):
  def setup(self, run_id: str, run_dir: str) -> None:
    ...

  def create_vm(
      self, vm: dict, attempt: int, zone: str
  ) -> dict:
    """Creates one VM and returns address/provider fields for the VM row."""
    ...

  def delete_vm(self, vm: dict) -> None:
    ...

  def destroy_environment(self, run_id: str) -> None:
    """Deletes the run's network resources after all VMs are gone."""
    ...


_RETRYABLE_CREATE_ERRORS = (
    'ZONE_RESOURCE_POOL_EXHAUSTED',
    'stockout',
    'STOCKOUT',
    'quota',
    'QUOTA',
    'RESOURCE_EXHAUSTED',
    'temporarily',
    'try again',
    'timeout',
    'already exists',
    'alreadyexists',
    '503',
    '429',
)
_NONRETRYABLE_CREATE_ERRORS = (
    'PERMISSION_DENIED',
    'UNAUTHENTICATED',
    'invalid',
    'INVALID_ARGUMENT',
    'not found',
    'NOT_FOUND',
)
_TRANSIENT_HTTP_ERROR_RE = re.compile(
    r'\b(?:429|500|502|503|504)\b|temporarily|try again|timeout|server error',
    re.IGNORECASE,
)


def _not_found(result: CommandResult) -> bool:
  text = (result.stdout + '\n' + result.stderr).lower()
  return result.returncode != 0 and (
      'not found' in text or '404' in text or 'does not exist' in text
  )


def _safe_name(value: str) -> str:
  value = re.sub(r'[^a-z0-9-]+', '-', value.lower()).strip('-')
  return value or 'run'


class GcloudProvisioner:
  """GCP implementation using independent `gcloud compute` operations."""

  def __init__(
      self,
      config: config_lib.Config,
      runner: CommandRunner | None = None,
      *,
      command_timeout: float = 900,
      ssh_ready_timeout: float = 180.0,
      delete_attempts: int = 4,
      delete_retry_delay: float = 2.0,
  ):
    self.config = config
    self.runner = runner or CommandRunner()
    self.command_timeout = command_timeout
    self.ssh_ready_timeout = ssh_ready_timeout
    self.delete_attempts = delete_attempts
    self.delete_retry_delay = delete_retry_delay
    self.run_id = ''
    self.run_dir = ''
    self._network = ''
    self._tag = ''
    self._ssh_user = config.gcp.ssh_user
    self._private_key = ''
    self._public_key = ''
    self._subnet_cidrs: dict[str, str] = {}

  # Naming ---------------------------------------------------------------------

  def _run_suffix(self, run_id: str) -> str:
    return hashlib.sha256(run_id.encode('utf-8')).hexdigest()[:10]

  def _network_name(self, run_id: str) -> str:
    if self.config.gcp.network_name:
      return self.config.gcp.network_name
    return f'sched-{_safe_name(run_id)}'[:50].rstrip('-')

  def _tag_name(self, run_id: str) -> str:
    return f'sched-pool-{self._run_suffix(run_id)}'

  def _subnet_name(self, region: str) -> str:
    suffix = self._run_suffix(self.run_id)
    region_part = _safe_name(region)[:32]
    return f'sched-{region_part}-{suffix}'[:63].rstrip('-')

  def _firewall_name(self, purpose: str) -> str:
    return f'sched-{purpose}-{self._run_suffix(self.run_id)}'[:63].rstrip('-')

  def _label_value(self) -> str:
    return f'run-{self._run_suffix(self.run_id)}'

  # Idempotent setup and teardown ----------------------------------------------

  def setup(self, run_id: str, run_dir: str) -> None:
    self.run_id = run_id
    self.run_dir = run_dir
    self._network = self._network_name(run_id)
    self._tag = self._tag_name(run_id)
    ssh_dir = Path(run_dir) / 'ssh'
    ssh_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ssh_dir, 0o700)
    self._private_key = str(ssh_dir / 'id_ed25519')
    public_key = self._private_key + '.pub'
    if not Path(self._private_key).exists():
      result = self.runner.run(
          [
              'ssh-keygen', '-q', '-t', 'ed25519', '-N', '',
              '-C', 'pkb-pool-scheduler', '-f', self._private_key,
          ],
          timeout=60,
      )
      if result.returncode != 0:
        raise ProvisionError(
            f'could not generate SSH key: {result.stderr}', retryable=False
        )
      os.chmod(self._private_key, 0o600)
    try:
      self._public_key = Path(public_key).read_text(encoding='utf-8').strip()
    except OSError as exc:
      raise ProvisionError(f'could not read SSH public key: {exc}') from exc
    if not self._public_key:
      raise ProvisionError('generated SSH public key is empty', retryable=False)

    self._subnet_cidrs = self._choose_subnets()
    self._ensure_network()
    for region, cidr in self._subnet_cidrs.items():
      self._ensure_subnet(region, cidr)
    self._ensure_internal_firewall()
    self._ensure_ssh_firewall()

  def _choose_subnets(self) -> dict[str, str]:
    if self.config.gcp.subnet_cidrs:
      return dict(self.config.gcp.subnet_cidrs)
    if len(self.config.regions) > 200:
      raise ProvisionError(
          'more than 200 regions requires explicit gcp.subnet_cidrs',
          retryable=False,
      )
    return {
        region.region: f'10.10.{index}.0/24'
        for index, region in enumerate(self.config.regions, start=1)
    }

  def _describe(self, args: list[str]) -> CommandResult:
    return self.runner.run(
        ['gcloud', *args, '--project', self.config.gcp.project,
         '--format=json', '--quiet'],
        timeout=self.command_timeout,
    )

  def _ensure_resource(
      self, describe: list[str], create: list[str], description: str
  ) -> None:
    described = self._describe(describe)
    if described.returncode == 0:
      return
    if not _not_found(described):
      raise ProvisionError(
          f'could not inspect {description}: {described.stderr.strip()}'
      )
    created = self.runner.run(
        [
            'gcloud', *create, '--project', self.config.gcp.project,
            '--quiet',
        ],
        timeout=self.command_timeout,
    )
    if created.returncode == 0:
      return
    # A concurrent/repeated setup may have created it between describe/create.
    again = self._describe(describe)
    if again.returncode == 0:
      return
    raise ProvisionError(
        f'could not create {description}: {created.stderr.strip()}'
    )

  def _ensure_network(self) -> None:
    self._ensure_resource(
        ['compute', 'networks', 'describe', self._network],
        [
            'compute', 'networks', 'create', self._network,
            '--subnet-mode=custom',
        ],
        f'network {self._network}',
    )

  def _ensure_subnet(self, region: str, cidr: str) -> None:
    name = self._subnet_name(region)
    self._ensure_resource(
        ['compute', 'networks', 'subnets', 'describe', name,
         '--region', region],
        [
            'compute', 'networks', 'subnets', 'create', name,
            '--network', self._network, '--region', region, '--range', cidr,
        ],
        f'subnet {name}',
    )

  def _ensure_internal_firewall(self) -> None:
    name = self._firewall_name('internal')
    ranges = ','.join(self._subnet_cidrs.values())
    self._ensure_resource(
        ['compute', 'firewall-rules', 'describe', name],
        [
            'compute', 'firewall-rules', 'create', name,
            '--network', self._network,
            '--direction=INGRESS',
            '--allow=tcp,udp,icmp',
            '--source-ranges', ranges,
            '--target-tags', self._tag,
        ],
        f'firewall rule {name}',
    )

  def _ensure_ssh_firewall(self) -> None:
    name = self._firewall_name('ssh')
    self._ensure_resource(
        ['compute', 'firewall-rules', 'describe', name],
        [
            'compute', 'firewall-rules', 'create', name,
            '--network', self._network,
            '--direction=INGRESS',
            '--allow=tcp:22',
            '--source-ranges', ','.join(self.config.gcp.ssh_source_ranges),
            '--target-tags', self._tag,
        ],
        f'firewall rule {name}',
    )

  # VM operations ---------------------------------------------------------------

  @staticmethod
  def _normalize_instance(payload: object, description: str) -> dict:

    # `gcloud compute instances create --format=json` returns a one-element
    # array, while `describe --format=json` returns a single object.  Accept
    # both representations explicitly.
    if isinstance(payload, list):
      if len(payload) != 1:
        raise ProvisionError(
            f'{description} returned a list with {len(payload)} instances; '
            'expected exactly one'
        )
      payload = payload[0]
    if not isinstance(payload, dict):
      raise ProvisionError(
          f'{description} returned {type(payload).__name__}, expected an object'
      )
    return payload

  def _instance_json(self, vm: dict, zone: str) -> dict | None:
    result = self._describe(
        ['compute', 'instances', 'describe', vm['name'], '--zone', zone]
    )
    if result.returncode == 0:
      try:
        return self._normalize_instance(
            json.loads(result.stdout), f'description for {vm["name"]}'
        )
      except json.JSONDecodeError as exc:
        raise ProvisionError(
            f'could not parse instance description for {vm["name"]}: {exc}'
        ) from exc
    if _not_found(result):
      return None
    raise ProvisionError(
        f'could not inspect instance {vm["name"]} in {zone}: '
        f'{result.stderr.strip()}'
    )

  def _fields_from_instance(self, instance: object) -> dict:
    instance = self._normalize_instance(instance, 'instance response')
    interfaces = instance.get('networkInterfaces') or []
    if not interfaces:
      raise ProvisionError(
          f'instance {instance.get("name", "?")} has no network interface'
      )
    interface = interfaces[0]
    internal = interface.get('networkIP')
    access = interface.get('accessConfigs') or []
    external = access[0].get('natIP') if access else None
    if not internal or not external:
      raise ProvisionError(
          f'instance {instance.get("name", "?")} lacks an internal or external IP'
      )
    return {
        'public_ip': external,
        'internal_ip': internal,
        'private_key_path': self._private_key,
        'provider_data': {
            'zone': instance.get('zone', '').rsplit('/', 1)[-1],
            'name': instance.get('name'),
            'network': interface.get('network'),
        },
    }

  def _wait_for_ssh(self, public_ip: str) -> None:
    """Waits until the TCP SSH endpoint accepts connections."""
    deadline = time.monotonic() + self.ssh_ready_timeout
    while time.monotonic() < deadline:
      try:
        with socket.create_connection((public_ip, 22), timeout=5):
          return
      except OSError:
        time.sleep(2)
    raise ProvisionError(
        f'SSH on {public_ip}:22 did not become reachable within '
        f'{self.ssh_ready_timeout}s',
        retryable=True,
        ambiguous=True,
    )

  def create_vm(self, vm: dict, attempt: int, zone: str) -> dict:
    existing = self._instance_json(vm, zone)
    if existing is not None:
      fields = self._fields_from_instance(existing)
      self._wait_for_ssh(fields['public_ip'])
      return fields
    args = [
        'gcloud', 'compute', 'instances', 'create', vm['name'],
        '--project', self.config.gcp.project,
        '--zone', zone,
        '--machine-type', self.config.gcp.machine_type,
        '--image-family', self.config.gcp.image_family,
        '--image-project', self.config.gcp.image_project,
        '--boot-disk-size', f'{self.config.gcp.boot_disk_size_gb}GB',
        '--network', self._network,
        '--subnet', self._subnet_name(vm['region']),
        '--tags', self._tag,
        '--labels', f'scheduler=true,sched-run={self._label_value()}',
        '--metadata', f'ssh-keys={self._ssh_user}:{self._public_key}',
        '--format=json',
        '--quiet',
    ]
    if self.config.gcp.scopes:
      args.extend(['--scopes', ','.join(self.config.gcp.scopes)])
    if self.config.gcp.service_account:
      args.extend(['--service-account', self.config.gcp.service_account])
    result = self.runner.run(args, timeout=self.command_timeout)
    if result.returncode == 0:
      try:
        fields = self._fields_from_instance(json.loads(result.stdout))
      except (json.JSONDecodeError, KeyError) as exc:
        raise ProvisionError(
            f'could not parse creation output for {vm["name"]}: {exc}'
        ) from exc
      self._wait_for_ssh(fields['public_ip'])
      return fields
    error_text = (result.stderr or result.stdout).strip()
    # A timeout can leave an instance behind.  Adopt it only when the exact
    # name/zone exists; otherwise report the original creation failure.
    ambiguous = False
    if any(token.lower() in error_text.lower()
           for token in _RETRYABLE_CREATE_ERRORS):
      try:
        existing = self._instance_json(vm, zone)
      except ProvisionError:
        existing = None
        ambiguous = True
      if existing is not None:
        fields = self._fields_from_instance(existing)
        self._wait_for_ssh(fields['public_ip'])
        return fields
    retryable = not any(
        token.lower() in error_text.lower()
        for token in _NONRETRYABLE_CREATE_ERRORS
    )
    if any(token.lower() in error_text.lower()
           for token in _RETRYABLE_CREATE_ERRORS):
      retryable = True
    raise ProvisionError(
        f'could not create {vm["name"]} in {zone}: {error_text}',
        retryable=retryable,
        ambiguous=ambiguous,
    )

  def _delete_command(self, args: list[str], description: str) -> None:
    """Runs an idempotent delete, retrying transient Google API failures."""
    delay = self.delete_retry_delay if self.delete_retry_delay > 0 else 0.0
    last_error = 'unknown error'
    for attempt in range(1, max(1, self.delete_attempts) + 1):
      try:
        result = self.runner.run(
            [
                'gcloud', *args, '--project', self.config.gcp.project,
                '--quiet',
            ],
            timeout=self.command_timeout,
        )
      except ProvisionError as exc:
        if not exc.retryable or attempt == self.delete_attempts:
          raise
        last_error = str(exc)
      else:
        if result.returncode == 0 or _not_found(result):
          return
        last_error = (result.stderr or result.stdout).strip()
        if not _TRANSIENT_HTTP_ERROR_RE.search(last_error):
          raise ProvisionError(
              f'could not delete {description}: {last_error}'
          )
        if attempt == self.delete_attempts:
          break
      if delay:
        time.sleep(delay)
        delay = min(delay * 2, 60.0)
    raise ProvisionError(
        f'could not delete {description} after {self.delete_attempts} '
        f'attempts: {last_error}'
    )

  def delete_vm(self, vm: dict) -> None:
    if vm.get('state') == 'planned':
      return
    zone = vm.get('zone')
    if not zone:
      raise ProvisionError(f'VM {vm["id"]} has no zone', retryable=False)
    self._delete_command(
        ['compute', 'instances', 'delete', vm['name'], '--zone', zone],
        f'{vm["name"]} in {zone}',
    )

  def _delete_resource(
      self, args: list[str], description: str
  ) -> None:
    self._delete_command(args, description)

  def destroy_environment(self, run_id: str) -> None:
    self.run_id = run_id
    self._network = self._network_name(run_id)
    for purpose in ('internal', 'ssh'):
      self._delete_resource(
          ['compute', 'firewall-rules', 'delete',
           self._firewall_name(purpose)],
          f'firewall rule {purpose}',
      )
    # Use the configured regions plus any explicit subnet CIDRs.  Subnets are
    # deterministic for a run, so this works even if setup was interrupted.
    regions = [region.region for region in self.config.regions]
    for region in regions:
      self._delete_resource(
          ['compute', 'networks', 'subnets', 'delete',
           self._subnet_name(region), '--region', region],
          f'subnet in {region}',
      )
    self._delete_resource(
        ['compute', 'networks', 'delete', self._network],
        f'network {self._network}',
    )
