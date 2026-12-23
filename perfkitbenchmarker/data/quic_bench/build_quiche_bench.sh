#!/usr/bin/env bash
# Builds the raw-QUIC quic_bench harness against a pinned QUICHE checkout.
#
# Usage:
#   build_quiche_bench.sh [output-binary]
#
# Environment:
#   QUICHE_BENCH_WORK_DIR  Build checkout/cache directory (default: /tmp/quiche_bench)
#   BAZEL_BIN              Path to a Bazel 8.2.1 binary (downloaded if unset)
set -euo pipefail

QUICHE_COMMIT="${QUICHE_COMMIT:-18c2e90425b9a4b879abf3edd4ae811cd2bd2a15}"
BAZEL_VERSION="${BAZEL_VERSION:-8.2.1}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="${QUICHE_BENCH_WORK_DIR:-/tmp/quiche_bench}"
QUICHE_DIR="${WORK_DIR}/quiche"
OUT_BIN="${1:-${WORK_DIR}/quic_bench}"

mkdir -p "${WORK_DIR}"

if [[ -z "${BAZEL_BIN:-}" ]]; then
  BAZEL_BIN="${WORK_DIR}/bazel-${BAZEL_VERSION}"
fi
if [[ ! -x "${BAZEL_BIN}" ]]; then
  echo "Downloading Bazel ${BAZEL_VERSION}..."
  mkdir -p "$(dirname "${BAZEL_BIN}")"
  curl -fsSL -C - --retry 5 --retry-delay 2 --retry-all-errors \
    "https://github.com/bazelbuild/bazel/releases/download/${BAZEL_VERSION}/bazel-${BAZEL_VERSION}-linux-x86_64" \
    -o "${BAZEL_BIN}"
  chmod +x "${BAZEL_BIN}"
fi

if [[ ! -d "${QUICHE_DIR}/.git" ]]; then
  mkdir -p "${QUICHE_DIR}"
  git -C "${QUICHE_DIR}" init
  git -C "${QUICHE_DIR}" remote add origin https://github.com/google/quiche.git
fi
CURRENT_COMMIT="$(git -C "${QUICHE_DIR}" rev-parse HEAD 2>/dev/null || true)"
if [[ "${CURRENT_COMMIT}" != "${QUICHE_COMMIT}" ]]; then
  echo "Fetching QUICHE ${QUICHE_COMMIT}..."
  git -C "${QUICHE_DIR}" fetch --depth 1 origin "${QUICHE_COMMIT}"
  git -C "${QUICHE_DIR}" checkout --detach FETCH_HEAD
fi

mkdir -p "${QUICHE_DIR}/quiche/quic/bench"
cp "${SCRIPT_DIR}/quic_bench.cc" \
  "${QUICHE_DIR}/quiche/quic/bench/quic_bench.cc"

if ! grep -q 'name = "quic_bench"' "${QUICHE_DIR}/quiche/BUILD.bazel"; then
  cat "${SCRIPT_DIR}/quic_bench.BUILD.bazel" >> "${QUICHE_DIR}/quiche/BUILD.bazel"
fi

(
  cd "${QUICHE_DIR}"
  CC=clang "${BAZEL_BIN}" build -c opt //quiche:quic_bench
)

mkdir -p "$(dirname "${OUT_BIN}")"
install -m 0755 "${QUICHE_DIR}/bazel-bin/quiche/quic_bench" "${OUT_BIN}"
echo "Built ${OUT_BIN}"
