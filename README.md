# idrcut

Cutting a video without re-encoding means cutting at a keyframe, which can be seconds from where you wanted. To start on the exact frame instead, other tools re-compress the first second or two of the clip, and that part loses quality. This tool does both: it starts on any frame, and every frame it shows decodes to the original picture. It gets there by writing the picture at the cut back in without loss and copying everything after it.

What that makes possible:

- a lossless editor that stays lossless when you cut between keyframes
- one scene saved from a long video, starting on the frame you picked
- uploads trimmed on a server with the original picture intact
- a long recording trimmed to the exact frame, with nothing re-compressed

Why that matters outside video software: every time a video is re-encoded it loses a little, like a photocopy of a photocopy. So:

- An archivist can pull one interview out of a three-hour recording, and the clip is the same picture as the master.
- A reporter can clip the ten seconds that matter from a hearing or a body camera, starting on the exact frame, and every frame shown is the picture that was recorded.
- A parent can cut the first steps out of a long phone video without the picture getting softer each time it’s trimmed.
- A coach or a teacher can clip one play or one explanation and have it start exactly where they pointed.
- A vidder can pull the shots they need out of a film or an episode, each starting on its exact frame, and edit from clips that are still the original picture.

It does this today for H.264, VP9 and AV1, and for H.264 it also handles end points, joins and a skip list. Harder cases, like the interlaced video in many tape archives, aren’t built yet; this can be the foundation for them.

How it works is in [docs/METHOD.md](docs/METHOD.md), with a design note for each part in [docs/design/](docs/design/).

## Try it

Needs Python 3.12 or later and ffmpeg.

```sh
git clone https://github.com/speckofthecosmos/idrcut && cd idrcut
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# H.264: start in.mp4 at frame 47 (rebuild, then write the MP4)
.venv/bin/python tool/pcmcut.py in.mp4 47 cut.h264 > cut.json
.venv/bin/python tool/mux.py cut.h264 in.mp4 cut.mp4 > mux.json

# H.264 skip list: keep the whole file, play only these ranges
.venv/bin/python tool/muxjoin.py in.mp4 out.mp4 --keep=47-300,900-1200

# VP9: one step, same container out as in
.venv/bin/python tool/vp9tiers.py in.webm 47 out.webm

# AV1: one step, same container out as in
.venv/bin/python tool/av1tiers.py in.mp4 47 out.mp4
```

`--end=300` on the `pcmcut.py` line ends the cut at frame 300; `--ranges=47-300,900-1200` in its place joins ranges into one file.

## How far to trust it

| What | How it was checked | Result |
|---|---|---|
| H.264 start on any frame | Validated by an agent that didn’t write it, in four decoders, Apple’s included | 2,541 cuts, 0 wrong frames; 347 refused rather than guessed |
| End points, joins, skip lists, VP9, AV1 | An agent that didn’t write them, in software decoders and headless Chromium | every produced cut exact |
| Apple’s VideoToolbox and AVFoundation | A later pass, on an earlier build | nearly all exact; three misses open, cause not known (counts in the record) |
| Audio on Apple’s decoders | [Checked on a Mac in AVFoundation, 2026-12-04; see the record](docs/CHECKS.md#mac-audio) | 153 MP4 cuts: every audio track intact, and in sync to the sample in all but one case (the known bug under Limits) |
| Apple’s players, Safari, Firefox, phones, TVs | Not tried | |

The full record is in [docs/CHECKS.md](docs/CHECKS.md).

## Limits

What the method costs:

- Each H.264 cut adds 9.45 to 15.75 MB at 1080p on x264-default clips, because the pictures at the cut are written in raw.
- H.264 output is always an MP4, because a few pictures are hidden with MP4’s edit list.
- Joins and skip lists need a player that honours edit lists (ffmpeg and Chromium do).
- AV1 in MP4 is written the way Apple’s AVFoundation can decode, which makes the cut 3 to 11 times bigger than the tool’s smaller AV1 method; `--allow-apple-unplayable` keeps the smaller one.
- That smaller AV1 method needs a patched libaom, built by `tool/av1helper/build.sh`.

Not built yet:

- H.264 that isn’t progressive 8-bit 4:2:0 (10-bit, 4:2:2, interlaced); the tool refuses it.
- End points, joins and skip lists for VP9 and AV1.
- HEVC.

One known bug:

- In an H.264 cut with an end point, an audio track that starts partway through the kept range is slightly off in Apple’s AVFoundation: an AAC track plays 1 sample early, and the track runs up to 52 ms past the last video frame.

## Who made it

speckofthecosmos designed the method and directed the build. Claude agents (Anthropic’s model) wrote the Python and ran the checks. Nobody maintains this code, so forks are welcome: it’s MIT-licensed, and a credit line is appreciated but not required.
