# VP9 exact start: design (T7, phase `design`)

Status: design with a prototype under `spikes/vp9/`. All numbers are author-run on the Linux test machine (ffmpeg n9.0.2, decoders
`vp9` and `libvpx-vp9`). The sweep over every display frame of the ten files ran as compute
t7-261127-073510-idrcut; its tables are in the section "Sweep" at the end (filled by job 261127-083506-idrcut,
with a quick container run of that job). Nothing here is in `tool/` yet.

libvpx citations are to v1.15.2 (`https://chromium.googlesource.com/webm/libvpx`, tag `v1.15.2`). The spike's
checkout carries `spikes/vp9/libvpx-statedump.patch`, which touches only `vp9/decoder/vp9_decoder.c`, in two
hunks (`@@ -334,6 +334,10 @@` and `@@ -483,6 +487,61 @@`): 4 lines added before upstream line 337 and 55 more
before upstream line 486. So upstream lines 337 to 485 are 4 higher in the patched file and upstream lines from
486 on are 59 higher. This design cites upstream numbers everywhere; the patched number is given beside it once,
at C19.

How to read this design (attempt 2, job 261127-093007-idrcut, a text-only change). A statement about the codec
carries a key `[Cn]` into the section "Citations" at the end, one numbered row per statement with the libvpx
v1.15.2 file and lines; every line listed there was opened in job 261127-093007-idrcut with
`git show v1.15.2:<file>` in `$W/scratch/261127-045004-idrcut/src/libvpx` (upstream numbering). The VP9
specification is not cited: it is not on the Linux test machine. A statement that starts "the prototype" or "the tool" says what
this code does or will do, not what the codec is. A statement with a count of files, frames, cuts or bytes is a
measurement on the ten files, author-run.

Attempt 3 (job 261127-095506-idrcut, a text-only change; no decision, measured number or measurement table
changed, nothing under `spikes/vp9/` or `tool/` touched): the lines added to rows C5, C9, C19, C20 and C21 and the
new row C30 were opened in job 261127-095506-idrcut the same way; the sentence on the patch above is corrected.

## Search for what already exists (before the code of this phase)
- This repository: `spikes/vp9/vp9cut.py` (the spike; parses only the start of the uncompressed header) and
  `harness/t7check.py` (the checker's; first bits of the header). No compressed-header reader.
- ffmpeg in the work area: bitstream filters `trace_headers`, `vp9_metadata`, `vp9_superframe`,
  `vp9_superframe_split`, `vp9_raw_reorder`. What `trace_headers` printed, run on one file in job
  261127-095506-idrcut (`ffmpeg -i enc_r_crew_cif.ivf -c copy -bsf:v trace_headers -f null -`, author-run): 98
  frames, each ending with `header_size_in_bytes` and the zero bits that pad the uncompressed header; in 98 of 98
  nothing of the compressed header (the probability deltas) follows.
- PyPI (`uv pip install --dry-run vp9 vp9-parser pyvp9`): no such packages. The venv has PyAV and bitstring only.
- Web search, 2026-11-27, "python VP9 bitstream parser compressed header probabilities": GStreamer's
  `GstCodecs.Vp9StatefulParser` (C, reachable from Python through PyGObject) reads both headers; it needs a
  GStreamer install, which the tool does not have and the H.264 mode does not need. The Rust crate `vp9-parser`
  and WebRTC's `vp9_uncompressed_header_parser` read the uncompressed header only. No pure-Python reader of the
  compressed header was found.
- Web search, 2026-11-27, "VP9 frame accurate cut without full re-encode lossless head": smartcut (lists VP9),
  LosslessCut, avcut, SolveigMM. All re-encode the head of the cut up to the next keyframe with a lossy encoder (or
  cut on keyframes only). None found that re-encodes the head lossless, and none that restores decoder state.
- Result: the header reader is written here (`spikes/vp9/vp9hdr.py`, about 250 lines, no dependency); the lossless
  encoder stays libvpx through ffmpeg, as in the spike; the containers stay ffmpeg/PyAV.

## 1. Cut points are display frames
A cut point is a display frame index N: 0 is the first shown frame of the source, every shown frame counts, a
show-existing frame included. This is how the H.264 tool names frames.

What the format gives:
- A packet may hold several frames. It then ends with a superframe index: a marker byte whose low 3 bits are the
  frame count minus 1, and one size per frame; the decoder decodes the frames in that order [C1].
- A frame is shown or hidden by the `show_frame` bit of its header; a hidden frame is decoded and gives no
  picture out [C2].
- A show-existing frame is a header only: one bit and a 3-bit slot number. It shows the picture in that slot,
  refreshes no slot, and the frame ends there [C3].
The format does NOT say that a packet holds exactly one shown frame, that the shown frame comes last, or that a
show-existing frame is a packet of its own: the superframe parse takes any 1 to 8 frames in any order [C1].

What only these files' encoder did (libvpx through ffmpeg, and the WebM project's test vectors), observed on the
ten files and not a rule of the codec: one packet holds exactly one shown frame, as its last frame; hidden frames
ride in front of the shown frame in a superframe, and a show-existing frame is a packet of its own. Where that
holds, display frame d is packet d, and the output's packet count equals the source's from N. The prototype
checks this on every packet and refuses the file otherwise (`vp9tiers.py`, class `Source`, line 58: "packet %d
does not hold exactly one shown frame as its last frame"); the spike's decode-order index n survives only inside
`vp9cut.cut`.

## 2. Reach: three tiers
For display frame N, with K the next keyframe packet after N (or none):

| method | what is written | when |
|---|---|---|
| `copy` | the packets from N, untouched | packet N starts with a keyframe |
| `tier1` | one superframe [hidden lossless keyframe, hidden lossless intra-only frames, hidden state frames, the source's shown frame of packet N], then the packets after N | the spike's start works at N |
| `tier2` | display frames N..m-1 re-encoded lossless (`ffmpeg -c:v libvpx-vp9 -lossless 1 -lag-in-frames 0 -auto-alt-ref 0`), then the tier-1 superframe at m, then the packets after m | m is the first frame after N and before K that tier 1 can start |
| `tier3` | display frames N..K-1 (or to the end) re-encoded lossless, then the packets from K | no such m |

The codec facts the table's words rest on:
- A keyframe may be hidden: `frame_type` and `show_frame` are two separate header bits [C15]. An intra-only frame
  is always hidden (the bit is read only when `show_frame` is 0) and names the slots it refreshes [C14].
- A frame is lossless when its base quantiser index and its three quantiser deltas are all 0; its residual is
  then the 4x4 Walsh-Hadamard transform [C13]. The prototype asks for such frames with ffmpeg's `-lossless 1`.
  On the encoder side, libvpx with its `lossless` setting on sets the lowest and the highest quantiser index
  it allows to 0 (`vp9/vp9_cx_iface.c` lines 552-555), sets the three deltas to 0 whenever it sets the base
  index, unless the separate uv-delta option is non-zero (`vp9/encoder/vp9_quantize.c` 296-301), and chooses the
  Walsh-Hadamard transform by the same four-zero test (`vp9/encoder/vp9_encodeframe.c` 6083-6084, 6094, 6096)
  [C30]. That the frames the prototype gets this way are lossless is measured, not taken from those lines: the
  130 tier-2 and 435 tier-3 cuts of the sweep are exact in both decoders ("Sweep").

Why each joint is sound:
- The tier-1 superframe opens with a keyframe. A keyframe does two separate things. (i) It refreshes all eight
  reference slots: `pbi->refresh_frame_flags = (1 << REF_FRAMES) - 1` (`vp9/decoder/vp9_decodeframe.c` line 2694)
  [C4]. (ii) It calls `vp9_setup_past_independence` (`vp9/common/vp9_entropymode.c` lines 424-469, called from
  `vp9_decodeframe.c` 2819-2820 when `frame_is_intra_only(cm)`, which is true for a keyframe:
  `vp9/common/vp9_onyxc_int.h` 363-365), which resets all four probability contexts, the loop-filter deltas and the
  segment features: segment features cleared 430, default loop-filter deltas 440-442, all contexts reset on a
  keyframe 452-455, `frame_context_idx = 0` 468 [C5]. That function resets no slot; the slots are (i) alone. So
  what the lossless head left in the decoder does not reach frame m, and the head needs nothing from the source.
- The frame decoded just before m is, in the output as in the source, a hidden frame, so
  `use_prev_frame_mvs` is 0 for m in both (`vp9/decoder/vp9_decodeframe.c` lines 2986-2989; `last_show_frame` is
  set at `vp9/decoder/vp9_decoder.c` line 479) [C6].
- Tier 3 ends on the source's own keyframe K, or on the end of the stream. The copied part reads no decoder
  state, because K resets the slots and the contexts as above [C4] [C5] and the frame after K has
  `use_prev_frame_mvs` 0 (`last_frame_type != KEY_FRAME` fails, line 2989) [C6].

The prototype's tier 1 cannot start a frame for one of these reasons (each sends the frame to tier 2 or 3, none
is a refusal of the cut). Each reason is a limit of the prototype; the codec fact behind it is cited:
- the frame reads the motion vectors of a shown predecessor: `use_prev_frame_mvs` is 1 only when the previous
  decoded frame was shown, was not intra-only and not a keyframe, and had the same size (2986-2989) [C6]; the
  prototype puts hidden frames in front of frame n, which cannot stand in for a shown one;
- the frame adapts and directly follows a keyframe: the coefficient adaptation takes another update factor when
  `last_frame_type == KEY_FRAME` (`vp9/common/vp9_entropy.c` lines 1088-1097) [C7], and in the output the frame
  in front of n is not the source's keyframe;
- a context the frame needs is unknown to the header reader (section 3);
- a context differs from the defaults in the uv-mode probabilities or in an even motion-vector probability.
  Neither can be written by a header: `read_compressed_header` (`vp9_decodeframe.c` 2866-2912) never reads
  uv-mode probabilities, which change only by adaptation (`vp9_entropymode.c` 369-370) [C8]; `update_mv_probs`
  (`vp9_decodeframe.c` 135-139) writes `(literal << 1) | 1` at line 138, always an odd value, and every
  motion-vector probability the compressed header updates goes through it (`read_mv_probs`, 141-166, each
  update at 144-165; called once, at 2910) [C9];
- the file uses segmentation. A frame with segmentation on can take its segment map from the previous frame's
  (`vp9/decoder/vp9_decodemv.c` 146-165) [C12]; the prototype does not restore that map (`vp9cut.py` line 433);
- more than 7 hidden frames would be needed. The superframe index holds a 3-bit frame count,
  `frames = (marker & 0x7) + 1` (`vp9/decoder/vp9_decoder.c` `vp9_parse_superframe_index`, from line 529; the
  count at 546), so a packet holds at most 8 frames: 7 hidden ones and the shown frame [C10]. The prototype
  writes its start as one packet (`vp9cut.py` line 472);
- the frame is wider than 4096. A tile column is at most 64 superblocks of 64 pixels wide
  (`vp9/common/vp9_tile_common.c` lines 15-16, `MAX_TILE_WIDTH_B64 64`; `get_min_log2_tile_cols` 39-43; applied
  to the header at `vp9_decodeframe.c` 1631-1638), so a frame wider than 4096 pixels must have at least two tile
  columns [C11]. The prototype's hidden frames are written with one tile column (`vp9cut.py` line 381).

Not built, said so: choosing tier 3 over tier 2 when K is only a frame or two past m (tier 3 would then be
smaller), and more generally choosing the smallest method instead of the first that applies. The sweep cannot say
whether the first matters: none of its 130 tier-2 cuts has a keyframe after N (both tier-2 files have their last
keyframe before their first tier-2 frame). It does show the second: tier 1 is not always the smaller start (on
`enc_r_buck480p30_na` tier 1 adds 73,669 bytes at the median and the 24 tier-3 cuts 28,515; see "Sweep"). The rule
stays "first tier that applies" (fewest shown frames re-coded); bytes are reported per cut.

**Crafted methods (crafted-build, job 261129-045039-idrcut; the tool's rule).** Two methods sit between tier 1 and
tier 3: `crafted` (tier 1's head, frame N re-coded at the symbol level, section 5) and `crafted2` (frames N..m-1
lossless, then the crafted start at m). The order is copy, tier1, crafted, then for each m from N+1 tier2 and
crafted2, then tier3. A crafted method is tried at a frame m only when K - m >= 4, with K the next keyframe or the
end of the stream. This is a rule the tool applies from frame positions alone, before cutting. It comes from the
crafted-spike sweep (5.2): crafted was smaller than tier 3 on every cut with K-N >= 4, tier 3 smaller on every cut
with K-N <= 2, and K-N = 3 was a tie, given to tier 3 because tier 3 needs no parse. For crafted2, each lossless
frame costs about one tier-3 frame (5.1) and tier 1's head about three at 720p, so (m - N) + 3 < K - N gives the
same K - m >= 4. Refused to the next method: anything tier 1 refuses other than the vector read, an adapting frame
m, a parse refusal (intra-only in the chain, segmentation, an unknown context), a compound block in m, and any
unwritable block in m (never a nearby vector).

## 3. Where the decoder state comes from
Decision: **the headers, read in pure Python (`vp9hdr.py`); the patched decoder does not ship**, neither required
nor as an optional helper. Where the headers do not give a needed context the cut falls to tier 3.

What the header parse gives without decoding a tile (uncompressed header and compressed header of every frame).
Each item names where the decoder reads the field; that the prototype's reader (`vp9hdr.py`) reads the same is
measured in the table below, not argued:
- per frame, all in `vp9_decodeframe.c` `read_uncompressed_header` [C16]: show-existing (2666-2682), keyframe
  (`frame_type`, 2684), shown or hidden (`show_frame`, 2685), `error_resilient_mode` (2686), intra-only (2708),
  `reset_frame_context` (2710-2711), the refresh mask (2694 on a keyframe, 2733 on an intra-only frame, 2740
  otherwise) and the three reference slots (2741-2748), the sizes (`setup_frame_size` 1517-1522,
  `setup_frame_size_with_refs` 1555-1576), `refresh_frame_context` and `frame_parallel_decoding_mode`
  (2784-2791; both are forced, to 0 and 1, when `error_resilient_mode` is 1), `frame_context_idx` (2795),
  segmentation on/off (`setup_segmentation`, 1341-1342), lossless (`setup_quantization`, 1416-1422);
- which frame wrote each slot, from the refresh masks [C16] (the prototype then gets the slot pictures from
  ffmpeg by show-existing probes, as in the spike; a show-existing frame shows the slot's picture, 2666-2682
  [C3]);
- the loop-filter deltas (`setup_loopfilter`, lines 1384-1408; reset by `vp9_setup_past_independence`,
  `vp9_entropymode.c` 440-442) [C17];
- `use_prev_frame_mvs`, computed as lines 2986-2989 do [C6], from the previous non-show-existing frame:
  `last_frame_type` and `last_intra_only` are taken at lines 2648-2649 [C18], and `last_show_frame` is not touched
  by a show-existing frame (`vp9/decoder/vp9_decoder.c` lines 478-482 upstream, 482-486 in the patched checkout)
  [C19]. The size half, `last_width` and `last_height`, is copied from `cm->width` and `cm->height` at
  `vp9_decoder.c` 487-488, outside that block, so after a show-existing frame too; it is still the previous
  non-show-existing frame's size, because a show-existing header returns at `vp9_decodeframe.c` 2681, before
  any place that reads a size (`setup_frame_size` called at 2701 and 2734, `setup_frame_size_with_refs` at
  2750; both set `cm->width` and `cm->height` through `resize_context_buffers`, 1508-1509, called at 1521 and
  1605) [C19];
- the four contexts, as long as no ADAPTING frame was saved into them [C20]: a frame loads
  `frame_contexts[frame_context_idx]` (line 2993), applies the compressed-header deltas (2866-2912;
  `vp9/decoder/vp9_dsubexp.c` lines 67-72 `vp9_diff_update_prob`), adapts only if
  `!error_resilient_mode && !frame_parallel_decoding_mode` (3050-3057) and saves if `refresh_frame_context`
  (3064-3065). When it does not adapt, loaded + deltas is the whole story.
What needs symbol counts, which only a tile decode gives: the context an adapting frame saves (the adaptation at
3050-3057 reads `cm->counts`, filled while the tiles are decoded; the lines for both halves are in row C20)
[C20]. `vp9hdr.py` marks that context unknown
until a reset rewrites it. The resets, in the codec [C21]: `vp9_setup_past_independence` is called for a
keyframe, an intra-only frame and an error-resilient frame (`vp9_decodeframe.c` 2819-2820;
`frame_is_intra_only` is keyframe or intra-only, `vp9/common/vp9_onyxc_int.h` 363-365). It rewrites ALL four
contexts with the defaults on a keyframe, on an error-resilient frame, and when `reset_frame_context` is 3
(`vp9_entropymode.c` 452-455), and only the context `frame_context_idx` names when `reset_frame_context` is 2
(456-458). `reset_frame_context` is parsed at `vp9_decodeframe.c` 2710-2711 (0 when error-resilient). So the
case beside keyframes and error-resilient frames is an intra-only frame with `reset_frame_context` 2 or 3; on an
inter frame the field is read and nothing acts on it, because the function is not called (2819-2820).

Measured (author-run, `vp9hdr.py <ivf> <dump prefix>` against the patched-libvpx dump, all ten files):

| file | decode-order frames | adapting frames | fields differing from the dump | contexts known from headers | equal to the dump | unknown |
|---|---|---|---|---|---|---|
| enc_r_buck480p30_na | 97 | 0 | none | 388 | 388 | 0 |
| enc_r_crew_cif | 98 | 0 | none | 392 | 392 | 0 |
| enc_crew_fpar | 90 | 0 | none | 360 | 360 | 0 |
| tv_vp90-2-08-tile_1x2 | 11 | 11 | none | 23 | 23 | 21 |
| tv_vp90-2-08-tile_1x2_frame_parallel | 11 | 0 | none | 44 | 44 | 0 |
| tv_vp90-2-08-tile-4x4 | 5 | 5 | none | 15 | 15 | 5 |
| enc_adapt2p (2-pass, `-frame-parallel 0`) | 98 | 98 | none | 197 | 197 | 195 |
| enc_nohidden_g75 | 120 | 0 | none | 480 | 480 | 0 |
| enc_errres | 90 | 0 | none | 360 | 360 | 0 |
| enc_aq3 | 90 | 0 | none | 360 | 360 | 0 |

Fields compared: existing, show, key, intra_only, errres, ctxidx, refresh_ctx, fpar, useprev, w, h, lfref, lfmode,
seg_en. Contexts compared over their 2,039 probability bytes. 2,619 known contexts, 2,619 equal.

What the patched decoder would add, measured by planning every display frame with `--state hdr` and with
`--state auto` (headers, and the dump where a context is unknown):
- `enc_adapt2p`: nothing. Headers only: copy 1, tier 3 89. With the dump: the same, because the 8 frames tier 1
  could otherwise start have uv-mode probabilities that differ from the defaults, which the state frame cannot
  write [C8].
- `tv_vp90-2-08-tile_1x2`: one frame (display 1) moves from tier 3 to tier 1.
- `enc_nohidden_g75`, `enc_errres`, `enc_aq3`: no difference (planned both ways in this job). The other five
  have no unknown context that tier 1 asks for (`tv_vp90-2-08-tile-4x4` display 1 is stopped by the
  after-a-keyframe reason first [C7]); the sweep prints both plans for every file.
So on the adapting files here the dump buys one frame in 102 (89 + 9 + 4 frames that are not keyframes), at the price of a C build
(`spikes/vp9/setup.sh`: clone libvpx v1.15.2, apply the 77-line patch, `configure`, `make`, link `dumpdec.c`).
That is why it does not ship. It stays in `spikes/vp9/` as the oracle the header reader is measured against. To
make tier 1 reach adapting streams would take an adapting hidden frame (the research note's route for uv-mode and
even motion-vector probabilities, which only adaptation can produce [C8] [C9]) plus the symbol counts [C20]; not
built, not proposed for the build phase.

Default probabilities: `spikes/vp9/default_ctx.bin` (2,044 bytes, libvpx's `FRAME_CONTEXT` after
`vp9_setup_past_independence`, taken once from a dump; the tool embeds it). In the codec the defaults are set at
`vp9/common/vp9_entropymode.c` lines 447-450: `vp9_default_coef_probs` (447), `init_mode_probs` (448, the
function at 323), `vp9_init_mv_probs` (449) and `initialized = 1` (450); the structure is `FRAME_CONTEXT`,
`vp9/common/vp9_entropymode.h` lines 44-60 [C22]. That the file's bytes are those defaults is the prototype's
claim, measured by the table above (every known context is the defaults plus header deltas, and all 2,619 equal
the dump).

## 4. Containers, times, aspect, colour
- In and out: WebM/Matroska and MP4, read and written through PyAV (already in the tool's environment), the same
  container out as in. The prototype reads and writes IVF and muxes to WebM with `ffmpeg -c copy`.
- Times: every output packet keeps its source packet's time and duration, shifted so that **display frame N is at
  time 0**. Tier-2/3 frames take the times of the display frames they replace; the tier-1 superframe takes the time
  of packet m (or N). The prototype now writes the source's times into the IVF (the spike wrote packet indexes).
  Sweep: the WebM's packet times equal the source's from N, shifted to 0, on 695 of 695 cuts.
- Display aspect: carried at the container (the source stream's sample aspect ratio into WebM
  `DisplayWidth/Height`, MP4 `pasp`/`tkhd`). `vp9tiers.py` does not carry it (IVF has none); the tool must.
  Quick run (`muxcheck.sh`, 4 cuts, see "Sweep"): given at the mux (`-aspect 16:11`), MP4 reports 16:11 exactly;
  the WebM outputs report whole pixels, 419:288 for 352x288 and 349:240 for 854x480 (the 4 rows of the table
  in "Sweep"). Consequence: a WebM source's
  `DisplayWidth/Height` are copied as the integers they are (exact); MP4 in, MP4 out is exact; the comparison in
  a gate is of the display size ffprobe reports for the source container against the same for the output.
  `render_size` in the frame header: in the codec the render size defaults to the frame size and a header bit
  lets a frame carry another one (`setup_render_size`, `vp9_decodeframe.c` lines 1463-1468, called from
  `setup_frame_size` 1522 and `setup_frame_size_with_refs` 1606) [C23]. The prototype's lossless frames are
  written with render size = frame size; a source whose render size differs is on the refusal list.
- Colour: the container's colour tags are copied from the source. In the stream, the tier-2/3 lossless frames and
  the hidden keyframe are encoded with the source's `color_space`/`color_range` (encoder options; in the codec a
  keyframe's header carries both, `read_bitdepth_colorspace_sampling`, `vp9_decodeframe.c` lines 2593-2595,
  called at 2693) [C24]. Open, measured:
  a profile-0 intra-only frame carries no colour fields and sets BT.601 (`vp9_decodeframe.c` lines 2717-2727, the
  assignment at 2724) [C24], so after a tier-1 superframe that
  needed more than one slot picture the copied frames report BT.601 in the stream: `enc_r_crew_cif` reports
  `unknown`, its cut at display 37 reports `bt470bg` (ffprobe, first frames). Pixels are equal. The build reports
  the output's colour tag against the source's; the container tag is the one the tool guarantees.
- Seeking marks: packet 0 of every output is a keyframe packet. In tier 2 the tier-1 superframe (it opens with a
  hidden keyframe) is also marked as a keyframe packet: decoding from it gives frame m exactly, which is what
  tier 1 is (the keyframe resets the slots and the contexts [C4] [C5]; that the result is exact is measured, in
  the sweep). Measured: ffmpeg's WebM mux marks exactly these (`webm_key_packets=0,11`,
  `0,5`; tier 3 up to a keyframe: `0,5`, the source's own keyframe), on every cut of the sweep (packet 0 on 695
  of 695; the tier-1 superframe at packet m-N on 130 of 130 tier-2 cuts; the source's keyframe and no packet
  before it on 77 of 77 tier-3 cuts that end on one). In MP4 the same packets are the sync samples (4 of 4 cuts
  of the quick container run).
- First shown frame: display frame N at time 0, in every tier. No pre-roll frame is shown in any tier: every
  frame the prototype adds in front of a shown frame is a hidden one, which gives no picture out [C2] (the frame
  counts of the sweep, equal to the source's from N on every cut, are the measurement).

### 4.1 Audio (version 12.4, added after the build; author-run, no check yet)
Up to version 12.3 the tool wrote the video track only. Version 12.4 copies every audio track by packet, never
re-encoded (`tool/avaudio.py`, shared with the AV1 mode); the rule, the measurements and the limits are in
`docs/CHECKS.md`, section "Version 12.4 (VP9) and 13.5 (AV1)". In short:
- Anchor: frame N's time t_N. Every tier puts frame N in the first packet at time 0 (tier 1's hidden frames are in the
  same superframe, not before it), so the first shown frame is the first packet and nothing hidden sits before t_N.
- Each track is copied from k0, the packet holding t_N less the codec's pre-roll (`mux.py`'s: one packet, none for
  ALAC, FLAC and PCM, at least 80 ms for Opus; Vorbis one packet), to its end.
- MP4: the pre-roll gets negative times and the muxer writes them as the audio track's edit list, so the audio starts
  at t_N to the sample. WebM/MKV Opus: the output's OpusHead pre-skip and CodecDelay are set to the pre-roll's samples,
  same result. Other Matroska audio has no trim: it starts with packet k0 and the video moves later by that lead-in, in
  whole milliseconds, so sync holds to Matroska's 1 ms stamps. A source without audio is not moved.
- Streams not carried (subtitles, data, attachments, further video, chapters) are named in a `WARNING:` line and in
  `dropped_streams`; `--no-audio` and `--refuse-dropped-streams` as in `mux.py`.

## 5. One crafted shown frame instead of tier 2 (NOTES.md choice (b)): verdict
(Superseded in part by 5.2: a crafted frame was built in the crafted-spike phase.)
**Not built in this phase. Nothing was tried in code.** What it would take, from reading the decoder:
- The review's reading, with the lines opened again in job 261127-093007-idrcut (read only; still nothing built):
  the next frame takes from the previous frame only reference labels (`ref_frame[]`) and vectors (`mv[]`) per
  8x8 position (`vp9/common/vp9_mvref_common.c` lines 73-79, 99-122; `vp9/decoder/vp9_decodemv.c` lines 545-592,
  the two blocks at 545-551 and 571-594 with their closing braces; the field is stored per position at
  `vp9_decodemv.c` 819 and 832-841) [C25]. So a crafted frame N with all references on one flat hidden picture
  has a constant prediction, and its residual is the source picture minus a constant (an inference from [C25],
  not built).
- It still has to be written, because a frame's tile data holds all of it [C26]: partition
  (`vp9_decodeframe.c` `decode_partition`, line 1173), per block the modes, reference labels and vectors
  (`decode_block` 913; `vp9_decodemv.c` `read_inter_block_mode_info` 691) with the spatial and temporal
  candidate lists (`dec_find_mv_refs`, `vp9_decodemv.c` from 484; a port of `vp9_mvref_common.c`), the
  coefficient tokens with their contexts (`vp9/decoder/vp9_detokenize.c` `decode_coefs` 115,
  `vp9_decode_block_tokens` 275), the forward of the lossless 4x4 transform [C13], and intra prediction for the
  blocks the source coded intra (`read_intra_block_mode_info`, `vp9_decodemv.c` 354; their labels are part of
  the field). Estimate: 1,200 to 1,500 lines of new bitstream writer, against about 530 for the whole spike.
- It needs frame N's block modes and vectors, which are in the tile data [C26]. Only a tile decoder gives them: the
  patched libvpx again, or a Python tile-symbol decoder. That contradicts the decision of section 3.
- The other route (libvpx's lossless encoder patched to take modes and vectors from a dump) needs two patched
  builds instead of one.
- What it would save: tier 2's lossless frames between N and m (in the quick runs 5 and 11 frames at about 35-45 KB
  each at 352x288), and it would turn tier 3 on streams without hidden frames into one frame per cut.
Recommendation: not build work for this task. If the sweep's tier-2 and tier-3 bytes are judged too high, it is a
task of its own, and it brings the compiled helper back.

### 5.1 Crafted-spike, attempt 1 (job 261128-153507-idrcut, author-run): searched, priced, NOT built
**Outcome: no crafted frame was written in this job.** The prototype needs a VP9 tile parser and a tile writer;
neither exists anywhere this job could find, and the two together did not fit one 50-minute step. What the step
did instead: the search, the measurements below, which price the route, and the three codec points. One finding
changes the route: the flat-picture version cannot be cheaper than about one tier-3 frame per cut at 1280x720
(below), and another version is cheaper by an order of magnitude.

**Search (step 0, 2026-11-28; web search plus this repository and the work area).**
- Full solve (a VP9 writer that takes given block modes, reference labels and vectors): **none found.**
  - libvpx. Its only external hook into the encoder is the external rate-control model (`vpx/vpx_ext_ratectrl.h`,
    `vp9/encoder/vp9_ext_ratectrl.[ch]`). It receives per-frame motion statistics (mean and variance of the vector
    rows and columns, the share of moving blocks) and returns frame-level decisions. It cannot set a block's mode
    or vector. Nothing turned up that describes an external partition hook that sets vectors.
  - Hardware-encoder packers: libva-utils `encode/vp9enc.c` and ffmpeg's `vaapi_encode_vp9.c` write the
    uncompressed header only (`vp9enc_write_uncompressed_header`). The tile data comes from the hardware.
    Chromium's `media/gpu/vaapi/vp9_vaapi_video_encoder_delegate.cc` fills VA-API picture parameters and writes no
    tiles. The search found no GStreamer VP9 tile writer.
  - Rust: `vpx-encode`, `vpx-rs` and `libvpx-native-sys` wrap libvpx and take pixels. `oximedia-codec` has a VP9
    encoder module with a bool encoder and its own rate control (docs.rs); nothing in its documentation says it
    takes given modes or vectors.
  - Python and Go: none for tile data. `go-avkit/vp9` reads headers and the superframe index only.
  - Research on reusing modes for transcoding: motion-vector reuse for MPEG-2 and H.263 (the SMPTE 1999 MVREX
    paper; Youn, Sun and Lin 1999; Kent State TR2001-01-01) and multi-rate encoding (ASU). All of them feed
    vectors to an encoder's search. None writes a given VP9 mode field.
- Partial solves (a parser of tile and mode info short of a full decoder): **none found.** The Rust
  `vp9-parser` and `cros-codecs` (stateless, VA-API) stop at the frame headers. `jsvpx` is VP8. libavcodec's vp9
  decoder exports no vectors (review 261128-135841-idrcut). The only tile parser at hand is libvpx's own decoder:
  the spike's patched build under `$W/scratch/261127-045004-idrcut/src/` (a `libvpx.a` and `dumpdec` built; the
  dump has contexts and no per-block mode info, so the dump patch would need a per-8x8 block dump added).
- Reused, in this repository: the bool decoder (`tool/vp9hdr.py` `BoolDec`), the bool encoder, superframe and
  header bit writers (`tool/vp9cut.py` `Bool`, `make_superframe`, `BW`), and tier 1's hidden-frame head.

**Measured (author-run, `spikes/vp9/crafted/price.py`, one core; output kept in
`$W/scratch/261128-153507-idrcut/price.json`).**

| source | N | next key or end | source frame N bytes | one lossless intra frame of picture N, bytes |
|---|---|---|---|---|
| hd_g120_nohidden (1280x720) | 30 | 120 | 29,019 | 250,590 |
| hd_g120_nohidden | 100 | 120 | 21,517 | 239,107 |
| hd_g120_nohidden | 236 | 240 | 4,932 | 230,693 |
| enc_nohidden_g75 (352x288) | 20 | 75 | 7,586 | 46,337 |
| enc_nohidden_g75 | 70 | 75 | 781 | 51,141 |

- **The flat-picture frame is priced above one tier-3 frame.** Its prediction is a constant, and a constant
  predicts no better than intra prediction from the neighbours. So its lossless residual costs at least about what
  one lossless intra frame of picture N costs (an inference from the codec plus these encodes): 230,693 to 250,590
  bytes at 1280x720. That is the same as tier 3's 236,085 bytes per re-coded frame (the owner's figure). Add tier 1's
  head in front: one lossless picture per distinct slot picture N+1.. reads (LAST and GOLDEN here, so two
  pictures; ALTREF shares one of them, as the refresh masks show), plus the flat picture, which is tiny. Estimated
  per cut: about 3 x 240 KB, roughly 0.7 MB, against about 24.6 MB for tier 3 mid-GOP. Tier 3 is smaller when it
  re-codes about 3 frames or fewer, so the crossover sits at about K-N = 3 (an estimate from these sizes; not a
  cut that was measured). Cut by cut, bytes against tier 3 were NOT measured, because no crafted cut exists.
- **A cheaper variant of the same idea (not in the brief; named for the review).** Keep tier 1's restored slots
  (the true reference pictures of frame N) and write frame N's own modes, vectors and coefficients again, re-coded
  against the crafted frame's candidate lists (no previous-frame vectors). Prediction and residual are then the
  source's, so the picture is N exactly, with no lossless residual. Its size is about the source frame's (4,932 to
  29,019 bytes above, against about 240,000). The parser is the same in both versions: the flat version needs
  frame N's labels and vectors, which sit in the tile data interleaved with the coefficient tokens, so a parse
  decodes the tokens anyway. It needs a token WRITER instead of the lossless forward transform. The writer half
  is about the same size. Caveat: where a re-coded block's mode changes between ZEROMV and the others,
  its loop-filter level moves by `mode_deltas`, which are 0 by default (`vp9_entropymode.c` 440-442 [C17]). A
  source with non-zero mode deltas would need the mode kept or the cut refused.
- **Price of a Python tile parse (the helper question).** Raw bool decoding in CPython 3.15: 2.64 M bools/s
  (`vp9hdr.BoolDec`, bit-wise refill) and 3.16 M bools/s (a byte-wise refill). A 1280x720 source frame of 29,019
  bytes is about 232 K bits. Counting each bool as 0.5 to 1 bit, that is 0.25 to 0.5 M bools: 0.1 to 0.2 s raw.
  The context derivation, the tree walks and the candidate-list search per block add work per bool. At an
  estimated 5x to 20x, that is about 0.5 to 4 s per 1280x720 frame. Writing the flat version's lossless frame of
  about 240 KB is about 4 to 8 times more bools, so about 4 to 30 s per cut. Code estimate: parser about 900
  lines (partition, mode info, `dec_find_mv_refs` port, tokens with contexts, the default trees and
  probabilities already in `default_ctx.bin`). Writer about 700 more lines in the cheaper variant (tokens and
  modes against the new candidate lists), or about 900 in the flat one (with the forward WHT and intra decisions).
  These are estimates; nothing of either was written.

**The three codec points.**
- (a) Vector precision. All 238 inter frames of hd_g120_nohidden, 118 of enc_nohidden_g75 and 89 of enc_crew_fpar
  have `allow_high_precision_mv` 1 (headers, `vp9hdr.parse_uncompressed`), so odd 1/8-pel components can occur in
  all three. The rule, from libvpx (opened in this job): `read_mv` reads the high-precision bit only when
  `allow_hp && use_mv_hp(ref)` (`vp9/decoder/vp9_decodemv.c` 267-279). `use_mv_hp` holds only when both
  components of the best candidate are under 64 eighth-pels, that is 8 pixels (`vp9/common/vp9_entropymv.h`
  30-33). `lower_mv_precision` evens a candidate's odd component unless the candidate itself passes `use_mv_hp`
  (`vp9_mvref_common.h` 294-300). So a source vector with an odd component is writable at a position only if its
  best candidate there is under 8 pixels (NEWMV), or if a candidate equals it exactly (NEARESTMV or NEARMV, and
  such a candidate is itself under 8 pixels). The prototype would write neither a nearby vector nor a changed one.
  It would try NEWMV, then NEAREST and NEAR, then a split of the block where the source's partition allows it, and
  if none works the cut falls back to tier 3. **The count per cut needs the mode-info parse: not counted.**
- (b) The flat picture's slot. Every inter frame of the three sources refreshes at least one slot (refresh
  masks: hd_g120_nohidden 1 x216, 3 x22; enc_nohidden_g75 1 x107, 3 x11; enc_crew_fpar 1 x81, 3 x8; no inter frame
  with mask 0), and they
  use only slots 0-2 (references (0,1,2) on every inter frame). So the flat picture can go in slot 0, which frame N
  reads as its reference and then overwrites with picture N, as the source's frame N does. Slots 3-7 are also free
  on these files. The eight-slot limit binds on 0 cuts of these three files (counted from headers). It would bind
  only for a frame N that refreshes no slot while slots 0-7 all hold pictures that N+1.. read.
- (c) Cut points over the GOP and the crossover: no crafted cut was made, so they were not measured. The
  estimate is above (K-N about 3). The frames for the continuation: hd_g120_nohidden d = 2, 30, 60, 100, 115, 117,
  118, 236, 237, 239 (236 of its 240 frames have `use_prev_frame_mvs` 1, so tier 3 serves nearly all of them);
  enc_nohidden_g75 d = 3, 20, 40, 70, 72, 73, 100, 116, 118, 119 (keyframes 0 and 75); enc_crew_fpar likewise.
  The third source is `enc_crew_fpar`: no hidden frames, frame-parallel, 88 of 90 frames read the previous
  frame's vectors. `crew_realtime` has 3 hidden frames, and `enc_aq3` uses segmentation.

**Sources the crafted frame cannot serve, with the codec reason (from the decoder as read; no cut was made):**
- an adapting stream (`frame_parallel_decoding_mode` 0): the crafted frame's symbol counts differ from the
  source's, so the context it saves differs (`vp9_decodeframe.c` 3050-3057 [C20]). It could be served only if the
  frame did not adapt and the source's context after N could be written by a state frame, which [C8] [C9] rule out
  for uv-mode and even vector probabilities;
- segmentation with a temporal map: N+1 can read N's segment map (`vp9_decodemv.c` 146-165 [C12]), so the
  crafted frame would have to write the same map. That can be done in principle, but the prototype refuses it;
- compound prediction: a compound block stores two labels and two vectors, and both must be written exactly as
  in (a). Not refused by the codec; the parser and writer just grow;
- more than 7 frames in front of the shown one: the superframe index counts at most 8 frames [C10]. The crafted
  frame is the shown frame, so the head may hold at most 7 hidden frames, the flat picture's included;
- wider than 4096: there are then at least two tile columns [C11], so the writer must split its tiles. Not a codec
  barrier, a prototype limit;
- non-zero loop-filter `mode_deltas` (the cheaper variant only, above).

**What is left (for the next review to plan):** the tile parser (Python, about 900 lines estimated, about 0.5 to
4 s per 1280x720 frame), or a per-8x8 block dump added to the spike's patched libvpx. Then the writer, in the
cheaper variant first because it is about 10 times smaller per cut. Then the measurement the brief asks for:
10 cuts per file, exact in vp9 and libvpx-vp9, bytes and seconds against `T7-build-30357550c3`'s tier 3. That
last part is a compute request.

### 5.2 Crafted-spike, attempt 2 (job 261128-154507-idrcut, author-run): BUILT, exact on 6 of 6 quick cuts where every vector is writable (7 run); sweep exact on 19 of 33 cuts, all those with every vector writable
**Outcome: a crafted shown frame at N was built and decodes exactly in ffmpeg vp9 and libvpx-vp9 on the quick
cuts below.** It is not the flat-picture frame the brief named. Attempt 1 priced that frame at least one lossless
picture (about 240 KB at 1280x720) above tier 1's head (5.1). Instead it is the cheaper variant 5.1 named, and the
choice was the author's (headless run, no one to ask): **frame N re-coded at the symbol level on tier 1's restored
true slots.** The sweep against the snapshot's tier 3 is a compute request (below). Its numbers are not here yet.

**Search (step 0).** Attempt 1's search (5.1) stands: no VP9 writer takes given modes or vectors, and no tile
parser short of a full decoder exists. Added in this job: a grep of this repository for `use_prev_frame_mvs` and
crafting code found only `spikes/vp9/crafted/price.py` and the checkers. Partial solve used: libvpx's own decoder,
which parses the tiles already. It is patched to log what it reads, so no parser was written.

**What the crafted frame is.** Frame N's uncompressed and compressed headers are byte for byte the source's.
Its tile data is re-encoded from a log of every bool the decoder read in N's tiles, (probability, bit), with one
change. The inter-mode and vector symbols are re-coded against the candidate lists a decoder builds with
`use_prev_frame_mvs` 0. Tier 1's hidden frames sit directly in front of the crafted frame, so the decoder computes 0
there [C6]. Everything else is kept with its probability: partition, skip, tx size, reference labels, filter,
intra modes and all coefficient tokens. Why the output is exact, in the codec:
- The probabilities are N's own. The headers are the same, and tier 1's state frames restore the context N loads
  (section 3).
- The reference labels and vectors per position are the source's, so the prediction is the same. The tokens are
  the same, so the residual is the same, and the picture is N exactly. The field that N+1.. read through
  `use_prev_frame_mvs` is the source's too. That field holds only labels and vectors per 8x8 position (`vp9_decodemv.c`
  819, 832-841 [C25]); modes are not in it.
- The refresh mask, `frame_context_idx`, `refresh_frame_context`, the loop-filter deltas and segmentation are the
  header's, so they are the same. The context N saves equals the source's because N does not adapt (loaded plus
  deltas, [C20]). An adapting N is refused: its inter-mode and vector counts change, so the context it saves
  would change.
- The contexts that change are coded consistently: the inter-mode context comes from the crafted modes of the two
  nearest neighbours (`get_mode_context`, `vp9_decodemv.c` from 664), and the patch keeps these in a
  `craft_mode` field. A mode is never changed to or from ZEROMV, so the loop filter's mode deltas apply as in the
  source.
- Mode choice per block (and per 4x4 sub-block below 8x8): ZEROMV stays ZEROMV. Otherwise NEARESTMV if every label's
  vector equals the new nearest candidate (after `lower_mv_precision`), else NEARMV, else NEWMV against the new
  nearest. Sub-8x8 blocks use `append_sub8x8_mvs_for_idx` with the new lists, as the decoder will. A nearby vector is
  never written.

Code: `spikes/vp9/crafted/craft.patch` (427 lines of diff, 245 lines added to libvpx v1.15.2; it includes the
spike's state-dump patch), `setup.sh` (builds `craftdec`, about 27 s on one core), `craft.py` (re-encodes the log
with `tool/vp9cut.py`'s `Bool`, puts the frame into `vp9cut.cut`'s superframe in place of the source's frame N, and
compares framemd5 per frame from N in both decoders), `sweep.py` (the compute request). A finding on the way: the
bool reads of the coefficient tokens do not go through `vpx_read`, because `vp9/decoder/vp9_detokenize.c` has its
own inlined `read_bool`. The first build logged none of them, and its 1,051-byte frame failed. Both readers are
patched now.

**Quick runs (author-run, one core; output in `$W/scratch/261128-154507-idrcut/q*.txt`).** Control: the same
superframe with the source's own frame N in place of the crafted one.

| source | N | next key or end | crafted frame / source frame, bytes | unwritable blocks | exact from N, vp9 / libvpx-vp9 | control | bytes added | s |
|---|---|---|---|---|---|---|---|---|
| enc_nohidden_g75 (352x288) | 20 | 75 | 7,602 / 7,586 | 0 | 55/55, 55/55 | 0/55 | 132,289 | 2.2 |
| enc_nohidden_g75 | 72 | 75 | 796 / 790 | 0 | 3/3, 3/3 | (not run) | 141,057 | 1.3 |
| enc_crew_fpar (352x288) | 45 | 90 | 857 / 853 | 0 | 45/45, 45/45 | 0/45 | 138,281 | 2.4 |
| hd_g120_nohidden (1280x720) | 2 | 120 | 2,559 / 2,502 | 0 | 118/118, 118/118 | 0/118 | 481,896 | 10.6 |
| hd_g120_nohidden | 118 | 120 | 5,139 / 5,062 | 0 | 2/2, 2/2 | 0/2 | 767,771 | 14.9 |
| hd_g120_nohidden | 239 | end 240 | 5,297 / 5,225 | 0 | 1/1, 1/1 | 0/1 | 755,560 | 14.1 |
| hd_g120_nohidden | 60 | 120 | 22,989 / 22,837 | **2 (17 8x8)** | 0/60, 0/60 | 0/60 | (799,023) | 16.0 |

- Bytes: the crafted frame costs 4 to 152 bytes more than the source's frame N. The bytes added per cut are almost
  all tier 1's head: 4 hidden frames, which at 1280x720 means two or three lossless slot pictures. Against tier
  3: enc_nohidden_g75 d=73 by the snapshot's tier 3 adds 85,557 bytes (2 frames re-coded, 0.42 s; author-run).
  hd_g120_nohidden d=239 by tier 3 adds 226,175 bytes (review's figure), against 755,560 crafted. So near the next
  keyframe tier 3 is smaller, and mid-GOP the crafted cut is smaller by about 30x (the owner's 24.6 MB median against
  0.5 to 0.8 MB). The crossover per file is the sweep's job (point (c)).
- Seconds: 10 to 16 s per 1280x720 cut. About 7 s of that is tier 1's lossless slot encodes and the rest the two
  verifying decodes. The parse and log take 0.5 s and the Python re-encode 0.1 s.

**The three codec points.**
- (a) Vector precision, counted. A block is unwritable when its vector has an odd component, `use_mv_hp` fails on
  the new best candidate (8 pixels or more), and neither NEARESTMV nor NEARMV equals the vector. Counts: 0 in 6 of
  the 7 quick cuts. On hd_g120_nohidden d=60 it is 2 blocks of 3,073 inter blocks (17 of 10,826 inter 8x8
  positions). Blocks with an odd-component vector coded as NEWMV in the crafted frame: 110 to 612 per frame, all
  of them writable except those 2. How the prototype handles an unwritable block: it counts it and marks the cut
  not exact, and the cut falls back to tier 3. No nearby vector is written. A split is not available, because
  the token replay keeps the block size. Not built, for the build to decide: tier 2's shape with a crafted
  frame. Display frames N..m-1 are re-coded lossless and the crafted frame starts at the first m with no
  unwritable block. Tier 1's hidden head sits directly in front of m, so m still reads no shown predecessor's
  vectors. The sweep's `scan.jsonl` counts unwritable blocks on every frame of the three files, so the build can
  see how far m is.
- (b) No flat picture is used, so no slot is needed for one. The slots are tier 1's own (4 hidden frames on all 7
  cuts). The eight-frame limit is tier 1's limit [C10], and it binds on none of these cuts.
- (c) The cut points are spread over the GOP, with at least 2 per file within 5 frames of the next keyframe or the
  end. hd_g120_nohidden: d=2, 30, 60, 100, 115, 117, 118, 122, 180, 236, 237, 239. enc_nohidden_g75: d=3, 20, 40,
  70, 72, 73, 100, 116, 118, 119. enc_crew_fpar (no hidden frames, frame-parallel; its only keyframe is d=0): d=2,
  10, 20, 30, 45, 60, 75, 85, 87, 88, 89. Crafted bytes against the snapshot's tier 3 on each cut: the sweep.

**Price of a Python tile parse (the helper question).** The spike uses the patched libvpx and has no Python
parser. A 1280x720 frame of 22,837 bytes is 255,070 bools (the log of hd d=60). Python already re-encodes those
255,070 bools in 0.1 s. A Python decode of them at the 2.6 to 3.2 M bools/s measured in 5.1 is 0.08 to 0.1 s raw.
The context derivation, the trees, the candidate-list port and the token contexts on top of that keep 5.1's
estimate of 0.5 to 4 s per frame. Code: the C patch's logic (mode choice, candidate lists, mode and vector
writing) is about 150 lines. A Python port also needs the parse itself (partition, mode info, `dec_find_mv_refs`,
tokens with their contexts and scan tables), 5.1's estimate of about 900 lines. These are estimates; no Python
parser was written.

**Sources it cannot serve, with the codec reason** (the first is a refusal in `craft.py`; the others are what tier 1
already refuses or what the prototype leaves out):
- an adapting frame N (`frame_parallel_decoding_mode` 0 and not error-resilient): the re-coded symbols change the
  counts, so the context N saves differs [C20];
- a frame N with an unwritable vector (point (a)), from the codec's precision rule (`read_mv`, `use_mv_hp`,
  `lower_mv_precision`);
- segmentation: tier 1 refuses it (the segment map is not restored [C12]);
- more than 7 hidden frames in the head [C10], a size change, and everything else that tier 1 refuses at N;
- compound prediction: the patch codes both labels through the same loops, but no source here has a compound
  block (0 on all 7 cuts), so it is untested;
- wider than 4096: the tiles are re-encoded one by one (4 tiles on hd_g120_nohidden), so the frame keeps its own
  tile layout. Tested only up to 4 tile columns.

**Compute request (this job):** `spikes/vp9/crafted/sweep.py` over the 33 cuts. It records the crafted result,
the control, unwritable counts, bytes and seconds, and the snapshot `T7-build-30357550c3`'s method, bytes added
and seconds on the same N. It also runs a stats-only scan of every non-key display frame of the three files.
Output: `rows.jsonl`, `scan.jsonl`, `summary.txt`.

**Continuation (job 261128-171838-idrcut).** The compute `t7-261128-154507-idrcut` started on the Linux test machine and was killed
when the Linux test machine's disk filled. The run moved to the Mac, and that compute's output directory was never copied over, so
none of its numbers exist. Nothing from it is reported here. On the Mac, `setup.sh` builds craftdec unchanged:
libvpx `configure` picks the `generic-gnu` target (plain C, no assembly), and Apple clang runs as `gcc`. One
author quick run on the Mac: enc_nohidden_g75 d=20 was exact 55/55 in vp9 and in libvpx-vp9, and the control
(source frame N not crafted) got 0/55. That cut had 0 unwritable blocks, 13 of 504 inter blocks changed mode and
there were 4 hidden frames; 132,289 bytes added, 2.7 s. This is the same cut as attempt 2's quick run. The same
sweep command is requested again as a compute on the Mac. The per-cut table against tier 3, the crossover and the
scan go in here when its output is read.

**Sweep (compute t7-261128-171838-idrcut on the Mac, exit 0; read in job 261128-175405-idrcut; author-run).**
`spikes/vp9/crafted/sweep.py` over the 33 cut points of (c), with `T7-build-30357550c3` as the tool's tier 3 today
(every one of the 33 is served by tier 3 in that snapshot). Output: `$W/runs/t7-261128-171838-idrcut/`
(`summary.txt`, `rows.jsonl`, `scan.jsonl`). "Unwritable" is blocks (8x8 positions) with an odd-component vector
that the crafted frame cannot code (point (a)). Exact = framemd5 of every frame from N equal to the source's.

| source | N | next key or end | exact from N, vp9 / libvpx-vp9 | control | unwritable | crafted bytes added | tier 3 bytes added | crafted s | tier 3 s |
|---|---|---|---|---|---|---|---|---|---|
| hd_g120_nohidden | 2 | 120 | 118/118, 118/118 | 0/118 | 0 (0) | 481,896 | 28,099,673 | 17.1 | 60.2 |
| hd_g120_nohidden | 30 | 120 | 0/90, 0/90 | 0/90 | 4 (70) | (763,666) | 21,557,925 | 16.6 | 39.6 |
| hd_g120_nohidden | 60 | 120 | 0/60, 0/60 | 0/60 | 2 (17) | (799,023) | 14,164,916 | 18.7 | 32.6 |
| hd_g120_nohidden | 100 | 120 | 0/20, 0/20 | 0/20 | 4 (7) | (749,722) | 4,649,983 | 19.8 | 11.4 |
| hd_g120_nohidden | 115 | 120 | 0/5, 0/5 | 0/5 | 2 (32) | (761,670) | 1,186,755 | 23.5 | 6.1 |
| hd_g120_nohidden | 117 | 120 | 0/3, 0/3 | 0/3 | 1 (16) | (765,658) | 718,364 | 27.9 | 5.7 |
| hd_g120_nohidden | 118 | 120 | 2/2, 2/2 | 0/2 | 0 (0) | 767,771 | 477,421 | 22.1 | 3.2 |
| hd_g120_nohidden | 122 | 240 | 0/118, 0/118 | 0/118 | 1 (16) | (478,973) | 27,616,302 | 15.3 | 59.7 |
| hd_g120_nohidden | 180 | 240 | 0/60, 0/60 | 0/60 | 7 (37) | (750,073) | 14,001,283 | 20.4 | 31.6 |
| hd_g120_nohidden | 236 | 240 | 4/4, 4/4 | 0/4 | 0 (0) | 755,418 | 913,161 | 19.6 | 4.7 |
| hd_g120_nohidden | 237 | 240 | 0/3, 0/3 | 0/3 | 4 (6) | (755,326) | 684,560 | 19.6 | 3.9 |
| hd_g120_nohidden | 239 | end 240 | 1/1, 1/1 | 0/1 | 0 (0) | 755,560 | 226,175 | 20.3 | 3.5 |
| enc_nohidden_g75 | 3 | 75 | 72/72, 72/72 | 0/72 | 0 (0) | 70,161 | 2,189,838 | 2.3 | 6.1 |
| enc_nohidden_g75 | 20 | 75 | 55/55, 55/55 | 0/55 | 0 (0) | 132,289 | 1,820,747 | 3.0 | 5.6 |
| enc_nohidden_g75 | 40 | 75 | 35/35, 35/35 | 0/35 | 0 (0) | 137,641 | 1,253,449 | 4.1 | 3.2 |
| enc_nohidden_g75 | 70 | 75 | 5/5, 5/5 | 0/5 | 0 (0) | 134,840 | 177,939 | 2.7 | 1.2 |
| enc_nohidden_g75 | 72 | 75 | 3/3, 3/3 | 0/3 | 0 (0) | 141,057 | 117,329 | 4.1 | 1.3 |
| enc_nohidden_g75 | 73 | 75 | 2/2, 2/2 | 0/2 | 0 (0) | 142,116 | 85,557 | 3.5 | 0.6 |
| enc_nohidden_g75 | 100 | end 120 | 0/20, 0/20 | 0/20 | 2 (8) | (160,376) | 773,260 | 6.4 | 2.6 |
| enc_nohidden_g75 | 116 | end 120 | 0/4, 0/4 | 0/4 | 1 (1) | (108,237) | 162,413 | 1.8 | 1.8 |
| enc_nohidden_g75 | 118 | end 120 | 2/2, 2/2 | 0/2 | 0 (0) | 157,844 | 90,412 | 4.1 | 0.3 |
| enc_nohidden_g75 | 119 | end 120 | 1/1, 1/1 | 0/1 | 0 (0) | 160,240 | 55,509 | 4.2 | 0.9 |
| enc_crew_fpar | 2 | end 90 | 0/88, 0/88 | 0/88 | 1 (4) | (84,549) | 2,780,879 | 3.0 | 6.2 |
| enc_crew_fpar | 10 | end 90 | 80/80, 80/80 | 0/80 | 0 (0) | 83,626 | 2,509,652 | 1.8 | 5.8 |
| enc_crew_fpar | 20 | end 90 | 70/70, 70/70 | 0/70 | 0 (0) | 132,289 | 2,321,237 | 1.8 | 3.3 |
| enc_crew_fpar | 30 | end 90 | 60/60, 60/60 | 0/60 | 0 (0) | 133,976 | 1,924,168 | 2.1 | 3.1 |
| enc_crew_fpar | 45 | end 90 | 45/45, 45/45 | 0/45 | 0 (0) | 138,281 | 1,523,681 | 1.9 | 3.6 |
| enc_crew_fpar | 60 | end 90 | 30/30, 30/30 | 0/30 | 0 (0) | 141,998 | 1,193,219 | 2.9 | 2.2 |
| enc_crew_fpar | 75 | end 90 | 15/15, 15/15 | 0/15 | 0 (0) | 142,743 | 546,031 | 1.8 | 0.8 |
| enc_crew_fpar | 85 | end 90 | 5/5, 5/5 | 0/5 | 0 (0) | 145,769 | 218,079 | 2.5 | 0.6 |
| enc_crew_fpar | 87 | end 90 | 0/3, 0/3 | 0/3 | 1 (2) | (146,222) | 146,400 | 2.4 | 0.8 |
| enc_crew_fpar | 88 | end 90 | 0/2, 0/2 | 0/2 | 2 (9) | (148,123) | 96,710 | 3.3 | 0.9 |
| enc_crew_fpar | 89 | end 90 | 0/1, 0/1 | 0/1 | 5 (13) | (143,504) | 49,624 | 3.9 | 0.5 |

Bytes in brackets: the cut was not exact (it has unwritable blocks), so by the prototype's rule it falls back to
tier 3 and those bytes are not a result. They are kept to show the size the crafted frame would have.

- **Exact: 19 of 33 cuts** (hd_g120_nohidden 4 of 12, enc_nohidden_g75 8 of 10, enc_crew_fpar 7 of 11), every one
  of them in both vp9 and libvpx-vp9. **The rule holds on all 33: a cut is exact if and only if it has 0
  unwritable blocks.** The control (the same superframe with the source's own frame N) matched 0 frames on all
  33. No compound block on any cut. Sub-8x8 blocks: 34 on the enc_nohidden_g75 cuts and 63 on the enc_crew_fpar
  cuts (exact where there was no unwritable block), 0 on hd_g120_nohidden. The crafted frame re-coded 2 to 107
  blocks to another mode per cut.
- **Bytes against tier 3, the crossover.** With K-N the number of frames from N to the next keyframe or the end
  (tier 3 re-codes K-N frames), the crafted cut adds fewer bytes on every cut with K-N >= 4 (exact or not), and
  tier 3 adds fewer on every cut with K-N <= 2. At K-N = 3 tier 3 is smaller on both hd_g120_nohidden cuts (718,364
  and 684,560 against 765,658 and 755,326) and on enc_nohidden_g75 d=72 (117,329 against 141,057); on enc_crew_fpar
  d=87 the two are within 178 bytes (146,222 crafted, 146,400 tier 3), and that cut is not exact anyway. So per
  file the crossover sits between K-N = 3 and 4, as attempt 1 estimated. Among exact cuts the largest gain is
  hd_g120_nohidden d=2: 481,896 against 28,099,673 bytes (58x). Mid-GOP at 1280x720 the crafted cut would add 0.48
  to 0.80 MB against tier 3's 14 to 28 MB. Because the crafted cost is almost flat (tier 1's head) and tier 3's
  grows by about one frame per frame, a 'by bytes' rule and a 'crafted when K-N >= 4' rule choose the same method
  on all 19 exact cuts of this sweep (on the 14 others the crafted frame does not apply).
- **Seconds per cut.** Crafted: 15.3 to 27.9 s at 1280x720 (median 19.7), 1.8 to 6.4 s at 352x288. Tier 3 in the
  snapshot: 3.2 to 60.2 s at 1280x720, 0.3 to 6.2 s at 352x288. The crafted cut is faster at 1280x720 on the cuts
  with K-N = 60 or more and slower on those with K-N = 20 or less (tier 3 takes 0.44 to 0.57 s per re-coded
  frame there, so the time crossover is near K-N = 35 to 45, an estimate; no cut between 20 and 60 was run). Of the median 1280x720 cut, the patched
  decoder's parse and log take 2.5 s and tier 1's lossless slot encodes 7.9 s; the rest is the two verifying
  decodes. These are Mac seconds (libvpx `generic-gnu`, plain C), slower than the the Linux test machine quick runs above (10 to
  16 s), so the two sets are not comparable.
- **Scan of every non-key display frame** (`scan.jsonl`, stats only, nothing decoded for exactness): frames with no
  unwritable block, so crafted at N would apply (by the rule above): hd_g120_nohidden 111 of 238 (47%),
  enc_nohidden_g75 101 of 118 (86%), enc_crew_fpar 80 of 89 (90%). None was refused (no adapting frame, no
  segmentation). The crafted frame was -1 to +203 bytes against the source's frame N over all 445 frames. Where
  frame N has an unwritable block, the next frame m >= N without one (for the tier-2 shape in (a), not built) is
  at most 9 frames on (median 1 over all frames of hd_g120_nohidden, 0 on the other two), and 172 of the 238
  hd_g120_nohidden frames have such an m within 1 frame. enc_crew_fpar's last 3 frames (87 to 89) all have
  unwritable blocks, so there no m exists before the end and tier 3 serves them. The most unwritable 8x8
  positions in one frame: 208 (hd_g120_nohidden), 22 (enc_nohidden_g75), 16 (enc_crew_fpar).
- **Answer to point (a), counted.** Positions with an unwritable vector per cut are in the table: 0 on 19 cuts, 1 to
  70 8x8 positions on the other 14. The prototype never writes a nearby vector; those cuts fall back to tier 3. On
  1280x720 that is half of the frames, so for the build the open choice is whether to add the tier-2 shape
  (lossless N..m-1, then crafted at m), to re-partition unwritable blocks (needs a token re-encode, not only a
  replay), or to take the 47% as it is.
- **Point (b)** stands as written above (no flat picture, so no slot). **Point (c)**: measured above.

### 5.3 Crafted-parse, attempt 1 (job 261128-200026-idrcut, author-run): a pure-Python tile parse, no compiled helper
**Outcome: frame N's log now comes from Python (`spikes/vp9/crafted/tileparse.py`), with no patched decoder present.**
On the frames run here it gives the same (probability, bit) log, the same 8 stats and the same crafted frame bytes as
craftdec. One cut made with the Python path alone (no `CRAFTDEC` in the environment) was exact from N in vp9 and
libvpx-vp9.

**Search (step 0).** Searched again for a VP9 tile or mode-info parser to port, in Python, Rust or JS. The Rust
`vp9-parser` crate parses frame headers only. The Rust `cros_codecs` VP9 decoder parses headers and hands tiles
to a hardware backend. `vpx-rs` and `shiguredo_libvpx` (Rust) and ogv.js (JS, Emscripten) are bindings or builds of
libvpx. `jsvpx` (hand-written JS) comes from VP8 code, and no VP9 tile parse was found in it. No Python VP9 tile
parser was found. FFmpeg's `vp9` decoder is C, like libvpx. So the parse is a port of libvpx v1.15.2's own decoder:
`vp9_decodeframe.c` (decode_tiles, decode_partition, decode_block), `vp9_decodemv.c` (all of it, dec_find_mv_refs
and append_sub8x8_mvs_for_idx included), `vp9_detokenize.c` (decode_coefs, contexts with the edge shift),
`vp9_pred_common.c` (reference contexts) and `vp9_mvref_common.h`. Reused: libvpx's own tables (scans,
neighbours, Pareto, bands, cat probabilities, block lookups), extracted from its source by `gen_tables.py` into
`tables.json`. Also reused: `tool/vp9hdr.py` (uncompressed header, BoolDec, inv_remap, context offsets),
`tool/default_ctx.bin`, and `tool/vp9cut.py`'s `Bool` for the re-encode.

**What it parses.** Every bool of every tile of every non-key frame from the window's keyframe up to N, in
libvpx's order, with libvpx's probabilities: partition (with its context), skip, intra/inter, tx size, reference
labels (single and compound, with all four context functions), inter modes and their context, the switchable
filter, intra modes (y, sub-8x8, uv), motion vectors with the decoder's candidate lists (previous-frame vectors
included, early break and clamping as in dec_find_mv_refs), and every coefficient token with its band, context,
scan (by tx type for intra luma) and above/left nonzero contexts. No pixels are reconstructed. Frames before N are
parsed only for the vector field that N reads (the chain from the keyframe, whose field is all intra). Frame N is
parsed with the patch's re-code ported line for line: the crafted inter-mode context from `craft_mode`, candidate
lists with `use_prev_frame_mvs` 0, ZEROMV kept, NEARESTMV / NEARMV / NEWMV against the new lists, and the 8 stats.
`craft.py` uses it when `CRAFT_PARSE=py` is set or `CRAFTDEC` is unset. The re-encode and the cut are unchanged.

**What it refuses (Unsupported, so the cut goes to tier 3):** segmentation enabled (tier 1 refuses it too),
an intra-only frame in the chain, a frame whose context is unknown because an adapting frame saved into it, and,
in the cut path (`craft.py`), **any compound block in frame N**. Compound prediction is parsed: the reference
mode, compound reference and its context, both labels in the candidate lists, and both vectors in the patch's
loops. But no compound block exists in any frame compared here (stat 5 is 0 on all 122 frames, as on the
crafted-spike's 445). The compound code is therefore untested, and the method refuses such a frame rather than
serve it. `compare.py` parses compound blocks without refusing, so a checker can compare it on a source that has one.

**Author-run comparison with craftdec** (`compare.py`, one core; `$W/scratch/261128-200026-idrcut/cmp_*.jsonl`):
- enc_nohidden_g75: all 118 non-key display frames. **118 of 118 crafted frames byte-identical, stats equal on 118
  of 118.** 101 of 118 have no unwritable block, as the crafted-spike's scan has.
- hd_g120_nohidden: frames 2 to 5. 4 of 4 byte-identical with stats equal, including frames 3 to 5, which
  have 1 to 2 unwritable blocks.
- enc_crew_fpar: not run in this job, for lack of time. The full 445-frame comparison is the check's job (gate P1).

**Author-run cut with the Python path alone** (`CRAFTDEC` unset; `craft.py`): enc_nohidden_g75 d=20 was exact 55/55
in vp9 and 55/55 in libvpx-vp9, and the control (source frame N) got 0/55. The crafted frame was 7,602 bytes, the
same as craftdec's in 5.2. 132,289 bytes added, 6.7 s in all, of which the Python parse of the 20-frame chain plus
frame N took 1.3 s.

**Seconds per frame (author-run, Mac, one core, Python 3 from the venv).** Python parse of one frame in the chain:
median 0.038 s, largest 0.27 s at 352x288 (118 frames), and 0.12 to 0.19 s at 1280x720 (4 frames, 33,060 to
48,005 bools). The re-encode of frame N is 0.004 to 0.04 s at 352x288. That is below 5.1's estimate of 0.5 to 4 s.
A cut at N parses every frame from the keyframe to N, so at 720p the parse grows by about 0.15 s per frame of
distance (an estimate from these 4 frames). The median and largest over hd_g120_nohidden's 238 frames are for P3.

**Lines.** `tileparse.py` 1,137 lines. That includes about 85 lines copied from `tool/vp9hdr.py`'s
`apply_compressed`, extended with tx_mode and the reference mode, which the tool's function does not return.
`gen_tables.py` 63, `tables.json` (data), `compare.py` 77, and 20 lines added to `craft.py`. That is more than 5.2's
estimate of about 1,050 lines, because the parse keeps libvpx's structure function by function.

## 6. Refusals and the per-cut report
Refused by the tool mode (no output), each with its reason line:
| class | reason |
|---|---|
| profile other than 0 | hidden frames and the lossless head are built for 8-bit 4:2:0 only |
| the frame size changes in the file | slot pictures and the head are encoded at one size; reference scaling not handled |
| a packet without exactly one shown frame as its last frame | display frames cannot be named by packet |
| render size differs from frame size | the lossless frames would show at another size |
| N outside the stream | - |
The reasons in this table say what the prototype handles, not what the codec is. The codec facts behind the
classes: the profile is a header field and profiles above 0 carry bit depth and subsampling fields
(`vp9_decodeframe.c` 2655-2663, 2580-2598) [C28]; an inter frame may take a new size without a keyframe, and its
references are then scaled (`setup_frame_size_with_refs` 1555-1576; scale factors 2755-2766) [C27]; packets and
shown frames, section 1 [C1] [C2] [C3]; render size, section 4 [C23].

On a profile-0 file of constant size the prototype refuses no display frame: tier 3 always applies. "Motion vectors of a
shown predecessor", segmentation, adaptation and unknown contexts are tier-1 reasons, printed inside the METHOD
line of the tier that served the frame, never refusals.

Per cut, one stderr line and the same fields in the JSON summary (`method`, `reason`, `recoded_frames`,
`bytes_added`, `state`), as `docs/design/smart-cut-and-choice.md` (lines 201-207) does for H.264:
```
METHOD: copy (N is a keyframe; packets copied from N)
METHOD: tier1 (hidden-frame start at N, no shown frame re-coded; state=hdr; +136365 bytes over the copied frames, 234928 in all)
METHOD: tier2 (5 shown frames re-coded lossless, then hidden-frame start at d=37; state=hdr; +311593 bytes over the copied frames, 413658 in all)
METHOD: tier3 (5 shown frames re-coded lossless up to the keyframe at d=75; no decoder state used; +177939 bytes over the copied frames, 253647 in all)
```
"Bytes over the copied frames" = output packet bytes minus the source's packet bytes from N.

## 7. Proposed build gate lines (for the review to set)
Gated:
- every produced cut: every frame from N on md5-equal to the source decode in `vp9` and `libvpx-vp9`, and the frame
  count equal to the source's from N; cut points are display frames from the checker's own parse;
- on a profile-0 constant-size source no display frame is refused; every refusal's reason is on the list of
  section 6 and confirmed on the file;
- the METHOD line's tier equals the checker's own tier for that frame from the rule of section 2 (headers only);
- the output's packet times equal the source's from N shifted to 0, and its display size equals the source's
  (as ffprobe reports each; same container in and out, so WebM's whole-pixel rounding is on both sides), on the
  tool's own WebM and MP4;
- the tool runs with no compiled helper present (the patched decoder absent from the gate's environment);
- negative control: with the state frames left out, a tier-1 and a tier-2 cut differ or fail, on a source that is
  NOT error-resilient (on `enc_errres` the control is exact, see below, and must not be used: an error-resilient
  frame resets its own state [C29]);
- Chromium load and two seeks on the tool's own WebM, every tier present.
Reported, not gated: frames per tier and bytes added per tier (median, largest) per source; the output's
in-stream colour tag against the source's; the crafted-frame item.

## Quick runs of job 261127-073510-idrcut (author-run; a handful of cuts, one core)
`vp9tiers.py <ivf> --state hdr --frames ... --verify --webm`, both decoders, frame count compared:
| file | display N | method | re-coded shown frames | bytes added | vp9 | libvpx-vp9 |
|---|---|---|---|---|---|---|
| enc_r_crew_cif | 1 | tier1 | 0 | 70,775 | exact, 89 of 89 | exact, 89 of 89 |
| enc_r_crew_cif | 2 | tier2 (then d=13) | 11 | 438,966 | exact, 88 of 88 | exact, 88 of 88 |
| enc_r_crew_cif | 32 | tier2 (then d=37) | 5 | 311,593 | exact, 58 of 58 | exact, 58 of 58 |
| enc_r_crew_cif | 37 | tier1 | 0 | 136,365 | exact, 53 of 53 | exact, 53 of 53 |
| enc_r_crew_cif | 85 | tier3 (to the end) | 5 | 223,273 | exact, 5 of 5 | exact, 5 of 5 |
| enc_r_crew_cif | 89 | tier3 (to the end) | 1 | 50,794 | exact, 1 of 1 | exact, 1 of 1 |
| enc_errres | 40 | tier1 | 0 | 140,267 | exact, 50 of 50 | exact, 50 of 50 |
| enc_nohidden_g75 | 70 | tier3 (to keyframe d=75) | 5 | 177,939 | exact, 50 of 50 | exact, 50 of 50 |
| enc_nohidden_g75 | 100 | tier3 (to the end) | 20 | 776,328 | exact, 20 of 20 | exact, 20 of 20 |
| enc_aq3 (segmentation) | 88 | tier3 (to the end) | 2 | 28,352 | exact, 2 of 2 | exact, 2 of 2 |

The review's two tier-2 cuts (display 32 and display 2 of `enc_r_crew_cif`) are rows 3 and 2: confirmed, with the
header-only state in place of the dump.
Negative controls (state frames left out): `enc_r_crew_cif` display 1 (tier 1) and display 2 (tier 2): `vp9`
differs (from +0 and from +11, the first copied frame), `libvpx-vp9` fails to decode. `enc_errres` display 40:
exact in both without the state frames, as expected: every frame of an error-resilient stream resets the contexts
and the loop-filter deltas itself (`vp9_decodeframe.c` lines 2819-2820 call `vp9_setup_past_independence`;
`vp9_entropymode.c` 440-442 and 452-455) and has `use_prev_frame_mvs` 0 (2986-2989) [C29], so that file cannot
serve as a control.

Planned method per display frame, headers only (`--plan`, nothing encoded; the sweep produces and compares them):
| file | display frames | copy | tier1 | tier2 | tier3 |
|---|---|---|---|---|---|
| enc_r_buck480p30_na | 90 | 2 | 7 | 57 | 24 |
| enc_r_crew_cif | 90 | 1 | 8 | 73 | 8 |
| enc_crew_fpar | 90 | 1 | 1 | 0 | 88 |
| tv_vp90-2-08-tile_1x2 | 10 | 1 | 0 | 0 | 9 |
| tv_vp90-2-08-tile_1x2_frame_parallel | 10 | 1 | 1 | 0 | 8 |
| tv_vp90-2-08-tile-4x4 | 5 | 1 | 0 | 0 | 4 |
| enc_adapt2p | 90 | 1 | 0 | 0 | 89 |
| enc_nohidden_g75 | 120 | 2 | 2 | 0 | 116 |
| enc_errres | 90 | 1 | 89 | 0 | 0 |
| enc_aq3 | 90 | 1 | 0 | 0 | 89 |
685 display frames, none refused: copy 12, tier 1 108, tier 2 130, tier 3 435. Where the stream has no hidden
frames and is not error-resilient, almost every frame is tier 3: lossless up to the next keyframe.

## Sweep (compute t7-261127-073510-idrcut; author-run)
`spikes/vp9/sweep2.sh`: every display frame of the ten files cut by `vp9tiers.py --state auto` (headers, the dump
only where a needed context is unknown), each cut decoded by `vp9` and `libvpx-vp9` and compared per frame with
the source decode from N (md5 and frame count), then muxed to WebM (`-c copy`), decoded again and its packet times
compared. Output: `$W/runs/t7-261127-073510-idrcut/summary.txt`, `results.txt`. No `DIFF`, `ERROR`, `REFUSE` or
`Traceback` line outside the controls.

Per file and method (bytes added = output packet bytes minus the source's packet bytes from N):
| file | method | display frames | exact in both decoders, frame count equal | WebM decode same, times = source | re-coded shown frames: median / most | bytes added: median | largest |
|---|---|---|---|---|---|---|---|
| enc_r_buck480p30_na | copy | 2 | 2 | 2 | - | 0 | 0 |
| enc_r_buck480p30_na | tier1 | 7 | 7 | 7 | 0 | 73,669 | 75,754 |
| enc_r_buck480p30_na | tier2 | 57 | 57 | 57 | 6 / 13 | 105,232 | 118,813 |
| enc_r_buck480p30_na | tier3 | 24 | 24 | 24 | 8.5 / 20 | 28,515 | 71,233 |
| enc_r_crew_cif | copy | 1 | 1 | 1 | - | 0 | 0 |
| enc_r_crew_cif | tier1 | 8 | 8 | 8 | 0 | 136,604 | 145,822 |
| enc_r_crew_cif | tier2 | 73 | 73 | 73 | 6 / 13 | 351,845 | 595,627 |
| enc_r_crew_cif | tier3 | 8 | 8 | 8 | 4.5 / 8 | 211,852 | 320,871 |
| enc_crew_fpar | copy | 1 | 1 | 1 | - | 0 | 0 |
| enc_crew_fpar | tier1 | 1 | 1 | 1 | 0 | 39,617 | 39,617 |
| enc_crew_fpar | tier3 | 88 | 88 | 88 | 44.5 / 88 | 1,544,409 | 2,945,201 |
| tv_vp90-2-08-tile_1x2 | copy | 1 | 1 | 1 | - | 0 | 0 |
| tv_vp90-2-08-tile_1x2 | tier1 (state from the dump) | 1 | 1 | 1 | 0 | 1,155,644 | 1,155,644 |
| tv_vp90-2-08-tile_1x2 | tier3 | 8 | 8 | 8 | 4.5 / 8 | 2,176,727 | 4,212,073 |
| tv_vp90-2-08-tile_1x2, headers only | copy | 1 | 1 | 1 | - | 0 | 0 |
| tv_vp90-2-08-tile_1x2, headers only | tier3 | 9 | 9 | 9 | 5 / 9 | 2,417,111 | 4,755,261 |
| tv_vp90-2-08-tile_1x2_frame_parallel | copy | 1 | 1 | 1 | - | 0 | 0 |
| tv_vp90-2-08-tile_1x2_frame_parallel | tier1 | 1 | 1 | 1 | 0 | 1,155,106 | 1,155,106 |
| tv_vp90-2-08-tile_1x2_frame_parallel | tier3 | 8 | 8 | 8 | 4.5 / 8 | 2,196,060 | 4,269,397 |
| tv_vp90-2-08-tile-4x4 | copy | 1 | 1 | 1 | - | 0 | 0 |
| tv_vp90-2-08-tile-4x4 | tier3 | 4 | 4 | 4 | 2.5 / 4 | 1,481,698 | 2,357,370 |
| enc_adapt2p | copy | 1 | 1 | 1 | - | 0 | 0 |
| enc_adapt2p | tier3 | 89 | 89 | 89 | 45 / 89 | 1,539,848 | 3,097,318 |
| enc_nohidden_g75 | copy | 2 | 2 | 2 | - | 0 | 0 |
| enc_nohidden_g75 | tier1 | 2 | 2 | 2 | 0 | 44,778 | 49,940 |
| enc_nohidden_g75 | tier3 | 116 | 116 | 116 | 29.5 / 73 | 1,080,080 | 2,542,357 |
| enc_errres | copy | 1 | 1 | 1 | - | 0 | 0 |
| enc_errres | tier1 | 89 | 89 | 89 | 0 | 140,267 | 149,393 |
| enc_aq3 (segmentation) | copy | 1 | 1 | 1 | - | 0 | 0 |
| enc_aq3 (segmentation) | tier3 | 89 | 89 | 89 | 45 / 89 | 53,862 | 400,807 |

Totals. 685 display frames, none refused, 685 cuts: copy 12, tier 1 109 (one of them with the state from the
dump), tier 2 130, tier 3 434. With the 10 cuts of the headers-only re-run of `tv_vp90-2-08-tile_1x2` (the one
file where the dump changes the plan): **695 cuts, 695 exact in `vp9` and in `libvpx-vp9` with the frame count
equal to the source's from N; 695 WebM decodes equal to the IVF's; 695 with the source's packet times.**
Headers only, as the tool mode is designed, the 685 are copy 12, tier 1 108, tier 2 130, tier 3 435 (the plan
table above), every one of them produced and exact: 675 in the main run plus the 10 of the re-run.

Per method over all files, HEADERS ONLY, as the tool mode is designed (the 675 cuts of the main run on the nine
files where the dump changes nothing, plus the 10 `HDRONLY-CUT` rows of `tv_vp90-2-08-tile_1x2`; computed in job
261127-093007-idrcut from `results.txt` of the same compute, author-run, nothing re-run):

| method | cuts | shown frames re-coded: median / most | bytes added: median | largest |
|---|---|---|---|---|
| copy | 12 | - | 0 | 0 |
| tier 1 | 108 | 0 | 139,192.5 | 1,155,106 |
| tier 2 | 130 | 6 / 13 | 201,566 | 595,627 |
| tier 3 | 435 | 33 / 89 | 865,926 | 4,755,261 |

(The tier-1 median is the mean of the two middle cuts; 139,192 as a whole number.) Bytes per re-coded shown frame
(bytes added / frames re-coded, median over cuts), headers only: tier 3 33,552; tier 2 49,884 (that figure
includes the tier-1 superframe).

The same line for the DUMP run (`--state auto`, which used the dump for one cut of `tv_vp90-2-08-tile_1x2`; not
the tool mode's figures, kept because attempt 1 gave them unlabelled): tier 1, 109 cuts, bytes added median
139,205, largest 1,155,644; tier 2 as above; tier 3, 434 cuts, 33.5 shown frames re-coded at the median (89 at
most), bytes added median 861,190, largest 4,269,397; bytes per re-coded shown frame, tier 3 33,504.

What the sweep says about reach, plainly:
- Tier 2 exists only where the encoder made hidden frames (the two default 2-pass encodes): there 130 of 180
  display frames are tier 2, at 6 re-coded frames in the median.
- Where the stream has no hidden frames and is not error-resilient (`enc_crew_fpar`, `enc_nohidden_g75`,
  `enc_adapt2p`, `enc_aq3`, the three test vectors), almost every frame is tier 3: exact, but the output carries
  lossless frames up to the next keyframe or the end (up to 89 frames; up to 4.8 MB, headers only, over a 10-frame 1x2-tile
  vector). The cost of tier 3 is the keyframe distance; the crafted frame of section 5 is what would remove it.
- The error-resilient file is tier 1 on every frame (89 of 89): no frame of it reads a predecessor's motion
  vectors or a saved context [C29].
- The adapting 2-pass encode (`enc_adapt2p`) and the segmentation encode (`enc_aq3`) are served whole by tier 3
  (89 of 89 each), with no state source.

Negative controls (the same cut with the state frames left out), 9: 8 differ from the source or fail to decode in
both decoders (tier 1 on `enc_r_buck480p30_na`, `enc_r_crew_cif`, `enc_crew_fpar`, `enc_nohidden_g75`, both 1x2
vectors; tier 2 on `enc_r_buck480p30_na` display 8 and `enc_r_crew_cif` display 2). The ninth, `enc_errres`
display 1, is exact in both without the state frames, as in the quick run: not usable as a control.

Header-only state against the dump, as run inside the sweep: the table of section 3 again, line for line (no
field mismatch on any file; 2,619 known contexts, 2,619 equal).

Statements of this design the sweep was read against: the plan table (equal, apart from the one dump-served
frame), section 3's "the dump buys one frame" (1 cut has `state=dump`), the seek marks and times of section 4
(counts there). None was contradicted. Corrected by this job: section 2's remark that the byte columns would
settle the tier-2/tier-3 choice (they cannot, see there), and the aspect statement (WebM rounds to whole pixels).

Quick container run of job 261127-083506-idrcut (`spikes/vp9/muxcheck.sh`, 4 cuts, one core, author-run): the
cut IVF muxed by `ffmpeg -c copy -aspect 16:11 -color_primaries bt709 -color_trc bt709 -colorspace bt709
-color_range tv` to WebM and to MP4.
| file | display N | method | WebM: both decoders | MP4: both decoders | packet times off the source's by more than 1 ms (WebM / MP4) | key packets (WebM = MP4) | display aspect WebM / MP4 | colour tags reported (both) |
|---|---|---|---|---|---|---|---|---|
| enc_r_crew_cif | 32 | tier2 | exact, 58 | exact, 58 | 0 / 0 | 0, 5 | 419:288 / 16:11 | tv, bt709 x3 |
| enc_r_crew_cif | 37 | tier1 | exact, 53 | exact, 53 | 0 / 0 | 0 | 419:288 / 16:11 | tv, bt709 x3 |
| enc_nohidden_g75 | 70 | tier3 | exact, 50 | exact, 50 | 0 / 0 | 0, 5 | 419:288 / 16:11 | tv, bt709 x3 |
| enc_r_buck480p30_na | 8 | tier2 | exact, 82 | exact, 82 | 0 / 0 | 0, 13 | 349:240 / 16:11 | tv, bt709 x3 |

First packet time 0 in all eight outputs. So MP4 output of all three tiers decodes exact in both decoders with
the same sync samples as the WebM, and aspect and colour tags given at the mux are what ffprobe reports
(WebM aspect in whole pixels). Still not measured anywhere: a WebM or MP4 SOURCE read directly (the prototype's
sources are IVF made from WebM), through PyAV, and Chromium on these outputs; those are the build's.

## Files (all under `spikes/vp9/`)
`vp9hdr.py` (header-only state; `vp9hdr.py <ivf> <dump prefix>` compares with the dump), `vp9tiers.py` (the tiers
by display frame; `--plan`, `--verify`, `--webm`, `--control`), `vp9cut.py` (the spike's tier 1, now taking either
state source), `default_ctx.bin`, `setup2.sh` (the four further files), `sweep2.sh` + `summary2.py` (the sweep), `muxcheck.sh` (the quick WebM/MP4 container run),
and the spike's `setup.sh`, `dumpdec.c`, `libvpx-statedump.patch`, `sweep.sh`, `NOTES.md`.

## Citations
One row per codec statement of this design. Files are libvpx v1.15.2, upstream line numbers; every range was
opened in job 261127-093007-idrcut (`git show v1.15.2:<file>`), the attempt-3 additions in job
261127-095506-idrcut. Paths: `decodeframe` =
`vp9/decoder/vp9_decodeframe.c`, `decoder` = `vp9/decoder/vp9_decoder.c`, `decodemv` =
`vp9/decoder/vp9_decodemv.c`, `entropymode` = `vp9/common/vp9_entropymode.c`. The numbers are this design's own;
the attempt-1 check counted its own way (its #11 is row 16 here, its #24 is row 25).

| # | section | the statement, in a few words | file | lines |
|---|---|---|---|---|
| C1 | 1 | a packet may hold several frames; superframe index with a 3-bit frame count and a size per frame; frames decoded in index order, any mix of shown and hidden | `decoder`; `vp9/vp9_dx_iface.c` | 529-548 (count at 546); 362-386 |
| C2 | 1 | `show_frame` header bit; a hidden frame gives no picture out | `decodeframe`; `decoder` | 2685; 510 |
| C3 | 1, 3 | show-existing frame: one bit and a 3-bit slot number, shows that slot's picture, refreshes nothing, frame ends after the header | `decodeframe` | 2666-2682; 2975-2979 |
| C4 | 2, 4 | a keyframe refreshes all eight slots (`refresh_frame_flags = (1 << REF_FRAMES) - 1`; `REF_FRAMES` is 8) | `decodeframe`; `vp9/common/vp9_onyxc_int.h` | 2694; 36-37 |
| C5 | 2, 4 | a keyframe resets all four contexts, the loop-filter deltas and the segment features through `vp9_setup_past_independence`, which resets no slot (`FRAME_CONTEXTS` is 4) | `entropymode`; `decodeframe`; `vp9/common/vp9_onyxc_int.h` | 424-469 (430, 440-442, 452-455, 468); 2819-2820; 43-44, 363-365 (`frame_is_intra_only`: keyframe or intra-only) |
| C6 | 2, 3 | `use_prev_frame_mvs`: not error-resilient, same size, previous frame not intra-only, shown, not a keyframe; `last_show_frame` set after each decoded frame | `decodeframe`; `decoder` | 2986-2989; 479 |
| C7 | 2 | coefficient adaptation uses another update factor right after a keyframe | `vp9/common/vp9_entropy.c` | 1088-1097 |
| C8 | 2 | uv-mode probabilities: no update in the compressed header, changed only by adaptation | `decodeframe`; `entropymode` | 2866-2912; 369-370 |
| C9 | 2 | a motion-vector probability update writes `(literal << 1) \| 1`, an odd value; every motion-vector probability the compressed header updates goes through that function | `decodeframe` | 135-139 (138); 141-166 (`read_mv_probs`, updates at 144-165), 2910 (its one call) |
| C10 | 2 | at most 8 frames in a superframe (3-bit count plus 1; `sizes[8]`) | `decoder`; `vp9/vp9_dx_iface.c` | 529-530, 546; 345 |
| C11 | 2 | a tile column is at most 64 superblocks (4096 pixels) wide; a wider frame has a minimum of 2 tile columns | `vp9/common/vp9_tile_common.c`; `decodeframe` | 15-16, 39-43, 51-55; 1631-1638 |
| C12 | 2 | segmentation is a per-frame header flag; with it on, a frame can take its segment map from the previous frame's; the maps swap after a frame with segmentation on | `decodeframe`; `decodemv`; `decoder` | 1341-1342; 146-165; 481 |
| C13 | 2, 5 | lossless = base quantiser index 0 and three deltas 0; residual by the 4x4 Walsh-Hadamard transform, 4x4 only | `decodeframe` | 1416-1422; 199-200, 212-213; 2879 |
| C14 | 2 | intra-only is read only for a hidden frame; an intra-only frame names its refresh mask | `decodeframe` | 2708; 2733 |
| C15 | 2 | `frame_type` and `show_frame` are separate bits, so a keyframe may be hidden | `decodeframe` | 2684-2685 |
| C16 | 3 | where each per-frame header field is read: show-existing, frame type, show, `error_resilient_mode`, intra-only, `reset_frame_context`, refresh masks, reference slots, sizes, `refresh_frame_context`, `frame_parallel_decoding_mode`, `frame_context_idx`, segmentation flag, lossless | `decodeframe` | 2666-2682, 2684, 2685, 2686, 2708, 2710-2711, 2694 / 2733 / 2740, 2741-2748, 1517-1522 and 1555-1576, 2784-2791, 2795, 1341-1342, 1416-1422 |
| C17 | 3 | loop-filter deltas are read in the header and reset by `vp9_setup_past_independence` | `decodeframe`; `entropymode` | 1384-1408; 440-442 |
| C18 | 3 | `last_frame_type` and `last_intra_only` are taken from the previous header at the start of the next | `decodeframe` | 2648-2649 |
| C19 | 3 | a show-existing frame does not change `last_show_frame`; `last_width`/`last_height` are copied after every frame, and a show-existing header returns before any size is read, so they stay the previous non-show-existing frame's | `decoder`; `decodeframe` | 478-482 (482-486 in the patched checkout), 487-488; 2681 (return), 2701, 2734, 2750 (the size calls), 1508-1509, 1521, 1605 |
| C20 | 3 | a frame loads `frame_contexts[frame_context_idx]`, applies compressed-header deltas, adapts from symbol counts only if neither error-resilient nor frame-parallel, saves if `refresh_frame_context`. The adaptation reads `cm->counts` (coefficients `vp9_entropy.c` 1061-1063 in `adapt_coef_probs`, called at 1099; modes `entropymode` 344; motion vectors `vp9_entropymv.c` 159). The tile decode fills them: zeroed in the header when the frame is neither error-resilient nor frame-parallel (`decodeframe` 2787); `xd.counts = &cm->counts` in the single-thread tile loop `decode_tiles` (2070-2071); the worker paths count per tile and add into `cm->counts` (row-wise 1979-1980, 2377-2378 with 2438; tile workers 2478-2479 with 2567); a mode count `++counts->intra_inter` (`decodemv` 443-444), motion-vector counts (`decodemv` 281, 411-412 into `vp9_inc_mv`, `vp9_entropymv.c` 139-142), coefficient counts (`vp9_detokenize.c` 119, 154-157, 163, 27-30) | `decodeframe`; `vp9/decoder/vp9_dsubexp.c`; `vp9/common/vp9_entropy.c`; `entropymode`; `vp9/common/vp9_entropymv.c`; `decodemv`; `vp9/decoder/vp9_detokenize.c` | 2993, 2866-2912, 3050-3057, 3064-3065, 2787, 2070-2071, 1979-1980, 2377-2378, 2438, 2478-2479, 2567; 67-72; 1061-1063, 1099; 344; 159, 139-142; 443-444, 281, 411-412; 119, 154-157, 163, 27-30 |
| C21 | 3 | context resets: all four on a keyframe, an error-resilient frame or `reset_frame_context` 3; one on `reset_frame_context` 2; the function runs only for keyframes, intra-only and error-resilient frames | `decodeframe`; `entropymode`; `vp9/common/vp9_onyxc_int.h` | 2710-2711, 2819-2820; 452-458; 363-365 |
| C22 | 3 | the default probabilities and the `FRAME_CONTEXT` structure | `entropymode`; `vp9/common/vp9_entropymode.h` | 447-450 (323); 44-60 |
| C23 | 4, 6 | render size: defaults to the frame size, a header bit gives another | `decodeframe` | 1463-1468 (called 1522, 1606) |
| C24 | 4 | a keyframe header carries colour space and range; a profile-0 intra-only frame carries none and sets BT.601 | `decodeframe` | 2593-2595, 2693; 2717-2727 (2724) |
| C25 | 5 | the previous frame's motion field enters the next frame only as reference labels and vectors per 8x8 position | `vp9/common/vp9_mvref_common.c`; `decodemv` | 73-79, 99-122; 545-592 (blocks 545-551 and 571-594), 819, 832-841 |
| C26 | 5 | a frame's tile data holds partition, per-block modes, labels and vectors with candidate lists, coefficient tokens, intra blocks | `decodeframe`; `decodemv`; `vp9/decoder/vp9_detokenize.c` | 1173, 913; 484, 691, 354; 115, 275 |
| C27 | 6 | an inter frame may change the frame size without a keyframe; references are then scaled | `decodeframe` | 1555-1576, 2755-2766 |
| C28 | 6 | the profile is a header field; profiles above 0 carry bit depth and subsampling | `decodeframe` | 2655-2663, 2580-2598 |
| C29 | 7, quick runs, sweep | an error-resilient frame: `use_prev_frame_mvs` 0, all contexts and the loop-filter deltas reset on every frame, no context saved, no adaptation | `decodeframe`; `entropymode` | 2986-2989, 2819-2820, 2784-2791; 440-442, 452-455 |
| C30 | 2 | libvpx's encoder with `lossless` on: lowest and highest allowed quantiser index 0; the three deltas set to 0 with the base index unless the uv-delta option is non-zero; Walsh-Hadamard chosen when base index and deltas are all 0 | `vp9/vp9_cx_iface.c`; `vp9/encoder/vp9_quantize.c`; `vp9/encoder/vp9_encodeframe.c` | 552-555; 296-301; 6083-6084, 6094, 6096 |

30 rows (C30 and the added lines of C5, C9, C19, C20, C21 opened in job 261127-095506-idrcut). Not codec statements, so not in the table: what the prototype or the tool does or refuses (sections 2,
3, 4, 6), container behaviour of ffmpeg's WebM and MP4 muxers (section 4, measured), every count and byte figure
(measured, author-run), and the estimate and inference of section 5 (marked there).
