#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/ptrace.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

static int failures = 0;

static void denied(const char *name, long result) {
    if (result != -1 || errno != EPERM) {
        fprintf(stderr, "%s was not denied with EPERM: result=%ld errno=%d\n",
                name, result, errno);
        failures++;
    }
}

static void terminate(int number) {
    (void)number;
    _exit(0);
}

int main(int argc, char **argv) {
    /* A passive probe must never install the restrictions it is verifying. */
    if (prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) != 1) {
        fprintf(stderr, "no_new_privs was not inherited\n");
        return 126;
    }
    errno = 0;
    int connection = socket(AF_NETLINK, SOCK_RAW, 0);
    denied("AF_NETLINK", connection);
    if (connection >= 0) close(connection);
    errno = 0;
    connection = socket(AF_PACKET, SOCK_RAW, 0);
    denied("AF_PACKET", connection);
    if (connection >= 0) close(connection);

    errno = 0;
    denied("unshare", syscall(SYS_unshare, 0x10000000));
    errno = 0;
    denied("chroot", chroot("/"));
    errno = 0;
    denied("mount", mount("none", "/tmp", "tmpfs", 0, NULL));
    errno = 0;
    denied("umount2", umount2("/proc", MNT_DETACH));
    errno = 0;
    denied("ptrace", ptrace(PTRACE_TRACEME, 0, NULL, NULL));
    errno = 0;
    denied("keyctl", syscall(SYS_keyctl, 0, 0, 0, 0, 0));
    errno = 0;
    denied("bpf", syscall(SYS_bpf, 0, NULL, 0));
    errno = 0;
    denied("perf_event_open", syscall(SYS_perf_event_open, NULL, 0, -1, -1, 0));
    errno = 0;
    denied("userfaultfd", syscall(SYS_userfaultfd, 0));
    errno = 0;
    denied("mknod", mknod("/tmp/denied-device", S_IFCHR | 0600, 259));

    int namespace = open("/proc/self/ns/mnt", O_RDONLY | O_CLOEXEC);
    if (namespace < 0) {
        perror("open own namespace");
        return 126;
    }
    errno = 0;
    denied("setns", syscall(SYS_setns, namespace, 0));
    close(namespace);

#if defined(__x86_64__)
    /* Exercise the compat ABI without needing a separate 32-bit userspace. */
    long result;
    __asm__ volatile("int $0x80" : "=a"(result) : "0"(310L), "b"(0x10000000L) : "memory");
    if (result != -EPERM) {
        fprintf(stderr, "compat unshare was not denied: %ld\n", result);
        failures++;
    }
#endif
    FILE *status = fopen("/proc/self/status", "r");
    if (status == NULL) return 126;
    char line[256];
    while (fgets(line, sizeof(line), status)) {
        unsigned long long capabilities;
        if (sscanf(line, "CapEff:\t%llx", &capabilities) == 1 &&
            (capabilities & ((1ULL << 13) | (1ULL << 27)))) {
            fprintf(stderr, "raw network or device capability was retained\n");
            failures++;
        }
    }
    fclose(status);
    if (failures != 0) return 126;
    puts("PASSIVE_SANDBOX_PROFILE_ACTIVE");
    fflush(stdout);
    if (argc == 2 && strcmp(argv[1], "--hold") == 0) {
        signal(SIGTERM, terminate);
        for (;;) pause();
    }
    if (argc == 3 && strcmp(argv[1], "--exit") == 0) return atoi(argv[2]);
    return 0;
}
