# SPDX-License-Identifier: GPL-3.0-or-later
# ./make-port runs this after it has made the C code in work/.
#
# make          build the game (needs SDL3)
# make play     build it if needed and play
#               SOUND=sb (default), adlib, speaker or none picks the sound card
# make headless build the version without a window, for tests
# make check    run the readable code against the plain translation
CC ?= cc
CFLAGS ?= -O1 -g1 -fno-omit-frame-pointer
W := work
CPPFLAGS += -Isrc -I$(W)/code -I$(W)/gen
SOUND ?= sb
B := $(W)/build
GEN := $(patsubst $(W)/gen/%.c,$(B)/gen/%.o,$(wildcard $(W)/gen/*.c))
CODE := $(patsubst $(W)/code/%.c,$(B)/code/%.o,$(wildcard $(W)/code/*.c))
SHARED := code.o dos.o video.o interp.o sound.o emu8950/emu8950.o emu8950/emuadpcm.o
COMMON := $(CODE) $(addprefix $(B)/,$(SHARED)) $(GEN)
CODE_H := src/cpu.h src/code.h $(W)/code/functions.h $(W)/code/globals.h
SDL_CFLAGS = $(shell pkg-config --cflags sdl3)
SDL_LIBS = $(shell pkg-config --libs sdl3)

all: $(B)/frua
headless: $(B)/frua-headless

$(W)/code/functions.h $(W)/code/globals.h:
	@echo "Run ./make-port GAME_FOLDER first."; exit 1

$(B)/frua: $(B)/main_sdl.o $(COMMON)
	$(CC) $(LDFLAGS) -o $@ $^ $(SDL_LIBS) -lm

$(B)/frua-headless: $(B)/main_headless.o $(COMMON)
	$(CC) -rdynamic $(LDFLAGS) -o $@ $^ -lm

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
	rm -rf $(B)
.PHONY: all headless play check clean
