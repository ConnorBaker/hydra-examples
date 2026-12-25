/* Local benchmark only. Time a bundled HiGHS invocation including
 * process startup without inspecting SQL, argv, credentials or model data. */
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <errno.h>
#include <sys/wait.h>
#include <unistd.h>

static unsigned long long now(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) exit(125);
    return (unsigned long long)t.tv_sec * 1000000000 + t.tv_nsec;
}

int main(int argc, char **argv) {
    if (argc < 3 || !getenv("PROBE_TIMES")) return 125;
    unsigned long long start = now();
    pid_t child = fork();
    if (child < 0) return 125;
    if (!child) {
        execv(argv[2], argv + 2);
        _exit(127);
    }
    int status;
    while (waitpid(child, &status, 0) < 0) if (errno != EINTR) return 125;
    unsigned long long end = now();
    FILE *f = fopen(getenv("PROBE_TIMES"), "a");
    if (!f || fprintf(f, "%s %llu %llu\n", argv[1], start, end) < 0 || fclose(f)) return 125;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 125;
}
