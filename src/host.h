/* SPDX-License-Identifier: GPL-3.0-or-later */
/* What the port needs from the machine it runs on. */
#ifndef HOST_H
#define HOST_H
#include <stddef.h>
#include <stdint.h>
/* Time in microseconds since start. */
uint64_t host_time(void);
/* Handle window events and show the screen; called about once a millisecond. */
void host_poll(void);
/* The program is idle (waiting for input): give the processor a rest. */
void host_idle(void);
_Noreturn void host_exit(int code);

/* video.c */
void video_set_mode(int mode);
int video_get_mode(void);
uint8_t video_port_in(uint16_t port);
void video_port_out(uint16_t port, uint8_t v);
/* Draw the current screen as 320x200 0xAARRGGBB pixels. */
void video_render(uint32_t *out);
size_t video_state(uint8_t *to);
void video_keep(int keep);

/* Play samples (mono, SOUND_RATE per second), in order. */
void host_audio(const int16_t *samples, int count);

/* sound.c */
enum { SOUND_RATE = 49716 };          /* the AdLib chip's own rate */
int sound_port_in(uint16_t port, uint8_t *v);
void sound_port_out(uint16_t port, uint8_t v);
void sound_run(void);                 /* make the samples up to the present moment */
int sound_irq(void);                  /* interrupt number that is due, or -1 */
int sound_choose(const char *game_dir, const char *name);

/* dos.c */
void dos_init(const char *game_dir, const char *args);
void key_event(uint8_t scan, uint8_t ascii);
void mouse_event(int x, int y, int buttons);
extern uint8_t bios_shift;
extern int trace_dos;
#endif
