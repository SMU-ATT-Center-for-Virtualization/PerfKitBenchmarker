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

"""Module containing QUICHE quic_bench build/install functions."""

import posixpath

from perfkitbenchmarker import linux_packages

QUICHE_COMMIT = '18c2e90425b9a4b879abf3edd4ae811cd2bd2a15'
BAZEL_VERSION = '8.2.1'

# Persistent install/build directory on the server VM.
QUICHE_BENCH_DIR = posixpath.join(linux_packages.INSTALL_DIR, 'quiche_bench')
QUICHE_SRC_DIR = posixpath.join(QUICHE_BENCH_DIR, 'quic_bench_src')
QUICHE_BENCH_PATH = posixpath.join(QUICHE_BENCH_DIR, 'quic_bench')

_SOURCE_FILES = (
    'quic_bench.cc',
    'quic_bench.BUILD.bazel',
    'build_quiche_bench.sh',
)
_APT_BUILD_PACKAGES = (
    'clang lld libicu-dev git curl openssl python3 ca-certificates'
)
_YUM_BUILD_PACKAGES = (
    'clang lld libicu-devel git curl openssl python3 ca-certificates'
)
_RUNTIME_PACKAGES = 'libicu-dev'


def GetPath():
  """Returns the path to the compiled quic_bench binary."""
  return QUICHE_BENCH_PATH


def _PrepareDirectory(vm):
  """Creates and takes ownership of the persistent QUICHE benchmark dir."""
  vm.RemoteCommand(
      f'sudo mkdir -p {QUICHE_SRC_DIR} && '
      f'sudo chown -R $(id -un):$(id -gn) {QUICHE_BENCH_DIR}'
  )


def _PushSource(vm):
  """Pushes the quic_bench harness sources and build script to the VM."""
  for filename in _SOURCE_FILES:
    vm.PushDataFile(
        posixpath.join('quic_bench', filename),
        posixpath.join(QUICHE_SRC_DIR, filename),
    )
  script_path = posixpath.join(QUICHE_SRC_DIR, 'build_quiche_bench.sh')
  vm.RemoteCommand(f'chmod +x {script_path}')


def _Install(vm, packages):
  """Builds the quic_bench harness against pinned QUICHE on the VM."""
  vm.InstallPackages(packages)
  _PrepareDirectory(vm)
  _PushSource(vm)
  script_path = posixpath.join(QUICHE_SRC_DIR, 'build_quiche_bench.sh')
  bazel_path = posixpath.join(QUICHE_BENCH_DIR, f'bazel-{BAZEL_VERSION}')
  vm.RemoteCommand(
      f'QUICHE_COMMIT={QUICHE_COMMIT} '
      f'BAZEL_VERSION={BAZEL_VERSION} '
      f'QUICHE_BENCH_WORK_DIR={QUICHE_BENCH_DIR} '
      f'BAZEL_BIN={bazel_path} '
      f'{script_path} {QUICHE_BENCH_PATH}',
      timeout=3600,
  )


def AptInstall(vm):
  """Installs and builds quic_bench on an APT-based VM."""
  _Install(vm, _APT_BUILD_PACKAGES)


def YumInstall(vm):
  """Installs and builds quic_bench on a YUM-based VM."""
  _Install(vm, _YUM_BUILD_PACKAGES)


def PrepareClientVM(vm):
  """Installs runtime dependencies and creates the client install directory."""
  # Ubuntu/Debian target: libicu-dev provides the runtime libicu shared library
  # needed by the QUICHE binary. The client does not build QUICHE.
  vm.InstallPackages(_RUNTIME_PACKAGES)
  _PrepareDirectory(vm)


def Uninstall(vm):
  """Removes the QUICHE benchmark build and binary."""
  vm.RemoteCommand(f'sudo rm -rf {QUICHE_BENCH_DIR}', ignore_failure=True)
