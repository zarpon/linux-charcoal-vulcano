#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#define CGROOT "/sys/fs/cgroup"
#define PARENT CGROOT "/cast-smoke"
#define FILE_BYTES (16UL * 1024 * 1024)
#define PRESSURE_BYTES (128UL * 1024 * 1024)
#define RETAIN 4

static void fail(const char *what)
{
    fprintf(stderr, "CAST_REPARENT_FAIL %s: %s\n", what, strerror(errno));
    exit(1);
}

static void write_text(const char *path, const char *text)
{
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0) fail(path);
    ssize_t n = write(fd, text, strlen(text));
    if (n != (ssize_t)strlen(text)) fail(path);
    close(fd);
}

static char *read_text(const char *path)
{
    static char buf[16384];
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) fail(path);
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    if (n < 0) fail(path);
    buf[n] = 0;
    close(fd);
    return buf;
}

static void join_cgroup(const char *group)
{
    char path[300], value[64];
    snprintf(path, sizeof(path), "%s/cgroup.procs", group);
    snprintf(value, sizeof(value), "%ld\n", (long)getpid());
    write_text(path, value);
}

static void await_ok(pid_t pid)
{
    int status;
    if (waitpid(pid, &status, 0) != pid) fail("waitpid");
    if (!WIFEXITED(status) || WEXITSTATUS(status)) {
        fprintf(stderr, "CAST_REPARENT_FAIL child status=%d\n", status);
        exit(1);
    }
}

static unsigned char expected(unsigned long offset, unsigned iteration)
{
    return (unsigned char)((offset / 4096) ^ iteration);
}

static void make_cached_file(const char *group, const char *file, unsigned iteration)
{
    pid_t pid = fork();
    if (pid < 0) fail("fork");
    if (!pid) {
        join_cgroup(group);
        int fd = open(file, O_RDWR | O_CREAT | O_TRUNC, 0600);
        if (fd < 0 || ftruncate(fd, FILE_BYTES)) fail("create shmem cache");
        volatile unsigned char *p = mmap(NULL, FILE_BYTES, PROT_READ | PROT_WRITE,
                                        MAP_SHARED, fd, 0);
        if (p == MAP_FAILED) fail("mmap shmem cache");
        for (unsigned long j = 0; j < FILE_BYTES; j += 4096)
            p[j] = expected(j, iteration);
        usleep(100000);
        for (unsigned long j = 0; j < FILE_BYTES; j += 4096)
            if (p[j] != expected(j, iteration)) fail("initial cache mismatch");
        munmap((void *)p, FILE_BYTES);
        close(fd);
        _exit(0);
    }
    await_ok(pid);
}

static void pressure(const char *group)
{
    pid_t pid = fork();
    if (pid < 0) fail("fork pressure");
    if (!pid) {
        if (group) join_cgroup(group);
        volatile unsigned char *p = mmap(NULL, PRESSURE_BYTES, PROT_READ | PROT_WRITE,
                                        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) fail("mmap pressure");
        for (unsigned long j = 0; j < PRESSURE_BYTES; j += 4096) p[j] = 0x5a;
        usleep(30000);
        for (unsigned long j = 0; j < PRESSURE_BYTES; j += 4096)
            if (p[j] != 0x5a) fail("pressure data mismatch");
        munmap((void *)p, PRESSURE_BYTES);
        _exit(0);
    }
    await_ok(pid);
}

static void verify_file(unsigned iteration)
{
    char file[128];
    snprintf(file, sizeof(file), "/data/cache-%u", iteration);
    int fd = open(file, O_RDONLY);
    if (fd < 0) fail(file);
    const volatile unsigned char *p = mmap(NULL, FILE_BYTES, PROT_READ, MAP_SHARED, fd, 0);
    if (p == MAP_FAILED) fail("verify mmap");
    for (unsigned long j = 0; j < FILE_BYTES; j += 4096)
        if (p[j] != expected(j, iteration)) fail("reparented cache mismatch");
    munmap((void *)p, FILE_BYTES);
    close(fd);
}

static unsigned long stat_value(const char *text, const char *key)
{
    size_t len = strlen(key);
    for (const char *p = text; p && *p; p = strchr(p, '\n')) {
        if (*p == '\n') ++p;
        if (!strncmp(p, key, len) && p[len] == ' ')
            return strtoul(p + len + 1, NULL, 10);
    }
    return 0;
}

int main(int argc, char **argv)
{
    unsigned iterations = argc == 2 ? strtoul(argv[1], NULL, 10) : 64;
    unsigned retained = 0, reclaimed = 0, partial = 0;
    char group[256], path[300], file[128];
    setvbuf(stdout, NULL, _IONBF, 0);
    if (access("/CAST_VM_SMOKE", F_OK) ||
        !strstr(read_text("/proc/cmdline"), "cast_vm_smoke=1")) {
        fprintf(stderr, "Refusing to run outside the disposable CAST test VM.\n");
        return 2;
    }
    if (!iterations || iterations > 256) return 2;
    if (strtoul(read_text("/sys/kernel/mm/lru_cast/enabled"), NULL, 10) != 1) {
        fprintf(stderr, "CAST_REPARENT_FAIL CAST is not enabled\n");
        return 1;
    }
    write_text(CGROOT "/cgroup.subtree_control", "+memory\n");
    if (mkdir(PARENT, 0755)) fail("mkdir parent");
    write_text(PARENT "/memory.high", "100663296\n");
    write_text(PARENT "/memory.max", "268435456\n");
    write_text(PARENT "/memory.swap.max", "268435456\n");
    write_text(PARENT "/cgroup.subtree_control", "+memory\n");
    if (mkdir(PARENT "/pressure", 0755)) fail("mkdir pressure");
    printf("CAST_REPARENT_BEGIN iterations=%u file_bytes=%lu pressure_bytes=%lu\n",
           iterations, FILE_BYTES, PRESSURE_BYTES);
    for (unsigned i = 0; i < iterations; ++i) {
        snprintf(group, sizeof(group), PARENT "/child-%u", i);
        snprintf(file, sizeof(file), "/data/cache-%u", i);
        if (mkdir(group, 0755)) fail("mkdir child");
        make_cached_file(group, file, i);
        snprintf(path, sizeof(path), "%s/memory.current", group);
        unsigned long charged = strtoul(read_text(path), NULL, 10);
        if (charged >= FILE_BYTES) ++retained;
        else {
            fprintf(stderr, "CAST_REPARENT_FAIL expected surviving child charges, got %lu\n", charged);
            return 1;
        }
        if (rmdir(group)) fail("rmdir charged empty cgroup");
        int fd = open(PARENT "/memory.reclaim", O_WRONLY);
        if (fd < 0) fail("open memory.reclaim");
        ssize_t n = write(fd, "16777216\n", 9);
        if (n == 9) ++reclaimed;
        else if (n < 0 && errno == EAGAIN) ++partial;
        else fail("memory.reclaim");
        close(fd);
        verify_file(i);
        if (i >= RETAIN) {
            snprintf(file, sizeof(file), "/data/cache-%u", i - RETAIN);
            if (unlink(file)) fail("unlink old reparented cache");
        }
        if ((i + 1) % 4 == 0) pressure(PARENT "/pressure");
        if ((i + 1) % 8 == 0)
            printf("CAST_REPARENT_PROGRESS completed=%u retained=%u reclaimed=%u partial=%u\n",
                   i + 1, retained, reclaimed, partial);
    }
    const char *stats = read_text(PARENT "/memory.stat");
    unsigned long scanned = stat_value(stats, "pgscan");
    unsigned long stolen = stat_value(stats, "pgsteal");
    printf("CAST_REPARENT_MEMORY_STAT\n%s", stats);
    const char *events = read_text(PARENT "/memory.events");
    unsigned long oom = stat_value(events, "oom"), oom_kill = stat_value(events, "oom_kill");
    printf("CAST_REPARENT_MEMORY_EVENTS\n%s", events);
    if (oom || oom_kill || !scanned || !stolen) {
        fprintf(stderr, "CAST_REPARENT_FAIL oom=%lu oom_kill=%lu scanned=%lu stolen=%lu\n",
                oom, oom_kill, scanned, stolen);
        return 1;
    }
    if (rmdir(PARENT "/pressure")) fail("rmdir pressure");
    if (rmdir(PARENT)) fail("rmdir charged parent");
    sleep(1);
    pressure(NULL);
    for (unsigned i = iterations > RETAIN ? iterations - RETAIN : 0; i < iterations; ++i) {
        verify_file(i);
        snprintf(file, sizeof(file), "/data/cache-%u", i);
        if (unlink(file)) fail("unlink final reparented cache");
    }
    sleep(1);
    printf("CAST_REPARENT_PASS iterations=%u retained=%u reclaimed=%u partial=%u pgscan=%lu pgsteal=%lu\n",
           iterations, retained, reclaimed, partial, scanned, stolen);
    return 0;
}
