# Resumable multi-region benchmark scheduler

This directory contains an orchestration layer for running ping and netperf
between many regions without putting every region in one PKB benchmark run.
PKB still supplies the VM access layer and the benchmark implementations, but
capacity provisioning, preparation, scheduling, result publication, and
teardown have separate durable lifecycles.

The design has four properties that the `ping_scheduler` and
`netperf_scheduler` benchmarks do not have:

* Provisioning failures are isolated to one VM slot. A region with no capacity
  leaves only its pairs pending; every other pair can still run.
* Each VM is prepared once for a pool lifetime. Jobs call the existing `Run()`
  functions rather than copying their implementation.
* A VM holds an exclusive lease for an entire job. A failed or uncertain job
  quarantines its VMs instead of returning them to the pool.
* Results are first committed locally and selected once per job. One
  `bq load` invocation loads one combined file into one per-run table.

## Prerequisites

* Python with the repository's PKB dependencies installed (notably `absl-py`,
  `PyYAML`, and the dependencies imported by the ping and netperf benchmarks).
* `gcloud` authenticated for the target project and allowed to create/delete
  Compute Engine instances, networks, subnets, and firewall rules.
* Direct SSH from the controller machine to each VM's external IP on port 22.
  The controller must be in `gcp.ssh_source_ranges`. The current provider does
  not use IAP tunnelling or a bastion.
* `ssh-keygen` on the controller.

The GCP adapter creates a dedicated VPC, one subnet per configured region, an
ICMP/TCP/UDP firewall rule for pool members, and an SSH firewall rule. It
creates one external and one internal IP per VM. A run owns these resources;
`destroy` deletes them, including one explicitly named by
`gcp.network_name`.

## Workflow

All state and results live under one run directory:

```sh
python -m scheduler --run-dir runs/example --config scheduler/example.yaml init
python -m scheduler --run-dir runs/example provision
python -m scheduler --run-dir runs/example prepare
python -m scheduler --run-dir runs/example run
python -m scheduler --run-dir runs/example status
python -m scheduler --run-dir runs/example collect
python -m scheduler --run-dir runs/example publish
python -m scheduler --run-dir runs/example destroy
```

A new run snapshots its configuration in `config.json`. Later commands read
that snapshot; passing a different `--config` is rejected. A mutating command
holds a lock so two controller processes cannot use the same run at once.

### Provision

`provision` creates the shared network once, then attempts every missing VM
slot independently. A capacity failure retries with backoff and, for an
unambiguous failure such as stockout, rotates through the configured zones.
An ambiguous timeout stays in the same zone so a possibly-created instance can
be found and adopted rather than leaked.

Each successful VM becomes `ready` immediately. Quarantined and failed VMs are
deleted before replacements are added. If a region is still unavailable, its
jobs remain pending and exit status is not treated as a fatal error.

### Prepare

`prepare` prepares each `ready`, unprepared VM in its own worker process. The
local/base firewall already permits pool traffic, so preparation installs
netperf, uploads the upstream client script, and starts netserver with enough
ports for the largest configured stream count. It does this once, not once
per pair. Ping needs no per-VM installation beyond the firewall rule.

The worker uses the per-VM helpers already present in
`perfkitbenchmarker/linux_benchmarks/netperf_benchmark.py`. It does not edit
or copy that benchmark. If an upstream change renames those helpers or changes
a benchmark's flags, only `scheduler/pkb_adapter.py` needs updating. Worker
integration tests/manual checks are therefore part of a PKB upgrade.

If preparation fails, that VM is quarantined. Running `provision` again deletes
it and adds a replacement; running `prepare` again prepares only the new VMs.

### Run

`run` builds jobs from configured regions, workloads, and repetitions. A job
is an unordered region pair plus a workload configuration and repetition; its
successful result covers both directions between the two leased VMs.

For each job the controller atomically leases two ready, prepared VMs, then
launches `python -m scheduler.worker` in a separate process. The worker sets
that job's PKB flags and calls the existing `ping.Run()` or `netperf.Run()` on
a synthetic two-VM benchmark spec. Netperf runs both VM orderings. Process
isolation matters because PKB flags are process-global and jobs may have
different durations or stream counts.

The lease covers the whole job. Concurrency is bounded by
`scheduler.max_parallel_jobs`, `scheduler.max_jobs_per_region`, and optional
`concurrency_rules`. A successful result is validated and committed before its
VMs return to `ready`. Any job failure, timeout, or bad health check quarantines
both VMs. A retry therefore needs replacement capacity; it never reuses a VM
that may still be running a timed-out benchmark.

When no runnable job remains, `run` exits. Pending jobs usually mean a region
has no usable VMs or all attempts failed. Rerun `provision`, `prepare`, and
`run` to top up and continue. `--deadline-seconds` stops launching new work at
a wall-clock limit and lets already-running jobs finish.

### Results and publishing

Each successful worker atomically writes a result file under
`results/attempts/`. The controller records its checksum and sample count in
`state.sqlite3`. Failed and lost attempts are never marked committed.

`collect` verifies committed files and writes:

* `results/combined.jsonl`: one row per sample, with run/job/attempt, workload,
  repetition, region pair, VM IDs, value/unit/timestamp, and JSON-encoded
  upstream metadata.
* `results/schema.json`: the BigQuery schema for that file.
* `results/manifest.json`: committed/total jobs, incomplete jobs, and regions
  with no usable capacity.

`publish` calls `collect`, then executes exactly one `bq load` into
`<project>:<dataset>.<table_prefix>_<run_id>` with `--replace`. A retry after a
failed load replaces that run's table rather than duplicating rows. Empty runs
still produce a valid empty combined file and manifest.

### Destroy and recovery

`destroy` deletes each VM independently. It deletes the network only after all
VM deletions succeed; rerun it to retry failures. It is safe to run after a
partial provision and does not depend on benchmark results.

State is in SQLite with write-ahead logging. At the start of a mutating
command, incomplete provisioning/preparation is quarantined, running jobs are
marked `lost` (not committed), and their VMs are quarantined. Results already
committed remain valid. A quarantined VM is only reused after deletion and
replacement, because a killed worker may have left a remote process running.

## Configuration notes

`scheduler/example.yaml` is a complete example. Region zones must belong to
the region, and at least two regions are required. Workload `flags` are passed
directly to the corresponding PKB benchmark; for example
`netperf_benchmarks`, `netperf_test_length`, and `netperf_num_streams` are the
upstream netperf flag names. `ip_addresses` is the common PKB network flag.

The default `ip_addresses` in PKB is `INTERNAL`, which works because all pool
VMs share the run's VPC. External-address tests also need a controller/VM
topology where PKB's reachability checks pass.

The GCP adapter currently requires a standard image with a normal remote user
and direct SSH; it is tested with Ubuntu 24.04 in the example. Container
Optimized OS host-firewall setup is not handled separately from the VPC rule.
The provider is behind the `Provisioner` protocol, but only GCP is implemented.

## Testing without creating infrastructure

Core lifecycle, lease, failure, retry, collection, and publication behavior is
tested with a fake provisioner and fake worker:

```sh
python -m unittest discover -s scheduler/tests -v
```

A real end-to-end check is required after installing PKB dependencies and
before using this at scale. Start with two regions, one VM each, one ping
repetition, and then one short netperf run. Verify `prepare` succeeds once per
VM, `collect` has one committed job per pair, and `destroy` removes all
instances/network resources. No real GCP run was performed as part of adding
this code.
