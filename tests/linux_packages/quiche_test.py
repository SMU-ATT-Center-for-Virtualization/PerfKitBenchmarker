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
"""Tests for perfkitbenchmarker.linux_packages.quiche."""

from unittest import mock

from absl import flags
from absl.testing import absltest
from perfkitbenchmarker.linux_packages import quiche

FLAGS = flags.FLAGS
FLAGS.mark_as_parsed()


class QuichePackageTest(absltest.TestCase):

  def setUp(self):
    super().setUp()
    self.vm = mock.MagicMock()
    self.vm.name = 'server'

  def testPinnedVersionsAndPaths(self):
    self.assertEqual(
        quiche.QUICHE_COMMIT, '18c2e90425b9a4b879abf3edd4ae811cd2bd2a15'
    )
    self.assertEqual(quiche.BAZEL_VERSION, '8.2.1')
    self.assertEqual(quiche.GetPath(), quiche.QUICHE_BENCH_PATH)
    self.assertTrue(quiche.QUICHE_BENCH_PATH.endswith('/quic_bench'))

  def testAptInstallBuildsPinnedHarness(self):
    quiche.AptInstall(self.vm)
    self.vm.InstallPackages.assert_called_once()
    pkgs = self.vm.InstallPackages.call_args.args[0]
    for package in ('clang', 'lld', 'libicu-dev', 'git', 'curl', 'openssl'):
      self.assertIn(package, pkgs)
    pushed = [c.args for c in self.vm.PushDataFile.call_args_list]
    self.assertLen(pushed, 3)
    self.assertIn(
        ('quic_bench/quic_bench.cc', quiche.QUICHE_SRC_DIR + '/quic_bench.cc'),
        pushed,
    )
    build_cmd = self.vm.RemoteCommand.call_args_list[-1].args[0]
    self.assertIn(f'QUICHE_COMMIT={quiche.QUICHE_COMMIT}', build_cmd)
    self.assertIn(f'BAZEL_VERSION={quiche.BAZEL_VERSION}', build_cmd)
    self.assertIn(f'QUICHE_BENCH_WORK_DIR={quiche.QUICHE_BENCH_DIR}', build_cmd)
    self.assertIn(f'BAZEL_BIN={quiche.QUICHE_BENCH_DIR}/bazel-8.2.1', build_cmd)
    self.assertIn(quiche.QUICHE_BENCH_PATH, build_cmd)
    self.assertEqual(
        self.vm.RemoteCommand.call_args_list[-1].kwargs.get('timeout'), 3600
    )

  def testPrepareClientVm(self):
    quiche.PrepareClientVM(self.vm)
    self.vm.InstallPackages.assert_called_once_with('libicu-dev')
    cmds = [c.args[0] for c in self.vm.RemoteCommand.call_args_list]
    self.assertTrue(any('mkdir -p' in cmd for cmd in cmds))
    self.assertTrue(any('chown -R' in cmd for cmd in cmds))

  def testYumInstall(self):
    quiche.YumInstall(self.vm)
    pkgs = self.vm.InstallPackages.call_args.args[0]
    self.assertIn('libicu-devel', pkgs)

  def testUninstall(self):
    quiche.Uninstall(self.vm)
    self.vm.RemoteCommand.assert_called_once()
    self.assertIn('rm -rf', self.vm.RemoteCommand.call_args.args[0])


if __name__ == '__main__':
  absltest.main()
