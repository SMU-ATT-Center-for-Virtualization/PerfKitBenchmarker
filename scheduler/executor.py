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
"""Isolated execution of preparation and benchmark jobs.

Every operation happens in its own Python process.  This is important because
PKB benchmarks use process-global flags: two concurrent netperf jobs with
different durations or stream counts cannot safely share an interpreter.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass
class WorkerResult:
  success: bool
  error: str | None = None
  # True only when the worker confirmed that VMs can safely be reused.
  vms_clean: bool = False


class WorkerExecutor(Protocol):
  def prepare(self, request: dict, timeout: float) -> WorkerResult:
    ...

  def run(self, request: dict, timeout: float) -> WorkerResult:
    ...


class SubprocessWorker:
  """Runs scheduler.worker in a separate process with a hard timeout."""

  def __init__(self, run_dir: str):
    self.run_dir = Path(run_dir)
    self.requests_dir = self.run_dir / 'requests'
    self.logs_dir = self.run_dir / 'logs'
    self.requests_dir.mkdir(parents=True, exist_ok=True)
    self.logs_dir.mkdir(parents=True, exist_ok=True)

  def _invoke(
      self,
      action: str,
      request: dict,
      timeout: float,
      label: str,
  ) -> WorkerResult:
    request = dict(request, action=action)
    token = f'{label}-{uuid.uuid4().hex[:8]}'
    request_path = self.requests_dir / f'{token}.json'
    status_path = self.requests_dir / f'{token}.status.json'
    stdout_path = self.logs_dir / f'{token}.out'
    stderr_path = self.logs_dir / f'{token}.err'
    tmp = request_path.with_suffix('.tmp')
    tmp.write_text(json.dumps(request, indent=2, sort_keys=True), encoding='utf-8')
    os.replace(tmp, request_path)

    command = [
        sys.executable, '-m', 'scheduler.worker',
        '--request', str(request_path),
        '--status', str(status_path),
    ]
    env = dict(os.environ)
    repo_root = str(Path(__file__).resolve().parent.parent)
    env['PYTHONPATH'] = (
        repo_root + os.pathsep + env['PYTHONPATH']
        if env.get('PYTHONPATH') else repo_root
    )
    timed_out = False
    returncode = None
    with stdout_path.open('wb') as stdout, stderr_path.open('wb') as stderr:
      proc = subprocess.Popen(
          command,
          cwd=repo_root,
          env=env,
          stdout=stdout,
          stderr=stderr,
          start_new_session=True,
      )
      try:
        returncode = proc.wait(timeout=timeout)
      except subprocess.TimeoutExpired:
        timed_out = True
        try:
          os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
          pass
        try:
          proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
          try:
            os.killpg(proc.pid, signal.SIGKILL)
          except ProcessLookupError:
            pass
          proc.wait()
    if timed_out:
      return WorkerResult(
          success=False,
          error=f'{action} timed out after {timeout}s; see {stderr_path}',
          vms_clean=False,
      )
    status = None
    try:
      status = json.loads(status_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
      pass
    if returncode == 0 and isinstance(status, dict) and status.get('success'):
      return WorkerResult(
          success=True,
          error=None,
          vms_clean=bool(status.get('vms_clean', False)),
      )
    error = None
    if isinstance(status, dict):
      error = status.get('error')
    if not error:
      error = (
          f'{action} worker exited with status {returncode}; '
          f'see {stderr_path}'
      )
    return WorkerResult(success=False, error=str(error), vms_clean=False)

  def prepare(self, request: dict, timeout: float) -> WorkerResult:
    return self._invoke('prepare', request, timeout, 'prepare')

  def run(self, request: dict, timeout: float) -> WorkerResult:
    return self._invoke('run', request, timeout, 'run')
