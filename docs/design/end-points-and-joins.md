# T3 design: end points and joins (H.264, MP4 out)

Status: design, attempt 3 (job 261125-224506-idrcut; attempt 1 was 261125-221006, failed check 261125-221506 on
D3/D4; attempt 2 was 261125-222505, failed check 261125-223006 on D3/D4; changes listed in sections 11, 12). Every number here is author-run on the Linux test machine unless a source is named. Builds on `docs/METHOD.md` (cited as M3.4, M5, ...) and `docs/design/bounded-parse.md` (BP).
Labels for player and decoder claims: **[sourced: ...]** names a source opened and read in this job; **[author-run]**
is a run of the pinned ffmpeg on the Linux test machine in this job; **[untested]** is neither (a pointer found only in a web-search
summary, not opened, is written `[untested; pointer: ...]`).

## 0. Use cases and what each needs
| Use case | Needs | Served by |
|---|---|---|
| LosslessCut issue 3057 (keep several segments as one file; description from `run/notes/T3.md`, the issue page itself was not opened in this job) | several ranges joined into one MP4 | join (section 4) |
| yt-dlp chapter splitting | one file per chapter: start and end | end point (section 2), one cut per chapter |
| yt-dlp SponsorBlock removal | drop ranges, keep the rest as one file | join of the complement ranges |
| PySceneDetect `split-video` | one file per scene: start and end | end point, one cut per scene |

## 1. Existing solutions (searched first)
Searched: web search for smart-cut and join tools, LosslessCut's README and issue list, FFmpeg trac and mailing list on
multi-entry edit lists, Mozilla and Android MP4 parsers; BP's earlier search (smartcut, avcut, LosslessCut).
- **Re-encode around the cut, then concatenate**: LosslessCut's experimental smart cut, smartcut (skeskinen/smartcut,
  "minimal recoding around the cutpoints", per its README), TMPGEnc Smart Renderer, VideoReDo. All re-encode the head
  of each range; none is bit-exact, so none meets J2. [untested; pointer: web-search summaries of those READMEs]
- **Keyframe-only copy + concat**: LosslessCut's default, Shutter Encoder "cut without re-encoding", ffmpeg's concat
  demuxer with `inpoint`/`outpoint`, yt-dlp `ModifyChapters` (its `--force-keyframes-at-cuts` re-encodes to make the
  cut exact) and PySceneDetect (`split-video` re-encodes by default; stream copy is keyframe-accurate only). The yt-dlp
  and PySceneDetect behaviour is recalled from their documentation, not re-opened in this job. [untested]
- **Edit-list-only "virtual" cuts**: MP4Box and QuickTime-style editors are said to keep every sample and show ranges
  with a multi-entry edit list [untested; recalled, no documentation opened in this job]. That approach hides frames but cannot start a range at a non-sync frame without keeping the whole GOP
  before it, and how players honour it is the open question of section 5.
- **Partial solve reused**: the existing single cut (M3, BP) builds each range's head; the hand-built `patch_moov`
  (mux.py) already rewrites edit lists in a moov that sits after mdat. No tool found joins bit-exact ranges that start at
  arbitrary frames; the custom part is the per-range assembly and the multi-entry edit list.

## 2. End point
**Meaning.** A range is `[A, B]` in display indices (M3.2), both inclusive: B is the last frame shown. `B = A` keeps
one frame. `B` defaults to the last display index; then nothing below is filtered and the output is today's,
byte-identical (see the next paragraph).

**Which pictures are written.** The cut at A is computed exactly as today (M3.4, M3.5 with N = A): d_N, E, T, S,
*first*, placeholders, step 5, numbering, and every M2 refusal, evaluated as for a cut with no end point. The end point
then only **filters** that emitted sequence. Let `d_max` = the largest decode position over the pictures with display
index in `[A, B]`. The filter and the truncation apply **only when an end point below the last display index is given**
(`--end` / `--ranges`). With B = the last display index nothing is filtered: M3.4 step 5's copied-and-hidden reference
pictures shown before A, every suffix and M3.9's tail are written as today, so the output is byte-identical. With an end
point, written: the emitted pictures up to decode position d_max, except non-reference pictures shown after
B. Nothing else changes: a rebuilt picture stays rebuilt, a copied one stays copied, a placeholder stays a placeholder.
- **Kept frames are exact.** Every picture with display index in [A, B] is decoded at or before d_max by definition,
  and every picture it references is decoded before it, so the written prefix decodes every kept frame as today's cut
  does (M3.3: nothing decoded later changes a picture already decoded).
- **Pictures after B that earlier pictures reference** (a reference picture P shown after B, decoded at or before
  d_max, e.g. the P a B picture shown at B predicts from). Which treatment P gets is M3.4's, unchanged:
  - P decoded **before E**: its display index is at least N = A, so P is in S (M3.4 step 3) and is **rebuilt** as a
    raw picture, then hidden (its presentation time lies past the end of the edit, section 5).
  - P decoded **at or after E**: **copied** unchanged and hidden, unless M3.4 step 5's direct-prediction rule rebuilds it
    (a B reference whose RefPicList1[0] is rebuilt).
  - Reference pictures shown before A keep their M3.4 treatment (raw if in T, placeholder, or copied and hidden).
- **Non-reference pictures shown after B** are left out wherever they are decoded (in S before E, or copied after it):
  nothing reads them, and leaving out a non-reference picture changes no frame_num (frame_num advances only after
  reference pictures; H.264 7.4.3 [untested; recalled from the standard, not opened in this job]). One is never
  *first*: M2 already refuses a non-reference *first*. M3.5's min_rel, K and the extra-IDR decision are computed over
  the emitted pictures **before** the filter, as for the uncut cut, so every written picture keeps its uncut numbering.
- **When d_max is before E** (a short range, e.g. B = A with E several pictures later): the stream stops inside the
  rebuilt run. Written: the extra IDR (if any) and the run from *first* up to d_max, i.e. raw pictures and placeholders
  only; every kept frame is a raw picture and needs no reference. M3.5 numbering and marking apply unchanged to this
  prefix (each MMCO 1 names a picture already written). "At E the buffer holds exactly T" is true of the uncut run and
  simply not reached. The M2 rows `first synthesized picture is not a reference picture`, `POC range too large for the
  extra IDR` and `a synthesized reference would stay in the buffer` are still evaluated as for the uncut run: the last
  can refuse a cut whose written prefix would be correct, a conservative choice (no M2 refusal is dropped for d_max < E;
  how many cuts this refuses is not measured).
- **The one refusal relaxed.** The M2 row "L after E, a rebuilt picture still in the simulated buffer just before L, and a
  B picture from L up to the next IDR" refuses because those B pictures would decode wrong. When L is after d_max none of
  them is written, so that row is not applied. Every other row, including `L at or before E`, applies unchanged.
- With an end point, nothing after d_max is written (M3.9's tail included). The stream ends without an end-of-sequence NAL unit
  (unless d_max's copied access unit carries one in its suffix, kept as M3.9 says), as a truncated source would, and
  the decoder outputs its remaining pictures at end of input: ffmpeg does (a 30-frame stream copy of the section 5 clip
  to `.h264` decodes to 30 frames) [author-run]; other decoders [untested].
- Timing SEI: copied access units keep the M3.10 patch; truncation removes access units at the end only, so earlier
  removal times are unchanged. The HRD model runs on the written stream.
- SPS reorder depth (M3.8) is computed over the written pictures (after the filter), so it can only fall.

**Container.** Video presentation runs from t_A to t_B + dur(B), where dur(B) is the duration of the source sample
shown at B, its own sample duration as M4 gives it ("that sample's duration"), used for every edit length here. The hidden tail pictures (shown after B) keep their
source presentation times; the video edit's duration ends at t_B + dur(B). Audio and subtitles: section 6.

## 3. Bounded reading (after T2, v9.5)
Today: `pcmcut.py IN.mp4 N` reads the sample tables and the samples from S (the IDR sync sample at or before N) to the
end of the file (`mp4_window`); `mux.py` reads timing from the tables and packets only from just before the cut
(`read_path`).
- **End point.** In an MP4, sample order is decode order, so d_max is a sample index computed from the tables alone
  (composition times give the display rank, BP "Read paths"). Proposed: a `last_sample=` argument to `mp4_window`
  (today `mp4_window(path, N, out_path)`, pcmcut.py 1305); `mp4_window(path, A, out, last_sample=d_max)` copies samples
  S..d_max and stops. The window checks keep their meaning over the shorter window: "a sample before the start IDR is
  shown after one from it on" (pcmcut.py 1333) is joined by its mirror at the other end, "**no sample after d_max has a
  display index in [A, B]**" (each is shown before A or after B; with decode order I0 P4 B2 B1 B3 and A = B = 2, B1 is
  decoded after d_max and shown before A, which is allowed). It holds by the choice of d_max and is asserted as a check
  of the table-derived ranks. The window count check (1577) compares with d_max - S + 1. Because S is computed as for the
  uncut cut (section 2), the reference decode keeps today's range and its refusals (M3.3: input ends "34 access units
  after" the last picture to rebuild), so the window read ends at the later of d_max and that point; only the write
  stops at d_max. That end is a bounded sample index from the tables (today the window runs to the end of the file), not a whole-file read.
- **Each range of a join** is cut by its own call: its own S_i (the IDR sync sample at or before A_i), its own d_max_i,
  its own `parse.window` record. Ranges in the same GOP read overlapping samples twice; that costs time, not a whole
  read.
- **mux.py per range**: video timing from the tables (already whole-table, no sample read); video packets only at
  display 0, A_i and the cut's `aus` (BP); audio packets k0_i (pre-roll, M5) to k1_i (the packet holding the last
  sample before t_{B_i} + dur(B_i)), read after a seek per range. The stop at k1_i is new: today BP reads k0 to the end
  of the track; mov_text cues on screen in [t_{A_i}, t_{B_i}+dur) after a seek.
  `read_path` gains one entry per range and stream (`audio 1 range 2: bounded (packets k0 to k1)`).
- **Fallbacks.** Every BP fallback stays per range and is reported per range in `parse.window` / `read_path`. The
  causes are facts about the file before S_i or about the whole track (first sample not sync, an edit list other than
  one rate-1 edit, composition order != POC order, in-band parameter sets before S_i, profile 66/88, HRD or pic_struct
  timing SEI, fragmented MP4; for audio and subtitles, any failure of BP's `bounded_packets` conditions 1 to 4, e.g. a
  track with an edit list other than one rate-1 edit). When any range falls back,
  `pcmcut.py` makes **one** whole-file extraction (`h264_mp4toannexb`, README step 1) and every falling-back range is
  cut from it; mux.py's whole-file read of a stream is likewise done once and shared. So a join reads the whole file at
  most once per tool, and only for a reason BP already lists. No join step needs a whole-file pass of its own: every
  join-level fact (presentation layout, edit entries, unified SPS) is computed from the tables and the per-range
  windows.

## 4. Join: assembling several ranges
Input: ranges `[A_1,B_1], ..., [A_k,B_k]` with `A_1 <= B_1 < A_2 <= B_2 < ...` (ascending, disjoint; adjacent
ranges, `A_{i+1} = B_i + 1`, are merged into one first).

**Each range is its own coded video sequence.** Range i is the single cut at A_i with end point B_i (section 2): its
own rebuilt pictures (M3.4: raw pictures for the target buffer T_i, placeholders, the extra IDR), hidden by its own edit
entry. The output stream is the concatenation, in range order, of the k per-range streams. Every range starts with an
IDR, which empties the decoded picture buffer and resets POC and frame_num (M3.3, M3.4), so nothing in range i+1
refers to range i, and M3.5's numbering is applied per range unchanged.
- **Every range follows M3.5 as a lone cut at A_i would**, with the same options: the extra IDR by default,
  `--no-small-idr` leaves it out when not needed, and the default extra IDR is left out (not refused) when it is not
  needed and 2 - min_rel >= MaxPicOrderCntLsb / 2. So M2's `POC range too large for the extra IDR` fires for range i
  exactly when the lone cut at A_i would refuse; a join adds no case of it. (Attempt 1 made the extra IDR mandatory for
  ranges 2..k, which could refuse a range that cuts fine alone; dropped.) Section 3.11's N = 0 copy can only apply to
  range 1, since A_i >= 1 for i >= 2.
- **idr_pic_id.** Two consecutive IDR access units must have different idr_pic_id (H.264 7.4.3 [untested; recalled
  from the standard, not opened in this job]). The first access unit of range i >= 2 is always the tool's own IDR (the
  extra IDR, or *first* written as an IDR per M3.6, since frame A_i is in S and is rebuilt), so its idr_pic_id is
  chosen: 0 as in M3.6, or 1 when the last written access unit of range i - 1 is an IDR with idr_pic_id 0 (a range
  ending on a copied IDR). No copied slice is patched (M3.7 keeps idr_pic_id unchanged).
- **no_output_of_prior_pics_flag = 0** at that IDR (as M3.6 already writes): the decoder outputs range i's remaining
  pictures before range i+1's [untested; recalled from H.264 Annex C, not opened in this job]. What an MP4 player shows, and in what order, follows the container's
  composition times and edit list rather than POC [untested as a general player claim; in ffmpeg the run of section 5
  shows the edit-listed frames in composition order, author-run], so the layout of section 5 decides what is shown.

**Parameter sets: one set, no switch.** All ranges come from one source, whose SPSs already agree on every field M2's
SPS refusal lists. What differs between per-range cuts is only what the tool writes into the VUI (M3.8: reorder depth,
max_dec_frame_buffering) and `--level=auto`. The join writes **one** SPS for every range: reorder depth = the maximum
of the per-range depths, max_dec_frame_buffering = the maximum, level = the maximum (`--level=auto`) or the given one.
Every SPS copy in the output (access unit 0 of each range, copied prefixes) gets that same rewrite, so an id never
carries two contents across the join. PPS: the tool writes none (M3.8). Each range's access unit 0 carries the
version of every PPS id in force before E_i (M3.8). If a PPS id has the same content in every range, one avcC covers
the file. If the source re-sends a PPS id with new content between ranges, the join keeps it in-band exactly as a
single cut already does when the source re-sends it after E (M3.6, M4), and the avcC is built from range 1: such a
file already depends on in-band parameter sets in the source. No second sample description is written (players'
handling of `stsd` with several entries: [untested]).

**Decode times.** Per range as M4 (source timing, decode lead before the range's first shown frame, the two spacing
passes). Range i+1's decode times are shifted so its first decode time is after range i's last decode time by at least
need(n) of M4 (A.3.1 a/c apply across the join as anywhere: access unit 0 of range i+1 is not access unit 0 of the
stream). Sync samples: each range's first access unit and every copied IDR (M4).

**HRD across a join.** Each range would carry its own buffering period (M3.10) and the CPB model (M3.10) is run per
cut; arrival across a junction is not modelled. Decision: a join whose SPS signals NAL or VCL HRD is **refused**
(section 8). An end point alone keeps HRD (the written stream is a prefix-truncated single cut, modelled as today).

## 5. Hiding with several ranges: one multi-entry edit list
**Mechanism.** The video track's media timeline holds the ranges one after another; range i occupies its own media
interval, offset by O_i so that both its composition times and its decode times lie after range i-1's (no two samples
share a composition time; decode times increase). The video `elst` has **one entry per range**: media_time =
O_i + t_{A_i} (media timescale), segment_duration = t_{B_i} + dur(B_i) - t_{A_i} converted to the movie timescale,
rate 1. Range i's hidden head (rebuilt pictures, extra IDR, copied references shown before A_i) and hidden tail
(section 2) fall outside its entry. Presentation of range i starts at the sum of the earlier segment durations.
**Movie timescale = the video track's timescale** so video entries are exact; mux.py refuses (as it refuses an inexact
empty edit today, M2 last paragraph) when a video duration is not a whole number of movie ticks.

**Why not a decode-time arrangement with one edit.** A single edit shows one contiguous media interval; the hidden head
of range 2 lies between range 1's and range 2's shown frames, so one edit cannot hide it. Giving hidden pictures zero
duration or a composition time equal to a shown one leaves two samples at one time, and what a player shows then is
not something this design can rely on [untested; ISO/IEC 14496-12 not opened in this job]; rejected. Outside MP4 and
MOV there is no edit list (M7, Matroska), so such output shows every hidden picture of every range.

**Writing it.** libavformat's mov muxer writes at most an empty edit plus one edit per track [sourced: FFmpeg
`libavformat/movenc.c` at tag n9.0.2 (the pinned build's version), `mov_write_edts_tag`, line 4173
`entry_count = 1 + (delay > 0);`, fetched and read in this job]. mux.py writes the samples
with the per-range offsets O_i and then rewrites each track's `edts` with `patch_moov` (already used for the last-packet
guard and `--match-implicit-priming`; the moov is after mdat, so no chunk offset moves).

**Which players honour a multi-entry edit list.**
| Player / decoder | Multi-entry edit list | Label |
|---|---|---|
| ffmpeg mov demuxer (pinned build on the Linux test machine, `$W/bin/ffmpeg`) | Honoured for video: a 3-second 320x240 x264 clip (GOP 25, 2 B frames) with a 3-entry video edit for frames 0-9, 33-42, 60-64 decodes to exactly those 25 frames (framemd5 equal to the source decode's, in order), with the two mid-GOP starts decoded from the IDR before them and discarded. Two quirks: the output pts skip one frame slot at the first join (0..9 then 11..25), and the 3-entry AAC edit decodes to 48,128 samples where the entries sum to 48,000. Script `scratch/elst3.py` in the work area (outside git); clip, run and numbers re-run in this job (`scratch/261125-224506-idrcut/`), same 25 frames, pts and 96,256 bytes s16 mono. | [author-run] |
| ffmpeg, history | Multi-edit support was added in 2016 (trac #1133 closed fixed); "strange / multiple editlists" still need `-ignore_editlist 1` in some files (trac #9304, open) | [untested; pointer: lists.ffmpeg.org ffmpeg-trac 2016-11 #1133, trac.ffmpeg.org #9304] |
| Chromium `<video src>` | Uses FFmpegDemuxer, so expected to follow ffmpeg; not shown | [untested]; J5 checks it |
| Chromium / Safari MSE | Reported to drop the edit-list offset in MSE playback | [untested; pointer: bugzilla.mozilla.org bug 2056945] |
| Firefox | Its old MP4 parser supported only the first entry (or the second after an empty first); later parser not checked | [untested; pointer: Mozilla bug 1285928, reviewboard r/63620] |
| Android framework MPEG4Extractor | Logs "ignoring edit list with %d entries" on one path | [untested; pointer: android.googlesource.com frameworks/av MPEG4Extractor.cpp] |
| ExoPlayer / Media3 | Not found | [untested] |
| AVFoundation, VideoToolbox, Safari `<video src>` | QuickTime's edit-list model has several entries; behaviour not tested here (Mac-only) | [untested]; Mac sign-off item |

Consequence: a joined MP4 is exact only in players that honour every entry; a player that applies only the first entry
shows range 1 and then the hidden head of range 2. The JSON summary and a `WARNING:` line say so for every join, and
the per-range end-point cuts (one file per range, single-entry edit lists, the form already checked) remain the
portable alternative for the yt-dlp and PySceneDetect cases.

## 6. Audio and subtitles at ends and joins
**Start of each range.** As M5 for N: copy from the pre-roll packets before the one holding t_{A_i} (one packet for
AAC/MP3/MP2/AC-3/E-AC-3, none for ALAC, one for other codecs, and for Opus also at least 80 ms; `--audio-preroll`). At a join the decoder runs on from
range i's last packet into range i+1's pre-roll packet: that packet's output is wrong (its overlap comes from range i)
but lies before range i+1's edit entry, so it is not shown; the first shown samples come from the next packet (the one
holding t_{A_i}), decoded with the pre-roll packet's overlap, which is why one packet suffices, exactly as for a single
cut (M5). Whether ffmpeg decodes (rather than skips) a packet outside an internal edit for priming: [untested] until J4
(the run of section 5 shows every video frame right; it does not measure audio lag).

**End of each range.** Copy up to and including the packet holding the last sample before t_{B_i} + dur(B_i); the
audio entry's duration trims the rest. M5's last-packet guard (the packet holding t_N would be the track's last) is applied when range i's last packet is
the last packet of the output track, i.e. for the last range only, and for an earlier range only if the track has no
packets in later ranges.

**Edit entries.** One audio entry per range, aligned to the video entry: media_time = the audio media time of t_{A_i}
in that range's audio interval (rounded to the nearest sample, at most half a sample off), segment_duration = **the
same movie-tick value as the video entry**, so each range starts at the same presentation time on every track and no
error accumulates across joins. An audio track with no packets in a range gets an empty entry (media_time -1) of that
duration, so later ranges stay in place. The 128 extra samples of the run above (section 5) are measured, not
explained: the build must find whether they come from the entries or from ffmpeg's handling (J4 measures lag per range).

**Sync.** Each range is in sync by construction (the same start time t_{A_i} on both tracks, the same duration);
`--match-implicit-priming` shifts video by D for one cut (M5) and is **refused with a join** (its layout has one D).
**AAC without an edit list in the source** (M5): a join always writes explicit audio entries, so M5's warning applies
to the join as a whole: it is printed once per such track and covers every entry, each range then playing in
AVFoundation 2,112 samples later than AVFoundation plays the source there [untested; M5's statement, Mac-only].

**Subtitles (mov_text).** No edit list: cues are rewritten onto the output timeline. A cue on screen in
[t_{A_i}, t_{B_i}+dur) is copied with unchanged bytes, its start clipped to the range start and its end to the range
end, then moved by range i's presentation start (M5 does the start clip today).

## 7. Timestamps across joins
- Output presentation time of frame d in range i = P_i + (t_d - t_{A_i}), with P_1 = 0 and P_{i+1} = P_i +
  segment_duration_i; the gap between ranges in the source does not appear.
- Media timeline: O_i chosen as the smallest value with range i's earliest decode time > range i-1's last decode time
  (+ need(n)) and its earliest composition time > range i-1's last composition time + its duration. Media time between
  ranges is not presented.
- The duration of the last shown frame of each range is dur(B_i), the source sample's own duration as M4 gives it
  ("that sample's duration"; section 2), so range lengths are exact in the source's ticks; J3 counts frames.
- The ffmpeg pts gap at the first join (section 5) must be explained in the build (it may come from rounding the
  48 kHz movie ticks of the test file; the design's movie timescale = video timescale removes that rounding); J5/J2
  compare frames by order, not pts.

## 8. Refused (exit 3, nothing written, reason after `REFUSED:`)
| Condition | Reason as printed (proposed) |
|---|---|
| B < A, ranges not ascending, or overlapping | `ranges must be ascending and disjoint: ...` |
| A or B outside 0..count-1 | `N=... outside 0..(count-1)` (M2 text, per bound) |
| Any range's single cut refuses | `range i [A,B]: ` + that refusal's text |
| A join (k >= 2) and the SPS signals NAL or VCL HRD | `join with HRD signalling: the CPB is not modelled across a join` |
| A join with `--match-implicit-priming` | `--match-implicit-priming applies to one range only` |
| A video segment duration not a whole number of movie ticks | `edit entry i is not a whole number of movie ticks` |
| A join with a raw `.h264` source and no MP4 | not refused: the raw output holds every range's hidden pictures (M7), as a single cut's does |

Per-range refusals are the lone cut's at A_i, all M2 rows included (`POC range too large for the extra IDR` included:
section 4 adds no case of it). The one M2 row an end point relaxes is the "L after E ... B picture from L" row when L is
after d_max (section 2). The HRD join refusal is new: M7 writes an HRD cut that cannot conform and exits 4; a join is
refused instead because its CPB is not modelled at all, not merely failed.

Not refused, warned: every join (`WARNING: joined ranges need a player that honours multi-entry edit lists`), an
audio track absent from a range (empty entry), dropped streams (M5).

**Output size.** Each range adds its own rebuilt pictures, so M7's per-cut figures multiply by k: at 1920x1080, 3 to 5
raw pictures of 3,149,771 bytes per range (M7, median 12.6 MB per cut), so a 3-range join adds about 3 x that (M7's
numbers, not re-measured here). An end point can add raw pictures shown after B only when they are decoded before E
(section 2), which M7's count already includes, and removes every byte after d_max.

## 9. Interface (for the build phase)
`pcmcut.py IN N OUT` unchanged; `--end=B` adds an end point; `--ranges=A1-B1,A2-B2,...` replaces N (N then must equal
A1). Output: one `.h264` (ranges concatenated) and `.aus.json` with a `range` field per access unit and a `ranges`
list (A, B, S, d_max, `parse.window` per range). `mux.py` reads the ranges from `.aus.json`; no new mux option.
Without `--end`/`--ranges`, or with B = the last display index, nothing is filtered and every output stays
byte-identical, M3.9's tail included (J7).

## 10. Open for the build and the check
- Audio priming across an internal edit in ffmpeg (J4) and the 128-sample excess above.
- The one-frame pts gap at ffmpeg's first join.
- Chromium (J5), and every [untested] row of section 5 (Mac sign-off: AVFoundation, VideoToolbox, Safari).
- Usability measure for the HRD join refusal: how many sources of the media set signal HRD (not counted in this job).

## 11. Changes from attempt 1 (check 261125-221506, review 261125-222006)
- Section 2: a reference picture shown after B and decoded before E is rebuilt (it is in M3.4's S), not copied; the end
  point is a filter on today's emitted cut; d_max < E is specified (which steps and refusals apply).
- Section 3: the mirror window check is "no sample after d_max has a display index in [A, B]" (attempt 1 required
  "shown after B", which an ordinary B pyramid breaks); `last_sample=` and the audio k1 stop are marked as new.
- Section 4: ranges follow M3.5 as lone cuts; the mandatory extra IDR for ranges 2..k is dropped.
- Labels added: flush at end of input (author-run), player ordering, mov muxer edit count (sourced, movenc.c),
  ISO/IEC 14496-12, MP4Box/QuickTime, H.264 7.4.3. Section 6: pre-roll list completed, wording fixed, M5's AAC
  2,112-sample warning per join. Section 8: per-range refusals, HRD. Join size added.

## 12. Changes from attempt 2 (check 261125-223006, review 261125-224006); a patch, other text unchanged
- dur(B) is the source sample's own duration (M4), in sections 2 and 7; edit lengths use it.
- The d_max filter and truncation apply only with an end point below the last display index (sections 2, 9).
- Section 4: the Annex C output-order clause is labelled. Section 2: M3.5 numbering uses the pictures before the filter.

## 13. Build: end point (author 261125-230006-idrcut, phase `build`; author-run)
Existing-solution search: attempts 1 to 3 of this note searched (section 1); this build job did not repeat the web search, it reused that result and the tool's own readers (`mp4_index`, `sample_nals`, `track_tables`, `patch_moov`). Built: section 2 (one range), section 3's stop of the bounded read, section 6's end of a range, section 7's dur(B), section 8's single-range rows, section 9's `--end=B`. Not built: `--ranges` (the `join` phase). Choices the note left open:
- **Window end.** With B below the last display index `mp4_window` ends the window before the first IDR sample after d_max, not at d_max: the emitted pictures, `E`, the rebuilt-after-E set and M3.5's min_rel are then those of the uncut cut (they lie inside the GOP of d_max), and the reference decode has its input. A window whose following samples would be shown before one of its own falls back to the whole file. If no IDR follows, the window runs to the end of the file.
- **Refusals.** Evaluated over that window, so a refusal whose cause lies after it (long-term syntax in a later GOP) does not fire; the M2 rows named in section 2 apply as for the uncut cut. B before A: `ranges must be ascending and disjoint: end point B=.. is before A=..`; B past the last frame: `B=.. outside 0..last`. The "L after E, B picture from L" row is not relaxed by code of its own (pictures after d_max are not written, and L beyond the window is not seen); not measured.
- **N = 0** (M3.11): `copy_unchanged` takes the same filter (up to d_max, no non-reference picture shown after B, no tail). Selfcheck A = 0, B = 20 shows 21 exact frames.
- **Edit lengths.** With an end point `mux.py` writes `movie_timescale` = the video time base's denominator, then sets the video's last edit to `t_B + dur(B) - t_A` and a trimmed audio track's to the same value. With the muxer's default 1000, a rounded-up edit would let the next frame (at exactly `t_B + dur(B)`) in.
- **`--match-implicit-priming` with `--end`** is refused (`mux.py`, exit 3): its video time base is rescaled, and an exact end entry was not worked out. Left open for the join phase.
- **Section 5 observations (pts slot, 128 AAC samples)** belong to the join phase; not touched.

## 14. Build: join (author 261126-013505-idrcut, phase `join`; author-run)
Existing-solution search: MP4Box `-edits` and Bento4 `mp4edit` write multi-entry edit lists but are not on the Linux test machine (no installs); libavformat writes one edit per track (section 5); the edit writer is hand-built in `tool/muxjoin.py` like `patch_moov`. Built: section 4 (each range the lone cut at A_i, made by its own `--end=B_i` call; one SPS by re-cutting with the largest reorder depth; idr_pic_id per section 4), section 5 (one video entry per range, movie timescale = the video's), section 6 (one audio entry per range of the video entry's duration, empty where a range lacks the track; cues clipped and moved), section 7 (O_i after range i-1's last sample in decode and composition time), section 8 (all join rows), section 9 (`--ranges`, `.aus.json` `range` / `ranges`, no mux option). Choices the note left open:
- **Per-range mux.** `mux.py` muxes each range as its lone cut and the join lays the k files on one timeline, so every range's timing, pre-roll, end trim and cue clip is the build phase's code; the cost is k muxes and one copy of the packets.
- **Decode spacing across a join** is not run as M4's need(n): range i+1's first decode time is at or after the end of range i's last sample (at least one frame interval after its last decode time). Not measured against A.3.1.
- **Section 10's two items** are ffmpeg's (CHANGELOG 9.7, with the mov.c lines): it trims only the first audio entry's start and no entry's end, and it places a later entry by the decode time of its first in-edit sample, so a range whose first frame has a different decode delay from range 1's is shown shifted by the difference. Movie timescale = video timescale does not remove that shift. Each entry the tool writes plays exactly on its own.
- **Not built:** the HRD usability count of section 10 (sources signalling HRD in `src/`: 8 of the 94 of 104 MP4s whose SPS ffmpeg's trace shows, author-run scan; such a source cuts as one range and is refused as a join).

## 15. Join attempt 2 (author 261126-031506-idrcut, after join check 261126-030006; author-run)
- **Video placement (section 10's pts item, closed on the tool side).** Section 14's "placed by the decode time of its first in-edit sample" stands; the tool now removes its effect: range i's composition times are laid later than its decode times by delta_i = max_j e_j - e_i (e_i = media time minus the decode time of the range's first sample in decode order whose composition time lies in its entry), so every range has the same e and ffmpeg's placement equals the edit list's. Offsets only grow (ctts version 0 holds). Refused if a range could not be laid so. CHANGELOG 9.8 has the runs.
- **Audio (section 10's AAC item).** Unchanged entries; the 128 samples are ffmpeg's head drop at a later entry (section 14). `mux.py` reports that head per range (`join.audio_head_ffmpeg`, and a `WARNING:`); README states the limit.
- **r_intra_refresh joins (check J2/J6).** The output matches the source under the build check's index mapping (shift -56); nothing changed (CHANGELOG 9.8).

## 16. Join attempt 3 (author 261126-044506-idrcut, after join check 261126-043005; author-run)
- **Seek.** ffmpeg's seek index for a multi-entry track is rebuilt per entry (`mov.c` `mov_fix_index`): entry i's index timestamps start at the sum of the earlier entries' durations, and the samples decoded before its first in-edit sample are dated back from that start by their own stts durations (`fix_index_entry_timestamps`). `ff_index_search_timestamp` (`seek.c`) is a binary search that steps over discarded entries; if entry i's back-dated pre-roll reaches into entry i-1's span, a seek there lands on range i's IDR. The tool therefore lays the samples of ranges 2..k that are decoded before the first in-edit sample one decode tick apart just before it, and raises section 15's common offset E (composition minus decode at each range's first in-edit sample) to at least mt_i - cts_i[k] - (k0_i - k) over those samples, so no decode time passes its composition time. Shown frames, their times and the decode are unchanged; ffmpeg `-ss` to every frame of the a01 2- and 3-range joins and of the selfcheck joins returns that frame (author-run; CHANGELOG 9.9). Chromium on Linux still shows an earlier frame on some seeks inside range 1 of a 2-range join, which the lone cut of that range does not; the cause is open.
- **Audio offset report.** Measured, not modelled: `mux.py` runs libavformat's demuxer over the joined file and replays the decoder's skip handling (`muxjoin._ffmpeg_audio`); the offset is in player time (a leading empty entry is ffmpeg's start time) and equals the decoded lag on 134 of 141 ranges of the 142 joins of an author-run J1 batch, PCM and Opus included (the rest: a11_audio_late, where it equals the check's formula and the decode search is out of window, and one merged join).
- **Empty audio entries.** ffmpeg reads a non-leading empty entry as media from the track's first sample (`mov.c`, `found_non_empty_edit`). Trailing empty entries are therefore not written (the track ends after its last range with audio: `src-subs-v6/s4.mp4`, whose audio ends at 2.0 s, before ranges 2 and 3); an interior one is kept and warned about.

## 17. Join attempt 4 (author 261126-063005-idrcut, after join check 261126-061506; author-run)
- **Chromium frame selection after a seek.** Chromium drops a decoded frame after a seek only when its timestamp plus its frame duration is before the seek target (`video_renderer_impl.cc` `IsBeforeStartTime`); the duration follows the packet's stts duration. So in a join no shown sample may have a decode duration longer than its display slot. The join relays each range's video decode times: from the first in-edit sample on, each sample's decode duration is min(its own, the range's median frame duration), laid as late as the composition times allow; samples decoded before it stay 1 tick apart (section 16's seek layout); in ranges 2..k the hidden pictures composed before the entry get composition times 1 tick apart just below the entry (keeping their order), so range i+1's decode times follow range i's last one by one frame duration and no shown frame bridges the gap. Section 15's common offset E is kept, taken over the relaid tables. Chromium per-frame sweeps of the a01 2- and 3-range joins: 0 wrong; ffmpeg `-ss` to every frame: 0 wrong (CHANGELOG 9.10).


## 18. Join attempt 5 (author 261126-073006-idrcut, after join check 261126-071506; author-run)
- **No shown frame bridges ranges.** Invariant of the join's video tables: for every shown sample f of range i, pts_f + duration_f <= the next shown pts of range i (B_i excepted). Range i+1's offset is the larger of a decode bound (range i's last decode time plus a gap of at most one frame, and at most up to the next shown frame of range i after that last decoded sample) and a composition bound (range i+1's pictures composed after range i's window). The composition bound used to be the end of range i's last composed sample, a hidden reference picture after B_i, which pushed the gap onto range i's last decoded sample (a shown B-frame). Range i<k's hidden pictures composed after the window now get composition times 1 tick apart from the window's end; any excess of the composition bound goes on range i+1's first sample when it is a hidden pre-roll picture. The per-range frame duration is capped at the window's smallest display slot. CHANGELOG 9.11.
- **Sample aspect ratio.** The join writes the lone cut's `pasp` (container SAR over the VUI SAR, as mux.py does); the tkhd was already the lone cut's.
