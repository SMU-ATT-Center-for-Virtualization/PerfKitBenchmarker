/*
 * Copyright 2026 PerfKitBenchmarker Authors. All rights reserved.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/*
 * Keep AF_INET/AF_INET6 SOCK_DGRAM sockets on libc while still delegating
 * TCP sockets to libvcl_ldpreload.so. OpenMPI and PMIx create UDP sockets
 * only to enumerate interfaces with ioctl(SIOCGIFCONF); VCL virtual fds
 * do not support those ioctls, which breaks MPI_Init under LD_PRELOAD.
 *
 * Build alongside / deploy before libvcl_ldpreload.so in LD_PRELOAD:
 *   gcc -shared -fPIC -O2 -o libldp_udp_bypass.so ldp_udp_bypass.c -ldl
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>

typedef int (*socket_fn_t)(int, int, int);

static socket_fn_t next_socket_fn;

int socket(int domain, int type, int protocol) {
  int base_type = type & ~(SOCK_CLOEXEC | SOCK_NONBLOCK);

  if ((domain == AF_INET || domain == AF_INET6) &&
      base_type == SOCK_DGRAM) {
    return (int)syscall(SYS_socket, domain, type, protocol);
  }

  if (next_socket_fn == 0) {
    next_socket_fn = (socket_fn_t)dlsym(RTLD_NEXT, "socket");
    if (next_socket_fn == 0) {
      errno = ENOSYS;
      return -1;
    }
  }
  return next_socket_fn(domain, type, protocol);
}
