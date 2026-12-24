/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Runs the game without a window, on a virtual clock, from a script. For tests.
 *
 * Usage: frua-headless [--sound CARD] [--wav FILE] GAME_DIR SCRIPT [game arguments]
 * Script lines: wait MS | key SCAN ASCII | mouse X Y BUTTONS | shot FILE.ppm |
 * film FILE (every new picture: milliseconds as 4 bytes, then RGB) | quit
 * Mouse positions are in screen pixels, 0..319 by 0..199. */
#include "cpu.h"
#include "functions.h"
#include "host.h"
#ifdef CHECK
#include "check.h"
#endif
#ifndef _WIN32
#include <execinfo.h>
#endif
#include <stdio.h>
#include <stdlib.h>

static uint64_t now, wake;
static FILE *script, *wav;
static uint32_t wav_bytes;

uint64_t host_time(void) { return now += 1; }
void host_idle(void) { now += 500; }

static void wav_header(void)
{
    uint32_t h[11] = {0x46464952, 36 + wav_bytes, 0x45564157, 0x20746D66, 16, 1 | 1 << 16,
                      SOUND_RATE, SOUND_RATE * 2, 2 | 16 << 16, 0x61746164, wav_bytes};
    rewind(wav);
    fwrite(h, sizeof h, 1, wav);
}

void host_audio(const int16_t *samples, int count)
{
    if (wav) wav_bytes += 2 * (uint32_t)fwrite(samples, 2, (size_t)count, wav);
}

_Noreturn void host_exit(int code)
{
#ifdef CHECK
    if (checking) check_abort(STOP_IO);
#endif
    if (wav) { wav_header(); fclose(wav); }
#ifndef _WIN32
    void *bt[60];
    if (code) backtrace_symbols_fd(bt, backtrace(bt, 60), 2);
#endif
    fprintf(stderr, "exit %d at %llu ms\n", code, (unsigned long long)(now / 1000));
    exit(code);
}

static void shot(const char *name)
{
    static uint32_t px[320 * 200];
    video_render(px);
    FILE *f = fopen(name, "wb");
    fprintf(f, "P6 320 200 255\n");
    for (int i = 0; i < 320 * 200; i++) {
        fputc(px[i] >> 16 & 255, f); fputc(px[i] >> 8 & 255, f); fputc(px[i] & 255, f);
    }
    fclose(f);
}

static FILE *film;
static void film_frame(void)
{
    static uint32_t px[320 * 200], old[320 * 200];
    static u8 rgb[320 * 200 * 3];
    video_render(px);
    if (!memcmp(px, old, sizeof px)) return;
    memcpy(old, px, sizeof px);
    uint32_t ms = (uint32_t)(now / 1000);
    for (int i = 0; i < 320 * 200; i++) {
        rgb[i * 3] = px[i] >> 16 & 255; rgb[i * 3 + 1] = px[i] >> 8 & 255; rgb[i * 3 + 2] = px[i] & 255;
    }
    fwrite(&ms, 4, 1, film); fwrite(rgb, sizeof rgb, 1, film);
}

void host_poll(void)
{
    char line[300], s[280];
    int a, b, c;
    now += 1000;
    if (film && now / 1000 % 14 == 0) film_frame();
    while (now >= wake) {
        if (!fgets(line, sizeof line, script)) host_exit(0);
        if (sscanf(line, "wait %d", &a) == 1) wake = now + (uint64_t)a * 1000;
        else if (sscanf(line, "key %i %i", &a, &b) == 2) key_event((u8)a, (u8)b);
        else if (sscanf(line, "mouse %d %d %d", &a, &b, &c) == 3) mouse_event(a, b, c);
        else if (sscanf(line, "shot %279s", s) == 1) shot(s);
        else if (sscanf(line, "film %279s", s) == 1) film = fopen(s, "wb");
        else if (line[0] == 'q') host_exit(0);
    }
}

int main(int argc, char **argv)
{
    char args[128] = "";
    const char *card = NULL;
    while (argc > 2 && !strncmp(argv[1], "--", 2)) {
        if (!strcmp(argv[1], "--sound")) card = argv[2];
        else if (!strcmp(argv[1], "--wav") && (wav = fopen(argv[2], "wb"))) wav_header();
        argc -= 2; argv += 2;
    }
    if (argc < 3 || !(script = fopen(argv[2], "r"))) {
        fprintf(stderr, "usage: frua-headless GAME_DIR SCRIPT [game arguments]\n");
        return 2;
    }
    for (int i = 3; i < argc; i++) {
        if (i > 3) strncat(args, " ", sizeof args - strlen(args) - 1);
        strncat(args, argv[i], sizeof args - strlen(args) - 1);
    }
    if (card && !sound_choose(argv[1], card)) return 2;
    if (getenv("FRUA_TRACE")) trace_dos = atoi(getenv("FRUA_TRACE"));
    dos_init(argv[1], args);
    f_1000_0000();
    return 0;
}
