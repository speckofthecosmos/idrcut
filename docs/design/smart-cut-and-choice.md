# T4 design: smart cut and one numeric speed/accuracy value (H.264, MP4 out)

Status: design, attempt 2 (job 261126-084006-idrcut; attempt 1 was 261126-082006, fixed here only in the copy tail: sections 2, 3, 4, 6-8, 10). Every number here is author-run on the Linux test machine unless a source is
named. Builds on `docs/METHOD.md` (M2, M3.8, ...), `docs/design/bounded-parse.md` (BP) and
`docs/design/end-points-and-joins.md` (EJ). Labels: **[sourced: ...]** a source read in this job (by this job's
research subagent, which read the code and reported file names); **[author-run]** run in this job; **[untested]** neither.

## 1. Existing implementations (searched first)
Searched: the three named projects' source and docs, plus web search for automatic exact-versus-smart choosers.
- **LosslessCut** (mifi/lossless-cut, `src/renderer/src/smartcut.ts`, `hooks/useFfmpegOperations.ts`) [sourced]:
  reads keyframes within +-10 s of the cut with ffprobe; a cut within 1e-6 s of a keyframe is a plain copy; otherwise
  the next keyframe is `keyframes.find(k => k.time >= time)`. The head is encoded to
  `Math.max(desiredCutFrom + frameDuration, losslessCutFrom - frameDuration)` ("Subtract one frame so we don't end up
  with duplicates when concating"), the rule the timing report in `run/notes/T4.md` found one frame short in 10 of 15
  cases. Encoder: the source codec name, `-b:v` = 1.2 x the stream bit rate (file size x 8 / duration when absent), no
  preset or CRF (libx264's default, medium); profile and level matching is commented out; `-bf` = the source's
  has_b_frames. Head and tail are separate files joined with ffmpeg's concat demuxer. Refuses more than one video
  stream and unknown FPS; the UI says "Smart cut is experimental and will not work on all files."
- **smartcut** (skeskinen/smartcut, PyAV; `smart_cut.py`, `media_container.py`, `video_cutter.py`) [sourced]: per
  GOP, a GOP wholly inside the kept range is remuxed, a partly covered GOP is decoded whole and the frames in range
  re-encoded. An H.264 keyframe counts only if it is an IDR (or carries SEI/SPS/PPS first). Profile copied from the
  source, quality by CRF (18 default), level not set; **`x264-params: sps-id=3`** "to avoid colliding with the source
  SPS id" (comment: should be chosen dynamically). One output stream from the source's template, so one stream header.
  No cost heuristic.
- **Avidemux smart copy** (admWiki `using:cutting`, forum topic 16372) [sourced]: existed up to 2.5.4 for MPEG-4 ASP
  only (re-encoded the frames that lost their reference with a fixed quantizer); removed in 2.6; never an H.264 feature.
- Others: avcut (anyc/avcut, C, re-encodes around each cut, H.264); a shell gist that inspired LosslessCut; an
  FFmpeg-devel request (2024-08) for native minimal re-encoding, still a request [pointers, not read].
- **No tool found that chooses between an exact method and a smart cut by cost.** The only automatic choice in the
  three is the no-op (a cut on a keyframe is a copy). So the head encode, its matching and the join reuse known
  practice (smartcut's free SPS id, its IDR-only keyframes); the cost model and the value are new.

## 2. What a smart cut writes
Let N be the cut (display index, M3.2), k' the first sync sample after N in decode order, which must be an IDR
(section 5). **Where each head's decode starts:** the smart head decodes from k, the IDR at or before N (BP's window
start); that is enough because nothing decoded after an IDR refers to a picture before it, and the head needs N .. k'-1
only. The exact head's decode starts where METHOD 3.3 says: the last IDR at or before *first*, the earliest picture to
rebuild (M3.4 step 3), which is k on the GOPs here but can be an earlier IDR when a reference in T lies before k.
- **N itself an IDR** (first in output order of its window): the exact method does **not** copy it. M3.4 puts N into S
  (rebuilt as a raw picture) and M3.5 adds the extra IDR; only N = 0 with DOFF = 0 takes `copy_unchanged` (M3.11, the
  guard at `tool/pcmcut.py` line 1632). [author-run] `pcmcut.py 720p_1min.mp4 750` (an IDR): `synthesized` 2,
  `pcm_bytes` 1,389,811, `extra_idr` true, `slices_patched` 249, 14,602,100 bytes. Method `copy` (the copy piece below, no
  head) exists **only when the value allows the smart cut** (V > 0 and section 5 passes); otherwise it is the exact
  method, byte-identical to today.
- **Head**: decode from k (the same bounded window BP opens) and encode display N .. k'-1 with libx264, closed: the
  first encoded picture is an IDR, no other IDR, `keyint` and `min-keyint` above the head length, `scenecut=0`, so
  exactly k'-N pictures are written. **The head ends exactly at k'-1** (not k'-1 minus a frame), so the output frame
  count is exact: (k'-N) encoded + every source frame from k' on (report: exact 15/15 with tail frames identical).
- **Tail: a NEW byte-copy piece ("copy from IDR")**, not the exact cut at k'. It generalises `copy_unchanged` from
  N = 0 / DOFF = 0 to an IDR that starts the bounded window (BP; window start = k') and is first in output order of that
  window: every NAL unit from k' on is copied, nothing rebuilt, no extra IDR, no M3.7 frame_num / POC patches (numbering
  already starts at the IDR). What it still rewrites: the SPS, per M3.8 (reorder depth; `--level`); timing SEI is moot
  because HRD is refused (section 5). Access unit 0 carries the window's SPS/PPS first (BP's window writes them).
  It is new code in the build and new text in METHOD.md (a smart-cut section, **not** a change to 3.4 or 3.11).
  [author-run spike, scratch copy of `pcmcut.py` with the guard widened to `order[N] == 0 and pics[0]['idr']`, not
  committed] at 720p N = 750: `copied_unchanged` true, 13,241,322 bytes; 1,052 frames, framemd5 identical to source
  frames 750..1801; every non-parameter-set NAL unit byte-identical to the source's from sample 750 (1,052 of 1,052).
- **Frames**: from k' on bit-identical to the source decode (C2); head frames lossy (PSNR reported, not gated).
- **Size**: the encoded span instead of raw pictures (table in section 4).
- Audio, subtitles, other streams: as the exact cut (M5; `mux.py` from t_N). Composition times: the head's pictures
  take the source's t_N .. t_{k'-1} and durations, so the cut shows the same timeline as an exact cut.

## 3. Parameter sets, profile, level, VUI (reuses EJ section 4 "Parameter sets")
- **The head is its own coded video sequence** (starts with an IDR) and k' starts the next one, exactly as range i and
  range i+1 of a join (EJ section 4): nothing in the tail refers to the head, and the active SPS may change at k'.
- **Ids.** The head uses `x264-params sps-id=H`, where H is the smallest id in 0..31 that no SPS and no PPS of the
  source uses (usually 1). x264 gives the PPS the same id: with `sps-id=1` the encode carries seq_parameter_set_id 1
  and pic_parameter_set_id 1 only [author-run: 10-frame libx264 encode, `trace_headers`]. So **no id carries two
  contents** across the join, EJ's rule. If no id is free: smart cut refused (section 5).
- **One sample description, several sets.** EJ writes one avcC from range 1 and no second `stsd` entry; this design
  keeps that. The smart cut's avcC lists the head's SPS/PPS (id H) **and** every source SPS/PPS id in force at k'
  (an avcC holds up to 31 SPS and 255 PPS [untested; recalled from ISO/IEC 14496-15, not opened]). AVCProfileIndication = the source's profile_idc (the head is encoded at the
  same one), profile_compatibility = the AND of both SPSs' constraint flags, AVCLevelIndication = the larger level.
  The sets are also in-band: the head's first access unit carries SPS/PPS H (x264 writes them), and k''s access unit
  carries the source's sets (the copy piece's access unit 0: SPS, PPS, then the IDR, in the spike above), so a player
  that ignores the avcC's extra sets still finds them.
- **The muxer**: `tool/muxjoin.py`'s layout with two pieces: piece 1 = the head (an `.h264` and `.aus.json` written by
  the encoder step, timed as the source's N .. k'-1), piece 2 = the copy piece at k' (section 2; new, with
  `pcmcut.py`'s output files). That muxjoin muxes each range as its lone cut by `mux.py`, then lays them on one timeline
  with the v9.8 placement, is today's code (read: `tool/muxjoin.py` docstring and layout); feeding it a head piece is new.
  Step 1 (each piece
  muxed as a lone cut by `mux.py`), step 2 (tracks matched) and the v9.8 placement are reused; the only change is that
  the output stream's extradata is the two-set avcC above instead of range 1's. The pieces abut on the timeline (head
  ends at t_{k'}), so where the placement gives them abutting media intervals the two video edits are one entry; if
  delta_i of the placement separates them, two entries are written and EJ's multi-entry warning is printed (which one
  occurs on the source set: measured in the build).
- **Profile.** Same profile_idc as the source: 100 -> `profile=high`, 77 -> `main`, 66 -> `baseline` (x264 writes
  Constrained Baseline, which a Baseline decoder accepts). Any other profile: smart refused (M2 already refuses
  non-8-bit and non-4:2:0; 110 needs a 10-bit libx264).
- **Level.** `level` = the source's level_idc; then the head never needs a higher level, and the avcC level is the
  source's. Under `--level=L` the tail SPS is rewritten as M3.8 says and the head is encoded at L.
- **VUI.** Copied into the encode: sample aspect ratio (`sar`), video_full_range_flag (`range`), colour primaries,
  transfer, matrix (`colorprim`, `transfer`, `colormatrix`), chroma_sample_loc (`chromaloc`), timing_info (`fps` =
  time_scale / (2 x num_units_in_tick), `force-cfr`). These must match or the picture shifts at k'. The reorder fields
  **may differ**: the head declares its own max_num_reorder_frames and max_dec_frame_buffering; `bframes` is capped so the
  head's reorder depth is at most the tail's (so the composition-offset layout of the tail stays the worst case).
  Whether every player handles a reorder-depth or DPB change at an IDR without a glitch: ffmpeg and Chromium are C2/C6
  of the build check; VideoToolbox and AVFoundation [untested; Mac sign-off item].
- **HRD.** A source whose SPS signals NAL or VCL HRD: smart refused (the CPB across the head/tail join is not
  modelled; EJ section 4's join rule, same reason).
- **idr_pic_id.** When the head is one picture (N = k'-1), the head's IDR and k' are consecutive IDRs and must differ
  in idr_pic_id (EJ section 4). x264 writes 0 for its first IDR [untested; recalled]; if k' carries 0, the head's IDR slices are rewritten
  to 1 with the tool's slice-header writer (M3.6). No copied slice is changed.
- A smart-cut output is not an idrcut input: its SPS ids differ mid-stream, which M2 refuses (`SPS changes ...`).

## 4. Costs, measured on the Linux test machine
Measurement: `spikes/t4-heads.py` (results `spikes/t4-heads-261126-082006.json`), Linux test machine, 4 cores, load 0.5 to 3.3
during the rows (this job's own run included), PyAV 19.0.2 libx264, the T2 enc clips `720p_1min.mp4` and
`1080p_1min.mp4` (High, levels 3.1 / 4.0, 30 fps, keyframes every 250 frames, B frames). Cuts in the GOP k = 500,
k' = 750 at N = k+1, mid, k'-1. Exact = `pcmcut.py IN.mp4 N` (median of 3, wall incl. Python start) and `mux.py`.
Smart head = PyAV seek to k, decode to k'-1, encode N..k'-1 at CRF 18 (best of 3; no Python start, no mux).

| clip | N | frames re-encoded | exact pcmcut s (decode / write) | raw pictures (MB) | exact mux s | smart decode s | encode s veryfast / medium | head MB veryfast |
|---|---|---|---|---|---|---|---|---|
| 720p | 501 | 249 | 1.00 (0.22 / 0.60) | 4 (4.2) | 0.29 | 0.26 | 1.28 / 3.18 | 2.83 |
| 720p | 625 | 125 | 1.22 (0.40 / 0.63) | 6 (5.6) | 0.26 | 0.26 | 0.69 / 1.46 | 1.42 |
| 720p | 749 | 1 | 1.14 (0.57 / 0.40) | 5 (4.2) | 0.28 | 0.27 | 0.01 / 0.01 | 0.03 |
| 1080p | 501 | 249 | 2.18 (0.31 / 1.59) | 5 (12.6) | 0.43 | 0.59 | 2.57 / 5.95 | 5.72 |
| 1080p | 625 | 125 | 2.62 (0.67 / 1.68) | 6 (15.7) | 0.33 | 0.53 | 1.37 / 2.94 | 2.85 |
| 1080p | 749 | 1 | 2.17 (1.02 / 0.90) | 4 (9.4) | 0.31 | 0.52 | 0.01 / 0.02 | 0.05 |

Encode speed: veryfast 182-194 fps at 720p, 92-97 at 1080p; medium 78-85 and 42. Whole-GOP decode: 0.26 s at
720p, 0.52-0.59 s at 1080p.

**What the heads are** (correcting the brief's premise): the exact method does **not** write raw pictures up to the
next keyframe. It rebuilds only the R reference pictures the decoder holds at the cut (4 to 6 here, M3.4) and copies
from the next picture on (`first_copied_decode` = cut decode + 1 in all six rows). Its head = the reference decode from
k to past N (`end_decode` 537 / 661 / 783) + R raw pictures (write 0.4-1.7 s, the larger part at 1080p) + mux of
their bytes. The smart head = a decode of the whole GOP k .. k'-1 + an encode of k'-N frames.
- So **smart wins late in the GOP and loses early**: 720p veryfast, smart 0.27-1.54 s against exact 1.0-1.22 s
  (pcmcut alone); equal near 150 re-encoded frames. 1080p veryfast, 0.53-3.16 s against 2.17-2.62 s; equal near 180.
  At medium the crossover is about 60-70 frames (720p) and 70 (1080p). (Interpolated from the rows; the smart
  figures lack Python start, the bounded parse and the mux, so the true crossover is a little lower.)
- **The exact head runs to k'-1, not to E**: the rows above include, besides the decode and the R raw pictures, the
  extra IDR and the M3.7 header patches of every copied picture from E up to k' (`slices_patched` 247 at N = 501; corrected in the build from 249, per the design check).
  For N at an IDR the exact method still rebuilds (section 2): `pcmcut.py IN 750` 0.57 s at 720p, 1.03-1.06 s at 1080p,
  against the copy piece's 0.10-0.12 / 0.15-0.16 s (`seconds_total`, [author-run], 3 runs at 1080p, 2 at 720p).
- **Shared tail work, left out of the model**: writing the access units from k' to the end and muxing them. It is
  equal because from the next IDR on the exact method copies every slice unchanged (M3.7 last paragraph), as the copy
  piece does; the copy piece's own fixed cost (about 0.1 s above) is on both sides too. T2's Q3 rows (720p 60 min early 48.11 s, 1080p
  178.44 s; late 2.80 / 4.21 s; `run/reports/T2-pipeline-261125-220006-idrcut.md`) are dominated by copying it,
  which a smart cut also does. The v6 figures in `run/notes/T4.md` (decode from the file start) are used here only for
  frame counts and sizes: idrcut adds 4.2-14.3 MB per cut there, a smart cut 0.03-10.6 MB; the rows above agree
  (raw 4.2-15.7 MB, head 0.03-5.7 MB).

## 5. Smart cut refused (falls back to the exact method; refused outright only when nothing can cut)
Each is printed as the reason (section 7) and, at `--speed=100`, the exact method is used instead and named.
| Condition | Reason text |
|---|---|
| The first sync sample after N is not an IDR (recovery-point I picture, open GOP) | `smart cut: next keyframe d=... is not an IDR` |
| No sync sample after N (or after N up to B) | not refused: the head runs to the last frame (or to B), all re-encoded |
| libx264 absent from PyAV's build (`av.codec.Codec('libx264','w')` raises) | `smart cut: libx264 not available in PyAV` |
| profile_idc not 66, 77 or 100 | `smart cut: profile P has no matching libx264 profile` |
| NAL or VCL HRD signalled | `smart cut: HRD signalled (the CPB across the head/tail join is not modelled)` |
| No SPS/PPS id in 0..31 free | `smart cut: no free parameter-set id for the head` |
| A join whose heads' SPS/PPS bytes differ | `smart cut: heads in one join produced different parameter sets` (that range uses exact) |
| No IDR sync sample at or before N (the head cannot be decoded; build attempt 2) | `smart cut: no IDR at or before the cut` |
| A Baseline (without constraint_set1) or Extended head window whose slices actually use arbitrary slice order, redundant pictures or SP/SI slices (read in the stream, not inferred from profile_idc; build attempt 2) | `smart cut: the head window uses arbitrary slice order, redundant pictures or SP/SI slices (profile P)` |
| `pcmcut.extraction_keeps_all` fails: the track's first sample is not a sync sample or the edit list drops samples, so the README extraction does not have one picture per MP4 sample and N does not name a sample (r_intra_refresh: 448 pictures for 449 samples; build attempt 4). Tested BEFORE the no-IDR row and every other test that reads a sample by N (right after the range test on N), so it is the text wherever it holds: on such a track a statement about IDRs or keyframes at sample N would be made in the wrong index (r_intra_refresh N=164: picture 164 is the IDR in sample 165; build attempt 5) | `smart cut: the track's first sample is not a sync sample or its edit list drops samples (the cut index does not name an MP4 sample)` |
Method `copy` (N itself an IDR sync sample, first in output order) writes no head, so the head's rows (next keyframe an IDR, profile, libx264, free id, the two rows above) do not apply to it: it is used at every such N the value allows, except under HRD or when the copy piece itself refuses (then the exact method, with the piece's text).
Every M2 refusal still applies to the exact method; if both refuse, the M2 text is printed (exit 3, nothing written).

## 6. The numeric value (experimental: the scale may change)
`--speed=V`, an integer **0 .. 100**. **Experimental** (range, ends, rule and default may all change):
- **V = 0**: always the exact method (bit-exact, today's output byte-identical for every N, an IDR included, C5).
- **N an IDR**: at every V >= 1 that section 5 allows, `copy` (no head; T_smart is the copy piece alone, less than
  T_exact). Its frames equal the exact cut's; its bytes differ (no raw picture, no extra IDR).
- **V = 100**: always the smart cut when section 5 allows it (fastest, smallest, head frames lossy).
- **Between**: the smart cut is chosen when `V x T_exact >= (100 - V) x T_smart`, i.e. when the exact head is predicted
  to take at least (100-V)/V times the smart head. V = 50: the faster of the two; V = 25: smart only when 3 x faster;
  V = 75: smart unless it is more than 3 x slower. Raising V can only turn exact into smart (monotonic, C3).
- The rule is applied to the predicted seconds as they are printed (rounded to 3 decimals; build attempt 4), so the
  method always follows from the printed values; a tie after rounding gives the smart cut at V >= 50.
- **Default (proposed): 0**, so nothing a user does today changes until they ask for speed; the alternative default
  is 50 ("pick the faster"). The default may change.
- Size is reported, not part of the rule (one value, one trade-off: time against exactness).

**Inputs and how each is measured** (S2):
| Input | Source | Measured how |
|---|---|---|
| codec / profile / level / HRD / ids | the SPS and PPS (BP parse) | parsed; decides eligibility (section 5) |
| keyframe spacing G = k' - k | the MP4 `stss` and the window's IDR check | read; sets the smart decode (G frames) |
| position p = N - k, re-encoded F = k' - N | N and the keyframes | computed |
| R, raw pictures, and their bytes | M3.4's buffer simulation (before any decode) | computed |
| decode speed D (fps, this resolution) | calibration | timed |
| encode speed E (fps, this resolution, libx264 veryfast, CRF 18) | calibration | timed, never assumed |
| raw-picture write w (s per picture, this resolution) | calibration, then each exact run's `seconds_write` / R | timed |

Model: `T_exact = (p' + lead) / D + R x w + P x c` (p' = pictures decoded from M3.3's start IDR to N; lead = the
pictures decoded past N, from the simulation; P = copied pictures from E to k'-1, patched per M3.7; c timed per patched
picture from each exact run, like w);
`T_smart = G / D + F / E`. Both omit what both methods share (start, parse, tail copy, mux of the tail).
**Calibration**: on the first run at a given (width x height, libx264 build, preset, CPU count, host name), the tool
decodes and encodes 60 frames of the source from k and writes one raw picture, about 0.5 s at 720p by the table, and
stores D, E, w in `~/.cache/idrcut/speed.json`. Every later smart or exact run updates that entry with its measured
rates (mean of the last 5), and `--recalibrate` redoes it. A machine's speed is therefore its own, measured, and a
loaded machine drifts the entry toward its load. Preset: veryfast (smaller and faster than medium on these rows).

## 7. What the tool prints (S3)
One stderr line on every run, before the cut is written (figures in these examples are illustrative, shaped on section 4's rows):
`METHOD: smart (speed=50: predicted exact 1.21 s, smart 0.94 s; GOP 250, cut at +125, 125 frames re-encoded,
6 raw pictures avoided; libx264 veryfast 182 fps, decode 960 fps, measured 2026-11-26 Linux test machine)` or
`METHOD: exact (speed=50: predicted exact 1.10 s, smart 1.61 s; ...)`,
`METHOD: exact (speed=100: smart cut: next keyframe d=750 is not an IDR)`, `METHOD: exact (speed=0)`,
`METHOD: copy (speed=50: N is an IDR; byte copy from N, no head)`; at V = 0 an IDR cut prints
`METHOD: exact (speed=0)` like any other. The JSON summary (`pcmcut.py` stdout; `mux.py` repeats it) gets:
- `method`: `exact` | `smart` | `copy`; `speed`: V; `reason`: the text after `METHOD: ` in brackets;
- `choice`: `{rule: "V*T_exact >= (100-V)*T_smart", predicted_s: {exact, smart}, inputs: {codec, profile_idc,
  level_idc, gop_frames, position, reencoded_frames, raw_pictures, raw_bytes, decode_fps, encode_fps, raw_write_s,
  calibration: {file, measured_at, host, preset}}, smart_refused: text | null}`;
- after the run, `actual_s` of the method used (so the build check can compare prediction and outcome);
- smart only: `head: {first: N, last: k'-1, frames, bytes, encoder: "libx264", preset, crf, sps_id, pps_id,
  profile_idc, level_idc}` and `avcc_sets: {sps: [ids], pps: [ids]}`.

## 8. --end and joins (S5)
- **--end=B with B >= k'**: supported. Head as section 2; tail = the copy piece with `--end=B`: the end filter that
  `copy_unchanged` already takes (its `end` argument, EJ section 2: written up to d_max, non-reference pictures shown
  after B left out, references after B hidden; [untested] on a window starting after sample 0).
  The video edit ends at t_B + dur(B) as EJ says.
- **--end=B with B < k'** (the range lies inside one GOP): supported, **head only**: display N .. B are encoded,
  nothing copied, no tail SPS (the avcC holds the head's sets only); as LosslessCut does. The model then compares
  T_exact (with EJ's end-point filter, d_max) with `T_smart = (B - k + 1) / D + (B - N + 1) / E`.
- **Joins (`--ranges`)**: supported per range. The value is applied to **each range on its own** (its own k, k', p,
  F); a join may mix methods, and the stderr line is printed once per range (`METHOD: range 2 [A,B]: smart (...)`),
  with `ranges[i].method` and `.choice` in the JSON. A smart range is two pieces (head, tail) and an exact range one;
  `muxjoin.py` lays all pieces in order as it lays ranges (EJ sections 4, 5): one edit entry per range (a smart
  range's two abutting pieces count as one where the placement allows, section 3). Parameter sets: every head in the
  join uses the same id H and the same encoder options, so their SPS/PPS bytes are expected identical; if they are
  not, that range falls back to exact (section 5). The source's sets take EJ's one rewrite (max reorder depth over the
  exact ranges and the tails). The avcC: id H plus the source ids. HRD join: refused as EJ section 8 says, whatever V.
- `--match-implicit-priming`: as EJ (one range only); with a smart cut the head's first picture is the source's N,
  so the audio rule is the exact cut's.

## 9. Encoder (brief item 4)
- **libx264 through PyAV** (`av.CodecContext.create('libx264', 'w')`), on every platform. On the Linux test machine PyAV 19.0.2 has it
  (review 261126-081506; this job's encodes ran on it). The static ffmpeg is not used for encoding (one decoder and one
  encoder in-process, no second pipeline).
- **Absent**: the smart cut is unavailable; every cut uses the exact method with reason
  `smart cut: libx264 not available in PyAV`, at every V (V = 100 included); nothing is refused for it.
- **No hardware encoder on the Mac.** h264_videotoolbox cannot be told the SPS id, writes its own VUI and level, and
  its output differs by machine and OS, so the head could not be matched as section 3 requires; its speed would be
  attractive but is not used. (Whether the Mac's PyAV wheel even includes it: [untested].) The Mac's libx264 speed is
  measured by the same calibration there.

## 10. Open for the build and the check
- METHOD.md gets a smart-cut section for the copy piece and the head (sections 2, 3); 3.4 and 3.11 unchanged.
- Whether muxjoin's placement gives one edit entry or two for a smart cut (section 3), on the source set.
- Player behaviour at the head/tail SPS switch: ffmpeg and Chromium in the build check (C2, C6); VideoToolbox,
  AVFoundation, Safari [untested; Mac sign-off "T4 smart cut"].
- The crossover in section 4 is from six cuts on two synthetic clips at one GOP length; C3 checks only monotonicity
  and the ends, not that the prediction is right. `actual_s` lets the check report prediction error.
