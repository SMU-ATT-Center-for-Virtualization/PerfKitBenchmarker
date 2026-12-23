// Copyright 2026 PerfKitBenchmarker Authors. All rights reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Raw-QUIC benchmark harness using Google QUICHE's generic session API.
//
// Supports bulk unidirectional streams, request/response echo streams,
// handshake/resumption/0-RTT measurements, fixed-rate pacing, multiple
// connections, and configurable UDP socket buffers. It deliberately does not
// use QUICHE's HTTP/3 client/server tools.

#include <sys/resource.h>
#include <sys/socket.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <memory>
#include <sstream>
#include <string>
#include <utility>
#include <vector>

#include "absl/status/status.h"
#include "absl/strings/string_view.h"
#include "quiche/common/platform/api/quiche_command_line_flags.h"
#include "quiche/common/platform/api/quiche_logging.h"
#include "quiche/common/platform/api/quiche_system_event_loop.h"
#include "quiche/common/quiche_callbacks.h"
#include "quiche/quic/core/connection_id_generator.h"
#include "quiche/quic/core/crypto/certificate_view.h"
#include "quiche/quic/core/crypto/crypto_handshake_message.h"
#include "quiche/quic/core/crypto/proof_source.h"
#include "quiche/quic/core/crypto/proof_source_x509.h"
#include "quiche/quic/core/crypto/quic_client_session_cache.h"
#include "quiche/quic/core/crypto/quic_compressed_certs_cache.h"
#include "quiche/quic/core/crypto/quic_crypto_client_config.h"
#include "quiche/quic/core/crypto/quic_crypto_server_config.h"
#include "quiche/quic/core/crypto/quic_random.h"
#include "quiche/quic/core/crypto/transport_parameters.h"
#include "quiche/quic/core/io/quic_default_event_loop.h"
#include "quiche/quic/core/io/quic_event_loop.h"
#include "quiche/quic/core/io/quic_server_io_harness.h"
#include "quiche/quic/core/io/socket.h"
#include "quiche/quic/core/quic_alarm_factory.h"
#include "quiche/quic/core/quic_config.h"
#include "quiche/quic/core/quic_connection.h"
#include "quiche/quic/core/quic_connection_id.h"
#include "quiche/quic/core/quic_constants.h"
#include "quiche/quic/core/quic_crypto_client_stream.h"
#include "quiche/quic/core/quic_crypto_server_stream_base.h"
#include "quiche/quic/core/quic_default_clock.h"
#include "quiche/quic/core/quic_default_connection_helper.h"
#include "quiche/quic/core/quic_default_packet_writer.h"
#include "quiche/quic/core/quic_dispatcher.h"
#include "quiche/quic/core/quic_error_codes.h"
#include "quiche/quic/core/quic_generic_session.h"
#include "quiche/quic/core/quic_packets.h"
#include "quiche/quic/core/quic_server_id.h"
#include "quiche/quic/core/quic_session.h"
#include "quiche/quic/core/quic_time.h"
#include "quiche/quic/core/quic_types.h"
#include "quiche/quic/core/quic_udp_socket.h"
#include "quiche/quic/core/quic_versions.h"
#include "quiche/quic/platform/api/quic_default_proof_providers.h"
#include "quiche/quic/platform/api/quic_ip_address.h"
#include "quiche/quic/platform/api/quic_logging.h"
#include "quiche/quic/platform/api/quic_socket_address.h"
#include "quiche/quic/tools/fake_proof_verifier.h"
#include "quiche/quic/tools/quic_client_base.h"
#include "quiche/quic/tools/quic_client_default_network_helper.h"
#include "quiche/quic/tools/quic_name_lookup.h"
#include "quiche/quic/tools/quic_server.h"
#include "quiche/quic/tools/quic_simple_server_backend.h"
#include "quiche/web_transport/web_transport.h"

DEFINE_QUICHE_COMMAND_LINE_FLAG(std::string, host, "127.0.0.1",
                                "Server bind address (server mode) or address "
                                "to connect to (client mode).");

DEFINE_QUICHE_COMMAND_LINE_FLAG(int32_t, port, 4433,
                                "UDP port to listen on or connect to.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(std::string, server_name, "quic-bench.test",
                                "TLS server name / SNI used by the client.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(std::string, alpn, "quic-bench/1",
                                "ALPN protocol string.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(std::string, quic_version, "v1",
                                "QUIC version to use: v1 (RFC 9000) or v2 "
                                "(RFC 9369).");

DEFINE_QUICHE_COMMAND_LINE_FLAG(std::string, cert_file, "",
                                "PEM certificate chain file (server only).");

DEFINE_QUICHE_COMMAND_LINE_FLAG(std::string, key_file, "",
                                "PEM private key file (server only).");

DEFINE_QUICHE_COMMAND_LINE_FLAG(int32_t, connections, 1,
                                "Number of QUIC connections to establish.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int32_t, streams, 1, "Number of streams to send per QUIC connection.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(std::string, workload, "bulk",
                                "Workload: bulk, rr, or handshake.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(double, duration_seconds, 5.0,
                                "Client payload write duration in seconds.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(int32_t, chunk_bytes, 128 * 1024,
                                "Application payload write size in bytes.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int32_t, request_bytes, 64,
    "Request/response payload size in bytes for the rr workload.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int32_t, socket_buffer_bytes, 1024 * 1024,
    "Requested UDP send and receive socket buffer size in bytes.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    double, rate_mbps, 0.0,
    "Optional fixed application send rate in Mbits/s for bulk; 0 disables.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    std::string, handshake_mode, "cold",
    "Handshake workload mode: cold, resumed, or 0rtt.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int32_t, handshake_iterations, 10,
    "Number of measured handshakes in the handshake workload.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int32_t, handshake_payload_bytes, 64,
    "Payload bytes sent on one stream per handshake connection.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    std::string, congestion_control, "cubic",
    "Congestion control: cubic, reno, bbr, bbr2, or bbr3.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int64_t, stream_window_bytes, 16 * 1024 * 1024,
    "Initial per-stream QUIC flow control window advertised to the peer.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int64_t, connection_window_bytes, 64 * 1024 * 1024,
    "Initial connection QUIC flow control window advertised to the peer.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int32_t, max_packet_size, 1250,
    "Initial maximum QUIC UDP payload size in bytes.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    double, timeout_seconds, 120.0,
    "Overall timeout for handshake and data transfer.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    double, server_grace_seconds, 0.5,
    "Server keeps serving briefly after the final stream FIN so ACKs flush.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    int32_t, idle_timeout_seconds, 60,
    "QUIC idle timeout advertised in transport parameters.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    std::string, output, "",
    "Write JSON result to this file instead of stdout.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    std::string, ready_file, "",
    "Server mode: write a readiness marker after binding UDP. Client bulk "
    "mode: write a readiness marker after all connections complete handshake.");

DEFINE_QUICHE_COMMAND_LINE_FLAG(
    std::string, start_file, "",
    "Client bulk mode: wait for this file before starting the timed transfer.");

namespace {

using Clock = std::chrono::steady_clock;

struct Options {
  std::string mode;
  std::string host;
  int port = 4433;
  std::string server_name;
  std::string alpn;
  std::string quic_version = "v1";
  std::string cert_file;
  std::string key_file;
  int connections = 1;
  int streams = 1;
  std::string workload = "bulk";
  double duration_seconds = 5.0;
  int chunk_bytes = 128 * 1024;
  int request_bytes = 64;
  int socket_buffer_bytes = 1024 * 1024;
  double rate_mbps = 0.0;
  std::string handshake_mode = "cold";
  int handshake_iterations = 10;
  int handshake_payload_bytes = 64;
  std::string congestion_control = "cubic";
  int64_t stream_window_bytes = 16 * 1024 * 1024;
  int64_t connection_window_bytes = 64 * 1024 * 1024;
  int max_packet_size = 1250;
  double timeout_seconds = 120.0;
  double server_grace_seconds = 0.5;
  int idle_timeout_seconds = 60;
  std::string output;
  std::string ready_file;
  std::string start_file;
};

struct CpuUsage {
  double user_seconds = 0.0;
  double system_seconds = 0.0;
  double total_seconds = 0.0;
  long voluntary_context_switches = 0;
  long involuntary_context_switches = 0;
};

struct QuicStats {
  uint64_t bytes_sent = 0;
  uint64_t bytes_received = 0;
  uint64_t stream_bytes_sent = 0;
  uint64_t stream_bytes_received = 0;
  uint64_t packets_sent = 0;
  uint64_t packets_received = 0;
  uint64_t packets_retransmitted = 0;
  uint64_t packets_lost = 0;
  int64_t min_rtt_us = 0;
  int64_t srtt_us = 0;
  int64_t estimated_bandwidth_bps = 0;
  uint64_t congestion_window_bytes = 0;
  uint64_t packets_dropped = 0;
};

CpuUsage GetCpuUsage() {
  rusage usage{};
  if (getrusage(RUSAGE_SELF, &usage) != 0) {
    return {};
  }
  auto to_seconds = [](const timeval& tv) {
    return static_cast<double>(tv.tv_sec) +
           static_cast<double>(tv.tv_usec) / 1e6;
  };
  CpuUsage result;
  result.user_seconds = to_seconds(usage.ru_utime);
  result.system_seconds = to_seconds(usage.ru_stime);
  result.total_seconds = result.user_seconds + result.system_seconds;
  result.voluntary_context_switches = usage.ru_nvcsw;
  result.involuntary_context_switches = usage.ru_nivcsw;
  return result;
}

CpuUsage CpuDiff(const CpuUsage& start, const CpuUsage& end) {
  CpuUsage result;
  result.user_seconds = end.user_seconds - start.user_seconds;
  result.system_seconds = end.system_seconds - start.system_seconds;
  result.total_seconds = end.total_seconds - start.total_seconds;
  result.voluntary_context_switches =
      end.voluntary_context_switches - start.voluntary_context_switches;
  result.involuntary_context_switches =
      end.involuntary_context_switches - start.involuntary_context_switches;
  return result;
}

double SecondsBetween(Clock::time_point start, Clock::time_point end) {
  return std::chrono::duration<double>(end - start).count();
}

quic::CongestionControlType ParseCongestionControl(const std::string& name) {
  if (name == "cubic") return quic::kCubicBytes;
  if (name == "reno") return quic::kRenoBytes;
  if (name == "bbr") return quic::kBBR;
  if (name == "bbr2") return quic::kBBRv2;
  if (name == "bbr3") return quic::kBBRv3;
  QUICHE_LOG(FATAL) << "Unsupported --congestion_control: " << name;
  return quic::kCubicBytes;
}

std::string CongestionControlName(quic::CongestionControlType type) {
  switch (type) {
    case quic::kCubicBytes:
      return "cubic";
    case quic::kRenoBytes:
      return "reno";
    case quic::kBBR:
      return "bbr";
    case quic::kBBRv2:
      return "bbr2";
    case quic::kBBRv3:
      return "bbr3";
    default:
      return quic::CongestionControlTypeToString(type);
  }
}

bool IsValidWorkload(const std::string& workload) {
  return workload == "bulk" || workload == "rr" || workload == "handshake";
}

bool IsValidHandshakeMode(const std::string& mode) {
  return mode == "cold" || mode == "resumed" || mode == "0rtt";
}

bool IsValidQuicVersion(const std::string& version) {
  return version == "v1" || version == "v2";
}

quic::ParsedQuicVersion SelectedQuicVersion(const Options& options) {
  if (options.quic_version == "v2") {
    return quic::ParsedQuicVersion::RFCv2();
  }
  return quic::ParsedQuicVersion::RFCv1();
}

quic::ParsedQuicVersionVector SupportedQuicVersions(const Options& options) {
  const quic::ParsedQuicVersion version = SelectedQuicVersion(options);
  quic::QuicEnableVersion(version);
  return {version};
}

int ExpectedHandshakeConnections(const Options& options) {
  const int prime = options.handshake_mode == "cold" ? 0 : 1;
  return options.handshake_iterations + prime;
}

struct LatencySummary {
  size_t count = 0;
  double mean_seconds = 0.0;
  double min_seconds = 0.0;
  double p50_seconds = 0.0;
  double p90_seconds = 0.0;
  double p99_seconds = 0.0;
  double max_seconds = 0.0;
};

double PercentileValue(const std::vector<double>& sorted, double percentile) {
  if (sorted.empty()) return 0.0;
  const double rank = std::ceil(percentile * sorted.size());
  size_t index = rank <= 1.0 ? 0 : static_cast<size_t>(rank - 1.0);
  if (index >= sorted.size()) index = sorted.size() - 1;
  return sorted[index];
}

LatencySummary SummarizeLatencies(std::vector<double> values) {
  LatencySummary summary;
  summary.count = values.size();
  if (values.empty()) return summary;
  double sum = 0.0;
  for (double value : values) sum += value;
  summary.mean_seconds = sum / values.size();
  std::sort(values.begin(), values.end());
  summary.min_seconds = values.front();
  summary.p50_seconds = PercentileValue(values, 0.50);
  summary.p90_seconds = PercentileValue(values, 0.90);
  summary.p99_seconds = PercentileValue(values, 0.99);
  summary.max_seconds = values.back();
  return summary;
}

struct SocketBufferInfo {
  int requested_bytes = 0;
  int effective_receive_bytes = 0;
  int effective_send_bytes = 0;
};

SocketBufferInfo GetSocketBufferInfo(quic::SocketFd fd, int requested_bytes) {
  SocketBufferInfo info;
  info.requested_bytes = requested_bytes;
  int value = 0;
  socklen_t length = sizeof(value);
  if (getsockopt(fd, SOL_SOCKET, SO_RCVBUF, &value, &length) == 0) {
    info.effective_receive_bytes = value;
  }
  length = sizeof(value);
  if (getsockopt(fd, SOL_SOCKET, SO_SNDBUF, &value, &length) == 0) {
    info.effective_send_bytes = value;
  }
  return info;
}

quic::QuicConfig MakeQuicConfig(const Options& options) {
  quic::QuicConfig config;
  config.SetInitialStreamFlowControlWindowToSend(options.stream_window_bytes);
  config.SetInitialSessionFlowControlWindowToSend(
      options.connection_window_bytes);
  config.SetInitialMaxStreamDataBytesIncomingBidirectionalToSend(
      options.stream_window_bytes);
  config.SetInitialMaxStreamDataBytesOutgoingBidirectionalToSend(
      options.stream_window_bytes);
  config.SetInitialMaxStreamDataBytesUnidirectionalToSend(
      options.stream_window_bytes);
  const uint32_t max_streams =
      static_cast<uint32_t>(std::max<int>(100, options.streams + 10));
  config.SetMaxBidirectionalStreamsToSend(max_streams);
  config.SetMaxUnidirectionalStreamsToSend(max_streams);
  config.SetIdleNetworkTimeout(
      quic::QuicTime::Delta::FromSeconds(options.idle_timeout_seconds));
  return config;
}

void CaptureQuicStats(quic::QuicConnection* connection, QuicStats* out) {
  if (connection == nullptr) return;
  const quic::QuicConnectionStats stats = connection->GetStats();
  out->bytes_sent = stats.bytes_sent;
  out->bytes_received = stats.bytes_received;
  out->stream_bytes_sent = stats.stream_bytes_sent;
  out->stream_bytes_received = stats.stream_bytes_received;
  out->packets_sent = stats.packets_sent;
  out->packets_received = stats.packets_received;
  out->packets_retransmitted = stats.packets_retransmitted;
  out->packets_lost = stats.packets_lost;
  out->min_rtt_us = stats.min_rtt_us;
  out->srtt_us = stats.srtt_us;
  out->estimated_bandwidth_bps = stats.estimated_bandwidth.ToBitsPerSecond();
  out->packets_dropped = stats.packets_dropped;
  out->congestion_window_bytes =
      connection->sent_packet_manager().GetCongestionWindowInBytes();
}

QuicStats GetQuicStats(quic::QuicConnection* connection) {
  QuicStats stats;
  CaptureQuicStats(connection, &stats);
  return stats;
}

QuicStats AggregateQuicStats(const std::vector<QuicStats>& parts) {
  QuicStats aggregate;
  int64_t srtt_sum = 0;
  int srtt_count = 0;
  for (const QuicStats& part : parts) {
    aggregate.bytes_sent += part.bytes_sent;
    aggregate.bytes_received += part.bytes_received;
    aggregate.stream_bytes_sent += part.stream_bytes_sent;
    aggregate.stream_bytes_received += part.stream_bytes_received;
    aggregate.packets_sent += part.packets_sent;
    aggregate.packets_received += part.packets_received;
    aggregate.packets_retransmitted += part.packets_retransmitted;
    aggregate.packets_lost += part.packets_lost;
    aggregate.packets_dropped += part.packets_dropped;
    aggregate.estimated_bandwidth_bps += part.estimated_bandwidth_bps;
    aggregate.congestion_window_bytes += part.congestion_window_bytes;
    if (part.min_rtt_us > 0 &&
        (aggregate.min_rtt_us == 0 || part.min_rtt_us < aggregate.min_rtt_us)) {
      aggregate.min_rtt_us = part.min_rtt_us;
    }
    if (part.srtt_us > 0) {
      srtt_sum += part.srtt_us;
      ++srtt_count;
    }
  }
  if (srtt_count > 0) {
    aggregate.srtt_us = srtt_sum / srtt_count;
  }
  return aggregate;
}

std::string JsonEscape(absl::string_view input) {
  std::ostringstream out;
  for (char c : input) {
    switch (c) {
      case '"':
        out << "\\\"";
        break;
      case '\\':
        out << "\\\\";
        break;
      case '\n':
        out << "\\n";
        break;
      case '\r':
        out << "\\r";
        break;
      case '\t':
        out << "\\t";
        break;
      default:
        if (static_cast<unsigned char>(c) < 0x20) {
          out << "\\u" << std::hex << std::setw(4) << std::setfill('0')
              << static_cast<int>(static_cast<unsigned char>(c)) << std::dec;
        } else {
          out << c;
        }
    }
  }
  return out.str();
}

void WriteCpuJson(std::ostringstream& out, const CpuUsage& total,
                  const CpuUsage& transfer) {
  out << "{"
      << "\"process_user_seconds\":" << total.user_seconds << ","
      << "\"process_system_seconds\":" << total.system_seconds << ","
      << "\"process_total_seconds\":" << total.total_seconds << ","
      << "\"transfer_user_seconds\":" << transfer.user_seconds << ","
      << "\"transfer_system_seconds\":" << transfer.system_seconds << ","
      << "\"transfer_total_seconds\":" << transfer.total_seconds << ","
      << "\"voluntary_context_switches\":" << total.voluntary_context_switches
      << ","
      << "\"involuntary_context_switches\":"
      << total.involuntary_context_switches << "}";
}

void WriteQuicStatsJson(std::ostringstream& out, const QuicStats& stats) {
  out << "{"
      << "\"bytes_sent\":" << stats.bytes_sent << ","
      << "\"bytes_received\":" << stats.bytes_received << ","
      << "\"stream_bytes_sent\":" << stats.stream_bytes_sent << ","
      << "\"stream_bytes_received\":" << stats.stream_bytes_received << ","
      << "\"packets_sent\":" << stats.packets_sent << ","
      << "\"packets_received\":" << stats.packets_received << ","
      << "\"packets_retransmitted\":" << stats.packets_retransmitted << ","
      << "\"packets_lost\":" << stats.packets_lost << ","
      << "\"packets_dropped\":" << stats.packets_dropped << ","
      << "\"min_rtt_us\":" << stats.min_rtt_us << ","
      << "\"srtt_us\":" << stats.srtt_us << ","
      << "\"estimated_bandwidth_bps\":" << stats.estimated_bandwidth_bps << ","
      << "\"congestion_window_bytes\":" << stats.congestion_window_bytes << "}";
}

void WriteJsonFile(const std::string& path, const std::string& json) {
  if (path.empty()) {
    std::cout << json << std::endl;
    return;
  }
  std::ofstream out(path, std::ios::binary | std::ios::trunc);
  if (!out) {
    QUICHE_LOG(FATAL) << "Unable to open output file: " << path;
  }
  out << json << "\n";
  out.close();
}

void WriteReadyFile(const std::string& path) {
  if (path.empty()) return;
  std::ofstream out(path, std::ios::binary | std::ios::trunc);
  if (!out) {
    QUICHE_LOG(FATAL) << "Unable to open ready file: " << path;
  }
  out << "ready\n";
  out.close();
}

bool FileExists(const std::string& path) {
  if (path.empty()) return true;
  std::ifstream input(path, std::ios::binary);
  return input.good();
}

std::unique_ptr<quic::ProofSource> LoadProofSource(const Options& options) {
  if (options.cert_file.empty() || options.key_file.empty()) {
    QUICHE_LOG(FATAL)
        << "Server requires --cert_file and --key_file (PEM files).";
  }
  std::ifstream cert_stream(options.cert_file, std::ios::binary);
  std::vector<std::string> certs =
      quic::CertificateView::LoadPemFromStream(&cert_stream);
  if (certs.empty()) {
    QUICHE_LOG(FATAL) << "Failed to load certificate chain from "
                      << options.cert_file;
  }
  std::ifstream key_stream(options.key_file, std::ios::binary);
  std::unique_ptr<quic::CertificatePrivateKey> private_key =
      quic::CertificatePrivateKey::LoadPemFromStream(&key_stream);
  if (private_key == nullptr) {
    QUICHE_LOG(FATAL) << "Failed to load private key from " << options.key_file;
  }
  quiche::QuicheReferenceCountedPointer<quic::ProofSource::Chain> chain(
      new quic::ProofSource::Chain(certs));
  return quic::ProofSourceX509::Create(chain, std::move(*private_key));
}

class NoOpServerCryptoHelper : public quic::QuicCryptoServerStreamBase::Helper {
 public:
  bool CanAcceptClientHello(const quic::CryptoHandshakeMessage& /*message*/,
                            const quic::QuicSocketAddress& /*client_address*/,
                            const quic::QuicSocketAddress& /*peer_address*/,
                            const quic::QuicSocketAddress& /*self_address*/,
                            std::string* /*error_details*/) const override {
    return true;
  }
};

struct ServerSessionRecord {
  quic::QuicGenericSessionBase* session = nullptr;
  QuicStats stats{};
  bool stats_captured = false;
  bool closed = false;
};

struct ServerState {
  size_t expected_connections = 1;
  size_t expected_streams = 1;
  size_t request_bytes = 64;
  std::string workload = "bulk";
  size_t accepted_streams = 0;
  size_t finished_streams = 0;
  size_t closed_connections = 0;
  uint64_t bytes_received = 0;
  uint64_t bytes_sent = 0;
  size_t requests_received = 0;
  size_t requests_echoed = 0;
  bool session_ready = false;
  bool done = false;
  bool failed = false;
  SocketBufferInfo socket_buffer;
  std::string error;
  Clock::time_point first_byte_time{};
  Clock::time_point last_byte_time{};
  Clock::time_point done_time{};
  CpuUsage transfer_cpu_start{};
  CpuUsage transfer_cpu{};
  bool transfer_cpu_started = false;
  QuicStats quic_stats{};
  bool have_stats = false;
  std::vector<ServerSessionRecord> sessions;
};

void ConfigureServerExpectations(const Options& options, ServerState* state) {
  state->workload = options.workload;
  state->request_bytes =
      static_cast<size_t>(std::max(1, options.request_bytes));
  if (options.workload == "handshake") {
    state->expected_connections =
        static_cast<size_t>(ExpectedHandshakeConnections(options));
    state->expected_streams = state->expected_connections;
  } else {
    state->expected_connections = static_cast<size_t>(options.connections);
    state->expected_streams = static_cast<size_t>(options.connections) *
                              static_cast<size_t>(options.streams);
  }
}

void CaptureServerStats(ServerState* state) {
  std::vector<QuicStats> parts;
  for (ServerSessionRecord& record : state->sessions) {
    if (!record.stats_captured && record.session != nullptr) {
      record.stats = GetQuicStats(record.session->connection());
      record.stats_captured = true;
    }
    if (record.stats_captured) {
      parts.push_back(record.stats);
    }
  }
  if (!parts.empty()) {
    state->quic_stats = AggregateQuicStats(parts);
    state->have_stats = true;
  }
}

void MaybeFinishServer(ServerState* state) {
  if (state->done || state->finished_streams < state->expected_streams) {
    return;
  }
  state->done = true;
  state->done_time = Clock::now();
  if (state->transfer_cpu_started) {
    state->transfer_cpu = CpuDiff(state->transfer_cpu_start, GetCpuUsage());
  }
  CaptureServerStats(state);
}

class ServerStreamVisitor : public webtransport::StreamVisitor {
 public:
  ServerStreamVisitor(webtransport::Stream* stream, ServerState* state)
      : stream_(stream), state_(state) {}

  void OnCanRead() override {
    while (true) {
      webtransport::Stream::PeekResult peek = stream_->PeekNextReadableRegion();
      if (!peek.peeked_data.empty()) {
        const Clock::time_point now = Clock::now();
        if (state_->first_byte_time == Clock::time_point{}) {
          state_->first_byte_time = now;
          state_->transfer_cpu_start = GetCpuUsage();
          state_->transfer_cpu_started = true;
        }
        state_->last_byte_time = now;
        state_->bytes_received += peek.peeked_data.size();
        (void)stream_->SkipBytes(peek.peeked_data.size());
        continue;
      }
      if (peek.fin_next) {
        (void)stream_->SkipBytes(0);
        ++state_->finished_streams;
        MaybeFinishServer(state_);
      }
      return;
    }
  }

  void OnCanWrite() override {}
  void OnResetStreamReceived(webtransport::StreamErrorCode error) override {
    state_->failed = true;
    state_->error = "server stream reset: " + std::to_string(error);
  }
  void OnStopSendingReceived(webtransport::StreamErrorCode error) override {
    state_->failed = true;
    state_->error = "server stream stop sending: " + std::to_string(error);
  }
  void OnWriteSideInDataRecvdState() override {}

 private:
  webtransport::Stream* stream_;
  ServerState* state_;
};

class ServerRrStreamVisitor : public webtransport::StreamVisitor {
 public:
  ServerRrStreamVisitor(webtransport::Stream* stream, ServerState* state,
                        size_t request_bytes)
      : stream_(stream), state_(state), request_bytes_(request_bytes) {}

  void OnCanRead() override {
    while (true) {
      webtransport::Stream::PeekResult peek = stream_->PeekNextReadableRegion();
      if (!peek.peeked_data.empty()) {
        const Clock::time_point now = Clock::now();
        if (state_->first_byte_time == Clock::time_point{}) {
          state_->first_byte_time = now;
          state_->transfer_cpu_start = GetCpuUsage();
          state_->transfer_cpu_started = true;
        }
        state_->last_byte_time = now;
        state_->bytes_received += peek.peeked_data.size();
        read_buffer_.append(peek.peeked_data.data(), peek.peeked_data.size());
        (void)stream_->SkipBytes(peek.peeked_data.size());
        QueueEchoes();
        continue;
      }
      if (peek.fin_next) {
        (void)stream_->SkipBytes(0);
        client_fin_received_ = true;
        break;
      }
      Flush();
      return;
    }
    Flush();
    MaybeFinishStream();
  }

  void OnCanWrite() override {
    Flush();
    MaybeFinishStream();
  }

  void OnResetStreamReceived(webtransport::StreamErrorCode error) override {
    state_->failed = true;
    state_->error = "server RR stream reset: " + std::to_string(error);
  }

  void OnStopSendingReceived(webtransport::StreamErrorCode error) override {
    state_->failed = true;
    state_->error = "server RR stream stop sending: " + std::to_string(error);
  }

  void OnWriteSideInDataRecvdState() override {}

 private:
  void QueueEchoes() {
    while (read_buffer_.size() >= request_bytes_) {
      write_buffer_.append(read_buffer_.data(), request_bytes_);
      read_buffer_.erase(0, request_bytes_);
      ++state_->requests_received;
    }
  }

  void Flush() {
    while (!write_buffer_.empty() && stream_->CanWrite()) {
      if (!stream_->Write(write_buffer_)) break;
      state_->bytes_sent += write_buffer_.size();
      state_->requests_echoed +=
          request_bytes_ > 0 ? write_buffer_.size() / request_bytes_ : 0;
      write_buffer_.clear();
    }
    if (write_buffer_.empty() && client_fin_received_ && !fin_sent_ &&
        stream_->CanWrite()) {
      if (stream_->SendFin()) {
        fin_sent_ = true;
        ++state_->finished_streams;
        MaybeFinishServer(state_);
      }
    }
  }

  void MaybeFinishStream() {
    if (write_buffer_.empty() && client_fin_received_ && fin_sent_) {
      // Already counted in Flush when SendFin succeeds.
      return;
    }
  }

  webtransport::Stream* stream_;
  ServerState* state_;
  size_t request_bytes_;
  std::string read_buffer_;
  std::string write_buffer_;
  bool client_fin_received_ = false;
  bool fin_sent_ = false;
};

class ServerSessionVisitor : public webtransport::SessionVisitor {
 public:
  ServerSessionVisitor(quic::QuicGenericSessionBase* session,
                       ServerState* state)
      : session_(session), state_(state) {
    state_->sessions.push_back({session, {}, false, false});
    session_index_ = state_->sessions.size() - 1;
  }

  void OnSessionReady() override { state_->session_ready = true; }

  void OnSessionClosed(webtransport::SessionErrorCode /*error_code*/,
                       const std::string& /*error_message*/) override {
    if (session_index_ < state_->sessions.size()) {
      ServerSessionRecord& record = state_->sessions[session_index_];
      if (!record.stats_captured && record.session != nullptr) {
        record.stats = GetQuicStats(record.session->connection());
        record.stats_captured = true;
      }
      record.session = nullptr;
      record.closed = true;
    }
    ++state_->closed_connections;
    if (state_->closed_connections >= state_->expected_connections &&
        !state_->done && !state_->failed) {
      state_->failed = true;
      state_->error = "server connection closed before all streams finished";
    }
  }

  void OnIncomingBidirectionalStreamAvailable() override {
    while (true) {
      webtransport::Stream* stream =
          session_->AcceptIncomingBidirectionalStream();
      if (stream == nullptr) return;
      ++state_->accepted_streams;
      if (state_->workload == "rr") {
        stream->SetVisitor(std::make_unique<ServerRrStreamVisitor>(
            stream, state_, state_->request_bytes));
      } else {
        // Bulk and handshake workloads are unidirectional; drain any
        // unexpected bidirectional stream without sending data.
        stream->SetVisitor(
            std::make_unique<ServerStreamVisitor>(stream, state_));
      }
      stream->visitor()->OnCanRead();
    }
  }

  void OnIncomingUnidirectionalStreamAvailable() override {
    while (true) {
      webtransport::Stream* stream =
          session_->AcceptIncomingUnidirectionalStream();
      if (stream == nullptr) return;
      ++state_->accepted_streams;
      stream->SetVisitor(std::make_unique<ServerStreamVisitor>(stream, state_));
      stream->visitor()->OnCanRead();
    }
  }

  void OnDatagramReceived(absl::string_view /*datagram*/) override {}
  void OnCanCreateNewOutgoingBidirectionalStream() override {}
  void OnCanCreateNewOutgoingUnidirectionalStream() override {}

 private:
  quic::QuicGenericSessionBase* session_;
  ServerState* state_;
  size_t session_index_ = 0;
};

class QuicBenchDispatcher : public quic::QuicDispatcher {
 public:
  QuicBenchDispatcher(
      const quic::QuicConfig* config,
      const quic::QuicCryptoServerConfig* crypto_config,
      quic::QuicVersionManager* version_manager,
      std::unique_ptr<quic::QuicConnectionHelperInterface> helper,
      std::unique_ptr<quic::QuicCryptoServerStreamBase::Helper> session_helper,
      std::unique_ptr<quic::QuicAlarmFactory> alarm_factory,
      const Options& options, ServerState* state,
      uint8_t expected_server_connection_id_length,
      quic::ConnectionIdGeneratorInterface& connection_id_generator)
      : quic::QuicDispatcher(
            config, crypto_config, version_manager, std::move(helper),
            std::move(session_helper), std::move(alarm_factory),
            expected_server_connection_id_length, connection_id_generator),
        options_(options),
        state_(state) {}

 protected:
  std::unique_ptr<quic::QuicSession> CreateQuicSession(
      quic::QuicConnectionId connection_id,
      const quic::QuicSocketAddress& self_address,
      const quic::QuicSocketAddress& peer_address, absl::string_view alpn,
      const quic::ParsedQuicVersion& version,
      const quic::ParsedClientHello& /*parsed_chlo*/,
      quic::ConnectionIdGeneratorInterface& connection_id_generator) override {
    if (std::string(alpn) != options_.alpn) {
      QUICHE_LOG(ERROR) << "Unexpected ALPN from client: " << alpn;
      return nullptr;
    }
    auto* connection = new quic::QuicConnection(
        connection_id, self_address, peer_address, helper(), alarm_factory(),
        writer(), /*owns_writer=*/false, quic::Perspective::IS_SERVER,
        quic::ParsedQuicVersionVector{version}, connection_id_generator);
    quic::QuicConfig session_config = config();
    ServerState* state = state_;
    Options options = options_;
    auto session = std::make_unique<quic::QuicGenericServerSession>(
        connection, /*owns_connection=*/true, /*owner=*/this, session_config,
        std::string(alpn),
        [state, options](webtransport::Session& webtransport_session)
            -> std::unique_ptr<webtransport::SessionVisitor> {
          auto* generic_session =
              static_cast<quic::QuicGenericSessionBase*>(&webtransport_session);
          return std::make_unique<ServerSessionVisitor>(generic_session, state);
        },
        /*datagram_observer=*/nullptr, crypto_config(),
        compressed_certs_cache());
    ConfigureServerExpectations(options_, state_);
    if (options_.workload == "handshake") {
      session->GetMutableCryptoStream()->SetServerApplicationStateForResumption(
          std::make_unique<quic::ApplicationState>(std::vector<uint8_t>{1}));
    }
    session->Initialize();
    session->connection()->sent_packet_manager().SetSendAlgorithm(
        ParseCongestionControl(options_.congestion_control));
    return session;
  }

 private:
  Options options_;
  ServerState* state_;
};

class QuicBenchServer {
 public:
  QuicBenchServer(std::unique_ptr<quic::ProofSource> proof_source,
                  const quic::QuicConfig& config, const Options& options,
                  ServerState* state)
      : event_loop_(
            quic::GetDefaultEventLoop()->Create(quic::QuicDefaultClock::Get())),
        config_(config),
        crypto_config_("quic-bench-secret", quic::QuicRandom::GetInstance(),
                       std::move(proof_source),
                       quic::KeyExchangeSource::Default(),
                       /*proof_verifier=*/nullptr),
        version_manager_(SupportedQuicVersions(options)),
        connection_id_generator_(quic::kQuicDefaultConnectionIdLength),
        options_(options),
        state_(state) {
    std::unique_ptr<quic::CryptoHandshakeMessage> scfg(
        crypto_config_.AddDefaultConfig(
            quic::QuicRandom::GetInstance(), quic::QuicDefaultClock::Get(),
            quic::QuicCryptoServerConfig::ConfigOptions()));
    dispatcher_ = std::make_unique<QuicBenchDispatcher>(
        &config_, &crypto_config_, &version_manager_,
        std::make_unique<quic::QuicDefaultConnectionHelper>(),
        std::make_unique<NoOpServerCryptoHelper>(),
        event_loop_->CreateAlarmFactory(), options_, state_,
        quic::kQuicDefaultConnectionIdLength, connection_id_generator_);
  }

  ~QuicBenchServer() {
    io_.reset();
    if (dispatcher_ != nullptr) {
      dispatcher_->Shutdown();
      dispatcher_.reset();
    }
  }

  bool Initialize(const quic::QuicSocketAddress& address) {
    quic::QuicUdpSocketApi api;
    fd_ = quic::OwnedSocketFd(api.Create(address.host().AddressFamilyToInt(),
                                         options_.socket_buffer_bytes,
                                         options_.socket_buffer_bytes));
    if (!fd_.valid()) {
      return false;
    }
    state_->socket_buffer =
        GetSocketBufferInfo(fd_.get(), options_.socket_buffer_bytes);
    if (!quic::socket_api::Bind(fd_.get(), address).ok()) {
      return false;
    }
    dispatcher_->InitializeWithWriter(
        new quic::QuicDefaultPacketWriter(fd_.get()));
    absl::StatusOr<std::unique_ptr<quic::QuicServerIoHarness>> io =
        quic::QuicServerIoHarness::Create(event_loop_.get(), dispatcher_.get(),
                                          fd_.get());
    if (!io.ok()) {
      return false;
    }
    io_ = *std::move(io);
    return true;
  }

  void WaitForEvents() {
    event_loop_->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(50));
  }

 private:
  std::unique_ptr<quic::QuicEventLoop> event_loop_;
  quic::QuicConfig config_;
  quic::QuicCryptoServerConfig crypto_config_;
  quic::QuicVersionManager version_manager_;
  quic::DeterministicConnectionIdGenerator connection_id_generator_;
  Options options_;
  ServerState* state_;
  std::unique_ptr<QuicBenchDispatcher> dispatcher_;
  quic::OwnedSocketFd fd_;
  std::unique_ptr<quic::QuicServerIoHarness> io_;
};

int RunServer(const Options& options) {
  quic::QuicIpAddress listen_ip;
  if (!listen_ip.FromString(options.host)) {
    std::cerr << "Invalid server bind address: " << options.host << std::endl;
    return 1;
  }
  quic::QuicSocketAddress address(listen_ip, options.port);
  auto config = MakeQuicConfig(options);
  ServerState state;
  ConfigureServerExpectations(options, &state);
  QuicBenchServer server(LoadProofSource(options), config, options, &state);
  if (!server.Initialize(address)) {
    std::cerr << "Failed to create UDP socket and listen on " << options.host
              << ":" << options.port << std::endl;
    return 1;
  }

  const CpuUsage process_cpu_start = GetCpuUsage();
  WriteReadyFile(options.ready_file);
  std::cerr << "READY " << options.host << ":" << options.port << std::endl;

  const Clock::time_point deadline =
      Clock::now() +
      std::chrono::duration_cast<Clock::duration>(
          std::chrono::duration<double>(options.timeout_seconds));
  Clock::time_point grace_end{};
  while (!state.failed && Clock::now() < deadline) {
    if (state.done) {
      if (grace_end == Clock::time_point{}) {
        grace_end =
            state.done_time +
            std::chrono::duration_cast<Clock::duration>(
                std::chrono::duration<double>(options.server_grace_seconds));
      }
      if (Clock::now() >= grace_end) break;
    }
    server.WaitForEvents();
  }
  const CpuUsage process_cpu_end = GetCpuUsage();
  const CpuUsage process_cpu = CpuDiff(process_cpu_start, process_cpu_end);
  if (!state.done && !state.failed) {
    state.failed = true;
    state.error = "server timed out";
  }
  if (!state.done && state.failed && state.transfer_cpu_started &&
      state.transfer_cpu.total_seconds == 0.0) {
    state.transfer_cpu = CpuDiff(state.transfer_cpu_start, GetCpuUsage());
  }
  if (!state.have_stats) {
    CaptureServerStats(&state);
  }

  double receive_seconds = 0.0;
  if (state.first_byte_time != Clock::time_point{}) {
    const Clock::time_point end =
        state.done_time != Clock::time_point{} ? state.done_time : Clock::now();
    receive_seconds = SecondsBetween(state.first_byte_time, end);
  }
  const double throughput_mbps =
      receive_seconds > 0.0 ? static_cast<double>(state.bytes_received) * 8.0 /
                                  receive_seconds / 1e6
                            : 0.0;
  const double response_throughput_mbps =
      receive_seconds > 0.0
          ? static_cast<double>(state.bytes_sent) * 8.0 / receive_seconds / 1e6
          : 0.0;

  std::ostringstream out;
  out << std::setprecision(9);
  out << "{"
      << "\"role\":\"server\","
      << "\"status\":\"" << (state.failed ? "error" : "ok") << "\","
      << "\"error\":\"" << JsonEscape(state.error) << "\","
      << "\"transport\":\"QUIC\","
      << "\"implementation\":\"QUICHE\","
      << "\"workload\":\"" << JsonEscape(options.workload) << "\","
      << "\"handshake_mode\":\"" << JsonEscape(options.handshake_mode) << "\","
      << "\"quic_version\":\""
      << quic::ParsedQuicVersionToString(SelectedQuicVersion(options)) << "\","
      << "\"alpn\":\"" << JsonEscape(options.alpn) << "\","
      << "\"congestion_control\":\""
      << JsonEscape(CongestionControlName(
             ParseCongestionControl(options.congestion_control)))
      << "\","
      << "\"connections\":" << state.expected_connections << ","
      << "\"streams\":" << options.streams << ","
      << "\"total_streams\":" << state.expected_streams << ","
      << "\"accepted_streams\":" << state.accepted_streams << ","
      << "\"finished_streams\":" << state.finished_streams << ","
      << "\"chunk_bytes\":" << options.chunk_bytes << ","
      << "\"request_bytes\":" << options.request_bytes << ","
      << "\"socket_buffer_requested_bytes\":"
      << state.socket_buffer.requested_bytes << ","
      << "\"socket_buffer_effective_receive_bytes\":"
      << state.socket_buffer.effective_receive_bytes << ","
      << "\"socket_buffer_effective_send_bytes\":"
      << state.socket_buffer.effective_send_bytes << ","
      << "\"max_packet_size\":" << options.max_packet_size << ","
      << "\"stream_window_bytes\":" << options.stream_window_bytes << ","
      << "\"connection_window_bytes\":" << options.connection_window_bytes
      << ","
      << "\"duration_seconds\":" << receive_seconds << ","
      << "\"bytes_received\":" << state.bytes_received << ","
      << "\"bytes_sent\":" << state.bytes_sent << ","
      << "\"requests_received\":" << state.requests_received << ","
      << "\"requests_echoed\":" << state.requests_echoed << ","
      << "\"throughput_mbps\":" << throughput_mbps << ","
      << "\"response_throughput_mbps\":" << response_throughput_mbps << ","
      << "\"cpu\":";
  WriteCpuJson(out, process_cpu, state.transfer_cpu);
  out << ",\"quic\":";
  WriteQuicStatsJson(out, state.quic_stats);
  out << "}";

  WriteJsonFile(options.output, out.str());
  return state.failed ? 2 : 0;
}

struct ClientState {
  size_t expected_streams = 1;
  size_t acked_streams = 0;
  bool session_ready = false;
  bool session_closed = false;
  bool failed = false;
  std::string error;
  SocketBufferInfo socket_buffer;
  bool early_data_attempted = false;
  bool early_data_accepted = false;
  bool resumption_attempted = false;
  bool is_resumption = false;
  quic::QuicGenericSessionBase* session = nullptr;
};

class QuicBenchClientNetworkHelper
    : public quic::QuicClientDefaultNetworkHelper {
 public:
  QuicBenchClientNetworkHelper(quic::QuicEventLoop* event_loop,
                               quic::QuicClientBase* client,
                               int socket_buffer_bytes, ClientState* state)
      : quic::QuicClientDefaultNetworkHelper(event_loop, client),
        socket_buffer_bytes_(socket_buffer_bytes),
        state_(state) {}

  quic::SocketFd CreateUDPSocket(quic::QuicSocketAddress server_address,
                                 bool* overflow_supported) override {
    quic::QuicUdpSocketApi api;
    quic::SocketFd fd = api.Create(server_address.host().AddressFamilyToInt(),
                                   socket_buffer_bytes_, socket_buffer_bytes_);
    if (fd == quic::kInvalidSocketFd) {
      return fd;
    }
    state_->socket_buffer = GetSocketBufferInfo(fd, socket_buffer_bytes_);
    *overflow_supported = api.EnableDroppedPacketCount(fd);
    api.EnableReceiveTimestamp(fd);
    if (!BindInterfaceNameIfNeeded(fd)) {
      CleanUpUDPSocket(fd);
      return quic::kQuicInvalidSocketFd;
    }
    return fd;
  }

 private:
  int socket_buffer_bytes_;
  ClientState* state_;
};

class ClientStreamVisitor : public webtransport::StreamVisitor {
 public:
  explicit ClientStreamVisitor(ClientState* state) : state_(state) {}
  void OnCanRead() override {}
  void OnCanWrite() override {}
  void OnResetStreamReceived(webtransport::StreamErrorCode error) override {
    state_->failed = true;
    state_->error = "client stream reset: " + std::to_string(error);
    ++state_->acked_streams;
  }
  void OnStopSendingReceived(webtransport::StreamErrorCode error) override {
    state_->failed = true;
    state_->error = "client stream stop sending: " + std::to_string(error);
    ++state_->acked_streams;
  }
  void OnWriteSideInDataRecvdState() override { ++state_->acked_streams; }

 private:
  ClientState* state_;
};

class ClientSessionVisitor : public webtransport::SessionVisitor {
 public:
  ClientSessionVisitor(quic::QuicGenericSessionBase* session,
                       ClientState* state)
      : state_(state) {
    state_->session = session;
  }

  void OnSessionReady() override { state_->session_ready = true; }
  void OnSessionClosed(webtransport::SessionErrorCode /*error_code*/,
                       const std::string& error_message) override {
    state_->session_closed = true;
    if (!state_->failed) {
      state_->failed = true;
      state_->error = error_message.empty()
                          ? "client session closed unexpectedly"
                          : error_message;
    }
  }
  void OnIncomingBidirectionalStreamAvailable() override {}
  void OnIncomingUnidirectionalStreamAvailable() override {}
  void OnDatagramReceived(absl::string_view /*datagram*/) override {}
  void OnCanCreateNewOutgoingBidirectionalStream() override {}
  void OnCanCreateNewOutgoingUnidirectionalStream() override {}

 private:
  ClientState* state_;
};

struct RrSlot {
  webtransport::Stream* stream = nullptr;
  ClientState* state = nullptr;
  size_t bytes_received = 0;
  bool outstanding = false;
  bool fin_received = false;
  Clock::time_point request_start{};
};

class ClientRrStreamVisitor : public webtransport::StreamVisitor {
 public:
  explicit ClientRrStreamVisitor(RrSlot* slot) : slot_(slot) {}

  void OnCanRead() override {
    while (true) {
      webtransport::Stream::PeekResult peek =
          slot_->stream->PeekNextReadableRegion();
      if (!peek.peeked_data.empty()) {
        slot_->bytes_received += peek.peeked_data.size();
        (void)slot_->stream->SkipBytes(peek.peeked_data.size());
        continue;
      }
      if (peek.fin_next) {
        slot_->fin_received = true;
        (void)slot_->stream->SkipBytes(0);
      }
      return;
    }
  }

  void OnCanWrite() override {}
  void OnResetStreamReceived(webtransport::StreamErrorCode error) override {
    slot_->state->failed = true;
    slot_->state->error = "client RR stream reset: " + std::to_string(error);
  }
  void OnStopSendingReceived(webtransport::StreamErrorCode error) override {
    slot_->state->failed = true;
    slot_->state->error =
        "client RR stream stop sending: " + std::to_string(error);
  }
  void OnWriteSideInDataRecvdState() override { ++slot_->state->acked_streams; }

 private:
  RrSlot* slot_;
};

class QuicBenchClient : public quic::QuicClientBase {
 public:
  QuicBenchClient(const quic::QuicSocketAddress& server_address,
                  const quic::QuicServerId& server_id,
                  const quic::ParsedQuicVersionVector& supported_versions,
                  const quic::QuicConfig& config,
                  quic::QuicEventLoop* event_loop,
                  std::unique_ptr<quic::ProofVerifier> proof_verifier,
                  const Options& options, ClientState* state,
                  std::unique_ptr<quic::SessionCache> session_cache = nullptr)
      : quic::QuicClientBase(
            server_id, supported_versions, config,
            new quic::QuicDefaultConnectionHelper(),
            event_loop->CreateAlarmFactory().release(),
            std::make_unique<QuicBenchClientNetworkHelper>(
                event_loop, this, options.socket_buffer_bytes, state),
            std::move(proof_verifier), std::move(session_cache)),
        options_(options),
        state_(state) {
    set_server_address(server_address);
  }

  bool EarlyDataAccepted() override {
    auto* session = static_cast<quic::QuicGenericClientSession*>(
        quic::QuicClientBase::session());
    if (session == nullptr) return false;
    auto* crypto_stream = static_cast<quic::QuicCryptoClientStream*>(
        session->GetMutableCryptoStream());
    return crypto_stream != nullptr && crypto_stream->EarlyDataAccepted();
  }
  bool ReceivedInchoateReject() override {
    auto* session = static_cast<quic::QuicGenericClientSession*>(
        quic::QuicClientBase::session());
    if (session == nullptr) return false;
    auto* crypto_stream = static_cast<quic::QuicCryptoClientStream*>(
        session->GetMutableCryptoStream());
    return crypto_stream != nullptr && crypto_stream->ReceivedInchoateReject();
  }
  bool ResumptionAttempted() {
    auto* session = static_cast<quic::QuicGenericClientSession*>(
        quic::QuicClientBase::session());
    if (session == nullptr) return false;
    auto* crypto_stream = static_cast<quic::QuicCryptoClientStream*>(
        session->GetMutableCryptoStream());
    return crypto_stream != nullptr && crypto_stream->ResumptionAttempted();
  }
  bool IsResumption() {
    auto* session = static_cast<quic::QuicGenericClientSession*>(
        quic::QuicClientBase::session());
    if (session == nullptr) return false;
    auto* crypto_stream = static_cast<quic::QuicCryptoClientStream*>(
        session->GetMutableCryptoStream());
    return crypto_stream != nullptr && crypto_stream->IsResumption();
  }

 protected:
  int GetNumSentClientHellosFromSession() override { return 0; }
  int GetNumReceivedServerConfigUpdatesFromSession() override { return 0; }

  std::unique_ptr<quic::QuicSession> CreateQuicClientSession(
      const quic::ParsedQuicVersionVector& /*supported_versions*/,
      quic::QuicConnection* connection) override {
    ClientState* state = state_;
    Options options = options_;
    return std::make_unique<quic::QuicGenericClientSession>(
        connection, /*owns_connection=*/true, /*owner=*/this, *config(),
        options.server_name, static_cast<uint16_t>(options.port), options.alpn,
        [state, options](webtransport::Session& webtransport_session)
            -> std::unique_ptr<webtransport::SessionVisitor> {
          auto* generic_session =
              static_cast<quic::QuicGenericSessionBase*>(&webtransport_session);
          return std::make_unique<ClientSessionVisitor>(generic_session, state);
        },
        /*datagram_observer=*/nullptr, crypto_config());
  }

  void InitializeSession() override {
    auto* session =
        static_cast<quic::QuicGenericClientSession*>(this->session());
    session->Initialize();
    session->connection()->sent_packet_manager().SetSendAlgorithm(
        ParseCongestionControl(options_.congestion_control));
    state_->session = session;
    session->CryptoConnect();
  }

  bool HasActiveRequests() override { return connected(); }

 private:
  Options options_;
  ClientState* state_;
};

struct SharedSessionCacheState {
  quic::QuicClientSessionCache cache;
  size_t insert_count = 0;
  size_t lookup_hits = 0;
};

class SharedSessionCache : public quic::SessionCache {
 public:
  explicit SharedSessionCache(std::shared_ptr<SharedSessionCacheState> state)
      : state_(std::move(state)) {}

  void Insert(const quic::QuicServerId& server_id,
              bssl::UniquePtr<SSL_SESSION> session,
              const quic::TransportParameters& params,
              const quic::ApplicationState* application_state) override {
    state_->cache.Insert(server_id, std::move(session), params,
                         application_state);
    ++state_->insert_count;
  }

  std::unique_ptr<quic::QuicResumptionState> Lookup(
      const quic::QuicServerId& server_id, quic::QuicWallTime now,
      const SSL_CTX* ctx) override {
    auto result = state_->cache.Lookup(server_id, now, ctx);
    if (result != nullptr) ++state_->lookup_hits;
    return result;
  }

  void ClearEarlyData(const quic::QuicServerId& server_id) override {
    state_->cache.ClearEarlyData(server_id);
  }
  void OnNewTokenReceived(const quic::QuicServerId& server_id,
                          absl::string_view token) override {
    state_->cache.OnNewTokenReceived(server_id, token);
  }
  void RemoveExpiredEntries(quic::QuicWallTime now) override {
    state_->cache.RemoveExpiredEntries(now);
  }
  void Clear() override { state_->cache.Clear(); }
  size_t GetSize() const override { return state_->cache.GetSize(); }
  size_t GetMaxSize() const override { return state_->cache.GetMaxSize(); }
  void UpdateMaxSize(size_t max_entries) override {
    state_->cache.UpdateMaxSize(max_entries);
  }

 private:
  std::shared_ptr<SharedSessionCacheState> state_;
};

struct HandshakeRecord {
  double handshake_seconds = 0.0;
  double data_completion_seconds = 0.0;
  bool early_data_attempted = false;
  bool early_data_accepted = false;
  bool resumption_attempted = false;
  bool is_resumption = false;
};

int RunHandshakeClient(const Options& options) {
  quic::QuicSocketAddress server_address =
      quic::tools::LookupAddress(0, options.host, std::to_string(options.port));
  if (!server_address.IsInitialized()) {
    std::cerr << "Failed to resolve " << options.host << std::endl;
    return 1;
  }
  quic::QuicServerId server_id(options.server_name,
                               static_cast<uint16_t>(options.port));
  auto config = MakeQuicConfig(options);
  auto event_loop =
      quic::GetDefaultEventLoop()->Create(quic::QuicDefaultClock::Get());
  auto cache_state = std::make_shared<SharedSessionCacheState>();
  const bool needs_prime = options.handshake_mode != "cold";
  const int total_connections = ExpectedHandshakeConnections(options);
  const std::string payload(
      static_cast<size_t>(options.handshake_payload_bytes), 'H');
  const Clock::time_point deadline =
      Clock::now() +
      std::chrono::duration_cast<Clock::duration>(
          std::chrono::duration<double>(options.timeout_seconds));
  const CpuUsage process_cpu_start = GetCpuUsage();
  const CpuUsage transfer_cpu_start = process_cpu_start;
  std::vector<HandshakeRecord> records;
  std::vector<QuicStats> stats_parts;
  SocketBufferInfo socket_buffer;
  uint64_t bytes_sent = 0;
  bool failed = false;
  std::string error;

  for (int connection_index = 0;
       connection_index < total_connections && !failed; ++connection_index) {
    ClientState state;
    state.expected_streams = 1;
    std::unique_ptr<quic::SessionCache> session_cache;
    if (needs_prime) {
      session_cache = std::make_unique<SharedSessionCache>(cache_state);
    }
    auto client = std::make_unique<QuicBenchClient>(
        server_address, server_id, SupportedQuicVersions(options), config,
        event_loop.get(), std::make_unique<quic::FakeProofVerifier>(), options,
        &state, std::move(session_cache));
    if (!client->Initialize()) {
      error = "Failed to initialize handshake client";
      failed = true;
      break;
    }
    if (options.max_packet_size > 0) {
      client->set_initial_max_packet_length(options.max_packet_size);
    }
    socket_buffer = state.socket_buffer;
    const bool measured = !needs_prime || connection_index > 0;
    const size_t inserts_before = cache_state->insert_count;
    const Clock::time_point attempt_start = Clock::now();
    client->StartConnect();

    bool payload_written = false;
    bool payload_fin_sent = false;
    webtransport::Stream* pending_stream = nullptr;
    auto* session =
        static_cast<quic::QuicGenericClientSession*>(client->session());

    if (measured && options.handshake_mode == "0rtt" && session != nullptr) {
      webtransport::Stream* early_stream =
          session->OpenOutgoingUnidirectionalStream();
      if (early_stream != nullptr) {
        early_stream->SetVisitor(std::make_unique<ClientStreamVisitor>(&state));
        if (early_stream->Write(payload)) {
          payload_written = true;
          state.early_data_attempted = true;
          bytes_sent += payload.size();
          pending_stream = early_stream;
          if (early_stream->SendFin()) {
            payload_fin_sent = true;
          }
        }
      }
    }

    bool ready_seen = false;
    double handshake_seconds = 0.0;
    double data_completion_seconds = 0.0;
    while (Clock::now() < deadline) {
      if (state.failed) break;
      if (!ready_seen && state.session_ready) {
        ready_seen = true;
        handshake_seconds = SecondsBetween(attempt_start, Clock::now());
        state.early_data_accepted =
            state.early_data_attempted && client->EarlyDataAccepted();
        state.resumption_attempted = client->ResumptionAttempted();
        state.is_resumption = client->IsResumption();
      }
      if (ready_seen && !payload_written) {
        auto* ready_session =
            static_cast<quic::QuicGenericClientSession*>(client->session());
        if (ready_session != nullptr) {
          webtransport::Stream* stream =
              ready_session->OpenOutgoingUnidirectionalStream();
          if (stream != nullptr) {
            stream->SetVisitor(std::make_unique<ClientStreamVisitor>(&state));
            if (stream->Write(payload)) {
              payload_written = true;
              bytes_sent += payload.size();
              pending_stream = stream;
            }
          }
        }
      }
      if (payload_written && payload_fin_sent && state.acked_streams >= 1) {
        data_completion_seconds = SecondsBetween(attempt_start, Clock::now());
        break;
      }
      if (!client->connected() && !state.session_ready) {
        state.failed = true;
        if (state.error.empty()) {
          state.error = "QUIC connection closed during handshake attempt";
        }
        break;
      }
      if (pending_stream != nullptr && !payload_fin_sent &&
          pending_stream->CanWrite()) {
        if (pending_stream->SendFin()) {
          payload_fin_sent = true;
        }
      }
      event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(1));
    }

    if (state.failed || !ready_seen || !payload_written || !payload_fin_sent ||
        state.acked_streams < 1) {
      if (!state.failed) {
        if (!ready_seen) {
          state.error = "Timed out waiting for handshake";
        } else if (!payload_written || !payload_fin_sent) {
          state.error = "Failed to send handshake payload";
        } else {
          state.error = "Timed out waiting for handshake payload ack";
        }
        state.failed = true;
      }
      if (error.empty()) error = state.error;
      failed = true;
      if (state.session != nullptr) {
        stats_parts.push_back(GetQuicStats(state.session->connection()));
      }
      break;
    }

    if (measured) {
      records.push_back(HandshakeRecord{
          handshake_seconds,
          data_completion_seconds,
          state.early_data_attempted,
          state.early_data_accepted,
          state.resumption_attempted,
          state.is_resumption,
      });
    }
    if (state.session != nullptr) {
      stats_parts.push_back(GetQuicStats(state.session->connection()));
    }

    if (needs_prime && connection_index + 1 < total_connections) {
      const Clock::time_point cache_deadline =
          std::min(deadline, Clock::now() + std::chrono::seconds(1));
      while (cache_state->insert_count <= inserts_before &&
             Clock::now() < cache_deadline) {
        event_loop->RunEventLoopOnce(
            quic::QuicTime::Delta::FromMilliseconds(5));
      }
      if (cache_state->insert_count <= inserts_before) {
        std::cerr << "Warning: no session ticket cached after handshake "
                  << connection_index << std::endl;
      }
    }
  }

  if (records.size() != static_cast<size_t>(options.handshake_iterations)) {
    failed = true;
    if (error.empty()) {
      error = "Did not complete all measured handshakes";
    }
  }
  std::vector<double> handshake_latencies;
  std::vector<double> early_data_latencies;
  int early_data_attempted = 0;
  int early_data_accepted = 0;
  int resumption_attempted = 0;
  int resumption_succeeded = 0;
  for (const HandshakeRecord& record : records) {
    handshake_latencies.push_back(record.handshake_seconds);
    if (record.early_data_attempted) {
      ++early_data_attempted;
      early_data_latencies.push_back(record.data_completion_seconds);
      if (record.early_data_accepted) ++early_data_accepted;
    }
    if (record.resumption_attempted) ++resumption_attempted;
    if (record.is_resumption) ++resumption_succeeded;
  }
  const LatencySummary handshake_summary =
      SummarizeLatencies(handshake_latencies);
  const LatencySummary early_data_summary =
      SummarizeLatencies(early_data_latencies);
  const QuicStats quic_stats = AggregateQuicStats(stats_parts);
  const CpuUsage process_cpu = CpuDiff(process_cpu_start, GetCpuUsage());
  const CpuUsage transfer_cpu = CpuDiff(transfer_cpu_start, GetCpuUsage());
  const double early_data_acceptance_rate =
      early_data_attempted > 0 ? static_cast<double>(early_data_accepted) *
                                     100.0 / early_data_attempted
                               : 0.0;

  std::ostringstream out;
  out << std::setprecision(9);
  out << "{"
      << "\"role\":\"client\","
      << "\"status\":\"" << (failed ? "error" : "ok") << "\","
      << "\"error\":\"" << JsonEscape(error) << "\","
      << "\"transport\":\"QUIC\","
      << "\"implementation\":\"QUICHE\","
      << "\"workload\":\"handshake\","
      << "\"quic_version\":\""
      << quic::ParsedQuicVersionToString(SelectedQuicVersion(options)) << "\","
      << "\"alpn\":\"" << JsonEscape(options.alpn) << "\","
      << "\"host\":\"" << JsonEscape(options.host) << "\","
      << "\"port\":" << options.port << ","
      << "\"congestion_control\":\""
      << JsonEscape(CongestionControlName(
             ParseCongestionControl(options.congestion_control)))
      << "\","
      << "\"handshake_mode\":\"" << JsonEscape(options.handshake_mode) << "\","
      << "\"connections\":" << total_connections << ","
      << "\"handshake_count\":" << records.size() << ","
      << "\"streams\":1,"
      << "\"total_streams\":" << total_connections << ","
      << "\"handshake_payload_bytes\":" << options.handshake_payload_bytes
      << ","
      << "\"socket_buffer_requested_bytes\":" << socket_buffer.requested_bytes
      << ","
      << "\"socket_buffer_effective_receive_bytes\":"
      << socket_buffer.effective_receive_bytes << ","
      << "\"socket_buffer_effective_send_bytes\":"
      << socket_buffer.effective_send_bytes << ","
      << "\"bytes_sent\":" << bytes_sent << ","
      << "\"handshake_latency_mean_seconds\":" << handshake_summary.mean_seconds
      << ","
      << "\"handshake_latency_min_seconds\":" << handshake_summary.min_seconds
      << ","
      << "\"handshake_latency_p50_seconds\":" << handshake_summary.p50_seconds
      << ","
      << "\"handshake_latency_p90_seconds\":" << handshake_summary.p90_seconds
      << ","
      << "\"handshake_latency_p99_seconds\":" << handshake_summary.p99_seconds
      << ","
      << "\"handshake_latency_max_seconds\":" << handshake_summary.max_seconds
      << ","
      << "\"early_data_attempted\":" << early_data_attempted << ","
      << "\"early_data_accepted\":" << early_data_accepted << ","
      << "\"early_data_accepted_rate\":" << early_data_acceptance_rate << ","
      << "\"early_data_completion_mean_seconds\":"
      << early_data_summary.mean_seconds << ","
      << "\"early_data_completion_p50_seconds\":"
      << early_data_summary.p50_seconds << ","
      << "\"early_data_completion_p90_seconds\":"
      << early_data_summary.p90_seconds << ","
      << "\"early_data_completion_p99_seconds\":"
      << early_data_summary.p99_seconds << ","
      << "\"resumption_attempted\":" << resumption_attempted << ","
      << "\"resumption_count\":" << resumption_succeeded << ","
      << "\"handshakes\":[";
  for (size_t i = 0; i < records.size(); ++i) {
    if (i > 0) out << ",";
    const HandshakeRecord& record = records[i];
    out << "{"
        << "\"handshake_seconds\":" << record.handshake_seconds << ","
        << "\"data_completion_seconds\":" << record.data_completion_seconds
        << ","
        << "\"early_data_attempted\":"
        << (record.early_data_attempted ? "true" : "false") << ","
        << "\"early_data_accepted\":"
        << (record.early_data_accepted ? "true" : "false") << ","
        << "\"resumption_attempted\":"
        << (record.resumption_attempted ? "true" : "false") << ","
        << "\"is_resumption\":" << (record.is_resumption ? "true" : "false")
        << "}";
  }
  out << "],"
      << "\"cpu\":";
  WriteCpuJson(out, process_cpu, transfer_cpu);
  out << ",\"quic\":";
  WriteQuicStatsJson(out, quic_stats);
  out << "}";
  WriteJsonFile(options.output, out.str());
  return failed ? 2 : 0;
}

int RunClient(const Options& options) {
  quic::QuicSocketAddress server_address =
      quic::tools::LookupAddress(0, options.host, std::to_string(options.port));
  if (!server_address.IsInitialized()) {
    std::cerr << "Failed to resolve " << options.host << std::endl;
    return 1;
  }
  if (options.connections <= 0 || options.streams <= 0 ||
      options.chunk_bytes <= 0 || options.request_bytes <= 0 ||
      options.socket_buffer_bytes <= 0) {
    std::cerr << "--connections, --streams, --chunk_bytes, --request_bytes, "
                 "and --socket_buffer_bytes must be positive."
              << std::endl;
    return 1;
  }
  if (options.workload == "handshake") {
    return RunHandshakeClient(options);
  }
  quic::QuicServerId server_id(options.server_name,
                               static_cast<uint16_t>(options.port));
  auto config = MakeQuicConfig(options);
  auto event_loop =
      quic::GetDefaultEventLoop()->Create(quic::QuicDefaultClock::Get());
  std::vector<ClientState> states(options.connections);
  std::vector<std::unique_ptr<QuicBenchClient>> clients;
  clients.reserve(options.connections);
  const CpuUsage process_cpu_start = GetCpuUsage();

  for (int i = 0; i < options.connections; ++i) {
    states[i].expected_streams = options.streams;
    clients.push_back(std::make_unique<QuicBenchClient>(
        server_address, server_id, SupportedQuicVersions(options), config,
        event_loop.get(), std::make_unique<quic::FakeProofVerifier>(), options,
        &states[i]));
    if (!clients.back()->Initialize()) {
      std::cerr << "Failed to initialize QUIC client " << i << std::endl;
      return 1;
    }
    if (options.max_packet_size > 0) {
      clients.back()->set_initial_max_packet_length(options.max_packet_size);
    }
  }

  const Clock::time_point handshake_start = Clock::now();
  for (auto& client : clients) {
    client->StartConnect();
  }
  const Clock::time_point deadline =
      Clock::now() +
      std::chrono::duration_cast<Clock::duration>(
          std::chrono::duration<double>(options.timeout_seconds));
  bool all_ready = false;
  bool handshake_failed = false;
  while (Clock::now() < deadline) {
    all_ready = true;
    for (int i = 0; i < options.connections; ++i) {
      if (states[i].failed) {
        handshake_failed = true;
        break;
      }
      if (!states[i].session_ready) {
        all_ready = false;
        if (!clients[i]->connected()) {
          states[i].failed = true;
          if (states[i].error.empty()) {
            states[i].error = "QUIC connection closed during handshake";
          }
          handshake_failed = true;
          break;
        }
      }
    }
    if (handshake_failed || all_ready) break;
    event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(50));
  }
  if (handshake_failed || !all_ready) {
    for (const ClientState& state : states) {
      if (!state.error.empty()) {
        std::cerr << state.error << std::endl;
        break;
      }
    }
    std::cerr << "QUIC handshake failed or timed out for "
              << options.connections << " connection(s)." << std::endl;
    return 1;
  }
  const double handshake_seconds =
      SecondsBetween(handshake_start, Clock::now());

  if (options.workload == "rr") {
    std::vector<RrSlot> rr_slots;
    rr_slots.reserve(static_cast<size_t>(options.connections) *
                     static_cast<size_t>(options.streams));
    for (int connection_index = 0; connection_index < options.connections;
         ++connection_index) {
      quic::QuicGenericSessionBase* session = states[connection_index].session;
      if (session == nullptr) {
        std::cerr << "No QUIC session created for connection "
                  << connection_index << std::endl;
        return 1;
      }
      for (int stream_index = 0; stream_index < options.streams;
           ++stream_index) {
        webtransport::Stream* stream =
            session->OpenOutgoingBidirectionalStream();
        if (stream == nullptr) {
          std::cerr << "Failed to open bidirectional RR stream " << stream_index
                    << " on connection " << connection_index << std::endl;
          return 1;
        }
        rr_slots.push_back(
            RrSlot{stream, &states[connection_index], 0, false, false, {}});
        stream->SetVisitor(
            std::make_unique<ClientRrStreamVisitor>(&rr_slots.back()));
      }
    }

    const std::string request(static_cast<size_t>(options.request_bytes), 'R');
    uint64_t bytes_sent = 0;
    uint64_t bytes_received = 0;
    size_t requests_sent = 0;
    size_t requests_completed = 0;
    std::vector<double> latencies;
    const Clock::time_point transfer_start = Clock::now();
    const CpuUsage transfer_cpu_start = GetCpuUsage();
    const Clock::time_point rr_deadline =
        transfer_start +
        std::chrono::duration_cast<Clock::duration>(
            std::chrono::duration<double>(options.duration_seconds));
    bool failed = false;

    auto check_connections = [&](const char* context) {
      for (int i = 0; i < options.connections; ++i) {
        if (states[i].failed) return false;
        if (!clients[i]->connected()) {
          states[i].failed = true;
          if (states[i].error.empty()) {
            states[i].error =
                std::string("QUIC connection closed while ") + context;
          }
          return false;
        }
      }
      return true;
    };

    auto maybe_record_response = [&](RrSlot& slot, Clock::time_point now) {
      if (!slot.outstanding ||
          slot.bytes_received < static_cast<size_t>(options.request_bytes)) {
        return;
      }
      latencies.push_back(SecondsBetween(slot.request_start, now));
      bytes_received += slot.bytes_received;
      slot.bytes_received = 0;
      slot.outstanding = false;
      ++requests_completed;
    };

    while (Clock::now() < rr_deadline && !failed) {
      for (RrSlot& slot : rr_slots) {
        if (failed) break;
        if (slot.outstanding) continue;
        if (!slot.stream->CanWrite()) continue;
        if (!slot.stream->Write(request)) {
          slot.state->failed = true;
          slot.state->error = "RR stream Write failed";
          failed = true;
          break;
        }
        slot.outstanding = true;
        slot.bytes_received = 0;
        slot.request_start = Clock::now();
        bytes_sent += request.size();
        ++requests_sent;
      }
      if (failed) break;
      if (!check_connections("running RR")) {
        failed = true;
        break;
      }
      event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(1));
      const Clock::time_point now = Clock::now();
      for (RrSlot& slot : rr_slots) {
        maybe_record_response(slot, now);
      }
    }

    const Clock::time_point response_deadline =
        std::min(deadline, rr_deadline + std::chrono::seconds(2));
    while (!failed && Clock::now() < response_deadline) {
      bool any_outstanding = false;
      for (const RrSlot& slot : rr_slots) {
        if (slot.outstanding) {
          any_outstanding = true;
          break;
        }
      }
      if (!any_outstanding) break;
      if (!check_connections("draining RR")) {
        failed = true;
        break;
      }
      event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(1));
      const Clock::time_point now = Clock::now();
      for (RrSlot& slot : rr_slots) {
        maybe_record_response(slot, now);
      }
    }
    for (RrSlot& slot : rr_slots) {
      if (slot.outstanding && !failed) {
        slot.state->failed = true;
        slot.state->error = "Timed out waiting for RR response";
        failed = true;
      }
    }
    const Clock::time_point transfer_end = Clock::now();
    const CpuUsage transfer_cpu = CpuDiff(transfer_cpu_start, GetCpuUsage());

    std::vector<bool> fin_sent(rr_slots.size(), false);
    bool all_fin_acked = false;
    const Clock::time_point fin_deadline =
        std::min(deadline, Clock::now() + std::chrono::seconds(5));
    while (!failed && !all_fin_acked && Clock::now() < fin_deadline) {
      bool sent_any = false;
      for (size_t i = 0; i < rr_slots.size(); ++i) {
        if (!fin_sent[i] && rr_slots[i].stream->CanWrite() &&
            rr_slots[i].stream->SendFin()) {
          fin_sent[i] = true;
          sent_any = true;
        }
      }
      all_fin_acked = true;
      for (int i = 0; i < options.connections; ++i) {
        if (states[i].acked_streams < states[i].expected_streams) {
          all_fin_acked = false;
          if (states[i].failed) {
            failed = true;
            break;
          }
          if (!clients[i]->connected()) {
            states[i].failed = true;
            if (states[i].error.empty()) {
              states[i].error = "QUIC connection closed while draining RR";
            }
            failed = true;
            break;
          }
        }
      }
      if (failed || all_fin_acked) break;
      if (!sent_any) {
        event_loop->RunEventLoopOnce(
            quic::QuicTime::Delta::FromMilliseconds(50));
      }
    }
    if (!failed && !all_fin_acked) {
      failed = true;
      for (int i = 0; i < options.connections; ++i) {
        if (states[i].acked_streams < states[i].expected_streams &&
            states[i].error.empty()) {
          states[i].failed = true;
          states[i].error = "Timed out waiting for RR stream FIN ack";
        }
      }
    }

    std::vector<QuicStats> stats_parts;
    stats_parts.reserve(options.connections);
    std::string error;
    size_t total_acked = 0;
    for (int i = 0; i < options.connections; ++i) {
      total_acked += states[i].acked_streams;
      failed = failed || states[i].failed;
      if (error.empty() && !states[i].error.empty()) {
        error = states[i].error;
      }
      if (states[i].session != nullptr) {
        stats_parts.push_back(GetQuicStats(states[i].session->connection()));
      }
    }
    const QuicStats quic_stats = AggregateQuicStats(stats_parts);
    const CpuUsage process_cpu = CpuDiff(process_cpu_start, GetCpuUsage());
    const double transfer_seconds =
        SecondsBetween(transfer_start, transfer_end);
    const double throughput_mbps =
        transfer_seconds > 0.0
            ? static_cast<double>(bytes_sent) * 8.0 / transfer_seconds / 1e6
            : 0.0;
    const double response_throughput_mbps =
        transfer_seconds > 0.0
            ? static_cast<double>(bytes_received) * 8.0 / transfer_seconds / 1e6
            : 0.0;
    const double requests_per_second =
        transfer_seconds > 0.0
            ? static_cast<double>(requests_completed) / transfer_seconds
            : 0.0;
    const LatencySummary latency = SummarizeLatencies(latencies);
    const SocketBufferInfo socket_buffer = states[0].socket_buffer;

    std::ostringstream out;
    out << std::setprecision(9);
    out << "{"
        << "\"role\":\"client\","
        << "\"status\":\"" << (failed ? "error" : "ok") << "\","
        << "\"error\":\"" << JsonEscape(error) << "\","
        << "\"transport\":\"QUIC\","
        << "\"implementation\":\"QUICHE\","
        << "\"workload\":\"rr\","
        << "\"quic_version\":\""
        << quic::ParsedQuicVersionToString(SelectedQuicVersion(options))
        << "\","
        << "\"alpn\":\"" << JsonEscape(options.alpn) << "\","
        << "\"host\":\"" << JsonEscape(options.host) << "\","
        << "\"port\":" << options.port << ","
        << "\"congestion_control\":\""
        << JsonEscape(CongestionControlName(
               ParseCongestionControl(options.congestion_control)))
        << "\","
        << "\"connections\":" << options.connections << ","
        << "\"streams\":" << options.streams << ","
        << "\"total_streams\":" << options.connections * options.streams << ","
        << "\"request_bytes\":" << options.request_bytes << ","
        << "\"socket_buffer_requested_bytes\":" << socket_buffer.requested_bytes
        << ","
        << "\"socket_buffer_effective_receive_bytes\":"
        << socket_buffer.effective_receive_bytes << ","
        << "\"socket_buffer_effective_send_bytes\":"
        << socket_buffer.effective_send_bytes << ","
        << "\"max_packet_size\":" << options.max_packet_size << ","
        << "\"stream_window_bytes\":" << options.stream_window_bytes << ","
        << "\"connection_window_bytes\":" << options.connection_window_bytes
        << ","
        << "\"handshake_seconds\":" << handshake_seconds << ","
        << "\"duration_seconds\":" << transfer_seconds << ","
        << "\"bytes_sent\":" << bytes_sent << ","
        << "\"bytes_received\":" << bytes_received << ","
        << "\"requests_sent\":" << requests_sent << ","
        << "\"requests_completed\":" << requests_completed << ","
        << "\"requests_per_second\":" << requests_per_second << ","
        << "\"throughput_mbps\":" << throughput_mbps << ","
        << "\"response_throughput_mbps\":" << response_throughput_mbps << ","
        << "\"latency_mean_seconds\":" << latency.mean_seconds << ","
        << "\"latency_min_seconds\":" << latency.min_seconds << ","
        << "\"latency_p50_seconds\":" << latency.p50_seconds << ","
        << "\"latency_p90_seconds\":" << latency.p90_seconds << ","
        << "\"latency_p99_seconds\":" << latency.p99_seconds << ","
        << "\"latency_max_seconds\":" << latency.max_seconds << ","
        << "\"streams_acked\":" << total_acked << ","
        << "\"cpu\":";
    WriteCpuJson(out, process_cpu, transfer_cpu);
    out << ",\"quic\":";
    WriteQuicStatsJson(out, quic_stats);
    out << "}";
    WriteJsonFile(options.output, out.str());
    return failed ? 2 : 0;
  }

  struct StreamSlot {
    webtransport::Stream* stream;
    ClientState* state;
  };
  std::vector<StreamSlot> slots;
  slots.reserve(static_cast<size_t>(options.connections) *
                static_cast<size_t>(options.streams));
  for (int connection_index = 0; connection_index < options.connections;
       ++connection_index) {
    quic::QuicGenericSessionBase* session = states[connection_index].session;
    if (session == nullptr) {
      std::cerr << "No QUIC session created for connection " << connection_index
                << std::endl;
      return 1;
    }
    for (int stream_index = 0; stream_index < options.streams; ++stream_index) {
      webtransport::Stream* stream =
          session->OpenOutgoingUnidirectionalStream();
      if (stream == nullptr) {
        std::cerr << "Failed to open outgoing QUIC stream " << stream_index
                  << " on connection " << connection_index << std::endl;
        return 1;
      }
      stream->SetVisitor(
          std::make_unique<ClientStreamVisitor>(&states[connection_index]));
      slots.push_back({stream, &states[connection_index]});
    }
  }

  if (!options.ready_file.empty() || !options.start_file.empty()) {
    WriteReadyFile(options.ready_file);
    while (!FileExists(options.start_file)) {
      if (Clock::now() >= deadline) {
        std::cerr << "Timed out waiting for start file: " << options.start_file
                  << std::endl;
        return 1;
      }
      event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(10));
    }
  }
  const std::string payload(static_cast<size_t>(options.chunk_bytes), 'Q');
  uint64_t bytes_sent = 0;
  const Clock::time_point transfer_start = Clock::now();
  const CpuUsage transfer_cpu_start = GetCpuUsage();
  const Clock::time_point write_deadline =
      transfer_start +
      std::chrono::duration_cast<Clock::duration>(
          std::chrono::duration<double>(options.duration_seconds));
  bool hit_deadline = false;
  bool failed = false;
  const double target_rate_bytes_per_second =
      options.rate_mbps > 0.0 ? options.rate_mbps * 1e6 / 8.0 : 0.0;
  double pacing_tokens = target_rate_bytes_per_second > 0.0
                             ? static_cast<double>(payload.size())
                             : 0.0;
  const double max_pacing_tokens = static_cast<double>(payload.size()) * 2.0;
  Clock::time_point pacing_last_refill = transfer_start;

  auto wait_for_pacing_token = [&]() -> bool {
    if (target_rate_bytes_per_second <= 0.0) return true;
    while (true) {
      const Clock::time_point now = Clock::now();
      if (now >= write_deadline) return false;
      if (now > pacing_last_refill) {
        const double elapsed = SecondsBetween(pacing_last_refill, now);
        pacing_tokens =
            std::min(max_pacing_tokens,
                     pacing_tokens + elapsed * target_rate_bytes_per_second);
        pacing_last_refill = now;
      }
      if (pacing_tokens >= static_cast<double>(payload.size())) {
        pacing_tokens -= static_cast<double>(payload.size());
        return true;
      }
      const double wait_seconds =
          (static_cast<double>(payload.size()) - pacing_tokens) /
          target_rate_bytes_per_second;
      const double capped_wait_seconds =
          std::max(0.001, std::min(wait_seconds, 0.05));
      event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMicroseconds(
          static_cast<int64_t>(capped_wait_seconds * 1e6)));
      if (Clock::now() >= write_deadline) return false;
    }
  };

  auto check_connections = [&](const char* context) {
    for (int i = 0; i < options.connections; ++i) {
      if (states[i].failed) return false;
      if (!clients[i]->connected()) {
        states[i].failed = true;
        if (states[i].error.empty()) {
          states[i].error =
              std::string("QUIC connection closed while ") + context;
        }
        return false;
      }
    }
    return true;
  };

  while (!hit_deadline && !failed) {
    for (StreamSlot& slot : slots) {
      while (slot.stream->CanWrite()) {
        if (Clock::now() >= write_deadline || !wait_for_pacing_token()) {
          hit_deadline = true;
          break;
        }
        if (!slot.stream->Write(payload)) {
          slot.state->failed = true;
          slot.state->error = "stream Write failed";
          failed = true;
          break;
        }
        bytes_sent += payload.size();
      }
      if (hit_deadline || failed) break;
    }
    if (hit_deadline || failed) break;
    if (!check_connections("writing")) {
      failed = true;
      break;
    }
    event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(50));
  }
  const Clock::time_point write_end = Clock::now();
  const double write_seconds = SecondsBetween(transfer_start, write_end);
  for (int i = 0; i < options.connections; ++i) {
    failed = failed || states[i].failed;
  }

  // Send FIN on every stream and wait for all write sides to be acknowledged.
  std::vector<bool> fin_sent(slots.size(), false);
  bool all_acked = false;
  while (!failed && !all_acked && Clock::now() < deadline) {
    bool sent_any = false;
    for (size_t i = 0; i < slots.size(); ++i) {
      if (!fin_sent[i] && slots[i].stream->CanWrite()) {
        if (slots[i].stream->SendFin()) {
          fin_sent[i] = true;
          sent_any = true;
        }
      }
    }
    all_acked = true;
    for (int i = 0; i < options.connections; ++i) {
      if (states[i].acked_streams < states[i].expected_streams) {
        all_acked = false;
        if (states[i].failed) {
          failed = true;
          break;
        }
        if (!clients[i]->connected()) {
          states[i].failed = true;
          if (states[i].error.empty()) {
            states[i].error = "QUIC connection closed while draining";
          }
          failed = true;
          break;
        }
      }
    }
    if (failed || all_acked) break;
    if (!sent_any) {
      event_loop->RunEventLoopOnce(quic::QuicTime::Delta::FromMilliseconds(50));
    }
  }
  if (!failed && !all_acked) {
    for (int i = 0; i < options.connections; ++i) {
      if (states[i].acked_streams < states[i].expected_streams) {
        states[i].failed = true;
        states[i].error = "Timed out waiting for stream FIN acknowledgement";
      }
    }
    failed = true;
  }
  const Clock::time_point transfer_end = Clock::now();
  const CpuUsage transfer_cpu = CpuDiff(transfer_cpu_start, GetCpuUsage());
  const double transfer_seconds = SecondsBetween(transfer_start, transfer_end);

  std::vector<QuicStats> stats_parts;
  stats_parts.reserve(options.connections);
  size_t total_acked = 0;
  std::string error;
  for (int i = 0; i < options.connections; ++i) {
    total_acked += states[i].acked_streams;
    failed = failed || states[i].failed;
    if (error.empty() && !states[i].error.empty()) {
      error = states[i].error;
    }
    if (states[i].session != nullptr) {
      stats_parts.push_back(GetQuicStats(states[i].session->connection()));
    }
  }
  const QuicStats quic_stats = AggregateQuicStats(stats_parts);
  const CpuUsage process_cpu = CpuDiff(process_cpu_start, GetCpuUsage());
  const double throughput_mbps =
      write_seconds > 0.0
          ? static_cast<double>(bytes_sent) * 8.0 / write_seconds / 1e6
          : 0.0;
  const SocketBufferInfo socket_buffer = states[0].socket_buffer;

  std::ostringstream out;
  out << std::setprecision(9);
  out << "{"
      << "\"role\":\"client\","
      << "\"status\":\"" << (failed ? "error" : "ok") << "\","
      << "\"error\":\"" << JsonEscape(error) << "\","
      << "\"transport\":\"QUIC\","
      << "\"implementation\":\"QUICHE\","
      << "\"workload\":\"" << JsonEscape(options.workload) << "\","
      << "\"quic_version\":\""
      << quic::ParsedQuicVersionToString(SelectedQuicVersion(options)) << "\","
      << "\"alpn\":\"" << JsonEscape(options.alpn) << "\","
      << "\"host\":\"" << JsonEscape(options.host) << "\","
      << "\"port\":" << options.port << ","
      << "\"congestion_control\":\""
      << JsonEscape(CongestionControlName(
             ParseCongestionControl(options.congestion_control)))
      << "\","
      << "\"connections\":" << options.connections << ","
      << "\"streams\":" << options.streams << ","
      << "\"total_streams\":" << options.connections * options.streams << ","
      << "\"chunk_bytes\":" << options.chunk_bytes << ","
      << "\"rate_mbps\":" << options.rate_mbps << ","
      << "\"socket_buffer_requested_bytes\":" << socket_buffer.requested_bytes
      << ","
      << "\"socket_buffer_effective_receive_bytes\":"
      << socket_buffer.effective_receive_bytes << ","
      << "\"socket_buffer_effective_send_bytes\":"
      << socket_buffer.effective_send_bytes << ","
      << "\"max_packet_size\":" << options.max_packet_size << ","
      << "\"stream_window_bytes\":" << options.stream_window_bytes << ","
      << "\"connection_window_bytes\":" << options.connection_window_bytes
      << ","
      << "\"handshake_seconds\":" << handshake_seconds << ","
      << "\"duration_seconds\":" << write_seconds << ","
      << "\"transfer_duration_seconds\":" << transfer_seconds << ","
      << "\"bytes_sent\":" << bytes_sent << ","
      << "\"throughput_mbps\":" << throughput_mbps << ","
      << "\"streams_acked\":" << total_acked << ","
      << "\"cpu\":";
  WriteCpuJson(out, process_cpu, transfer_cpu);
  out << ",\"quic\":";
  WriteQuicStatsJson(out, quic_stats);
  out << "}";

  WriteJsonFile(options.output, out.str());
  return failed ? 2 : 0;
}

Options ParseOptions(const std::string& mode) {
  Options options;
  options.mode = mode;
  options.host = quiche::GetQuicheCommandLineFlag(FLAGS_host);
  options.port = quiche::GetQuicheCommandLineFlag(FLAGS_port);
  options.server_name = quiche::GetQuicheCommandLineFlag(FLAGS_server_name);
  options.alpn = quiche::GetQuicheCommandLineFlag(FLAGS_alpn);
  options.quic_version = quiche::GetQuicheCommandLineFlag(FLAGS_quic_version);
  options.cert_file = quiche::GetQuicheCommandLineFlag(FLAGS_cert_file);
  options.key_file = quiche::GetQuicheCommandLineFlag(FLAGS_key_file);
  options.connections = quiche::GetQuicheCommandLineFlag(FLAGS_connections);
  options.streams = quiche::GetQuicheCommandLineFlag(FLAGS_streams);
  options.workload = quiche::GetQuicheCommandLineFlag(FLAGS_workload);
  options.duration_seconds =
      quiche::GetQuicheCommandLineFlag(FLAGS_duration_seconds);
  options.chunk_bytes = quiche::GetQuicheCommandLineFlag(FLAGS_chunk_bytes);
  options.request_bytes = quiche::GetQuicheCommandLineFlag(FLAGS_request_bytes);
  options.socket_buffer_bytes =
      quiche::GetQuicheCommandLineFlag(FLAGS_socket_buffer_bytes);
  options.rate_mbps = quiche::GetQuicheCommandLineFlag(FLAGS_rate_mbps);
  options.handshake_mode =
      quiche::GetQuicheCommandLineFlag(FLAGS_handshake_mode);
  options.handshake_iterations =
      quiche::GetQuicheCommandLineFlag(FLAGS_handshake_iterations);
  options.handshake_payload_bytes =
      quiche::GetQuicheCommandLineFlag(FLAGS_handshake_payload_bytes);
  options.congestion_control =
      quiche::GetQuicheCommandLineFlag(FLAGS_congestion_control);
  options.stream_window_bytes =
      quiche::GetQuicheCommandLineFlag(FLAGS_stream_window_bytes);
  options.connection_window_bytes =
      quiche::GetQuicheCommandLineFlag(FLAGS_connection_window_bytes);
  options.max_packet_size =
      quiche::GetQuicheCommandLineFlag(FLAGS_max_packet_size);
  options.timeout_seconds =
      quiche::GetQuicheCommandLineFlag(FLAGS_timeout_seconds);
  options.server_grace_seconds =
      quiche::GetQuicheCommandLineFlag(FLAGS_server_grace_seconds);
  options.idle_timeout_seconds =
      quiche::GetQuicheCommandLineFlag(FLAGS_idle_timeout_seconds);
  options.output = quiche::GetQuicheCommandLineFlag(FLAGS_output);
  options.ready_file = quiche::GetQuicheCommandLineFlag(FLAGS_ready_file);
  options.start_file = quiche::GetQuicheCommandLineFlag(FLAGS_start_file);
  return options;
}

}  // namespace

int main(int argc, char* argv[]) {
  quiche::QuicheSystemEventLoop system_event_loop("quic_bench");
  const char* usage =
      "Usage: quic_bench [options] server|client\n"
      "\n"
      "Raw QUIC bulk stream benchmark built on Google QUICHE.";
  std::vector<std::string> args =
      quiche::QuicheParseCommandLineFlags(usage, argc, argv);
  if (args.size() != 1 || (args[0] != "server" && args[0] != "client")) {
    quiche::QuichePrintCommandLineFlagHelp(usage);
    return 1;
  }
  const Options options = ParseOptions(args[0]);
  // Validate congestion control early so both roles fail clearly.
  ParseCongestionControl(options.congestion_control);
  if (!IsValidWorkload(options.workload)) {
    std::cerr << "Unsupported --workload: " << options.workload << std::endl;
    return 1;
  }
  if (!IsValidHandshakeMode(options.handshake_mode)) {
    std::cerr << "Unsupported --handshake_mode: " << options.handshake_mode
              << std::endl;
    return 1;
  }
  if (!IsValidQuicVersion(options.quic_version)) {
    std::cerr << "Unsupported --quic_version: " << options.quic_version
              << std::endl;
    return 1;
  }
  if (options.duration_seconds <= 0.0 || options.timeout_seconds <= 0.0 ||
      options.server_grace_seconds < 0.0 || options.connections <= 0 ||
      options.streams <= 0 || options.chunk_bytes <= 0 ||
      options.request_bytes <= 0 || options.socket_buffer_bytes <= 0 ||
      options.rate_mbps < 0.0 || options.handshake_iterations <= 0 ||
      options.handshake_payload_bytes <= 0) {
    std::cerr << "Invalid non-positive duration, timeout, connections, "
                 "streams, chunk/request bytes, socket buffer, handshake "
                 "count/payload, or negative rate."
              << std::endl;
    return 1;
  }
  if (args[0] == "server") {
    return RunServer(options);
  }
  return RunClient(options);
}
