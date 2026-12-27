/*
 * Small, single-use launcher for the Android VPN. The controller is a separate
 * unmodified executable. No network traffic or subscription passes through here.
 */
#define _GNU_SOURCE
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <sys/un.h>
#include <sys/prctl.h>
#include <poll.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <signal.h>
#include <fcntl.h>
#include <stdlib.h>
#include <errno.h>
#include <limits.h>

enum { CORE_FD = 100, HANDOFF_MS = 4000 };

static int64_t now_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) return -1;
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

/* An interrupted connect leaves the socket in an unspecified state. Retry
 * with a fresh one. Linux abstract AF_UNIX connects immediately or fails
 * (EAGAIN for a full backlog) when the socket is nonblocking. */
static int dial(const struct sockaddr_un *addr, socklen_t size, int64_t deadline) {
    for (;;) {
        int64_t now = now_ms();
        if (now < 0 || now >= deadline) return -1;
        int sock = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
        if (sock < 0) return -1;
        if (!connect(sock, (const struct sockaddr *)addr, size)) return sock;
        int interrupted = errno == EINTR;
        close(sock);
        if (!interrupted) return -1;
    }
}

/* SCM_RIGHTS can install descriptors even on a rejected message. On LP64
 * the padding in CMSG_SPACE(sizeof(int)) can hold a second descriptor. */
static int receive_fd(int sock, int64_t deadline, int *received) {
    for (;;) {
        int64_t now = now_ms();
        if (now < 0 || now >= deadline) return 26;
        struct pollfd pfd = { .fd = sock, .events = POLLIN };
        int ready = poll(&pfd, 1, (int)(deadline - now));
        if (ready < 0 && errno == EINTR) continue;
        if (ready <= 0 || !(pfd.revents & POLLIN)) return 26;

        unsigned char data = 0;
        union { unsigned char buf[CMSG_SPACE(sizeof(int))]; struct cmsghdr align; } aux = {0};
        struct iovec iov = { &data, 1 };
        struct msghdr msg = { .msg_iov = &iov, .msg_iovlen = 1,
                              .msg_control = aux.buf, .msg_controllen = sizeof(aux.buf) };
        ssize_t n = recvmsg(sock, &msg, MSG_CMSG_CLOEXEC);
        if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        if (n <= 0 || msg.msg_controllen > sizeof(aux.buf)) return 26;
        struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
        if (!c || c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS ||
            c->cmsg_len < CMSG_LEN(0) || c->cmsg_len > msg.msg_controllen) return 27;
        int valid = n == 1 && data == 42 && !(msg.msg_flags & (MSG_CTRUNC | MSG_TRUNC));
        if (!valid || c->cmsg_len != CMSG_LEN(sizeof(int))) {
            size_t count = (c->cmsg_len - CMSG_LEN(0)) / sizeof(int);
            for (size_t i = 0; i < count; ++i) {
                int extra;
                memcpy(&extra, CMSG_DATA(c) + i * sizeof(int), sizeof(extra));
                close(extra);
            }
            return valid ? 27 : 26;
        }
        memcpy(received, CMSG_DATA(c), sizeof(*received));
        return 0;
    }
}

/* Only the designated descriptor may survive exec. Never overwrite an
 * unrelated open fd if the expected slot was already occupied. */
static int install_fd(int fd, int64_t deadline) {
    int result = -1;
    do {
        int64_t now = now_ms();
        if (now < 0 || now >= deadline) break;
        result = fd == CORE_FD ? fcntl(fd, F_SETFD, 0) : fcntl(fd, F_DUPFD, CORE_FD);
    } while (result < 0 && errno == EINTR);
    if (fd == CORE_FD && result == 0) return 0;
    close(fd);
    if (result == CORE_FD) return 0;
    if (result >= 0) close(result);
    return 28;
}

int main(int argc, char **argv) {
    if (argc != 5 || !argv[1][0] || argv[2][0]!='/' || argv[3][0]!='/') return 21;
    char *end;
    errno = 0;
    long value = strtol(argv[4], &end, 10);
    if (errno || argv[4][0] < '0' || argv[4][0] > '9' || *end || value < 2 || value > INT_MAX) return 22;
    pid_t parent = (pid_t)value;
    if (prctl(PR_SET_PDEATHSIG, (unsigned long)SIGKILL, 0L, 0L, 0L) || getppid() != parent) return 22;
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    size_t len = strnlen(argv[1], sizeof(addr.sun_path));
    if (len >= sizeof(addr.sun_path)) return 23;
    memcpy(addr.sun_path + 1, argv[1], len);
    memset(argv[1], 0, len);
    int64_t start = now_ms();
    if (start < 0) return 24;
    int64_t deadline = start + HANDOFF_MS;
    socklen_t addrlen = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + len + 1);
    int sock = dial(&addr, addrlen, deadline);
    if (sock < 0) return 24;
    struct ucred peer;
    socklen_t size = sizeof(peer);
    int fd = -1, status = 25;
    if (!getsockopt(sock, SOL_SOCKET, SO_PEERCRED, &peer, &size) && size == sizeof(peer) &&
        peer.uid == getuid() && peer.pid == parent)
        status = receive_fd(sock, deadline, &fd);
    close(sock);
    if (status) return status;
    status = install_fd(fd, deadline);
    if (status) return status;
    status = 29;
    if (!chdir(argv[3])) {
        execl(argv[2], argv[2], "-d", argv[3], "-f", "config.yaml", (char *)0);
        status = 30;
    }
    close(CORE_FD);
    return status;
}
