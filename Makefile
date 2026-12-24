# SPDX-License-Identifier: GPL-3.0-or-later
# ./make-port runs this after it has made the C code in work/.
#
# make          build the game (needs SDL3)
# make play     build it if needed and play
#               SOUND=sb (default), adlib, speaker or none picks the sound card
# make windows  make frua.exe for a Windows PC in work/windows (needs mingw-w64)
# make headless build the version without a window, for tests
# make check    run the readable code against the plain translation
CC ?= cc
CFLAGS ?= -O1 -g1 -fno-omit-frame-pointer
W := work
CPPFLAGS += -Isrc -I$(W)/code -I$(W)/gen
SOUND ?= sb
B := $(W)/build
EXPORT := -rdynamic
GEN := $(patsubst $(W)/gen/%.c,$(B)/gen/%.o,$(wildcard $(W)/gen/*.c))
CODE := $(patsubst $(W)/code/%.c,$(B)/code/%.o,$(wildcard $(W)/code/*.c))
SHARED := code.o dos.o video.o interp.o sound.o emu8950/emu8950.o emu8950/emuadpcm.o
COMMON := $(CODE) $(addprefix $(B)/,$(SHARED)) $(GEN)
CODE_H := src/cpu.h src/code.h $(W)/code/functions.h $(W)/code/globals.h
SDL_CFLAGS = $(shell pkg-config --cflags sdl3)
SDL_LIBS = $(shell pkg-config --libs sdl3)

all: $(B)/frua$(EXE)
headless: $(B)/frua-headless$(EXE)

$(W)/code/functions.h $(W)/code/globals.h:
	@echo "Run ./make-port GAME_FOLDER first."; exit 1

$(B)/frua$(EXE): $(B)/main_sdl.o $(COMMON)
	$(CC) $(LDFLAGS) -o $@ $^ $(SDL_LIBS) -lm

$(B)/frua-headless$(EXE): $(B)/main_headless.o $(COMMON)
	$(CC) $(EXPORT) $(LDFLAGS) -o $@ $^ -lm

$(B)/gen/%.o: $(W)/gen/%.c src/cpu.h
	@mkdir -p $(@D)
	@$(CC) $(CPPFLAGS) $(CFLAGS) -w -c -o $@ $<

# The readable code counts on 16-bit arithmetic that wraps around.
$(B)/code/%.o: $(W)/code/%.c $(CODE_H)
	@mkdir -p $(@D)
	@$(CC) $(CPPFLAGS) $(CFLAGS) -fwrapv -Wall -Wextra -Wno-unused -Wno-unused-parameter -Wno-parentheses -c -o $@ $<

$(B)/main_sdl.o: src/main_sdl.c src/host.h $(CODE_H)
	@mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(SDL_CFLAGS) $(CFLAGS) -Wall -Wextra -c -o $@ $<

$(B)/emu8950/%.o: src/emu8950/%.c
	@mkdir -p $(@D)
	$(CC) $(CFLAGS) -O2 -w -c -o $@ $<

$(B)/%.o: src/%.c src/host.h $(CODE_H)
	@mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(CFLAGS) -Wall -Wextra -c -o $@ $<

play: $(B)/frua
	$(B)/frua --sound $(SOUND) $(W)/game

# For Windows, made on a Mac or on Linux with the mingw-w64 compiler and SDL's
# own Windows files. The game wants more stack than Windows gives by default.
SDL_WIN := 3.2.28
SDL_WIN_SUM := a907ad1bbae159929e6ce280fbdd1752e712b9fd1db25291ef3a98fb747cbfbc
SDL_DIR := $(W)/SDL3-$(SDL_WIN)/x86_64-w64-mingw32
WINDOWS = $(MAKE) B=$(W)/build-windows CC=x86_64-w64-mingw32-gcc EXE=.exe EXPORT= \
	CPPFLAGS="$(CPPFLAGS) -D__USE_MINGW_ANSI_STDIO=1" LDFLAGS="-static-libgcc -Wl,--stack,8388608" \
	SDL_CFLAGS=-I$(SDL_DIR)/include SDL_LIBS="-L$(SDL_DIR)/lib -lSDL3"

$(SDL_DIR)/bin/SDL3.dll:
	curl -fL -o $(W)/sdl.tar.gz https://github.com/libsdl-org/SDL/releases/download/release-$(SDL_WIN)/SDL3-devel-$(SDL_WIN)-mingw.tar.gz
	python3 -c 'import hashlib, sys; sys.exit(hashlib.sha256(open("$(W)/sdl.tar.gz", "rb").read()).hexdigest() != "$(SDL_WIN_SUM)")'
	tar xzf $(W)/sdl.tar.gz -C $(W)
	rm $(W)/sdl.tar.gz
	touch $@

windows: $(SDL_DIR)/bin/SDL3.dll
	+$(WINDOWS) all
	mkdir -p $(W)/windows
	cp $(W)/build-windows/frua.exe $(SDL_DIR)/bin/SDL3.dll $(W)/windows

windows-headless:
	+$(WINDOWS) headless

# The same program with both versions of every function: code/ and check/.
CHECK := $(patsubst $(W)/%.c,$(B)/check/%.o,$(wildcard $(W)/check/*.c $(W)/code/*.c)) \
	$(addprefix $(B)/check/src/,$(SHARED) main_headless.o check.o)
CALLS ?= 6
CHECK_CC = $(CC) -DCHECK -Isrc -I$(W)/code $(CFLAGS) -fwrapv -w -c -o $@ $<

$(B)/frua-check: $(CHECK)
	$(CC) -rdynamic -o $@ $^ -lm

$(B)/check/src/%.o: src/%.c $(wildcard src/*.h) $(CODE_H)
	@mkdir -p $(@D)
	@$(CHECK_CC)

$(B)/check/check/%.o: $(W)/check/%.c $(wildcard src/*.h) $(CODE_H)
	@mkdir -p $(@D)
	@$(CHECK_CC) -I$(W)/check

$(B)/check/code/%.o: $(W)/code/%.c $(wildcard src/*.h) $(CODE_H)
	@mkdir -p $(@D)
	@$(CHECK_CC)

check: $(B)/frua-check
	rm -rf $(B)/check-game
	mkdir -p $(B)/check-game
	cp -R $(W)/original/. $(B)/check-game
	chmod -R u+w $(B)/check-game
	printf 'wait 40000\nquit\n' > $(B)/check-script
	CHECK_RANDOM=$(CALLS) CHECK_AT=20000 $(B)/frua-check --sound sb $(B)/check-game $(B)/check-script > $(B)/check.log 2>&1; tail -1 $(B)/check.log
	@echo "Differences are listed in $(B)/check.log"

clean:
	rm -rf $(B) $(W)/build-windows $(W)/windows
.PHONY: all headless windows windows-headless play check clean
