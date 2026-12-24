/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Runs a function both ways, as readable code and as plain translation, from
 * the same state, and compares what they leave behind. Only for tests. */
struct check { const char *name; void (*readable)(void), (*plain)(void); int bits, params, segments, ran, skipped, failed; };
extern struct check check_table[];
extern const int check_count;
void check_run(struct check *c);
enum { STOP_IO = 1, STOP_STUCK };
void check_abort(int why);           /* called when a function does something that can not be undone */
extern int checking, check_loops;
