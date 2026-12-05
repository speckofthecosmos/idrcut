#!/usr/bin/env python3
"""idrcut VP9 mode: the tier-1 start (docs/design/vp9-exact-start.md, section 2). Tool copy of
spikes/vp9/vp9cut.py, the checked prototype; the bitstream code is unchanged. Changed for the tool:
no IVF, no ffmpeg binary and no state dump (cut() takes the packets, the header-only state of
vp9hdr.py and a codec object that decodes and encodes through PyAV), and the further slot
pictures are hidden lossless INTER frames instead of intra-only ones (inter_to_hidden), so that
the stream keeps the hidden keyframe's colour fields.

Start at decode-order frame n of a packet list that begins with a keyframe: one superframe
[hidden lossless keyframe, hidden lossless inter frames, hidden state frames, the source's frame
n], followed by the source's packets after n.

  hidden keyframe / inter frames : restore the reference slots (pixels encoded losslessly with
      libvpx; the headers are rewritten here)
  hidden state frames (one per probability context that is needed): an inter frame,
      frame_parallel_decoding_mode=1, refresh_frame_context=1, whose compressed header
      writes the context's probabilities directly and whose uncompressed header writes
      the loop-filter deltas. Its blocks are all skip / ZEROMV from LAST through a
      segment feature, so the tile data is one partition bool and one filter bool per
      block.

Raises Refuse where tier 1 cannot start a frame (the caller then uses tier 2 or 3).
"""
import os, struct

CTX = 2044
O_Y, O_UV, O_PART, O_COEF, O_INTERP, O_INTERMODE, O_INTRAINTER = 0, 36, 126, 174, 1902, 1910, 1931
O_COMPINTER, O_SINGLEREF, O_COMPREF, O_TX32, O_TX16, O_TX8, O_SKIP, O_MVJ, O_MVC = 1935, 1940, 1950, 1955, 1961, 1965, 1967, 1970, 1973

INV_MAP = [7, 20, 33, 46, 59, 72, 85, 98, 111, 124, 137, 150, 163, 176, 189, 202, 215, 228, 241, 254]
INV_MAP += [v for v in range(1, 254) if v not in INV_MAP] + [253]
assert len(INV_MAP) == 255


class Refuse(Exception):
    pass


# ---------------------------------------------------------------- superframes
def split_superframe(p):
    m = p[-1]
    if (m & 0xe0) == 0xc0:
        n, mag = (m & 7) + 1, ((m >> 3) & 3) + 1
        isz = 2 + n * mag
        if len(p) >= isz and p[-isz] == m:
            out, pos = [], 0
            for i in range(n):
                s = int.from_bytes(p[len(p) - isz + 1 + i * mag:len(p) - isz + 1 + (i + 1) * mag], 'little')
                out.append(p[pos:pos + s])
                pos += s
            return out
    return [p]


def make_superframe(frames):
    m = 0xc0 | (3 << 3) | (len(frames) - 1)
    return b''.join(frames) + bytes([m]) + b''.join(struct.pack('<I', len(f)) for f in frames) + bytes([m])


# ---------------------------------------------------------------- bits
class BR:
    def __init__(self, d):
        self.d, self.p = d, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v


class BW:
    def __init__(self):
        self.b = []

    def u(self, v, n):
        for i in range(n - 1, -1, -1):
            self.b.append((v >> i) & 1)

    def bits(self, bl):
        self.b += bl

    def bytes(self):
        b = self.b + [0] * (-len(self.b) % 8)
        return bytes(int(''.join(map(str, b[i:i + 8])), 2) for i in range(0, len(b), 8))


def all_bits(d):
    return [(d[i >> 3] >> (7 - (i & 7))) & 1 for i in range(len(d) * 8)]


class Bool:
    """libvpx bool encoder (vpx_dsp/bitwriter)."""

    def __init__(self):
        self.low, self.rng, self.cnt, self.buf = 0, 255, -24, bytearray()
        self.w(0, 128)  # marker bit

    def w(self, bit, prob):
        split = 1 + (((self.rng - 1) * prob) >> 8)
        rng = split
        if bit:
            self.low += split
            rng = self.rng - split
        shift = 8 - rng.bit_length()
        rng <<= shift
        self.cnt += shift
        if self.cnt >= 0:
            off = shift - self.cnt
            if (self.low << (off - 1)) & 0x80000000:
                x = len(self.buf) - 1
                while x >= 0 and self.buf[x] == 0xff:
                    self.buf[x] = 0
                    x -= 1
                self.buf[x] += 1
            self.buf.append((self.low >> (24 - off)) & 0xff)
            self.low = (self.low << off) & 0xffffff
            shift = self.cnt
            self.cnt -= 8
        self.low = (self.low << shift) & 0xffffffff
        self.rng = rng

    def lit(self, v, n):
        for i in range(n - 1, -1, -1):
            self.w((v >> i) & 1, 128)

    def done(self):
        for _ in range(32):
            self.w(0, 128)
        if (self.buf[-1] & 0xe0) == 0xc0:
            self.buf.append(0)
        return bytes(self.buf)


def inv_recenter(v, m):
    if v > 2 * m:
        return v
    return m - ((v + 1) >> 1) if v & 1 else m + (v >> 1)


def inv_remap(v, m):
    v = INV_MAP[v]
    m -= 1
    if (m << 1) <= 255:
        return 1 + inv_recenter(v, m)
    return 255 - inv_recenter(v, 254 - m)


def diff_update(bw, old, new):
    if old == new:
        bw.w(0, 252)
        return
    for delp in range(254):
        if inv_remap(delp, old) == new:
            break
    else:
        raise Refuse('no delta %d->%d' % (old, new))
    bw.w(1, 252)
    if delp < 16:
        bw.lit(0, 1); bw.lit(delp, 4)
    elif delp < 32:
        bw.lit(2, 2); bw.lit(delp - 16, 4)
    elif delp < 64:
        bw.lit(6, 3); bw.lit(delp - 32, 5)
    else:
        bw.lit(7, 3)
        v = delp - 64
        if v < 65:
            bw.lit(v, 7)
        else:
            bw.lit(65 + ((v - 65) >> 1), 7); bw.lit((v - 65) & 1, 1)


# ---------------------------------------------------------------- headers
def tile_log2(mi_cols):
    sb = (mi_cols + 7) >> 3
    mn = 0
    while (64 << mn) < sb:
        mn += 1
    mx = 1
    while (sb >> mx) >= 4:
        mx += 1
    return mn, mx - 1


def parse_head(f):
    """The start of an uncompressed header (profile 0 only)."""
    r = BR(f)
    h = {'existing': 0, 'key': 0, 'intra_only': 0, 'refs': [], 'refresh': 0, 'errres': 0, 'show': 1, 'reset': 0}
    if r.u(2) != 2:
        raise Refuse('bad frame marker')
    if r.u(2) != 0:
        raise Refuse('profile is not 0')
    if r.u(1):
        h['existing'] = 1
        h['slot'] = r.u(3)
        return h
    h['key'] = 1 - r.u(1)
    h['show'] = r.u(1)
    h['errres'] = r.u(1)
    if h['key']:
        h['refresh'] = 255
        return h
    h['intra_only'] = 0 if h['show'] else r.u(1)
    h['reset'] = 0 if h['errres'] else r.u(2)
    if h['intra_only']:
        r.u(24)
        h['refresh'] = r.u(8)
    else:
        h['refresh'] = r.u(8)
        for _ in range(3):
            h['refs'].append(r.u(3))
            r.u(1)
    return h


def kf_to_hidden(kf, refresh, as_key):
    """Rewrite a libvpx lossless keyframe: hidden, refresh_frame_context=0, and (not
    as_key) an intra-only frame with reset_frame_context=3 refreshing `refresh`."""
    r = BR(kf)
    assert r.u(2) == 2 and r.u(2) == 0 and r.u(1) == 0 and r.u(1) == 0
    r.u(1)
    assert r.u(1) == 0 and r.u(24) == 0x498342
    assert r.u(3) != 7
    r.u(1)
    size_at = r.p
    width = r.u(16) + 1
    r.u(16)
    if r.u(1):
        r.u(32)
    rfc_at = r.p
    r.u(2); r.u(2); r.u(6); r.u(3)
    if r.u(1) and r.u(1):
        for _ in range(6):
            if r.u(1):
                r.u(7)
    r.u(8)
    for _ in range(3):
        if r.u(1):
            r.u(5)
    assert r.u(1) == 0, 'segmentation in the lossless keyframe'
    mn, mx = tile_log2((width + 7) >> 3)
    for _ in range(mx - mn):
        if not r.u(1):
            break
    if r.u(1):
        r.u(1)
    r.u(16)
    end = r.p
    bits = all_bits(kf[:(end + 7) // 8])[:end]
    bits[rfc_at] = 0
    o = BW()
    if as_key:
        bits[6] = 0
        o.bits(bits)
    else:
        o.u(2, 2); o.u(0, 2); o.u(0, 1); o.u(1, 1); o.u(0, 1); o.u(0, 1); o.u(1, 1); o.u(3, 2)
        o.u(0x498342, 24); o.u(refresh, 8)
        o.bits(bits[size_at:])
    return o.bytes() + kf[(end + 7) // 8:]


def inter_to_hidden(f, hdr_bits, refresh, ref_slot):
    """Rewrite the second frame of a two-frame lossless error-resilient libvpx encode (a shown
    inter frame): hidden, refreshing `refresh`, all three references on slot `ref_slot` (which
    holds the first frame's picture). An inter frame's header has no colour fields, so the hidden
    keyframe's colour space and range stay in effect (an intra-only frame of profile 0 would set
    BT.601). hdr_bits: the exact length of the uncompressed header (vp9hdr 'hdr_bits')."""
    r = BR(f)
    assert r.u(2) == 2 and r.u(2) == 0 and r.u(1) == 0, 'not a profile-0 frame'
    assert r.u(1) == 1 and r.u(1) == 1 and r.u(1) == 1, 'not a shown error-resilient inter frame'
    bits = all_bits(f[:(hdr_bits + 7) // 8])[:hdr_bits]
    o = BW()
    o.u(2, 2); o.u(0, 2); o.u(0, 1); o.u(1, 1); o.u(0, 1); o.u(1, 1)  # inter, hidden, error resilient
    o.u(0, 1)  # intra_only (read because the frame is hidden; no reset_frame_context when error resilient)
    o.u(refresh, 8)
    for i in range(3):
        o.u(ref_slot, 3); o.u(bits[16 + 4 * i + 3], 1)  # the sign bias stays
    o.bits(bits[28:])
    return o.bytes() + f[(hdr_bits + 7) // 8:]


def state_frame(w, h, k, target, default, lfref, lfmode):
    """Hidden inter frame that sets probability context k to `target` and the loop-filter deltas."""
    T, D = target, default
    if T[O_UV:O_UV + 90] != D[O_UV:O_UV + 90]:
        raise Refuse('uv-mode probabilities differ from the defaults (no update syntax; needs an adapting frame)')
    c = Bool()
    c.lit(3, 2); c.lit(1, 1)  # TX_MODE_SELECT
    for o in list(range(O_TX8, O_TX8 + 2)) + list(range(O_TX16, O_TX16 + 4)) + list(range(O_TX32, O_TX32 + 6)):
        diff_update(c, D[o], T[o])
    for tx in range(4):
        offs = [O_COEF + ((((tx * 2 + i) * 2 + j) * 6 + kk) * 6 + l) * 3 + m
                for i in range(2) for j in range(2) for kk in range(6) for l in range(3 if kk == 0 else 6) for m in range(3)]
        if any(T[o] != D[o] for o in offs):
            c.lit(1, 1)
            for o in offs:
                diff_update(c, D[o], T[o])
        else:
            c.lit(0, 1)
    for o in (list(range(O_SKIP, O_SKIP + 3)) + list(range(O_INTERMODE, O_INTERMODE + 21)) +
              list(range(O_INTERP, O_INTERP + 8)) + list(range(O_INTRAINTER, O_INTRAINTER + 4))):
        diff_update(c, D[o], T[o])
    c.lit(1, 1); c.lit(1, 1)  # REFERENCE_MODE_SELECT
    for o in (list(range(O_COMPINTER, O_COMPINTER + 5)) + list(range(O_SINGLEREF, O_SINGLEREF + 10)) +
              list(range(O_COMPREF, O_COMPREF + 5)) + list(range(O_Y, O_Y + 36)) + list(range(O_PART, O_PART + 48))):
        diff_update(c, D[o], T[o])

    def mv(o):
        if T[o] == D[o]:
            c.w(0, 252)
        elif T[o] & 1:
            c.w(1, 252); c.lit(T[o] >> 1, 7)
        else:
            raise Refuse('an even MV probability differs from the default (needs an adapting frame)')
    for o in range(O_MVJ, O_MVJ + 3):
        mv(o)
    for i in range(2):
        for o in range(O_MVC + 33 * i, O_MVC + 33 * i + 22):
            mv(o)
    for i in range(2):
        for o in range(O_MVC + 33 * i + 22, O_MVC + 33 * i + 31):
            mv(o)
    for i in range(2):
        mv(O_MVC + 33 * i + 31); mv(O_MVC + 33 * i + 32)
    comp = c.done()

    # tile data: every block PARTITION_NONE at the largest size that fits, filter EIGHTTAP
    mi_cols, mi_rows = (w + 7) >> 3, (h + 7) >> 3
    t = Bool()
    A, L = [0] * (mi_cols + 16), [0] * 8
    PCL = [(15, 15), (15, 14), (14, 15), (14, 14), (14, 12), (12, 14), (12, 12), (12, 8), (8, 12), (8, 8), (8, 0), (0, 8), (0, 0)]

    def dp(r, cc, l2):
        if r >= mi_rows or cc >= mi_cols:
            return
        n = 1 << l2
        hbs = n >> 1
        hr, hc = (r + hbs) < mi_rows, (cc + hbs) < mi_cols
        ctx = (((L[r & 7] >> l2) & 1) * 2 + ((A[cc] >> l2) & 1)) + l2 * 4
        p = T[O_PART + ctx * 3:O_PART + ctx * 3 + 3]
        if hr and hc:
            t.w(0, p[0]); sub = 3 * l2 + 3
        elif hc:
            t.w(0, p[1]); sub = 3 * l2 + 2
        elif hr:
            t.w(0, p[2]); sub = 3 * l2 + 1
        else:
            for dr, dc in ((0, 0), (0, hbs), (hbs, 0), (hbs, hbs)):
                dp(r + dr, cc + dc, l2 - 1)
            return
        t.w(0, T[O_INTERP + (3 if (r == 0 and cc == 0) else 0) * 2])  # the block: filter EIGHTTAP
        for i in range(n):
            A[cc + i] = PCL[sub][0]
            if (r & 7) + i < 8:
                L[(r & 7) + i] = PCL[sub][1]

    for r in range(0, mi_rows, 8):
        L[:] = [0] * 8
        for cc in range(0, mi_cols, 8):
            dp(r, cc, 3)
    tile = t.done()

    u = BW()
    u.u(2, 2); u.u(0, 2); u.u(0, 1); u.u(1, 1); u.u(0, 1); u.u(0, 1)  # inter, hidden, not error resilient
    u.u(0, 1); u.u(0, 2); u.u(0, 8)  # intra_only, reset_frame_context, refresh_frame_flags
    for i in range(3):
        u.u(0, 3); u.u(1 if i == 2 else 0, 1)  # all references slot 0; ALTREF sign bias 1 allows compound
    u.u(1, 1)  # size from the first reference
    u.u(0, 1)  # render size same
    u.u(1, 1)  # allow_high_precision_mv (to reach the hp probabilities)
    u.u(1, 1)  # interp filter switchable (to reach its probabilities)
    u.u(1, 1); u.u(1, 1); u.u(k, 2)  # refresh_frame_context, frame_parallel_decoding_mode, frame_context_idx
    u.u(0, 6); u.u(0, 3)  # loop filter level, sharpness
    u.u(1, 1); u.u(1, 1)  # deltas enabled, update
    for v in list(lfref) + list(lfmode):
        u.u(1, 1); u.u(abs(v), 6); u.u(1 if v < 0 else 0, 1)
    u.u(60, 8); u.u(0, 3)  # base_q_idx, no deltas
    u.u(1, 1); u.u(0, 1); u.u(1, 1); u.u(0, 1)  # segmentation on, no map update, data update, deltas
    for s in range(8):
        if s == 0:
            u.u(0, 1); u.u(0, 1); u.u(1, 1); u.u(1, 2); u.u(1, 1)  # ref feature = LAST, skip feature
        else:
            u.u(0, 4)
    mn, mx = tile_log2(mi_cols)
    if mn:
        raise Refuse('frame wider than one tile column allows')
    if mx > 0:
        u.u(0, 1)
    u.u(0, 1)
    u.u(len(comp), 16)
    return u.bytes() + comp + tile


# ---------------------------------------------------------------- the cut
def cut(pk, n, state, codec=None, plan_only=False, pre=None):
    """pk: the packets from a keyframe packet on (up to the next keyframe packet or the end); n: decode-order
    frame index in them; state: (recs, ctx(n, k) -> bytes or None, default) from vp9hdr.parse_stream over the
    same frames; codec: .slot_pictures(packets, count) -> the last `count` decoded pictures, .lossless(pictures,
    pair) -> one packet per picture (pair: error-resilient, for inter_to_hidden). plan_only: stop before any
    decode or encode (every refusal is known by then). The first packet is in the result."""
    if pre is None:  # pre: (frames, pkt_of, heads) when the caller plans many n over the same packets
        frames, pkt_of = [], []
        for i, p in enumerate(pk):
            for f in split_superframe(p):
                frames.append(f)
                pkt_of.append(i)
        heads = [parse_head(f) for f in frames]
    else:
        frames, pkt_of, heads = pre
    recs, cx, default = state
    if len(recs) != len(frames):
        raise Refuse('state has %d frames, the packets have %d' % (len(recs), len(frames)))
    R = recs[n]
    w, h = int(R['w']), int(R['h'])
    if n == 0 or recs[0]['key'] != '1':
        raise Refuse('n must be past the first keyframe')
    if R['show'] != '1' or R['existing'] == '1':
        raise Refuse('frame n is hidden or a show-existing frame')
    if R['key'] == '1':
        raise Refuse('frame n is a keyframe (plain copy)')
    if R['useprev'] == '1':
        raise Refuse('frame n uses the motion vectors of a SHOWN predecessor (a hidden frame cannot stand in for it)')
    if any(r['seg_en'] == '1' for r in recs):
        raise Refuse('segmentation is used between these keyframes (the segment map is not restored)')
    if any((r['w'], r['h']) != (R['w'], R['h']) for r in recs):
        raise Refuse('the frame size changes in this file')
    P = recs[n - 1]
    if R['fpar'] == '0' and R['errres'] == '0' and (P['key'] == '1' or P['existing'] == '1'):
        # vp9_adapt_coef_probs uses another update factor when last_frame_type == KEY_FRAME; the frame
        # before n in the output is the hidden inter state frame, so n would adapt differently
        raise Refuse('frame n adapts its tables and directly follows a keyframe (the adaptation rate depends on the predecessor being a keyframe)')

    # which slots and contexts are read before the next keyframe
    need_slots, written, need_ctx = set(), set(), set()
    for j in range(n, len(frames)):
        hj = heads[j]
        if hj['key']:
            break
        if hj['existing']:
            if hj['slot'] not in written:
                need_slots.add(hj['slot'])
            continue
        for s in hj['refs']:
            if s not in written:
                need_slots.add(s)
        for s in range(8):
            if hj['refresh'] >> s & 1:
                written.add(s)
        if not (hj['errres'] or (hj['intra_only'] and hj['reset'] >= 2)):
            need_ctx.add(int(recs[j]['ctxidx']))
    slots = [x.split(':') for x in P['slots'].rstrip(',').split(',')]
    groups = {}
    for s in sorted(need_slots):
        groups.setdefault(slots[s][1], []).append(s)
    if not groups:
        groups[slots[0][1]] = [0]
    contents = list(groups.items())
    for k in sorted(need_ctx):
        if cx(n - 1, k) is None:
            raise Refuse('probability context %d is not known from the headers (an adapting frame was saved into it)' % k)
    ctxs = sorted(set([0] + [k for k in need_ctx if cx(n - 1, k)[:2039] != default[:2039]]))
    if len(contents) + len(ctxs) + 1 > 8:
        raise Refuse('%d hidden frames do not fit one superframe' % (len(contents) + len(ctxs)))

    lfref = [int(x) for x in P['lfref'].split(',')]
    lfmode = [int(x) for x in P['lfmode'].split(',')]
    statef = []
    for k in ([] if os.environ.get('VP9CUT_NO_STATE') else ctxs):  # the env var is the negative control (a check aid)
        statef.append(state_frame(w, h, k, cx(n - 1, k) or default, default, lfref, lfmode))
    if plan_only:
        return {'n': n, 'slot_contents': len(contents), 'contexts': ctxs}

    # slot pixels: the packets before frame n's, then the hidden frames in front of n in its own packet with one
    # show-existing frame per content (a show-existing frame refreshes nothing, so one after another is safe)
    pn = pkt_of[n]
    lead = frames[pkt_of.index(pn):n]
    shows = [bytes([0x88 | g[1][0]]) for g in contents]
    probe = pk[:pn] + [make_superframe(lead + shows[:1]) if lead else shows[0]] + shows[1:]
    pics = codec.slot_pictures(probe, len(contents))
    import vp9hdr
    hidden = [kf_to_hidden(split_superframe(codec.lossless(pics[:1], False)[0])[0], 255, True)]
    keep = contents[0][1][0]  # no later hidden frame writes this slot: it keeps the keyframe's picture
    for i in range(1, len(contents)):
        f = split_superframe(codec.lossless([pics[0], pics[i]], True)[1])[0]
        hb = vp9hdr.parse_uncompressed(f, [(w, h)] * 8, {'w': w, 'h': h, 'lfref': [1, 0, -1, -1], 'lfmode': [0, 0]})
        if hb['key'] or hb['intra_only'] or not hb['errres'] or not hb['show']:
            raise Refuse('the encoder did not give a shown error-resilient inter frame for a slot picture')
        hidden.append(inter_to_hidden(f, hb['hdr_bits'], sum(1 << s for s in contents[i][1]), keep))
    hidden += statef
    first = make_superframe(hidden + [frames[n]])
    return {'first': first, 'next_pkt': pn + 1, 'n': n, 'hidden_frames': len(hidden), 'slot_contents': len(contents),
            'contexts': ctxs, 'first_packet_bytes': len(first), 'source_frame_bytes': len(frames[n])}
