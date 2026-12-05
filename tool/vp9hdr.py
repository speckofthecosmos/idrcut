#!/usr/bin/env python3
"""idrcut VP9 design prototype: the decoder state a cut needs, from the frame HEADERS only.

Parses every frame's uncompressed header and compressed header (profile 0) and tracks, without
decoding a tile: which frame wrote each reference slot, the loop-filter deltas, whether the frame
uses the previous frame's motion vectors, and the four probability contexts. A context is known
as long as no frame that ADAPTS (error_resilient_mode = 0 and frame_parallel_decoding_mode = 0)
has been saved into it since its last reset; after that it is None ("needs symbol counts").

parse_stream(frames, default) gives one record per frame for vp9cut.py. Tool copy of
spikes/vp9/vp9hdr.py (the checked prototype): the comparison with the patched-libvpx dump stays
there; added here: 'hdr_bits' (the uncompressed header's exact end) and the render size.
"""
import os

CTX = 2044
O_Y, O_UV, O_PART, O_COEF, O_INTERP, O_INTERMODE, O_INTRAINTER = 0, 36, 126, 174, 1902, 1910, 1931
O_COMPINTER, O_SINGLEREF, O_COMPREF, O_TX32, O_TX16, O_TX8, O_SKIP, O_MVJ, O_MVC = 1935, 1940, 1950, 1955, 1961, 1965, 1967, 1970, 1973
INV_MAP = [7, 20, 33, 46, 59, 72, 85, 98, 111, 124, 137, 150, 163, 176, 189, 202, 215, 228, 241, 254]
INV_MAP += [v for v in range(1, 254) if v not in INV_MAP] + [253]
DEFAULT_CTX = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'default_ctx.bin')


class Unsupported(Exception):
    pass


class BR:
    def __init__(self, d):
        self.d, self.p = d, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def su(self, n):
        v = self.u(n)
        return -v if self.u(1) else v


class BoolDec:
    """VP9 specification 9.2 (the boolean decoder), bit by bit; the headers are small."""

    def __init__(self, d):
        self.d, self.p, self.v, self.r = d, 8, d[0] if d else 0, 255
        self.b(128)

    def b(self, prob):
        split = 1 + (((self.r - 1) * prob) >> 8)
        if self.v < split:
            self.r, bit = split, 0
        else:
            self.r -= split
            self.v -= split
            bit = 1
        while self.r < 128:
            nb = (self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1 if (self.p >> 3) < len(self.d) else 0
            self.p += 1
            self.v = (self.v << 1) | nb
            self.r <<= 1
        return bit

    def lit(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | self.b(128)
        return v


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


def tile_log2(mi_cols):
    sb = (mi_cols + 7) >> 3
    mn = 0
    while (64 << mn) < sb:
        mn += 1
    mx = 1
    while (sb >> mx) >= 4:
        mx += 1
    return mn, mx - 1


def parse_uncompressed(f, slot_size, st):
    """One frame's uncompressed header. slot_size: (w, h) per slot; st: the running decoder state
    (dict: w, h, lfref, lfmode). Returns the header fields; 'hdr_bytes' is where the compressed
    header starts, 'comp_size' its length."""
    r = BR(f)
    h = {'existing': 0, 'key': 0, 'intra_only': 0, 'refs': [], 'bias': [0, 0, 0], 'refresh': 0, 'errres': 0, 'show': 1,
         'reset': 0, 'seg_en': 0, 'lossless': 0, 'refresh_ctx': 0, 'fpar': 1, 'ctxidx': 0, 'hp': 0, 'switchable': 0}
    if r.u(2) != 2:
        raise Unsupported('bad frame marker')
    if r.u(1) | (r.u(1) << 1):
        raise Unsupported('profile is not 0')
    if r.u(1):
        h['existing'] = 1
        h['slot'] = r.u(3)
        h['w'], h['h'] = st['w'], st['h']
        return h
    h['key'] = 1 - r.u(1)
    h['show'] = r.u(1)
    h['errres'] = r.u(1)

    def size():
        w = r.u(16) + 1
        hh = r.u(16) + 1
        return w, hh

    def render():
        if r.u(1):
            rw, rh = r.u(16) + 1, r.u(16) + 1
            h['render'] = (rw, rh)

    if h['key']:
        if r.u(24) != 0x498342:
            raise Unsupported('bad sync code')
        h['color_space'] = r.u(3)
        if h['color_space'] == 7:
            raise Unsupported('sRGB in profile 0')
        h['color_range'] = r.u(1)
        h['w'], h['h'] = size()
        render()
        h['refresh'] = 255
    else:
        h['intra_only'] = 0 if h['show'] else r.u(1)
        h['reset'] = 0 if h['errres'] else r.u(2)
        if h['intra_only']:
            if r.u(24) != 0x498342:
                raise Unsupported('bad sync code')
            h['refresh'] = r.u(8)
            h['w'], h['h'] = size()
            render()
        else:
            h['refresh'] = r.u(8)
            for i in range(3):
                h['refs'].append(r.u(3))
                h['bias'][i] = r.u(1)
            for i in range(3):
                if r.u(1):
                    h['w'], h['h'] = slot_size[h['refs'][i]]
                    break
            else:
                h['w'], h['h'] = size()
            render()
            h['hp'] = r.u(1)
            h['switchable'] = r.u(1)
            if not h['switchable']:
                r.u(2)
    if not h['errres']:
        h['refresh_ctx'] = r.u(1)
        h['fpar'] = r.u(1)
    h['ctxidx_coded'] = r.u(2)
    intra = h['key'] or h['intra_only']
    if intra or h['errres']:  # vp9_setup_past_independence: default loop-filter deltas, context index 0
        st['lfref'], st['lfmode'] = [1, 0, -1, -1], [0, 0]
    h['ctxidx'] = 0 if (intra or h['errres']) else h['ctxidx_coded']
    r.u(6); r.u(3)
    if r.u(1) and r.u(1):
        for i in range(4):
            if r.u(1):
                st['lfref'][i] = r.su(6)
        for i in range(2):
            if r.u(1):
                st['lfmode'][i] = r.su(6)
    q = r.u(8)
    dq = [r.su(4) if r.u(1) else 0 for _ in range(3)]
    h['lossless'] = int(q == 0 and dq == [0, 0, 0])
    h['seg_en'] = r.u(1)
    if h['seg_en']:
        if r.u(1):
            for _ in range(7):
                if r.u(1):
                    r.u(8)
            if r.u(1):
                for _ in range(3):
                    if r.u(1):
                        r.u(8)
        if r.u(1):
            r.u(1)
            for _ in range(8):
                for bits, signed in ((8, 1), (6, 1), (2, 0), (0, 0)):
                    if r.u(1):
                        r.u(bits)
                        if signed:
                            r.u(1)
    mn, mx = tile_log2((h['w'] + 7) >> 3)
    for _ in range(mx - mn):
        if not r.u(1):
            break
    if r.u(1):
        r.u(1)
    h['comp_size'] = r.u(16)
    h['hdr_bits'] = r.p
    h['hdr_bytes'] = (r.p + 7) >> 3
    st['w'], st['h'] = h['w'], h['h']
    return h


def apply_compressed(data, h, fc):
    """Read the compressed header (libvpx read_compressed_header) and apply its deltas to the
    2044-byte context `fc` (a bytearray, or None when the context is not known: the syntax is
    still read, the values are not needed to read it)."""
    r = BoolDec(data)
    P = fc if fc is not None else bytearray(b'\x80' * CTX)

    def diff(o):
        if r.b(252):
            if not r.b(128):
                d = r.lit(4)
            elif not r.b(128):
                d = r.lit(4) + 16
            elif not r.b(128):
                d = r.lit(5) + 32
            else:
                v = r.lit(7)
                d = 64 + (v if v < 65 else (v << 1) - 65 + r.b(128))
            if d > 253:
                raise Unsupported('delta index out of range')
            P[o] = inv_remap(d, P[o])

    def mv(o):
        if r.b(252):
            P[o] = (r.lit(7) << 1) | 1

    tx_mode = 0
    if not h['lossless']:
        tx_mode = r.lit(2)
        if tx_mode == 3:
            tx_mode += r.b(128)
    if tx_mode == 4:
        for o in list(range(O_TX8, O_TX8 + 2)) + list(range(O_TX16, O_TX16 + 4)) + list(range(O_TX32, O_TX32 + 6)):
            diff(o)
    for tx in range(min(tx_mode, 3) + 1):
        if r.b(128):
            for i in range(2):
                for j in range(2):
                    for k in range(6):
                        for l in range(3 if k == 0 else 6):
                            for m in range(3):
                                diff(O_COEF + ((((tx * 2 + i) * 2 + j) * 6 + k) * 6 + l) * 3 + m)
    for o in range(O_SKIP, O_SKIP + 3):
        diff(o)
    if not (h['key'] or h['intra_only']):
        for o in range(O_INTERMODE, O_INTERMODE + 21):
            diff(o)
        if h['switchable']:
            for o in range(O_INTERP, O_INTERP + 8):
                diff(o)
        for o in range(O_INTRAINTER, O_INTRAINTER + 4):
            diff(o)
        mode = 0  # single
        if h['bias'][1] != h['bias'][0] or h['bias'][2] != h['bias'][0]:
            if r.b(128):
                mode = 2 if r.b(128) else 1  # select, else compound only
        if mode == 2:
            for o in range(O_COMPINTER, O_COMPINTER + 5):
                diff(o)
        if mode != 1:
            for o in range(O_SINGLEREF, O_SINGLEREF + 10):
                diff(o)
        if mode != 0:
            for o in range(O_COMPREF, O_COMPREF + 5):
                diff(o)
        for o in range(O_Y, O_Y + 36):
            diff(o)
        for o in range(O_PART, O_PART + 48):
            diff(o)
        for o in range(O_MVJ, O_MVJ + 3):
            mv(o)
        for i in range(2):
            for o in range(O_MVC + 33 * i, O_MVC + 33 * i + 22):
                mv(o)
        for i in range(2):
            for o in range(O_MVC + 33 * i + 22, O_MVC + 33 * i + 31):
                mv(o)
        if h['hp']:
            for i in range(2):
                mv(O_MVC + 33 * i + 31); mv(O_MVC + 33 * i + 32)
    return fc


def parse_stream(frames, default=None):
    """frames: every frame in decode order (superframes already split). Returns (recs, ctxs):
    recs[n] has the dump's fields as strings; ctxs[n][k] is context k AFTER frame n (bytes) or
    None when it cannot be known without symbol counts."""
    default = default or open(DEFAULT_CTX, 'rb').read()
    st = {'w': 0, 'h': 0, 'lfref': [1, 0, -1, -1], 'lfmode': [0, 0]}
    slot_size, writer = [(0, 0)] * 8, [-1] * 8
    ctx = [default] * 4
    last = {'w': 0, 'h': 0, 'intra_only': 0, 'show': 0, 'key': 0}
    recs, ctxs = [], []
    for n, f in enumerate(frames):
        h = parse_uncompressed(f, slot_size, st)
        if h.get('render', (h['w'], h['h'])) != (h['w'], h['h']):
            raise Unsupported('render size differs from frame size')
        useprev = 0
        if not h['existing']:
            useprev = int(not h['errres'] and (h['w'], h['h']) == (last['w'], last['h']) and not last['intra_only']
                          and last['show'] and not last['key'])
            if h['key'] or h['errres'] or (h['intra_only'] and h['reset'] == 3):
                ctx = [default] * 4
            elif h['intra_only'] and h['reset'] == 2:
                ctx = list(ctx)
                ctx[h['ctxidx_coded']] = default
            base = ctx[h['ctxidx']]
            fc = apply_compressed(f[h['hdr_bytes']:h['hdr_bytes'] + h['comp_size']], h, bytearray(base) if base is not None else None)
            h['adapts'] = int(not h['errres'] and not h['fpar'])
            if h['adapts']:
                fc = None
            if h['refresh_ctx']:
                ctx = list(ctx)
                ctx[h['ctxidx']] = bytes(fc) if fc is not None else None
            for s in range(8):
                if h['refresh'] >> s & 1:
                    slot_size[s], writer[s] = (h['w'], h['h']), n
            last = {'w': h['w'], 'h': h['h'], 'intra_only': h['intra_only'], 'show': h['show'], 'key': h['key']}
        else:
            h['adapts'] = 0
        rec = {k: str(h[k]) for k in ('existing', 'show', 'key', 'intra_only', 'errres', 'ctxidx', 'refresh_ctx', 'fpar',
                                       'refresh', 'w', 'h', 'seg_en', 'adapts', 'lossless')}
        rec.update(n=str(n), useprev=str(useprev), lfref=','.join(map(str, st['lfref'])), lfmode=','.join(map(str, st['lfmode'])),
                   slots=''.join('%d:f%d,' % (writer[s], writer[s]) for s in range(8)))
        if h['key']:
            rec.update(color_space=str(h['color_space']), color_range=str(h['color_range']))
        recs.append(rec)
        ctxs.append(list(ctx))
    return recs, ctxs
