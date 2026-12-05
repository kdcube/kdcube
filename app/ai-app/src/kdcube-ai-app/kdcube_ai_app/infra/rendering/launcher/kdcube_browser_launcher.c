// SPDX-License-Identifier: MIT
//
// kdcube-browser-launcher: start the image's Chromium as nobody (uid and gid 65534).
//
// Installed setuid root, mode 4750 root:appuser, in the chat-proc image. The service
// runs as appuser and cannot switch users itself; this program can only lower
// privileges: it refuses any binary outside the image's Playwright browsers, and the
// only thing it does as root before dropping is hand the caller's own new profile
// directory to nobody. See unprivileged_browser.py.
//
// Usage: kdcube-browser-launcher <chromium binary> [chromium arguments...]
// Exit status 126 with a one-line reason on stderr when it refuses.

#define _GNU_SOURCE
#include <errno.h>
#include <ftw.h>
#include <grp.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <unistd.h>

#define BROWSERS_ROOT "/opt/ms-playwright/"
#define PROFILE_PREFIX "/tmp/playwright_chromiumdev_profile-"
#define NOBODY 65534

static uid_t caller_uid;

static void refuse(const char *reason, const char *detail) {
    fprintf(stderr, "kdcube-browser-launcher: %s%s%s\n", reason, detail ? ": " : "", detail ? detail : "");
    exit(126);
}

// The binary must resolve inside the browsers root and be a root-owned file
// that nobody else can write.
static void check_browser(const char *path, char *resolved) {
    struct stat st;
    if (!realpath(path, resolved)) refuse("cannot resolve the browser", path);
    if (strncmp(resolved, BROWSERS_ROOT, strlen(BROWSERS_ROOT)) != 0) refuse("not the image's browser", resolved);
    if (stat(resolved, &st) != 0 || !S_ISREG(st.st_mode)) refuse("the browser is not a file", resolved);
    if (st.st_uid != 0 || (st.st_mode & (S_IWGRP | S_IWOTH))) refuse("the browser is not root-owned and protected", resolved);
}

// Give away only what the caller owns, never following a symlink.
static int give_to_nobody(const char *path, const struct stat *st, int type, struct FTW *ftw) {
    (void)type;
    (void)ftw;
    if (st->st_uid != caller_uid) return 0;
    return lchown(path, NOBODY, NOBODY) == 0 ? 0 : -1;
}

// Playwright's profile directory: a real directory the caller owns, directly
// in /tmp, with Playwright's name.
static void hand_over_profile(const char *path) {
    struct stat st;
    if (strncmp(path, PROFILE_PREFIX, strlen(PROFILE_PREFIX)) != 0 || strchr(path + strlen(PROFILE_PREFIX), '/'))
        refuse("not a Playwright profile directory in /tmp", path);
    if (lstat(path, &st) != 0 || !S_ISDIR(st.st_mode)) refuse("the profile directory is not a directory", path);
    if (st.st_uid != caller_uid) refuse("the profile directory is not the caller's", path);
    if (nftw(path, give_to_nobody, 16, FTW_PHYS) != 0) refuse("cannot hand over the profile directory", path);
}

static void drop_privileges(void) {
    for (int cap = 0; prctl(PR_CAPBSET_READ, cap, 0, 0, 0) >= 0; cap++)
        if (prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) != 0) refuse("cannot drop the capability bounding set", NULL);
    if (prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0) != 0 && errno != EINVAL)
        refuse("cannot clear ambient capabilities", NULL);
    if (setgroups(0, NULL) != 0) refuse("cannot clear supplementary groups", NULL);
    if (setresgid(NOBODY, NOBODY, NOBODY) != 0) refuse("cannot switch group", NULL);
    if (setresuid(NOBODY, NOBODY, NOBODY) != 0) refuse("cannot switch user", NULL);
    if (setuid(0) == 0 || geteuid() != NOBODY || getegid() != NOBODY) refuse("the switch did not hold", NULL);
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) refuse("cannot set no_new_privs", NULL);
}

int main(int argc, char **argv) {
    static const char *passed[] = {"LANG", "LC_ALL", "TZ", "FONTCONFIG_FILE", "FONTCONFIG_PATH"};
    static char resolved[PATH_MAX], home[PATH_MAX + 8];
    char *env[16];
    int n = 0;
    const char *profile = NULL;

    if (argc < 2) refuse("usage: kdcube-browser-launcher <chromium> [args...]", NULL);
    caller_uid = getuid();
    check_browser(argv[1], resolved);
    for (int i = 2; i < argc; i++) {
        if (strncmp(argv[i], "--user-data-dir=", 16) != 0) continue;
        if (profile) refuse("more than one profile directory", NULL);
        profile = argv[i] + 16;
    }
    if (profile) hand_over_profile(profile);

    snprintf(home, sizeof home, "HOME=%s", profile ? profile : "/nonexistent");
    env[n++] = home;
    env[n++] = "PATH=/usr/bin:/bin";
    for (size_t i = 0; i < sizeof passed / sizeof *passed; i++) {
        char *entry = NULL;
        for (char **e = environ; *e; e++)
            if (strncmp(*e, passed[i], strlen(passed[i])) == 0 && (*e)[strlen(passed[i])] == '=') entry = *e;
        if (entry) env[n++] = entry;
    }
    env[n] = NULL;

    drop_privileges();
    argv[1] = resolved;
    execve(resolved, argv + 1, env);
    refuse("cannot start the browser", strerror(errno));
    return 126;
}
