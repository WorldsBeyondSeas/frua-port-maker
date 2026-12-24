# FRUA port maker

This makes a native version of *Unlimited Adventures* (SSI, 1993) for your
computer from your own copy of the DOS game. It translates the program
`ckit.exe` to C on your machine and builds it with a new layer for the window,
sound, keyboard, mouse and files. The game's rules and screens stay as they
were, because the game code is translated and not rewritten.

**This repository contains no part of the game**: no game files, no translated
code and no ready-built program. You need the game to use it.

## What you need

- The DOS game, version 1.2, in a folder with `ckit.exe`, `DISK1`, `DISK2` and
  `DISK3`. `ckit.exe` must be 587,843 bytes long. One copy was tested; if yours
  has the same length but other contents, you get a warning and it tries anyway.
- Python 3.10 or later, a C compiler, `make`, `pkg-config` and SDL3.

On a Mac, with [Homebrew](https://brew.sh):

    xcode-select --install
    brew install python sdl3 pkgconf

On Linux, install the same things with your package manager.

## Make it and play

    ./make-port "/path/to/the/game"
    make play

The first command takes a few minutes. It only reads your game folder.
Everything it makes goes into `work/`, including its Python packages and a copy
of the game that holds your saves and designs. To start over, delete `work/`,
but copy your saves out of `work/game` first.

The sound is that of a Sound Blaster. For another card use
`make play SOUND=adlib`, `SOUND=speaker` or `SOUND=none`.
Command-F or Alt-Return switches full screen. Closing the window quits without
asking.

## Windows (experimental)

The Windows program is made on a Mac or on Linux. On a Windows PC you can do
that inside [WSL](https://learn.microsoft.com/windows/wsl/install) with Ubuntu.
It was tested in Wine only, not yet on a real PC. This needs `curl` and the
mingw-w64 compiler, and not the SDL3 package:

    brew install mingw-w64                  # Mac
    sudo apt install gcc-mingw-w64-x86-64   # Ubuntu

    ./make-port "/path/to/the/game" windows

It downloads SDL's Windows files from SDL's GitHub page and puts `frua.exe` and
`SDL3.dll` in `work/windows`. Copy that folder and `work/game` to the PC, side by
side, and run `windows\frua.exe --sound sb game` in a terminal there. To try it
in Wine on a Mac or Linux:

    wine work/windows/frua.exe --sound sb work/game

## Do not share what it makes

`work/` holds code and files from the copyrighted game. Git ignores that folder.
Keep it to yourself, and do not publish the built program either.

## How it works

1. `tools/flatten.py` lays out the overlays of `ckit.exe` in one flat program.
2. `tools/explore.py` follows its code to find all functions.
3. `tools/decompile.py` (with `translate.py`, `lift.py` and `tidy.py`) writes C:
   readable code in `work/code`, and an instruction-by-instruction translation in
   `work/gen` for routines that were written in assembly.
4. `make` builds that together with `src/`.

| File | What it does |
| --- | --- |
| `src/cpu.h` | registers, flags and memory for the translated code |
| `src/dos.c` | DOS and BIOS services, mouse, timer, loading of `ckit.exe` |
| `src/video.c` | the VGA modes the game uses |
| `src/sound.c` | AdLib, Sound Blaster and PC speaker |
| `src/interp.c` | a small 8086 interpreter for the game's sound drivers |
| `src/main_sdl.c` | the window |
| `src/win_posix.h` | what `src/dos.c` needs on Windows |
| `src/main_headless.c` | runs from a script, without a window, for tests |
| `src/code.h`, `src/code.c` | the words the readable code is written with |
| `tools/names.txt` | names for functions and data |

Functions without a name are called by their address. The names are our own
readings of what the code does. To add one, write a line in `tools/names.txt` and
run `./make-port` again.

## Tests

- `make check` runs the readable code and the plain translation of each function
  with made-up arguments and compares the results. A few differences, about 1
  call in 200, are expected: they come from impossible arguments or unset memory.
- `./make-port GAME_FOLDER headless` builds the version without a window.
  `tools/fuzz.py` then presses random keys and reports crashes, and
  `tools/walk.py` compares screens with the original in DOSBox.

## Known gaps

- Roland MT-32 and Tandy sound are not supported.
- Pictures that move with the clock can be at another point of their cycle than
  in DOSBox.
- A few leftover bytes in saved games can differ from what DOS writes.
- Not every event, spell and monster has been compared with the original.
- Only little-endian computers work, such as Apple silicon and x86-64.

## Licence

Copyright (C) 2026 main-developer-system

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. It comes without any warranty. See [LICENSE](LICENSE).

`src/emu8950/` is [emu8950](https://github.com/digital-sound-antiques/emu8950) by
Mitsutaka Okazaki, under the [MIT licence](src/emu8950/LICENSE).

The licence covers this repository, not the game or what is made from it. The
game and its names belong to their owners. This project is not connected with or
approved by them.
