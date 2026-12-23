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
"""Entry point for one preparation or benchmark operation."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import traceback
from pathlib import Path


def _write_json_atomic(path: Path, value: dict) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_name(path.name + '.tmp')
  with tmp.open('w', encoding='utf-8') as handle:
    json.dump(value, handle, sort_keys=True, indent=2, default=str)
    handle.write('\n')
    handle.flush()
    os.fsync(handle.fileno())
  os.replace(tmp, path)


def execute(request: dict) -> None:
  # Imported lazily so that the scheduler core can be used and tested without
  # installing PKB's full dependency set.
  from scheduler import pkb_adapter

  action = request['action']
  if action == 'prepare':
    pkb_adapter.prepare(request)
  elif action == 'run':
    samples = pkb_adapter.run(request)
    result_path = Path(request['result_path'])
    _write_json_atomic(
        result_path,
        {
            'schema_version': 1,
            'run_id': request['run_id'],
            'job_id': request['job_id'],
            'attempt_id': request['attempt_id'],
            'samples': samples,
        },
    )
  else:
    raise ValueError(f'unknown worker action {action!r}')


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument('--request', required=True)
  parser.add_argument('--status', required=True)
  args = parser.parse_args(argv)
  logging.basicConfig(
      level=logging.INFO,
      format='%(asctime)s %(levelname)s %(name)s: %(message)s',
  )
  status_path = Path(args.status)
  try:
    with open(args.request, encoding='utf-8') as handle:
      request = json.load(handle)
    execute(request)
  except BaseException as exc:  # pylint: disable=broad-except
    traceback.print_exc()
    _write_json_atomic(
        status_path,
        {
            'success': False,
            'error': f'{type(exc).__name__}: {exc}',
            'vms_clean': False,
        },
    )
    return 1
  _write_json_atomic(
      status_path, {'success': True, 'error': None, 'vms_clean': True}
  )
  return 0


if __name__ == '__main__':
  sys.exit(main())
