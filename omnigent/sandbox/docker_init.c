#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>

static void fail(const char *operation) {
    perror(operation);
    exit(126);
}

static void terminate(int number) {
    (void)number;
    _exit(0);
}

static void install_filter(const char *path) {
    int descriptor = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (descriptor < 0) fail("sandbox filter open");
    struct stat status;
    if (fstat(descriptor, &status) < 0) fail("sandbox filter stat");
    if (!S_ISREG(status.st_mode) || status.st_size <= 0 ||
        status.st_size % sizeof(struct sock_filter) != 0 ||
        status.st_size / sizeof(struct sock_filter) > 4096) {
        errno = EINVAL;
        fail("sandbox filter size");
    }
    struct sock_filter *instructions = malloc((size_t)status.st_size);
    if (instructions == NULL) fail("sandbox filter allocation");
    size_t offset = 0;
    while (offset < (size_t)status.st_size) {
        ssize_t count = read(descriptor, (char *)instructions + offset,
                             (size_t)status.st_size - offset);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) fail("sandbox filter read");
        offset += (size_t)count;
    }
    close(descriptor);
    struct sock_fprog program = {
        .len = (unsigned short)(status.st_size / sizeof(struct sock_filter)),
        .filter = instructions,
    };
    if (syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, 0, &program) < 0)
        fail("sandbox filter installation");
    free(instructions);
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "sandbox launcher requires a command\n");
        return 126;
    }
    if (argc == 3 && strcmp(argv[1], "--verify") == 0) {
        const char *profile = getenv("OMNIGENT_DOCKER_PROFILE");
        if (profile == NULL || strcmp(profile, argv[2]) != 0 ||
            prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) != 1) {
            fprintf(stderr, "sandbox runtime admission was not applied\n");
            return 126;
        }
        errno = 0;
        int descriptor = socket(AF_NETLINK, SOCK_RAW, 0);
        if (descriptor >= 0 || errno != EPERM) {
            if (descriptor >= 0) close(descriptor);
            fprintf(stderr, "sandbox socket filter was not applied\n");
            return 126;
        }
        puts("sandbox profile active");
        return 0;
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0)
        fail("sandbox no_new_privs");
    install_filter("/.omnigent-runtime/baseline.bpf");
    install_filter("/.omnigent-runtime/hardening.bpf");
    if (argc == 2 && strcmp(argv[1], "--hold") == 0) {
        signal(SIGTERM, terminate);
        for (;;) pause();
    }
    if (argc == 2 && strcmp(argv[1], "--probe") == 0) {
        errno = 0;
        if (syscall(SYS_unshare, 0x10000000) != -1 || errno != EPERM) {
            fprintf(stderr, "sandbox namespace probe failed\n");
            return 126;
        }
        puts("sandbox profile active");
        return 0;
    }
    execvp(argv[1], argv + 1);
    fail("sandbox command execution");
}
