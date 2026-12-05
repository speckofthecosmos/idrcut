#!/bin/bash
# Exact keyframe: start an H.264 stream at any frame N without re-encoding anything from N on.
# Uses the tool in ../tool (pcmcut.py, mux.py, cabac_tables.json).
# Needs python3 with PyAV and bitstring, from the repository root:
#   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   (bitstring 5.0.0 also works)
# and an ffmpeg built with libx264 (FFMPEG, else ffmpeg on PATH).
# usage, from the repository root: FFMPEG=/path/ffmpeg PYTHON=.venv/bin/python examples/run.sh [workdir]
set -eu
HERE=$(cd "$(dirname "$0")/../tool" && pwd); export FFMPEG=${FFMPEG:-ffmpeg}; PY=${PYTHON:-python3}
abs() { case $1 in /*|"") echo "$1";; */*) echo "$(cd "$(dirname "$1")" && pwd)/$(basename "$1")";; *) echo "$1";; esac; }
PY=$(abs "$PY"); export FFMPEG=$(abs "$FFMPEG")  # relative paths keep working after the cd into the work folder
W=${1:-$(mktemp -d)}; mkdir -p "$W"; cd "$W"; FF=$FFMPEG; N=47
q() { "$FF" -v error -y "$@"; }
hashes() { "$FF" -v error -i "$1" -map 0:v:0 -f framemd5 - | grep -v '^#' | awk -F', *' '{print $6}'; }
echo "ffmpeg: $("$FF" -version | head -1)"

# 1. Source: x264 with 3 B-frames (normal pyramid), weighted prediction, 4 reference frames; 90 frames, one keyframe
#    (the settings of validation case s08, which passed at all 90 cut points), plus a 48 kHz AAC tone
q -f lavfi -i "testsrc2=s=512x288:r=30,fade=in:0:40,fade=out:50:30,format=yuv420p" -f lavfi -i "sine=f=440:r=48000" -t 3 \
  -c:v libx264 -preset medium -x264-params bframes=3:b-pyramid=normal:weightp=1:ref=4:keyint=90 -c:a aac -b:a 96k src.mp4
q -i src.mp4 -map 0:v -c copy -bsf:v h264_mp4toannexb -f h264 src.h264
hashes src.mp4 | tail -n +$((N + 1)) > want.txt

# 2. Cut at display frame N: rebuild the decoder's reference buffer with all-I_PCM pictures, patch the kept slice headers
"$PY" "$HERE/pcmcut.py" src.h264 $N cut.h264 > cut.json
"$PY" -c "import json; c=json.load(open('cut.json')); print('synthesized pictures:', c['synthesized_types'], '| hidden:', c['hidden'], '| bytes added:', c['pcm_bytes'], '| kept slices patched:', c['slices_patched'])"
# 3. Mux to MP4: pictures before N get negative times, which become an edit list that hides them; the audio is copied
#    from the packet before the cut time, with its own edit list starting exactly at the cut time
"$PY" "$HERE/mux.py" cut.h264 src.mp4 cut.mp4 > mux.json
hashes cut.mp4 > got.txt
cmp -s got.txt want.txt && R="identical" || R="DIFFERENT"
echo "cut.mp4: $(wc -l < got.txt | tr -d ' ') frames shown (want $(wc -l < want.txt | tr -d ' ')); frames N..end vs source: $R"
echo "decoder warnings decoding cut.mp4: $("$FF" -v warning -i cut.mp4 -f null - 2>&1 | wc -l | tr -d ' ')"
"$PY" -c "import json; a=json.load(open('mux.json'))['audio']; print('audio: ' + (', '.join(f\"{x['codec']} copied, {x['packets']} packets, starts {-x['first_offset_ticks']} samples before the cut (pre-roll), cut-time rounding {x['rounding_error_us']} us\" for x in a) or 'none'))"

# 4. Negative control: a PCM copy of frame N alone (what the idea looks like before the reference buffer is rebuilt)
"$PY" "$HERE/pcmcut.py" src.h264 $N only.h264 --only-cut > /dev/null; "$PY" "$HERE/mux.py" only.h264 src.mp4 only.mp4 > /dev/null
echo "negative control (frame N only): frames differing from source: $(hashes only.mp4 2>/dev/null | diff - want.txt | grep -c '^>' || true)"

# 5. Limit: the hiding needs an MP4/MOV edit list; Matroska shows the hidden pictures
q -i cut.mp4 -c copy cut.mkv
echo "same cut remuxed to MKV: $(hashes cut.mkv | wc -l | tr -d ' ') frames shown (want $(wc -l < want.txt | tr -d ' '))"
