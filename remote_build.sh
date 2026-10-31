#!/bin/bash
# Build the custom FFmpeg (with af_afingerprint + af_achroma) and the project
# tools on the 'guns' host. Idempotent-ish; safe to re-run.
set -euo pipefail

PROJ="$HOME/audio_fingerprint"
SRC="$HOME/ffmpeg-src"

echo "### cleaning macOS cruft"
rm -f "$PROJ"/._* "$PROJ"/chroma/._* 2>/dev/null || true

echo "### fetching FFmpeg (shallow)"
if [ ! -d "$SRC/.git" ]; then
    git clone --depth 1 https://git.ffmpeg.org/ffmpeg.git "$SRC"
fi

echo "### registering filters"
cp "$PROJ/af_afingerprint.c" "$PROJ/af_achroma.c" "$SRC/libavfilter/"
cd "$SRC/libavfilter"
grep -q 'ff_af_afingerprint' allfilters.c || sed -i '/ff_af_afir;/i extern const FFFilter ff_af_afingerprint;' allfilters.c
grep -q 'ff_af_achroma'      allfilters.c || sed -i '/ff_af_acompressor;/i extern const FFFilter ff_af_achroma;' allfilters.c
grep -q 'af_afingerprint.o'  Makefile     || sed -i '/CONFIG_AFIR_FILTER/i OBJS-$(CONFIG_AFINGERPRINT_FILTER)           += af_afingerprint.o' Makefile
grep -q 'af_achroma.o'       Makefile     || sed -i '/CONFIG_ACOMPRESSOR_FILTER/i OBJS-$(CONFIG_ACHROMA_FILTER)                += af_achroma.o' Makefile

echo "### configure (lean) + build"
cd "$SRC"
[ -f ffbuild/config.mak ] || ./configure --disable-debug --disable-doc
grep -m1 'AFINGERPRINT\|ACHROMA' config_components.h || true
make -j"$(nproc)"

echo "### building project tools (afp_db, chroma_match)"
cd "$PROJ"
# point the scripts at the freshly built binaries on this host
sed -i "s#/Users/damitha/work/code.ffmpeg.org/FFmpeg/ffmpeg#$SRC/ffmpeg#g" afp_add afp_query afp_listen chroma_listen afp_trickle scrape_sm64.sh 2>/dev/null || true
sed -i "s#/Users/damitha/work/code.ffmpeg.org/FFmpeg/ffprobe#$SRC/ffprobe#g" afp_add 2>/dev/null || true
chmod +x afp_add afp_query afp_listen chroma_listen afp_trickle scrape_sm64.sh
make

echo "### verify"
"$SRC/ffmpeg" -hide_banner -filters 2>/dev/null | grep -E 'afingerprint|achroma' || { echo "FILTERS MISSING"; exit 1; }
ls -la afp_db chroma_match
df -h "$HOME" | tail -1
echo "BUILD_DONE"
