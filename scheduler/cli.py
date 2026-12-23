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
"""Command-line interface for resumable benchmark pools."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import sys
from pathlib import Path

from scheduler import controller
from scheduler import config as config_lib


@contextlib.contextmanager
def _run_lock(run_dir: str):
  path = Path(run_dir) / '.scheduler.lock'
  path.parent.mkdir(parents=True, exist_ok=True)
  with path.open('w', encoding='utf-8') as handle:
    try:
      fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
      raise RuntimeError(
          f'another scheduler command is already using {run_dir}'
      ) from exc
    yield


def _print(value: dict) -> None:
  print(json.dumps(value, indent=2, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      prog='python -m scheduler',
      description='Resumable multi-region PKB benchmark scheduler',
  )
  parser.add_argument('--run-dir', required=True, help='local run directory')
  parser.add_argument('--config', help='suite configuration (YAML)')
  parser.add_argument('--run-id', help='identifier for a newly initialized run')
  parser.add_argument('-v', '--verbose', action='store_true')
  commands = parser.add_subparsers(dest='command', required=True)
  commands.add_parser('init', help='initialize a run and create its job matrix')
  commands.add_parser('status', help='show durable state without changing it')
  commands.add_parser(
      'provision', help='provision available capacity and replace dead VMs'
  )
  commands.add_parser(
      'prepare', help='prepare every un-prepared usable VM once'
  )
  run = commands.add_parser(
      'run', help='execute all currently runnable pending jobs'
  )
  run.add_argument(
      '--deadline-seconds',
      type=float,
      help='stop launching new jobs after this many seconds',
  )
  commands.add_parser(
      'retry-failed',
      help='reopen failed jobs with a fresh attempt budget after a code fix',
  )
  commands.add_parser('collect', help='validate and combine committed results')
  publish = commands.add_parser(
      'publish', help='collect and execute one BigQuery load'
  )
  publish.add_argument('--table', help='override the per-run destination table')
  commands.add_parser(
      'destroy', help='delete this run\'s VMs and then its network'
  )
  return parser


def main(argv: list[str] | None = None) -> int:
  args = _parser().parse_args(argv)
  logging.basicConfig(
      level=logging.DEBUG if args.verbose else logging.INFO,
      format='%(asctime)s %(levelname)s %(name)s: %(message)s',
  )
  try:
    root = Path(args.run_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with _run_lock(str(root)):
      sched = controller.Scheduler.open(
          str(root), config_path=args.config, run_id=args.run_id
      )
      try:
        if args.command == 'init':
          result = sched.status()
        elif args.command == 'status':
          result = sched.status()
        elif args.command == 'provision':
          result = sched.provision()
        elif args.command == 'prepare':
          result = sched.prepare()
        elif args.command == 'run':
          sched.recover()
          summary = sched.run(deadline_seconds=args.deadline_seconds)
          result = {
              'launched': summary.launched,
              'succeeded': summary.succeeded,
              'failed_attempts': summary.failed_attempts,
              'still_pending': summary.still_pending,
              'timed_out_launching': summary.timed_out_launching,
              'jobs': sched.store.job_state_counts(),
          }
        elif args.command == 'retry-failed':
          result = sched.retry_failed()
        elif args.command == 'collect':
          result = sched.collect()
        elif args.command == 'publish':
          result = sched.publish(table=args.table)
        elif args.command == 'destroy':
          result = sched.destroy()
        else:  # pragma: no cover - argparse enforces this
          raise ValueError(f'unknown command {args.command}')
      finally:
        sched.store.close()
    _print(result)
    if args.command == 'destroy' and (
        result.get('vm_failures') or result.get('environment_error')
    ):
      return 2
    return 0
  except Exception as exc:  # pylint: disable=broad-except
    logging.getLogger(__name__).error('%s', exc)
    return 1


if __name__ == '__main__':
  sys.exit(main())
