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
"""Durable state for the pool scheduler.

All ownership decisions (leases and attempt commits) are made in SQLite
transactions.  Result payloads stay in ordinary files; SQLite stores their
paths, checksums, and commit status so that a crash can never publish a partial
result.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
import time
import uuid
from typing import Any, Iterable, Iterator

from scheduler import config as config_lib


class StateError(RuntimeError):
  """Raised when a requested state transition is not valid."""


_ACTIVE_VM_STATES = ('planned', 'provisioning', 'preparing', 'ready', 'leased')
_AFTER_LEASE_STATES = ('ready', 'quarantined')

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vms (
  id TEXT PRIMARY KEY,
  region TEXT NOT NULL,
  zone TEXT NOT NULL,
  name TEXT NOT NULL,
  slot INTEGER NOT NULL,
  state TEXT NOT NULL,
  public_ip TEXT,
  internal_ip TEXT,
  ssh_user TEXT,
  private_key_path TEXT,
  machine_type TEXT,
  image TEXT,
  os_type TEXT,
  provider_data TEXT NOT NULL DEFAULT '{}',
  prepared_fingerprint TEXT,
  last_error TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  last_used_at REAL
);
CREATE TABLE IF NOT EXISTS provision_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  vm_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  zone TEXT,
  started_at REAL NOT NULL,
  ended_at REAL,
  success INTEGER NOT NULL DEFAULT 0,
  error TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  workload_name TEXT NOT NULL,
  workload_type TEXT NOT NULL,
  workload_flags_json TEXT NOT NULL,
  repetition INTEGER NOT NULL,
  region_a TEXT NOT NULL,
  region_b TEXT NOT NULL,
  timeout_seconds INTEGER,
  attempt_budget INTEGER,
  state TEXT NOT NULL DEFAULT 'pending',
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  attempt_number INTEGER NOT NULL,
  state TEXT NOT NULL,
  vm_a TEXT NOT NULL,
  vm_b TEXT NOT NULL,
  lease_token TEXT NOT NULL,
  started_at REAL NOT NULL,
  ended_at REAL,
  error TEXT,
  result_path TEXT,
  result_sha256 TEXT,
  result_samples INTEGER,
  result_committed INTEGER NOT NULL DEFAULT 0,
  UNIQUE(job_id, attempt_number)
);
CREATE TABLE IF NOT EXISTS leases (
  vm_id TEXT PRIMARY KEY,
  job_attempt_id INTEGER NOT NULL,
  token TEXT NOT NULL,
  expires_at REAL NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_job ON job_attempts(job_id);
CREATE INDEX IF NOT EXISTS idx_attempts_state ON job_attempts(state);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_running_attempt
  ON job_attempts(job_id) WHERE state = 'running';
"""


def _now() -> float:
  return time.time()


def _slug(value: str, max_length: int = 24) -> str:
  value = re.sub(r'[^a-z0-9-]+', '-', value.lower()).strip('-')
  return (value or 'run')[:max_length].rstrip('-')


class Store:
  """Thread-safe SQLite state store for one run directory."""

  def __init__(self, path: str):
    self.path = path
    self._lock = threading.RLock()
    self._conn = sqlite3.connect(
        path, timeout=30.0, check_same_thread=False, isolation_level=None
    )
    self._conn.row_factory = sqlite3.Row
    with self._lock:
      self._conn.execute('PRAGMA journal_mode=WAL')
      self._conn.execute('PRAGMA synchronous=FULL')
      self._conn.execute('PRAGMA foreign_keys=ON')
      self._conn.executescript(_SCHEMA)
      columns = {
          row['name']
          for row in self._conn.execute('PRAGMA table_info(jobs)').fetchall()
      }
      if 'attempt_budget' not in columns:
        self._conn.execute('ALTER TABLE jobs ADD COLUMN attempt_budget INTEGER')

  def close(self) -> None:
    with self._lock:
      self._conn.close()

  @contextlib.contextmanager
  def _write(self) -> Iterator[sqlite3.Connection]:
    with self._lock:
      self._conn.execute('BEGIN IMMEDIATE')
      try:
        yield self._conn
      except BaseException:
        self._conn.execute('ROLLBACK')
        raise
      else:
        self._conn.execute('COMMIT')

  def _query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
    with self._lock:
      return [dict(row) for row in self._conn.execute(sql, tuple(params))]

  def _one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
    rows = self._query(sql, params)
    return rows[0] if rows else None

  # Metadata and initialization -------------------------------------------------

  def get_meta(self, key: str, default: str | None = None) -> str | None:
    row = self._one('SELECT value FROM meta WHERE key = ?', (key,))
    return row['value'] if row else default

  def initialize(
      self, run_id: str, config: config_lib.Config, jobs: list[dict]
  ) -> None:
    with self._write() as conn:
      existing = conn.execute(
          "SELECT value FROM meta WHERE key = 'config_sha256'"
      ).fetchone()
      if existing:
        if existing['value'] != config.sha256():
          raise StateError(
              'run directory was initialized with a different configuration'
          )
        return
      now = _now()
      conn.executemany(
          'INSERT INTO meta(key, value) VALUES (?, ?)',
          [
              ('schema_version', '1'),
              ('run_id', run_id),
              ('config_sha256', config.sha256()),
              ('config_json', config.canonical_json()),
              ('created_at', str(now)),
          ],
      )
      conn.executemany(
          """
          INSERT OR IGNORE INTO jobs(
            id, workload_name, workload_type, workload_flags_json,
            repetition, region_a, region_b, timeout_seconds,
            attempt_budget, state, created_at
          ) VALUES (
            :id, :workload_name, :workload_type, :workload_flags_json,
            :repetition, :region_a, :region_b, :timeout_seconds,
            :attempt_budget, 'pending', :created_at
          )
          """,
          [
              {
                  **job,
                  'created_at': now,
                  'attempt_budget': config.scheduler.max_attempts,
              }
              for job in jobs
          ],
      )

  def ensure_job_budgets(self, max_attempts: int) -> None:
    """Backfills attempt budgets for runs created by older schema versions."""
    with self._write() as conn:
      conn.execute(
          'UPDATE jobs SET attempt_budget = ? WHERE attempt_budget IS NULL',
          (max_attempts,),
      )

  # Virtual machines ------------------------------------------------------------

  def _new_vm_name(self, run_id: str, region: str) -> str:
    # GCE names are limited to 63 characters and globally unique within a zone.
    prefix = f'sched-{_slug(run_id, 10)}-{_slug(region, 22)}-'
    suffix = uuid.uuid4().hex[:8]
    return (prefix[: 63 - len(suffix)] + suffix).strip('-')

  def ensure_vm_slots(self, run_id: str, config: config_lib.Config) -> list[dict]:
    """Adds planned VM rows until each region has its requested active count."""
    created: list[dict] = []
    now = _now()
    with self._write() as conn:
      for region in config.regions:
        placeholders = ','.join('?' for _ in _ACTIVE_VM_STATES)
        rows = conn.execute(
            f'SELECT slot FROM vms WHERE region = ? AND state IN ({placeholders})',
            (region.region, *_ACTIVE_VM_STATES),
        ).fetchall()
        active = len(rows)
        next_slot = max([row['slot'] for row in rows], default=0) + 1
        # Even after quarantine/deletion, never reuse a slot number in a name.
        max_row = conn.execute(
            'SELECT COALESCE(MAX(slot), 0) AS slot FROM vms WHERE region = ?',
            (region.region,),
        ).fetchone()
        next_slot = max(next_slot, int(max_row['slot']) + 1)
        for offset in range(region.vm_count - active):
          slot = next_slot + offset
          zone = region.zones[(slot - 1) % len(region.zones)]
          vm_id = uuid.uuid4().hex
          name = self._new_vm_name(run_id, region.region)
          row = {
              'id': vm_id,
              'region': region.region,
              'zone': zone,
              'name': name,
              'slot': slot,
              'state': 'planned',
              'ssh_user': config.gcp.ssh_user,
              'machine_type': config.gcp.machine_type,
              'os_type': config.gcp.os_type,
              'created_at': now,
              'updated_at': now,
          }
          conn.execute(
              """
              INSERT INTO vms(
                id, region, zone, name, slot, state, ssh_user, machine_type,
                os_type, provider_data, created_at, updated_at
              ) VALUES (
                :id, :region, :zone, :name, :slot, :state, :ssh_user,
                :machine_type, :os_type, '{}', :created_at, :updated_at
              )
              """,
              row,
          )
          created.append(row)
    return created

  def list_vms(
      self, states: Iterable[str] | None = None, region: str | None = None
  ) -> list[dict]:
    clauses = []
    params: list[Any] = []
    if states is not None:
      states = tuple(states)
      if not states:
        return []
      clauses.append('state IN (%s)' % ','.join('?' for _ in states))
      params.extend(states)
    if region is not None:
      clauses.append('region = ?')
      params.append(region)
    where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
    return self._query(f'SELECT * FROM vms {where} ORDER BY region, slot, id', params)

  def get_vm(self, vm_id: str) -> dict | None:
    return self._one('SELECT * FROM vms WHERE id = ?', (vm_id,))

  def vm_state_counts(self, region: str | None = None) -> dict[str, int]:
    if region is None:
      rows = self._query(
          'SELECT state, COUNT(*) AS count FROM vms GROUP BY state'
      )
    else:
      rows = self._query(
          'SELECT state, COUNT(*) AS count FROM vms WHERE region = ? GROUP BY state',
          (region,),
      )
    return {row['state']: row['count'] for row in rows}

  def transition_vm(
      self,
      vm_id: str,
      expected_states: Iterable[str],
      new_state: str,
      **fields: Any,
  ) -> bool:
    expected_states = tuple(expected_states)
    allowed = {
        'zone', 'public_ip', 'internal_ip', 'private_key_path',
        'provider_data', 'prepared_fingerprint', 'last_error',
        'last_used_at', 'image',
    }
    unknown = set(fields) - allowed
    if unknown:
      raise StateError(f'cannot update VM fields: {sorted(unknown)}')
    updates = ['state = ?', 'updated_at = ?']
    params: list[Any] = [new_state, _now()]
    for key, value in fields.items():
      if key == 'provider_data' and not isinstance(value, str):
        value = json.dumps(value, sort_keys=True)
      updates.append(f'{key} = ?')
      params.append(value)
    where = 'id = ? AND state IN (%s)' % ','.join(
        '?' for _ in expected_states
    )
    params.extend([vm_id, *expected_states])
    with self._write() as conn:
      cursor = conn.execute(
          f'UPDATE vms SET {", ".join(updates)} WHERE {where}', params
      )
      return cursor.rowcount == 1

  def record_provision_attempt(
      self,
      vm_id: str,
      attempt: int,
      zone: str,
      started_at: float,
      ended_at: float,
      success: bool,
      error: str | None,
  ) -> None:
    with self._write() as conn:
      conn.execute(
          """
          INSERT INTO provision_attempts(
            vm_id, attempt, zone, started_at, ended_at, success, error
          ) VALUES (?, ?, ?, ?, ?, ?, ?)
          """,
          (vm_id, attempt, zone, started_at, ended_at, int(success), error),
      )

  # Jobs, leases, and attempts --------------------------------------------------

  def job_state_counts(self) -> dict[str, int]:
    rows = self._query('SELECT state, COUNT(*) AS count FROM jobs GROUP BY state')
    return {row['state']: row['count'] for row in rows}

  def list_jobs(self, states: Iterable[str] | None = None) -> list[dict]:
    if states is None:
      return self._query('SELECT * FROM jobs ORDER BY created_at, id')
    states = tuple(states)
    if not states:
      return []
    return self._query(
        'SELECT * FROM jobs WHERE state IN (%s) ORDER BY created_at, id'
        % ','.join('?' for _ in states),
        states,
    )

  def get_job(self, job_id: str) -> dict | None:
    return self._one('SELECT * FROM jobs WHERE id = ?', (job_id,))

  def attempt_counts(self) -> dict[str, int]:
    rows = self._query(
        'SELECT state, COUNT(*) AS count FROM job_attempts GROUP BY state'
    )
    return {row['state']: row['count'] for row in rows}

  def active_attempts(self) -> list[dict]:
    return self._query(
        """
        SELECT ja.id, ja.job_id, j.region_a, j.region_b
        FROM job_attempts ja JOIN jobs j ON j.id = ja.job_id
        WHERE ja.state = 'running'
        """
    )

  def _claims_allowed(
      self,
      job: dict,
      active: list[dict],
      limits: config_lib.SchedulerConfig,
  ) -> bool:
    if len(active) >= limits.max_parallel_jobs:
      return False
    for region in (job['region_a'], job['region_b']):
      count = sum(
          1 for a in active if region in (a['region_a'], a['region_b'])
      )
      # A same-region job counts twice, hence <=; inter-region jobs are the
      # normal case and count once for each endpoint.
      if count >= limits.max_jobs_per_region:
        return False
    for rule in limits.concurrency_rules:
      set_a, set_b = set(rule.regions_a), set(rule.regions_b)
      a, b = job['region_a'], job['region_b']
      matches = (a in set_a and b in set_b) or (a in set_b and b in set_a)
      if not matches:
        continue
      count = 0
      for entry in active:
        x, y = entry['region_a'], entry['region_b']
        if ((x in set_a and y in set_b) or
            (x in set_b and y in set_a)):
          count += 1
      if count >= rule.max_concurrent:
        return False
    return True

  def claim_job(
      self,
      limits: config_lib.SchedulerConfig,
      required_fingerprint: str,
  ) -> dict | None:
    """Atomically leases two ready VMs and creates a running attempt."""
    now = _now()
    with self._write() as conn:
      active = [
          dict(row)
          for row in conn.execute(
              """
              SELECT ja.id, ja.job_id, j.region_a, j.region_b
              FROM job_attempts ja JOIN jobs j ON j.id = ja.job_id
              WHERE ja.state = 'running'
              """
          ).fetchall()
      ]
      ready_rows = conn.execute(
          """
          SELECT v.* FROM vms v
          LEFT JOIN leases l ON l.vm_id = v.id
          WHERE v.state = 'ready' AND l.vm_id IS NULL
            AND v.prepared_fingerprint = ?
          ORDER BY COALESCE(v.last_used_at, 0), v.id
          """,
          (required_fingerprint,),
      ).fetchall()
      available: dict[str, list[dict]] = {}
      for row in ready_rows:
        available.setdefault(row['region'], []).append(dict(row))
      if len(available) < 1:
        return None

      pending = conn.execute(
          """
          SELECT j.*,
                 (SELECT COUNT(*) FROM job_attempts a WHERE a.job_id = j.id)
                   AS attempt_count
          FROM jobs j
          WHERE j.state = 'pending'
            AND NOT EXISTS (
              SELECT 1 FROM job_attempts active
              WHERE active.job_id = j.id AND active.state = 'running'
            )
          ORDER BY j.created_at, j.id
          """
      ).fetchall()
      candidate = None
      chosen: tuple[dict, dict] | None = None
      for row in pending:
        job = dict(row)
        budget = job.get('attempt_budget') or limits.max_attempts
        if job['attempt_count'] >= budget:
          conn.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (job['id'],))
          continue
        if not self._claims_allowed(job, active, limits):
          continue
        a_list = available.get(job['region_a'], [])
        b_list = available.get(job['region_b'], [])
        if job['region_a'] == job['region_b']:
          if len(a_list) < 2:
            continue
          pair = (a_list[0], a_list[1])
        else:
          if not a_list or not b_list:
            continue
          pair = (a_list[0], b_list[0])
        candidate = job
        chosen = pair
        break
      if candidate is None or chosen is None:
        return None
      vm_a, vm_b = chosen
      token = uuid.uuid4().hex
      attempt_number = candidate['attempt_count'] + 1
      cursor = conn.execute(
          """
          INSERT INTO job_attempts(
            job_id, attempt_number, state, vm_a, vm_b, lease_token, started_at
          ) VALUES (?, ?, 'running', ?, ?, ?, ?)
          """,
          (
              candidate['id'], attempt_number, vm_a['id'], vm_b['id'], token, now
          ),
      )
      attempt_id = cursor.lastrowid
      expires = now + limits.job_timeout_seconds + 120
      for vm in (vm_a, vm_b):
        updated = conn.execute(
            "UPDATE vms SET state = 'leased', updated_at = ? "
            "WHERE id = ? AND state = 'ready'",
            (now, vm['id']),
        )
        if updated.rowcount != 1:
          raise StateError(f'VM {vm["id"]} changed while being leased')
        conn.execute(
            'INSERT INTO leases(vm_id, job_attempt_id, token, expires_at, created_at) '
            'VALUES (?, ?, ?, ?, ?)',
            (vm['id'], attempt_id, token, expires, now),
        )
      return {
          'attempt_id': attempt_id,
          'attempt_number': attempt_number,
          'lease_token': token,
          'job': candidate,
          'vm_a': vm_a,
          'vm_b': vm_b,
      }

  def finish_attempt(
      self,
      attempt_id: int,
      success: bool,
      *,
      result_path: str | None = None,
      result_sha256: str | None = None,
      result_samples: int | None = None,
      error: str | None = None,
      vms_clean: bool = False,
      max_attempts: int = 2,
  ) -> None:
    """Commits a successful result or records a failure and releases leases."""
    now = _now()
    with self._write() as conn:
      attempt = conn.execute(
          'SELECT * FROM job_attempts WHERE id = ?', (attempt_id,)
      ).fetchone()
      if not attempt:
        raise StateError(f'unknown attempt {attempt_id}')
      if attempt['state'] != 'running':
        raise StateError(f'attempt {attempt_id} is already finished')
      job = conn.execute(
          'SELECT * FROM jobs WHERE id = ?', (attempt['job_id'],)
      ).fetchone()
      if success:
        conn.execute(
            """
            UPDATE job_attempts
            SET state = 'succeeded', ended_at = ?, error = NULL,
                result_path = ?, result_sha256 = ?, result_samples = ?,
                result_committed = 1
            WHERE id = ?
            """,
            (
                now, result_path, result_sha256, result_samples, attempt_id
            ),
        )
        conn.execute(
            "UPDATE jobs SET state = 'succeeded' WHERE id = ?",
            (attempt['job_id'],),
        )
        next_vm_state = 'ready' if vms_clean else 'quarantined'
        vm_error = None if vms_clean else 'VM health was not confirmed after job'
      else:
        conn.execute(
            """
            UPDATE job_attempts
            SET state = 'failed', ended_at = ?, error = ?,
                result_committed = 0
            WHERE id = ?
            """,
            (now, error, attempt_id),
        )
        attempts = conn.execute(
            'SELECT COUNT(*) AS count FROM job_attempts WHERE job_id = ?',
            (attempt['job_id'],),
        ).fetchone()['count']
        # The caller's retry limit is enforced in claim_job too.  Marking the
        # job failed here makes the terminal state visible immediately.
        budget = job['attempt_budget'] or max_attempts
        job_state = 'failed' if attempts >= budget else 'pending'
        conn.execute('UPDATE jobs SET state = ? WHERE id = ?', (job_state, attempt['job_id']))
        next_vm_state = 'quarantined'
        vm_error = ('job failed; VM quarantined: ' + (error or 'unknown error'))[:2000]
      conn.execute(
          'DELETE FROM leases WHERE job_attempt_id = ?', (attempt_id,)
      )
      for vm_id in (attempt['vm_a'], attempt['vm_b']):
        conn.execute(
            """
            UPDATE vms SET state = ?, updated_at = ?, last_used_at = ?,
                           last_error = ?
            WHERE id = ?
            """,
            (next_vm_state, now, now, vm_error, vm_id),
        )
      _ = job  # Kept for clarity/debugging; job state is updated above.

  # Recovery, preparation, and teardown ----------------------------------------

  def recover(self) -> dict[str, int]:
    """Makes in-flight work safe after a controller crash."""
    now = _now()
    with self._write() as conn:
      lost = conn.execute(
          "SELECT id, job_id FROM job_attempts WHERE state = 'running'"
      ).fetchall()
      for row in lost:
        conn.execute(
            "UPDATE job_attempts SET state = 'lost', ended_at = ?, "
            "error = 'controller stopped while job was running', "
            "result_committed = 0 WHERE id = ?",
            (now, row['id']),
        )
      leases = conn.execute('SELECT vm_id FROM leases').fetchall()
      conn.execute('DELETE FROM leases')
      for row in leases:
        conn.execute(
            "UPDATE vms SET state = 'quarantined', updated_at = ?, last_error = ? "
            "WHERE id = ?",
            (now, 'lease was active during controller recovery', row['vm_id']),
        )
      # A provisioning or preparation operation may have left remote state that
      # cannot be trusted.  Quarantine it; destroy or provision will remove it.
      for state, reason in (
          ('provisioning', 'controller stopped while provisioning VM'),
          ('preparing', 'controller stopped while preparing VM'),
          ('leased', 'leased VM had no live attempt after recovery'),
      ):
        conn.execute(
            "UPDATE vms SET state = 'quarantined', updated_at = ?, last_error = ? "
            "WHERE state = ?",
            (now, reason, state),
        )
      # Jobs whose attempts are exhausted become terminal.  A limit change is
      # not allowed within a run, so the configured maximum is in the config.
      config_row = conn.execute(
          "SELECT value FROM meta WHERE key = 'config_json'"
      ).fetchone()
      max_attempts = 2
      if config_row:
        raw = json.loads(config_row['value'])
        max_attempts = raw['scheduler']['max_attempts']
      for job in conn.execute(
          "SELECT id, attempt_budget, "
          "(SELECT COUNT(*) FROM job_attempts a WHERE a.job_id = jobs.id) "
          "AS count FROM jobs WHERE state = 'pending'"
      ).fetchall():
        budget = job['attempt_budget'] or max_attempts
        if job['count'] >= budget:
          conn.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (job['id'],))
      return {'lost_attempts': len(lost), 'released_leases': len(leases)}

  def retry_failed_jobs(self, fresh_attempts: int) -> int:
    """Reopens terminal jobs with a fresh attempt budget, keeping history."""
    with self._write() as conn:
      rows = conn.execute(
          "SELECT id, "
          "(SELECT COUNT(*) FROM job_attempts a WHERE a.job_id = jobs.id) "
          "AS count FROM jobs WHERE state = 'failed'"
      ).fetchall()
      for row in rows:
        conn.execute(
            "UPDATE jobs SET state = 'pending', attempt_budget = ? WHERE id = ?",
            (row['count'] + fresh_attempts, row['id']),
        )
      return len(rows)

  def mark_preparing(self, vm_id: str) -> bool:
    return self.transition_vm(vm_id, ('ready',), 'preparing')

  def finish_preparation(
      self, vm_id: str, fingerprint: str, error: str | None = None
  ) -> None:
    if error is None:
      ok = self.transition_vm(
          vm_id,
          ('preparing',),
          'ready',
          prepared_fingerprint=fingerprint,
          last_error=None,
      )
    else:
      ok = self.transition_vm(
          vm_id, ('preparing',), 'quarantined', last_error=error[:2000]
      )
    if not ok:
      current = self.get_vm(vm_id)
      raise StateError(
          f'VM {vm_id} changed state during preparation: '
          f'{current["state"] if current else "missing"}'
      )

  def mark_deleted(self, vm_id: str) -> None:
    with self._write() as conn:
      conn.execute(
          "UPDATE vms SET state = 'deleted', updated_at = ?, last_error = NULL "
          "WHERE id = ?",
          (_now(), vm_id),
      )

  # Result selection ------------------------------------------------------------

  def committed_attempts(self) -> list[dict]:
    return self._query(
        """
        SELECT ja.id AS attempt_id, ja.attempt_number, ja.vm_a, ja.vm_b,
               ja.result_path, ja.result_sha256, ja.result_samples,
               j.id AS job_id, j.workload_name, j.workload_type,
               j.workload_flags_json, j.repetition, j.region_a, j.region_b
        FROM job_attempts ja JOIN jobs j ON j.id = ja.job_id
        WHERE ja.state = 'succeeded' AND ja.result_committed = 1
          AND ja.id = (
            SELECT MIN(keep.id) FROM job_attempts keep
            WHERE keep.job_id = ja.job_id
              AND keep.state = 'succeeded'
              AND keep.result_committed = 1
          )
        ORDER BY j.created_at, j.id
        """
    )

  def attempts_for_job(self, job_id: str) -> list[dict]:
    return self._query(
        'SELECT * FROM job_attempts WHERE job_id = ? ORDER BY attempt_number',
        (job_id,),
    )

  def all_attempts(self) -> list[dict]:
    return self._query(
        """
        SELECT ja.*, j.workload_name, j.workload_type, j.repetition,
               j.region_a, j.region_b
        FROM job_attempts ja JOIN jobs j ON j.id = ja.job_id
        ORDER BY ja.started_at, ja.id
        """
    )
