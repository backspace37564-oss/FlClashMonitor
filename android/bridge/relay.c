/*
 * Small, single-use launcher for the Android VPN. The controller is a separate
 * unmodified executable. No network traffic or subscription passes through here.
 */
#define _GNU_SOURCE
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <sys/prctl.h>
#include <stddef.h>
#include <string.h>
#include <unistd.h>
#include <signal.h>
#include <fcntl.h>
#include <stdlib.h>
#include <stdio.h>
#include <errno.h>
#include <limits.h>

int main(int argc, char **argv) {
    if (argc != 5 || !argv[1][0] || argv[2][0]!='/' || argv[3][0]!='/') return 21;
    char *end;
    errno = 0;
    long value = strtol(argv[4], &end, 10);
    if (errno || argv[4][0] < '0' || argv[4][0] > '9' || *end || value < 2 || value > INT_MAX) return 22;
    pid_t parent = (pid_t)value;
    if (prctl(PR_SET_PDEATHSIG, SIGKILL, 0, 0, 0) || getppid() != parent) return 22;
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    size_t len = strlen(argv[1]);
    if (len >= sizeof(addr.sun_path)) return 23;
    memcpy(addr.sun_path + 1, argv[1], len);
    int sock = socket(AF_UNIX, SOCK_STREAM|SOCK_CLOEXEC, 0);
    /* Bound both operations even if the Java handoff timer stops progressing. */
    const struct timeval timeout = { .tv_sec = 4 };
    if (sock < 0 ||
        setsockopt(sock,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof(timeout)) ||
        setsockopt(sock,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof(timeout)) ||
        connect(sock,(struct sockaddr *)&addr,offsetof(struct sockaddr_un,sun_path)+len+1)) return 24;
    struct ucred peer;
    socklen_t size = sizeof(peer);
    if (getsockopt(sock,SOL_SOCKET,SO_PEERCRED,&peer,&size) || size != sizeof(peer) ||
        peer.uid != getuid() || peer.pid != parent) return 25;
    char data = 0;
    union { char buf[CMSG_SPACE(sizeof(int))]; struct cmsghdr align; } aux;
    struct iovec iov = { &data, 1 };
    struct msghdr msg = { .msg_iov=&iov, .msg_iovlen=1, .msg_control=aux.buf, .msg_controllen=sizeof(aux.buf) };
    if (recvmsg(sock, &msg, 0)!=1 || data!=42 || (msg.msg_flags & MSG_CTRUNC)) return 26;
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    if (!c || c->cmsg_level!=SOL_SOCKET || c->cmsg_type!=SCM_RIGHTS || c->cmsg_len != CMSG_LEN(sizeof(int))) return 27;
    int fd;
    memcpy(&fd, CMSG_DATA(c), sizeof(fd));
    close(sock);
    if (fd!=100 && fcntl(fd,F_DUPFD,100)!=100) return 28;
    if (fd!=100) close(fd);
    if (chdir(argv[3])) return 29;
    execl(argv[2],argv[2],"-d",argv[3],"-f","config.yaml",(char *)0);
    return 30;
}
