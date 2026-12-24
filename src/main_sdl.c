/* SPDX-License-Identifier: GPL-3.0-or-later */
/* The desktop window: picture, sound, keyboard and mouse through SDL3.
 *
 * Usage: frua [--sound sb|adlib|speaker|none] GAME_DIR [game arguments] */
#include "cpu.h"
#include "functions.h"
#include "host.h"
#include <SDL3/SDL.h>
#include <SDL3/SDL_main.h>
#include <stdlib.h>

enum { W = 320, H = 200, SCALE = 4, VIEW_W = 1280, VIEW_H = 960 };

static SDL_Window *window;
static SDL_Renderer *renderer;
static SDL_Texture *screen, *big;
static SDL_AudioStream *audio;
static uint64_t next_events, next_frame;
static int mouse_x = W / 2, mouse_y = H / 2, buttons;

uint64_t host_time(void) { return SDL_GetTicksNS() / 1000; }
void host_idle(void) { SDL_DelayNS(500000); }

_Noreturn void host_exit(int code)
{
    if (code)
        SDL_ShowSimpleMessageBox(SDL_MESSAGEBOX_ERROR, "Unlimited Adventures",
                                 "The game stopped because of an error. "
                                 "The details are in the terminal window.", window);
    SDL_Quit();
    exit(code);
}

/* Keep about 40 ms of sound waiting.  The computer's clock and its sound output
 * never run at exactly the same speed, so the stream is stretched a little. */
void host_audio(const int16_t *samples, int count)
{
    enum { TARGET = SOUND_RATE * 40 / 1000 };
    static const int16_t silence[TARGET];
    if (!audio) return;
    int waiting = SDL_GetAudioStreamQueued(audio) / 2;
    if (waiting > TARGET * 6) return;
    if (!waiting) { SDL_PutAudioStreamData(audio, silence, sizeof silence); waiting = TARGET; }
    float off = (float)(waiting - TARGET) / TARGET;
    SDL_SetAudioStreamFrequencyRatio(audio, 1 + 0.004f * SDL_clamp(off, -1.0f, 1.0f));
    SDL_PutAudioStreamData(audio, samples, count * 2);
}

/* PC keyboard scan codes, by SDL key position. */
static u8 pc_scan(SDL_Scancode s)
{
    static const u8 letters[26] = {
        0x1E, 0x30, 0x2E, 0x20, 0x12, 0x21, 0x22, 0x23, 0x17, 0x24, 0x25, 0x26, 0x32,
        0x31, 0x18, 0x19, 0x10, 0x13, 0x1F, 0x14, 0x16, 0x2F, 0x11, 0x2D, 0x15, 0x2C};
    static const u8 keypad[10] = {0x4F, 0x50, 0x51, 0x4B, 0x4C, 0x4D, 0x47, 0x48, 0x49, 0x52};
    if (s >= SDL_SCANCODE_A && s <= SDL_SCANCODE_Z) return letters[s - SDL_SCANCODE_A];
    if (s >= SDL_SCANCODE_1 && s <= SDL_SCANCODE_0) return (u8)(2 + s - SDL_SCANCODE_1);
    if (s >= SDL_SCANCODE_F1 && s <= SDL_SCANCODE_F10) return (u8)(0x3B + s - SDL_SCANCODE_F1);
    if (s >= SDL_SCANCODE_KP_1 && s <= SDL_SCANCODE_KP_0) return keypad[s - SDL_SCANCODE_KP_1];
    switch (s) {
    case SDL_SCANCODE_RETURN: case SDL_SCANCODE_KP_ENTER: return 0x1C;
    case SDL_SCANCODE_ESCAPE: return 0x01;
    case SDL_SCANCODE_BACKSPACE: return 0x0E;
    case SDL_SCANCODE_TAB: return 0x0F;
    case SDL_SCANCODE_SPACE: return 0x39;
    case SDL_SCANCODE_MINUS: return 0x0C;
    case SDL_SCANCODE_EQUALS: return 0x0D;
    case SDL_SCANCODE_LEFTBRACKET: return 0x1A;
    case SDL_SCANCODE_RIGHTBRACKET: return 0x1B;
    case SDL_SCANCODE_BACKSLASH: return 0x2B;
    case SDL_SCANCODE_SEMICOLON: return 0x27;
    case SDL_SCANCODE_APOSTROPHE: return 0x28;
    case SDL_SCANCODE_GRAVE: return 0x29;
    case SDL_SCANCODE_COMMA: return 0x33;
    case SDL_SCANCODE_PERIOD: return 0x34;
    case SDL_SCANCODE_SLASH: return 0x35;
    case SDL_SCANCODE_HOME: return 0x47;
    case SDL_SCANCODE_UP: return 0x48;
    case SDL_SCANCODE_PAGEUP: return 0x49;
    case SDL_SCANCODE_KP_MINUS: return 0x4A;
    case SDL_SCANCODE_LEFT: return 0x4B;
    case SDL_SCANCODE_RIGHT: return 0x4D;
    case SDL_SCANCODE_KP_PLUS: return 0x4E;
    case SDL_SCANCODE_END: return 0x4F;
    case SDL_SCANCODE_DOWN: return 0x50;
    case SDL_SCANCODE_PAGEDOWN: return 0x51;
    case SDL_SCANCODE_INSERT: return 0x52;
    case SDL_SCANCODE_DELETE: return 0x53;
    default: return 0;
    }
}

static void key_down(const SDL_KeyboardEvent *e)
{
    u8 scan = pc_scan(e->scancode);
    if (!scan) return;
    u8 ascii = 0;
    int keypad = e->scancode >= SDL_SCANCODE_KP_1 && e->scancode <= SDL_SCANCODE_KP_0;
    SDL_Keycode k = SDL_GetKeyFromScancode(e->scancode, e->mod, false);
    if (e->scancode == SDL_SCANCODE_KP_ENTER) ascii = 13;
    else if (e->scancode == SDL_SCANCODE_KP_PLUS) ascii = '+';
    else if (e->scancode == SDL_SCANCODE_KP_MINUS) ascii = '-';
    else if (!keypad && k < 127) ascii = (u8)k;
    if (e->mod & SDL_KMOD_CTRL && ascii >= 'A') ascii &= 0x1F;
    if (e->mod & SDL_KMOD_ALT) ascii = 0;
    key_event(scan, ascii);
}

static void handle(const SDL_Event *e)
{
    switch (e->type) {
    case SDL_EVENT_QUIT:
        host_exit(0);
    case SDL_EVENT_KEY_DOWN:
        if ((e->key.mod & SDL_KMOD_GUI && e->key.key == SDLK_F)
            || (e->key.mod & SDL_KMOD_ALT && e->key.key == SDLK_RETURN)) {
            SDL_SetWindowFullscreen(window, !(SDL_GetWindowFlags(window) & SDL_WINDOW_FULLSCREEN));
            break;
        }
        if (!(e->key.mod & SDL_KMOD_GUI)) key_down(&e->key);
        break;
    case SDL_EVENT_MOUSE_MOTION:
        mouse_x = SDL_clamp((int)(e->motion.x * W / VIEW_W), 0, W - 1);
        mouse_y = SDL_clamp((int)(e->motion.y * H / VIEW_H), 0, H - 1);
        mouse_event(mouse_x, mouse_y, buttons);
        break;
    case SDL_EVENT_MOUSE_BUTTON_DOWN:
    case SDL_EVENT_MOUSE_BUTTON_UP: {
        int bit = e->button.button == SDL_BUTTON_LEFT ? 1 : e->button.button == SDL_BUTTON_RIGHT ? 2 : 0;
        buttons = e->button.down ? buttons | bit : buttons & ~bit;
        mouse_event(mouse_x, mouse_y, buttons);
        break;
    }
    default: break;
    }
}

static void draw(void)
{
    static uint32_t px[W * H], shown[W * H];
    static int quiet;
    video_render(px);
    if (!memcmp(px, shown, sizeof px) && ++quiet < 20) return;
    quiet = 0;
    memcpy(shown, px, sizeof px);
    SDL_UpdateTexture(screen, NULL, px, W * 4);
    /* Enlarge with sharp pixels first, then smooth to the 4:3 shape of a monitor. */
    SDL_SetRenderTarget(renderer, big);
    SDL_RenderTexture(renderer, screen, NULL, NULL);
    SDL_SetRenderTarget(renderer, NULL);
    SDL_SetRenderDrawColor(renderer, 0, 0, 0, 255);
    SDL_RenderClear(renderer);
    SDL_RenderTexture(renderer, big, NULL, NULL);
    SDL_RenderPresent(renderer);
}

void host_poll(void)
{
    uint64_t now = SDL_GetTicksNS();
    if (now < next_events) return;
    next_events = now + 2000000;
    SDL_Event e;
    while (SDL_PollEvent(&e)) {
        SDL_ConvertEventToRenderCoordinates(renderer, &e);
        handle(&e);
    }
    SDL_Keymod m = SDL_GetModState();
    bios_shift = (u8)((m & SDL_KMOD_RSHIFT ? 1 : 0) | (m & SDL_KMOD_LSHIFT ? 2 : 0)
                      | (m & SDL_KMOD_CTRL ? 4 : 0) | (m & SDL_KMOD_ALT ? 8 : 0));
    mem[0x417] = bios_shift;
    if (now >= next_frame) {
        next_frame = now + 1000000000 / 70;
        draw();
    }
}

int main(int argc, char **argv)
{
    char args[128] = "";
    const char *card = NULL;
    if (argc > 2 && !SDL_strcmp(argv[1], "--sound")) { card = argv[2]; argc -= 2; argv += 2; }
    if (argc < 2) {
        SDL_Log("usage: frua [--sound sb|adlib|speaker|none] GAME_DIR [game arguments]");
        return 2;
    }
    if (card && !sound_choose(argv[1], card)) return 2;
    for (int i = 2; i < argc; i++) {
        if (i > 2) SDL_strlcat(args, " ", sizeof args);
        SDL_strlcat(args, argv[i], sizeof args);
    }
    if (!SDL_Init(SDL_INIT_VIDEO)
        || !SDL_CreateWindowAndRenderer("Unlimited Adventures", 960, 720,
                                        SDL_WINDOW_RESIZABLE | SDL_WINDOW_HIGH_PIXEL_DENSITY,
                                        &window, &renderer)) {
        SDL_Log("frua: %s", SDL_GetError());
        return 1;
    }
    SDL_AudioSpec spec = {SDL_AUDIO_S16, 1, SOUND_RATE};
    if (SDL_InitSubSystem(SDL_INIT_AUDIO))
        audio = SDL_OpenAudioDeviceStream(SDL_AUDIO_DEVICE_DEFAULT_PLAYBACK, &spec, NULL, NULL);
    if (audio) SDL_ResumeAudioStreamDevice(audio);
    else SDL_Log("frua: no sound: %s", SDL_GetError());
    SDL_SetRenderLogicalPresentation(renderer, VIEW_W, VIEW_H, SDL_LOGICAL_PRESENTATION_LETTERBOX);
    screen = SDL_CreateTexture(renderer, SDL_PIXELFORMAT_ARGB8888, SDL_TEXTUREACCESS_STREAMING, W, H);
    big = SDL_CreateTexture(renderer, SDL_PIXELFORMAT_ARGB8888, SDL_TEXTUREACCESS_TARGET, W * SCALE, H * SCALE);
    if (!screen || !big) {
        SDL_Log("frua: %s", SDL_GetError());
        return 1;
    }
    SDL_SetTextureScaleMode(screen, SDL_SCALEMODE_NEAREST);
    SDL_SetTextureScaleMode(big, SDL_SCALEMODE_LINEAR);
    SDL_HideCursor();                 /* the game draws its own */
    if (SDL_getenv("FRUA_TRACE")) trace_dos = SDL_atoi(SDL_getenv("FRUA_TRACE"));
    dos_init(argv[1], args);
    f_1000_0000();
    host_exit(0);
}
