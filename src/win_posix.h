/* SPDX-License-Identifier: GPL-3.0-or-later */
/* What dos.c needs from POSIX and Windows does not have. */
#ifndef WIN_POSIX_H
#define WIN_POSIX_H
#include <dirent.h>
#include <direct.h>
#include <stdlib.h>
#include <string.h>

#define mkdir(path, mode) _mkdir(path)

/* All entries of a folder, sorted. The filter is not used by the caller. */
static int scandir(const char *path, struct dirent ***list, void *filter,
                   int (*compare)(const struct dirent **, const struct dirent **))
{
    DIR *d = opendir(path);
    struct dirent *e, **all = NULL;
    int n = 0, room = 0;
    (void)filter;
    *list = NULL;
    if (!d) return -1;
    while ((e = readdir(d))) {
        if (n == room) {
            room = room ? room * 2 : 64;
            all = realloc(all, (size_t)room * sizeof *all);
            if (!all) abort();
        }
        if (!(all[n] = malloc(sizeof *e))) abort();
        memcpy(all[n++], e, sizeof *e);
    }
    closedir(d);
    if (n) qsort(all, (size_t)n, sizeof *all, (int (*)(const void *, const void *))compare);
    *list = all;
    return n;
}
#endif
