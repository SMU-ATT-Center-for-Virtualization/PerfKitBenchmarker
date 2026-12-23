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
"""Builds the required job matrix independently of available capacity."""

from __future__ import annotations

import hashlib
import itertools
from dataclasses import dataclass

from scheduler import config as config_lib


@dataclass(frozen=True)
class PlannedJob:
  id: str
  workload_name: str
  workload_type: str
  workload_flags_json: str
  repetition: int
  region_a: str
  region_b: str
  timeout_seconds: int | None = None

  def to_row(self) -> dict:
    return {
        'id': self.id,
        'workload_name': self.workload_name,
        'workload_type': self.workload_type,
        'workload_flags_json': self.workload_flags_json,
        'repetition': self.repetition,
        'region_a': self.region_a,
        'region_b': self.region_b,
        'timeout_seconds': self.timeout_seconds,
    }


def job_id(
    workload: config_lib.WorkloadConfig,
    repetition: int,
    region_a: str,
    region_b: str,
) -> str:
  key = config_lib.canonical_json({
      'workload_name': workload.name,
      'workload_type': workload.type,
      'flags': workload.flags,
      'repetition': repetition,
      'region_a': region_a,
      'region_b': region_b,
  })
  return hashlib.sha256(key.encode('utf-8')).hexdigest()[:20]


def build_jobs(config: config_lib.Config) -> list[PlannedJob]:
  """Returns one job per region pair, workload, and repetition.

  A job executes both directions between two VMs.  This matches the public
  entry points of PKB's ping benchmark and avoids splitting one comparison
  across separate leases with different VMs.
  """
  regions = sorted(region.region for region in config.regions)
  jobs = []
  for workload in config.workloads:
    flags_json = config_lib.canonical_json(workload.flags)
    for repetition in range(1, workload.repetitions + 1):
      for region_a, region_b in itertools.combinations(regions, 2):
        jobs.append(
            PlannedJob(
                id=job_id(workload, repetition, region_a, region_b),
                workload_name=workload.name,
                workload_type=workload.type,
                workload_flags_json=flags_json,
                repetition=repetition,
                region_a=region_a,
                region_b=region_b,
                timeout_seconds=workload.timeout_seconds,
            )
        )
  return jobs
