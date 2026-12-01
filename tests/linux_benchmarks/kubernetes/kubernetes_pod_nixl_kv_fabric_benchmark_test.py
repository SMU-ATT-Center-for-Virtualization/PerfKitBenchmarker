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
"""Tests for the Kubernetes NIXL KV fabric benchmark."""

from unittest import mock

from absl.testing import absltest
from absl.testing import flagsaver
from perfkitbenchmarker import errors
from perfkitbenchmarker import sample
from perfkitbenchmarker.linux_benchmarks import nixl_kv_fabric_common
from perfkitbenchmarker.linux_benchmarks.kubernetes import (
    kubernetes_nixl_common,
)
from perfkitbenchmarker.linux_benchmarks.kubernetes import (
    kubernetes_pod_nixl_kv_fabric_benchmark as benchmark,
)
from tests import pkb_common_test_case


class KubernetesPodNixlKvFabricBenchmarkTestCase(
    pkb_common_test_case.PkbCommonTestCase
):

  def _Case(self) -> nixl_kv_fabric_common.KvBenchCase:
    return nixl_kv_fabric_common.KvBenchCase(
        label='isl4096',
        model='llama_3_1_8b',
        model_config='block-tp1-pp1',
        isl_tokens=4096,
        page_size=16,
        access_pattern='block',
        num_requests=10,
        tp=1,
        pp=1,
        resolved_block_size_bytes=65536,
        resolved_batch_size=2,
        resolved_io_size_bytes=131072,
        resolved_total_buffer_size_bytes=131072,
    )

  def testConfigUsesTwoNodeWorkerPool(self):
    config = benchmark.GetConfig({})
    workers = config['container_cluster']['nodepools']['nixl-workers']
    self.assertEqual(2, workers['vm_count'])
    self.assertEqual('TIER_1', workers['egress_bandwidth_tier'])
    self.assertNotIn('vm_groups', config)

  def testPodManifestUsesAntiAffinityAndPodNetwork(self):
    manifest = benchmark._PodManifest('nixl-k8s')
    self.assertNotIn('hostNetwork: true', manifest)
    self.assertIn('podAntiAffinity', manifest)
    self.assertIn('topologyKey: kubernetes.io/hostname', manifest)
    self.assertIn('name: nixl-target', manifest)
    self.assertIn('name: nixl-initiator', manifest)

  @flagsaver.flagsaver(kubernetes_nixl_pod_host_network=True)
  def testPodManifestSupportsHostNetwork(self):
    manifest = benchmark._PodManifest('nixl-k8s')
    self.assertEqual(2, manifest.count('hostNetwork: true'))
    self.assertIn('dnsPolicy: ClusterFirstWithHostNet', manifest)

  @mock.patch.object(
      kubernetes_nixl_common.kubectl, 'RunKubectlCommand'
  )
  def testNixlPodRemoteCommand(self, mock_run):
    mock_run.return_value = ('ok\n', '', 0)
    pod = kubernetes_nixl_common.NixlPod('nixl-target')

    stdout, stderr = pod.RemoteCommand('echo ok')

    self.assertEqual('ok\n', stdout)
    self.assertEqual('', stderr)
    self.assertEqual(
        ['exec', 'nixl-target', '--', '/bin/bash', '-c', 'echo ok'],
        mock_run.call_args.args[0],
    )

  @mock.patch.object(
      kubernetes_nixl_common.kubectl, 'RunKubectlCommand'
  )
  @mock.patch.object(
      kubernetes_nixl_common.data,
      'ResourcePath',
      return_value='/tmp/model.yaml',
  )
  def testNixlPodPushDataFile(self, mock_path, mock_run):
    del mock_path
    mock_run.return_value = ('', '', 0)
    pod = kubernetes_nixl_common.NixlPod('nixl-target')

    pod.PushDataFile('nixl/model.yaml', '/tmp/data')

    self.assertEqual(
        ['cp', '/tmp/model.yaml', 'nixl-target:/tmp/data/model.yaml'],
        mock_run.call_args.args[0],
    )

  @mock.patch.object(benchmark.background_tasks, 'RunThreaded')
  @mock.patch.object(
      benchmark.kubernetes_commands, 'WaitForResource'
  )
  @mock.patch.object(
      benchmark.kubernetes_commands, 'CreateResource'
  )
  @mock.patch.object(benchmark, '_GetPods')
  def testPrepareCreatesPodsAndRunsPreparation(
      self, mock_get_pods, mock_create, mock_wait, mock_run_threaded
  ):
    target = mock.Mock(
        pod_name='nixl-target',
        node_name='node-a',
        internal_ip='10.0.0.1',
    )
    initiator = mock.Mock(
        pod_name='nixl-initiator',
        node_name='node-b',
        internal_ip='10.0.0.2',
    )
    mock_get_pods.return_value = (target, initiator)
    spec = mock.Mock()
    spec.container_specs = {'nixl_worker': mock.Mock(image='nixl-k8s')}

    benchmark.Prepare(spec)

    mock_create.assert_called_once()
    self.assertEqual(2, mock_wait.call_count)
    self.assertEqual(
        [target, initiator], mock_run_threaded.call_args.args[1]
    )

  @mock.patch.object(
      benchmark.nixl_kv_fabric_common,
      'RunAsioCase',
      return_value=[sample.Sample('nixl_bandwidth_gbps', 1.0, 'GB/s')],
  )
  @mock.patch.object(
      benchmark.nixl_kv_fabric_common, 'GetKvBenchCases'
  )
  @mock.patch.object(benchmark, '_GetMetadata', return_value={'gke': True})
  @mock.patch.object(benchmark, '_GetPods')
  def testRunUsesReadAndWrite(
      self, mock_get_pods, mock_metadata, mock_get_cases, mock_run_case
  ):
    del mock_metadata
    mock_get_pods.return_value = (mock.Mock(), mock.Mock())
    mock_get_cases.return_value = [self._Case()]

    with flagsaver.flagsaver(nixl_op_types=['READ', 'WRITE']):
      samples = benchmark.Run(mock.Mock())

    self.assertLen(samples, 2)
    self.assertEqual(2, mock_run_case.call_count)
    self.assertEqual('READ', mock_run_case.call_args_list[0].args[3])
    self.assertEqual('WRITE', mock_run_case.call_args_list[1].args[3])

  @mock.patch.object(benchmark.kubernetes_commands, 'DeleteResource')
  def testCleanupDeletesPods(self, mock_delete):
    benchmark.Cleanup(mock.Mock())
    self.assertEqual(
        [mock.call('pod/nixl-target'), mock.call('pod/nixl-initiator')],
        mock_delete.call_args_list,
    )

  @flagsaver.flagsaver(gke_enable_dataplane_v2=False)
  def testGetMetadataReportsGkeSettings(self):
    target = mock.Mock(
        pod_name='nixl-target',
        node_name='node-a',
        internal_ip='10.0.0.1',
        mtu=8896,
    )
    initiator = mock.Mock(
        pod_name='nixl-initiator',
        node_name='node-b',
        internal_ip='10.0.0.2',
    )
    nodepool = mock.Mock(
        machine_type='c3-highcpu-44',
        egress_bandwidth_tier='TIER_1',
        compact_placement=True,
    )
    nodepool.name = 'nixl-workers'
    cluster = mock.Mock(
        nodepools={'nixl-workers': nodepool},
        default_nodepool=nodepool,
        enable_network_policy=True,
    )
    cluster.name = 'cluster'
    spec = mock.Mock(
        container_cluster=cluster,
        container_specs={'nixl_worker': mock.Mock(image='nixl-k8s')},
    )

    metadata = benchmark._GetMetadata(spec, target, initiator)

    self.assertEqual('kubernetes_pod', metadata['environment'])
    self.assertEqual('nixl-workers', metadata['gke_nodepool'])
    self.assertEqual(
        'TIER_1', metadata['gke_nodepool_egress_bandwidth_tier']
    )
    self.assertTrue(metadata['gke_nodepool_compact_placement'])
    self.assertEqual(8896, metadata['gke_pod_mtu'])
    self.assertTrue(metadata['gke_enable_dataplane_v2'])
    self.assertFalse(metadata['gke_pod_host_network'])


if __name__ == '__main__':
  absltest.main()
