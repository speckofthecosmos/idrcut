# T2: cut time and the whole-stream parse

## Version 9.4 (author-run): the pipeline: mux.py reads only what the cut needs

### Search first
- **libavformat's index, through PyAV.** PyAV 19 exposes `Stream.index_entries` (`av.IndexEntry`: `timestamp`, `pos`,
  `size`, `flags`, `is_keyframe`, `is_discard`), built by the mov demuxer from the sample tables at open time
  (`mov_build_index`, then `mov_fix_index` for the edit list). Reading all 108,000 entries of the 720p 60-minute clip
  takes 87 ms (author-run). The mov demuxer's `mov_read_packet` returns exactly these entries in order (dts = the entry's
  timestamp, data at `pos`), so the index is the list of packets a whole-file demux gives. What the index lacks: the
  composition offsets (pts), and per-packet durations for the last packet (taken from the edit). pcmcut's v9 note says
  the same (`mp4_index` comment: "carries no composition offsets and is rewritten for edit lists").
- **Seek semantics.** `container.seek(ts, stream=s, backward=True, any_frame=False)` goes to the index entry of the
  last keyframe at or before `ts` (dts in the stream's time base; `mov_read_seek` / `av_index_search_timestamp`), and a
  demux of `s` alone then skips the other streams' samples.
- **Existing cut tools** (named in T2-diagnosis.md): smartcut, avcut, LosslessCut seek by the container's keyframe
  index the same way; none of them reproduces this tool's whole-file packet lists byte for byte, which is what the
  identity gate needs, so the reuse is libavformat's own index plus pcmcut's table reader, not another tool.
- **Reused here:** pcmcut's box reader (`_boxes`, `_arr`, `WindowFallback`) in `mux.py`'s `track_tables`, which reads
  stts/ctts/stsz/stsc/stco/co64/elst for every track (pcmcut's `mp4_index` stays as it is: it is the first video track
  only and needs avcC).

### The rule the code uses (`bounded_packets`)
For one stream: the tables give every sample's decode delta, composition offset, size and chunk offset; the index gives
every packet's dts and byte position. The bounded path holds only when
1. the trak has no edit list or one edit at rate 1 with media_time >= 0 (then `mov_fix_index` can change only entries
   before the media time or past the edit's end, which shows in 2 to 4);
2. the index has one entry per sample, in table order (positions and sizes equal); for audio and subtitles a prefix of
   the samples is allowed (ffmpeg's mov_text muxer ends a track with an empty sample at the edit's end that the
   demuxer leaves out of the index, and so out of a whole-file demux); for video every sample (display rank counts all);
3. no empty sample, none past the end of the file, no two samples at one position, and index dts steps equal stts;
4. the first 8 packets, every packet the cut uses, and every packet whose bytes are copied are demuxed after a seek and
   each one's pts, dts, size and duration equal the tables' (pts = dts + composition offset + one constant, fixed by the
   first packet read; the last packet's duration is the demuxer's, since it comes from the edit).
Anything else raises and that stream is read the old way (a fresh opening, whole file), with the reason in the JSON
summary's `read_path`; `--whole-read` forces the old way for every stream.

### Read paths changed
- **Video timestamps** (was: demux of every video packet). Display index k = rank of the composition time over all
  samples (the tables give it for every sample); only the packets at display 0, N and the display indices in the cut's
  `aus` are demuxed (plus the first 8).
- **Audio** (was: one demux pass over every audio stream). Timing of every packet from the tables (the uniformity and
  contiguity checks and the warnings still see the whole track), the last packet demuxed for its duration; `audio_plan`
  then picks k0 (the pre-roll rules are unchanged), and the bytes of packets k0 to the end are read after a seek and
  checked again.
- **mov_text** (was: demux of every packet). Timing from the tables; the cues from the first one still on screen at
  the cut time to the end are read after a seek. A cue before that one ends by the cut time, so `subtitle_plan` skips it
  without its bytes.
- **Edit-list flags** for `--match-implicit-priming` (was: `source_edit_lists` reads the whole file into memory to find
  the moov): from the tables, the old function as fallback.
- **frame_ticks** is unchanged: it already demuxes at most 7 audio packets from the start of the file.
- **The README sequence** now gives pcmcut the MP4 (build phase, v9.3) instead of a whole-file `h264_mp4toannexb` copy.

### Identity (author-run, scratch 261125-100006-idrcut)
- 300 of 300 cuts byte-identical to HEAD's mux.py (v9.3) with the same WARNING/NOTE lines and JSON summary
  (`read_path` aside), on every MP4/MOV in media/src-audio, src-audio-v5, src-subs-v6 and n09_vfr_with_audio, N in
  {0, 1, n/3, n/2, n-2, n-1}, default and `--match-implicit-priming` (final code: run cmp4). Streams that fell back:
  a09_pcm.mov's PCM track (the index groups 287,744 samples into 281 packets) and one AAC track with two edits; every
  video and mov_text stream took the bounded path (mov_text only after the prefix rule above).
- Selfcheck: 81 passed, 0 failed (`case_bounded_mux` 12 of 12).

### Timing (author-run, Linux test machine, load 1.5 to 2.5, median of 3, late cut N = frames - 400)
Clips: the build check's `$W/cache/t2clips-mp4` video (-c:v copy) with AAC stereo 48 kHz and a mov_text cue every 10 s
(made with `$W/bin/ffmpeg`). Note: `$W/cache/t2clips` (named in the pipeline gate's Q3) was wrapped from raw streams,
and its composition times do not follow POC order, so pcmcut's MP4 input falls back to the whole file on it
("composition order differs from POC order in the window"); its 60-minute late cut took 25.8 to 40.8 s end to end.

| clip | end to end | pcmcut (MP4 in) | mux.py | max RSS pcmcut / mux | old mux.py (v9.3), once |
|---|---|---|---|---|---|
| 720p 1 min | 1.33 s | 1.03 s | 0.28 s | 81 / 73 MB | 0.28 s, 82 MB |
| 720p 60 min | 2.72 s | 1.08 s | 1.61 s | 81 / 190 MB | 5.35 s (warm cache; 17.16 s in the first run), 1,588 MB |
| 1080p 1 min | 2.64 s | 2.22 s | 0.40 s | 131 / 100 MB | 0.37 s, 121 MB |
| 1080p 60 min | 3.99 s | 2.28 s | 1.69 s | 131 / 204 MB | 101.07 s, 2,965 MB |

The new mux.py output is byte-identical to the old one, with the same WARNING lines and JSON summary, on all four.
60 min / 1 min: 720p 2.04x time, RSS (max over the two steps) 190 / 81 = 2.35x; 1080p 1.51x time, 204 / 140 = 1.46x.
**Open:** the 720p ratio is just over 2x. What is left grows with the file: mux.py's Python work over each packet of
the index and the tables (168,750 AAC and 108,000 video entries: building the index tuples 0.39 s, the tables 0.29 s,
the packet list 0.2 s; profile of the 720p 60-minute late cut) and the ~120 MB of objects that holds. Things not tried:
skipping the table parse of the audio track where the index alone gives dts (only pts needs ctts, which AAC lacks),
and checking the index against the tables in a C-level comparison (`array` built straight from the index).

## Version 9.3 (author-run): the three open refusals closed, the truncated-SEI regression

### `frame_num gap in a stream whose SPS does not allow gaps ...`: fixture
Selfcheck `drop_gap` / `drop_gap_mp4` (`case_dropped_refusals`): the clip of the other v9.2 fixtures (320x240, no B
frames, an IDR every 30) with picture 5, a reference P picture of the first GOP, removed. Picture 6's frame_num then
jumps by 2 under an SPS without `gaps_in_frame_num_allowed_flag`. The raw stream is refused with this text; the MP4
(29 samples before the second IDR, which is sample 29) is cut at N = 42 on the bounded path from sample 29, all 47 frames
from N equal to the source decode. Author-run, 2 of 2 pass. (The removal is the cleaner form of the reviewer's
extra-reference-slice recipe; the selfcheck uses it.)

### `B picture {i} with an empty list 1`: closed by a fallback, no fixture
From the code (pcmcut.py, "DPB simulation over the whole stream", lines 1597-1634 at this commit): the refusal (1621)
needs a B picture decoded while `dpb` is empty. `dpb` starts empty; a reference picture always ends with
`dpb.append(i)` (1634) after the IDR reset `dpb = []` (1627), the MMCO 1 removals (1631) or the sliding window
(1633: it removes one only when `len(dpb) >= max(max_refs, 1)`, so max_num_ref_frames 0 still keeps one); a
non-reference picture does not touch it (1624); MMCO 2-6 stop the loop (`i >= L_lt`, 1601). So once the stream's first
reference picture is decoded, `dpb` is never empty again, and the refusal can only hit a B picture decoded before the
first reference picture of the whole stream.
On the bounded path sample 0 is a sync sample (v9.1, `extraction_keeps_all`) and is the stream's first picture. New
fallback in `mp4_window` (pcmcut.py 1344-1361): when S > 0 and sample 0 has no slice, its first slice has
nal_ref_idc 0, or any of its slices is a B slice (slice_type read from the slice header) or cannot be read, the path
falls back to the whole file. Otherwise picture 0 is a reference picture that is not B, `dpb` is non-empty from picture 1
on, and no picture before S can take that refusal: it is unreachable before S, so it is closed, not dropped. In the
window the refusal is reached exactly as on the raw path (same code over the same pictures).
Selfcheck `drop_nonref0`: the same clip with sample 0's IDR rewritten to nal_ref_idc 0 falls back with this reason and
gives the raw stream's output. Usability measure (author-run): of the 126 MP4s in the validator's media set, 124 pass
`extraction_keeps_all`; all 124 also pass the new sample-0 rule (0 new fallbacks).

### `could not align ffmpeg header trace with the NAL units (k/n)`: no fixture (P3 exception, LOOSENED, review 261125-065005-idrcut)
Tried (author-run, about 10 minutes, scratch 261125-065505-idrcut; the reviewer's 160x96 -g 25 -bf 2 clip, cut N = 60,
the NAL units inserted after the fifth slice, default and `--full-parse`): an auxiliary slice (type 19, a copy of a P
slice), an SPS extension (13), a prefix NAL (14), a subset SPS (15), a slice extension (20), types 0 and 24, two AUDs in a
row, the IDR's SEI twice in a row. All 18 runs cut (exit 0). The reviewer's six (garbage slices, SEI, AUD, PPS, SPS,
end of sequence) gave other refusals or a cut.
Why none triggers it, and why its cause cannot change a cut on the bounded path:
- The pairing (pcmcut.py 1469-1478) walks pcmcut's NAL units in order and takes the next trace unit when its
  nal_unit_type matches; that greedy match consumes every trace unit exactly when the trace's type sequence is a
  subsequence of pcmcut's. A NAL unit CBS drops or does not trace (unknown types, a unit it fails to read, the
  `Extradata` units, filtered) keeps the subsequence and cannot cause the refusal. Only a unit CBS reports and pcmcut's
  split does not have (or has with another type, or in another order) can.
- Both split on `00 00 01`. ffmpeg's NAL reader also ends a unit at `00 00 00` / `00 00 02` (libavcodec/h2645_parse.c,
  `ff_h2645_extract_rbsp`, as recalled, not re-read for this note); any such byte run inside a
  NAL unit is not emulation-prevention canonical, and the round-trip check refuses it before the trace is read (1466,
  and 1454 on the cheap parse). With canonical units the two splits give the same units with the same header byte.
- So the refusal is pcmcut's guard on its own pairing with ffmpeg's trace, not a property of the pictures the decode
  after the start IDR depends on. On the bounded path the window is parsed on its own (light parse, or the trace of the
  window file alone when that falls back): a disagreement in content before S is not read, and one inside the window
  meets the same check, run on the window's bytes.

### Raw `.h264` regression since v8: truncated SEI
An SEI NAL unit whose payload is the single byte 05 (`06 05`) before the second IDR made `sei_msgs` (via
`timing_sei`) raise IndexError on the cheap parse. `light_units` now reads every SEI with `sei_msgs` and raises
LightFallback when it fails (pcmcut.py 385-390), so the v7 parse decides: same refusal text as T1 snapshot
T1-check-2ed338562a (`frame_num gap ...`; why v7 gives that text for this input was not traced). Selfcheck
`sei_truncated_raw` (`case_sei_truncated`) compares the text with the T1 snapshot's text, kept in the selfcheck, or with
a live run of the snapshot when `T1_PCMCUT` names it (author-run with it set: pass). HEAD before the fix on the same input:
IndexError. Usability measure (author-run): of 919 SEI NAL units in the 122 raw streams of the validator's media set,
one stream (r_crew_cif, interlaced) has an SEI `sei_msgs` cannot read; the cheap parse already fell back on its SPS
format before reaching it, and HEAD, this version and the T1 snapshot refuse it with the same text at N = 0, 20, 150.
Out of scope, unchanged: a one-byte slice NAL (`01 80`) crashes v7 too.

### Fact -> fixture: changes to the v9.2 table
| Fact / refusal before the start IDR | Fixture or fallback |
|---|---|
| `frame_num gap in a stream whose SPS does not allow gaps ...` | selfcheck `drop_gap_mp4`, `drop_gap` (picture 5 removed) |
| `B picture {i} with an empty list 1` | **fallback** on sample 0 (above); selfcheck `drop_nonref0` |
| `could not align ffmpeg header trace with the NAL units (k/n)` | no fixture: attempts and argument above (P3 exception, LOOSENED) |
Every other row of the v9.2 table stands.

### Time budget
T2_RUN_TIMEOUT defaults to 600 s (`harness/t2b-timing.py`, `RUN_TIMEOUT`). 1080p 60-min early cut (N = 123, MP4 input):
v9.2 150.1 s, 673 MB; v9.3 117.0 s wall, 670 MB max RSS, bounded path from sample 0, light parse (one run, `/usr/bin/time -v`, Linux test machine). Both fit the 600 s default with room; the run-to-run spread on this host was not measured.

## Version 9.2 (author-run): the window streamed, fixtures for the dropped refusals

### Streaming (fix 2 of the review 261125-062001-idrcut)
Search first: nothing new to reuse. The window is already written to disk sample by sample (`mp4_window`); what held
memory was the cut reading that file whole (`split_nals` over the bytes, every NAL unit a copy) and building the whole
output in a `bytearray`. Changed, on the bounded path only for the reading, on both paths for the writing:
- `window_nals` reads the window file in 16 MB blocks (`iter_nals_file`: the same units as `split_nals`, start code for
  start code). A slice NAL unit longer than 512 bytes is kept as a `NalRef`: its first 512 bytes (all `light_slice`
  reads; the same prefix v8.1 reads), its offset and length in the window file, and `canonical()` computed on the whole
  unit while it was in hand. Every other NAL unit (parameter sets, SEI, AUD, short slices) is kept whole.
- `full(nal)` reads a slice back from the window file where the bytes are needed: writing it out, patching its header,
  the reference decode's packets, the parameter-set trace's one slice.
- `assemble` counts on every pass of the HRD lead search and writes to the output file only on the last pass; the
  counts of that pass are asserted equal to the counted one. `copy_unchanged` writes as it goes.
- The v7 parse of a window the cheap parse does not cover reads every slice back (`nals = [full(n) ...]`): that path
  still holds the window, as before.
RSS is then the tables, the per-picture header records (units, pics) and the slices of the rebuild region as they are
read, not the file.

Measured (author-run, Linux test machine, one run each, `/usr/bin/time -v`):
| cut, MP4 input | v9.1 | v9.2 | output |
|---|---|---|---|
| 720p 60 min early (N=123) | 37.5 s, max RSS 3,308 MB | 44.7 s, max RSS 637 MB | .h264 and .aus.json byte-identical (cmp) |
| 1080p 60 min early (N=123) | timed out in the check | 150.1 s, max RSS 673 MB | not compared (v9.1 does not finish in the slice) |
| 720p 60 min late (N=107600) | - | 1.09 s, max RSS 79 MB | - |
The early cut stays linear in what it copies (the window is most of the file); about 7 s of the 720p time is reading the
slices back from the window file.

### Dropped refusals: fixture or fallback (fix 3)
Built like the MMCO 5 fixture: the offending NAL unit is put in sample 1 of an x264 clip (IDR every 30 frames); the raw
stream is refused with the refusal's text, the MP4 is cut at N = 42 from the IDR at sample 30 on the bounded path, all 48
frames from N equal to the source decode (selfcheck `case_dropped_refusals`).
New fallback (`mp4_window`): an SPS in the start sample or the avcC with profile_idc 88 (Extended) or 66 without
constraint_set1 (Baseline, not Constrained Baseline) falls back to the whole file. Those are the only profiles that allow
arbitrary slice order, redundant pictures (Baseline, Extended) and SP/SI slices (Extended), so those three refusals are
closed by this fallback, not dropped. Residual: a stream that breaks its own profile (an SP slice in a Main stream) before
the window is not detected.

### Fact -> fixture (for the checker; supersedes the v9.1 table)
| Fact / refusal before the start IDR | Fixture or fallback |
|---|---|
| leading non-sync samples / edit list change the picture count before S | fallback; selfcheck `mp4in_leadP`, matrix r_intra_refresh, c_MR5_TANDBERG_C |
| N range (refusal text equal to the whole-file path) | selfcheck `mp4in_n_range` (N = 90, 10^6) |
| `long-term reference / memory reset syntax ...` | selfcheck `mmco5_mp4`, `mmco5_window` |
| `emulation-prevention round trip failed` | selfcheck `drop_ep_mp4`, `drop_ep` (SEI with `00 00 03 07` in sample 1) |
| `SPS changes size, POC/frame_num layout or format mid-stream` | selfcheck `drop_sps_mp4`, `drop_sps` (a 160x96 SPS, id 3, never referenced, in sample 1) |
| `slice groups (FMO)` | selfcheck `drop_fmo_mp4`, `drop_fmo` (a PPS id 3 with two slice groups, never referenced, in sample 1) |
| `slice does not belong to the current picture (arbitrary slice order ...)`, `SP/SI slices`, `redundant pictures` | **fallback** on the profile (above); selfcheck `drop_baseline` |
| composition order != POC order | fallback; selfcheck `mp4in_fallback` (falls back on its edit list first) |
| `frame_num gap in a stream whose SPS does not allow gaps ...` | **open: no fixture, no fallback** |
| `could not align ffmpeg header trace with the NAL units (k/n)` | **open: no fixture, no fallback** |
| `B picture {i} with an empty list 1` | **open: no fixture, no fallback** |
The three open rows have no signal in the tables or the window (they need the slice headers before S). The next step:
a fixture each (a frame_num jump in sample 1 of a clip whose SPS forbids gaps; a B picture in the first GOP whose list 1
is empty; a NAL unit CBS does not trace in step), or a decision that they stay dropped.

### n07 `reference_decode`
Unchanged from v9.1 (below): exempt from P2(b) when the bytes are equal (review 261125-062001-idrcut).

## Version 9.1 (author-run): the extraction's picture count before the window, fixtures

### The offset before S (fix 1 of the review 261125-062001-idrcut)
The window's decode and display offsets are S only if the README extraction (`ffmpeg -c copy -bsf:v h264_mp4toannexb`)
has one picture for every sample before S. Two rules in ffmpeg drop samples there:
1. libavformat `mov.c` `mov_fix_index` applies the edit list: it keeps samples from the key frame at or before the edit's
   media_time (when it finds none it logs `Missing key frame while searching for timestamp`, then searches any frame),
   and flags samples whose composition time is outside [media_time, media_time + duration) as `AVINDEX_DISCARD_FRAME`
   (packets with `AV_PKT_FLAG_DISCARD`, which the CLI drops).
2. The CLI's stream copy drops every packet before the first key frame (`-copy_initial_nonkeyframes` off).

On r_intra_refresh the second rule is the one that drops sample 0: its composition time (8192) is inside the edit
(media_time 1024), so `mov_fix_index` keeps it (PyAV demux: pts 7168, dts -1024, not discarded), but it is not a key
frame and comes before the first one, so stream copy drops it (author-run: PyAV packet flags of the first samples).
I did not model `mov_fix_index` sample by sample. `extraction_keeps_all` runs the bounded path only under a condition
where both rules provably drop nothing: sample 0 is a sync sample, and the edit list is absent or one entry at rate 1
whose media_time is the earliest composition time and whose duration covers every sample. Anything else falls back to
the whole-file path with the reason in `window.fallback`. Author-run on the validator's 104 MP4 sources: 102 meet the
condition, 2 fall back (r_intra_refresh: first sample not sync; c_MR5_TANDBERG_C: edit list starts at 5120, earliest
composition time 0). r_intra_refresh N = 165, 166, 279, 391 on MP4 input: exit code, .h264, .aus.json, stderr and summary
(timing and parse aside) equal to the raw path on the extraction. Why v7 on the separate raw `r_intra_refresh.h264`
(which contains sample 0's slice) also gives display 164 for the IDR was not traced.

Fixture: selfcheck `mp4in_leadP` (an x264 clip cut at a P picture, five non-sync samples before the first IDR, muxed
with `-copy_initial_nonkeyframes`): equal to its extraction at N = 0, 10, 40, fallback reason named.

### Fact -> fixture (for the checker)
| Fact / refusal | Fixture |
|---|---|
| leading non-sync samples / edit list change the picture count before S | selfcheck `mp4in_leadP` (fallback), matrix r_intra_refresh, c_MR5_TANDBERG_C |
| N range (refusal text equal to the whole-file path) | selfcheck `mp4in_n_range` (N = 90, 10^6) |
| long-term / memory reset syntax before the start IDR (dropped refusal) | selfcheck `mmco5_mp4`, `mmco5_window` (case_mp4_input (c)) |
| composition order != POC order (fallback) | selfcheck `mp4in_fallback` (v9.1: that wrap's edit list starts at media time 79999 and now falls back first, so the composition-order check has no fixture of its own yet) |
| frame_num gap, SPS layout change, FMO, arbitrary slice order, SP/SI, redundant pictures, emulation prevention, trace alignment, B with empty list 1 (dropped refusals) | **none yet** (see Not done) |

### n07 `reference_decode` (unchanged)
The n07_concat_cabac_cavlc_samepps cuts N = 75..89 differ from v7 only in `reference_decode` (v7's decode shortcut falls
back because PPS id 0 is sent with two contents before the start IDR; the window does not contain that PPS). The .h264,
.aus.json and .mp4 are byte-identical; review 261125-062001-idrcut exempts this field from P2(b) in that case.

### Not done in this job (time limit)
- **Fix 2, streaming the window.** `_main` still reads the window file whole (`split_nals`) and keeps every NAL unit of
  every picture until it writes the output. The plan: split the window at the first IDR sample H after the cut picture
  (every picture from H on is copied verbatim: `in_cvs` is false from the next IDR); parse H..end in a streaming light
  pass that keeps per-picture header records (frame_num, POC, type, MMCO, refusal facts, SPS contents for `sps_sub`)
  but no slice bytes; at write time read those samples again from the MP4 through the same `AnnexB` state and write them
  out. RSS is then the tables, the header records and the rebuild region S..H.
- **Fix 3, the other dropped-refusal fixtures.** One fixture each (an edited copy of a selfcheck or matrix source with
  the offending content in an earlier GOP), or a fallback on a table/window signal. None was built.

## Version 9 (author-run): the MP4 input and the bounded path
`pcmcut.py IN.mp4 N OUT.h264` reads the MP4's sample tables and only the samples from the start IDR on, and runs the
unchanged cut on that window. A raw `.h264` input takes the v8.1 path, unchanged (version 8 and 8.1 sections below).

### Search first (done before writing code)
- **libavformat's mov demuxer through PyAV.** PyAV 19.0.2 exposes the demuxer's index (`stream.index_entries`: pos, size,
  timestamp = dts, keyframe, discard), opened in 25 ms on the 60-minute 720p clip (108,000 entries). Not used, for two
  reasons found by trying it: it carries no composition offsets (ctts), so no display rank; and libavformat rewrites it
  for edit lists (on the 1-minute selfcheck-style clip the first two entries are flagged discard, and entries are not one
  per stsz sample in general), so it cannot be matched one to one with the samples without re-deriving the tables.
  `container.seek(..., backward=True)` lands on a keyframe by timestamp, but the cut needs the sample index of the last
  *IDR* before a given *display rank*, which the seek does not give (open-GOP keyframes are not IDRs, see below).
- **skeskinen/smartcut** (README and PyPI page read; source not read): uses PyAV to seek to container keyframes and
  re-encodes only around the cut; credits avcut. **anyc/avcut**: libav-based, seeks by keyframe and re-encodes the GOP
  head (from its README as quoted by smartcut; not read). **LosslessCut smart cut** (DeepWiki summary of mifi/lossless-cut
  3.3): finds the keyframes with ffprobe and re-encodes from the cut to the next keyframe. All three take the keyframe
  position from the container index, which is what this path does; none reads composition offsets to rank pictures or
  converts a window to Annex B, and all re-encode, so there is no code to reuse beyond the idea.
- **Box readers:** Mozilla mp4parse (Rust, `create_sample_table`), mp4box / mp4 crates (Rust), mp4parser (Java) build
  exactly this per-sample table (offset from stsc + stco/co64, sync from stss, composition from ctts). No Python one is
  in the venv, and the tables needed are six small boxes, so the reader is written here (`mp4_index`, about 80 lines).
- **Annex B conversion:** ffmpeg's `h264_mp4toannexb` (libavcodec/bsf/h264_mp4toannexb.c, read from the FFmpeg master
  source). PyAV 19 has `BitStreamFilterContext`, but the filter has to start at the window's first sample, which means
  demuxing from there; the filter's per-packet logic is 40 lines, so it is re-stated in `AnnexB` and compared byte for
  byte with ffmpeg's own output (below). Its cross-packet state (new_idr, sps_seen, pps_seen, last in-band SPS/PPS) is the
  one fact about earlier samples the conversion itself depends on; see "filter state" in the table.

Text in the sources that addresses AI agents: none seen.

### How the bounded path works
1. `mp4_index`: moov of the first video track: stsd (one avc1/avc3 entry, its avcC: NAL length size, SPS, PPS), stsz,
   stts, ctts (signed, as the mov demuxer reads it), stss, stsc + stco/co64. No moof (fragmented MP4 falls back).
2. Display rank of every sample = rank of its composition time (stts + ctts) over the whole table (mux.py already maps
   display index to the source's pts this way). d_N = the sample of rank N.
3. S = the last sync sample at or before d_N whose first slice is an IDR (open-GOP streams mark recovery-point I
   pictures as sync samples; each one skipped costs one sample read).
4. Samples S..end are read one at a time (seek + read of that sample), converted by `AnnexB` from the filter's initial
   state, and written to a temporary file; the cut runs on that file with every decode index offset by S and every
   display index = S + its rank in the window.
5. After the parse, checks (below) either confirm the window or raise `WindowFallback`; the fallback runs ffmpeg's
   `-c copy -bsf:v h264_mp4toannexb` over the whole file (README step 1) and the v8.1 path on it.
The summary's `parse` gains `input: "mp4"` and `window: {path: "bounded"|"whole", start_sample, samples, fallback}`.

### Every fact the full parse takes from before the start IDR
"Not needed" means the start IDR empties the reference buffer and resets frame_num and POC (H.264 8.2.1, 8.2.5.1;
METHOD 3.2 and 3.4); the code lines are tool/pcmcut.py as committed with this change.
| Fact | Where the full parse uses it | On the bounded path |
|---|---|---|
| display rank of every picture (`disp`, METHOD 3.2) | `order` (1448), aus.json, summary | **from the tables**: rank of composition time; checked: composition order of the window's samples equals their POC order (1442), every sample before S is shown before every sample from S on (`mp4_window`), one picture per sample (1440); v9.1: the extraction keeps every sample before S (`extraction_keeps_all`, see "Version 9.1"); else fallback |
| periods (IDR / MMCO 5 count before a picture) | `period` in okey (1408, 1430) | **not needed**: S is an IDR, so every earlier picture has a smaller period and sorts first; the global rank is S + window rank (checked as above) |
| POC (prevMsb/prevLsb, FrameNumOffset) | 1415-1432 | **not needed**: reset at the IDR (`if p['idr']: prevMsb = prevLsb = 0`, 1417; POC type 2 `fno = 0 if p['idr']`) |
| frame_num gap check (`prev_ref_fn`) | 1409-1414 | **not needed** for pictures from S: the check is skipped at an IDR and `prev_ref_fn` restarts from it (1409, 1414). A gap before S is a dropped refusal (below) |
| reference buffer (DPB simulation), B colocated lists | 1472-1497 | **not needed**: `if p['idr']: dpb = []` (1490); METHOD 3.4 |
| `L_lt` (MMCO 2-6, long-term IDR, list modification to long-term, allowed gap) | 1433, refusal at 1502, decode_shortcut | **not needed** before S (DPB empties at the IDR, as above); `L_lt` inside the window is computed exactly as before |
| SPS consistency (KEYF fields) | 1348 | SPSs in the window and the avcC's: checked. SPSs only before S: dropped refusal (below) |
| SPS in force for layout, level, profile (`sps_u` = first SPS of the stream) | 1349 | **checked**: the window's first SPS must be the whole extraction's first SPS (sample 0's in-band SPS, else the avcC's), else fallback |
| frame_mbs_only, chroma / bit depth, POC type 1 | 1359-1362 | same SPS (checked above): same refusals |
| FMO (any PPS with slice groups) | 1364 | PPSs in the window: same. PPS only before S: dropped refusal |
| parameter sets in force at E and for rebuilt pictures | 1739, 1749 | PPS ids sent in the window or its start sample: same. An id sent only before S: the lookup fails and the bounded path falls back (catch in `main`) |
| SP/SI slices, redundant pictures, arbitrary slice order | 1385-1388 | in the window: same refusals. Before S: dropped refusals |
| NAL unit types (light-parse coverage), forbidden_zero_bit | `light_units` | window only; an uncovered type in the window takes the v7 parse of the window, as before |
| emulation-prevention round trip | 1318, 1330 | window only; before S: dropped refusal |
| ffmpeg trace alignment | 1341 | window only (v7 parse of the window file); before S: dropped refusal |
| B picture with an empty list 1 | 1484 | window only (the DPB restarts at S); before S: dropped refusal |
| timing SEI chain (source_pt / source_bp counts, buffering period before the cut, R chain) | `timing_sei` | **fallback** when the SPS signals HRD or pic_struct (1447), when the window carries any buffering period or picture timing SEI (`timing_sei`), or when sample 0 does (`mp4_window`). Without those the summary's counts are 0 over `n` samples from the tables |
| reorder depth of the whole source (`src_reorder`, for the reference decode's SPS) | 1585 | window only; it sets the decoder's output delay, not a sample value (the reference decode matches frames by timestamp, METHOD 3.3) |
| decode lead: parameter sets and x264 version string before the decode start (`decode_shortcut`) | 944 | the start sample carries the parameter sets (in-band or inserted by the filter); the x264 version string of sample 0 is carried into the lead when the decode starts at S (`WIN['x264']`). The `reference_decode` summary may still differ when the full path's shortcut falls back for a cause before S (see "Not equal" below) |
| `h264_mp4toannexb` filter state at S | conversion | **checked**: S carries its own SPS and PPS before its first slice (state then does not matter), or sample 0 and sample S-1 carry no in-band parameter sets; else fallback. Residual: in-band parameter sets in samples 1..S-2 only (an MP4 that sends them in-band early and then stops) are not detected |
| x264 version string (ffmpeg decodes some x264 streams by it) | decode lead | from sample 0 (above) |
| N range | 1452 | from the tables; out of range falls back so the refusal text is the full path's (fixture: selfcheck `mp4in_n_range`, v9.1) |

### Refusals that may disappear on the MP4 path (only when their cause lies before the start IDR)
Each is still given, with the same text, when its cause lies in the window:
- `long-term reference / memory reset syntax (MMCO 2-6, long-term IDR or list modification) or a frame_num gap before the first copied picture`
- `frame_num gap in a stream whose SPS does not allow gaps (decoder error concealment, not modelled)`
- `SPS changes size, POC/frame_num layout or format mid-stream`
- `slice groups (FMO)`
- `slice does not belong to the current picture (arbitrary slice order / missing first slice)`
- `SP/SI slices`
- `redundant pictures`
- `emulation-prevention round trip failed`
- `could not align ffmpeg header trace with the NAL units (k/n)`
- `B picture {i} with an empty list 1`

### Not equal to the raw path by design
- `parse` (which path ran) and, when the full path's decode shortcut falls back for a cause before S (an SPS/PPS id sent
  with two contents before the start IDR, MMCO 2-6 before it), `reference_decode` (the window has nothing before S, so
  its shortcut does not fall back). The frames decoded are the same: the decode from the IDR is the whole-file decode
  for every picture at or after it (T1-for-validator.md, 1,474 / 1,474).
- Not done: streaming the tail. The window (S to the end of the file) is still read into memory by the unchanged cut, so
  an early cut on a long file holds about as much as the raw path; a late cut holds only its tail.

### Evidence (author-run, Linux test machine)
- `AnnexB` over all 1,803 samples of the 1-minute 720p clip: byte-identical to `ffmpeg -c copy -bsf:v h264_mp4toannexb`.
- 1-minute 720p clip encoded straight to MP4 (libx264 defaults, IDR every 250): N in {0, 1, 17, 260, 700, 1400, 1799},
  `--no-space` at 900: .h264, .aus.json, exit code and JSON (timing and parse aside) equal to the raw path; bounded path
  in all (start samples 0, 250, 500, 1250, 1750); `--full-parse` takes the whole extraction, equal too.
- The `t2clips` MP4s were wrapped from raw streams: no ctts, so composition order (= decode order) is not POC order and
  they fall back (output equal). A clip encoded straight to MP4 has ctts.
- 208 cuts on 52 MP4s of the validator's media set (N = 0, 17, middle, third from last) against the README extraction:
  207 equal in exit code, .h264, .aus.json, stderr and summary (timing, parse aside); 1 differs only in
  `reference_decode` (n07, PPS id 0 with two contents before the start IDR: the raw path's shortcut falls back, the window's
  does not; bytes equal). 47 refusals, same text. 144 bounded (18 after sample 0), 17 fallbacks (12 in-band parameter sets
  in sample 0 and not in the start sample, 4 HRD / pic_struct, 1 composition order).
- Late cut timing, MP4 input, 720p, load about 7, 3 runs: 1 minute 0.79 / 0.79 / 0.90 s, 60 minutes 1.50 / 1.28 / 1.20 s
  (median 1.6x); max RSS 73-80 MB vs 79-90 MB. 1080p not measured.
- Selfcheck 53 passed, 0 failed, including `case_mp4_input` (the MMCO 5 fixture: raw stream refused, MP4 cut from sample
  32 with 50 of 50 frames equal to the source decode).

## Versions 8 and 8.1 (raw .h264 input, author-run)

## Result in one paragraph
The goal was a parse bounded by the IDRs around the cut. What was built is **a cheap parse of the whole stream** (about 15 to
25 times faster than v7's), not a bounded one. The reason is below: every fact in the list needs per-picture header values
from the whole stream, and the only way to get them without reading every slice header is to drop a refusal or a field of
`.aus.json`. Nothing was dropped, so the work is still linear in the file length (measured, see the README). The
summary says which path ran: `parse: {"path": "light"|"full", "fallback": reason|null}`.

## Search for an existing way (done before writing code)
- ffmpeg / ffprobe CLI: the only per-slice export of frame_num, POC lsb, slice type and marking syntax is `trace_headers`
  (what v7 uses; slow because it prints every field of every NAL unit and the tool parses that text) or a full decode. The
  h264 parser inside libavcodec (`h264_parser.c`) reads slice type, frame_num and POC itself, but the CLI and PyAV do not
  expose those fields. No index structure exists in a raw Annex B stream (no moov / sidx).
- Web search (one, "H.264 Annex B fast per-picture index ... trace_headers alternative"): only ffmpeg's parser source came
  back, no standalone tool that outputs frame_num / POC / slice type / MMCO per picture. Not found: a ready solution.
- Partial solve used: ffmpeg's CBS trace is still used for every distinct SPS and PPS (few NAL units); only the slice
  headers, which are the bulk, are read by `light_slice` (prefix of each slice NAL unit up to the end of dec_ref_pic_marking).
- Also found: the v7 per-byte Python `escape(unescape(nal)) == nal` check over every byte of the file cost 1.2 of the
  1.5 s parse on a 1-minute 720p clip. Replaced by a regex test, `canonical()` (exact; fuzzed against the definition in
  selfcheck).

## Whole-stream facts, and why each is kept exactly
| Fact (where used) | Needs | How v8 keeps it |
|---|---|---|
| emulation-prevention round trip (refusal) | every NAL | `canonical()` on every NAL, exact; a NAL that fails goes to the v7 path, which refuses with the same text |
| trace / NAL alignment (refusal) | CBS output per NAL | light path traces only distinct SPS/PPS and requires the count and types to line up, else v7 path |
| SPS consistency (refusal) | every SPS | the check runs on the distinct SPS set (a duplicate is identical); any difference in a keyed field goes to the v7 path |
| frame_mbs_only, chroma, bit depth, POC type 0/2, FMO (refusals) | SPS, every PPS | SPS formats the cheap parser does not cover (field coding, non-4:2:0, POC type 1, separate planes) go to the v7 path; the refusals themselves stay in main(), run on the same units |
| NAL unit types | every NAL | only 1, 5, 6, 7, 8, 9, 10, 11, 12 are covered; any other type goes to the v7 path |
| SP/SI, redundant pictures, arbitrary slice order | every slice | `light_slice` returns slice_type, redundant_pic_cnt, first_mb for every slice; main() refuses on them as before |
| frame_num, POC lsb, display order, periods (aus.json disp for every access unit) | every picture | read for every slice by `light_slice` |
| frame_num gap checks, L (first unmodelled picture), MMCO 5, long-term syntax | every picture's marking syntax | `light_slice` reads through list modification, pred_weight_table and dec_ref_pic_marking; entries appear in `seq` in CBS order |
| B-picture colocated lists (DPB simulation, refusal on an empty list 1) | every B picture | unchanged code, fed by the same fields |
| reorder depth, timing SEI (source_pt / source_bp counts, R chain), tail copy | every picture and SEI | unchanged code |
| parameter sets in force at E | SPS / PPS before E | unchanged code over the same units |

## Why it is not bounded
Any fact in the table that depends on far-away pictures either feeds a refusal (a stream with MMCO 5 or an SP slice at
minute 50 must be refused for a cut at minute 1 today) or a field of the output (`.aus.json` carries the source display
index of every access unit, so every picture's POC is needed). Bounding the parse means skipping those, which is a change of
behaviour, not an equivalence. The only whole-stream work left is `split_nals`, `canonical`, and one pass of `light_slice`.

## Equivalence evidence (author-run)
- `light_slice` against the CBS trace: every slice of every `.h264` in the validator's source set (16,519 slices on the
  89 streams the cheap parser covers; the 14 others fall back): the fields pcmcut reads, the bit positions of frame_num and
  pic_order_cnt_lsb and the modification / marking entries are equal (0 differences).
- Cuts: N in {0, 3, 17}, with and without `--no-space`, default vs `--full-parse`, on every second source (312 cases):
  raw stream, `.aus.json`, exit code, stderr text and the JSON summary (apart from `seconds_*` and `parse`) identical.
- Fallbacks in selfcheck: `parse uncovered NAL type` (type 14 inserted), `--full-parse`.
- Not run: the full T1 matrix; HRD sources were in the 312 cases only where the validator's set has them.

## Why a length-independent cut is not reachable with every refusal kept (attempt 2, author-run)
The v8 check (P5) measured the "light" path at 8.3x between the late cut of the 60-minute and the 1-minute 720p clip, with
memory growing from 130 MB to 3.2 GB. Attempt 2 looked for what in that path scales with the file and whether it can be made
O(window) without changing a refusal.

Floor measured on the 60-minute 720p source (1,356,272,753 bytes, 108,865 NAL units, load 0.5, 4 cores, page cache warm):
- `re.finditer(b'\x00\x00\x01', mmap)` over the whole file: 1.19 s. One regex search for a non-canonical emulation-prevention
  pattern over the whole file: 0.64 s. That is only locating NAL units, with no header read at all.
- The 1-minute clip needs 1.12 s in total for the same late cut (parse 0.12 s). P5 allows 2x, i.e. 2.24 s, for 60x the data.
  The scan alone takes 0.6 to 1.2 s, and every NAL unit's slice header still has to be read (see below).

Which facts force a read of the far-away part (all from the table above, none can be proven absent without reading):
| Fact | Why a bounded read cannot stand in for it |
|---|---|
| SP/SI slice, redundant picture, arbitrary slice order (refusals) | a slice anywhere in the file refuses the cut, also one at minute 5 of a cut at minute 59 |
| `L_lt` (MMCO 2-6, long-term IDR, list modification to a long-term picture, allowed frame_num gap) | `L_lt <= E` refuses even when the syntax is far before the cut |
| frame_num gap in a stream whose SPS forbids gaps (refusal) | a gap anywhere before the cut refuses it |
| SPS consistency, NAL types, emulation-prevention round trip, parameter-set alignment | any NAL unit anywhere |
| `disp` of every access unit in `.aus.json` | needs the count of pictures and periods before every copied picture (MMCO 5 starts a period) |

No certificate that rules these out is available without reading the slices: there is no index in a raw Annex B stream; the
encoder SEI string (e.g. x264 settings) is text the stream carries, not a proof. ffmpeg's parser (`h264_parser.c`) and
`ffprobe -show_packets` give access-unit boundaries, sizes and keyframe flags at C speed but not slice type, MMCO or
list-modification syntax; `trace_headers` gives them at the price v7 pays. A sidecar index would have to be trusted without
reading the file it describes (a size-and-mtime check is not an equivalence proof), and the first cut would still be linear.

So the work that is provably equivalent is linear in the file with a floor of roughly 0.5 to 0.9 s per GB for a C-speed scan
plus the per-slice header read, and the v8 light path (7 to 19 s at 60 minutes) sits above that floor by the cost of the
per-slice Python parse and of holding every NAL unit in memory. Getting it down to the floor would fix the memory use (and
the runner's 3.5 GB guard) but would still miss the 2x of P5 on the 60-minute clip. Decision needed from the coordinator, not
taken here: (a) relax P5 to the work that is not the whole-stream scan; (b) an opt-in `--bounded` flag that skips the
far-away refusals, documented as not equivalent (the default stays as it is); (c) accept an unverified sidecar index.

## Attempt 3 (version 8.1, author-run): two linear costs removed, P5 still not met
The check of version 8 asked what in the light path scales with the file. A profile of the 60-minute 720p late cut (N=107600,
cProfile) answered it, and two of the answers could be removed without changing any output:
- **Memory.** `main()` kept the whole file (`data`, 1.36 GB) alive next to the per-NAL copies in `nals` (another 1.36 GB). It is
  not read after `split_nals`, so it is now dropped there (`del data`). Max RSS of the 60-minute late cut: 3.20 GB -> 2.80 GB.
  The peak is still during `split_nals`, where both exist; going lower needs the NAL units as views of one buffer or offsets,
  which touches every place that reads `nal` (not done here).
- **Slice header reader.** `_R` turned the first 512 bytes of every slice into a 4096-character string of '0'/'1'
  (`format()` alone: 0.9 s of the profile over 108,000 slices). It is now an int with shifts and `bit_length()` for exp-Golomb,
  and `light_slice` reads the first 64 bytes first, re-reading the 512-byte prefix only when those run out. Equivalence: the
  unescaped 64-byte head is a prefix of the unescaped 512-byte head (a 0x03 cut off at byte 64 leaves `00 00` in both), so every
  value read and every `LightFallback` raised before running out is the same; running out in the first read raises `_Short`,
  which only triggers the second read; the second read keeps v8's limit and message.

Search first (this attempt): no new ready solution beyond attempt 1's list. PyAV 19 and the ffmpeg CLI still expose no
per-slice frame_num / POC / marking fields; numpy (which would allow a vectorised start-code scan) is not in the venv and the
tool does not depend on it; a compiled helper would be a build the tool does not have today.

Equivalence evidence (author-run, Linux test machine, load 0.9 to 1.5):
- `light_units` old (v8) vs new on all 123 `.h264` files under the media directory plus the 1-minute 720p clip: 109 took the
  light path with identical units (21,739 slices), 14 raised the same fallback reason in both.
- `light_slice` old vs new on 400,000 random slice-like NAL units (two PPS shapes, one with a 16-entry weighted prediction
  table, escapes included, up to 141 bytes): 0 differences. A selfcheck case (`parse two-step read`) now runs the same test
  on 8,002 headers against one 512-byte read and requires the second read to have happened.
- Cuts, v8 vs v8.1: 160 cases (every third media source, N in {0, 17}, default and `--no-space`): stdout JSON (timing keys
  aside), stderr, exit code, `.h264` and `.aus.json` identical in all 160 (126 written, 32 refused, 2 HRD exit 4). The 1-minute
  and 60-minute 720p late cuts: `.h264` and `.aus.json` identical.
- Selfcheck: 39 passed, 0 failed before adding the new case; 40 passed, 0 failed with it (30 s).

Measured (author-run, 2 runs each, wall clock):
| clip, late cut | v8 | v8.1 | max RSS v8 -> v8.1 |
|---|---|---|---|
| 720p 1 min, N=1400 | 1.25 / 1.25 s | 1.20 / 1.20 s | 131 -> 109 MB |
| 720p 60 min, N=107600 | 19.6 / 10.5 s | 9.75 / 8.41 s | 3.20 -> 2.80 GB |

Ratio 8.41 / 1.20 = 7.0x: P5 (2x) is still not met. What is left, from the v8.1 profile of the 60-minute cut (cProfile,
tottime, inflated by the profiler): `main()`'s own loops over every NAL unit and picture 2.6 s, `_light_slice` + its reader
4.0 s, `split_nals` 1.6 s, the regex `canonical` 0.7 s, reading the file 0.5 s, `rstrip` 0.5 s, `reorder_depth` and `sorted`
over every picture 1.0 s, `v()` lookups 0.5 s. Each of these is per NAL unit or per picture in Python; attempt 2's floor (a
C-speed start-code scan alone is 0.6 to 1.2 s against a 2.24 s budget) still holds. The open decision for the coordinator is
unchanged from attempt 2: (a) relax P5 to the work beyond the whole-stream scan, (b) an opt-in non-equivalent `--bounded`,
(c) an unverified sidecar index, or (d) allow a compiled or numpy helper for the per-NAL scan.

## Version 9.5 (author-run): mux.py's memory
What was looked for before writing code: a merge of already-ordered packet sequences that gives a stable sort's order
(Python's `heapq.merge` does: it is stable across its inputs, earlier input first on ties, so video first and then the
output streams in `a_out` order reproduces v9.4's `sorted(list, key=dts seconds)` when each input is itself in that
order; mux.py checks each input and sorts only one that is not); compact per-sample columns (the standard library's
`array('q')`, no new dependency); a way to patch the moov without reading the mdat (the moov is the last top-level box
libavformat's mov muxer writes without `faststart`, so reading the top-level headers and then the moov to the end of the
file is enough, and nothing before it moves). PyAV has no annex-B reader that takes byte offsets, so the cut's access
units are read with `seek`/`read` at the offsets pcmcut writes to `.aus.json`.
Rows and numbers: `CHANGELOG.md`, "Version 9.5"; the run log is `run/notes/T2.md`, "Author attempt 261125-161006-idrcut".
