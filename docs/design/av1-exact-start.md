# AV1 exact start: design (T8, phase `design`)

Author notes, jobs 261127-095508-idrcut and 261127-120007-idrcut (attempt 1) and 261127-163008-idrcut and
261128-140509-idrcut (attempt 2: the sequence header in every sync sample, section 4; the citation rows and the
uncited statements that check 261127-121007-idrcut listed) and 261128-172848-idrcut (attempt 3: text only, the
row C32 and the uncited statements and contradictions that check 261128-141510-idrcut listed; no number and no
file under `spikes/av1/` changed). Every number here is author-run.
The sweep over the file set is a compute (`spikes/av1/sweep_tiers.sh`); the numbers in this text are from its
second run, tag t8-261127-163008-idrcut, with the sequence header change in, and are in "Sweep". The quick runs
made before the first run are in "Quick runs".

How to read the keys: a sentence about the codec, a decoder or an encoder carries a key `[C..]`; the last section,
"Citations", has one row per key with the libaom v3.12.1 file and upstream lines that carry the whole statement
(read with `git -C $W/scratch/t8-aom-a798e253/aom show v3.12.1:<file>`; that checkout carries the spike's patch, so
its working files have other line numbers), and the specification section beside it. A specification section cited
without a libaom place carries the quoted sentence. A sentence about what the prototype does or what a run
measured is worded as such, with its count, and has no key.

## What is decided, in short

1. A cut point is a display frame: the n-th shown frame of the source. Every display frame can be named, the
   ones shown by a `show_existing_frame` header included.
2. Three tiers. Tier 1 (the spike's start) is kept, but on stock encodes it starts almost nowhere: in the sweep,
   on the nine default encodes that have ref-frame MVs, at 16 of 1604 display frames that are not key frames
   (the frame after each key frame, and no other). Tier 3 (lossless shown key frames up to the next key frame or
   the end, then a plain copy) serves the other 1588 and is exact in all 155 tier 3 cuts of the sweep. Tier 2
   exists but the plan chose it at no display frame of any of the 18 files.
3. Hidden inter frames with the real motion field: **not attempted** in code. The reading of 7.19 says the
   premise holds (section 5); the cost is an inter-frame writer, estimated there.
4. The patched libaom decoder is an optional helper. Without it the tool does tier 3 only. The prototype's
   tier 3 takes from the source its decoded pictures, its sequence header and its bytes from key frame K on.
5. Containers: demux to OBUs, cut, mux back with the source's times; the output's first sample is a sequence
   header and the shown key frame, tier 1's hidden frames ride in the second sample, and every sample the
   output marks sync holds the source's sequence header (section 4).
6. Costs: the output is large. A tier 3 cut adds one lossless frame per display frame up to the next key frame.

## Search for what already exists (before the code of this phase)

- The repository: `grep -rIl -i av1` over the tree finds only `spikes/av1/`, `harness/t8check.py` and the run's
  notes and reports. No other AV1 code. `spikes/av1/cut.py` already has the sequence-header parse, the lossless
  frame re-serialisation and the hiding of a shown frame; `tiers.py` imports them.
- T7's `docs/design/vp9-exact-start.md` and `spikes/vp9/vp9tiers.py`: the tier and report shapes are taken from
  there. Its state-source result (headers only) is a VP9 result and is decided afresh in section 3.
- ffmpeg in the work area (`ffmpeg -bsfs`): `trace_headers`, `av1_frame_split`, `av1_frame_merge`,
  `av1_metadata`. Not used in the prototype.
- Web search, 2026-11-27, "AV1 frame-accurate cut without full re-encode smart cut lossless OBU keyframe tool":
  smartcut (github.com/skeskinen/smartcut; lists an AV1 smart-cut test; by its description it re-encodes around
  the cut points with an encoder), SolveigMM Video Splitter (commercial, "AV1 smart rendering"), an ffmpeg-devel
  thread of 2024-2025 asking for the feature. None describes a start whose decoded frames are bit-identical to
  the source's; none re-codes tile data against other tables.
- Web search, 2026-11-27, "python AV1 OBU parser frame header uncompressed_header library": no Python library;
  Rust `av1-obu-parser` (alpha), GStreamer's `GstCodecParsers` AV1 parser (C, Python bindings through
  PyGObject), ffmpeg's `cbs_av1`, libaom's `tools/obu_parser.cc`. The prototype needs the reference fields of a
  frame header; `tiers.py` reads them in about 30 lines and compares them with the helper's log on every frame.
- Web search, 2026-11-27, "libaom OR SVT-AV1 encoder force motion vectors block modes external partition API":
  libaom has an external partition interface whose whole-tree mode lets a caller give the partition tree of a
  superblock [C33]; nothing found that lets a caller give block modes, reference labels or vectors, in libaom or
  SVT-AV1. So item (3) has a partial solve for the partition only.
- A real-world AV1 file: `ffprobe` over every file in `$W/media` and `$W/media/src` (208 files) reports no
  stream with codec `av1`. The same probe names `h264` on those files, so the empty result is a result. No
  real-world file is in the set.

## 1. Cut points are display frames

Where scalability is not used, a temporal unit shows exactly one frame and the first frame of a stream is a shown
key frame [C1]. The prototype numbers display frames by temporal unit: display frame n is temporal unit n.
`tiers.py` asserts one shown frame per unit on every file it opens; none of the 18 files of the sweep stopped
there. Streams with layers are refused (section 7).

`tiers.py` counts as a unit's shown frame either a frame OBU whose header has `show_frame` = 1 or a
`show_existing_frame` header. Such a header carries a 3-bit slot number and shows the picture that slot holds [C2]; the slot's
frame must have been written showable [C3] [C6]; showing a frame that is not a key frame changes no slot [C4].

What `tiers.py` measured on the files of the quick runs: 100 of 240 temporal units of the stock libaom encode of
crew, 119 of 240 of the SVT-AV1 one made without ref-frame MVs, and 13 of 40, 10 of 24, 6 of 24 and 4 of 12 on
four short encodes are a lone `show_existing_frame` header with no frame OBU.

Decision: both kinds are cut points, by the same number n. For tier 2 and tier 3 the kind does not matter: the
frame at the cut is a new lossless key frame made from the source's decoded picture n. For tier 1 the source's
own showing of n is taken away, in one of three ways, all in `tiers.py` `tier1`:

- the unit of n has frame OBUs and shows by `show_frame`: the shown frame is re-serialised hidden and showable
  (the spike's way, 40 of 40 there);
- the unit of n has frame OBUs and shows by a `show_existing_frame` header: that header is left out;
- the unit of n is a lone `show_existing_frame` header: the whole unit is left out, and the state for the
  prefix is taken before the first frame OBU after it. This relies on the header changing no slot, which holds
  where the frame it shows is not a key frame [C4]; for one that is, see the next paragraph but one.

In all three `tier1` leaves out the temporal delimiter OBU that opens unit n+1, so the output has no delimiter
between the hidden frames and the source's OBUs of display frame n+1.

A `show_existing_frame` header that shows a KEY frame is different: it resets the decoder and refreshes every
slot [C5]. The prototype does not treat it as a key frame start, and its plan does not bar tier 1 there:
`tiers.py` marks a display frame as a key frame only for a frame OBU, so at such a display frame the plan may
choose tier 1, and the lone-header path above would then rest on a premise that does not hold [C5]. None of the
files has such a header, so the path never ran there. The build bars tier 1 at such a display frame (tier 3
remains).

A shown key frame refreshes all eight slots [C7] and names no primary reference [C29]. At a display frame that
is a shown key frame (a frame OBU) the design's output is the source's bytes from that temporal unit on; the
prototype reports it as `copy` and makes no cut there.

## 2. Reach: three tiers

### What a copied frame takes from before the cut

Per slot a decoder holds the picture, the frame's order hint and its references' order hints [C19], the saved
motion field [C16], the probability tables [C20], the segmentation map and features [C22], the loop-filter
deltas [C23], the global-motion parameters [C24] and the film-grain parameters [C31]. A frame takes the
tables, the segmentation, the loop-filter deltas and the global-motion base from ONE slot, its primary
reference, or takes defaults when it names none [C20] [C21] [C29]. A frame whose film-grain parameters are not coded in its header loads them from the slot
`film_grain_params_ref_idx` names [C31]; tier 1 refuses film grain (section 7), so the plan does not follow
that slot.

The motion field is taken another way. A frame with `use_ref_frame_mvs` = 1 [C9] projects saved fields before
its blocks are read [C10]. Which slots it projects from, exactly [C11]:

- at most three projections count against a budget of `MFMV_STACK_SIZE` = 3;
- LAST first, unless LAST's saved ALTREF order hint equals this frame's GOLDEN order hint; the budget is spent
  for LAST either way;
- then BWDREF, then ALTREF2, each only if its order hint is after this frame's; the budget is spent only when
  the projection returns 1;
- then ALTREF, if its order hint is after this frame's and budget is left;
- then LAST2, if budget is left.

A projection returns 0 and does nothing when the slot's frame was a key or intra-only frame, or has another
size in 8x8 units [C12]. Otherwise it reads the slot's order hint, its saved reference order hints and its saved
field of reference labels and vectors, and nothing else [C13]; an entry is used only when the distances are
within `MAX_FRAME_DISTANCE` [C14]. The projected field is read in one place, the temporal vector candidate [C15].

So an intra stand-in in a slot differs from an inter original in the projection itself, and also in the budget:
a BWDREF, ALTREF2 or ALTREF projection that exits does not spend the budget, so a later slot may be projected
where the source did not project it [C11] [C12].

### Tier 1: the spike's start, where it is right

The prefix is a shown lossless key frame holding picture n, then a hidden lossless intra-only frame per slot
picture; the source's frames follow, their tile data re-coded against the known tables where needed. A lossless
frame here is one with `base_q_idx` 0 and no delta, which libaom's decoder and encoder treat as lossless [C25].
An intra-only frame may not refresh all eight slots [C8], so a picture held by all eight is written twice; a
shown key frame refreshes all eight [C7].

The rule `tiers.py` applies (`tier1_reasons`), over the copied frames from the cut to the next shown key frame:
tier 1 can start at n unless one of them

- has `use_ref_frame_mvs` = 1 and names, as LAST or LAST2, or as BWDREF, ALTREF2 or ALTREF with an order hint
  after its own, a slot that was last written BEFORE the cut by an inter frame. (A slot written before the cut by
  a key or intra-only frame is no problem: the source's projection exits there too [C12], and the stand-in is
  intra as well.) The rule ignores the budget and the LAST overlay test, so it refuses a superset of the frames
  that really project;
- codes global-motion parameters against a primary reference written before the cut whose frame had global
  motion [C24];
- uses segmentation, film grain or more than one tile (the spike's refusals, unchanged).

Measured in the sweep (table A): on each of the nine default encodes that have ref-frame MVs (four libaom and
three SVT-AV1 of the spike's set, the libaom 2-pass and the SVT-AV1 `-g 60` ones) the rule lets tier 1 start at
exactly one display frame per key frame, the frame after it: 16 of 1604 display frames that are not key frames.
On the four files without ref-frame MVs it can start at every display frame but the key frame and the last
(88 of 89, 238 of 239, 238 of 239, 88 of 89). Where the rule refuses and tier 1 is made anyway (`--force-tier
1` on `crew_aom`, `a01_svt`, `kf_svt`): 0 of 22 exact; 20 of the 22 give 1 right frame in both decoders and the
other two give 1 or 2; libaom's message is "Failed to decode tile data" in 22 of 22 and libdav1d's is "Error
parsing frame header" in 13 of 22. Where the rule allows it: 53 of 53 tier 1 cuts of the sweep exact, and the 6 forced cuts at frames
the plan allows as well.

On a stock encode nearly every frame has `use_ref_frame_mvs` = 1 (table A, by the helper's log: 247 of 248 frame OBUs on
`crew_aom`, 246 of 249 on `buck_aom`, 239 of 240 on `buck_svt`, 236 of 240 on `kf_svt`). libaom's encoder turns the flag on by default [C26].
So tier 1 as it is serves the frames right after a key frame and little else.

### Tier 2: lossless shown frames up to the next frame tier 1 can start

Display frames n to m-1 are written as shown lossless key frames, one temporal unit each, then tier 1 starts at
m. `tiers.py` builds it as `keys(n,
m)` followed by the whole tier 1 output at m.

The tier is chosen per cut by the number of lossless frames it writes (tier 1: 1 + the hidden frames; tier 2:
m - n + 1 + the hidden frames; tier 3: K - n, K the next shown key frame or the end); the smallest wins, ties go
to tier 3 and then tier 1. On a stock encode tier 1 can start only right after a key frame, and from any later n
the next such m lies behind the next key frame, where tier 3 is cheaper. So the plan chose tier 2 at no display
frame of any of the 18 files of the sweep (table A). It was made by force (`--force-tier 2`, m = the first frame
at least two on that tier 1 can start) on `crew_aomx` and `buck_svtx`, made without ref-frame MVs: 22 of 22
exact, 15 of them at `show_existing_frame` cut points, and the control with the tile data not re-coded differs in
22 of 22.

Correction to the plan taken from T7: for AV1 tier 2 is not the tier that carries stock encodes. It stays in the
design because it costs nothing beyond tiers 1 and 3 and serves streams whose ref-frame MVs stop part-way.

### Tier 3: lossless shown frames to the next key frame or the end, then a copy

Display frames n to K-1 are shown lossless key frames; from the source's key frame K on, the bytes are copied.
With no later key frame every remaining display frame is a lossless key frame.

The prototype's tier 3 takes two things from the source besides the copied bytes: the decoded pictures (ffmpeg
libdav1d) and the sequence header. The copied part starts at a shown key frame, which refreshes all eight slots
[C7] and names no primary reference [C29]. How the prototype writes the lossless frames under the SOURCE's
sequence header (`tiers.py` `lossless`, `cut.py` `hidden_frame`):

- it makes the lossless encode (stock libaom through ffmpeg, `lossless=1`, all key frames, one tile) with the
  source's superblock size, filter-intra and intra-edge switches, and compares those three, the profile and the
  frame size between the encode's sequence header and the source's; it refuses the cut if one differs;
- `hidden_frame` re-serialises each frame header. What it writes itself, each field only where the frame header
  syntax reads it under the source's sequence header and in the width that header sets [C38]:
  `allow_screen_content_tools` (where the source's header fixes it and the lossless frame has the other value,
  the cut is refused); the integer-MV bit as 0; `frame_size_override_flag` 0; the order hint; `use_superres` 0;
  `render_and_frame_size_different` 0; `allow_intrabc` as the encode had it; `disable_frame_end_update_cdf` 1.
  Every later header bit is copied from the encode's frame as it is, and the prototype compares no
  sequence-header field beyond those of the first point; a difference would show in the md5 comparison, and none
  showed in the 155 tier 3 cuts of the sweep;
- under a sequence header with film grain a shown or showable frame's header ends with film-grain parameters
  [C31]; the prototype appends `apply_grain` = 0 and encodes the pictures ffmpeg libdav1d gives for the source.
  Measured on the film-grain file `grain_svt`: 12 of 12 tier 3 cuts exact in both decoders;
- the prototype encodes 8-bit 4:2:0 only and refuses other sources whole; a build passes the source's pixel
  format to the lossless encode.

Measured in the sweep: tier 3 exact in 155 of 155 cuts over 17 files, 98 of them at `show_existing_frame` cut
points; 36 of the 155 are on the film-grain SVT-AV1 encode, the segmentation (`aq-mode 1`) libaom encode and the
four-tile libaom encode (12 each), where tier 1 can start nowhere. The 10-bit encode was refused whole by the
prototype (the fourth point above), so high bit depth under tier 3 is designed, not measured.

### Reach on the stock encodes

Table A in "Sweep" has, per file, the display frames per tier and the count tier 1 can start. In sum, over the
ten default encodes (the 8 of the spike's set and the two new `-g 60` ones), 1693 display frames that are not key
frames: tier 1 serves 96, tier 2 none, tier 3 1597, none refused. 80 of the 96 are on `n05_svt`, the one default
encode whose frames have `use_ref_frame_mvs` = 0 (0 of 90 by the helper's log); on the other nine tier 1 serves
16 of 1604. On the three files tier 1 refuses whole (four tiles, film grain, segmentation) tier 3 serves all 325
display frames that are not key frames.

## 3. The state source: an optional helper

The prototype's tier 1 and tier 2 take three things from a decoder: the eight slot pictures at the cut, the tile
data of the copied frames re-coded against other tables, and which frames were re-coded (the log's `nuse_diff`).
The spike gets them from a patched libaom v3.12.1 decoder (`aom-v3.12.1-repack.patch`, five files, about 250 lines of hooks).

T7's answer for VP9 (headers only, no helper) is not taken over: the AV1 prototype's tier 1 re-codes tile data in
the helper (k up to 239 frames in the sweep). What can be had without the helper for AV1: the plan. `tiers.py` reads the reference fields of every frame
header itself (`parse_frame`) and compares type, show, order hint, refresh flags and primary reference with the
helper's log on every frame of every file it opens; a mismatch stops the run, and none stopped. But the plan
also needs, per frame, `use_ref_frame_mvs`, global motion, segmentation, film grain and the tile count, which
the prototype's own parse (`parse_frame`) does not read; it takes them from the helper's log.

Decision:

- **The helper is optional and built from source by the user.** Build steps as `spikes/av1/build.sh`: git, a C
  compiler, cmake and make; clone libaom v3.12.1, apply the patch, build `aomdec` only (generic C target, no
  assembler needed, encoder off). The tool finds the binary by a path option or environment variable.
- **Without the helper the tool does tier 3 at every display frame** and says so in the METHOD line. It does not
  refuse. Tier 3 needs ffmpeg with libdav1d and libaom-av1.
- **One thing the build must add for helper-free tier 3:** the length in bits of each lossless frame's header
  and the size of its tile data. The prototype reads both from the helper's log of the lossless encode
  (`hdr_bits`, `orig`). The build parses the lossless frame's header in Python. Until that is built, the
  prototype's tier 3 still runs the helper on the lossless frames, and "needs no helper" is a design statement, not a measured one.
- Time measured for the helper: one pass over the source for the plan, 0.4 to 8.7 s per file in the sweep
  (table C: 1.3 to 1.9 s on the 150 to 240 frame files of 352x288 and 854x480, 3.5 and 8.7 s on 90 frames of
  1920x1080); one more pass per tier 1 or tier 2 cut. The helper read all 18 sources, the 10-bit, four-tile,
  film-grain and segmentation ones included.

## 4. Containers, times, aspect, colour

The prototype reads and writes Section 5 `.obu`. It remuxes every output with `ffmpeg -c copy` to MP4 and to WebM
and decodes both: in the sweep the MP4 is exact in both decoders and the WebM in libdav1d on 230 of 230 cuts.
That measures that the cut stream survives the
two muxers, not the design below, which is for the build phase.

- **In:** an MP4 sample holds one temporal unit [C34] and so does a Matroska Block [C35]; the build demuxes
  both to temporal units with the source's packet times (PyAV is in the work venv). **Out:** the same container
  kind as the source.
- **Times:** every display frame keeps the source's presentation time and duration, shifted so that display
  frame n starts at 0. Every output temporal unit holds exactly one shown frame, as every source unit does
  [C1], and a sample is a temporal unit [C34] [C35], so the sample count from n equals the source's and the
  times map one to one. The design writes no edit list.
- **Where the hidden frames sit.** Tier 1's first two temporal units are: the shown key frame n; then the
  hidden lossless frames together with the source's frames of display frame n+1. The hidden frames are part of
  the second sample. Tier 2 and 3: each lossless key frame is its own sample.
- **First sample.** The output starts with a sequence header and a shown key frame in all three tiers (measured
  per cut, `starts_with_shown_key_frame`: 230 of 230 in the sweep), which is what the stream rule [C1] and the
  MP4 sync-sample rule [C30] ask.
- **Sync marking: the rule holds for EVERY sample marked sync, not only the first.** In MP4 a sample signalled
  as a sync sample has a shown key frame as its first frame and a sequence header OBU before its first frame
  header [C30]. In Matroska and WebM a SimpleBlock may be marked as a keyframe only if it holds a frame OBU, its
  first frame OBU is a key frame, and it holds a sequence header OBU [C36]. A decoder that starts at such a
  sample after a seek can need the header there: libdav1d's flush drops the sequence header it holds, and a
  frame header that arrives while it holds none is an error [C37].
- **What the prototype does about it (attempt 2).** `tiers.py` `with_seq_headers` walks the finished output and,
  in every temporal unit whose first frame header is a KEY_FRAME with `show_frame` = 1 and which has no sequence
  header before it, puts the source's sequence header OBU in front of that frame header. That covers every
  lossless key frame of a tier 2 or tier 3 head, the first unit of tier 1, and the source's own key frame units
  in the copied part. Per cut it records the count of such units, how many had no sequence header before the
  pass, and how many packets ffmpeg's MP4 and WebM muxers marked key (read back with ffprobe). In tier 1 the
  second sample (the hidden frames with the source's frames of display frame n+1) does not start with a shown
  key frame; the prototype does not count it as a sync unit. `--seq-every 0` gives the attempt 1 output.
- **Attempt 1 broke this rule.** Its `keys` wrote the sequence header before the first lossless key frame only.
  Review-run (review 261127-162007-idrcut, `run/notes/T8.md`): 227 of 228 sync-flagged MP4 samples of the
  `crew_aom` display frame 12 cut had no sequence header, and 87 of 88 of the `a01_aom` display frame 2 cut. The
  check's Chromium probe timed out on 5 of 13 cuts, the five whose seek targets all lay in the lossless run.
- **Quick run of job 261127-163008-idrcut (author-run; one cut, one core; `spikes/av1/seekprobe.py`, headless Chromium).**
  `q_kf_aom` (352x288, 40 display frames, key frames at 0 and 20), display frame 5, tier 3: 15 lossless key
  frames, then the copy from the source's key frame. Before the change: 16 samples marked key, 14 of them without
  a sequence header, in the MP4 and in the WebM; the load frame equals the source's frame 5; each of the 3 seeks
  to targets inside the lossless run (output frames 1, 7, 14) ended in the video element's `error` event after
  4 to 7 ms, `video.error` code 3, message "PIPELINE_ERROR_DECODE: dav1d_send_data() failed with error -22" on
  the sample at the seek target; the 3 seeks into the copied part (output frames 15, 25, 34) ended in `seeked`
  with the source's frame. After the change: 0 of 16 without a sequence header, and 6 of 6 seeks ended in
  `seeked`, within 19 ms, with the source's frame, in the MP4 and in the WebM; exact in libdav1d and libaom-av1
  before and after; the output grew by 182 bytes (13 per lossless frame after the first). So on this cut the
  attempt 1 fault is a decode error at once, not a slow seek; the check's probe listened for `seeked` only and
  reported it as a timeout. The error value -22 is what libdav1d returns from the path of [C37]; whether
  Chromium flushes libdav1d on a seek was not read in its source.
- **The five cuts of the check and three controls, before and after the change (compute t8-261127-163008-idrcut,
  `spikes/av1/compute_attempt2.sh`, `seek-summary.txt`; author-run, headless Chromium, 60 s wait per seek, the
  seek probe alone on the machine).** Cuts: `a01_aom` display frames 2 and 3, `crew_aom` 12, 23 and 31 (tier 3,
  lossless to the end of the stream, so no copied part to seek in); controls `kf_svt` 17 (tier 3 with a copied
  part), `crew_aom` 1 (tier 1), `crew_aomx` 30 (forced tier 2). Each made with `--seq-every 0` (before) and with
  the change (after), in MP4 and in WebM; seek targets the first, middle and last output frame of the lossless
  run, and in the copied or tier 1 part where the cut has one. The load frame equals the source's frame n in all
  32 loads. The five cuts, before: 824 of 829 key-marked samples without a sequence header, in the MP4 and in
  the WebM; 15 of 15 seeks per container (all inside the lossless run) ended in the `error` event within 2 to
  27 ms, `video.error` code 3, "PIPELINE_ERROR_DECODE: dav1d_send_data() failed with error -22". After: 0 of 829
  without; 15 of 15 seeks per container ended in `seeked` within 6 to 39 ms with the source's frame. Controls,
  before: 43 of 50 key-marked samples without a sequence header; the 4 seeks per container inside a lossless
  run (`kf_svt` 17 three, `crew_aomx` 30 one) ended in `error` within 2 to 17 ms, the 9 in a copied or tier 1
  part in `seeked` within 23 to 284 ms with the source's frame; `crew_aom` 1 (tier 1, one key-marked sample,
  which had its sequence header) passed before as after. After: 0 of 50 without; 13 of 13 seeks per container
  ended in `seeked` within 10 to 155 ms with the source's frame. Totals by the probe's rule (load frame right,
  every seek `seeked` within 20 s and equal to the source): before 1 of 8 cuts in MP4 and 1 of 8 in WebM, after
  8 of 8 in each. The four sources themselves: 30 of 30 seeks `seeked`, largest 149 ms. So the five failures of
  attempt 1's check were decode errors on key-marked samples without a sequence header, and the change cures
  them on these cuts; no seek was slow.
- **The sweep with the change in** (compute t8-261127-163008-idrcut, "Sweep"): over the 230 cuts by the plan and
  forced tier 2, 8729 units start with a shown key frame, 0 of them without a sequence header after the pass
  (8430 had none before it); ffmpeg's MP4 muxer and its WebM muxer marked exactly those 8729 packets key (read
  back with ffprobe), on every file and tier, so the key-packet counts equal the unit counts everywhere.
- **Sequence header:** every sequence header OBU in the prototype's `.obu` output is the source's first one,
  byte for byte (`cut.py` and `tiers.py` write only that OBU as a sequence header), and every frame the tool
  writes is written under it (section 2, tier 3). The prototype writes no MP4 sample entry or WebM CodecPrivate
  of its own: its MP4 and WebM outputs are `ffmpeg -c copy` remuxes of that `.obu`.
- **Display aspect and colour tags:** copied from the source's container.
- Not built or measured in this phase: MP4 and WebM input, the source's times on the output (the `.obu` remux
  gets times from ffmpeg's frame rate guess), audio. These are build-phase work, with T7's container code
  (`spikes/vp9/`, 685 of 685 cuts in its check) as the model.
- **Frames per MP4 sample (version 13.6, added after the build, author-run, 2026-12-04):** AVFoundation's
  AVAssetReader on an Apple M5 Mac (the decode path of Safari and QuickTime; those players not tested) cannot decode
  an AV1 MP4 sample holding 9 or more frame OBUs (show_existing_frame headers counted): with 9 the shown frame is the
  wrong picture, with more the reader stops (-12137); 8 or fewer decode exactly, and VideoToolbox through ffmpeg,
  libdav1d and libaom decode both. Tiers 1, 2 and `inter` put their hidden stand-ins, unit N's frames and unit N+1's
  in sample N+1 (9 to 44 frames in the cuts of the Mac sign-off pass, 7 on a selfcheck source with few slot
  pictures), and spreading the stand-ins over several samples is no fix: AVFoundation returns a picture for a sample
  of hidden frames only. So for MP4/MOV output `choose` counts the frames each method would put in a sample it builds
  (`planned_max`) and leaves out those above 8; tier 3 (one frame per sample) then serves the cut; a hidden-frame cut
  within 8 keeps its method, as does N = next key frame - 1 (no stand-ins). `--allow-apple-unplayable` keeps the
  hidden-frame cut with a warning. WebM and Matroska are not affected (AVFoundation does not open them). Only the
  video method changes: the audio of 4.1 is placed against frame N's time t_N in every method, so a cut that falls
  back carries it the same way.

### 4.1 Audio (version 13.5, added after the build; author-run, no check yet)
The design above wrote no audio, and versions 13 to 13.4.1 wrote the video track only. Version 13.5 carries every
audio track by packet copy with the VP9 mode's rule (`tool/avaudio.py`; `docs/CHECKS.md`, section "Version 12.4 (VP9)
and 13.5 (AV1)", and `docs/design/vp9-exact-start.md` 4.1). Where the hidden frames sit matters for the anchor: the
first output sample is always the shown frame N (a copy, or the shown lossless key frame of tiers 1 to 3 and `inter`),
at time 0; tier 1's and `inter`'s hidden stand-ins are in the second sample, with frame N+1's time, after frame N. So
the audio is placed against frame N's source time t_N, which is also the time of the first video sample. MP4: the
audio's pre-roll goes into its edit list (exact). WebM/MKV: Opus by pre-skip and CodecDelay (exact), other codecs start
up to the pre-roll before frame N and the video moves later by that much (within 1 ms). Sources without audio are not
moved; their output is the same as version 13.4.1's.

## 5. Hidden inter frames with the real motion field (item 3): verdict

**Update, inter-spike (2026-12-02):** the route was built as a spike and measured; see 'Inter-spike, step 0' to 'step 3' below (78 of 78 tier 3 cut points exact in both decoders on crew_aom, buck_svt, kf_svt). Attempt 4 (jobs 261202-031644-idrcut and 261202-053816-idrcut) adds citation keys C43 to C50, fixes the MP4 sync rule at N = key - 1 and re-measures with controls (81 of 81 cuts exact in both decoders with the sync rule met on every sample; the zero-field control differs on 15 of 15 control cuts in both decoders, author-run); see 'Inter-spike, attempt 4'. The paragraphs up to those subsections are the build phase's verdict, kept as written.

**Not attempted (build phase).** No hidden inter frame was written in that phase, and no cut on a stock encode was made by
this route. What follows is the reading the review asked for and the cost.

**The premise holds in libaom v3.12.1.** What a frame saves into its slot (specification 7.19), read in
`av1_copy_frame_mvs`: per 8x8 position one reference label and one vector; the entry starts as "none"; for each
of the block's two references in turn, the label and vector are kept only if the reference is an inter
reference, that reference is not after the frame and not at the frame's own order hint, and both vector
components are at most `REFMVS_LIMIT` in size; the second reference overwrites the first [C16] [C17]. An intra
frame saves "none" everywhere, and nothing is saved unless the sequence header enables ref-frame MVs [C18]. The
slot also keeps the frame's order hint, the order hints of the seven buffers its references named, and its frame
type [C19].

What later frames read of it: the projection reads the slot's order hint, saved reference order hints and the
label-and-vector field, after the gate on frame type and size [C12] [C13]. No pixel of the pictures the labels
pointed to is read. This was read by listing every reader, not only the two functions: `git grep`
for `->mvs` and `ref_order_hints[` over `av1/common` and `av1/decoder` at v3.12.1 finds the 7.9 process (`av1_setup_motion_field`,
which also holds the LAST overlay test, and `motion_field_projection`) as the only reader of either (the other
hits are the writer, the allocation, and a local array of the same name).

So a stand-in for a slot can be an inter frame that predicts from ANY pictures, as long as:

- it is an inter frame (the gate on frame type [C12]) of the source frame's size, with the source frame's order
  hint;
- its seven references name buffers whose order hints equal the ones the source frame's references had (they
  are saved [C19], and they decide which labels are kept [C17]);
- each 8x8 position ends with the source's label and vector [C16];
- its decoded picture equals the slot's picture. The route would code it lossless [C25]; that this gives the
  slot's picture for any prediction was not built or measured;
- it is written as the prototype writes its hidden frames, with `disable_frame_end_update_cdf` = 1, so that no
  end-of-frame update changes the tables it saves [C20] [C39], and it is coded lossless, so it stores default
  loop-filter deltas [C23].

The prefix would set this up the way tier 1's prefix does now: `hidden_frame` writes each hidden intra-only frame
with the order hint of the slot it stands for (53 of 53 tier 1 cuts of the sweep exact); the inter stand-ins that
name those slots would follow.

**Why it was not built.** The prototype has no writer for an inter frame's blocks: `cut.py` and `tiers.py` write
key and intra-only frame headers around tile data the stock encoder made. Two ways were looked at:

- libaom's own packer. The symbol writer for a block is `pack_inter_mode_mvs`, called through `write_mbmi_b`
  and `write_modes_b` under `av1_pack_bitstream`; the modes are chosen in `pick_sb_modes` under
  `av1_rd_pick_partition`, and the residual is made in `encode_superblock` [C32].
  The route would be a patch that replaces the search by "take partition, labels and vectors from the decoder's
  dump", in an encode at `lossless=1`. The partition alone has a public
  interface [C33]; labels and vectors have none (search above). Estimate: a libaom ENCODER patch of several
  hundred lines in `partition_search.c`, plus a dump of the per-8x8 saved field from the patched decoder (a few
  lines at `av1_copy_frame_mvs`), plus the prefix ordering above. The helper would then need libaom's encoder
  built too (the spike's build switches it off).
- a writer from nothing: not looked at further; it would repeat the packer.

**Planned next.** The route is planned as T8's phases `inter-spike` and `inter-build`, after `build` (the owner's
decision).

**What it is for.** The route is meant to let tier 1 start where the plan's projection rule refuses it now
(1588 of 1604 non-key display frames on the nine default encodes with ref-frame MVs). How many frames its prefix
would hold was not worked out. In the sweep the tier 3 cuts on the nine default encodes with
ref-frame MVs add a median of 1.32 to 17.0 MB per file and up to 28.5 MB (216 lossless frames, 854x480), where
the tier 1 cuts on the encodes of the same content made without ref-frame MVs add a median of 0.42 to 1.12 MB
(9 lossless frames). That is the measured gap between the two tiers on like content, not a measured gain of this item.

**What it would not change:** the re-coding. In the sweep k, the frames whose tile data tier 1 re-coded, was up
to 239 of the 239 frames after the cut; this item leaves that as it is.

### Inter-spike, step 0: search before code (job 261201-231919-idrcut, 2026-12-01)

Where looked and what was found, for (i) an AV1 writer that takes given block modes, reference labels and vectors
and (ii) a mode-info dump short of a full decoder:

- libaom v3.12.1, the helper's clone (`git grep` over `av1/` and `aom/`): the external partition interface
  (`aom/aom_external_partition.h`, whole-tree and recursive modes) gives the partition only [C33]; the search
  found no other control that takes block modes, reference labels or vectors (an observation of that search).
  The places a patch would replace the search are the ones of [C32]. libaom has a bitstream inspection build
  switch, off by default, whose per-block record holds two reference labels and two vectors [C40]. Not used:
  the helper's patch already decodes everything, so the saved field is dumped there (step 1).
- SVT-AV1 and rav1e: web search 2026-12-01 ("rav1e OR SVT-AV1 external motion vectors input API forced
  modes"): nothing found that takes given modes or vectors in either; the hits were AV1 overviews and a
  deprecated NVIDIA DRIVE external motion-estimation hint (a hardware H.264/H.265 SDK, not AV1).
- Hardware packers: web search 2026-12-01 (VA-API AV1 encode, GStreamer `vaav1enc`, Chromium's
  `av1_vaapi_video_encoder_delegate.cc`, ffmpeg `vaapi_encode_av1.c`): observation of that search, not a
  reading of the drivers: no interface carrying per-block modes or vectors to the driver was found in those
  sources. Not used.
- Research on mode reuse: web search 2026-12-01 ("AV1 transcoding reuse motion vectors block modes encoder
  libaom mode reuse"): Meta's "Cross-codec encoding optimizations for video transcoding" (motion vectors,
  block shapes, inter/intra type from a decoded source fed to a second encoder, used directly or as a search
  start). It is an encoder-internal speed method with lossy output, not a writer that reproduces a given saved
  field; no code was found.
- So no full solve exists that was found. Partial solves: the partition interface [C33] and libaom's own packer
  [C32]. The prototype's dump is the helper patch extended (step 1); the writer stays a libaom encoder patch.

### Inter-spike, step 1: the saved-field dump and counts (a) to (c) (job 261201-231919-idrcut; author-run, one core)

Built: `spikes/av1/inter/aom-v3.12.1-repack-mvs.patch` = the helper's repack patch plus a dump. With `RP_MVS=dir`
the decoder writes per decoded frame its header fields (type, show, order hint, refresh, `allow_high_precision_mv`,
`force_integer_mv`, `use_ref_frame_mvs`, the seven reference slots, their order hints and sides) and its saved
field per 8x8 position (label, vector, and how the entry was made) as `av1_copy_frame_mvs` writes it [C16]. Build as
the helper's (decoder only, generic C, `make -j1`): 79 s. `spikes/av1/inter/counts.py` reads the dump at the 27
cut points per file the build snapshot T8-build-73275e7c51 served by tier 3 with the helper (MP4 rows of its
`helper/sources.jsonl`; 24 on `kf_svt`, whose other 3 are tier 1), finds the slots that need an inter stand-in
(design rule of tier 1, a superset of the real projections [C11]) and counts. Whole run 12.4 s for the three
files. Output `spikes/av1/inter/counts-step1.json`.

Stand-ins needed per cut: crew_aom 2 to 7 (median 4), buck_svt 2 to 7 (median 6), kf_svt 2 to 5 (median 5).

- (a) Vector precision: every saved vector is within `REFMVS_LIMIT` [C16]. A NEWMV block's vector is a
  candidate plus a coded difference, and the difference's eighth-pel bit is read when the frame's precision is
  high (`allow_high_precision_mv` = 1, `force_integer_mv` = 0) [C43]; so with the stand-in's header at those
  values the count of vectors that cannot be written is taken as 0 on all 78 cuts (a reading; step 2a then wrote
  five fields with 0 mismatches, and step 3 decoded every stand-in's copied frames exactly). Positions whose vector has an odd eighth (needs the high-precision bit): crew_aom 40,439, buck_svt
  77,730, kf_svt 62,256 of 185,328 / 988,680 / 603,480 summed over the cuts. No source frame here has
  `force_integer_mv` = 1 (step 1 dump), so such frames are not met in this set.
- (b) Compound: positions whose source block was compound: crew_aom 31,916, buck_svt 103,505, kf_svt 61,521; the
  second reference was the one kept over a kept first on 0, 3,612 and 5,069 of them. The field keeps one label and
  one vector [C16], so a single-reference block with that label and vector saves the same entry: written as
  single-reference blocks. Positions where an inter block saved "none" (among the causes: its references after the
  frame or at the frame's own order hint, or its vector over the limit [C16] [C17]): 22,572 / 218,709 / 86,103; written as intra blocks. No sub-8x8 block met (0).
- (c) Buffers: only the reference labels a stand-in's field actually uses need their order hints right, since the
  projection reads the saved order hint of the entry's label only [C13]. A greedy prefix order (other slots'
  intra-only stand-ins first, hidden intra-only placeholders carrying the order hints nothing else holds, then the
  stand-ins in an order that evicts nothing still needed) fits in eight slots on 11 of 27 crew_aom cuts, 20 of
  27 buck_svt and 17 of 24 kf_svt; it needs 0 to 10 placeholders. The "not enough" cuts (16, 7, 7) are where
  this greedy fails, not a proof that no order exists: a stand-in may also be written twice (once early as a
  reference source, once last), which the greedy does not try. That is for step 2.

Caveats: the cut-to-decode-position model (display numbers from order hints, re-based at each key frame, order
hint bits taken as 7 or 8 from the largest value) is the script's own, not the tool's parse; step 2 should take
the position from `tool/av1tiers.py`.

**Left (steps 2 and 3, not done in this job):** the stand-in writer (a patch to the helper's aomenc that takes
partition 8x8, label and vector per block from the dump, at `lossless=1`), one stand-in exact on one cut in
both decoders, then the measurements and the 10-bit answer.

### Inter-spike, step 2a: the stand-in writer on its own (job 261201-232757-idrcut; author-run, one core)

Built: `spikes/av1/inter/aom-v3.12.1-standin-enc.patch` (153 lines of diff, encoder only:
`av1/encoder/partition_search.c`, `av1/encoder/encodeframe.c`) on a copy of the helper clone that already carries
the step 1 dump patch. With `IDR_FIELD=file` (the 7-byte records of the step 1 dump) every superblock of an inter
frame takes the fixed-partition branch at 8x8, and after the mode search each block's chosen mode is replaced by
the given one: a saved label > 0 becomes a single-reference NEWMV block with that label and vector (simple
translation, regular filter, reference-vector index 0, its candidate list rebuilt for that label so the packer
codes the vector against the right one), anything else a DC intra block; transform skips cleared, so the residual
is coded in full. Build: aomenc, encoder on, decoder off, generic C, `make -j1`, as the build attempt 4 aomenc:
195 s, binary 4.9 MB (`$W/scratch/261201-232757-idrcut/encbuild/aomenc`).

Test (`spikes/av1/inter/standin_alone.py`, results `spikes/av1/inter/step2a/`): a two-frame clip, frame 0 = a
source display frame as a key frame, frame 1 = a source frame's picture as an inter frame forced to that source
frame's saved field, `--lossless=1 --lag-in-frames=0 --cpu-used=4`, global motion, warped motion and OBMC off.
The output is decoded by the step 1 dump decoder and its frame 1 field compared with the source's, entry by entry
(an inter label of the source against the same label and vector; "none" against "none"); both pictures compared
with the input by md5 in libaom (the dump decoder) and ffmpeg libdav1d.

| source frame (decode index k, display) | 8x8 entries | labelled | field mismatches | libaom / libdav1d exact | clip bytes | encode s |
|---|---|---|---|---|---|---|
| crew_aom k=7, display 4 (shown) | 1,584 | 1,570 | 0 | 2/2, 2/2 | 65,882 | 1.38 |
| buck_svt k=9, display 5 (shown) | 6,420 | 6,005 | 0 | 2/2, 2/2 | 310,912 | 2.07 |
| buck_svt k=7, display 3 (shown) | 6,420 | 4,964 | 0 | 2/2, 2/2 | 363,649 | 2.92 |
| kf_svt k=4, display 4 (hidden, shown later) | 6,420 | 5,425 | 0 | 2/2, 2/2 | 370,462 | 1.88 |
| p10_svt k=4, display 4 (hidden; 10 bit) | 1,584 | 1,321 | 0 | 2/2, 2/2 | 149,269 | 1.54 |

So the writer gives the source's saved field exactly with a lossless picture [C16] [C25] on these five frames,
compound source blocks included (written single-reference, as (b) said), and at 10 bit (p10_svt; the 10-bit
switch was added to the script for that run, after the four 8-bit runs). The clip bytes include the key frame;
the stand-in alone was not split out.

What this does NOT show: in this clip all seven labels name frame 0's buffer, at order hints 0 and 1. A stand-in
in a cut needs the source frame's order hint and references whose buffers carry the source references' order
hints [C17] [C19], hidden, with `disable_frame_end_update_cdf` = 1 [C39]. Not done, the plan for step 2b:

- encode with `--error-resilient=1` so that the stand-in has no primary reference (defaults for the tables) and
  `use_ref_frame_mvs` = 0 [C29] [C9] [C20], and the encode's sequence header set to the source's switches
  (superblock size, filter intra, intra edge): the switches the stand-in must match (step 2b's
  `standin_cut.py` compares them; a mismatch is a refusal, step 3); the order hint bits are not compared, since
  the stand-in's header is re-written with the source's;
- keep the tile data and rewrite the frame header with the source frame's order hint, `ref_frame_idx` naming the
  prefix's buffers, `show_frame` 0, the refresh of the slot it stands for;
- the prediction reads the pixels of those buffers, so the encode's frame 0 picture must be in every buffer a
  label names: hidden lossless intra-only placeholders of that one picture, each with the order hint the label
  needs (the placeholders of (c)), then the cut decoded in both decoders.

10 bit: the writer works at 10 bit (above); tier 1's prefix itself is 8-bit only (README 'Version 13'), so a 10-bit
stand-in cut needs that first (inter-build).

### Inter-spike, step 2b: stand-ins in a cut, exact in both decoders (job 261201-233809-idrcut; author-run, one core)

Built: `spikes/av1/inter/standin_cut.py`. It imports `tool/av1tiers.py` (unchanged) and runs the tool's `cut` with
tier 1 forced at N and one change in tier 1's prefix: every slot that counts.py's rule says a copied frame
projects from (step 1) gets a hidden INTER stand-in instead of the intra-only one. Per stand-in (source frame X):

- picture P = X's slot picture from the helper's cut pass; the step 2a aomenc (IDR_FIELD = X's saved field) encodes
  the clip [P, P] with `--error-resilient=1 --lossless=1`, the source's sequence-header switches the stand-in
  must match (superblock size, filter intra, intra edge, interintra, masked, dual filter, distance-weighted
  compound: the list `standin_cut.py` compares; a mismatch is a refusal, step 3), one tile; libaom writes frame id numbers when error resilience is on [C44], the clip parse reads
  them;
- frame 1's header is re-written under the source's sequence header (tile data kept as encoded): X's order hint,
  `show_frame` 0, `showable_frame` as the slot, `error_resilient_mode` 0 with `primary_ref_frame` = none (the clip's
  default tables), `use_ref_frame_mvs` 0, `disable_frame_end_update_cdf` 1, `refresh_frame_flags` = X's slots,
  `ref_frame_idx[j]` = a buffer holding P at the order hint X's reference j had, `skip_mode_present` 0 where the
  new references allow skip mode [C46], `allow_warped_motion` 0, no global motion [C17] [C19] [C20] [C39];
- before it, one hidden lossless intra-only placeholder of P per order hint (SVT-AV1 as tier 1's stand-ins), in
  slots no finished stand-in holds; the used labels' hints first, then ALTREF's, then the rest as slots allow
  (an unused label whose hint finds no slot points at another placeholder: its saved hint is then wrong, which the
  projection does not read for that label [C13]);
- the other slots get tier 1's intra-only stand-ins after the inter ones; the copied frames' tile data is re-coded
  by the helper as tier 1 does. The inter stand-ins leave the same tables in their slots as the intra-only ones:
  no primary reference, so the default tables [C20] [C21], whose coefficient tables libaom picks by
  `base_q_idx` [C45] (0 in both, lossless [C25]), and no end-of-frame update [C39]; so the helper's re-coding is
  unchanged (and measured: 78 of 78 cuts exact in step 3).

Why the order hints of unused references can be anything for the tile data: in libaom's decoder the references'
order hints reach block decoding through the sign bias (read by the spatial candidate lists), the temporal
candidates (only with `use_ref_frame_mvs` 1), skip mode (only with `skip_mode_present` 1) and the
distance-weighted compound weights (compound blocks only) [C46]. The stand-ins have `use_ref_frame_mvs` 0,
`skip_mode_present` 0 and no compound blocks, so only the sign bias is left; every label the field keeps is a
reference before the frame [C17], so the sign bias of every label a block uses is 0 [C46] in the clip and in the
cut. (A `git grep` for order hints over `av1/common` and `av1/decoder` was read for this; the measured check is
step 3's 78 of 78 exact cuts.)

Results (crew_aom.mp4 of the build check's set; per-frame md5 of every display frame from N to the end against the
source decoded by libdav1d; libaom = the helper aomdec, a plain libaom decode, on the cut written as Section 5 OBU;
`spikes/av1/inter/step2b/`):

| cut | stand-ins (source frames) | hidden frames | libdav1d | libaom | bytes added | tier 3 bytes (snapshot) | s | tier 3 s |
|---|---|---|---|---|---|---|---|---|
| N=127 | 4 (119, 120, 133, 134) | 33 | 113/113 | 113/113 | 2,139,894 | 6,077,429 | 13.6 | 55.09 |
| N=237 | 3 (216, 244, 245) | 28 | 3/3 | 3/3 | 1,581,462 | 159,970 | 11.36 | 12.03 |
| control N=127, tool tier 1 forced (intra-only stand-ins) | 0 | 7 | 2 of 113, then a decode error | 1 of 113, then a decode error | 564,422 | | | |
| control N=237, same | 0 | 7 | 2 of 3, then a decode error | 1 of 3, then a decode error | 483,414 | | | |

So on these two cuts the hidden inter stand-ins give an exact start in both decoders, first frame included, where
tier 1 with intra-only stand-ins breaks (measured: both decoders stop with a decode error after 1 or 2 frames,
table above). A reading, not traced block by block: the copied frames' candidate lists differ, and how many
reference-vector index symbols a NEWMV or NEARMV block reads depends on the length of its list [C47], so the
symbols after the first difference are read out of step. The cost is mostly the placeholders: 5 to 7 per stand-in at about 54 KB each here (352x288), stand-ins 56
to 72 KB each; on N=237 tier 3 (3 frames to the end) is far smaller. Not tried here: P = a picture the source
frame actually predicted from (smaller stand-ins), or sharing placeholders between stand-ins with the same hints
(fewer of them); both are for the measurements to weigh. Encode of the stand-in clips: 5.06 s (N=127), 3.68 s
(N=237) of the cut's seconds.

10 bit: the stand-in writer works at 10 bit on its own (step 2a, p10_svt), but a 10-bit cut is not possible yet:
tier 1's prefix needs the helper's slot pictures, and the patch's slot dump writes 8-bit rows (README 'Version 13').
Not measured on p10_svt or crew_p10b in a cut.

**Step 3 (measurements):** `spikes/av1/inter/sweep.py` runs standin_cut.py on every cut point the build check
served by tier 3 with the helper (27 crew_aom, 27 buck_svt, 24 kf_svt, MP4), with resume, and writes per cut exact /
bytes / seconds next to the snapshot's tier 3; asked for as a compute (job 261201-233809-idrcut).

### Inter-spike, step 3: measurements (compute t8-261201-233809-idrcut; author-run)

Output: `$W/runs/t8-261201-233809-idrcut/summary.json` (per cut rows), one core, one cut at a time. Exact = every
display frame from N to the end equal by md5 to the source's, in ffmpeg libdav1d and in libaom (the helper aomdec),
same count, first frame included. Tier 3 bytes and seconds are the build snapshot T8-build-73275e7c51's own cut of
the same frame with the helper (build check 261129-232107-idrcut r3).

| file | cuts (tier 3 in the snapshot) | exact | bytes added: median (min to max) | tier 3 median (largest) | s per cut: median (max) | tier 3 s median | tier 3 smaller on |
|---|---|---|---|---|---|---|---|
| crew_aom.mp4 (352x288) | 27 | 27 (3,005 of 3,005 display frames in both decoders) | 1,944,206 (1,100,774 to 2,512,397) | 6,077,429 (12,486,669) | 13.86 (18.01) | 54.18 | 6 cuts: N=210, 215, 222, 230, 237, 239 (the last 30 frames before the end) |
| buck_svt.mp4 (854x480) | 27 | 27 (3,009 of 3,009 display frames in both decoders), after the fix below; first run: 0, all refused | 4,659,143 (2,445,824 to 5,841,178) | 18,050,336 (36,177,776) | 34.93 (43.42) | 63.81 | 6 cuts: N=210, 214, 220, 230, 237, 239 (the last 30 frames before the end) |
| kf_svt.mp4 | 24 | 24 (2,656 of 2,656 display frames in both decoders), after the fix below; first run: 0, all refused | 2,801,960 (1,726,601 to 4,228,274) | 3,311,437.5 (10,177,954) | 23.81 (33.79) | 18.98 | 14 cuts: N=57, 58, 59, 99, 100, 117, 119, 177, 178, 179, 219, 220, 237, 239 (within 1 to 3 frames of a key frame or the end, see below) |

crew_aom: 2 to 7 inter stand-ins per cut, 22 to 42 hidden frames (most of them the placeholders); the cost is flat
(1.1 to 2.5 MB) where tier 3's falls with the frames left, so tier 3 is smaller only in the last 30 frames.

buck_svt and kf_svt (SVT-AV1 encodes): every cut refused with `stand-in encode: sequence header differs in
['interintra']`. Cause, found in this job (job 261202-001317-idrcut): libaom's speed features can clear
`enable_masked_compound`, `enable_interintra_compound`, `enable_dist_wtd_comp` and `enable_dual_filter` in the
sequence header it writes, whatever the command line asks: the two `!seq_params_locked` blocks AND each switch
with a speed-feature flag [C48]. At which speeds each is cleared was measured, not read (next sentences). The SVT encodes set
interintra 1, crew_aom 0, so only crew_aom passed. The clip's tile data must parse under the source's sequence
header (the interintra bit is read per inter block when the sequence allows it [C41]), so a mismatch is a refusal,
not something to re-write. Measured (author-run, 854x480 two-frame lossless clip, step 2a aomenc): `--cpu-used=1`
keeps all four (116 s), 2 keeps interintra but not distance-weighted compound or dual filter (37 s), 3 keeps none
of them (18 s); the stand-ins need the source's values at speed 4 (the blocks' modes are given, the search is not
used for them). Fix: `spikes/av1/inter/aom-v3.12.1-standin-seq.patch` (encoder only, `speed_features.c`): with
`IDR_FIELD` set the speed features leave the sequence-header tools as the command line gives them. The writer
never picks interintra, masked or distance-weighted blocks (the forced blocks are single-reference NEWMV or DC
intra). What the switches add to those blocks' syntax: the masked and distance-weighted compound symbols are read
only for compound blocks, so nothing; interintra adds one symbol per single-reference block of an allowed size
that says whether interintra is used [C41] [C50]; dual filter, with a switchable filter, adds the second filter
symbol [C50].

A second refusal behind the first (same job, buck_svt N=239): `the stand-in encode has allow_screen_content_tools
= 1`. libaom's encoder sets its own sequence value `force_screen_content_tools` to select, and only on a key
or intra-only frame (under the further conditions of the row, content not marked screen among them) sets
`allow_screen_content_tools` from a count over the picture [C49]; the clip [P, P] starts with a key frame, so
the estimate is made on P there, and the stand-in encode came out with 1 (the refusal). The re-written header
writes 0, and whether a block reads palette syntax depends on it [C42]. The same patch now makes that choice 0
in `av1_set_screen_content_options` when `IDR_FIELD` is set and the sequence value is select [C49]. Patched aomenc:
`$W/scratch/261202-001317-idrcut/encbuild/aomenc` (copy of the step 2a clone with both encoder patches, same
cmake options, `make -j1`: 383 s; 4.9 MB).

After the fix (author-run, one core, single cuts in this job; the sweep over the 51 SVT cut points is asked for as
a compute):

| cut | stand-ins | hidden frames | libdav1d | libaom | bytes added | tier 3 bytes (snapshot) | s | tier 3 s |
|---|---|---|---|---|---|---|---|---|
| buck_svt N=239 | 2 | 14 | 1/1 | 1/1 | 2,445,824 | 176,877 | 16.56 | 7.18 |
| kf_svt N=239 | 2 | 14 | 1/1 | 1/1 | 2,446,588 | 175,889 | 20.21 | 9.2 |

(Both are cuts on the last frame, where tier 3 is far smaller; they show the route works on SVT encodes, not its
cost on the rest of the GOP.)

**The SVT rows** (compute t8-261202-001317-idrcut, `$W/runs/t8-261202-001317-idrcut/summary.json`, copied to
`spikes/av1/inter/step3/summary-t8-261202-001317.json`; the patched aomenc above; one core, one cut at a time;
author-run): buck_svt 27 of 27 and kf_svt 24 of 24 cuts exact in libdav1d and libaom, first frame included, no
refusal. buck_svt: 2 to 7 stand-ins and 14 to 34 hidden frames per cut; the route adds 2.4 to 5.8 MB per cut where
tier 3 adds up to 36.2 MB, so it is smaller on every cut up to N=198 and larger on the last six (tier 3 falls
to 0.18 MB at N=239). kf_svt (key frames every 60 display frames, so tier 3 never writes more than about 60
lossless frames): 2 to 5 stand-ins, 14 to 25 hidden frames, 1.7 to 4.2 MB per cut; tier 3 is smaller on 14 of 24
cuts, every one of them 1 to 3 frames before a key frame or the end, or (N=99, 100, 219, 220) about 20 frames
before one; the route is smaller on the 10 cuts further from the next key frame (largest gain N=182: 2.95 MB
against 10.18 MB). Seconds: the route's median is below tier 3's on buck_svt (34.9 s against 63.8 s) and above it
on kf_svt (23.8 s against 19.0 s).

Over the three files: 78 of 78 cuts exact in both decoders (8,670 display frames); the route is smaller than tier
3 on 52 of them and larger on 26, all of those within about 30 frames of the next key frame or the end. A
per-cut choice of the smaller (the tool's `choose` already ranks methods) would keep both.

**10 bit.** The stand-in writer works at 10 bit on its own: p10_svt k=4, field 0 mismatches of 1,584, picture
exact in both decoders (step 2a). A 10-bit stand-in CUT was not made or measured, on p10_svt or crew_p10b: the
stand-ins sit in tier 1's prefix, which needs the helper's slot pictures and re-coded tile data, and the helper's
slot dump writes 8-bit rows (README 'Version 13'); so the answer is "yes for the writer, blocked by the helper's
dump for a cut". What the cut needs: the slot dump at the stream's bit depth (16-bit rows), the placeholders and
the stand-in clip encoded at 10 bit (`--bit-depth=10 --input-bit-depth=10`, as step 2a did), and tier 1 not
refusing high bit depth; for inter-build.

**What the route cannot serve** (it is tier 1 with other stand-ins, so tier 1's per-tier refusals of section 7
stay, and the cut falls back to tier 3; none of these occurs in the three measured files):

- segmentation: the copied frames take the map and features from their primary reference [C22], which the
  stand-ins (no primary reference, no segmentation) do not carry;
- global motion coded against a slot written before the cut: its base parameters come from that slot [C24]; the
  stand-ins write no global motion;
- film grain: kept from the spike's refusal (section 7); the stand-ins are hidden and the parameters a shown
  copied frame loads with `update_grain` 0 come from its reference [C31]; not examined further;
- more than one tile: a limit of the helper's re-coder, not of the codec;
- high bit depth: the helper's 8-bit slot dump (above), not the codec;
- a field that eight slots cannot hold: step 1's greedy order did not fit on 30 of the 78 cuts (16 / 7 / 7),
  but the prototype of step 2b (placeholders written per order hint as slots allow, the used labels' hints
  first, an unused label pointing at another placeholder, whose saved hint the projection does not read [C13])
  refused no cut of the 78 for want of a slot; a field whose USED labels need more distinct order hints than the
  slots left would be refused, not met here;
- a source vector the stand-in cannot write: count (a) of step 1 found none on the 78 cuts.

### Inter-spike, attempt 4: three fixes and one re-measure (job 261202-031644-idrcut; author-run)

**Citations.** The ten statements check 261202-030511-idrcut listed under H1 now carry keys C43 to C50 (rows in
'Citations', libaom v3.12.1 10aece41, lines read with `git show` in the helper clone) or are rewritten as
observations with their measured result (the hardware packers: what the search found; the copied frames that
stop parsing: the measured decode errors, the cause as a keyed reading [C47]; the speeds at which libaom clears
each switch: measured, not read). The rest of the new text was swept for other unkeyed codec sentences (one more
keyed: the "none" entries of step 1 (b) [C16] [C17]; skip mode in step 2b [C46]).

**The MP4 sync rule at N = next key frame - 1 (kf_svt N = 59, 119, 179).** Cause, measured on the attempt 3
output `kf_svt/c59/cut59.mp4` (own box parse and PyAV): its `stss` lists samples 1, 62, 122 (1-based), so output
sample 2 (0-based 1), which holds the stand-ins, unit 59's frames and then the source's key frame 60, is NOT
flagged sync in the file. PyAV (ffmpeg 9.0.2's MP4 demuxer) reports that packet as a key packet anyway: a remux of
the same packets with only sample 1 in `stss` is still read back with packets 0, 1, 61 and 121 as key, so the
demuxer's flag for AV1 follows the packet's shown frame (a KEY_FRAME), not only `stss` (observation; the demuxer
code was not read). So the file met AV1-ISOBMFF 2.4 by its `stss` [C30], but a reader that takes ffmpeg's flag
sees a "sync" packet that starts with hidden frames and no sequence header. Fix in the spike
(`standin_cut.py`): when the unit after the cut starts with a shown key frame, that key frame refreshes all
eight slots [C7], so no later frame reads a stand-in or unit N's other frames; the cut then writes no
stand-ins, and that unit is copied the way the tool copies a key-frame unit (sequence header first if missing,
flagged sync). The output is then "frame N as a lossless key frame, then a copy from the key frame", which is
tier 3 with one lossless frame. Author-run, one core: kf_svt N = 59 exact 181 of 181 in libdav1d and libaom,
135,936 bytes added, 13.1 s; every sync-flagged sample (by `stss` and by PyAV) starts with a sequence header and
a shown KEY_FRAME, and no other sample is flagged by either. The attempt 3 output fails the same check
(PyAV flags packet 1). `standin_cut.py` now writes this check (`sync`, `sync_ok`) into every result on MP4.

**The tool's own tier 1 at N = key - 1** (`tool/av1tiers.py` `tier1_units`, helper present): the same layout
(unit t+1 = stand-ins + unit t's frames + unit t+1, flagged non-sync), so the same fault. Author-run, one core,
the tool's tier 1 forced at kf_svt N = 59 (the spike's `STANDIN_CONTROL` mode; the tool's `choose` serves this
frame by tier 3): `stss` = 1, 62, 122, PyAV key packets 0, 1, 61, 121 (packet 1 starts with hidden intra-only
frames). For inter-build (tool/ is not changed in this phase): when unit t+1 starts with a shown key frame, copy
it with `with_seq` and write no stand-ins. (That forced run also decoded only 1 of 181 frames in libaom, 181 of
181 in libdav1d, a decode result not traced further; the fix writes no stand-ins there and does not copy unit 59's
hidden frames.)

**Re-measure (one compute, `spikes/av1/inter/sweep2.py`).** The route on the 78 tier 3 cut points of step 3
plus N = 238 (last - 1) of each file, one core, one cut at a time, each with the sync check above; then two
negative controls on 5 cuts per file chosen by the route's own results (exact, at least one stand-in, at least
one copied frame with `use_ref_frame_mvs` = 1 naming a stand-in's slot, by own parse; not N = key - 1 or the last
frame): `harness/t8inter_ctl.py` (zero vectors, unchanged) and `spikes/av1/inter/ctl_neg.py` (the same labels,
every vector negated). A control that wrote no result counts as a crash, never as differing. Author-run trial of
the negated control, crew_aom N = 237 (stand-ins for 216, 244, 245; 2 copied frames naming them): libdav1d 2
frames, libaom 1, of 3 (differs in both). Why a second field: a zero field can leave some cuts exact
(check 261202-030511-idrcut saw that on kf_svt N = 239, a cut with no copied frame); the negated control writes
the same labels with each vector negated.

**Results** (compute t8-261202-031644-idrcut, run by the driver with no model, one core, one cut at a time;
filled in by continuation job 261202-053816-idrcut; author-run). "Exact" is per-frame md5 equal to the source
from the cut's display frame in ffmpeg libdav1d and libaom-av1, same frame count, first frame included. "Sync ok"
is the check above on every MP4 sample (`stss` and PyAV's key flag: every flagged sample starts with a sequence
header and a shown KEY_FRAME, no other sample is flagged). Tier 3 bytes and seconds are the build snapshot's own
cut of the same frame with the helper.

| file | cuts | exact (both decoders) | sync ok | bytes added, median / largest | tier 3 median | seconds, median / largest | tier 3 median s | tier 3 smaller on (N) |
|---|---|---|---|---|---|---|---|---|
| crew_aom | 28 | 28 | 28 | 1.94 MB / 2.51 MB | 6.08 MB | 13.8 / 35.8 | 54.2 | 210, 215, 222, 230, 237, 239 |
| buck_svt | 28 | 28 | 28 | 4.66 MB / 5.84 MB | 18.05 MB | 32.1 / 63.5 | 63.8 | 210, 214, 220, 230, 237, 239 |
| kf_svt | 25 | 25 | 25 | 2.80 MB / 4.23 MB | 3.31 MB | 28.4 / 35.9 | 19.0 | 57, 58, 99, 100, 117, 177, 178, 219, 220, 237, 239 |

- 81 of 81 cuts exact in both decoders and sync ok: the 78 tier 3 cut points of step 3 plus N = 238 (last - 1)
  of each file (no tier 3 figure there: the snapshot does not serve 238 by tier 3). No `stss` or PyAV flag fault
  on any sample of the 81 outputs.
- N = key - 1 (kf_svt N = 59, 119, 179): no stand-ins, exact, 135,936 / 147,205 / 175,422 bytes added, the same
  bytes as tier 3 on those cuts (the output is the same layout: frame N lossless, then the key-frame unit with a
  sequence header), 3.4 to 3.7 s against tier 3's 6.7 to 9.9 s.
- N = last - 1 and last (238, 239): exact on all three files; 2 stand-ins each; tier 3 is smaller at 239 on every
  file (one lossless frame against two stand-ins).
- Where tier 3 is smaller (23 of 78 tier 3 cuts): cuts within about 30 frames of the end or of kf_svt's next key
  frame, where tier 3 has few lossless frames to write and the route still writes its stand-ins; so `choose`
  keeps the smaller of the two per cut (inter-build).
- Seconds: the route is faster than tier 3 on crew_aom and buck_svt (medians 13.8 s vs 54.2 s, 32.1 s vs 63.8 s)
  and slower on kf_svt (28.4 s vs 19.0 s; its GOPs are 60 frames, so tier 3's cuts are short).

**Negative controls** (5 cuts per file, each with at least one copied frame with `use_ref_frame_mvs` = 1 naming a
stand-in's slot, own parse; "naming" = such copied frames). A control "differs" in a decoder when its per-frame
md5 list is not the source's (fewer frames decoded counts as differing; a control that wrote no output counts as
a crash and is not counted as differing).

| file | cuts (N) | zero field (harness/t8inter_ctl.py): differ libdav1d / libaom / crashed | negated vectors (ctl_neg.py): differ libdav1d / libaom / crashed |
|---|---|---|---|
| crew_aom | 9, 63, 113, 187, 237 | 5 / 5 / 0 | 4 / 4 / 1 (N = 187: the stand-in encode with the negated field wrote no output) |
| buck_svt | 9, 60, 120, 183, 237 | 5 / 5 / 0 | 5 / 5 / 0 |
| kf_svt | 19, 62, 139, 178, 237 | 5 / 5 / 0 | 5 / 5 / 0 |

- The zero field differs on 15 of 15 control cuts in both decoders, so it does not stay exact on most cuts and no
  replacement field is needed for the gate; the negated field differs on 14 of 14 that ran.
- How they differ (zero field): libaom-av1 stops early on 14 of 15 (1 to 5 frames decoded; kf_svt N = 19 decodes
  all 221 frames, 218 equal); libdav1d decodes every frame on 5 of 15 (buck_svt 183, kf_svt 19, 62, 139, 178:
  57 of 57 frames with 13 equal; 221 with 218; 178 with 129; 101 with 72; 62 with 61) and stops early on the
  other 10. Measured: a wrong field in the stand-ins changes the cut's output in both decoders; the copied
  frames reach that field through the projection, which reads a slot's saved labels and vectors [C13].

## 6. Costs and the per-cut report

Per cut `tiers.py` records: the tier, the lossless frames written, the bytes of the output and of the source
from the cut, the bytes added, the frames re-coded (k, tiers 1 and 2), and the seconds to make the output (not
the comparison). Per tier and file, median and largest: table B in "Sweep"; per tier over all files: the totals
table there. The sweep ran three files at a time on a shared machine, so the seconds are an upper figure.

From the sweep:

- Tier 1 (53 cuts): adds 111 KB to 1.56 MB, median 504 KB; 3 lossless frames right after a key frame, 9
  elsewhere; 1.6 to 31.8 s, median 5.4 s; k (frames re-coded) 0 to 239, and on the files without ref-frame MVs
  the median k is 44 to 121, about half of the frames after the cut.
- Tier 3 (155 cuts): adds 46 KB to 28.5 MB, median 2.45 MB; 1 to 216 lossless frames; 0.2 to 289.3 s, median
  17.0 s. Per lossless frame, median over the tier 3 cuts of a frame size: 48 KB and 0.15 s at 352x288, 138 KB
  and 1.44 s at 854x480, 56 KB and 1.0 s at 1280x720, 104 KB and 1.91 s at 1920x1080. The sequence header in
  every lossless key frame (section 4) adds 13 bytes per lossless frame after the first on the quick-run cut
  (182 bytes over 15 frames); against the first sweep the tier 3 medians and largest figures moved by under
  0.1 percent.
- Forced tier 2 (22 cuts, 9 to 11 lossless frames): adds 374 KB to 1.90 MB; 3.3 to 18.1 s.
- Output over the source from the cut: 1.2 to 85.6 for tier 1, 4.0 to 3082.6 for tier 3. The largest ratios are
  cuts near the end of the buck files, where the source's remaining bytes are few (the 3082.6 cut, display frame 238 of `buck_svtx`,
  adds 296 KB to a remainder of 96 bytes); the bytes added are the steadier figure.

The METHOD line, one per cut, in the shape of the H.264 tool's (`docs/design/smart-cut-and-choice.md`); the
first two lines carry the values of the sweep's `crew_aom` cuts at display frames 121 and 1, the third is the
line at a display frame that is a source key frame:

    METHOD av1-exact tier=3 frame=121 shown-by=show_existing_frame lossless=119 to=end recoded=0 helper=no added=5634384 bytes
    METHOD av1-exact tier=1 frame=1 shown-by=show_frame lossless=3 recoded=0 helper=yes added=111236 bytes
    METHOD av1-copy frame=60 (key frame)

`tier`, the display frame, how the source showed it, the lossless frames written, where the copy starts (`to=`
a key frame's display number, or `end`), the frames whose tile data was re-coded, `helper=` whether the cut took
decoder state from the helper (the slot pictures and the re-coded tile data, which only tiers 1 and 2 use), and
the bytes added. A tier 3 cut says `helper=no`: it takes no decoder state. The prototype's tier 3 still runs the
helper on its own lossless frames to read their header lengths (section 3); `helper=` does not count that, which
a build replaces. When the helper is absent and tier 1 or 2 would have been smaller, the line says so:
`smaller-with-helper=yes`.

## 7. Refusals, with the reason per class

Whole-file refusals (no display frame can be cut):

| class | reason | prototype |
|---|---|---|
| not 8-bit 4:2:0 | the lossless frames are made 8-bit 4:2:0; a build passes the source's format (section 2) | refused whole |
| frame size changes inside the stream, superres, spatial or temporal layers | the lossless frames and the slot stand-ins are made at one size, one layer | refused (size by the helper's log; layers not detected) |
| reduced still-picture header, decoder model info, frame id numbers | header fields the prototype's parse does not carry | the parse stops |
| a frame split into frame-header and tile-group OBUs | one OBU_FRAME per frame is assumed | the parse stops |
| a temporal unit that shows other than one frame | not a conforming unit [C1] | the parse stops |
| the lossless encode's sequence header differs from the source's in superblock size, filter-intra, intra-edge, profile or size; or the lossless frame's `allow_screen_content_tools` is not the value the source's sequence header fixes [C38] | the prototype writes the frame under the source's header and was measured only where these agree | refused per cut, with the field (0 of the sweep's 230 cuts) |

Per-tier refusals, which move a cut to another tier and refuse nothing (tier 3 remains):

| class | tier 1 and 2 | reason |
|---|---|---|
| a copied frame projects motion from a slot an inter frame wrote before the cut | no | the intra stand-in has no field and changes the budget (section 2) |
| global motion coded against a slot written before the cut | no | the base parameters come from that slot [C24] |
| segmentation | no | the map and features come from the primary reference [C22] |
| film grain | no | the spike's refusal, kept; not examined again |
| more than one tile | no | the re-coder handles one tile |
| the helper is absent or cannot read the source | no | no state source |
| no frame OBU after the cut (the last display frame, or only `show_existing_frame` headers follow) | no | nothing to re-code; tier 3 writes the remaining frames |

On a stream that none of the whole-file rows above stops (8-bit 4:2:0, one size, one layer, header fields the
parse carries, one OBU_FRAME per frame), tier 3 serves every display frame that the per-cut row does not refuse.
Measured in the sweep: on the 17 files not refused whole, no parse stop and 0 cuts refused of 230.

## 8. Proposed build gate lines (for the review to set)

- G1: every non-key display frame of every file of the set is produced or refused whole-file with a reason of
  section 7 that the checker confirmed on the file; on a stock encode that none of the whole-file rows of
  section 7 stops (the conditions of its last paragraph, the parse-stop rows included) none is refused.
- G2: every produced cut, by the tool (`tool/`), from MP4 and from WebM input: the output's decoded frames are
  exactly the source's from n in libdav1d and libaom-av1, same count, first frame included; cut points shown by
  `show_existing_frame` among them on every file that has them.
- G3: the output's presentation times and durations from n equal the source's, shifted; display aspect and
  colour tags equal; every sample the output marks sync (MP4) or keyframe (WebM) starts with a shown key frame
  and holds a sequence header before its first frame header [C30] [C36]; the count that fail is 0.
- G4: without the helper every cut is tier 3 and exact; with it, tier 1 and 2 where the plan allows, exact, and a
  not-re-coded control differs.
- G5: the METHOD line's tier, lossless count and added bytes equal the checker's own count.
- G6: Chromium load frame and seeks on a sample of each tier, MP4 and WebM, with seek targets inside the run of
  lossless key frames past its first frame and in the copied part; every seek ends in `seeked` within 20 s and
  no `error` event fires.
- G7 (reported): sizes per tier, so that the owner can decide whether an AV1 mode this large is worth publishing.

## Quick runs of job 261127-095508-idrcut (author-run; one core, a handful of cuts per file)

`tiers.py` at this job's commit, helper `t8-aom-a798e253`. Every cut: all decoded frames of the output against
the source's from display frame n, in ffmpeg libdav1d and libaom-av1, on the `.obu` and on an MP4 of it.

| file | display frames (shown by `show_existing_frame`) | plan: copy / tier 1 / 2 / 3 | cuts made | exact | of them at `show_existing_frame` cut points |
|---|---|---|---|---|---|
| crew libaom without ref-frame MVs (`crew_aomx`, 352x288) | 240 (100) | 1 / 230 / 0 / 9 | 13 (tier 1: 9, tier 3: 4) | 13 | 8 (tier 1: 6, tier 3: 2) |
| crew libaom stock (`crew_aom`) | 240 (100) | 1 / 1 / 0 / 238 | 3 (tier 1: 1, tier 3: 2) | 3 | 1 |
| crew libaom two GOPs, 40 frames (`q_kf_aom`) | 40 (13) | 2 / 2 / 0 / 36 | 11 (tier 1: 2, tier 3: 9) | 11 | 5 |
| crew SVT-AV1 film grain, 24 frames | 24 (10) | 2 / 0 / 0 / 22 | 9 (tier 3) | 9 | 6 |
| crew libaom `aq-mode 1`, 24 frames | 24 (6) | 2 / 0 / 0 / 22 | 8 (tier 3) | 8 | 5 |
| a01 libaom four tiles, 12 frames, 1280x720 | 12 (4) | 1 / 0 / 0 / 11 | 7 (tier 3) | 7 | 4 |
| crew SVT-AV1 10-bit, 24 frames | 24 (10) | refused whole (not 8-bit 4:2:0) | 0 | - | - |

- Cuts by the plan: **51 of 51 exact** in both decoders, `.obu` and MP4; 29 of them at display frames shown by
  a `show_existing_frame` header, 6 of those in tier 1 (the path the spike never ran: the lone header's unit
  left out).
- Every one of the 51 outputs starts with a shown key frame.
- Forced tier 2 on `crew_svtx` (display frames 30 and 121, m two frames on): 2 of 2 exact.
- Negative probe, forced tier 1 where the plan refuses it (stock crew, display frames 150 and 200): 0 of 2
  exact.
- Tier 1 control (same prefix, tile data not re-coded): differs from the source in every cut where k > 0; at
  the frame after a key frame k = 0 or 1 and the control is the output itself when k = 0.
- WebM remux decoded with libdav1d: equal on the 35 cuts made after that comparison was added (the two-GOP,
  film-grain, segmentation and four-tile files); the first 16 cuts were made before it.

## Sweep (compute t8-261127-163008-idrcut; author-run)

Command: `spikes/av1/compute_attempt2.sh $OUT 3`, which runs the seek probe of section 4 first and then
`spikes/av1/sweep_tiers.sh $OUT 3` with `T8SRC=$W/runs/t8-261127-095508-idrcut/t8src`, `tiers.py` as of commit
243a663 (the sequence header change in), helper `t8-aom-a798e253`; output in `$W/runs/t8-261127-163008-idrcut/`
(`summary.txt`, `summary.json`, one log per file, the cuts under `f0`, `f1`, `f2`). The script's own
`summary.txt` stops at the negative probe (`summary_tiers.py` read a `lossless` count that forced tier 1 cuts do
not have); job 261128-140509-idrcut fixed that line and wrote the summary again from the same per-cut files,
and `spikes/av1/design_tables.py` makes the tables below from its `summary.json`. The first run of the sweep
(t8-261127-095508-idrcut, commit 477e834, before the change) made the same cuts with the same plan and the same
exact counts; its bytes are smaller by the sequence headers (section 6) and its seconds differ by load.
The 18 source files are the first run's, in `$W/runs/t8-261127-095508-idrcut/t8src/` (see the note at the end
of this section). Files: the 8 stock encodes of the spike's sweep (crew, buck, a01, n05 as libaom and SVT-AV1;
copied from `$W/runs/t8-261127-045005-idrcut`), crew libaom with global motion allowed, six new encodes made by
the script with `$W/bin/ffmpeg` (libaom 2-pass default `-g 60`; SVT-AV1 default `-g 60`; libaom four tiles;
SVT-AV1 `film-grain=8`; libaom `aq-mode 1`; SVT-AV1 10-bit), three encodes made without ref-frame MVs (tier 1 by
the plan, tier 2 forced), and the negative probe (tier 1 forced on three stock files). Cut points per file:
`auto:12` (the frame after each key frame, the last frame, 5 shown by `show_existing_frame`, 3 per tier present,
then spread). No real-world file (search section). Every cut: all decoded frames of the output against the
source's from display frame n, in ffmpeg libdav1d and libaom-av1, on the `.obu` and on an MP4 of it; the WebM of
it in libdav1d; the units that start with a shown key frame, with and without a sequence header, and the packets
ffmpeg's MP4 and WebM muxers marked key (ffprobe).

**Totals.** Cuts by the plan: 208 of 208 exact (tier 1: 53, tier 3: 155). Forced tier 2: 22 of 22 exact. Together
230 of 230, of which 139 at display frames shown by a `show_existing_frame` header (139 exact; 26 in tier 1, 15 in
forced tier 2, 98 in tier 3). All 230 outputs start with a shown key frame. Units starting with a shown key frame:
8729 over the 230 cuts, 0 without a sequence header after the pass, 8430 without one before it; MP4 and WebM
key-marked packets 8729 each. The control (same prefix, tile data not re-coded) was made for the 64 tier 1 and
tier 2 cuts with k > 0 and differs from the source in 64 of 64. No cut was refused on a file the prototype did
not refuse whole; one file was refused whole (`p10_svt`, 10-bit).

| tier | cuts | exact | at `show_existing_frame` cut points (exact) | start with a shown key frame | WebM exact | control differs | units starting with a shown key frame: without a sequence header (had none before the pass) | key-marked packets MP4, WebM | bytes added: median, largest | seconds: median, largest | output / source from the cut |
|---|---|---|---|---|---|---|---|---|---|---|---|
| tier 1 | 53 | 53 | 26 (26) | 53 | 53 | 42 of 42 | 65: 0 (0) | 65, 65 | 504 KB, 1.56 MB | 5.4, 31.8 | 1.2 to 85.6 |
| tier 3 | 155 | 155 | 98 (98) | 155 | 155 | 0 of 0 | 8598: 0 (8408) | 8598, 8598 | 2.45 MB, 28.48 MB | 17.0, 289.3 | 4.0 to 3082.6 |
| forced tier 2 | 22 | 22 | 15 (15) | 22 | 22 | 22 of 22 | 66: 0 (22) | 66, 66 | 846 KB, 1.90 MB | 5.8, 18.1 | 1.7 to 1911.5 |
| forced tier 1 (negative probe) | 28 | 6 | 19 (0) | 28 | 6 | 27 of 27 | 44: 0 (0) | 44, 44 | 649 KB, 1.32 MB | 8.3, 14.6 | 1.2 to 120.2 |

**Table A: the plan per file.** "projects" = motion projected from a slot an inter frame wrote before the cut;
"last" = no frame after the cut. `n05_svt` is a default SVT-AV1 encode on which the helper's log shows
`use_ref_frame_mvs` = 0 on all 90 frames. Where "tier 1 can start" is larger than the plan's tier 1 count (the
four files without ref-frame MVs: 88 against 80, 238 against 230), the plan gave the last 8 display frames
before the end to tier 3, which writes fewer lossless frames there.

| file | what | size | display frames | key | shown by `show_existing_frame` | frame OBUs | with `use_ref_frame_mvs` | plan: copy / tier 1 / 2 / 3 | tier 1 can start | why tier 1 cannot (display frames; one frame may have several) |
|---|---|---|---|---|---|---|---|---|---|---|
| `crew_aom` | stock libaom | 352x288 | 240 | 1 | 100 | 248 | 247 | 1 / 1 / 0 / 238 | 1 | key 1, projects 237, last 1 |
| `crew_svt` | stock SVT-AV1 | 352x288 | 240 | 1 | 119 | 240 | 239 | 1 / 1 / 0 / 238 | 1 | key 1, projects 237, last 1 |
| `buck_aom` | stock libaom | 854x480 | 240 | 3 | 103 | 249 | 246 | 3 / 3 / 0 / 234 | 3 | key 3, projects 233, last 1 |
| `buck_svt` | stock SVT-AV1 | 854x480 | 240 | 1 | 119 | 240 | 239 | 1 / 1 / 0 / 238 | 1 | key 1, projects 237, last 1 |
| `a01_aom` | stock libaom | 1280x720 | 90 | 1 | 37 | 93 | 92 | 1 / 1 / 0 / 88 | 1 | key 1, projects 87, last 1 |
| `a01_svt` | stock SVT-AV1 | 1280x720 | 90 | 1 | 44 | 90 | 89 | 1 / 1 / 0 / 88 | 1 | key 1, projects 87, last 1 |
| `n05_aom` | stock libaom | 1920x1080 | 90 | 1 | 38 | 92 | 91 | 1 / 1 / 0 / 88 | 1 | key 1, projects 87, last 1 |
| `n05_svt` | stock SVT-AV1 (wrote no ref-frame MVs) | 1920x1080 | 90 | 1 | 44 | 90 | 0 | 1 / 80 / 0 / 9 | 88 | key 1, last 1 |
| `crew_aomgm` | libaom, global motion allowed | 352x288 | 240 | 1 | 100 | 248 | 247 | 1 / 1 / 0 / 238 | 1 | key 1, projects 237, last 1 |
| `kf_aom2p` | new: libaom 2-pass default, `-g 60` | 352x288 | 150 | 3 | 54 | 161 | 158 | 3 / 3 / 0 / 144 | 3 | key 3, projects 143, last 1 |
| `kf_svt` | new: SVT-AV1 default, `-g 60` | 854x480 | 240 | 4 | 116 | 240 | 236 | 4 / 4 / 0 / 232 | 4 | key 4, projects 231, last 1 |
| `tiles_aom` | new: libaom, four tiles | 1280x720 | 90 | 1 | 37 | 93 | 92 | 1 / 0 / 0 / 89 | 0 | key 1, tiles 88, projects 87, last 1 |
| `grain_svt` | new: SVT-AV1 `film-grain=8` | 352x288 | 120 | 2 | 58 | 120 | 118 | 2 / 0 / 0 / 118 | 0 | key 2, film grain 117, projects 115, last 1 |
| `seg_aom` | new: libaom `aq-mode 1` | 352x288 | 120 | 2 | 41 | 125 | 123 | 2 / 0 / 0 / 118 | 0 | key 2, segmentation 117, projects 115, last 1 |
| `p10_svt` | new: SVT-AV1 10-bit | 352x288 | 60 | 1 | 29 | 60 | 59 | refused whole (not 8-bit 4:2:0); would be 1 / 1 / 0 / 58 | 1 | key 1, projects 57, last 1 |
| `crew_aomx` | libaom without ref-frame MVs | 352x288 | 240 | 1 | 100 | 248 | 0 | 1 / 230 / 0 / 9 | 238 | key 1, last 1 |
| `buck_svtx` | SVT-AV1 without ref-frame MVs | 854x480 | 240 | 1 | 119 | 240 | 0 | 1 / 230 / 0 / 9 | 238 | key 1, last 1 |
| `a01_aomx` | libaom without ref-frame MVs | 1280x720 | 90 | 1 | 37 | 93 | 0 | 1 / 80 / 0 / 9 | 88 | key 1, last 1 |

**Table B: the cuts per file and tier.** Seconds are the time to make the output, with three files running at a
time. "-" under control: no tier 1 cut of that file had k > 0, or the tier has no re-coded data.

| file | tier | cuts | exact | at `show_existing_frame` cut points (exact) | start with a shown key frame | WebM exact (libdav1d) | units starting with a shown key frame: without a sequence header (had none before the pass) | key-marked packets MP4, WebM | bytes added: median, largest | seconds: median, largest | lossless frames: median, largest | output / source from the cut | k: median, largest | control differs |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `crew_aom` | 1 | 1 | 1 | 0 (0) | 1 | 1 | 1: 0 (0) | 1, 1 | 111 KB, 111 KB | 2.0, 2.0 | 3, 3 | 1.2 to 1.2 | 0, 0 | - |
| `crew_aom` | 3 | 11 | 11 | 9 (9) | 11 | 11 | 1163: 0 (1152) | 1163, 1163 | 5.10 MB, 9.91 MB | 17.0, 32.4 | 109, 210 | 21.0 to 29.3 | - | - |
| `crew_svt` | 1 | 1 | 1 | 0 (0) | 1 | 1 | 1: 0 (0) | 1, 1 | 123 KB, 123 KB | 2.2, 2.2 | 3, 3 | 1.2 to 1.2 | 239, 239 | 1 of 1 |
| `crew_svt` | 3 | 11 | 11 | 6 (6) | 11 | 11 | 1199: 0 (1188) | 1199, 1199 | 5.95 MB, 10.76 MB | 15.7, 28.4 | 119, 216 | 20.1 to 28.3 | - | - |
| `buck_aom` | 1 | 3 | 3 | 0 (0) | 3 | 3 | 6: 0 (0) | 6, 6 | 410 KB, 720 KB | 4.3, 5.2 | 3, 3 | 2.6 to 7.8 | 0, 1 | 1 of 1 |
| `buck_aom` | 3 | 9 | 9 | 5 (5) | 9 | 9 | 527: 0 (513) | 527, 527 | 5.39 MB, 13.14 MB | 65.5, 161.4 | 39, 122 | 33.8 to 871.8 | - | - |
| `buck_svt` | 1 | 1 | 1 | 0 (0) | 1 | 1 | 1: 0 (0) | 1, 1 | 745 KB, 745 KB | 2.7, 2.7 | 3, 3 | 4.0 to 4.0 | 236, 236 | 1 of 1 |
| `buck_svt` | 3 | 11 | 11 | 6 (6) | 11 | 11 | 1199: 0 (1188) | 1199, 1199 | 17.00 MB, 28.48 MB | 167.9, 289.3 | 119, 216 | 134.6 to 1562.5 | - | - |
| `a01_aom` | 1 | 1 | 1 | 0 (0) | 1 | 1 | 1: 0 (0) | 1, 1 | 144 KB, 144 KB | 3.4, 3.4 | 3, 3 | 1.3 to 1.3 | 0, 0 | - |
| `a01_aom` | 3 | 11 | 11 | 8 (8) | 11 | 11 | 472: 0 (461) | 472, 472 | 2.39 MB, 4.34 MB | 40.8, 78.6 | 44, 82 | 11.3 to 16.6 | - | - |
| `a01_svt` | 1 | 1 | 1 | 0 (0) | 1 | 1 | 1: 0 (0) | 1, 1 | 257 KB, 257 KB | 5.4, 5.4 | 3, 3 | 1.4 to 1.4 | 89, 89 | 1 of 1 |
| `a01_svt` | 3 | 11 | 11 | 6 (6) | 11 | 11 | 449: 0 (438) | 449, 449 | 3.96 MB, 7.06 MB | 54.9, 92.2 | 44, 80 | 13.3 to 18.3 | - | - |
| `n05_aom` | 1 | 1 | 1 | 0 (0) | 1 | 1 | 1: 0 (0) | 1, 1 | 324 KB, 324 KB | 7.6, 7.6 | 3, 3 | 1.3 to 1.3 | 0, 0 | - |
| `n05_aom` | 3 | 11 | 11 | 8 (8) | 11 | 11 | 472: 0 (461) | 472, 472 | 4.55 MB, 8.42 MB | 86.9, 155.2 | 44, 82 | 8.3 to 13.1 | - | - |
| `n05_svt` | 1 | 9 | 9 | 6 (6) | 9 | 9 | 9: 0 (0) | 9, 9 | 1.51 MB, 1.56 MB | 24.6, 31.8 | 9, 9 | 1.4 to 11.7 | 48, 89 | 9 of 9 |
| `n05_svt` | 3 | 4 | 4 | 2 (2) | 4 | 4 | 16: 0 (12) | 16, 16 | 552 KB, 1.30 MB | 5.8, 11.9 | 3.5, 8 | 12.1 to 22.4 | - | - |
| `crew_aomgm` | 1 | 1 | 1 | 0 (0) | 1 | 1 | 1: 0 (0) | 1, 1 | 111 KB, 111 KB | 2.2, 2.2 | 3, 3 | 1.2 to 1.2 | 0, 0 | - |
| `crew_aomgm` | 3 | 11 | 11 | 9 (9) | 11 | 11 | 1163: 0 (1152) | 1163, 1163 | 5.10 MB, 9.91 MB | 17.2, 32.5 | 109, 210 | 21.1 to 29.4 | - | - |
| `kf_aom2p` | 1 | 3 | 3 | 0 (0) | 3 | 3 | 6: 0 (0) | 6, 6 | 144 KB, 162 KB | 1.6, 1.7 | 3, 3 | 1.4 to 3.2 | 0, 0 | - |
| `kf_aom2p` | 3 | 9 | 9 | 6 (6) | 9 | 9 | 269: 0 (251) | 269, 269 | 1.32 MB, 2.45 MB | 5.0, 8.0 | 26, 50 | 4.5 to 34.3 | - | - |
| `kf_svt` | 1 | 4 | 4 | 0 (0) | 4 | 4 | 10: 0 (0) | 10, 10 | 406 KB, 744 KB | 4.2, 4.5 | 3.0, 3 | 2.5 to 10.9 | 59.0, 59 | 4 of 4 |
| `kf_svt` | 3 | 8 | 8 | 6 (6) | 8 | 8 | 248: 0 (230) | 248, 248 | 3.73 MB, 7.90 MB | 41.2, 77.9 | 30.0, 58 | 8.9 to 1416.6 | - | - |
| `tiles_aom` | 3 | 12 | 12 | 6 (6) | 12 | 12 | 563: 0 (551) | 563, 563 | 2.57 MB, 4.68 MB | 47.4, 89.6 | 47.5, 89 | 11.0 to 16.6 | - | - |
| `grain_svt` | 3 | 12 | 12 | 8 (8) | 12 | 12 | 421: 0 (404) | 421, 421 | 2.01 MB, 3.53 MB | 4.7, 8.6 | 33.0, 59 | 8.6 to 46.1 | - | - |
| `seg_aom` | 3 | 12 | 12 | 7 (7) | 12 | 12 | 389: 0 (371) | 389, 389 | 1.40 MB, 2.82 MB | 4.4, 9.0 | 29.5, 59 | 4.0 to 32.8 | - | - |
| `crew_aomx` | 1 | 9 | 9 | 6 (6) | 9 | 9 | 9: 0 (0) | 9, 9 | 423 KB, 502 KB | 3.4, 4.5 | 9, 9 | 1.2 to 14.5 | 103, 144 | 8 of 8 |
| `crew_aomx` | 3 | 4 | 4 | 2 (2) | 4 | 4 | 16: 0 (12) | 16, 16 | 162 KB, 372 KB | 0.6, 1.4 | 3.5, 8 | 24.5 to 51.5 | - | - |
| `buck_svtx` | 1 | 9 | 9 | 7 (7) | 9 | 9 | 9: 0 (0) | 9, 9 | 1.12 MB, 1.33 MB | 13.5, 14.8 | 9, 9 | 4.0 to 85.6 | 121, 238 | 9 of 9 |
| `buck_svtx` | 3 | 4 | 4 | 2 (2) | 4 | 4 | 16: 0 (12) | 16, 16 | 517 KB, 1.18 MB | 5.1, 11.7 | 3.5, 8 | 361.7 to 3082.6 | - | - |
| `a01_aomx` | 1 | 9 | 9 | 7 (7) | 9 | 9 | 9: 0 (0) | 9, 9 | 506 KB, 518 KB | 10.2, 10.4 | 9, 9 | 1.3 to 10.5 | 44, 77 | 8 of 8 |
| `a01_aomx` | 3 | 4 | 4 | 2 (2) | 4 | 4 | 16: 0 (12) | 16, 16 | 198 KB, 449 KB | 2.7, 7.2 | 3.5, 8 | 11.1 to 21.2 | - | - |
| `crew_aomx` | 2 (forced) | 11 | 11 | 7 (7) | 11 | 11 | 33: 0 (11) | 33, 33 | 514 KB, 614 KB | 3.8, 3.9 | 11, 11 | 1.7 to 82.2 | 100, 170 | 11 of 11 |
| `buck_svtx` | 2 (forced) | 11 | 11 | 8 (8) | 11 | 11 | 33: 0 (11) | 33, 33 | 1.59 MB, 1.90 MB | 17.1, 18.1 | 11, 11 | 7.0 to 1911.5 | 115, 233 | 11 of 11 |

**Table C: the helper's one pass over each source, seconds.** `crew_aom` 1.7, `crew_svt` 1.9, `buck_aom` 1.9, `buck_svt` 1.6, `a01_aom` 1.5, `a01_svt` 2.7, `n05_aom` 3.5, `n05_svt` 8.7, `crew_aomgm` 1.7, `kf_aom2p` 1.3, `kf_svt` 1.7, `tiles_aom` 1.6, `grain_svt` 1.1, `seg_aom` 0.9, `p10_svt` 0.4, `crew_aomx` 1.8, `buck_svtx` 1.5, `a01_aomx` 1.4.

**Cut points shown by `show_existing_frame`, per file, among the cuts by the plan:** `crew_aom` 9, `crew_svt` 6,
`buck_aom` 5, `buck_svt` 6, `a01_aom` 8, `a01_svt` 6, `n05_aom` 8, `n05_svt` 8, `crew_aomgm` 9, `kf_aom2p` 6,
`kf_svt` 6, `tiles_aom` 6, `grain_svt` 8, `seg_aom` 7, `crew_aomx` 8, `buck_svtx` 9, `a01_aomx` 9; `p10_svt` has
29 such display frames and no cut (refused whole). On the nine default encodes with ref-frame MVs all of these
are tier 3 cuts: the one frame per key frame that tier 1 can start there is a `show_frame` frame in every case,
so tier 1 at a `show_existing_frame` cut point (the lone header's unit left out) ran only on the four files
without ref-frame MVs (26 cuts) and under forced tier 2 (15).

**The negative probe (tier 1 forced).** `--force-tier 1` on `crew_aom`, `a01_svt` and `kf_svt`, the last
display frame skipped: 28 cuts, 22 at frames where the plan refuses tier 1 (0 of 22 exact) and 6 at frames where
it allows it (6 of 6 exact: display frame 1 of each file and 61, 121, 181 of `kf_svt`). The first run of the
sweep stopped on these three files with an `IndexError` at the last display frame; this run has no such stop.

**Where the sweep's source files are.** The driver puts a link `src` to the shared media folder into every
compute's output directory, and the sweep script wrote its 18 `.obu` files and one pass log to `$OUT/src/`, that
is into `$W/media/src/`. Job 261127-120007-idrcut moved those 19 files to
`$W/runs/t8-261127-095508-idrcut/t8src/` (byte-compared before the removal; the sha256 prefixes equal the ones in
`summary.txt`) and changed the script to write to `$OUT/t8src/`. The paths inside the sweep's logs still say
`src/`. Nothing else in the media folder was touched; it holds 208 files as before the sweep.

## Left open

- Chromium: the seek probe ran on 8 cuts (section 4); whether Chromium flushes libdav1d on a seek was not read
  in Chromium's source. The other
  tier 3 and tier 2 cuts of the sweep were not loaded in Chromium.
- `hidden_frame` copies the lossless frame's later header bits and compares no sequence-header field beyond
  those of section 2, tier 3.
- A `show_existing_frame` header that shows a key frame: the prototype's plan does not bar tier 1 there
  (section 1); none of the files has one.
- Container input and the source's times on the output are designed (section 4), not built.
- Helper-free tier 3 needs the lossless frame's header length without the helper (section 3); not built.
- Film grain in tier 1 was refused as the spike refused it; whether it could be carried was not examined.
- Loop-filter deltas taken from a primary reference written before the cut [C23] are not tested by the plan's
  rule (the spike did not either); the md5 comparison would show a miss, and none showed in the sweep's 75 tier 1
  and tier 2 cuts.
- High bit depth: the prototype refuses the 10-bit file whole, so tier 3 on such a source is not measured.
- The plan's rule for tier 1 refuses a superset of the frames that really project (section 2). The forced probe
  found no frame where the rule refuses and tier 1 is exact (0 of 22), so the sweep shows no reach lost to that.

## Files (all under `spikes/av1/`)

`tiers.py` (the plan and the three tiers; imports `cut.py` and `repack.py`), `sweep_tiers.sh` and
`summary_tiers.py` (the compute and its summary), `cut.py` (two additions: the sequence-header parse reads the
colour configuration and the film-grain flag; a re-serialised frame gets `apply_grain` = 0 under a film-grain
sequence header), the spike's `build.sh`, patch, `repack.py` and `sweep.sh` unchanged. Attempt 2: `tiers.py`
(`with_seq_headers`, `--seq-every`, the sync-unit and key-packet counts), `pw-seek.cjs` (the seek probe, made
from `harness/chromium-video/pw-join.cjs`: load frame first, `seeked` against `error` against a 60 s wait,
milliseconds per seek), `seekprobe.py` (cases, own sample parse with PyAV, summary), `compute_attempt2.sh`; after its run, `summary_tiers.py`
(a cut without a `lossless` count no longer stops the summary) and `design_tables.py` (the "Sweep" tables from
`summary.json`). Between the two runs of the sweep: `sweep_tiers.sh` writes its encodes to `$OUT/t8src/`, and
`tiers.py` skips the last display frame under `--force-tier 1`.

## Citations

libaom v3.12.1, upstream lines. Files: `decodeframe` = `av1/decoder/decodeframe.c`, `mvref` =
`av1/common/mvref_common.c`, `common_int` = `av1/common/av1_common_int.h`.

| key | section | statement | libaom v3.12.1 file | lines | specification |
|---|---|---|---|---|---|
| C1 | 1, 4, 7 | first frame is a shown key frame; a temporal unit shows exactly one frame; the first temporal unit holds a sequence header OBU before the first frame header OBU | none (libaom has no such check) | - | 7.5: "The first frame header must have frame_type equal to KEY_FRAME and show_frame equal to 1." and "Each temporal unit must have exactly one shown frame." (both under "If scalability is not being used"); and "The first temporal unit of a coded video sequence must contain one or more sequence header OBUs before the first frame header OBU." |
| C2 | 1 | `show_existing_frame` reads a 3-bit slot number and shows that slot's frame | `decodeframe` | 4520, 4527-4532, 4558, 4564 | 5.9.2 |
| C3 | 1 | the slot's frame must be showable, else an error | `decodeframe` | 4567-4573 | 6.8.2: "It is a requirement of bitstream conformance that when show_existing_frame is used to show a previous frame, that the value of showable_frame for the previous frame was equal to 1." |
| C4 | 1 | showing a frame that is not a key frame refreshes no slot | `decodeframe` | 4559, 4580-4586 | 5.9.2 (the `show_existing_frame` branch sets `refresh_frame_flags` = 0) |
| C5 | 1 | showing a key frame resets the decoder state and refreshes all eight slots | `decodeframe` | 4559, 4578, 4582-4583, 4438-4463, 5224-5226 | 5.9.2 (refresh of all slots), 7.4 (invokes 7.21, then 7.20), 7.21 |
| C6 | 1 | `showable_frame` is implied for a shown frame (1 unless it is a key frame), read for a hidden one, and stored with the slot's frame | `decodeframe` | 4617-4626 | 5.9.2 |
| C7 | 2 | a shown key frame refreshes all eight slots; a hidden key frame reads its refresh flags | `decodeframe` | 4742-4747 | 5.9.2 |
| C8 | 2 | an intra-only frame may not have refresh flags 0xFF | `decodeframe` | 4757-4762 | 6.8.2: "If frame_type is equal to INTRA_ONLY_FRAME, it is a requirement of bitstream conformance that refresh_frame_flags is not equal to 0xff." |
| C9 | 2, 5 | `use_ref_frame_mvs` is one bit on an inter frame when the frame is not error resilient and the sequence header enables ref-frame MVs and order hints, else 0 | `decodeframe`; `common_int` | 4853, 4856, 4960-4965; 1215-1220 | 5.9.2 |
| C10 | 2 | the projection runs before the tiles, only with that flag | `decodeframe` | 5236-5237 | 5.9.2 (the gate on the flag, before `tile_info`), 7.9.1 |
| C11 | 2 | projection order, conditions and the budget of 3 | `mvref`; `common_int` | 1039-1070; 105 | 7.9.1 |
| C12 | 2, 5 | a projection returns 0 when the slot's frame was a key or intra-only frame or has other `mi_rows` / `mi_cols` | `mvref` | 921-931 | 7.9.2: "If RefMiRows[ srcIdx ] is not equal to MiRows, RefMiCols[ srcIdx ] is not equal to MiCols, or RefFrameType[ srcIdx ] is equal to INTRA_ONLY_FRAME or KEY_FRAME, the process exits at this point, with the output set equal to 0." |
| C13 | 2, 5 | the projection reads the slot's order hint, saved reference order hints and saved labels and vectors | `mvref` | 933-935, 940-944, 948, 954-960 | 7.9.2 |
| C14 | 2 | an entry is used only with distances within `MAX_FRAME_DISTANCE`; the vector and the distance are written | `mvref`; `av1/common/enums.h` | 962-980; 67-68 | 7.9.2 |
| C15 | 2 | the projected field is read by the temporal candidate, with the current frame's reference order hints | `mvref` | 342-346, 352-356, 362-363 | 7.10.2.6 (called from 7.10.2.5) |
| C16 | 2, 5 | what a frame saves per 8x8: label and vector, kept only for an inter reference with `ref_frame_side` 0 and components within `REFMVS_LIMIT`; second reference wins | `mvref`; `av1/common/mvref_common.h` | 41-73 (44-48, 54-55, 57-68); 27 | 7.19 |
| C17 | 5 | `ref_frame_side`: 1 when the reference buffer's order hint is after the frame's, -1 when equal, else 0 | `mvref` | 990-1009 | 7.19 |
| C18 | 5 | an intra frame saves label "none"; saving happens only with the sequence header's ref-frame MVs on | `av1/decoder/decodemv.c` | 1552-1568, 1577-1585 | 7.19 (the label; the sequence-header condition is libaom's only) |
| C19 | 2, 5 | a slot keeps the frame's order hint, its seven references' buffer order hints and its frame type | `mvref`; `decodeframe` | 843-856; 4981, 4985 | 7.20 |
| C20 | 2, 5 | tables: defaults with no primary reference, else the primary reference's saved tables; saved to the slot at frame end | `decodeframe` | 5241-5246; 5384-5387, 5401-5402 | 5.9.2 (`load_cdfs`), 7.20 (`save_cdfs`) |
| C21 | 2 | no primary reference resets segmentation features, loop-filter deltas and tables | `decodeframe`; `av1/common/entropymode.c` | 5055-5056; 1074-1093 | 5.9.2 (the call of `setup_past_independence`), 6.8.2 (its body) |
| C22 | 2, 5, 7 | the segmentation map and features come from the primary reference | `decodeframe` | 4952, 4854; 1450-1456, 1500-1503 | 5.9.14; the load is `load_previous` (5.9.2 call, 6.8.2, 7.21) |
| C23 | 2, 5 | loop-filter deltas are loaded from the primary reference; a coded-lossless frame stores default deltas | `decodeframe` | 4952, 4854; 1709-1722 | 5.9.11 (coded-lossless defaults); the load is `load_previous` (6.8.2, 7.21) |
| C24 | 2, 5, 7 | global-motion parameters are coded against the primary reference's saved ones, defaults with none | `decodeframe` | 4952, 4854; 4373-4379, 5134 | 5.9.24, 5.9.25; `PrevGmParams` is set in `load_previous` (6.8.2) |
| C25 | 2, 5 | lossless: q index 0 and all delta q 0, per segment; coded lossless when every segment is | `decodeframe`; `av1/encoder/encodeframe.c`; `common_int` | 5082-5089; 1938-1944; 1853-1866 | 5.9.2 (CodedLossless) |
| C26 | 2 | libaom's encoder has ref-frame MVs on by default, per frame unless the caller passes a flag, and writes the bit | `av1/av1_cx_iface.c`; `av1/encoder/encoder.c`; `av1/encoder/encode_strategy.c`; `av1/encoder/bitstream.c` | 302-303, 1191-1192, 1199; 539, 5384-5385, 3613-3617; 157; 3160-3163 | - |
| C29 | 2, 5 | `primary_ref_frame` is read only on a frame that is neither error resilient nor intra; else none (7) | `decodeframe`; `common_int` | 4660, 4713-4715; 66 | 5.9.2 |
| C30 | 4, 8 | MP4 sync sample: first frame a shown key frame, a sequence header OBU before the first frame header | none | - | AV1-ISOBMFF v1.3.0, 2.4: "Its first frame is a Key Frame that has show_frame flag set to 1," and "It contains a Sequence Header OBU before the first Frame Header OBU." |
| C34 | 4 | an MP4 sample is one temporal unit | none | - | AV1-ISOBMFF v1.3.0, 2.4: "the sample data SHALL be a sequence of OBUs forming a Temporal Unit," |
| C35 | 4 | a Matroska Block is one temporal unit | none | - | AV1 Codec Mapping for Matroska (github.com/ietf-wg-cellar/matroska-specification, `codec/av1.md`, "version 1 of this document", read 2026-11-27), "Block Data": "Each Block contains one Temporal Unit containing one or more OBUs." |
| C36 | 4, 8 | a Matroska SimpleBlock marked keyframe holds a frame OBU, its first frame OBU is a key frame, and it holds a sequence header OBU | none | - | same document, "Block Data": "A SimpleBlock MUST NOT be marked as a Keyframe if it doesn't contain a Frame OBU." / "A SimpleBlock MUST NOT be marked as a Keyframe if the first Frame OBU doesn't have a [frame_type] of KEY_FRAME." / "A SimpleBlock MUST NOT be marked as a Keyframe if it doesn't contain a Sequence Header OBU." (the document does not say where in the block the sequence header sits) |
| C37 | 4 | libdav1d: a flush drops the held sequence header; a frame or frame-header OBU with none held goes to the error exit, which returns EINVAL (22); `gen_picture` returns that negative result and `dav1d_send_data` returns `gen_picture`'s, `DAV1D_ERR(e)` being `-(e)`, so -22 | dav1d (code.videolan.org/videolan/dav1d, commit 114adddfa8b6 of 2026-11-26, cloned to `$W/scratch/261127-163008-idrcut/dav1d`; not libaom): `src/lib.c`; `src/obu.c`; `include/dav1d/common.h` | 517, 534-536, 411-423, 442-446; 1277-1279, 1718-1722; 57-58 | - |
| C31 | 2, 5 | film-grain parameters are read in the header of a shown or showable frame when the sequence header has them, and kept with the frame; an inter frame with `update_grain` 0 loads them from the slot `film_grain_params_ref_idx` names | `decodeframe` | 4072-4082, 5136-5138; 3907-3928, 3948, 3957-3959 | 5.9.30: "if ( frame_type == INTER_FRAME ) update_grain f(1) else update_grain = 1 / if ( !update_grain ) { film_grain_params_ref_idx f(3) ... load_grain_params( film_grain_params_ref_idx )" |
| C32 | 5 | libaom's encoder: block symbols written by `pack_inter_mode_mvs`, called through `write_mbmi_b` and `write_modes_b` under `av1_pack_bitstream`; modes chosen in `pick_sb_modes` under `av1_rd_pick_partition`; residual made in `encode_superblock` | `av1/encoder/bitstream.c`; `av1/encoder/partition_search.c` | 4273, 4386 (`write_tiles_in_tg_obus`, 4162), 4190 (`pack_tiles_in_tg_obus`, 4129), 4151 (`write_tile_obu`, 3955), 4011 (`av1_pack_tile_info`, 3836), 3862 (`write_modes`, 1731), 1767 (`write_modes_sb`, 1609), 1651 (`write_modes_b`, 1484), 1516 (`write_mbmi_b`, 1373), 1391 (`pack_inter_mode_mvs`, 1092); 5480, 5667 (`none_partition_search`, 4306), 4341, 5711 (`rectangular_partition_search`, 3507), 3583 and 3607 (`rd_pick_rect_partition`, 3458), 3472 (`pick_sb_modes`); 389, 493-494, 830, 1438 | - |
| C38 | 2, 5, 7 | which frame-header fields are read, and in what width, under the sequence header: `allow_screen_content_tools` read only when `seq_force_screen_content_tools` is SELECT, else set to it; `force_integer_mv` read only when `allow_screen_content_tools` is 1 and `seq_force_integer_mv` is SELECT; `frame_size_override_flag` one bit; `order_hint` in `order_hint_bits_minus_1` + 1 bits; `use_superres` read only when `enable_superres`; `render_and_frame_size_different` one bit; on an intra frame `allow_intrabc` read only with `allow_screen_content_tools` and no superres scaling; `disable_frame_end_update_cdf` read only when neither `reduced_still_picture_header` nor `disable_cdf_update` | `decodeframe` | sequence header 4274-4293, 4296; frame header 4640-4656, 4705, 4707-4708, 4849-4852, 4861-4863, 1978-2000 (with 1887-1896, 1878-1884), 4989-4997 | 5.5 (`seq_force_screen_content_tools`, `seq_force_integer_mv`, `order_hint_bits_minus_1`: "OrderHintBits = order_hint_bits_minus_1 + 1", `enable_superres`); 5.9.2: "if ( seq_force_screen_content_tools == SELECT_SCREEN_CONTENT_TOOLS ) { allow_screen_content_tools f(1) } else { allow_screen_content_tools = seq_force_screen_content_tools }", "if ( allow_screen_content_tools ) { if ( seq_force_integer_mv == SELECT_INTEGER_MV ) { force_integer_mv f(1)", "frame_size_override_flag f(1)", "order_hint f(OrderHintBits)", "if ( allow_screen_content_tools && UpscaledWidth == FrameWidth ) { allow_intrabc f(1)", "if ( reduced_still_picture_header \|\| disable_cdf_update ) disable_frame_end_update_cdf = 1 else disable_frame_end_update_cdf f(1)"; 5.9.6: "render_and_frame_size_different f(1)"; 5.9.8: "if ( enable_superres ) use_superres f(1) else use_superres = 0" |
| C39 | 5 | `disable_frame_end_update_cdf` = 1: no end-of-frame update of the tables, so the tables saved at frame end [C20] are the ones the frame started with | `decodeframe` | 4989-4997, 5384-5387, 5401-5402 | 6.8.2: "disable_frame_end_update_cdf equal to 1 indicates that the end of frame CDF update is disabled;" |
| C33 | search, 5 | libaom's external partition interface, whole-tree mode | `aom/aom_external_partition.h`; `aom/aomcx.h` | 88-97, 408; 1377 | - |
| C40 | 5 | libaom's bitstream inspection: a build switch, off by default; its per-block record holds two reference labels and two vectors | `build/cmake/aom_config_defaults.cmake`; `av1/decoder/inspection.h` | 115; 27-38 | - |
| C41 | 5 | the interintra syntax element is read for an inter block only when the sequence header's `enable_interintra_compound` is 1 | `av1/decoder/decodemv.c` | 1383 | - |
| C42 | 5 | palette syntax is read for a block only when the frame's `allow_screen_content_tools` is 1 | `av1/decoder/decodemv.c`; `av1/common/blockd.h` | 839, 1102; 1498-1501 | - |
| C43 | 5 | a NEWMV vector is a candidate plus a coded difference; per component the difference's fraction is read unless the precision is none, and its eighth-pel bit only when the precision is high (else it is 1); `force_integer_mv` sets the precision to none | `av1/decoder/decodemv.c` | 845-900, 1118-1130 (1123-1125) | - |
| C44 | 5 | libaom's encoder sets `frame_id_numbers_present_flag` in its sequence header when error resilient mode is on (and not reduced still picture, not large-scale tile) | `av1/encoder/encoder.c` | 504-507 | - |
| C45 | 5 | the default coefficient tables are chosen by `base_q_idx` (four classes, the first up to 20); `setup_past_independence` loads them | `av1/common/entropy.c`; `av1/common/entropymode.c` | 24-32; 1089 | - |
| C46 | 5 | where reference order hints reach block decoding: the sign bias (set from the order hints, read by the spatial candidate lists), the temporal candidates (with `use_ref_frame_mvs`), skip mode (set up from the order hints, used when `skip_mode_present`), the distance-weighted compound weights (compound blocks) | `av1/common/mvref_common.c`; `av1/common/reconinter.c`; `av1/decoder/decodemv.c` | 858-872, 436-437, 456-457, 329-363, 1242-1310; 671-696; 1428-1448 | - |
| C47 | 5 | a NEWMV or NEAR block reads a reference-vector index symbol only while its candidate count is larger than the index + 1, so the number of symbols read depends on the candidate list | `av1/decoder/decodemv.c` | 196-225 | - |
| C48 | 5 | libaom's speed features AND the sequence header's masked compound, interintra, distance-weighted compound and dual filter switches with speed-feature flags while the sequence header is not locked | `av1/encoder/speed_features.c` | 2373-2378, 2451-2463 | - |
| C49 | 5 | libaom's encoder sets its sequence parameter `force_screen_content_tools` to 2 (select); `av1_set_screen_content_options` copies a value other than select into `allow_screen_content_tools`, and with select sets 1 for content marked screen, 0 in realtime mode or non-RD pick mode without hybrid intra, else from a count over the picture; `encode_strategy.c` calls it only when the frame is KEY_FRAME or INTRA_ONLY_FRAME (one pass or second pass, not the stats stage) | `av1/encoder/encoder.c`; `av1/encoder/encode_strategy.c` | 501; 1919-2006 (1923-1927, 1929-1935, 1937-1940, 1947-1951, 1997); 1666-1673 | - |
| C50 | 5 | per inter block: the compound group and distance-weighted symbols are read only for a compound block; interintra is read for a block allowed it when the sequence enables it; with a switchable filter the second filter symbol is read only when `enable_dual_filter` | `av1/decoder/decodemv.c` | 1428-1448, 1383-1386, 1033-1060 | - |

Keys C27 and C28 are not used. C38 and C39 were added in attempt 3, with the sections check 261128-141510-idrcut
named for those statements. Specification section numbers: the published page
(aomediacodec.github.io/av1-spec, working-draft HTML, modified 2023-05-25) has headings without numbers. The
author read 7.5 with both quoted sentences, 6.8.2 with the quoted sentence of C3, 7.9 and 7.9.2, 7.10.2.5 and
7.10.2.6 on 2026-11-27, and the C12 sentence is the one review 261127-075501-idrcut fetched (`run/notes/T8.md`).
Check 261127-121007-idrcut numbered the page's table of contents by its nesting, compared that with every
"section N" reference in the text, and found every number cited here to be the right heading, 5.9.2, 5.9.11,
5.9.14, 5.9.24, 5.9.25 and 5.9.30 among them; it read the bodies of 7.19, 7.20 and 7.21 and reported them as
agreeing with C16 to C19 (`run/reports/T8-design-261127-121007-idrcut-E1.md`). The section numbers this attempt
moved (C4, C5, C8, C10, C20, C21, C22 to C24) and the C8 sentence are taken from that table.

The budget of C11 is written in the specification as "The variable refStamp (that limits how many reference
frames have to be projected) is set equal to MFMV_STACK_SIZE - 2." (7.9.1), and in libaom as
`MFMV_STACK_SIZE - 1` with the test `ref_stamp >= 0`. The two forms are equivalent: libaom counts LAST (one
decrement at `mvref` 1049 whenever LAST's buffer exists, projected or not), the specification does not count
LAST, and after LAST both hold 1 [C11].
