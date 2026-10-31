# Builds only the SQLite consumer tool. The filter (af_afingerprint.c) is
# built by FFmpeg's own build system once registered in the tree (see README).

CC      ?= cc
CFLAGS  ?= -O2 -Wall -Wextra
PKG      = pkg-config

afp_db: afp_db.c
	$(CC) $(CFLAGS) $(shell $(PKG) --cflags sqlite3) -o $@ $< \
		$(shell $(PKG) --libs sqlite3)

chroma_match: chroma_match.c
	$(CC) $(CFLAGS) -o $@ $< -lm

afp_pl: afp_pl.c
	$(CC) $(CFLAGS) $(shell $(PKG) --cflags sqlite3) -o $@ $< \
		$(shell $(PKG) --libs sqlite3) -lm

all: afp_db chroma_match afp_pl

clean:
	rm -f afp_db chroma_match afp_pl

.PHONY: clean
