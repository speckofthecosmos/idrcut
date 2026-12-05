# Skip lists and joins: where the hidden pre-roll sits (T5 design)

Author jobs 261126-201506-idrcut (sections 1 to 3 and the fixture, crew_cif, a03 and a01 tables; reproduced by check
261126-205506) and 261126-213006-idrcut (the s02_odd, r_mov and "making the room" measurements, layout JPR, the
decisions). **Every number here is author-run** (Linux test machine, aarch64, pinned ffmpeg n9.0.2 software decode,
headless Chromium of Playwright build 1247). Nothing here was run on a Mac, in Safari, Firefox, VLC or mpv. Builders
and probes: `spikes/t5-layout/` (`layout.py`, `meas.py`, `play3.cjs`, `sum.py`, `run2.sh` .. `run6.sh`); outputs
under `$W/scratch/<job>/`. The research this starts from: `run/notes/T5-research.md`.

## 1. The problem
A file with one edit-list entry per range (a skip list over an unmodified source, or the tool's own `--ranges` join)
makes ffmpeg's demuxer, which Chromium's `<video src>` also uses, decode pictures that are in no edit: the samples
from the keyframe before each later range up to the range's first in-edit sample (the **pre-roll**, n samples), and
hidden pictures composed around the range. Where those samples sit in the video `stts`/`ctts` decided, in the
research, between two faults: variant B played right and seeked wrong near each join; variant D (muxjoin 9.9's
layout, also what a 9.11 join has) seeked right and played wrong in Chromium.

## 2. Cause of the play-through fault
### Source lines (fetched 2026-11-26; Chromium `main`, github.com/chromium/chromium; FFmpeg tag n9.0.2)
Chromium's build 1247 is not `main` of that day; the lines are quoted as the reading, the variants below are the test.
1. A sample outside every edit is still handed to the decoder, flagged.
   `libavformat/mov.c` `mov_fix_index`: `flags |= AVINDEX_DISCARD_FRAME;` and, at packet read,
   `if (sample->flags & AVINDEX_DISCARD_FRAME) { pkt->flags |= AV_PKT_FLAG_DISCARD; }`.
2. Its timestamps: the pre-roll is dated back from the entry's start by its own decode durations
   (`fix_index_entry_timestamps`: `end_ts -= frame_duration_buffer[frame_duration_buffer_size - 1 - i];`), comment
   "Make timestamps strictly monotonically increasing by rewriting timestamps for discarded packets"; the samples
   after an entry's end are listed too, until "found first key frame after edit entry completion", with the
   entry's running decode time. So one sample appears once per entry whose pass reaches it, each time with that
   pass's timestamp, and `pts = that decode time + its ctts`.
3. Chromium turns the flag into a marker on the packet: `media/ffmpeg/ffmpeg_common.cc`
   `GetDiscardPaddingFromAVPacket`: `if (packet->flags & AV_PKT_FLAG_DISCARD) { return std::make_pair(kInfiniteDuration, base::TimeDelta());`
   (`media/filters/ffmpeg_demuxer.cc`: `buffer->set_discard_padding(*discard_padding);`).
4. The decision to drop the decoded picture is kept **per timestamp**, not per packet.
   `media/filters/decoder_stream_traits.cc`, video `OnDecode`:
   `frame_metadata_[buffer.timestamp()] = { buffer.discard_padding().has_value() && buffer.discard_padding()->first == kInfiniteDuration,  // should_drop`.
   `OnDecodeDone`: `auto it = frame_metadata_.find(buffer->timestamp());` then
   `if (it == frame_metadata_.end()) return PostDecodeAction::DELIVER;` (comment: "If the frame isn't in
   |frame_metadata_| it probably was erased below on a previous cycle. We could drop these, but today our video
   algorithm will put them back into sorted order or drop the frame if a later frame has already been rendered."),
   and `frame_metadata_.erase(frame_metadata_.begin(), it + 1);` ("We erase from the beginning onward to our target
   frame since frames should be returned in presentation order."). `media/filters/decoder_stream.cc`:
   `if (traits_->OnDecodeDone(output.get()) == PostDecodeAction::DROP) return;`.
   So a hidden picture is **delivered to the renderer** when its record is gone: erased because a picture with a
   later timestamp came out of the decoder first (in an edited file the pictures of pass i-1's tail carry later
   timestamps than pass i's pre-roll), or shared with another packet of the same timestamp (the first picture out
   takes the record, the second finds none).
5. What the renderer does with a delivered picture: `media/filters/video_renderer_algorithm.cc` `EnqueueFrame`:
   `if (new_frame_index <= 0 && have_rendered_frames_) {` ... "Dropping frame with timestamp ... which is earlier
   than the last rendered frame" ... `return;` and
   `if (delta < base::Milliseconds(1)) {` ("Drop any frames which are less than a millisecond apart in media time
   (even those with timestamps matching an already enqueued frame)") ... `return;`. Otherwise
   `frame_queue_.insert(it, ready_frame);` (sorted by timestamp; "Decoded frame with timestamp ... is out of order").
6. Seeks: `media/renderers/video_renderer_impl.cc` `HasBestFirstFrame`:
   `frame.timestamp() + frame.metadata().frame_duration.value_or(last_decoder_stream_avg_duration_) > start_timestamp_ + base::Milliseconds(1)`
   (a shown frame whose packet duration is long "straddles" a later seek target; CHANGELOG 9.10 has `IsBeforeStartTime`).

### Reading
A delivered hidden picture is harmless only when the renderer drops it: its timestamp is at or before the frame on
screen, or within 1 ms of a frame already queued. It does harm in two ways: (i) it is more than 1 ms from every
queued frame and after the frame on screen: it is **presented**; (ii) it is queued first and a shown frame arrives
within 1 ms of it: the **shown frame is dropped**. D and a 9.11 join put the pre-roll in the n ticks just before
the range's first frame, which is (ii) with the hidden keyframe presented in its place.

### The variants that show it (fixture `src.mp4` of the research, ranges 0-9,33-42,60-64; Chromium play-through, `play3.cjs` 0.25x)
All five have D's decode times (pre-roll one tick apart just before the range's first in-edit sample) and differ only
in the pre-roll's composition times; `lo` = the range's first shown frame, `prev` = `lo` minus one frame = the
previous range's last shown frame.
| Variant | pre-roll composition times | Predicted | Measured (counted runs) |
|---|---|---|---|
| D (9.9 / 9.11) | `lo-n .. lo-1` (within 1 ms **before the next** shown frame) | hidden keyframe shown, range's first frame lost | 0 of 11 right; frames 33 and 60 (each range's first) missing in 11 of 11; frames 25 / 50 (the hidden keyframes) presented at slot 9.99 / 19.98 in 2 and 3 runs; frame 32 (hidden) presented at slot 32 in 10 of 11 |
| Q (control) | `lo - half a frame - n ..` (more than 1 ms from every shown frame) | hidden pictures presented between slots | 0 of 6 right; frame 25 at slot 9.49 in 4 of 6, frame 50 at slot 19.48 in 6 of 6 |
| Pdup | all `= prev` (one shared timestamp) | first drops, the rest are delivered | 0 of 6 right; frame 29 presented at slot 32 in 6 of 6 |
| **P** | `prev-n .. prev-1`, distinct, rising in display order (within 1 ms before a frame **already** queued or on screen) | every hidden picture dropped | **16 of 16 right** |
| B (research) | dated back by 512-tick durations: on earlier slots' exact times | dropped (equal to a queued frame, or earlier than the frame on screen) | 11 of 11 right |
Same on the tool's join `J.mp4` (9.11, review 261126-200506): J 0 of 11 right (frames 33 and 60 never presented, a
picture that is no source frame at slot 9.99 and 19.99, every run); JQ 0 of 6 (that picture at 9.49 and 19.49).
Controls without room, built by the committed builder (`run6.sh`, 5 counted runs, 0 void): `JP3` (rule 3 alone: no
room, no rule 4) 0 of 5 and `JP34` (rules 3 and 4, no room) 0 of 5, in both frame 33 missing and a picture that is
no source frame at slot 10, every run; `JPdup0` (Pdup, no room, no rule 4) 0 of 5, frames 33 and 60 missing and
frames 31 and 59 presented at slots 10.01 and 20.01; **JP** (P with one tick of room added) 5 of 5 right in the first
job and 5 of 5 in `run6.sh`.

Established: hidden pictures reach Chromium's renderer in these files (Q, Pdup); whether one is presented, or costs
a shown frame, follows the 1 ms and "earlier than the last rendered frame" rules as read above in every variant
built. **Not established:** which of the two ways the drop record is lost in each case (no decoder trace was taken:
release builds compile `DVLOG` out); why D and Q also lose range frames other than the first (36, 40, 63 ..), and
why their outcomes differ between runs.

## 3. Layout P (the rule)
For every range after the first, with s = its first in-edit sample in decode order, K = the keyframe at or before s,
n = s - K, `lo` = the composition time of the range's first shown frame, f = one frame's duration:
1. Placement as 9.8 (variant B): every entry has the same distance from its media time to the decode time of s.
2. Decode times of the pre-roll K .. s-1: `dts(s) - n + j`, one tick apart (9.9; this is what makes seeks right:
   the keyframe's index time stays just under the range and not inside the previous range's span).
3. Composition times of the pre-roll: `lo - f - n + rank` (rank in display order): distinct, rising in display
   order, all inside the 1 ms before the previous range's last shown frame. **Needs n ticks < 1 ms** of the video
   media timescale (12 at 12800, 15 at 15360); when n is larger the media timescale is multiplied (`mdhd`
   timescale and duration, every `stts`/`ctts` value, the entry's media times) until it fits (`layout.py` mode `Ps`).
4. Hidden pictures decoded after s and composed in the frame slot before `lo`: onto `lo - f` (+ rank).
5. Between the end of the previous entry's window and `lo` there must be at least `f + n + 1` ticks of composition
   time, so that 3 and 4 fall in no edit and on no timestamp of the hidden pictures that follow the previous range.
   A skip list has it whenever at least one whole skipped frame precedes the range in display order; a join has to
   make it (5a).
5a. (join) Where the room is short by G ticks, every sample from K on moves G later on both timelines (and the later
   entries' media times with it). By rule 1 that G has to appear as decode duration of a sample decoded between the
   previous range's s and this K. It goes on the previous range's **display-last** sample (its last shown frame, the
   B_i that 9.11's invariant already excepts); the shown samples decoded after that one move G later in decode time
   only, their composition times stay (their offsets shrink by G; rule 6's whole-frame shift when one would go
   negative). Not on the previous range's decode-last sample when that is another frame, and not on the pre-roll
   (section 4, "Making the room"). `layout.py patch ... PR`; a join laid so is called **JPR** below.
6. No negative composition offset: when 3 would need one (a source without B-frames has all offsets 0), every
   composition time and every entry's media time is raised by whole frames (a `ctts` box is added when the source
   has none). If that cannot be expressed, refuse.

## 4. Measurements
Columns: ffmpeg frames = `framemd5` of the file against the source's kept frames, in order; times = each frame at
its edit-list slot with `-fps_mode passthrough -copyts`; `-ss` = first frame out for a seek to every kept slot;
Chromium seeks = `harness/chromium-video/pw-join.cjs`, every kept slot; play = `play3.cjs` 0.25x, right = every
range frame presented once at its slot and nothing else, over counted runs (void rule of the brief; voids stated).
"n/c" = **not measurable with this probe (source control not clean)**: the probe's own play-through of the
untouched source lacks slots in every run, so no run counts; such rows are no support for the decision.

### Skip list (mdat untouched, range starts between keyframes)
| Source, ranges | Variant | ffmpeg frames | times | `-ss` wrong | Chromium seeks wrong | Chromium play right |
|---|---|---|---|---|---|---|
| fixture 320x240, GOP 25, 2 B, 25 fps; 0-9,33-42,60-64 (25 frames; n = 7, 10) | B | 25, identical, in order | 0..24 | 11 of 25 (slots 4-9 give frame 33; 15-19 give 60) | 13 of 25 (3-9 show slot 10's frame; 14-19 slot 20's) | 11 of 11 |
| | D | same | 0..24 | 0 | 0 | 0 of 11 |
| | **P** | same | 0..24 | **0 of 25** | **0 of 25** | **16 of 16** |
| `s02_odd_718x402_sar` 718x402, 25 fps, 2 B, timescale 12800, 75 frames, keyframes 0 and 49; 0-9,58-67 (20 frames; n = 9) | B | 20, identical, in order | 0..19 | 8 of 20 (slots 2-9 give frame 58) | 9 of 20 (1-9 show slot 10's frame) | 5 of 5 |
| | D | same | 0..19 | 0 | 0 | 0 of 5 (frame 58 missing, the hidden keyframe 49 at slot 9.98, every run) |
| | **P** | same | 0..19 | **0 of 20** | **0 of 20** | **5 of 5** |
| s02_odd; 0-9,66-73 (18 frames; n = 17) | B | 18, identical, in order | 0..17 | 10 of 18 (slots 0-9 give frame 66) | 10 of 18 (0-9 show slot 10's frame) | 5 of 5 |
| | D | same | 0..17 | 0 | 0 | 0 of 5 (17 callbacks; frame 69, 70 or 71 missing) |
| | P (n = 17 ticks = 1.33 ms: outside rule 3) | same | 0..17 | 0 | 0 | 2 of 5 (frame 69 missing in 3) |
| | **Ps** (timescale x2: 17 ticks = 0.66 ms) | same | 0..17 | **0 of 18** | **0 of 18** | **5 of 5** |
| `r_crew_cif` first 162 frames (stream copy), 352x288, 30 fps, no B-frames, no `ctts`, keyframes 0, 61, 150; 0-8,130-141 (21 frames; n = 69) | B | 21, identical, in order | 0..20 | 9 of 21 (slots 0-8 give frame 130) | 9 of 21 (0-8 show slot 9's frame) | n/c (5 of 5 void) |
| | D | same | 0..20 | 0 | 0 | n/c |
| | P (69 ticks = 4.5 ms: outside rule 3) | same | 0..20 | 0 | 0 | n/c |
| | **Ps** (timescale x5: 69 ticks = 0.9 ms; rule 6 adds the `ctts` box) | same | 0..20 | **0 of 21** | **0 of 21** | n/c |
| `r_mov_1elist_1ctts` 640x480, 24 fps, no B-frames, keyframes 0, 12, 24, 36, a `ctts` box with every offset 1024; 0-8,30-41 (21 frames; n = 6) | B | 21, identical, in order | 0..20 | 5 of 21 (slots 4-8 give frame 30) | 6 of 21 (3-8 show slot 9's frame) | n/c (10 of 10 void) |
| | D | same | 0..20 | 0 | 0 | n/c |
| | **P** | same | 0..20 | **0 of 21** | **0 of 21** | n/c |
| `a01_avconvert_highest` 1280x720, GOP 30, 2 B, 30 fps; 0-9,40-52,70-79 (33 frames; n = 10, 10) | B / D / **P** | 33, identical, in order, each | 0..32 | 18 / 0 / **0** of 33 | 19 / 0 / **0** of 33 | n/c |
s02_odd: the three files of a range set, the source control and the join files below were played in the same
browser run; 5 runs, 0 void (the control gave its 75 frames once each at their slots every time).
Outside the void rule, reported only (`sum.py playl`; the control lacks the source's frame 2 in every run of both):
crew_cif 5 runs: B and Ps as the source plays, D presents the hidden keyframe 61 at slot 8.87, unscaled P at 7.87;
r_mov 5 runs: B and P as the source plays, D loses frame 30 and presents the hidden keyframe 24 at slot 8.99.

### The tool's join (`pcmcut.py --ranges`, `mux.py`; muxjoin 9.11), re-laid as JP (room on the decode-last sample) and JPR (5a)
| Source, ranges (room missing per join) | File | ffmpeg frames | times | `-ss` wrong | Chromium seeks wrong | Chromium play right |
|---|---|---|---|---|---|---|
| fixture; 0-9,33-42,60-64 (1, 1 tick) | J (9.11) | 25, identical, in order | 0..24 | 0 of 25 | 0 of 25 | 0 of 11; `run6.sh` 0 of 5 |
| | JP | same | 0..24 | 0 of 25 | 0 of 25 | 5 of 5; `run6.sh` 5 of 5 |
| | **JPR** | same | 0..24 | **0 of 25** | **0 of 25** | **5 of 5** |
| s02_odd; 0-9,30-39,56-65 (0, 512) | J | 30, identical, in order | 0..29 | 0 of 30 | 0 of 30 | 0 of 10 (frames 30 and 56 missing, a picture that is no source frame at 9.99 and 19.99, every run) |
| | JP | same | 0..29 | 0 of 30 | 0 of 30 | 5 of 5 |
| | **JPR** | same | 0..29 | **0 of 30** | **0 of 30** | **5 of 5** |
| s02_odd; 0-8,30-41,60-68 (513, 512: no room at either join) | nJ | 30, identical, in order | 0..29 | 0 of 30 | 0 of 30 | 0 of 10 (30 and 60 missing, unnamed picture at 8.99 and 20.99) |
| | nJP | same | 0..29 | 0 of 30 | **1 of 30** (slot 8 shows slot 7's frame) | 5 of 5 |
| | **nJPR** | same | 0..29 | **0 of 30** | **0 of 30** | **5 of 5** |
| s02_odd; 0-12,27-36,54-63 (512, 1) | kJ | 33, identical, in order | 0..32 | 0 of 33 | 0 of 33 | 0 of 5 (27 and 54 missing, unnamed picture at 12.99 and 22.99) |
| | kJP | same | 0..32 | 0 of 33 | **1 of 33** (slot 12 shows slot 11's frame) | 5 of 5 |
| | **kJPR** | same | 0..32 | **0 of 33** | **0 of 33** | **5 of 5** |
| `a03_avconvert_medium` 568x320, GOP 30, 2 B, 30 fps; 0-8,40-51,70-78 (513, 0) | J | 30, identical, in order | 0..29 | 0 of 30 | 0 of 30 | n/c |
| | JP | same | 0..29 | 0 of 30 | **1 of 30** (slot 8 shows slot 7's frame) | n/c |
| | **JPR** | same | 0..29 | **0 of 30** | **0 of 30** | n/c |
| a01; 0-9,40-52,70-79 | J | 33, identical, in order | 0..32 | 0 of 33 | 0 of 33 | n/c |
Play-throughs of this job: 0 void runs in every series. a03 outside the void rule (first job, 0.5x, 5 runs,
reported only): J loses frames 40 and 70 and shows an unnamed picture at 8.99 and 20.99; JP as the source plays.
JPR's whole-frame shift (rule 6) was 512 ticks on the fixture and on nJ, 1024 on a03, 0 on the other two.

### Making the room in a join (s02_odd 0-8,30-41,60-68: no room at either join; found by building joins of several range sets and reading `gap_added` in the builder's output)
| Way (`layout.py patch` mode) | Shown durations | ffmpeg frames, times | `-ss` wrong | Chromium seeks wrong | play |
|---|---|---|---|---|---|
| P: on the previous range's decode-last sample (frame 7, then 1025 ticks) | one mid-range frame longer | right | 0 of 30 | 1 of 30 (8 shows 7's) | 5 of 5 |
| PK: on the hidden keyframe K's duration | unchanged | right | 2 of 30 (slot 8 gives frame 30, slot 20 gives 60) | 2 of 30 (8 shows slot 9's frame, 20 slot 21's) | 5 of 5 |
| PL: on the last pre-roll sample's duration | unchanged | right | 2 of 30 (the same two) | 2 of 30 (the same two) | 5 of 5 |
| PE: no room; pre-roll composed before the first window (a 10240-tick shift keeps offsets non-negative) | unchanged | 9 frames, frames 60-68 at slots 0-8 | 30 of 30 | 29 of 30 | 0 of 5 |
| **PR** (5a): on the previous range's display-last sample | only the range's last shown frame longer | right | **0 of 30** | **0 of 30** | **5 of 5** |
Why the room cannot sit on a hidden sample: rule 1 makes the room equal to the decode time between the two ranges'
first in-edit samples minus the earlier range's length, so it is the decode duration of something decoded between
them: a shown sample of the earlier range, or the pre-roll. Source line 7, `libavformat/mov.c` `mov_seek_stream`:
`timestamp -= (sc->min_corrected_pts + sc->dts_shift);` then `sample = av_index_search_timestamp(st, timestamp, flags);`,
and `libavformat/seek.c` `ff_index_search_timestamp`: `m = (flags & AVSEEK_FLAG_BACKWARD) ? a : b;` followed by the
walk back over `!(entries[m].flags & AVINDEX_KEYFRAME))`. K's index time is the entry's start minus the pre-roll's
own decode span (line 2); once that span is a frame or more, K is at or under the decode-timeline target of the
earlier range's last frame and the seek starts at K: PK and PL (span 516 ticks against a 512-tick frame) give the
next range's first frame, in both players. On a shown frame, line 6 applies: the decode-last sample, when it is not
the display-last (s02_odd decodes 0-8 as 0, 4, 2, 1, 3, 8, 6, 5, 7: frame 7; frame 11 of 0-12), is kept in place of the frame after it (P's 1 seek). The
display-last frame has no later frame of its range, and a seek into the next range starts at K and never decodes
it. Not tried: the room on a hidden picture of the earlier range's tail (not every join has one).

## 5. Decision
**Skip list: (a), layout P (rules 1 to 6, with the timescale rule).** Right in all four measurements on two sources
of different structure whose control is clean: the fixture (GOP 25; `-ss` 0 of 25, Chromium seeks 0 of 25, play 16
of 16) and s02_odd (keyframes 49 frames apart, timescale 12800: P with n = 9, 0 of 20, 0 of 20, 5 of 5; Ps with
n = 17, 0 of 18, 0 of 18, 5 of 5; unscaled P at n = 17 plays right in 2 of 5, which is the timescale rule's reason).
B, D as controls in the same runs: B plays right and seeks wrong, D seeks right and plays wrong.
**Rule 6 (a source without B-frames; the `ctts` box added) has ffmpeg and seek numbers and no counted play-through:**
crew_cif Ps 0 of 21 and 0 of 21, r_mov P 0 of 21 and 0 of 21 (r_mov has a `ctts` box, so only crew_cif adds one);
their play-throughs are reported outside the void rule only. No source in `$W/media/src` was found with no
B-frames, two or more keyframes and a clean control (r_mov screened: 10 of 10 void); the two clean no-B sources,
`c_MR1_BT_A` and `c_sp1_bt_a`, have one keyframe, and the tool's join refuses both ("POC type 1 not implemented"),
so the fallback join could not be measured either.

**Join: (a), layout JPR** (pre-roll composition times per rule 3, hidden pictures per rule 4, room per rules 5 and
5a). Right in all four measurements on the fixture (0 of 25, 0 of 25, 5 of 5) and on s02_odd in three joins, two
of them with a window without room (0 of 30, 0 of 30, 5 of 5; 0 of 30, 0 of 30, 5 of 5; 0 of 33, 0 of 33, 5 of 5);
on a03, 0 of 30 in ffmpeg and in Chromium seeks (play n/c). 9.11's layout (J) plays wrong in every counted run
(0 of 41 over the two sources). JP, the first job's choice, is kept as measured and not chosen: one Chromium seek
per join without room lands one frame early when the earlier range's decode-last sample is not its display-last
(a03 1 of 30, s02_odd 1 of 30 and 1 of 33; fixture and s02_odd 0-9,30-39,56-65: 0). If the build cannot apply 5a to
a join, JP is the fallback, with this line for README and the `WARNING:` output: "in Chromium a seek to the last
frame before a join may show the frame before it".

## 6. Refused, or outside what the layout expresses
- **moov not the last box** (`muxjoin._moov`: "the moov box is not the last box of the file"): met here on
  `a03_avconvert_medium.mp4`, whose skip list was refused; its join was measured instead.
- **Fragmented MP4**: `tool/mux.py` raises `ReadFallback` ("no moov box, or a fragmented MP4"); a skip list has no
  fallback that keeps the `mdat`, so it ends as a refusal (ffmpeg: "multiple edit list entries, not supported in
  fragmented MP4 files").
- **A placement needing a negative composition offset** after rule 6 (`layout.py` exits `REFUSED`); `mdhd` version 1
  is refused by the spike only (the build should handle it).
- **A video range whose length is not whole movie ticks** (muxjoin's existing refusal). Seen here: `n05_vt_1080_bf2`
  (movie timescale 1000, 30 fps) with 10-frame ranges: every `-ss` into range 2 came out one frame late for B, D
  and P alike; not a layout effect, and not carried into the tables above.
- **Two ranges served by the same keyframe** (a later range starting in the GOP in which an earlier range lies, or
  with no whole hidden frame between them): the pre-roll of the later range then contains shown frames of the
  earlier one and rules 2-5 cannot re-date them. `layout.py` does not handle it (first n05 attempt, ranges
  0-9,45-59: B, D and P all wrong in ffmpeg). The build must either lay the pre-roll from the first hidden sample
  after the earlier range's last decoded sample, with its own measurement, or refuse; not designed here.
- **n so large that the scaled timescale overflows** a 32-bit duration (`mdhd` version 0): not met; state as refuse.
- **Parameter sets the play-through never gives the decoder** (T11, author job 261127-033506-idrcut, author-run;
  `muxjoin._ps_carried`, `_ps_rule`; the sets are read with pcmcut's reader: `mp4_index`, `sample_nals`, `_set_id`).
  Definitions, per NAL type (SPS, PPS) and id, contents compared as bytes. F(q): the sets in effect at sample q when
  the source is decoded from its first sample: the sample entry's (avcC), each replaced by every set carried in
  samples 0..q (sample q's own included). Decoded samples: for every range, the samples from its keyframe K_i to its
  last sample in decode order. H(q): the sample entry's sets, replaced by the sets carried in the decoded samples up
  to q. **Refused** (exit 3, no file, message names the parameter sets and `--ranges`): H(q) != F(q) at any decoded
  sample q. The single-range case (one edit-list entry) is judged by the same rule. **Written with a `WARNING:
  parameter sets` line**: the list is not refused, and at some sync sample K among the decoded samples, other than
  the first decoded sample, the sample entry's sets replaced by the sets K carries are not F(K) (a decoder that
  starts at K after a seek holds the wrong set; the source has the same fault). Where pcmcut's reader cannot read the
  track (not avc1/avc3, a NAL unit running past its sample) nothing is compared and a WARNING says so.
  Measured: all 7 files of `run/notes/T11.md` (c_BANM_MW_D, c_BA_MW_D, c_MIDR_MW_D, c_MPS_MW_A, c_MR1_MW_A,
  c_MR2_MW_A, c_NRF_MW_E) have one cause: an avcC holding a High-profile SPS and a PPS that are not the stream's
  (Baseline SPS 0 and PPS 0, in c_MPS_MW_A also PPS 1, carried in sample 0 only). 43 of the 104 sources carry in
  sample 0 a set that differs from the avcC's; a list is refused only when its decoding starts past the last carrier.
  **Repaired instead of refused** (T11 attempt 2, author job 261127-045002-idrcut, author-run; `_ps_repair`,
  `_rewrite_avcc`). A request that the rule above would refuse is written, with the stream's own sets in OUT's sample
  entry, when both hold: (1) every set id (SPS or PPS) that any video sample carries has ONE content in the whole
  stream (byte comparison over every sample, decoded by the list or not); (2) with E' = the source's sample entry in
  which each carried id is replaced by that content (ids no sample carries stay as they are), H(q) = F(q) at every
  decoded sample q, where H now starts from E' and F is the source's own as defined above (so a sample decoded
  before the first carrier of an id, which the source decodes with the sample entry's content, is not changed
  either: such a request stays refused). OUT's `avcC` box is then written from E' (SPSs by id, PPSs by id; profile,
  compatibility and level bytes from the first SPS; the NAL length size of the source's avcC; for the High-family
  profiles the chroma format and bit depths read from that SPS), the sizes of the boxes around it follow, and the
  mdat is IN's. A `NOTE: parameter sets: sample entry rewritten ...` line says so and the JSON summary has
  `sample_entry_rewritten: true`. The seek WARNING is judged with E' in place of the sample entry.
  **Still refused** for parameter sets (same message, plus the reason the sample entry is not rewritten): a stream
  that carries more than one content for a set id (a concatenation, an encoder that changes a set mid-stream); SPSs
  that differ in profile or level; sets that do not fit an avcC box; a request for which E' still leaves a decoded
  sample with a set that is not the stream's; a track with more than one sample entry or an avcC box that is not
  where pcmcut's reader reads it.
  **Repaired also when not refused** (T12, author job 261127-064507-idrcut, author-run; this replaces T11's "not
  repaired, on purpose", which held only because T5's frame-0 files had to stay byte-identical). A list that the rule
  does not refuse but that has the seek fault above (typically: first range at frame 0 on a source whose later
  keyframes carry no sets) gets the same repair, through the same functions: E' from `_ps_repair`, then the rule
  with E' must report neither H(q) != F(q) at a decoded sample nor a seek fault at a later decoded keyframe. Then
  OUT is written with E' as its sample entry, the same NOTE line and `sample_entry_rewritten: true`, and without
  the seek WARNING. Otherwise the file is written exactly as before (the source's sample entry, the seek WARNING)
  and the WARNING ends with the reason: one of `_ps_repair`'s (more than one content for a set id, SPSs differing
  in profile or level, sets that do not fit), or the rule's answer with E'. The second kind met in the test set:
  a stream that first carries a set id in a sample AFTER one the list decodes (n08_concat_spsid0_spsid3: SPS 3 and
  PPS 3 first carried in sample 46; r_bbc2_sample: PPS 2 first carried in sample 21). E' would give the decoder
  that set from the start, where the source decoded from its start does not hold it yet, so H(q) != F(q) by the
  definition above and the repair is declined. (T11's `_ps_rule` raised StopIteration on exactly this case, an id
  held but not yet in F; no T11 request reached it. It now names the id and its first carrier.) Whether a set held
  early is harmless (no picture can refer to it before the stream carries it) was not decided here: accepting it
  would also change two of T11's first-range-past-the-start outputs (n08_concat_spsid0_spsid3 `22-42,66-74`,
  r_bbc2_sample `14-25,68-73`), which carry the same WARNING today. On n08_concat_spsid0_spsid3 the WARNING is a
  false alarm for ffmpeg (0 wrong `-ss` seeks of 48 on the frame-0 list, as written by T11's tool and by this one,
  byte-identical): the keyframe in sample 46 carries SPS 3 and PPS 3, the only sets its pictures use, and the
  rule compares every id, including the SPS 0 that differs from the sample entry's and is not used there.
  Measured (T12, pinned ffmpeg n9.0.2 software decode, one thread; not run in Chromium), the frame-0 lists of T5's
  K1 on the 7 files: frames 402 of 402 identical in order, each at T5's expected time within one movie tick (0
  off), `-ss` to every kept frame 0 wrong of 402, 0 decoder error lines, bytes before the moov equal to the
  source's on 7 of 7; T11's snapshot on the same 7 requests: 221 wrong of 402, 71,853 error lines.
  A rewritten sample entry changes what a hardware decoder is configured with (these 7: from a High-profile SPS to
  the stream's Baseline one); no hardware decoder was run.
  Measured with the repair in the tool (scratch `tool7.py`, attempt 1's `alt.py` with the patcher taken out), the 7
  requests of `run/notes/T11.md`: ffmpeg 7 of 7 files right in frames (228 of 228 identical in order), times (0 off),
  `-ss` to every kept frame (0 wrong of 228), 0 decoder error lines, bytes before the moov equal to the source's.
  The 7 files the tool writes are byte-identical to the 7 files attempt 1's scratch patcher wrote, which are the
  files its Chromium run measured (c_BANM_MW_D, c_MIDR_MW_D, c_BA_MW_D: play-through 0.5x right in 5 of 5 counted
  runs each, seeks 0 wrong of 99); Chromium was not run again in this job. (At T11 the 7 frame-0 lists of T5's K1
  on these sources were byte-identical to the T5 snapshot's and kept the WARNING; T12 repairs them, above.) Not measured: any other source of the set
  that now takes the repair, and a High-profile in-band SPS (the 7 carry Baseline sets; the avcC tail for High
  profiles is written from the SPS but no test file exercised it).
- Not measured: open-GOP sources, more than one video track, variable frame duration inside a range.

## 7. For the user: skip list against `--ranges` (research note, section b)
- `--ranges=A1-B1,...` removes the frames outside the ranges and rebuilds each range's start; the output is a new,
  smaller file in which every range starts on a keyframe.
- A skip list keeps every sample of the source: the `mdat` is byte for byte the source's, only tables in the `moov`
  change. The file does not shrink and the skipped material is still in it: a player that ignores edit lists (or
  `ffmpeg -ignore_editlist 1`) shows all of it. A range that starts between keyframes relies on the player decoding
  from the keyframe before it and discarding. Players sourced as not honouring several edits (Firefox, Chromium
  MSE) show the wrong thing for both features; Safari, AVFoundation, VLC, mpv: untested.

## 8. Audio limit (as measured in the research; no new audio work)
With stream-copied AAC and exact entries, ffmpeg and Chromium's playback path trim only the first entry's head;
each later entry starts at its first whole packet and no entry's tail is trimmed. On the fixture: 19456 / 19456 /
9216 samples decoded where the entries are 19200 / 19200 / 9600 (48,128 against 48,000); by position the audio
after join 1 sits 128 samples (2.7 ms) late against the video and after join 2 at 0. Bound: under one packet per
join. Whole-packet entries did not make it clean (47,744 against 48,128). Layout P changes video tables only.

## 9. Limits of this note
- Counted play-through runs exist for the fixture and s02_odd only, both 25 fps with 2 B-frames. Rule 6 and every
  30 fps or 24 fps source (crew_cif, r_mov, a03, a01) have ffmpeg and seek numbers and no counted play-through: the
  probe's own source control lacks slots there, cause not known (review 261126-212006).
- JPR and the other join layouts are moov patches of a 9.11 output (`layout.py patch`), which is not how the build
  would write them; 9.11's invariant was not recomputed on a JPR file. PR was measured on 5 joins of 3 sources.
- After a play-through Chromium's `duration` is longer than the edits' sum for every variant (research note;
  2.08 to 2.44 s on the 1 s fixture; 2.96 s on the 0.8 s s02_odd skip lists, B included; 1.2 to 1.4 s on its joins).
- The probe: `requestVideoFrameCallback` at 0.25x; a counted run needs a clean source control in the same browser.
  `run5.sh` as first run played 10 void runs on r_mov before stopping; the scripts now stop at 5 voids.
- Chromium's source was read on `main`, not at the revision of build 1247. One host, one build, software decode.
- `layout.py` is a spike: track kinds by `hdlr`, video `mdhd` version 0, `stts`/`ctts` rewritten whole.

## 10. Reproduction
```
W=<work directory>; S=$W/scratch/<job>; R=<repo>; PY="$W/venv/bin/python -I"; L="$PY $R/spikes/t5-layout/layout.py $R"
export PLAYWRIGHT_BROWSERS_PATH=<browsers of npx playwright install> PWC=<playwright-core of npx playwright>
cd $S   # holds src.mp4, J.mp4, pw-blank.html copied from $W/scratch/261126-200506-idrcut
for m in B D P Pdup Q; do $L skip src.mp4 s$m.mp4 0-9,33-42,60-64 $m; done      # sB, sD = the research's B, D byte for byte
$L patch J.mp4 JQ.mp4 Q
$PY $R/spikes/t5-layout/meas.py src.mp4 0-9,33-42,60-64 25 $S/m1.json sB.mp4 sD.mp4 sP.mp4 sPdup.mp4 sQ.mp4 J.mp4 JQ.mp4
node $R/harness/chromium-video/pw-join.cjs $S/m1.cj.json $S/m1.co.json; $PY $R/spikes/t5-layout/sum.py seeks m1.co.json
for i in 1 2 3 4 5 6; do node $R/spikes/t5-layout/play3.cjs $S p3-$i.json 0.25 src sB sD sP sPdup sQ J JQ; done
$PY $R/spikes/t5-layout/sum.py play 0-9,33-42,60-64 'p3-*.json'
$R/spikes/t5-layout/run2.sh $S     # first job: JP (fixture), a03 join J and JP (-> r3.sum, m3.*, a03/m.*)
$R/spikes/t5-layout/run3.sh $S     # first job: crew_cif skip list B, D, P, Ps (-> crew/m.out, m.seeks, p3.sum)
$R/spikes/t5-layout/run4.sh $S     # s02_odd: skip lists a* (P) and b* (Ps), joins J, JP, nJ, nJP, nJPK, nJPL, nJPE (-> s02/m-*.out, m-*.seeks, p3-{a,b,j,n}.sum)
$R/spikes/t5-layout/run6.sh $S     # after run4: JPR on s02_odd (kJ*, JPR, nJPR), the fixture (JP, JPR, JP3, JP34, JPdup0) and a03 (-> s02/m-k.*, m-j6.*, m-n6.*, k3-*.sum, m6.*, f3.sum, a03/m6.*)
$R/spikes/t5-layout/run5.sh $S     # r_mov skip list B, D, P (-> r6/m.out, m.seeks, p3.sum: every run void)
(cd r6; $PY $R/spikes/t5-layout/sum.py playl 0-8,30-41 'p3-[1-5].json'); (cd crew; $PY $R/spikes/t5-layout/sum.py playl 0-8,130-141 'p3-*.json')
```
One browser run at a time: run4, run6 and run5 in sequence (each runs its own ffmpeg and seek measurements beside
its play-throughs, as run2 does). Every file a table row rests on is built by these commands from the committed
`spikes/t5-layout/`; the a01 rows are the first job's commands with `0-9,40-52,70-79` (its outputs in `a01/`), and
the first job's a03 0.5x runs are `FPS=30 play3.cjs $S/a03 h3-$i.json 0.5 src J JP` with `sum.py playl`. The first
note's JPdup and two "P without room" files, which the committed builder did not rebuild, are replaced by `JPdup0`,
`JP3` and `JP34` (section 2). `JP.mp4` of `run6.sh` is byte for byte the first job's (author-run `cmp`).
Existing-tool search: the research note's section (a) stands (no tool found writes these sample tables; MP4Box
would write only the `elst`); this job looked in the repository for a runner of these measurements (`run2.sh`,
`run3.sh` only) and extended those.

## 11. Ranges served by the same keyframe (T10 design)
Task T10, jobs 261128-140506, 261128-145507 and 261128-171725-idrcut. Every number here is author-run: the computes
`spikes/t5-layout/run7.sh` (layouts B, C, T; tag t10-261128-140506-idrcut) and `spikes/t5-layout/run8.sh` (B, R; tag
t10-261128-145507-idrcut), both run alone on the Mac host, ffmpeg n9.0.2 software decode and the headless Chromium of
`harness/chromium-video`. Sections 1 to 10 are unchanged; this section replaces nothing in section 6 but its open end.

Status of the numbers (wording amendment, job 261129-060600-idrcut; no number changed, no layout built). The design
checks 261128-192010, 261129-033516 and 261129-055554-idrcut rebuilt the 70 measured files byte-identical (70/70) and
reproduced every ffmpeg frames / times / `-ss` line and every Chromium seek line (140/140). They could **not** run the
Chromium play-through on the Mac: the source control alone was void in 105 of 144 probe runs in check
261129-055554-idrcut (s02 0.5x 36/36, s02 0.25x 33/36, fx 0.5x 31/36, fx 0.25x 1/36; 40 of 48 in 261129-033516), so
they counted no run. **Every play-through column, count and fault below ("play", "B play", "R play", "R's
play-through fault") is author-run only and not reproduced by a check on the Mac**; it is on the Mac sign-off list
(review 261129-060057-idrcut).

### Source lines (FFmpeg n9.0.2 `libavformat/mov.c`, md5 95691c7e725818e0870b2765ea114375, fetched 2026-11-28)
What `mov_fix_index` does when two edit entries start from one keyframe:
1. Each entry searches the OLD index afresh, backwards to "a key frame with PTS <= timestamp_pts":
   `if ((e_old[*index].timestamp + tts_data[*tts_index].offset) <= timestamp_pts && (e_old[*index].flags & AVINDEX_KEYFRAME)) { break; }`,
   then `current = e_old + index;` and `for (; current < e_old_end; current++, index++) {`. Entry 2's pass starts at
   entry 1's keyframe K when no nearer sample is a keyframe.
2. Each pass appends what it walks: `if (add_index_entry(st, current->pos, edit_list_dts_counter, current->size, current->min_distance, flags) == -1) {`
   (`add_index_entry` appends: `index = sti->nb_index_entries++;`). The shared samples K .. s-1 are in the new index
   twice, same `pos`; pass 2's copies outside entry 2 get `flags |= AVINDEX_DISCARD_FRAME;`.
3. A pass ends only at "found first key frame after edit entry completion" (with `ctts`, one keyframe later:
   `found_keyframe_after_edit = 1; continue;`). On a one-keyframe file pass 1 walks to the end of the file with
   `edit_list_dts_counter = edit_list_dts_counter + frame_duration;`, i.e. index times past entry 1's end.
4. Pass 2's samples before its first in-edit sample are dated back by their own durations (`fix_index_entry_timestamps`:
   `end_ts -= frame_duration_buffer[frame_duration_buffer_size - 1 - i];`), from the file's `stts`
   (`frame_duration = (current + 1 < e_old_end) ? ((current + 1)->timestamp - current->timestamp) : edit_list_duration;`).
5. `mov_seek_stream` searches these decode times (`av_index_search_timestamp(st, timestamp, flags)`), so with items 3
   and 4 the index is not monotonic and a seek into range 1 can land on pass 2's copy of K.
Consequence: one sample has one `stts` duration but two passes need two different times for it. Real durations put
pass 2's copy of K at range 1's own times (seeks into range 1 show range 2's first frame); one-tick durations break
pass 1's own times. A layout that lists each sample once cannot satisfy both.

### Layouts measured (`spikes/t5-layout/layout.py ... skip SRC OUT RANGES <mode>`; L = earlier range's last decoded sample)
- **B**: control (9.8 placement only; T5's measured control "plays right, seeks wrong").
- **C** (the candidate section 6 names): rules 2-4 of P applied only from h = L+1 to s-1, one tick apart; the earlier
  range's samples as they are.
- **T**: every sample K .. s-1 one tick apart in decode time, shared shown samples included, composition kept (rule 6).
- **R** (rule): for each later range whose keyframe is shared, the sample table lists K .. s-1 a **second time** as new
  `stsz`/`stco` entries pointing at the source's own bytes (mdat byte for byte the source's), placed in decode order
  just before s and laid as P (one tick apart before s, composed per rules 3 and 4); the earlier range's samples keep
  their times; `stss` renumbered (the copy of K is a sync sample, so pass 1 ends there); `stsc` one sample per chunk.
  Refuses co64, sdtp, sbgp, sgpd, stps in the video stbl (none present on either source).

Shapes (all later ranges `same_keyframe: true` by `layout.py ... info`): fixture (fx, GOP 25, 2 B-frames, 25 fps) and
s02_odd_718x402_sar (keyframes 0 and 49). Later range in the earlier range's GOP: every shape. Reorder across the
skip (a hidden sample decoded before L): g1, q1, g3, g4, h1, k1, h3, h4; without: g2, q2, q3, h2, k2, h5 (h5: P-only
stretch, no reordering at all). Three ranges in one GOP: g3, q3, h3. Keyframe inside the earlier range: g4 (25), h4
(49; goes past 48 by necessity). First range past frame 0: q1, q2, q3, g4, k1, k2, h4, h5.

### Tables
Wrong of kept slots: ff = ffmpeg `-ss` to every kept slot; cr = Chromium seek to every kept slot (ff and cr reproduced
by the checks, 140/140); play = counted play-through runs right of 5, at 0.5x / 0.25x (void rule: a run is void when
the source control in it is not clean), **author-run, not reproduced by a check on the Mac** (see the status above).
"-> r2" = wrong seeks show a frame of another range (the B shape). ffmpeg frames and slots: B wrong (not the kept
frames in order at slots 0..N-1) in g4, q1, q2, q3, h1, h2, h3, h5; C and T as run7; R right in all 14.

run7 (B, C, T; author-run voids: fx 0.5x 0 void, 0.25x 1 void; s02 1 void at each rate):

| shape | B ff / cr / play (author-run) | C ff / cr / play (author-run) | T ff / cr / play (author-run) |
|---|---|---|---|
| fx g1 0-9,15-20 | 10/16, 10/16 -> r2, 5 5 | 10/16 -> r2, 10/16, 0 0 | 16/16, 16/16, 0 0 |
| fx q1 26-35,41-46 | 15/16, 15/16, 0 0 | 10/16 -> r2, 10/16, 0 0 | 5/16, 7/16, 0 0 |
| fx g2 0-8,15-20 | 9/15, 9/15, 5 5 | 9/15 -> r2, 9/15, 5 5 | 15/15, 15/15, 0 0 |
| fx q2 26-34,41-46 | 14/15, 14/15, 0 0 | 9/15 -> r2, 9/15, 5 5 | 5/15, 7/15, 0 0 |
| fx g3 0-5,9-13,18-23 | 10/17, 11/17, 5 5 | 10/17 -> next, 11/17, 5 5 | 17/17, 17/17, 0 0 |
| fx q3 27-31,35-39,43-47 | 15/15, 14/15, 0 0 | 9/15 -> next, 10/15, 5 5 | 8/15, 13/15, 0 0 |
| fx g4 20-30,36-42 | 9/18, 10/18, 0 0 | 9/18 -> r2, 10/18, 5 5 | 0/18, 6/18 (slot 4 shown), 5 5 |
| s02 h1 0-9,15-20 | 16/16, 16/16, 0 0 | 10/16 -> r2, 10/16, 0 0 | 16/16, 16/16, 0 0 |
| s02 k1 3-9,15-20 | 7/13, 7/13, 5 5 | 7/13 -> r2, 7/13, 0 0 | 13/13, 13/13, 0 0 |
| s02 h2 0-8,15-20 | 15/15, 15/15, 0 0 | 9/15 -> r2, 9/15, 0 0 | 15/15, 15/15, 0 0 |
| s02 k2 3-8,15-20 | 6/12, 6/12, 5 5 | 6/12 -> r2, 6/12, 0 0 | 12/12, 12/12, 0 0 |
| s02 h3 0-5,10-14,20-26 | 18/18, 18/18, 0 0 | 10/18 -> next, 11/18, 0 0 | 18/18, 18/18, 0 0 |
| s02 h4 44-54,58-64 | 4/18, 5/18, 5 5 | 4/18 -> r2, 5/18, 5 5 | 0/18, 9/18 (slot 4 shown), 5 5 |
| s02 h5 30-36,40-45 | 13/13, 12/13, 0 0 | 7/13 -> r2, 7/13, 5 5 | 13/13, 13/13, 0 0 |

run8 (B control, R; author-run voids: fx: 0 void at both rates; s02 0.5x: 1 void, 5 counted; s02 0.25x: 5 void of 5, **no counted
runs**, so s02 has no 0.25x row):

| shape | B ff / cr | B play 0.5x / 0.25x (author-run) | R ff / cr | R play 0.5x / 0.25x (author-run) | R's play-through fault (Chromium, author-run) |
|---|---|---|---|---|---|
| fx g1 | 10/16, 10/16 -> r2 | 5 / 5 | 0/16, 0/16 | 5 / 4 | 0.25x: frame 19 missing in 1 run |
| fx q1 | 15/16, 15/16 | 0 / 0 | 0/16, 0/16 | 5 / 2 | 0.25x: frame 44 missing in 3 runs |
| fx g2 | 9/15, 9/15 -> r2 | 5 / 5 | 0/15, 0/15 | 1 / 4 | 18, 19 missing; frame 0 shown at slot 14 |
| fx q2 | 14/15, 14/15 | 0 / 0 | 0/15, 0/15 | 5 / 0 | 0.25x: frame 44 or 45 missing in every run |
| fx g3 | 10/17, 11/17 | 5 / 5 | 0/17, 0/17 | 0 / 0 | 11 and 18-23 missing; frame 0 (the copy of K) shown at slots 8 and 17 |
| fx q3 | 15/15, 14/15 | 0 / 0 | 0/15, 0/15 | 0 / 0 | 35, 44-47 missing; frame 25 (copy of K) shown at slot 12 or 16 |
| fx g4 | 9/18, 10/18 | 0 / 0 | 0/18, 0/18 | 5 / 5 | none |
| s02 h1 | 16/16, 16/16 | 0 / - | 0/16, 0/16 | 0 / - | 18 missing, frame 13 shown at slot 13 |
| s02 k1 | 7/13, 7/13 | 5 / - | 0/13, 0/13 | 0 / - | 15, 18 missing; frame 13 shown at slot 10 |
| s02 h2 | 15/15, 15/15 | 0 / - | 0/15, 0/15 | 0 / - | 16, 18, 19 missing; frame 13 shown at slot 13 |
| s02 k2 | 6/12, 6/12 | 5 / - | 0/12, 0/12 | 0 / - | 7, 15, 19 missing; frame 13 shown at slot 10 |
| s02 h3 | 18/18, 18/18 | 0 / - | 0/18, 0/18 | 0 / - | 22, 23 missing; frames 17, 18 shown at slots 13, 14 |
| s02 h4 | 4/18, 5/18 | 5 / - | 0/18, **1/18 (slot 11 shows slot 10: range 1's last)** | 0 / - | 58, 60 missing; frame 49 (copy of K) shown at slot 13 |
| s02 h5 | 13/13, 12/13 | 0 / - | 0/13, 0/13 | 4 / - | frame 0 shown at slot 6 in 1 run |

Readings:
- C seeks into the next range in all 14 shapes (B shape); T is wrong in ffmpeg except where the keyframe lies inside
  range 1, and there Chromium shows slot 4 for 6 and 9 slots. Neither is (a) or (b).
- R is right in ffmpeg (frames, times, `-ss`) on all 14 shapes and in Chromium seeks on 13 of 14; the one wrong seek
  (h4 slot 11) shows range 1's last frame, i.e. another range. In Chromium play-through (author-run, not reproduced
  by a check on the Mac) R is right in every counted run on 4 of 14
  shapes at 0.5x (fx g1, q1, q2, g4) and on 1 of the 7 fixture shapes at 0.25x (fx g4); on s02 no shape plays right
  in all 5 runs (h5: 4 of 5). Pictures in the fault column are "frame f shown at slot n" (sum.py's
  `other_slot_picture`, slot as media time in frames). Its faults, as observed, are later-range frames never presented and pictures of
  the pre-roll (the second copy of K, or a shared sample) presented in a kept slot. That the renderer shows or drops
  the samples the index marks as discard is **not established**: it is one reading of these author-run pictures,
  not traced in Chromium's source and not measured by ffmpeg's frames or by any seek.
- Controls: B seeks wrong in every shape (into the later range where range 1 starts at its keyframe), as recorded
  (reproduced by the checks, 14/14). In the author-run play-through B does not play right on the shapes whose first range starts past frame 0 on the fixture (q1, q2, q3, g4), nor on
  s02 h1, h2, h3, h5; it plays right on fx g1, g2, g3 and s02 k1, k2, h4. The source control was clean in every
  author-run counted run (void rule); s02 at 0.25x gave 5 voids of 5 in run8 (1 of 6 in run7), cause not
  investigated. On the checks' Mac runs the source control was void in 105 of 144 probe runs (check
  261129-055554-idrcut), so no play-through count here has a checked counterpart.

### Decision: (c), the refusal stays
No measured layout is right in all four measurements, and none qualifies for (b). The decision rests first on the
numbers the checks reproduced (ffmpeg frames, times and `-ss`, Chromium seeks; 140/140 lines, 70/70 files):
- **C**: `-ss` lands in another range in 14 of 14 shapes (the B shape), so it is (c), not (b).
- **T**: ffmpeg frames wrong in 12 of 14 shapes; on the other two (fx g4, s02 h4, keyframe inside range 1) Chromium
  seeks show slot 4 for 6 and 9 slots.
- **R**: right in ffmpeg on 14 of 14, but its Chromium seek on s02 h4 slot 11 shows slot 10, range 1's last frame:
  a wrong seek in another range, which (b) excludes.
- **B** (control): seeks wrong in 14 of 14.

Author-run support only (not reproduced by a check on the Mac, see the status at the top of this section): R plays
wrong in Chromium on 10 of 14 shapes at 0.5x (later-range frames missing and pre-roll pictures shown, including the
three-range shapes, the no-reorder shapes and the shapes past frame 0). The decision does not depend on it.

The tool keeps T5's refusal for a later range served by an earlier range's keyframe, and `--ranges` stays the tool's
answer for that cut. What would reopen it: a variant of R whose Chromium seeks stay in range on s02 h4, measured on
the same 14 shapes, together with a Chromium play-through that can be counted on the Mac (source control clean) and
the Chromium cause of R's author-run play-through fault (read its demuxer's handling of `AVINDEX_DISCARD_FRAME`
entries that share `pos` and of one-tick pre-roll timestamps after a shown copy; not established here).

### Prior art (where else I looked)
The research note's section (a) (no tool writes these sample tables); this repository (`grep` for same/shared
keyframe: only T5's and T11's reports, README and CHANGELOG, i.e. the refusal); web searches 2026-11-28 on multi-entry
edit lists over one GOP and on duplicate sample references in `stco` (Apple's QuickTime edit-list and chunk-offset
pages, Mozilla bug 1140965, FFmpeg trac 9304, FFmpeg-devel threads of 2025-06 and 2025-07, LosslessCut, mp4ra,
the mp4-edit and mp4ameta crates, Cobalt's mp4_map.cc). None lays two entries served by one keyframe; LosslessCut
re-encodes the start, as `--ranges` does. Details in `run/reports/T10-design-author-261128-140506.md` and `-145507.md`.

### Reproduction
`bash spikes/t5-layout/run7.sh OUT` and `bash spikes/t5-layout/run8.sh OUT` (one browser run at a time; each writes
`OUT/{fx,s02}/` and `OUT/summary.txt`; the shapes and ranges are in the scripts' headers). Single file:
`$PY $R/spikes/t5-layout/layout.py $R skip src.mp4 g1R.mp4 0-9,15-20 R`, then `meas.py`, `pw-join.cjs`, `play3.cjs`,
`sum.py` as in section 10.
