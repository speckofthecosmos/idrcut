#!/usr/bin/env python3
"""idrcut AV1 mode: start an AV1 stream at DISPLAY frame N exactly (docs/design/av1-exact-start.md).

  av1tiers.py IN.mp4|IN.webm|IN.mkv N OUT [--summary=FILE] [--helper=AOMDEC] [--aomenc=AOMENC] [--no-audio]
              [--refuse-dropped-streams] [--allow-apple-unplayable]
  av1tiers.py IN --plan [--allow-apple-unplayable]   the method for every display frame, nothing written

  copy   N is a shown key frame: the samples from N, untouched.
  tier1  the hidden-frame start at N (needs the helper): a shown lossless key frame of picture N, hidden lossless
         intra-only stand-ins of the 8 slot pictures, the source's frames with tile data re-coded by the helper.
  tier2  lossless shown key frames N..m-1, then tier 1 at m (needs the helper).
  inter  the hidden-inter start (av1inter.py; needs the helper build's aomdec AND aomenc, tool/av1helper/build.sh):
         tier 1 where a copied frame projects motion from a slot an inter frame wrote, those slots given hidden
         lossless inter stand-ins carrying the source frame's saved motion field. METHOD tier=inter, JSON method inter.
  At N = next key frame - 1 tiers 1, 2 and inter write no stand-ins: sample N is the lossless key frame, sample N+1
  (the source's key frame) is copied as a sync sample with the sequence header first.
  tier3  display frames N..K-1 as shown lossless key frames (K = the next shown key frame, or the end), then the
         source's samples from K untouched. Takes no decoder state.
Display frame d = temporal unit d = container sample d: every unit must show exactly one frame.
MP4/MOV output (version 13.6): AVFoundation (Apple's AV1 decode, Safari and QuickTime) cannot decode a sample holding
more than 8 frames, and tiers 1, 2 and inter put their hidden stand-ins and the shown frame in one sample (9 to 44
frames in the cuts measured; fewer where the slots share few pictures). The choice leaves out every method that would write such a sample (tier 3 serves the cut; a stand-in-free
cut at N = next key frame - 1 keeps its method); a stderr line 'NOTE: Apple limit: ...' says so, METHOD carries
apple-fallback=yes, the JSON apple_fallback / apple_fallback_from / max_frames_per_sample. --allow-apple-unplayable
takes the smaller hidden-frame cut anyway (output as version 13.5.1) with a stderr WARNING and apple-unplayable=yes.
WebM / Matroska output is not affected.
The helper is the patched aomdec (docs/CHECKS.md, tool/av1helper/build.sh), given by --helper=PATH or AV1CUT_HELPER; it is
used for tiers 1, 2 and inter only (8- and 10-bit 4:2:0 sources). Its build also gives libaom's encoder (aomenc: --aomenc=PATH,
AV1CUT_AOMENC, or beside the helper), used only for sources whose sequence header switches (128x128 superblocks at
small sizes, or filter-intra / intra-edge combinations) no SVT-AV1 lossless configuration gives; without it such a cut
is refused with 'helper-needed'. Without the helper this tool runs no compiled binary of its own: demux, decode (libdav1d), the lossless encodes
(SVT-AV1, lossless=1) and the mux are PyAV, and the lossless frames' header lengths are read by av1obu.py.
Audio (version 13.5): as the VP9 mode's (avaudio.py): every audio track copied by packet from before frame N, in sync
with frame N's time; other streams named in WARNING lines and dropped_streams; --no-audio, --refuse-dropped-streams.
One stderr line 'METHOD ...' per cut and a JSON summary on stdout. A refusal prints 'REFUSED: <reason>', writes
no file and exits 3. AV1CUT_NO_STATE=1 is the negative-control switch (leaves the state out of tier 1 / tier 2;
it is reported in the JSON as no_state / no_state_frames; for the inter method the stand-ins' pictures are grey and
their motion vectors zero). AV1CUT_FORCE_TIER=1|2|3|inter (test only) takes that tier
where the plan allows it at N though another has fewer lossless frames.
"""
import json, os, re, shutil, subprocess, sys, tempfile, time
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import av  # noqa: E402
import av1obu as O  # noqa: E402
import av1inter as I  # noqa: E402
from av1obu import Unsupported  # noqa: E402
from vp9cut import Refuse  # noqa: E402
# the container code of the VP9 mode, imported unchanged (so the VP9 outputs stay byte-identical)
from vp9tiers import mkv_video_timing, mkv_track, mp4_video_timing, mp4_last_delta  # noqa: E402
import avaudio  # noqa: E402  version 13.5: the audio tracks, by packet copy

R_RANGE = 'N outside the stream: N=%d, the stream has %s display frames'
R_LAYERS = 'spatial or temporal layers (%s): the lossless frames are made for one layer'
R_SIZE = 'the frame size changes inside the stream (%s): the lossless frames are made at one size'
R_SUPERRES = 'superres: the lossless frames are made at the coded size'
R_RENDER = 'render size differs from frame size: the lossless frames would show at another size'
R_UNIT = 'temporal unit %d shows %d frames: display frames cannot be named by temporal unit'
R_FORMAT = 'not 4:2:0 with 8 or 10 bits (%s): the lossless encoder (SVT-AV1) takes yuv420p and yuv420p10le only'
R_TILEGROUP = 'a frame split into a frame header OBU and tile group OBUs: one OBU_FRAME per frame is assumed'
LAST, LAST2, BWDREF, ALTREF2, ALTREF = 0, 1, 4, 5, 6  # index into ref_frame_idx


def rel_dist(a, b, bits):
    """get_relative_dist: a - b in order-hint arithmetic."""
    if not bits:
        return 0
    d = a - b
    m = 1 << (bits - 1)
    return (d & (m - 1)) - (d & m)


def read_log(path):
    """The helper's log: one row of key=value per line."""
    return [{k: int(v, 0) for k, v in re.findall(r'(\w+)=(\S+)', ln)} for ln in open(path)]


def clean(d):
    for f in os.listdir(d):
        if f.endswith('.bin') or f.endswith('.yuv'):
            os.remove(os.path.join(d, f))


SEQ_FIELDS = ('profile', 'sb128', 'filter_intra', 'intra_edge', 'max_w', 'max_h', 'bitdepth', 'mono', 'sub', 'sep_uv')


def open_in(path):
    inp = av.open(path)
    vs = [s for s in inp.streams if s.type == 'video']
    if not vs or vs[0].codec_context.codec.id != av.Codec('libdav1d', 'r').id:
        raise Refuse('the first video stream is not AV1')
    fam = 'matroska' if 'matroska' in inp.format.name else 'mp4' if 'mp4' in inp.format.name else None
    if fam is None:
        raise Refuse('the container is not WebM/Matroska or MP4 (%s)' % inp.format.name)
    return inp, vs[0], fam


class Stream:
    """The source read once by the tool's own parse: per temporal unit (container sample), its OBUs, the sequence
    header in force, how it shows its frame, and whether it is a shown key frame (a frame OBU)."""

    def __init__(self, path):
        self.path = path
        inp, st, fam = open_in(path)
        self.fam, self.tb = fam, st.time_base
        self.recs = []  # (bytes, pts, dts, duration)
        for p in inp.demux(st):
            if p.size:
                self.recs.append((bytes(p), p.pts, p.dts, p.duration))
        inp.close()
        ex = bytes(st.codec_context.extradata or b'')
        self.units, self.disp, self.seqs = [], [], []
        seq_raw = None
        if len(ex) > 4 and ex[0] & 0x80:  # av1C: 4 bytes, then configOBUs
            seq_raw = next((p for t, e, p in O.obus(ex[4:]) if t == O.OBU_SEQ), None)
        slot_type = [None] * 8
        self.first_seq = None
        self.frames = []  # per OBU_FRAME in decode order: (display unit, OBU index in the unit, parsed header)
        for d, rec in enumerate(self.recs):
            u = O.obus(rec[0])
            self.units.append(u)
            shown, by, key, kexist, has_seq = 0, None, False, False, False
            for i, (t, ext, p) in enumerate(u):
                if ext:
                    raise Refuse(R_LAYERS % 'an OBU extension header')
                if t == O.OBU_SEQ:
                    has_seq = True
                    if seq_raw != p:
                        seq_raw = p
                    if self.first_seq is None:
                        self.first_seq = p
                elif t == O.OBU_TILE_GROUP:
                    raise Refuse(R_TILEGROUP)
                elif t in (O.OBU_FRAME, O.OBU_FRAME_HEADER):
                    if seq_raw is None:
                        raise Refuse('no sequence header before the first frame header')
                    seq = self._seq(seq_raw)
                    if t == O.OBU_FRAME_HEADER:
                        if not p or not p[0] & 0x80:
                            raise Refuse(R_TILEGROUP)
                    h = O.parse_frame(p, seq, slot_type)
                    if t == O.OBU_FRAME:
                        self.frames.append((d, i, h))
                    if not h['existing']:
                        if h['size_override']:
                            raise Refuse(R_SIZE % 'frame_size_override_flag = 1 at display frame %d' % d)
                        if h['superres']:
                            raise Refuse(R_SUPERRES)
                        if h['render_diff']:
                            raise Refuse(R_RENDER)
                    if h['show']:
                        shown += 1
                        by = 'show_existing_frame' if h['existing'] else 'show_frame'
                        key = h['type'] == O.KEY and not h['existing']
                        kexist = h['type'] == O.KEY and h['existing']
                    for s in range(8):
                        if h['refresh'] >> s & 1:
                            slot_type[s] = h['type'] if not h['existing'] else O.KEY
            if shown != 1:
                raise Refuse(R_UNIT % (d, shown))
            self.disp.append({'by': by, 'key': key, 'key_existing': kexist, 'has_seq': has_seq})
            self.seqs.append(seq_raw)
        if not self.recs:
            raise Refuse('no video packets')
        self.nt = len(self.recs)
        # a later sequence header that differs from the one in force: allowed only where it starts a new coded video
        # sequence (a unit whose first frame is a shown key frame, spec 7.5); each cut then works under the header in
        # force at N and the copied units keep their own. A size or format change between them is refused whole.
        self.seq_changes = []
        for d in range(1, self.nt):
            if self.seqs[d] != self.seqs[d - 1]:
                if not self.disp[d]['key']:
                    raise Refuse('a sequence header that differs from the one in force at display frame %d, which is '
                                 'not a shown key frame (spec 7.5: a new coded video sequence starts at a key frame)' % d)
                a, b = self._seq(self.seqs[d - 1]), self._seq(self.seqs[d])
                if (a['max_w'], a['max_h'], a['bitdepth']) != (b['max_w'], b['max_h'], b['bitdepth']):
                    raise Refuse(R_SIZE % ('sequence header at display frame %d: %dx%d %d-bit to %dx%d %d-bit' % (
                        d, a['max_w'], a['max_h'], a['bitdepth'], b['max_w'], b['max_h'], b['bitdepth'])))
                self.seq_changes.append(d)
        self.rows = None  # the helper's log of the source, per OBU_FRAME (load_rows)
        self.rows_why = 'no helper'
        self.mvs, self.mvs_why, self.helper = None, '', None  # the saved-field dump (load_mvs)
        self._t1 = {}

    _cache = {}

    def _seq(self, raw):
        if raw not in self._cache:
            q = O.parse_seq(raw)
            if len(q['op_idc']) > 1 or any(q['op_idc']):
                raise Refuse(R_LAYERS % ('%d operating points, idc %s' % (len(q['op_idc']), q['op_idc'])))
            if q['mono'] or q['sub'] != (1, 1) or q['bitdepth'] not in (8, 10):
                raise Refuse(R_FORMAT % ('%d-bit, subsampling %s%s' % (q['bitdepth'], q['sub'], ', mono' if q['mono'] else '')))
            self._cache[raw] = q
        return self._cache[raw]

    def next_key(self, t):
        return next((k for k in range(t + 1, self.nt) if self.disp[k]['key']), self.nt)

    # ------------------------------------------------------------ the helper's view of the source (tiers 1 and 2)
    def section5(self, path):
        """The source as a Section 5 .obu for the helper: a temporal delimiter per unit, then the unit's OBUs (the
        sequence header in force put first where the first unit has none). OBU k of frame list = log row k."""
        with open(path, 'wb') as f:
            for d, u in enumerate(self.units):
                f.write(O.obu(O.OBU_TD, b''))
                if d == 0 and not self.disp[0]['has_seq']:
                    f.write(O.obu(O.OBU_SEQ, self.seqs[0]))
                for t, e, p in u:
                    if t != O.OBU_TD:
                        f.write(O.obu(t, p))

    def load_rows(self, helper, work):
        """One helper pass over the source (RP_OUT): per frame use_ref_frame_mvs, global motion, segmentation, film
        grain, tile count, header bits; checked against the tool's own parse of every frame."""
        if self.rows is not None or helper is None:
            return self.rows
        if any(self._seq(q)['bitdepth'] != 8 for q in set(self.seqs)) and b'sample_bytes=' not in open(helper, 'rb').read():
            # a helper built before version 13.4 dumps its slot pictures 8-bit only (no sample_bytes in slots.txt)
            self.rows_why = 'the helper writes its slot pictures 8-bit only (an older build of the patch; 10-bit gets tier 3)'
            return None
        os.makedirs(work, exist_ok=True)
        ob = os.path.join(work, 'src.obu')
        self.section5(ob)
        d = os.path.join(work, 'log')
        os.makedirs(d, exist_ok=True)
        r = subprocess.run([helper, '--rawvideo', '-o', os.devnull, ob], env=dict(os.environ, RP_OUT=d),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            rows = read_log(os.path.join(d, 'log.txt'))
        except OSError:
            rows = []
        clean(d)
        if r.returncode or len(rows) != len(self.frames):
            self.rows_why = 'the helper could not read the source (exit %d, %d log rows for %d frames)' % (
                r.returncode, len(rows), len(self.frames))
            return None
        for k, (x, (dd, i, y)) in enumerate(zip(rows, self.frames)):
            if (x['type'], x['show'], x['order_hint'], x['refresh'], x['prf']) != \
                    (y['type'], y['show'], y['order_hint'], y['refresh'], y['prf']):
                raise Refuse("the helper's log and the tool's parse disagree on frame %d (display unit %d)" % (k, dd))
        self.rows, self.obu_path, self.work, self.helper = rows, ob, work, helper
        return rows

    def next_unit_key(self, t):
        """Unit t+1 starts with a shown key frame (its first frame header), which refreshes all eight slots: a cut at
        t then needs no stand-ins and copies unit t+1 as a sync sample (with_seq)."""
        return t + 1 < self.nt and with_seq(self, t + 1)[1]

    def load_mvs(self):
        """The helper's saved-field dump of the source (RP_MVS, patch aom-v3.12.1-repack-mvs), once, for the
        hidden-inter method; None (with mvs_why) when the helper has no dump or it disagrees with the parse."""
        if self.mvs is not None or self.mvs_why:
            return self.mvs
        if self.rows is None:
            self.mvs_why = self.rows_why
            return None
        if ENC['aomenc'] is None or b'IDR_FIELD' not in open(ENC['aomenc'], 'rb').read():
            self.mvs_why = 'no aomenc of the helper build with the stand-in patches (IDR_FIELD; docs/CHECKS.md, helper build)'
            return None
        fr = I.dump(self.helper, self.obu_path, os.path.join(self.work, 'mvs'))
        if fr is None or len(fr) != len(self.frames):
            self.mvs_why = 'the helper wrote no saved-field dump (RP_MVS) for every frame (%s of %d)' % (
                'none' if fr is None else len(fr), len(self.frames))
            return None
        for k, (x, (dd, i, y)) in enumerate(zip(fr, self.frames)):
            if (x['type'], x['show'], x['order_hint'], x['refresh']) != (y['type'], y['show'], y['order_hint'], y['refresh']):
                raise Refuse("the helper's saved-field dump and the tool's parse disagree on frame %d (display unit %d)" % (k, dd))
        self.mvs = fr
        return fr

    def first_frame(self, t):
        """Decode index of the first OBU_FRAME at or after display unit t."""
        return next((k for k, f in enumerate(self.frames) if f[0] >= t), None)

    def tier1_reasons(self, t, rows=None):
        """Why tier 1 cannot start at display frame t ([] = it can), and the hidden stand-ins it needs.
        rows None: the header-only part of the rule (what the tool can tell without the helper)."""
        why = set()
        if self.disp[t]['key_existing']:
            why.add('a show_existing_frame header that shows a key frame (it loads that frame and refreshes every slot)')
        c = self.first_frame(t)
        if c is None or t == self.nt - 1:
            return sorted(why | {'no frame after the cut'}), 0
        if self.next_unit_key(t):
            return sorted(why), 0  # N = next key frame - 1: no stand-ins (tier1_units)
        K = self.next_key(t)
        if any(self.disp[u]['key_existing'] for u in range(t + 1, K)):
            why.add('a show_existing_frame header after the cut shows a key frame (the stand-in is intra-only)')
        if self.seqs[t] != self.seqs[min(self.nt - 1, max(t, self.frames[c][0]))]:
            why.add('the sequence header changes between the cut and its first frame')
        writer = {}
        for k in range(c):
            for s in range(8):
                if self.frames[k][2]['refresh'] >> s & 1:
                    writer[s] = k
        if len(writer) != 8:
            return sorted(why | {'empty slot'}), 0
        hidden = len(set(writer.values()))
        hidden += 1 if hidden == 1 else 0
        if rows is None:
            return sorted(why), hidden
        bits = self._seq(self.seqs[t])['oh_bits']
        hdr = [f[2] for f in self.frames]
        pre_inter = lambda s: writer[s] < c and hdr[writer[s]]['type'] not in (O.KEY, O.INTRA_ONLY)
        for j in range(c, len(hdr)):
            h, r = hdr[j], rows[j]
            if h['type'] == O.KEY and h['show']:
                break
            if r['seg']:
                why.add('segmentation')
            if r['grain']:
                why.add('film grain')
            if r['ntiles'] != 1:
                why.add('several tiles')
            if r['ref_mvs']:
                oh = lambda x: hdr[writer[h['ref_idx'][x]]]['order_hint']
                proj = [LAST, LAST2] + [x for x in (BWDREF, ALTREF2, ALTREF) if rel_dist(oh(x), h['order_hint'], bits) > 0]
                if any(pre_inter(h['ref_idx'][x]) for x in proj):
                    why.add('motion projected from a slot an inter frame wrote before the cut')
            if r['gm'] and h['prf'] != 7:
                s = h['ref_idx'][h['prf']]
                if writer[s] < c and rows[writer[s]]['gm']:
                    why.add('global motion coded against a slot written before the cut')
            for s in range(8):
                if h['refresh'] >> s & 1:
                    writer[s] = j
        return sorted(why), hidden


# ---------------------------------------------------------------- the tier choice (one place)
TIER_COST = {}  # filled per call: tier -> lossless frames written


def tier1_at(S, t, rows):
    """(reasons tier 1 cannot start at t, hidden stand-ins), cached per (t, with log or header-only)."""
    key = (t, rows is not None)
    if key not in S._t1:
        S._t1[key] = S.tier1_reasons(t, rows)
    return S._t1[key]


def inter_at(S, t, rows):
    """The hidden-inter method at t (av1inter): (None, hidden frames) where it applies, else (reason, 0). It applies
    where the only reason against tier 1 is motion projected from a slot an inter frame wrote before the cut (or at
    N = next key frame - 1, where it is tier 1's copy with no stand-ins); it needs the helper's log, its saved-field
    dump and the helper build's aomenc. Cached per t."""
    key = ('inter', t)
    if key not in S._t1:
        why, hid = tier1_at(S, t, rows)
        if rows is None:
            S._t1[key] = ('no helper', 0)
        elif S.next_unit_key(t) and not why:
            S._t1[key] = (None, 0)
        elif why != [I.R_PROJ]:
            S._t1[key] = ('tier 1 applies' if not why else 'tier 1 is barred by more than projected motion', 0)
        elif S.load_mvs() is None:
            S._t1[key] = (S.mvs_why, 0)
        else:
            at_cut, need = I.need_at(S.mvs, S.first_frame(t))
            try:
                S._t1[key] = (None, I.standin_plan(S.mvs, at_cut, need)[2]) if need else ('no stand-in needed', 0)
            except Refuse as x:
                S._t1[key] = (str(x), 0)
    return S._t1[key]


def options(S, t, rows):
    """Every method that can start at display frame t: (lossless frames, tie rank, method). Lossless frames count
    every frame the method encodes losslessly (tier 1 and the hidden-inter method: the key frame and every hidden
    frame, the inter stand-ins and placeholders included)."""
    K = S.next_key(t)
    opts = [(K - t, 0, {'tier': 3, 'to': K, 'lossless': K - t})]
    why, hid = tier1_at(S, t, rows)
    if not why:
        opts.append((1 + hid, 1, {'tier': 1, 'to': None, 'lossless': 1 + hid, 'hidden': hid}))
    iw, ih = inter_at(S, t, rows) if rows is not None else ('no helper', 0)
    if iw is None:
        opts.append((1 + ih, 2, {'tier': 'inter', 'to': None, 'lossless': 1 + ih, 'hidden': ih}))
    m = next((u for u in range(t + 1, K) if not tier1_at(S, u, rows)[0]), None)
    if m is not None:
        n = m - t + 1 + tier1_at(S, m, rows)[1]
        opts.append((n, 3, {'tier': 2, 'to': m, 'm': m, 'lossless': n, 'hidden': tier1_at(S, m, rows)[1]}))
    return opts, why


# Version 13.6: AVFoundation's AV1 decode (AVAssetReader on an Apple M5 Mac, 2026-12-04; the decode path of Safari and
# QuickTime, those players not tested) cannot decode an MP4 sample holding more than 8 frames: with 9 the shown frame
# comes out as the wrong picture, with more the reader stops ('Cannot Decode', -12137); 8 or fewer decode exactly.
# The hidden-frame methods (tier 1, tier 2's tier 1 part, inter) put their stand-ins, unit N's frames and unit N+1's
# in one sample (9 to 44 frames in the cuts measured, fewer where the slots share few pictures). For MP4/MOV output the choice leaves out every method that would write a
# sample of its own with more than APPLE_MAX frames (tier 3 always stays), unless --allow-apple-unplayable.
APPLE_MAX = 8
APPLE_FLAG = '--allow-apple-unplayable'


def unit_frames(obus):
    """Frames in one temporal unit as AVFoundation counts them: OBU_FRAME and OBU_FRAME_HEADER OBUs (show_existing_frame
    headers included). obus: a parsed unit (O.obus) or the unit's bytes."""
    if isinstance(obus, (bytes, bytearray)):
        obus = O.obus(bytes(obus))
    return sum(1 for t, e, p in obus if t in (O.OBU_FRAME, O.OBU_FRAME_HEADER))


def planned_max(S, t, o):
    """The most frames method o (an options() entry starting at t) puts in one sample the tool builds, from the plan
    alone (tier1_units' layout): tier 3 and copy 1; tiers 1, 2 and inter at their tier 1 point t1 (m for tier 2):
    sample t1+1 = the hidden stand-ins, unit t1's frame OBUs (its show_existing_frame header left out) and unit t1+1's
    frames; N = next key frame - 1 (no stand-ins): 1. The source's samples the methods copy are counted in cut(), not
    here (every method copies them alike)."""
    if o['tier'] in ('copy', 3):
        return 1
    t1 = o['m'] if o['tier'] == 2 else t
    if S.next_unit_key(t1):
        return 1
    return o['hidden'] + sum(1 for ty, e, p in S.units[t1] if ty == O.OBU_FRAME) + unit_frames(S.units[t1 + 1])


def choose(S, t, helper, allow_apple=False):
    """THE tier choice (one place): the method with the fewest lossless frames among those that can start at t
    (ties: 3, then 1, then the hidden-inter method, then 2). A further method is one more entry in options().
    The count stands for bytes: on the inter-spike's 75 pairs (crew_aom, buck_svt, kf_svt; route bytes from compute
    t8-261202-031644-idrcut, tier 3 bytes from the build snapshot's helper run) 'route frames < tier 3 frames' picks
    the smaller of the two on every pair (README, inter-build).
    MP4/MOV output (S.fam 'mp4'): methods that would write a sample with more than APPLE_MAX frames are left out
    (apple_fallback, apple_from: the method the choice would have taken) unless allow_apple (--allow-apple-unplayable;
    then apple_unplayable says when the chosen method breaks the limit). max_frames: planned_max of the chosen method.
    Tiers 1 and 2 need the helper's log of the source (S.rows); without it the header-only part of the tier 1 rule
    says whether tier 1 or 2 might have been smaller (smaller_with_helper)."""
    if S.disp[t]['key']:
        return {'tier': 'copy', 'max_frames': 1, 'apple_fallback': False, 'apple_unplayable': False}
    rows = S.rows if helper is not None else None
    if rows is not None:
        opts, why = options(S, t, rows)
        force = os.environ.get('AV1CUT_FORCE_TIER')  # test only (1, 2, 3, inter): a tier the plan allows here

        def pick(oo):
            best = min(oo, key=lambda o: o[:2])[2]
            return next((o[2] for o in oo if str(o[2]['tier']) == force), best) if force else best
        best = pick(opts)
        nmax = planned_max(S, t, best)
        extra = {'max_frames': nmax, 'apple_fallback': False, 'apple_unplayable': False}
        if S.fam == 'mp4' and nmax > APPLE_MAX:
            if allow_apple:
                extra['apple_unplayable'] = True
            else:
                fb = pick([o for o in opts if planned_max(S, t, o[2]) <= APPLE_MAX])  # tier 3 is always there
                extra = {'max_frames': planned_max(S, t, fb), 'apple_fallback': True, 'apple_unplayable': False,
                         'apple_from': {'method': 'inter' if best['tier'] == 'inter' else 'tier%s' % best['tier'],
                                        'lossless_frames': best['lossless'], 'max_frames_per_sample': nmax}}
                best = fb
        return dict(best, why_not_1=why, smaller_with_helper='n/a', **extra)
    # no state source: tier 3 only; the header-only rule tells whether the helper might have given fewer frames
    opts, why = options(S, t, None)
    t3 = opts[0]
    least = min(o[0] for o in opts)
    if S.rows_why.startswith('the helper writes'):
        smaller = 'no'
    else:
        smaller = 'yes' if least < t3[0] else 'no'
    return dict(t3[2], why_not_1=why + [S.rows_why], smaller_with_helper=smaller, max_frames=1, apple_fallback=False,
                apple_unplayable=False)


# ---------------------------------------------------------------- tier 3: lossless shown key frames
def decode_pictures(path, first, last):
    """The source's decoded pictures first..last-1 (libdav1d through PyAV), as VideoFrames in the source's format."""
    out = []
    with av.open(path) as inp:
        st = next(s for s in inp.streams if s.type == 'video')
        cc = av.CodecContext.create('libdav1d', 'r')
        cc.extradata = st.codec_context.extradata
        cc.options = {'max_frame_delay': '1', 'framethreads': '1', 'tilethreads': '1'} if False else {}
        n = 0
        for p in inp.demux(st):
            if not p.size:
                continue
            for f in cc.decode(p):
                if first <= n < last:
                    out.append(f)
                n += 1
            if n >= last:
                break
        for f in cc.decode(None):
            if first <= n < last:
                out.append(f)
            n += 1
    if len(out) != last - first:
        raise Refuse('the source decodes to fewer pictures than display frames (%d of %d from %d)' % (len(out), last - first, first))
    return out


# SVT-AV1 sets the sequence header's intra-edge and filter-intra switches from the preset and the GOP shape, not from
# options; the lossless frames must be written under the source's switches, so the first configuration whose sequence
# header agrees with the source's (SEQ_FIELDS) is used, one encode per picture (each a shown key frame).
SVT_CONFIGS = (('8', 'keyint=1'), ('8', ''), ('6', 'keyint=1'), ('4', ''), ('10', ''), ('2', ''),
               ('-1', ''), ('-1', 'keyint=1'))
# Item 8 (README 'Version 13', table): SVT-AV1 preset -1 writes use_128x128_superblock = 1 from 640x360 up (filter-intra /
# intra-edge 1/1 with the default GOP, 1/0 with keyint=1); presets 0 to 10 and -2 never do. A source whose switches no
# SVT-AV1 configuration gives (sb128 at small sizes, sb128 with filter-intra 0) gets its lossless frames from libaom's
# encoder (aomenc built from the helper's libaom clone: --lossless=1 --sb-size, --enable-filter-intra,
# --enable-intra-edge-filter set to the source's), found by --aomenc=PATH, AV1CUT_AOMENC or beside the helper.
ENC = {'aomenc': None}


class HelperNeeded(Refuse):
    """A refusal the helper's libaom encoder would serve (JSON helper_needed, METHOD helper-needed=yes)."""


def _aom(frame, w, h, pix, fi, ie, sb128):
    """One lossless shown key frame of the picture by libaom's encoder (aomenc, raw input, IVF out)."""
    g = frame if frame.format.name == pix else frame.reformat(format=pix)
    bps = 2 if pix == 'yuv420p10le' else 1
    raw = bytearray()
    for pl, (pw, ph) in zip(g.planes, ((w, h), ((w + 1) // 2, (h + 1) // 2), ((w + 1) // 2, (h + 1) // 2))):
        b, ls = bytes(pl), pl.line_size
        for r in range(ph):
            raw += b[r * ls:r * ls + pw * bps]
    d = tempfile.mkdtemp(prefix='aomenc.')
    try:
        yv, iv = os.path.join(d, 'in.yuv'), os.path.join(d, 'out.ivf')
        open(yv, 'wb').write(raw)
        bd = '10' if bps == 2 else '8'
        r = subprocess.run([ENC['aomenc'], '--i420', '--width=%d' % w, '--height=%d' % h, '--input-bit-depth=' + bd,
                            '--bit-depth=' + bd, '--profile=0', '--lossless=1', '--sb-size=%d' % (128 if sb128 else 64),
                            '--enable-filter-intra=%d' % fi, '--enable-intra-edge-filter=%d' % ie, '--limit=1',
                            '--full-still-picture-hdr', '--passes=1', '--cpu-used=6', '--threads=1', '--tile-columns=0', '--tile-rows=0',
                            '--ivf', '-q', '-o', iv, yv], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if r.returncode or not os.path.exists(iv):
            raise Refuse('libaom\'s encoder failed (exit %d): %s' % (r.returncode, r.stderr.decode(errors='replace')[-200:]))
        b = open(iv, 'rb').read()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    off, seq, fr = int.from_bytes(b[6:8], 'little'), None, []
    while off + 12 <= len(b):
        n = int.from_bytes(b[off:off + 4], 'little')
        for t, ext, pl in O.obus(b[off + 12:off + 12 + n]):
            if t == O.OBU_SEQ:
                seq = pl
            elif t == O.OBU_FRAME:
                fr.append(pl)
            elif t in (O.OBU_FRAME_HEADER, O.OBU_TILE_GROUP):
                raise Refuse('the libaom lossless encode split a frame into header and tile group OBUs')
        off += 12 + n
    if len(fr) != 1 or seq is None:
        raise Refuse('the libaom lossless encode of one picture gave %d frames' % len(fr))
    return fr[0], seq


def cfg_name(c):
    if c[0] == 'aom':
        return 'libaom lossless sb%d filter-intra=%d intra-edge=%d' % (128 if c[3] else 64, c[1], c[2])
    return 'preset %s %s' % (c[0], c[1] or 'gop default')


def encode(f, w, h, pix, c):
    return _aom(f, w, h, pix, c[1], c[2], c[3]) if c[0] == 'aom' else _svt(f, w, h, pix, *c)


def _svt(frame, w, h, pix, preset, extra):
    os.environ.setdefault('SVT_LOG', '1')
    cc = av.CodecContext.create('libsvtav1', 'w')
    cc.width, cc.height, cc.pix_fmt = w, h, pix
    cc.time_base = Fraction(1, 25)
    cc.options = {'preset': preset, 'svtav1-params': 'lossless=1:lp=1' + (':' + extra if extra else '')}
    g = frame if frame.format.name == pix else frame.reformat(format=pix)
    g.pts = 0
    pk = cc.encode(g) + cc.encode(None)
    seq, fr = None, []
    for p in pk:
        for t, ext, pl in O.obus(bytes(p)):
            if t == O.OBU_SEQ:
                seq = pl
            elif t == O.OBU_FRAME:
                fr.append(pl)
            elif t in (O.OBU_FRAME_HEADER, O.OBU_TILE_GROUP):
                raise Refuse('the lossless encode split a frame into header and tile group OBUs')
    if len(fr) != 1 or seq is None:
        raise Refuse('the lossless encode of one picture gave %d frames' % len(fr))
    return fr[0], seq


def lossless_keys(frames, w, h, pix, sseq, cfg=None):
    """One SVT-AV1 lossless shown key frame per picture: ([OBU_FRAME payload], [its sequence header], config)."""
    out, seqs = [], []
    for f in frames:
        if cfg is None:
            tried = []
            for c in SVT_CONFIGS:
                lp, lraw = _svt(f, w, h, pix, *c)
                lseq = O.parse_seq(lraw)
                bad = [k for k in SEQ_FIELDS if lseq[k] != sseq[k]]
                if not bad:
                    cfg = c
                    break
                tried.append('preset %s %s: %s' % (c[0], c[1] or 'gop default', ', '.join(bad)))
            else:
                sw = ('use_128x128_superblock=%d, enable_filter_intra=%d, enable_intra_edge_filter=%d'
                      % (sseq['sb128'], sseq['filter_intra'], sseq['intra_edge']))
                c = ('aom', sseq['filter_intra'], sseq['intra_edge'], sseq['sb128'])
                if ENC['aomenc'] is None:
                    raise HelperNeeded('no SVT-AV1 lossless configuration gives the source\'s sequence header switches '
                                       '(%s; SVT-AV1 writes sb128 = 1 only at preset -1 from 640x360 up, with '
                                       'filter-intra 1; tried %s); the helper\'s libaom encoder (aomenc from the '
                                       'helper\'s libaom clone, docs/CHECKS.md) serves it: helper-needed' % (sw, '; '.join(tried)))
                lp, lraw = _aom(f, w, h, pix, *c[1:])
                lseq = O.parse_seq(lraw)
                bad = [k for k in SEQ_FIELDS if lseq[k] != sseq[k]]
                if bad:
                    raise Refuse('no lossless encoder configuration gives the source\'s sequence header switches (%s; '
                                 '%s; libaom lossless: %s)' % (sw, '; '.join(tried), ', '.join(bad)))
                cfg = c
        else:
            lp, lraw = encode(f, w, h, pix, cfg)
            lseq = O.parse_seq(lraw)
            bad = [k for k in SEQ_FIELDS if lseq[k] != sseq[k]]
            if bad:
                raise Refuse('the lossless encode\'s sequence header differs from the source\'s in %s' % ', '.join(bad))
        out.append(lp)
        seqs.append(lseq)
    return out, seqs, cfg


def ll_frame(lp, lseq, sseq, order_hint, refresh, key, showable=0):
    """A lossless frame (own header parse, no helper) re-serialised under the source's sequence header sseq, as a
    shown key frame (key) or a hidden intra-only stand-in; read back to check the tile data offset."""
    bits, tiles, cl = O.key_frame_header_bits(lp, lseq)
    if tiles != 1:
        raise Refuse('the lossless frame has %d tiles' % tiles)
    if not cl:
        raise Refuse('the lossless encode is not coded lossless')
    try:
        out = O.hidden_frame(lp, bits, lseq, sseq, order_hint, refresh, key=key, showable=showable)
    except Unsupported as x:
        raise Refuse(str(x))
    if key:
        b2 = O.key_frame_header_bits(out, dict(sseq, film_grain=0))[0] + (1 if sseq['film_grain'] else 0)
        if len(out) - (b2 + 7) // 8 != len(lp) - (bits + 7) // 8:
            raise Refuse('the re-serialised lossless frame header does not read back under the source\'s sequence header')
    return out


def tier3_head(S, t, K, sseq_raw):
    """Display frames t..K-1 as shown lossless key frames, one temporal unit each, each with the source's sequence
    header in force before its frame header (every one is a sync sample). Returns ([unit bytes], info)."""
    sseq = S._seq(sseq_raw)
    w, h = sseq['max_w'], sseq['max_h']
    pix = 'yuv420p' if sseq['bitdepth'] == 8 else 'yuv420p10le'
    units, STEP, hdr_bits, cfg = [], 30, [], None
    for s in range(t, K, STEP):
        e = min(K, s + STEP)
        pics = decode_pictures(S.path, s, e)
        fr, lseqs, cfg = lossless_keys(pics, w, h, pix, sseq, cfg)
        for lp, lseq in zip(fr, lseqs):
            out = ll_frame(lp, lseq, sseq, 0, 0xFF, True)
            units.append(O.obu(O.OBU_SEQ, sseq_raw) + O.obu(O.OBU_FRAME, out))
    return units, {'svt_config': cfg_name(cfg)}


def with_seq(S, d):
    """Source unit d as copied: unchanged, except that a unit whose first frame header is a shown key frame and that
    has no sequence header before it gets the sequence header in force put first (AV1-ISOBMFF 2.4, Matroska AV1)."""
    raw = S.recs[d][0]
    u = S.units[d]
    first = next(((t, p) for t, e, p in u if t in (O.OBU_FRAME, O.OBU_FRAME_HEADER)), None)
    sync = first is not None and (first[1][0] >> 4) == 0b0001
    if not sync:
        return raw, False, False
    seen = False
    for t, e, p in u:
        if t == O.OBU_SEQ:
            seen = True
        if t in (O.OBU_FRAME, O.OBU_FRAME_HEADER):
            break
    if seen:
        return raw, True, False
    if u and u[0][0] == O.OBU_TD:
        n = 1 + 1 + 0  # a TD with a size field of 0
        return raw[:n] + O.obu(O.OBU_SEQ, S.seqs[d]) + raw[n:], True, True
    return O.obu(O.OBU_SEQ, S.seqs[d]) + raw, True, True


# ---------------------------------------------------------------- tier 1: the hidden-frame start (needs the helper)
def hide(p, plen, row):
    """A shown non-key frame's OBU_FRAME payload with show_frame = 0 and showable_frame = 1 (the value a shown frame
    implies). plen = the source payload's length (p may carry re-coded tile data)."""
    head, nb = plen - row['orig'], row['hdr_bits']
    bits = O.bitstr(p[:head])
    if head != (nb + 7) // 8 or '1' in bits[nb:]:
        raise Refuse('the frame header at the cut is not followed by its tile data')
    if not (bits[0] == '0' and bits[1:3] != '00' and bits[3] == '1'):
        raise Refuse('the frame shown at the cut is not a shown non-key frame')
    return O.frombits(bits[:3] + '01' + bits[4:nb]) + p[head:]


def yuv_frame(b, w, h, pix='yuv420p'):
    """A 4:2:0 picture (the helper's slot dump: rows of w, then (w+1)/2 chroma; 8-bit, or 16-bit little-endian
    samples for yuv420p10le) as a PyAV VideoFrame."""
    bps = 2 if pix == 'yuv420p10le' else 1
    f = av.VideoFrame(w, h, pix)
    cw, ch, off = (w + 1) // 2, (h + 1) // 2, 0
    for pl, (pw, ph) in zip(f.planes, ((w, h), (cw, ch), (cw, ch))):
        ls, rb = pl.line_size, pw * bps
        buf = bytearray(pl.buffer_size)
        for r in range(ph):
            buf[r * ls:r * ls + rb] = b[off + r * rb:off + (r + 1) * rb]
        pl.update(bytes(buf))
        off += rb * ph
    if off != len(b):
        raise Refuse('a slot picture of the helper is not %dx%d %s' % (w, h, pix))
    return f


def grey_bytes(w, h, pix):
    """A mid-grey 4:2:0 picture in the slot dump's layout (the negative control's stand-in)."""
    n = w * h + 2 * ((w + 1) // 2) * ((h + 1) // 2)
    return bytes([128]) * n if pix == 'yuv420p' else b'\x00\x02' * n


def tier1_units(S, t, helper, no_state, inter=False):
    """The hidden-frame start at display frame t (spikes/av1/tiers.py tier1 on container samples). Output unit t: the
    sequence header and picture t as a shown lossless key frame. Output unit t+1: a hidden lossless intra-only
    stand-in per slot picture, then unit t's own frames (its shown frame made hidden and showable, its
    show_existing_frame header left out), then unit t+1's. The source's frames after the cut get their tile data
    re-coded by the helper where its tables differ. no_state (AV1CUT_NO_STATE): stand-ins of a grey picture and no
    re-coded tile data. inter (the hidden-inter method, av1inter): the slots a copied frame projects motion from get
    hidden inter stand-ins with the source frame's saved field, each after its placeholders, before the intra-only
    ones (no_state: the field's vectors zero). N = next key frame - 1 (unit t+1 starts with a shown key frame, which
    refreshes every slot): no stand-ins and no helper pass; unit t+1 is copied as a sync sample (with_seq), unit t's
    other frames are left out. Returns ({display unit: (bytes, key)}, info)."""
    c = S.first_frame(t)
    sseq_raw = S.seqs[t]
    sseq = S._seq(sseq_raw)
    w, h = sseq['max_w'], sseq['max_h']
    pix = 'yuv420p' if sseq['bitdepth'] == 8 else 'yuv420p10le'
    hbd = int(sseq['bitdepth'] > 8)
    if S.next_unit_key(t):
        fr, lseqs, cfg = lossless_keys(decode_pictures(S.path, t, t + 1), w, h, pix, sseq)
        u_key = O.obu(O.OBU_SEQ, sseq_raw) + O.obu(O.OBU_FRAME, ll_frame(fr[0], lseqs[0], sseq, 0, 0xFF, True))
        return {t: (u_key, True)}, {'hidden_frames': 0, 'recoded': 0, 'cut_decode_index': c, 'svt_config': cfg_name(cfg),
                                    'next_unit_key': True, 'standins': [], 'no_state_left_out': 0}
    d = tempfile.mkdtemp(prefix='cut%d.' % t, dir=S.work)
    try:
        r = subprocess.run([helper, '--rawvideo', '-o', os.devnull, S.obu_path],
                           env=dict(os.environ, RP_OUT=d, RP_CUT=str(c)), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        rows = read_log(os.path.join(d, 'log.txt')) if r.returncode == 0 else []
        slots = read_log(os.path.join(d, 'slots.txt')) if r.returncode == 0 else []
        if r.returncode or len(slots) != 8 or len(rows) != len(S.frames):
            raise Refuse('the helper\'s cut pass failed (exit %d, %d slots, %d log rows)' % (r.returncode, len(slots), len(rows)))
        pic = decode_pictures(S.path, t, t + 1)
        fr, lseqs, cfg = lossless_keys(pic, w, h, pix, sseq)
        u_key = O.obu(O.OBU_SEQ, sseq_raw) + O.obu(O.OBU_FRAME, ll_frame(fr[0], lseqs[0], sseq, 0, 0xFF, True))
        bufs = {}
        for sl in slots:
            if (sl['w'], sl['h'], sl['hbd'], sl.get('sample_bytes', 1)) != (w, h, hbd, 1 + hbd):
                raise Refuse('a slot picture at the cut is %dx%d hbd=%d, the stream %dx%d %d-bit'
                             % (sl['w'], sl['h'], sl['hbd'], w, h, sseq['bitdepth']))
            bufs.setdefault(sl['buf'], []).append(sl)
        stand, n_hidden = bytearray(), 0
        grey = None
        if no_state:
            grey = yuv_frame(grey_bytes(w, h, pix), w, h, pix)
        done, per, t_enc = set(), [], 0.0
        if inter:
            fr_m = S.load_mvs()
            at_cut, need = I.need_at(fr_m, c)
            plan, rest, _ = I.standin_plan(fr_m, at_cut, need)
            for st in plan:
                X, ss = st['frame'], [sl for sl in slots if sl['slot'] in st['slots']]
                if len({sl['buf'] for sl in ss}) != 1 or {sl['order_hint'] for sl in ss} != {fr_m[X]['order_hint']} \
                        or len(ss) != len(st['slots']):
                    raise Refuse('the helper\'s slots at the cut do not match its saved-field dump (frame %d)' % X)
                raw = open(os.path.join(d, 'slot%d.yuv' % ss[0]['slot']), 'rb').read()
                if no_state:
                    raw = grey_bytes(w, h, pix)
                field = I.zero_field(fr_m[X]['bin'], os.path.join(d, 'zero%d.bin' % X)) if no_state else fr_m[X]['bin']
                t0 = time.time()
                f = I.encode_clip(ENC['aomenc'], raw, w, h, sseq, field, d)
                t_enc += time.time() - t0
                refoh = fr_m[X]['refoh']
                pf = yuv_frame(raw, w, h, pix)
                lf, ls, cfg = lossless_keys([pf], w, h, pix, sseq, cfg)
                holder = {}
                for hh, s_ in zip(st['hints'], st['free']):
                    stand += O.obu(O.OBU_FRAME, ll_frame(lf[0], ls[0], sseq, hh, 1 << s_, False, 0))
                    holder[hh] = s_
                    n_hidden += 1
                idx = [holder.get(x, holder[st['hints'][0]]) for x in refoh]
                mask = sum(1 << s_ for s_ in st['slots'])
                ob = O.obu(O.OBU_FRAME, I.standin_obu(f, sseq, fr_m[X]['order_hint'], mask, idx, refoh, ss[0]['showable']))
                stand += ob
                n_hidden += 1
                done |= set(st['slots'])
                per.append({'frame': X, 'slots': mask, 'placeholders': len(st['hints']), 'used_labels': st['used'],
                            'standin_bytes': len(ob)})
        for buf, ss in sorted(bufs.items()):
            ss = [x for x in ss if x['slot'] not in done]
            if not ss:
                continue
            s0 = ss[0]
            if no_state:
                f = grey
            else:
                f = yuv_frame(open(os.path.join(d, 'slot%d.yuv' % s0['slot']), 'rb').read(), w, h, pix)
            lf, ls, cfg = lossless_keys([f], w, h, pix, sseq, cfg)
            mask = sum(1 << x['slot'] for x in ss)
            for m in ([0x0F, 0xF0] if mask == 0xFF else [mask]):
                stand += O.obu(O.OBU_FRAME, ll_frame(lf[0], ls[0], sseq, s0['order_hint'], m, False, s0['showable']))
                n_hidden += 1
        shown = next((i for k, (dd, i, hh) in enumerate(S.frames) if dd == t and hh['show']), None)
        recoded, units = [], {}
        fidx = {(dd, i): k for k, (dd, i, hh) in enumerate(S.frames)}

        def unit_obus(u):
            out = []
            for i, (typ, e, p) in enumerate(S.units[u]):
                if typ == O.OBU_TD:
                    continue
                if u == t and typ == O.OBU_FRAME_HEADER and p[0] & 0x80:
                    continue  # the cut's show_existing_frame header: picture t is the lossless key frame now
                k = fidx.get((u, i))
                q = p
                if k is not None and k >= c:
                    if rows[k]['nuse_diff'] and not no_state:
                        q = p[:len(p) - rows[k]['orig']] + open(os.path.join(d, 'f%05d.bin' % k), 'rb').read()
                        recoded.append(k)
                    if u == t and i == shown:
                        q = hide(q, len(p), rows[k])
                out.append(O.obu(typ, q))
            return b''.join(out)
        units[t] = (u_key, True)
        units[t + 1] = (bytes(stand) + unit_obus(t) + unit_obus(t + 1), False)
        for u in range(t + 2, S.nt):
            if any(k >= c and rows[k]['nuse_diff'] for (dd, i), k in fidx.items() if dd == u):
                units[u] = (unit_obus(u), False)
        return units, {'hidden_frames': n_hidden, 'recoded': len(recoded), 'cut_decode_index': c,
                       'svt_config': cfg_name(cfg), 'standins': per, 'standin_encode_s': round(t_enc, 2),
                       'no_state_left_out': (n_hidden + sum(1 for k in range(c, len(rows)) if rows[k]['nuse_diff'])) if no_state else 0}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- the cut
class UnitError(RuntimeError):
    """A temporal unit the tool built breaks its own rule (one shown frame, parses as OBUs): a fault of the tool,
    raised before the muxer sees the unit (not a refusal)."""


def unit_shown(b):
    """Shown frames in one temporal unit by the tool's own parse: an OBU_FRAME / OBU_FRAME_HEADER with
    show_existing_frame = 1, or with show_frame = 1 (the reduced still-picture header is refused at parse_seq).
    Raises UnitError where the unit does not parse as OBUs."""
    try:
        u = O.obus(b)
    except (Unsupported, IndexError) as e:
        raise UnitError('a temporal unit the tool built does not parse as OBUs: %s' % e)
    n = 0
    for t, e, p in u:
        if t in (O.OBU_FRAME, O.OBU_FRAME_HEADER):
            if not p:
                raise UnitError('a temporal unit the tool built has an empty frame header OBU')
            n += 1 if p[0] & 0x80 else (p[0] >> 4) & 1  # show_existing_frame, else show_frame after frame_type
    return n


def check_unit(d, data):
    """(T) the tool's check before muxing: spec 7.5, exactly one shown frame per temporal unit."""
    n = unit_shown(data)
    if n != 1:
        raise UnitError('the temporal unit the tool built for display frame %d has %d shown frames (spec 7.5: one)' % (d, n))


def packet(data):
    """An AVPacket holding a copy of data with FFmpeg's zeroed input padding after it (av_new_packet). av.Packet(bytes)
    references the bytes object as is, with no padding, and libavformat's OBU parse when muxing AV1 may read past the
    end of the packet: the buck_svt N = 139 SIGSEGV (a unit ending in a 1-byte OBU_FRAME_HEADER whose end fell at a
    page boundary; the same unit muxes with ffmpeg -c copy, whose packets are padded)."""
    p = av.Packet(len(data))
    if data:
        memoryview(p)[:] = data
    return p


def cut(path, N, outp, helper=None, no_audio=False, refuse_dropped=False, allow_apple=False):
    t_start = time.time()
    S = Stream(path)
    if N < 0 or N >= S.nt:
        raise Refuse(R_RANGE % (N, S.nt))
    ext = os.path.splitext(outp)[1].lower()
    fmt = ('webm' if ext == '.webm' else 'matroska') if S.fam == 'matroska' else ('mov' if ext == '.mov' else 'mp4')
    inp0 = av.open(path)  # version 13.5: audio tracks carried by packet copy (avaudio.py), every other stream named
    others = avaudio.Streams(path, inp0, next(s for s in inp0.streams if s.type == 'video'), fmt, no_audio, refuse_dropped, 'AV1')
    no_state = bool(os.environ.get('AV1CUT_NO_STATE'))
    work = tempfile.mkdtemp(prefix='av1cut.', dir=os.path.dirname(os.path.abspath(outp)))
    try:
        if helper is not None and not S.disp[N]['key']:
            S.load_rows(helper, work)
        M = choose(S, N, helper, allow_apple)
        tier = M['tier']
        repl, info = {}, {}  # display unit -> (bytes, marked key)
        if tier in (2, 3):
            stop = M['to']
            head, info = tier3_head(S, N, stop, S.seqs[N])
            repl.update({N + k: (u, True) for k, u in enumerate(head)})
        if tier in (1, 2, 'inter'):
            t1 = M['m'] if tier == 2 else N
            u1, i1 = tier1_units(S, t1, helper, no_state, inter=tier == 'inter')
            repl.update(u1)
            info = dict(info, **{k: v for k, v in i1.items() if k != 'svt_config'})
            info.setdefault('svt_config', i1['svt_config'])
            if i1['hidden_frames'] != M['hidden']:
                raise Refuse('the helper gave %d slot stand-ins, the plan %d' % (i1['hidden_frames'], M['hidden']))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    M['info'] = info
    # frames per output sample (unit_frames): the samples whose frame count the tool changed (built), and the rest
    # (the source's samples, copied or with re-coded tile data)
    built = [unit_frames(repl[d][0]) for d in repl if unit_frames(repl[d][0]) != unit_frames(S.units[d])]
    kept = [unit_frames(S.units[d]) for d in range(N, S.nt) if d not in repl or unit_frames(repl[d][0]) == unit_frames(S.units[d])]
    max_fps = max(built + kept)
    if S.fam == 'mp4' and not allow_apple and max(built or [0]) > APPLE_MAX:
        raise UnitError('the cut built an MP4 sample with %d frames though the plan kept to %d (AVFoundation limit)'
                        % (max(built), APPLE_MAX))
    warnings = others.warnings  # the other streams' lines, printed by avaudio as they were found
    if M.get('apple_unplayable'):
        others.warn('%s: an MP4 sample of this cut holds %d frames; Apple\'s AV1 decode (AVFoundation: Safari, '
                    'QuickTime) handles at most %d per sample and will not decode this file (it stops or shows a '
                    'wrong picture)' % (APPLE_FLAG, max(built or [M['max_frames']]), APPLE_MAX))
    if S.fam == 'mp4' and max(kept or [0]) > APPLE_MAX:
        others.warn('a sample copied from the source holds %d frames: Apple\'s AV1 decode (AVFoundation) handles at '
                    'most %d per sample, so the source and the cut will not decode there' % (max(kept), APPLE_MAX))
    inp = av.open(path)
    st = next(s for s in inp.streams if s.type == 'video')
    fam = S.fam
    n_samples = last_delta = route = None
    if fam == 'mp4':
        try:
            scale, deltas, elst, _ = mp4_video_timing(path)
            if Fraction(1, scale) != st.time_base:
                warnings.append('the source\'s stts is in 1/%d, the stream in %s: the last sample keeps PyAV\'s duration' % (scale, st.time_base))
            else:
                n_samples, last_delta = len(deltas), deltas[-1]
        except (IndexError, KeyError, ValueError, OverflowError, OSError, TypeError):
            warnings.append('the source\'s stts could not be read: the last sample keeps PyAV\'s duration')
        if warnings[-1:] and 'stts' in warnings[-1]:
            sys.stderr.write('WARNING: ' + warnings[-1] + '\n')
    if last_delta == 0:  # no edit lists (below): an audio track cannot start at frame N's time
        for s in others.audio:
            others.drop(s, 'the source\'s last video sample stores a duration of 0, so this MP4 is written without edit '
                           'lists, and without one an audio track cannot start at the cut frame\'s time')
        others.audio = []
        others.check_refusal()
    vtb = Fraction(st.time_base.numerator, st.time_base.denominator)
    audio = avaudio.Audio(path, others, S.recs[N][1] * vtb, st.time_base, fam == 'mp4', others.warn) if others.audio else None
    vshift = audio.vshift if audio else 0  # Matroska: the video moves later by the audio's lead-in (no trim there)
    tmp = outp + '.part'
    out = av.open(tmp, 'w', format=fmt, options={'use_editlist': '0'} if last_delta == 0 else {})
    nb = {'out': 0, 'src': 0, 'n': 0, 'sync': 0, 'sync_added_seq': 0}
    try:
        ost = out.add_stream_from_template(st, opaque=True)
        ost.time_base = st.time_base
        sar = st.sample_aspect_ratio
        if sar and sar != ost.codec_context.sample_aspect_ratio:
            ost.codec_context.sample_aspect_ratio = sar
        t0 = S.recs[N][1] - vshift
        feed = None
        if audio:
            audio.add_streams(out, others.langs)
            feed = audio.feed(out)
        for d in range(N, S.nt):
            src = S.recs[d]
            if d in repl:
                data, key = repl[d]
            else:
                data, key, added = with_seq(S, d)
                nb['sync_added_seq'] += added
            nb['sync'] += key
            check_unit(d, data)
            p = packet(data)
            p.stream, p.time_base = ost, st.time_base
            p.pts = src[1] - t0
            p.dts = (src[2] if src[2] is not None else src[1]) - t0
            p.duration = last_delta if d == S.nt - 1 and n_samples == S.nt and last_delta is not None else src[3]
            p.is_keyframe = key
            if feed:
                feed.before(Fraction(p.dts) * vtb)
            out.mux(p)
            nb['out'] += len(data)
            nb['src'] += len(src[0])
        if feed:
            feed.rest()
        out.close()
    except BaseException:
        try:
            out.close()
        except Exception:
            pass
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    inp.close()
    inp0.close()
    dd = fr = None
    if fam == 'mp4' and n_samples is not None:
        if S.nt != n_samples:
            warnings.append('the source has %d packets and %d stts samples: the last sample keeps PyAV\'s duration' % (S.nt, n_samples))
            sys.stderr.write('WARNING: ' + warnings[-1] + '\n')
            last_delta = None
        else:
            last_delta, route = mp4_last_delta(tmp, last_delta, n_samples - N)
    if fam == 'matroska':
        disp = None
        q = S._seq(S.seqs[N] or S.first_seq)
        W_, H_ = q['max_w'], q['max_h']
        if sar and sar != 1:
            dar = Fraction(W_ * sar.numerator, H_ * sar.denominator)
            disp = ((W_ * sar.numerator + sar.denominator // 2) // sar.denominator, H_, 0) if fmt == 'webm' else (dar.numerator, dar.denominator, 3)
        try:
            dd, fr = mkv_video_timing(path)
        except (IndexError, KeyError, ValueError, OverflowError, OSError):
            warnings.append('the source\'s Tracks element could not be read: no DefaultDuration or FrameRate is written')
            sys.stderr.write('WARNING: ' + warnings[-1] + '\n')
        if (disp or dd or fr) and not mkv_track(tmp, disp, dd, fr):
            warnings.append('display size / DefaultDuration / FrameRate of the source container not carried (the output '
                            'file\'s head is not laid out as expected)')
            sys.stderr.write('WARNING: ' + warnings[-1] + '\n')
    if audio and fam == 'matroska':
        try:
            audio.finish(tmp)
        except BaseException:
            os.remove(tmp)
            raise
    os.replace(tmp, outp)
    added = nb['out'] - nb['src']
    secs = round(time.time() - t_start, 2)
    by = S.disp[N]['by']
    aom_enc = str(info.get('svt_config') or '').startswith('libaom')  # the helper's libaom encoder made the frames
    uses_helper = tier in (1, 2, 'inter') or aom_enc
    if tier == 'copy':
        line = 'METHOD av1-copy frame=%d (key frame)' % N
    else:
        rec = info.get('recoded', 0)
        to = '' if M['to'] is None else ' to=%s' % ('end' if M['to'] >= S.nt else M['to'])
        line = ('METHOD av1-exact tier=%s frame=%d shown-by=%s lossless=%d%s recoded=%d helper=%s added=%d bytes'
                % (tier, N, by, M['lossless'], to, rec, 'yes' if uses_helper else 'no', added))
        if aom_enc:
            line += ' lossless-encoder=libaom'
        if M.get('smaller_with_helper') == 'yes':  # by the header-only part of the tier 1 rule
            line += ' smaller-with-helper=yes'
        if M.get('apple_fallback'):
            line += ' apple-fallback=yes'
        if M.get('apple_unplayable'):
            line += ' apple-unplayable=yes'
    if M.get('apple_fallback'):
        a = M['apple_from']
        sys.stderr.write('NOTE: Apple limit: the smallest cut here (%s, %d lossless frames) would put %d frames in one MP4 '
                         'sample; Apple\'s AV1 decode (AVFoundation, used by Safari and QuickTime) decodes at most %d per '
                         'sample, so this cut is tier %s instead (%d lossless frames, %d bytes added). %s writes the '
                         'smaller cut, which AVFoundation will not decode.\n'
                         % (a['method'], a['lossless_frames'], a['max_frames_per_sample'], APPLE_MAX, tier,
                            M['lossless'], added, APPLE_FLAG))
    sys.stderr.write(line + '\n')
    return {'method': 'copy' if tier == 'copy' else ('inter' if tier == 'inter' else 'tier%s' % tier), 'tier': tier, 'frame': N, 'shown_by': by,
            'lossless_frames': M.get('lossless', 0),
            'to': (None if tier == 'copy' or M['to'] is None else ('end' if M['to'] >= S.nt else M['to'])),
            'recoded_frames': info.get('recoded', 0), 'helper': uses_helper, 'helper_encoder': aom_enc, 'aomenc_found': ENC['aomenc'] is not None, 'helper_found': helper is not None,
            'hidden_frames': info.get('hidden_frames', 0), 'tier1_at': M.get('m', N) if tier in (1, 2, 'inter') else None,
            'standins': info.get('standins', []), 'standin_encode_s': info.get('standin_encode_s', 0),
            'next_unit_key': bool(info.get('next_unit_key')), 'smaller_with_helper': M.get('smaller_with_helper'),
            'tier1_not_at_N': M.get('why_not_1', []), 'bytes_added': added, 'bytes_total': nb['out'], 'seconds': secs,
            'N': N, 'display_frames_out': S.nt - N, 'container': fmt, 'sync_samples': nb['sync'],
            'sync_samples_seq_header_added': nb['sync_added_seq'], 'default_duration': dd,
            'frame_rate': fr.hex() if fam == 'matroska' and fr else None, 'last_sample_delta': last_delta,
            'last_sample_route': route, 'no_state': no_state, 'no_state_frames': info.get('no_state_left_out', 0) if no_state else 0,
            'sequence_header_changes_at': S.seq_changes,
            'sequence_headers_differ': len(set(x for x in S.seqs if x)) > 1, 'warnings': warnings, 'method_line': line, 'lossless_encoder': info.get('svt_config'),
            'max_frames_per_sample': max_fps, 'apple_fallback': bool(M.get('apple_fallback')),
            'apple_fallback_from': M.get('apple_from'), 'apple_unplayable': bool(M.get('apple_unplayable')),
            **others.summary(), **(audio.summary() if audio else {'audio': [], 'video_shift_seconds': 0.0})}


def plan_all(path, helper=None, allow_apple=False):
    S = Stream(path)
    count = {}
    work = tempfile.mkdtemp(prefix='av1plan.')
    try:
        if helper is not None:
            S.load_rows(helper, work)
        _plan_rows(S, helper, count, allow_apple)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print('PLANSUM %s frames=%d %s' % (os.path.basename(path), S.nt, ' '.join('%s=%d' % kv for kv in sorted(count.items()))))


def _plan_rows(S, helper, count, allow_apple=False):
    for t in range(S.nt):
        M = choose(S, t, helper, allow_apple)
        count[str(M['tier'])] = count.get(str(M['tier']), 0) + 1
        to = '' if M.get('to') is None else ' to=%s' % ('end' if M['to'] >= S.nt else M['to'])
        print('PLAN d=%d tier=%s shown-by=%s%s' % (t, M['tier'], S.disp[t]['by'],
                                                   ' lossless=%d%s smaller-with-helper=%s' % (M['lossless'], to, M['smaller_with_helper'])
                                                   if M['tier'] != 'copy' else '')
              + (' apple-fallback=yes from=%s' % M['apple_from']['method'] if M.get('apple_fallback') else '')
              + (' apple-unplayable=yes' if M.get('apple_unplayable') else ''))


def find_helper(opts):
    p = opts.get('helper') or os.environ.get('AV1CUT_HELPER')
    return p if p and os.access(p, os.X_OK) else None


def find_aomenc(opts, helper):
    """libaom's encoder from the helper's build: --aomenc=PATH, AV1CUT_AOMENC, or 'aomenc' beside the helper."""
    p = opts.get('aomenc') or os.environ.get('AV1CUT_AOMENC')
    if not p and helper:
        p = os.path.join(os.path.dirname(os.path.abspath(helper)), 'aomenc')
    return p if p and os.access(p, os.X_OK) else None


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    opts = dict(a[2:].split('=', 1) if '=' in a else (a[2:], '1') for a in sys.argv[1:] if a.startswith('--'))
    helper = find_helper(opts)
    ENC['aomenc'] = find_aomenc(opts, helper)
    N = int(args[1]) if len(args) == 3 and args[1].isdigit() else None
    try:
        if 'plan' in opts and len(args) == 1:
            plan_all(args[0], helper, APPLE_FLAG[2:] in opts)
            return 0
        if len(args) != 3 or not args[1].isdigit():
            sys.stderr.write(__doc__)
            return 2
        s = cut(args[0], int(args[1]), args[2], helper, 'no-audio' in opts, 'refuse-dropped-streams' in opts,
                APPLE_FLAG[2:] in opts)
    except Unsupported as e:
        sys.stderr.write('REFUSED: %s\n' % e)
        print(json.dumps({'refused': str(e)}))
        return 3
    except HelperNeeded as e:
        sys.stderr.write('REFUSED: %s\n' % e)
        sys.stderr.write('METHOD av1-refused frame=%s helper=no helper-needed=yes\n' % N)
        print(json.dumps({'refused': str(e), 'helper_needed': True, 'frame': N}))
        return 3
    except Refuse as e:
        sys.stderr.write('REFUSED: %s\n' % e)
        print(json.dumps({'refused': str(e)}))
        return 3
    line = json.dumps(s)
    if 'summary' in opts:
        open(opts['summary'], 'w').write(line + '\n')
    print(line)
    return 0


if __name__ == '__main__':
    sys.exit(main())
