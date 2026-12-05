# The idrcut method

This document specifies the method idrcut uses to start an H.264 stream at an arbitrary frame without re-encoding the frames that follow. It is written so that the method can be implemented in another codebase, for example in C inside FFmpeg, without reading the reference implementation.

- The reference implementation is Python (`tool/pcmcut.py` for the bitstream, `tool/mux.py` for the MP4 file) and is experimental. This document describes its version 7, which differs from version 6 only in where the reference decode starts (section 3.3) and in keeping language tags (section 5), and the version 10 smart cut (section 3.12). Sections 2, 3.1 and 6 note later changes; [CHECKS.md](CHECKS.md) describes every version. The VP9 and AV1 modes are described in [docs/design/vp9-exact-start.md](design/vp9-exact-start.md) and [docs/design/av1-exact-start.md](design/av1-exact-start.md).
- The code and this document were written with an AI model (Claude) from the author's idea. The results were checked by a separate agent that did not write the tool.
- Licence: MIT. Author: speckofthecosmos.
- Clause numbers refer to Rec. ITU-T H.264 and are the ones the code and its comments cite (its Table A-1 values are taken from the 06/2019 edition).

## 1. Problem and idea

A stream copy can start only at a random access point, because the pictures after any other point are predicted from pictures before it. Starting a stream on an arbitrary frame N therefore normally means re-encoding from the previous keyframe. idrcut instead decodes the source up to N and writes the exact decoded picture back into the stream as a new IDR picture made of I_PCM macroblocks, which carry raw samples, so the new picture is bit-exact and needs no encoder. Every earlier picture that later frames still reference is rebuilt in the same way, so the decoder holds the same reference pictures it held when it decoded the source. The rebuilt pictures that must not be shown are hidden with an MP4 edit list. Every slice from the cut onward is copied byte for byte, apart from the slice header fields whose values must change.

By default a tiny IDR of the tool's own goes in front of the raw pictures (section 3.5), and the raw copy of frame N is then a non-IDR picture.

## 2. Preconditions and refusals

The input is a raw Annex B H.264 stream and the MP4 or MOV file it came from. Since version 9 `pcmcut.py` also reads the MP4 itself ([CHECKS.md, Version 9](CHECKS.md#v9)), and since version 11.8 H.264 in Matroska/WebM, MPEG-TS and other MOV-family files is first remuxed to MP4 with ffmpeg ([CHECKS.md, Version 11.8](CHECKS.md#v11-8)). Anything the method does not model is refused: exit code 3, nothing written, and the reason on standard error after `REFUSED:`.

Two terms are used below. A picture is *unmodelled* when it carries a memory_management_control_operation other than 1 (that is, 2 to 6), is an IDR with long_term_reference_flag = 1, has a ref_pic_list_modification with modification_of_pic_nums_idc 2, 4 or 5, or follows a frame_num gap that the SPS allows. L is the first unmodelled picture in decode order. E is the first copied picture (section 3.4).

| Condition | Reason as printed |
|---|---|
| Removing and re-inserting emulation prevention bytes does not give back the same NAL unit | `emulation-prevention round trip failed` |
| The parser's units do not pair one to one with the NAL units | `could not align ffmpeg header trace with the NAL units (k/n)` |
| Any SPS differs from the first in seq_parameter_set_id, log2_max_frame_num_minus4, pic_order_cnt_type, log2_max_pic_order_cnt_lsb_minus4, picture size, frame_mbs_only_flag, chroma_format_idc, either bit depth, separate_colour_plane_flag, qpprime_y_zero_transform_bypass_flag or max_num_ref_frames | `SPS changes size, POC/frame_num layout or format mid-stream` |
| frame_mbs_only_flag = 0 | `interlaced/field coding (frame_mbs_only_flag=0)` |
| chroma_format_idc other than 1, or a bit depth other than 8 | `only 8-bit 4:2:0 is implemented` |
| pic_order_cnt_type = 1 | `POC type 1 not implemented` |
| num_slice_groups_minus1 > 0 in any PPS | `slice groups (FMO)` |
| A slice with first_mb_in_slice other than 0 whose frame_num, pic_order_cnt_lsb, nal_unit_type or reference status differs from the current picture's, or a non-VCL NAL unit between two slices of one picture | `slice does not belong to the current picture (arbitrary slice order / missing first slice)` |
| An SP or SI slice | `SP/SI slices` |
| redundant_pic_cnt > 0 | `redundant pictures` |
| A reference picture whose frame_num is not the previous reference picture's plus 1, when gaps_in_frame_num_value_allowed_flag = 0 | `frame_num gap in a stream whose SPS does not allow gaps (decoder error concealment, not modelled)` |
| L at or before E | `long-term reference / memory reset syntax (MMCO 2-6, long-term IDR or list modification) or a frame_num gap before the first copied picture` |
| L after E, a rebuilt picture still in the simulated buffer just before L, and a B picture from L up to the next IDR (exclusive) or the next MMCO 5 picture (inclusive) | `long-term reference / memory reset syntax or a frame_num gap while a synthesized picture is still in the reference buffer, followed by B pictures (their direct prediction is not modelled past it)` |
| N not a display index of the stream | `N=... outside 0..(count-1)` |
| A B picture whose simulated list 1 is empty | `B picture i with an empty list 1` |
| The earliest picture to rebuild is not a reference picture | `first synthesized picture is not a reference picture` |
| The POC offset K (section 3.5) is at least MaxPicOrderCntLsb / 2 | `POC range too large for the extra IDR` |
| The last rebuilt reference before E is not in the target buffer, so nothing would unmark it | `a synthesized reference would stay in the buffer (no later reference picture to unmark it)` |
| The reference decode gives two pictures, or a negative index, for one display index | `reference decode timestamps do not map one picture to one display index` |
| No decoded picture for a display index at or after N that must be rebuilt, for example a cut before the source's first recovery point | `the reference decode outputs no picture for display index d (e.g. before the source's recovery point: the source itself shows no defined picture there)` |
| A hidden picture that neither decode outputs, or the two decodes of section 3.3 disagree | `the reference decode outputs no picture for display index d`, or `reference decode with +showall disagrees with the normal decode on a picture both output` |
| `--profile` other than 100 or 110, or a source that is not High or High 10 | `--profile only switches between High (100) and High 10 (110), whose SPS syntax is identical` |
| `--level=auto` with no VUI timing and no `--frame-interval` | `--level=auto needs the frame interval: VUI timing_info or --frame-interval=SECONDS` |
| `--level=auto` and no level fits | `--level=auto: no level up to 6.2 meets the limits` |

The refusals that follow a reference decode end with the number of error lines the decoder logged, when it logged any. The MP4 writer refuses, also with exit 3, when the original file has fewer timestamped video packets than the display indices the cut needs, when libavformat cannot write one of the audio streams to MP4, under `--refuse-dropped-streams` (section 5), and when the empty edit of section 5 is not a whole number of movie ticks.

## 3. Procedure

### 3.1 Parsing and access units

The stream is split at `00 00 01` start codes. The value and bit position of every field of every SPS, PPS, slice header and SEI message are taken from ffmpeg's own parser (the `trace_headers` bitstream filter). Since version 8 the tool reads the slice headers with its own cheaper parser and runs ffmpeg's trace on the distinct SPS and PPS only, unless `--full-parse` is given or the stream has something the cheaper parser does not cover; the output is the same ([CHECKS.md, Version 8](CHECKS.md#v8)). A bit position counts from the first bit of the NAL unit header, in the NAL unit with emulation prevention bytes removed; that is where the field patches of section 3.7 are applied.

A picture begins at a slice with first_mb_in_slice = 0. Non-VCL NAL units before a picture's first slice form its *prefix*. NAL units of types 10, 11 and 12 (end of sequence, end of stream, filler data) directly after a picture's last slice form its *suffix*. Anything after the last picture is kept as a tail. A picture is a B picture if any slice is B, otherwise P if any slice is P, otherwise I.

### 3.2 Picture order count and display order

POC is derived per 8.2.1: for type 0 from pic_order_cnt_lsb and the previous reference picture's MSB and LSB, reset at an IDR; for type 2 as 2 x (FrameNumOffset + frame_num), minus 1 for a non-reference picture. A picture with MMCO 5 gets POC 0 and resets the previous values. Each picture's output key is (period, POC), where period increases at every IDR and every MMCO 5 picture. The display index of a picture is the rank of its key over the whole stream. N is a display index.

### 3.3 Reference decode

Every picture to be rebuilt needs its exact decoded samples at the full coded size, a whole number of macroblocks with cropping ignored, as 8-bit planar 4:2:0. Decoded pictures are matched to pictures by display index, never by counting output frames: ffmpeg outputs no picture before a non-IDR stream's recovery point, and may drop one when it has to grow its reorder buffer mid-stream.

The reference implementation wraps every access unit in NUT with pts set to the display index (plus a constant so that pts is never below dts) and dts set to the k-th smallest display index. In this copy every SPS declares the source's own reorder depth (the rewrite of section 3.8; slice data untouched). ffmpeg decodes it from the first picture with `-flags2 +ignorecrop -apply_cropping none` to raw yuv420p, and each output frame's pts gives its display index. Only frames of exactly W x H x 3/2 bytes are taken.

**Where the decode starts.** Nothing decoded after an IDR refers to a picture before it: the IDR empties the decoded picture buffer and resets POC and frame_num. So the decode starts at the last IDR at or before the earliest picture to rebuild (every picture it must deliver comes at or after that one), and its input ends 34 access units after the last picture to rebuild: ffmpeg outputs a picture at the latest once more pictures than its reorder delay (at most 16) follow it, and nothing decoded later changes a picture already decoded. In front of the start IDR's own NAL units, after its access unit delimiter if it has one, go every SPS and PPS id in the version sent last before it, SPSs first, so the decoder holds the parameter sets a decode from the first picture would hold there. After them goes an SEI holding the last x264 version string (user data unregistered, payload type 5) sent before the start: ffmpeg keeps that version across IDRs and, for a build before 151, decodes lossless 8x8 intra blocks of High 4:4:4 Predictive streams the way those builds encoded them. Each access unit keeps the timestamps the whole-stream wrapping gives it, so decoded pictures are matched to display indices exactly as before.

The decode runs from the first picture instead, as above, when any of these holds (checked in this order):

- the first picture of the stream is not an IDR (the stream starts before a recovery point);
- an unmodelled picture (section 2) lies before the end of the decoded range;
- before the start IDR, an SPS or PPS id is sent with two different contents, or a PPS comes before any SPS with its seq_parameter_set_id (ffmpeg's stored parameter sets would then depend on everything before the start);
- an SEI before the end of the decoded range carries film grain characteristics (payload type 19; ffmpeg adds grain to the output picture) or cannot be parsed;
- the shortened decode logs any error line, outputs no picture for a needed display index, or gives two pictures or a negative index for one display index.

`--decode-from-start` always decodes from the first picture. A port can do the same with a decoder that is reset at the start IDR, provided its parameter-set store and any state it keeps across IDRs are set as a decode from the first picture would leave them.

When pictures are missing: if any has a display index at or after N, the cut is refused. Otherwise the missing pictures are hidden references from before the recovery point. They are taken from a second decode with `+showall`, which outputs them, and every picture both decodes output must be identical. When the decoder logged errors, a warning gives their count: the rebuilt pictures then hold ffmpeg's concealment of the damage.

### 3.4 Reference-buffer simulation and the pictures to rebuild

The decoded picture buffer is simulated for frames, short-term references only, up to L. For each picture the buffer content before it is decoded is recorded. After a reference picture is decoded: an IDR empties the buffer; with adaptive_ref_pic_marking_mode_flag = 1, each MMCO 1 removes the picture whose PicNum equals CurrPicNum - (difference_of_pic_nums_minus1 + 1), where PicNum is FrameNumWrap (frame_num, minus MaxFrameNum when larger than the current frame_num); otherwise, when the buffer already holds Max(max_num_ref_frames, 1) frames, the sliding window removes the one with the smallest FrameNumWrap. The picture is then added.

For every B picture the simulation also records, per slice, RefPicList1[0], the picture whose motion direct prediction reads (8.2.4.2.4, 8.2.4.3, 8.4.1.2.1). The initial lists for a frame are: list 0, the references with lower POC in descending POC order, then those with higher POC in ascending order; list 1, higher POC ascending, then lower POC descending; when list 1 has more than one entry and equals list 0, its first two entries are swapped. When ref_pic_list_modification_flag_l1 = 1 and the first modification has idc 0 or 1, the short-term picture it names becomes entry 0. This is recorded for every B picture, whether or not it uses direct prediction.

The pictures to rebuild then follow:

1. d_N is the decode position of frame N. E is the first picture after d_N in decode order that is not a B picture. Copying starts at E.
2. The target buffer T is the simulated buffer just before E: what the copied pictures expect.
3. The set S to rebuild is T together with every picture decoded before E whose display index is at least N (frame N and the B pictures shown from N on but decoded before E). The earliest member of S, *first*, must be a reference picture.
4. For each picture from first to E - 1 in decode order: a member of S becomes a raw picture; a reference picture that is not in S becomes a *placeholder* that keeps its frame_num slot, so that frame_num stays contiguous and the source's own MMCO commands, which name pictures by frame_num difference, still name the right pictures; a non-reference picture not in S is left out.
5. From E up to the next IDR or MMCO 5 picture (and before L): a non-reference picture shown before N is dropped. A B picture whose recorded RefPicList1[0] in any slice is a rebuilt picture is rebuilt too, because a raw picture carries no motion vectors and direct prediction (8.4.1.2) reads them from that picture. This runs in decode order, and each picture rebuilt here counts as rebuilt for the B pictures after it. Every other picture is copied; reference pictures shown before N are copied and hidden.

`--only-cut` is a negative control: S is frame N alone, with no placeholders, and the output drifts from the source wherever later frames reference older pictures.

### 3.5 Numbering

A tiny IDR (the *extra IDR*) is placed first by default; `--no-small-idr` omits it unless it is needed. Let min_rel be the lowest value of POC(i) - POC(first) over every emitted picture from first up to the next IDR or MMCO 5 picture. With POC type 0 the extra IDR is needed when min_rel < 0, because an IDR must have POC 0 (8.2.1) and come first in output order. The default extra IDR is left out, rather than the cut refused, when it is not needed and 2 - min_rel is at least MaxPicOrderCntLsb / 2. The default exists so that access unit 0 meets its size limit (A.3.1 c, A.3.3 i).

With the extra IDR, K = 2 - min_rel and fn_off = 1; without it, K = 0 and fn_off = 0. The extra IDR has frame_num 0 and pic_order_cnt_lsb 0. Every rebuilt, placeholder and patched copied picture i gets

- frame_num' = (frame_num(i) - frame_num(first) + fn_off) mod MaxFrameNum
- pic_order_cnt_lsb' = (pic_order_cnt_lsb(i) - pic_order_cnt_lsb(first) + K) mod MaxPicOrderCntLsb (POC type 0 only)

so every POC difference and frame_num difference of the source is kept, and with the extra IDR the earliest emitted picture before the next IDR has POC 2.

Reference marking in the rebuilt run uses adaptive marking for every reference picture, never the sliding window. Each reference picture of the run carries one MMCO 1 for the previous reference picture of the run (or for the extra IDR) when that one is not in T, then MMCO 0, with difference_of_pic_nums_minus1 = ((frame_num'(current) - frame_num'(previous)) mod MaxFrameNum) - 1. The first picture carries no marking commands when it is itself the IDR. At E the buffer holds exactly T.

### 3.6 Writing a rebuilt picture

| Picture | nal_unit_type | slice_type | nal_ref_idc | Macroblocks |
|---|---|---|---|---|
| Extra IDR | 5 | 7 (I) | 3 | I_16x16, DC prediction, no residual |
| First member of S, when there is no extra IDR | 5 | 7 (I) | the source picture's | I_PCM |
| Every other rebuilt picture, before or after E | 1 | 5 (P) | the source picture's | I_PCM |
| Placeholder | 1 | 5 (P) | the source picture's | P_Skip |

A rebuilt non-IDR picture is written as P slices made only of I_PCM macroblocks. It decodes identically and uses no reference, and demuxer keyframe heuristics then never take it for a random access point: ffmpeg's H.264 parser flags I pictures as keyframes when max_num_ref_frames <= 1.

All rebuilt slices use the PPS id of the cut frame's first slice, in the version in force just before E's first slice. A picture rebuilt after E uses the version of that id in force at that picture, since the source may re-send the id with new content and the copied prefixes carry it into the output. Only these PPS fields affect the writer: entropy_coding_mode_flag, bottom_field_pic_order_in_frame_present_flag, weighted_pred_flag, pic_init_qp_minus26, deblocking_filter_control_present_flag and redundant_pic_cnt_present_flag.

Slice header, in syntax order:

| Field | Value |
|---|---|
| first_mb_in_slice | first macroblock of this slice's run |
| slice_type | 7 or 5, as above |
| pic_parameter_set_id | as above |
| frame_num | frame_num' (extra IDR: 0) |
| idr_pic_id (IDR) | 0 |
| pic_order_cnt_lsb (POC type 0) | pic_order_cnt_lsb' (extra IDR: 0) |
| delta_pic_order_cnt_bottom (if the PPS flag is set) | 0 |
| redundant_pic_cnt (if present) | 0 |
| num_ref_idx_active_override_flag, num_ref_idx_l0_active_minus1 (P) | 1, 0 |
| ref_pic_list_modification_flag_l0 (P) | 0 |
| pred_weight_table (P, weighted_pred_flag = 1) | both denominators 0, luma_weight_l0_flag 0, chroma_weight_l0_flag 0 |
| dec_ref_pic_marking (nal_ref_idc > 0) | IDR: no_output_of_prior_pics_flag 0, long_term_reference_flag 0. Otherwise: adaptive marking as in section 3.5; a B picture rebuilt after E carries the source picture's own MMCO 1 list, or the sliding window if it used that |
| cabac_init_idc (CABAC, P) | 0 |
| slice_qp_delta | 0 |
| disable_deblocking_filter_idc (if the PPS has deblocking control) | 1 |

When the PPS has no deblocking control the filter runs; the code relies on qP being 0 for I_PCM macroblocks, which makes alpha 0, so no sample changes.

A raw picture is one slice by default. `--pcm-slices=K` writes K contiguous runs, run k starting at macroblock floor(PicSizeInMbs x k / K). With `--pcm-slices=auto`, a profile other than 66, 77, 88 and 100 below level 6.0 with more than 1,620 macroblocks gets ceil(PicSizeInMbs / (MaxFS / 4)) slices (A.3.3 k).

**I_PCM macroblock.** The samples, from the uncropped decoded picture, are 256 luma bytes (16 rows of 16), then 64 Cb bytes (8 rows of 8), then 64 Cr bytes (7.3.5).

- CAVLC, I slice: per macroblock, mb_type ue(v) = 25 (I_PCM), pcm_alignment_zero_bits, the 384 bytes. CAVLC, P slice: mb_skip_run ue(v) = 0, mb_type ue(v) = 30 (I_PCM in a P slice), alignment, samples. Because each macroblock ends byte-aligned, every macroblock after the first starts with the fixed bytes `0D 00` (I) or `87 C0` (P). The slice ends with `80` (rbsp_stop_one_bit and alignment).
- CABAC: after the header, cabac_alignment_one_bits. The contexts are initialised for SliceQPY = 26 + pic_init_qp_minus26 (9.3.1.1), with the I slice values of Table 9-12 or the cabac_init_idc 0 values. Per macroblock in an I slice: mb_type bin 0 = 1 with ctxIdx 3 + ctxIdxInc, where ctxIdxInc counts the left and upper neighbours that exist in the same slice (6.4.4); then the terminate bin with value 1, which selects I_PCM and flushes the arithmetic encoder. In a P slice: mb_skip_flag = 0 with ctxIdx 11 + ctxIdxInc (same count), the mb_type prefix bin = 1 with ctxIdx 14 (intra), the suffix bin 0 = 1 with ctxIdx 17, then the terminate bin = 1. Then come pcm_alignment_zero_bits to a byte boundary and the 384 sample bytes; the arithmetic encoder is then re-initialised (low 0, range 510, no outstanding bits; 9.3.1.2), with context states kept, and end_of_slice_flag is coded with the terminate procedure (1 after the last macroblock of the slice). The final flush writes the rbsp_stop_one_bit, followed by zero bits to alignment.

The CABAC tables are only for this writer and the two small writers below: rangeTabLPS and transIdxLPS / transIdxMPS (Tables 9-44 and 9-45) drive the arithmetic encoder of 9.3.4, and the (m, n) values (Tables 9-12 to 9-33) initialise the contexts used. The repository's copy is read out of the Recommendation's text by a script; no value was typed by hand.

Emulation prevention is applied to the whole NAL unit, samples included.

**Placeholder.** A P slice in which every macroblock is P_Skip. CAVLC: mb_skip_run = PicSizeInMbs, then the stop bit. CABAC: mb_skip_flag = 1 (ctxIdx 11, since every neighbour is skipped) and end_of_slice_flag for each macroblock, with ctxIdx 11 to 13 initialised for cabac_init_idc 0. Its content is never used: it is hidden, and the next reference picture unmarks it, since a placeholder is never in T.

**Extra IDR.** Every macroblock is mb_type 3 (I_16x16, DC prediction, coded_block_pattern 0) with intra_chroma_pred_mode 0, mb_qp_delta 0 and no Intra16x16DC coefficients. CAVLC writes the bits `00100111` per macroblock: mb_type ue(v) 3, intra_chroma_pred_mode ue(v) 0, mb_qp_delta se(v) 0, and the coeff_token for zero coefficients at nC = 0. CABAC writes the corresponding bins. Its content does not matter: it is hidden and unmarked by the next reference picture.

The writers' output sizes, computed by running them on a flat picture (not part of the validated record): the extra IDR is one byte per macroblock with CAVLC (3,606 bytes at 1280x720, 8,166 at 1920x1080) and 195 bytes (720p) or 403 bytes (1080p) with CABAC; a placeholder is 6 to 14 bytes with CAVLC, and with CABAC 33 to 37 bytes at 1280x720, 65 to 69 at 1920x1080 and 234 to 238 at 3840x2160 (one decision per macroblock, so it grows with the picture size; the range comes from the header fields); a raw picture is 384 bytes per macroblock plus about 2, plus any emulation prevention bytes the samples need.

### 3.7 Copied pictures

| Field | Where | New value |
|---|---|---|
| frame_num | every slice of every copied picture from E up to the next IDR, and up to and including a reference picture with MMCO 5 | frame_num' |
| pic_order_cnt_lsb | the same slices, POC type 0 | pic_order_cnt_lsb' |
| cpb_removal_delay of picture timing SEI | copied access units up to and including the source's next buffering period, when the source signals HRD | section 3.10 |
| SPS | every SPS in the output | section 3.8 |
| idr_pic_id, MMCO and list modification syntax, all slice data | everywhere | unchanged |

From the next IDR, or after an MMCO 5 picture, every slice is copied unchanged. A patch overwrites the field at its bit position with the same number of bits, and emulation prevention is then applied again to the whole NAL unit; the round-trip check of section 2 guarantees that the bytes outside the patched field come out as in the source.

### 3.8 Parameter sets

Access unit 0 carries every SPS and PPS id in its latest version sent before E, SPSs first. Copied access units keep the parameter sets in their prefixes; parameter sets from the prefix of a dropped picture are written in front of the next copied access unit. The tool writes no PPS of its own.

The SPS is rewritten so that its VUI declares the output's reorder depth: the largest number, over the emitted pictures in decode order, of earlier pictures that come after it in output order. The SPS is left as it is when max_num_reorder_frames is present and at least that depth and no level or profile is requested. Otherwise:

- max_num_reorder_frames present but smaller: it and max_dec_frame_buffering are replaced with the depth and Max(max_dec_frame_buffering, depth).
- bitstream_restriction_flag = 0: set to 1 and followed by motion_vectors_over_pic_boundaries_flag 1, max_bytes_per_pic_denom 0, max_bits_per_mb_denom 0, log2_max_mv_length_horizontal and _vertical 15, max_num_reorder_frames = depth, max_dec_frame_buffering = Max(Min(MaxDpbMbs / PicSizeInMbs, 16), depth, max_num_ref_frames), with MaxDpbMbs from Table A-1 for the level written and integer division.
- No VUI: vui_parameters_present_flag set to 1 and a VUI whose presence flags are all 0 except bitstream_restriction_flag, followed by the same fields.

`--level=L` also overwrites level_idc, and `--profile=110` overwrites profile_idc (High and High 10 only, whose SPS syntax is identical). `--keep-sps` disables every SPS change.

### 3.9 Other NAL units and SEI

A rebuilt access unit holds, in order: an access unit delimiter if the source has any (primary_pic_type 0 for an IDR access unit, 1 otherwise), the parameter sets (access unit 0 only), timing SEI (section 3.10), and the slices. No other NAL unit of a picture before E is carried: its SEI messages, recovery point included, are dropped. A copied access unit keeps its prefix (delimiter, SEI including any recovery point, parameter sets) and its suffix (end of sequence, end of stream, filler data), unchanged apart from the picture timing patch. The tail is written last.

### 3.10 Timing SEI

Timing SEI is written only when the SPS signals NAL or VCL HRD parameters or pic_struct_present_flag. A picture timing message goes into every rebuilt access unit only when every source picture carries one; a buffering period message goes into access unit 0 only when HRD is signalled and the source has one (D.2.2, D.2.3). It is the source's last buffering period before E, unchanged, because D.2.2 requires initial_cpb_removal_delay plus its offset to stay constant over the coded video sequence and the later buffering periods are copied unchanged.

With pic_struct alone, each rebuilt access unit gets its source picture's payload. With HRD, the source's nominal removal times R and output times O = R + dpb_output_delay are rebuilt in clock ticks from its own SEI (C.1.2, D.2.3; cpb_removal_delay is treated as a modulo counter). Copied access units keep R and O. The rebuilt ones get removal times laid out backwards from the first copied access unit: each interval is the source's most frequent removal interval, widened unless `--no-space` to Max(PicSizeInMbs / MaxMBPS, fR) (A.3.1 a, A.3.2 a) and, for profiles 66, 77, 88 and 100, to NumBytes x MinCR / (384 x MaxMBPS) of the following access unit (A.3.1 d, A.3.3 j), where fR is 1/172 s below level 6.0 and 1/300 s from 6.0, and level 1b uses MaxMBPS 1485. A rebuilt shown picture keeps its source output time and is never removed after it. Hidden ones are output as soon as they are removed, in POC order. In the written payload only cpb_removal_delay (counted from access unit 0) and dpb_output_delay are overwritten. In the copied access units up to and including the next buffering period, cpb_removal_delay is re-counted from access unit 0.

The cut as written is then checked in a hand-built model of C.1 and C.3 for SchedSelIdx 0 of each HRD set: NAL HRD counts every byte (Type II), VCL HRD counts VCL and filler data units (Type I); removal times from initial_cpb_removal_delay / 90000 plus the removal ticks (C-8, C-9); arrival times for CBR and VBR (C-3 to C-6); underflow when an access unit is removed before it has fully arrived, overflow when the buffer holds more than CpbSize. On underflow, a binary search finds the smallest extra lead before access unit 0 that removes it, for up to six rounds. If a lead only trades underflow for overflow, no lead is added. A remaining underflow, overflow or a delay out of its field's range is reported and gives exit code 4, unless `--allow-hrd-violation`.

### 3.11 N = 0

When N = 0, the first picture in decode order is an IDR, it is also first in output order, and none of `--only-cut`, `--level` and `--profile` is given, every NAL unit is copied unchanged. The only change is the SPS rewrite of section 3.8.

### 3.12 Smart cut (a second mode beside the method, not a change to it)

Version 10 adds a mode that is not frame-exact in its first pictures; `--speed=V` chooses it (section 6 of `docs/design/smart-cut-and-choice.md`; V = 0, the default, is the method above, unchanged). Let N be the cut and k' the first sync sample after N in decode order, which must be an IDR.

- **Copy from an IDR (new piece).** When k' is an IDR sync sample that is shown before every sample after it and after every sample before it, every NAL unit from k' on is copied unchanged: nothing is rebuilt, no extra IDR is written (3.5 does not apply), and no frame_num or POC is patched (3.7 does not apply; the numbering already starts at the IDR). The SPS is still rewritten as 3.8 says (reorder depth). This generalises 3.11 from N = 0 to any such IDR. It runs only under the smart mode (`pcmcut.py --copy-from-idr`, set by `tool/smartcut.py`); the method itself still puts an IDR at N into S (3.4).
- **What the copy piece needs, and what it does not.** It has its own window, read from the MP4 index: the samples from k' to the end (or to the sample before the first IDR after the end point). Access unit 0 carries, before its first slice, every SPS and PPS in effect at k': the avcC's sets, replaced by the in-band sets of sample 0, of every sync sample before k' and of sample k'-1, then by the sets sample k' carries itself (a set the sample carries is never replaced by the avcC's set of the same id, whatever its length). The exact method's rules about whether a bounded window stands for the whole stream (in-band sets or timing SEI in sample 0, the window's first SPS against the stream's first, profile_idc 66 and arbitrary slice order before the window) guard the exact method's fallback to its whole-file path; they are not conditions of a byte copy from an IDR and the copy piece does not apply them. It has no whole-file path: when its own conditions fail it refuses, and the cut uses the exact method. A source that signals HRD never reaches it (the smart mode refuses HRD before any piece is written, design section 5).
- **Head.** Display N .. k'-1 are decoded from the IDR at or before N and re-encoded with libx264 (PyAV) as one coded video sequence: the first picture an IDR, no other IDR, no B pictures, exactly k' - N pictures, so the output frame count is exact. The head window is samples k .. k'-1 with the sets in effect at k in access unit 0, as for the copy piece; it needs only an IDR at k that is first in output order from k on. The encoder is set from libavcodec's parsed values for that window, in the way the smartcut project sets its encoder (see `tool/NOTICE`): the decoded pictures are passed on in their own pixel format with no conversion (a full-range source stays full range), the sample aspect ratio, colour range and colour description are copied, and the profile is mapped from the decoder's profile name (profile_idc 66, 77, 100 only; the source's level_idc). The pictures are decoded without cropping and encoded at the source's coded size, with the source SPS's frame cropping written as the head's own (x264 `crop-rect`), so the head's SPS has the source's coded size and the source's display rectangle on all four sides. The SPS/PPS id is the smallest id 0..31 that no source parameter set uses. When the head IDR directly precedes another IDR (a one-picture head, or a join range that ends on an IDR), its idr_pic_id differs from that IDR's.
- **Method 'copy'.** When N is itself an IDR sync sample, the output is the copy piece from N alone.
- **Output.** The head's access units, then the copy piece, in one Annex B stream. The MP4's avcC lists the head's sets and the source's (both are also in-band). From k' on, every frame is bit-identical to the source decode. Head frames are lossy.
- **Not the method.** A smart-cut output is not frame-exact before k' and is not an idrcut input (its SPS id changes mid-stream, which section 2 refuses).

## 4. Timing and the container

The MP4 file is written with libavformat's MP4 muxer. Video samples are the access units as length-prefixed NAL units, parameter sets kept in-band as well. The sample description is the source's avcC unless the cut's leading SPS or PPS are not in it; a new avcC is then built from them.

Presentation times come from the source. With the source track's presentation times sorted, the access unit holding display index d gets the source's d-th time minus the N-th, in the source's time base, and that sample's duration. The extra IDR goes one frame duration before the earliest. Pictures shown before N therefore have negative times; libavformat's muxer turns them into an edit list that starts presentation at frame N, so those samples are decoded but not shown. The edit list removes nothing from the file.

Decode times start as the sorted presentation times, shifted so no decode time is after its presentation time. Unless `--no-space`, two passes follow, with need(n) = ceil(Max(PicSizeInMbs / MaxMBPS, fR, plus for profiles 66, 77, 88 and 100 the sample's bytes x MinCR / (384 x MaxMBPS)) / tick):

1. From the end, between two copied access units, an interval shorter than need(n) is widened by moving the earlier ones earlier, but never beyond the source's own decode interval for the same two pictures. A source that itself breaks the rule keeps its interval.
2. The rebuilt access units are moved earlier so that the interval before each of them and before the first copied one is at least need(n).

These meet A.3.1 a / A.3.2 a and A.3.1 d / A.3.3 j, with MP4 decode time as removal time; access unit 0 has no interval before it (A.3.1 c), which the extra IDR covers. Presentation times are unchanged; the result is a decode lead before the first shown frame. The level is the one written in the SPS (level 1b recognised by constraint_set3_flag).

Sync samples are access unit 0 and every sample containing an IDR slice. Rebuilt pictures, recovery-point pictures and open-GOP I pictures are not sync samples. The container's pixel aspect ratio (`pasp`, or derived) is written when it differs from the bitstream's.

## 5. Audio and other streams

Every audio stream is stream-copied, from one demux pass. For AAC, AC-3, E-AC-3, MP2 and MP3, when at least 90% of packet durations equal the decoded samples per packet, a packet's position is where it plays: the first packet's time plus the packets before it. A packet stamped elsewhere (for example AAC written with `-use_editlist 0`) gives a warning with the difference computed from the stamps, and the cut follows the played position. Other codecs, or irregular durations, follow the stamps, with a warning if they are not contiguous.

The cut time t_N is frame N's source presentation time, in each track's time base. Copying starts before the packet holding t_N: one packet for AAC, MP3, MP2, AC-3 and E-AC-3, none for ALAC and FLAC (version 9.6), one for other codecs, and for Opus also at least 80 ms (per the RFC 7845 recommendation the code cites). `--audio-preroll=K` raises the count to at least K packets. Times are relative to t_N, so the pre-roll has negative times, which become the track's own edit list: presentation starts at t_N. A track whose audio ends before t_N, or has no packets, is omitted with a warning. When the packet holding t_N would be the track's last, which ffmpeg's MP4 demuxer would drop, a copy of the last packet is appended after the end of the audio and the edit is cut back to the real end, so the copy is never presented.

**AAC without an edit list.** For an AAC track with no edit list in the source and uniform packet durations, AVFoundation drops 2,112 priming samples and ffmpeg drops none, so the two play the source 2,112 samples apart. By default the cut carries an explicit edit list, exact in ffmpeg, and a warning says AVFoundation will play it 2,112 samples later than it plays the source. `--match-implicit-priming` writes the first such track the way the source has it: no edit list, starting on a packet boundary D before t_N. Its edit list is removed, every other track except the video gets an empty edit of D in front of its edit list, the movie time scale becomes the audio track's time scale, the video time base becomes one in which both the source's ticks and D are whole numbers, frame N is shown from time 0 for D longer, and every later picture is D later. Each decoder then plays the audio against frame N+1 onward as it plays the source; the trade-off is that frame N appears D before its own audio. At the default pre-roll D is under two AAC packets.

**Subtitles.** mov_text cues on screen at or after t_N are copied with unchanged bytes and times relative to t_N; a cue that spans t_N starts at 0 with the rest of its duration.

**Not carried.** Timecode and other data tracks, other subtitle formats, further video streams (cover art included), audio under `--no-audio` and chapters. Each is named in a `WARNING:` line and in the JSON summary; `--refuse-dropped-streams` turns this into a refusal (streams left out by `--no-audio` excepted). File-level metadata is not copied and not reported.

**Language tags.** The video track and each carried audio and subtitle track get the language tag of their source stream, which the MP4 muxer writes into the track's `mdhd` box; `und` and no tag leave the track as it was. MP4 packs a language as three characters of 5 bits each (ISO 639-2), so a tag of another form (for example `en-US` from Matroska) is named in a `WARNING:` line and in `dropped_streams`, and the track is written as `und`; the written file is read back, and a tag that did not arrive is named too.

## 6. End points and several segments

Up to version 9.5 the tool had no option to stop at a frame and none to keep or join several ranges. Since version 9.6 `--end` stops at a frame, since 9.7 `--ranges` joins several ranges, and since version 11 the skip list (`muxjoin.py --keep`) keeps several ranges of the source ([CHECKS.md, Version 9.6](CHECKS.md#v9-6), [joins](CHECKS.md#joins), [skip list](CHECKS.md#skip-list)). Without them, `pcmcut.py` takes one display index N and copies every picture from E to the end of the stream, and `mux.py` carries every audio and subtitle track from t_N to its end. This document does not specify end points or several segments.

## 7. Limits of the method

**MP4 and MOV only.** The only hiding mechanism used is the container's edit list; the stream itself shows every rebuilt picture. Remuxed to Matroska, the worked example shows 45 frames instead of 43 (validated), and the raw `.h264` output also contains the hidden pictures. Neither the code nor its documentation cites an H.264 clause for this; the documentation contrasts it with HEVC's pic_output_flag. A source with one reference frame and no B frames needs no hidden picture apart from the extra IDR, which `--no-small-idr` leaves out when it is not needed.

**Size.** Each raw picture is about 384 bytes per macroblock (validated):

| Resolution | Bytes per raw picture | Raw pictures per cut | Added per cut, x264-default 10 s clips |
|---|---|---|---|
| 854x480 | 625,331 | 3 to 5 | 1.88 to 3.13 MB |
| 1280x720 | 1,389,611 | 3 to 4 | 4.17 to 5.56 MB |
| 1920x1080 | 3,149,771 | 3 to 5 | 9.45 to 15.75 MB (median 12.6) |
| 3840x2160 | 12,506,411 | 4 to 5 | 50.0 to 62.5 MB |

A source with 16 reference frames needed up to 16 raw pictures, up to 22.2 MB at 720p (validated). The decode lead before the first shown frame, over 577 sampled cuts: 0 in 186, median 16.1 ms, 90th percentile 168.6 ms, maximum 0.504 s (validated).

**HRD.** An access unit larger than the coded picture buffer can never conform: on one measured stream a 2,841,144-bit raw picture met a 1,500,000-bit buffer. The cut is written and the tool exits 4. Other non-conforming cases are a lead that trades underflow for overflow and a delay out of its field's range. When not every source picture carries picture timing SEI, the rebuilt access units get none (a buffering period is still written when HRD is signalled); when the needed pictures lie before the source's first buffering period, no timing SEI is written at all. The HRD model is hand-built; no reference verifier was used, and the documentation states that equation C-16 is not checked. A raw stream without HRD has no removal times, so its access units cannot be said to meet the size limit.

**Level.** `--level=auto` picks the smallest level, from the source's up, whose MaxFS and MinCR limits (for profiles 66, 77, 88 and 100) or per-slice limit (for the others) the rebuilt pictures meet at one frame interval. Copied slices are not re-checked against the limits that start above level 3.0 (MaxMvsPer2Mb, A.3.1 m; MinLumaBiPredSize, A.3.3 e).

**Lossless streams that claim an old x264 build.** The x264 version string that makes ffmpeg emulate x264 builds before 151 (section 3.3) is in the first access unit, which the cut does not carry. ffmpeg therefore decodes the copied pictures of a lossless High 4:4:4 Predictive stream that claims such a build by the standard, and they differ from its decode of the source (author-run; versions 6 and 7 alike).

**Decoders.** The decoders checked are listed in section 8. Untested: hardware decoders other than VideoToolbox (Android MediaCodec, TVs, set-top boxes), Windows Media Foundation, Firefox, Safari, AVPlayer itself, an independent HRD verifier, HRD on sources without VUI timing, subtitles outside ffmpeg, HE-AAC and MP3. Relabelling a High stream as High 10 (`--profile=110`) gives visibly different frames in Chromium on some sources (validated).

## 8. Evidence

Version 6 was checked by a separate agent with its own harness, sharing no code with the tool's tests, on a frozen copy whose checksums matched version 6's `tool/SHA256SUMS`. As stated in that agent's record (validated):

- Cuts attempted: 2,888 across every full-check set, a cut with the same flags, source and N counted once. Produced: 2,541. Refused: 347.
- Produced cuts with a wrong frame: 0. Thirteen cuts the aggregator flagged come from two sources whose timing or alignment the harness gets wrong; each is exact against a correctly timed reference.
- Seventeen produced cuts, all of one stream whose buffer cannot hold a raw picture, exit 4 with the HRD warning by design.
- Decoders compared: every produced cut frame by frame in ffmpeg's software decoder (raw `.h264` and MP4), ffmpeg with VideoToolbox, AVFoundation's AVAssetReader and its image generator (at two times), plus an ffmpeg seek; 221 cuts also in Chromium `<video>`.
- Regressions against version 5: 0. Every cut that passed in version 5 passes.
- Kept slices byte-identical apart from the two patched fields: 581 of 581, 900 of 900 and 546 of 546 (validated on version 5; version 6's raw output is identical to version 5's except the N=0 copies).
- Defects found: four, none giving a wrong frame or wrong audio sync. The language tags of audio and subtitle tracks are lost without a warning (open in version 6; addressed in version 7, author-run). The non-contiguous-timestamp warning gives a computed figure, not a Chromium measurement (open). Two documentation figures did not hold and were corrected: the bound on D under `--audio-preroll=2` (D reached 69.2 ms) and the 1080p size per cut.

Version 7 (author-run; the run's check 261124-010505-idrcut then checked version 7, checked on the Linux test machine (ffmpeg-sw, chromium-headless), with its numbers in [CHECKS.md](CHECKS.md#author-run-version-7)): on 1,474 cuts of 131 of the validator's sources, the output with the shortened decode is byte-identical to the output with `--decode-from-start` and to the frozen version 6 tool's (raw stream, access-unit list, MP4 file, exit code and messages); 784 of the 1,310 produced cuts started the decode at a later IDR and 21 fell back to the whole-file decode. Language tags arrived in all 22 cuts of tagged sources checked, which otherwise are byte-identical to the cut without them, and the 310 cuts of untagged sources are byte-identical.

Version 4 was also checked on long-term reference, memory-management and frame-gap streams at every frame: 2,297 attempts, 262 produced, 0 wrong frames (validated; not re-run since). Author-run: the CABAC tables checked value by value against x264's (355 of 355 cuts byte-identical), and the timing figures the author measured.

## 9. Two objections

**(a) Re-encoding the head and joining it to the copied rest requires matching every encoder option, so that the new data is compatible with the old.** No encoder is involved. The rebuilt pictures are raw I_PCM samples under the stream's own SPS and PPS, written by a fixed writer whose only inputs from the parameter sets are the picture size, the frame_num and POC field widths and the POC type from the SPS, and six PPS fields (section 3.6); the placeholders and the tiny IDR are fixed patterns too. The copied slices keep every coded bit apart from two header fields. The tool writes no PPS. Its only parameter set change is to the SPS: a VUI bitstream_restriction that declares the reorder depth (added, or two fields replaced, only when the source does not already declare enough), plus level_idc or profile_idc when the user asks for them.

**(b) This is a use of edit lists.** The edit list's only job is to hide the rebuilt pictures shown before frame N, which must be decoded to fill the reference buffer, and to start each audio track at the cut time. It does not make the stream itself start at N: the H.264 output is a complete stream that decodes from its first access unit, and frames N onward come out exactly as in the source, which was checked in the decoders listed in section 8. Outside MP4 and MOV there is no edit list, so the hidden pictures are shown: the worked example remuxed to Matroska shows 45 frames instead of 43.
