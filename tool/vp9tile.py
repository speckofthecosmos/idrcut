"""idrcut VP9 mode: a pure-Python parse of VP9 tile data (profile 0, 8-bit 4:2:0), no compiled helper.

Tool copy of spikes/vp9/crafted/tileparse.py (crafted-parse phase, checked equal to the patched libvpx path on 445
of 445 frames). Changed for the tool: the tables file is vp9tables.json beside this file; Frame takes zero=True
(the negative control, VP9CUT_NO_STATE): every inter block of the crafted frame re-coded as ZEROMV on its labels.

It reads every bool of every tile, in the order and with the probabilities libvpx v1.15.2's decoder reads them
(vp9_decodeframe.c decode_partition / decode_block, vp9_decodemv.c, vp9_detokenize.c), keeping only what the next
symbol's context needs: partition, skip, intra/inter, tx size, reference labels, inter modes, interpolation filter,
intra modes, motion vectors with dec_find_mv_refs' candidate lists (previous-frame vectors included), and every
coefficient token with its context, band and scan. No picture is reconstructed (the tokens' values are not needed).

For the crafted frame (craft=True) it writes the same per-tile (probability, bit) log as the patched libvpx decoder
(craft.patch): every bool as read, except that the inter-mode and vector symbols are replaced by the ones re-coded
against candidate lists built with use_prev_frame_mvs 0 (the patch's rules, ported line for line), and the same 8
stats. Frames before N are parsed (craft=False) only for the vector field frame N reads.

Refused (Unsupported): segmentation enabled, intra-only frames, an adapting frame in the chain (its saved context
would need symbol counts), and, in the crafted frame N only, a compound block when refuse_compound is set.
Tables: vp9tables.json (the spike's tables.json), extracted from libvpx's own source by gen_tables.py. Frame contexts: tool/vp9hdr.py's
parse of the headers on tool/default_ctx.bin."""
import json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vp9hdr  # noqa: E402
from vp9hdr import (O_Y, O_UV, O_PART, O_COEF, O_INTERP, O_INTERMODE, O_INTRAINTER, O_COMPINTER, O_SINGLEREF,  # noqa: E402
                    O_COMPREF, O_TX32, O_TX16, O_TX8, O_SKIP, O_MVJ, O_MVC, Unsupported)

T = json.load(open(os.path.join(HERE, 'vp9tables.json')))
PARETO = T['vp9_pareto8_full']
BAND4, BAND8 = T['vp9_coefband_trans_4x4'], T['vp9_coefband_trans_8x8plus']
CAT = [None, T['vp9_cat1_prob'], T['vp9_cat2_prob'], T['vp9_cat3_prob'], T['vp9_cat4_prob'], T['vp9_cat5_prob'], T['vp9_cat6_prob']]
SCANS = [[(T[n], T[n + '_neighbors']) for n in row] for row in T['scan_orders']]
MAXTX, UVTX = T['max_txsize_lookup'], T['uv_txsize_lookup']
N8W, N8H = T['num_8x8_blocks_wide_lookup'], T['num_8x8_blocks_high_lookup']
SIZE_GROUP, SUBSIZE, TXBIG = T['size_group_lookup'], T['subsize_lookup'], T['tx_mode_to_biggest_tx_size']
PCTX = T['partition_context_lookup']
INTRA_TX = T['intra_mode_to_tx_type_lookup']
NORM = [0] + [8 - r.bit_length() for r in range(1, 256)]

# libvpx enums
NEARESTMV, NEARMV, ZEROMV, NEWMV = 10, 11, 12, 13
INTRA, LAST, GOLDEN, ALTREF = 0, 1, 2, 3
BLOCK_8X8, BLOCK_64X64 = 3, 12
# trees (vp9_entropymode.c, vp9_entropymv.c, vp9_entropy.c), leaves are -value
INTER_MODE_TREE = [-2, 2, 0, 4, -1, -3]          # leaves: INTER_OFFSET(ZEROMV)=2, NEARESTMV=0, NEARMV=1, NEWMV=3
INTRA_MODE_TREE = [0, 2, -9, 4, -1, 6, 8, 12, -2, 10, -4, -5, -3, 14, -8, 16, -6, -7]
PARTITION_TREE = [0, 2, -1, 4, -2, -3]
INTERP_TREE = [0, 2, -1, -2]
MV_JOINT_TREE = [0, 2, -1, 4, -2, -3]
MV_CLASS_TREE = [0, 2, -1, 4, 6, 8, -2, -3, 10, 12, -4, -5, -6, 14, 16, 18, -7, -8, -9, -10]
MV_FP_TREE = [0, 2, -1, 4, -2, -3]
MODE_2_COUNTER = [9] * 10 + [0, 0, 3, 1]
COUNTER_TO_CONTEXT = [2, 3, 4, 1, 3, 9, 0, 9, 9, 5, 5, 9, 5, 9, 9, 9, 9, 9, 6]
MV_REF_BLOCKS = [
    [(-1, 0), (0, -1), (-1, -1), (-2, 0), (0, -2), (-2, -1), (-1, -2), (-2, -2)],
    [(-1, 0), (0, -1), (-1, -1), (-2, 0), (0, -2), (-2, -1), (-1, -2), (-2, -2)],
    [(-1, 0), (0, -1), (-1, -1), (-2, 0), (0, -2), (-2, -1), (-1, -2), (-2, -2)],
    [(-1, 0), (0, -1), (-1, -1), (-2, 0), (0, -2), (-2, -1), (-1, -2), (-2, -2)],
    [(0, -1), (-1, 0), (1, -1), (-1, -1), (0, -2), (-2, 0), (-2, -1), (-1, -2)],
    [(-1, 0), (0, -1), (-1, 1), (-1, -1), (-2, 0), (0, -2), (-1, -2), (-2, -1)],
    [(-1, 0), (0, -1), (-1, 1), (1, -1), (-1, -1), (-3, 0), (0, -3), (-3, -3)],
    [(0, -1), (-1, 0), (2, -1), (-1, -1), (-1, 1), (0, -3), (-3, 0), (-3, -3)],
    [(-1, 0), (0, -1), (-1, 2), (-1, -1), (1, -1), (-3, 0), (0, -3), (-3, -3)],
    [(-1, 1), (1, -1), (-1, 2), (2, -1), (-1, -1), (-3, 0), (0, -3), (-3, -3)],
    [(0, -1), (-1, 0), (4, -1), (-1, 2), (-1, -1), (0, -3), (-3, 0), (2, -1)],
    [(-1, 0), (0, -1), (-1, 4), (2, -1), (-1, -1), (-3, 0), (0, -3), (-1, 2)],
    [(-1, 3), (3, -1), (-1, 4), (4, -1), (-1, -1), (-1, 0), (0, -1), (-1, 6)]]
IDX_N_COLUMN_TO_SUBBLOCK = [[1, 2], [1, 3], [3, 2], [3, 3]]
MV_BORDER = 16 << 3
Z = (0, 0)


class BoolR:
    """libvpx's bool decoder (vpx_dsp/bitreader.h), with the patch's log: (prob, bit) per bool unless suppressed."""

    def __init__(self, d, log):
        self.d, self.p, self.r, self.n, self.v = d, 0, 255, -8, 0
        self.L, self.supp = log, False
        self.b(128)  # marker bit (vpx_reader_init), logged as libvpx logs it

    def b(self, prob):
        if self.n < 0:
            chunk = self.d[self.p:self.p + 8]
            self.p += 8
            self.v = (self.v << 64) | int.from_bytes(chunk.ljust(8, b'\0'), 'big')
            self.n += 64
        split = 1 + (((self.r - 1) * prob) >> 8)
        bs = split << self.n
        if self.v >= bs:
            self.r -= split
            self.v -= bs
            bit = 1
        else:
            self.r = split
            bit = 0
        s = NORM[self.r]
        self.r <<= s
        self.n -= s
        if self.L is not None and not self.supp:
            self.L.append(prob)
            self.L.append(bit)
        return bit

    def tree(self, tree, P, o):
        i = 0
        while True:
            i = tree[i + self.b(P[o + (i >> 1)])]
            if i <= 0:
                return -i


def tree_path(tree, v, i=0, acc=()):
    for b in (0, 1):
        c = tree[i + b]
        if c <= 0:
            if -c == v:
                return acc + ((i >> 1, b),)
        else:
            r = tree_path(tree, v, c, acc + ((i >> 1, b),))
            if r:
                return r
    return None


PATHS = {id(t): {v: tree_path(t, v) for v in range(11)} for t in (INTER_MODE_TREE, MV_JOINT_TREE, MV_CLASS_TREE, MV_FP_TREE)}


class MI:
    __slots__ = ('sb', 'mode', 'craft_mode', 'uv_mode', 'tx', 'skip', 'ref0', 'ref1', 'mv', 'bmv', 'bmode', 'filt')

    def __init__(self, sb):
        self.sb = sb
        self.bmv = None
        self.bmode = None

    def inter(self):
        return self.ref0 > INTRA

    def second(self):
        return self.ref1 > INTRA


INTRA_MI = MI(BLOCK_64X64)
INTRA_MI.ref0, INTRA_MI.ref1, INTRA_MI.mv = INTRA, -1, [Z, Z]


def use_mv_hp(mv):
    return (abs(mv[0]) >> 3) < 8 and (abs(mv[1]) >> 3) < 8


def lower(mv, allow_hp):
    if allow_hp and use_mv_hp(mv):
        return mv
    r, c = mv
    if r & 1:
        r += -1 if r > 0 else 1
    if c & 1:
        c += -1 if c > 0 else 1
    return (r, c)


def mv_class(z):
    c = 10 if z >= 2 * 4096 else max((z >> 3).bit_length() - 1, 0)
    return c, z - (0 if c == 0 else 2 << (c + 2))


class Frame:
    """One frame's parse. hdr: the header dict (headers() below); prev: the previous decoded frame's grid or None."""

    def __init__(self, data, hdr, prev, craft=False, refuse_compound=False, zero=False):
        self.h, self.P = hdr, hdr['fc']
        self.prev = prev if hdr['useprev'] else None
        self.craft, self.refuse_compound, self.zero = craft, refuse_compound, zero
        self.mi_cols, self.mi_rows = (hdr['w'] + 7) >> 3, (hdr['h'] + 7) >> 3
        self.grid = [None] * (self.mi_cols * self.mi_rows)
        self.bias = [0] + list(hdr['bias'])
        self.stats = [0] * 8
        self.logs = []
        self.allow_hp = hdr['hp']
        b = self.bias
        if b[LAST] == b[GOLDEN]:
            self.fixed, self.var = ALTREF, (LAST, GOLDEN)
        elif b[LAST] == b[ALTREF]:
            self.fixed, self.var = GOLDEN, (LAST, ALTREF)
        else:
            self.fixed, self.var = LAST, (GOLDEN, ALTREF)
        self.parse(data)

    # ---- tiles -------------------------------------------------------------------------------------------------
    def parse(self, data):
        h = self.h
        sb_cols, sb_rows = (self.mi_cols + 7) >> 3, (self.mi_rows + 7) >> 3
        tc, tr = 1 << h['log2_tile_cols'], 1 << h['log2_tile_rows']
        p = h['hdr_bytes'] + h['comp_size']
        self.hdr_len = p
        bufs = []
        for r in range(tr):
            for c in range(tc):
                last = r == tr - 1 and c == tc - 1
                if last:
                    n = len(data) - p
                else:
                    n = int.from_bytes(data[p:p + 4], 'big')
                    p += 4
                bufs.append((r, c, data[p:p + n]))
                p += n
        aligned = sb_cols * 8
        self.above = [bytearray(aligned * 2 + 16), bytearray(aligned + 16), bytearray(aligned + 16)]
        self.above_seg = bytearray(aligned + 8)
        for r, c, buf in bufs:
            self.row0 = min(((r * sb_rows) >> h['log2_tile_rows']) << 3, self.mi_rows)
            self.row1 = min((((r + 1) * sb_rows) >> h['log2_tile_rows']) << 3, self.mi_rows)
            self.col0 = min(((c * sb_cols) >> h['log2_tile_cols']) << 3, self.mi_cols)
            self.col1 = min((((c + 1) * sb_cols) >> h['log2_tile_cols']) << 3, self.mi_cols)
            log = [] if self.craft else None
            self.R = BoolR(buf, log)
            for mi_row in range(self.row0, self.row1, 8):
                self.left = [bytearray(16), bytearray(8), bytearray(8)]
                self.left_seg = bytearray(8)
                for mi_col in range(self.col0, self.col1, 8):
                    self.partition(mi_row, mi_col, BLOCK_64X64, 4)
            if self.craft:
                self.logs.append(log)

    def partition(self, mi_row, mi_col, bsize, n4l2):
        if mi_row >= self.mi_rows or mi_col >= self.mi_cols:
            return
        n8l2 = n4l2 - 1
        num8 = 1 << n8l2
        hbs = num8 >> 1
        has_rows, has_cols = mi_row + hbs < self.mi_rows, mi_col + hbs < self.mi_cols
        above = (self.above_seg[mi_col] >> n8l2) & 1
        left = (self.left_seg[mi_row & 7] >> n8l2) & 1
        o = O_PART + ((left * 2 + above) + n8l2 * 4) * 3
        R, P = self.R, self.P
        if has_rows and has_cols:
            part = R.tree(PARTITION_TREE, P, o)
        elif has_cols:
            part = 3 if R.b(P[o + 1]) else 1
        elif has_rows:
            part = 3 if R.b(P[o + 2]) else 2
        else:
            part = 3
        sub = SUBSIZE[part * 13 + bsize]
        if not hbs:
            self.bwl = 1 >> (1 if part & 2 else 0)
            self.bhl = 1 >> (1 if part & 1 else 0)
            self.block(mi_row, mi_col, sub, 1, 1)
        elif part == 0:
            self.block(mi_row, mi_col, sub, n4l2, n4l2)
        elif part == 1:
            self.block(mi_row, mi_col, sub, n4l2, n8l2)
            if has_rows:
                self.block(mi_row + hbs, mi_col, sub, n4l2, n8l2)
        elif part == 2:
            self.block(mi_row, mi_col, sub, n8l2, n4l2)
            if has_cols:
                self.block(mi_row, mi_col + hbs, sub, n8l2, n4l2)
        else:
            self.partition(mi_row, mi_col, sub, n8l2)
            self.partition(mi_row, mi_col + hbs, sub, n8l2)
            self.partition(mi_row + hbs, mi_col, sub, n8l2)
            self.partition(mi_row + hbs, mi_col + hbs, sub, n8l2)
        if bsize >= BLOCK_8X8 and (bsize == BLOCK_8X8 or part != 3):
            a, l = PCTX[2 * sub], PCTX[2 * sub + 1]
            for i in range(num8):
                self.above_seg[mi_col + i] = a
                self.left_seg[(mi_row & 7) + i] = l

    # ---- one block ---------------------------------------------------------------------------------------------
    def block(self, mi_row, mi_col, bsize, bwl, bhl):
        bw, bh = 1 << (bwl - 1), 1 << (bhl - 1)
        x_mis, y_mis = min(bw, self.mi_cols - mi_col), min(bh, self.mi_rows - mi_row)
        mi = MI(bsize)
        g, mc = self.grid, self.mi_cols
        for y in range(y_mis):
            base = (mi_row + y) * mc + mi_col
            for x in range(x_mis):
                g[base + x] = mi
        self.mi_row, self.mi_col, self.bw, self.bh = mi_row, mi_col, bw, bh
        self.above_mi = g[(mi_row - 1) * mc + mi_col] if mi_row > 0 else None
        self.left_mi = g[mi_row * mc + mi_col - 1] if mi_col > self.col0 else None
        self.to_top, self.to_left = -(mi_row * 64), -(mi_col * 64)
        self.to_bottom, self.to_right = (self.mi_rows - bh - mi_row) * 64, (self.mi_cols - bw - mi_col) * 64
        R, P = self.R, self.P
        am, lm = self.above_mi, self.left_mi
        # read_inter_frame_mode_info (segmentation refused, so segment 0 and no segment features)
        mi.skip = R.b(P[O_SKIP + (am.skip if am else 0) + (lm.skip if lm else 0)])
        if am and lm:
            ai, li = not am.inter(), not lm.inter()
            ctx = 3 if (ai and li) else int(ai or li)
        elif am or lm:
            ctx = 2 * int(not (am or lm).inter())
        else:
            ctx = 0
        inter = R.b(P[O_INTRAINTER + ctx])
        maxtx = MAXTX[bsize]
        if (not mi.skip or not inter) and self.h['tx_mode'] == 4 and bsize >= BLOCK_8X8:
            actx = am.tx if (am and not am.skip) else maxtx
            lctx = lm.tx if (lm and not lm.skip) else maxtx
            if not lm:
                lctx = actx
            if not am:
                actx = lctx
            c = int(actx + lctx > maxtx)
            o = (O_TX8 + c) if maxtx == 1 else (O_TX16 + 2 * c) if maxtx == 2 else (O_TX32 + 3 * c)
            tx = R.b(P[o])
            if tx and maxtx >= 2:
                tx += R.b(P[o + 1])
                if tx != 1 and maxtx >= 3:
                    tx += R.b(P[o + 2])
            mi.tx = tx
        else:
            mi.tx = min(maxtx, TXBIG[self.h['tx_mode']])
        if inter:
            self.inter_mode_info(mi, bsize)
        else:
            self.intra_mode_info(mi, bsize)
            mi.craft_mode = mi.mode
        # tokens (decode_block)
        n4w, n4h = bw << 1, bh << 1
        if mi.skip:
            for pl in range(3):
                ss = 1 if pl else 0
                ab = (mi_col * 2) >> ss
                lb = ((mi_row * 2) & 15) >> ss
                self.above[pl][ab:ab + (n4w >> ss)] = bytes(n4w >> ss)
                self.left[pl][lb:lb + (n4h >> ss)] = bytes(n4h >> ss)
        if not inter or not mi.skip:
            eobtotal = 0
            lossless = self.h['lossless']
            for pl in range(3):
                ss = 1 if pl else 0
                pw, ph = n4w >> ss, n4h >> ss
                maxw = pw + (0 if self.to_right >= 0 else self.to_right >> (5 + ss))
                maxh = ph + (0 if self.to_bottom >= 0 else self.to_bottom >> (5 + ss))
                xmw = 0 if self.to_right >= 0 else maxw
                xmh = 0 if self.to_bottom >= 0 else maxh
                tx = (0 if bsize < BLOCK_8X8 else UVTX[((bsize * 4 + mi.tx) * 2 + 1) * 2 + 1]) if pl else mi.tx
                step = 1 << tx
                A, L = self.above[pl], self.left[pl]
                ab, lb = (mi_col * 2) >> ss, ((mi_row * 2) & 15) >> ss
                for row in range(0, maxh, step):
                    for col in range(0, maxw, step):
                        if mi.skip:
                            continue  # intra block with skip: predicted, no tokens
                        if not inter and pl == 0 and not lossless:
                            mode = mi.bmode[(row << 1) + col] if bsize < BLOCK_8X8 else mi.mode
                            sc = SCANS[tx][INTRA_TX[mode]]
                        else:
                            sc = SCANS[tx][0]
                        a0, l0 = ab + col, lb + row
                        ctx = int(any(A[a0:a0 + step])) + int(any(L[l0:l0 + step]))
                        eob = self.coefs(tx, 1 if pl else 0, inter, ctx, sc)
                        e = 1 if eob > 0 else 0
                        na = step if not xmw or step + col <= xmw else xmw - col
                        nl = step if not xmh or step + row <= xmh else xmh - row
                        A[a0:a0 + step] = bytes([e]) * na + bytes(step - na)
                        L[l0:l0 + step] = bytes([e]) * nl + bytes(step - nl)
                        eobtotal += eob
            if inter and bsize >= BLOCK_8X8 and eobtotal == 0:
                mi.skip = 1

    def coefs(self, tx, ptype, ref, ctx, sc):
        scan, nb = sc
        R, P = self.R, self.P
        b = R.b
        base = O_COEF + ((tx * 2 + ptype) * 2 + ref) * 108
        max_eob = 16 << (tx << 1)
        band = BAND4 if tx == 0 else BAND8
        cache = self.cache if hasattr(self, 'cache') else bytearray(1024)
        self.cache = cache
        c = 0
        while c < max_eob:
            o = base + (band[c] * 6 + ctx) * 3
            if not b(P[o]):
                break
            while not b(P[o + 1]):
                cache[scan[c]] = 0
                c += 1
                if c >= max_eob:
                    return c
                ctx = (1 + cache[nb[2 * c]] + cache[nb[2 * c + 1]]) >> 1
                o = base + (band[c] * 6 + ctx) * 3
            if b(P[o + 2]):
                q = (P[o + 2] - 1) * 8
                if b(PARETO[q]):
                    if b(PARETO[q + 3]):
                        tok = 5
                        if b(PARETO[q + 5]):
                            cat = 6 if b(PARETO[q + 7]) else 5
                        else:
                            cat = 4 if b(PARETO[q + 6]) else 3
                    else:
                        tok = 4
                        cat = 2 if b(PARETO[q + 4]) else 1
                    for p in CAT[cat]:
                        b(p)
                else:
                    if b(PARETO[q + 1]):
                        tok = 3
                        b(PARETO[q + 2])
                    else:
                        tok = 2
            else:
                tok = 1
            b(128)
            cache[scan[c]] = tok
            c += 1
            ctx = (1 + cache[nb[2 * c]] + cache[nb[2 * c + 1]]) >> 1
        return c

    # ---- mode info ---------------------------------------------------------------------------------------------
    def intra_mode_info(self, mi, bsize):
        R, P = self.R, self.P
        mi.ref0, mi.ref1, mi.mv, mi.filt = INTRA, -1, [Z, Z], 3
        if bsize < BLOCK_8X8:
            bm = [0] * 4
            if bsize == 0:
                for i in range(4):
                    bm[i] = R.tree(INTRA_MODE_TREE, P, O_Y)
            elif bsize == 1:  # 4x8
                bm[0] = bm[2] = R.tree(INTRA_MODE_TREE, P, O_Y)
                bm[1] = bm[3] = R.tree(INTRA_MODE_TREE, P, O_Y)
            else:  # 8x4
                bm[0] = bm[1] = R.tree(INTRA_MODE_TREE, P, O_Y)
                bm[2] = bm[3] = R.tree(INTRA_MODE_TREE, P, O_Y)
            mi.bmode, mi.mode = bm, bm[3]
        else:
            mi.mode = R.tree(INTRA_MODE_TREE, P, O_Y + 9 * SIZE_GROUP[bsize])
        mi.uv_mode = R.tree(INTRA_MODE_TREE, P, O_UV + 9 * mi.mode)

    def read_refs(self, mi):
        R, P, am, lm = self.R, self.P, self.above_mi, self.left_mi
        comp = 0
        if self.h['ref_mode'] == 2:
            fx = self.fixed
            if am and lm:
                if not am.second() and not lm.second():
                    ctx = (am.ref0 == fx) ^ (lm.ref0 == fx)
                elif not am.second():
                    ctx = 2 + (am.ref0 == fx or not am.inter())
                elif not lm.second():
                    ctx = 2 + (lm.ref0 == fx or not lm.inter())
                else:
                    ctx = 4
            elif am or lm:
                e = am or lm
                ctx = int(e.ref0 == fx) if not e.second() else 3
            else:
                ctx = 1
            comp = R.b(P[O_COMPINTER + ctx])
        elif self.h['ref_mode'] == 1:
            comp = 1
        if comp:
            idx = self.bias[self.fixed]
            bit = R.b(P[O_COMPREF + self.comp_ref_ctx()])
            refs = [0, 0]
            refs[idx] = self.fixed
            refs[1 - idx] = self.var[bit]
            mi.ref0, mi.ref1 = refs
        else:
            if R.b(P[O_SINGLEREF + 2 * self.single_p1()]):
                mi.ref0 = ALTREF if R.b(P[O_SINGLEREF + 2 * self.single_p2() + 1]) else GOLDEN
            else:
                mi.ref0 = LAST
            mi.ref1 = -1

    def comp_ref_ctx(self):
        am, lm = self.above_mi, self.left_mi
        fix_idx = self.bias[self.fixed]
        vi = 1 - fix_idx
        v0, v1 = self.var
        if am and lm:
            ai, li = not am.inter(), not lm.inter()
            if ai and li:
                return 2
            if ai or li:
                e = lm if ai else am
                if not e.second():
                    return 1 + 2 * ((e.ref0) != v1)
                return 1 + 2 * ((e.ref0, e.ref1)[vi] != v1)
            l_sg, a_sg = not lm.second(), not am.second()
            vrfa = am.ref0 if a_sg else (am.ref0, am.ref1)[vi]
            vrfl = lm.ref0 if l_sg else (lm.ref0, lm.ref1)[vi]
            if vrfa == vrfl and v1 == vrfa:
                return 0
            if l_sg and a_sg:
                if (vrfa == self.fixed and vrfl == v0) or (vrfl == self.fixed and vrfa == v0):
                    return 4
                return 3 if vrfa == vrfl else 1
            if l_sg or a_sg:
                vrfc = vrfa if l_sg else vrfl
                rfs = vrfa if a_sg else vrfl
                if vrfc == v1 and rfs != v1:
                    return 1
                if rfs == v1 and vrfc != v1:
                    return 2
                return 4
            return 4 if vrfa == vrfl else 2
        if am or lm:
            e = am or lm
            if not e.inter():
                return 2
            if e.second():
                return 4 * ((e.ref0, e.ref1)[vi] != v1)
            return 3 * (e.ref0 != v1)
        return 2

    def single_p1(self):
        am, lm = self.above_mi, self.left_mi
        if am and lm:
            ai, li = not am.inter(), not lm.inter()
            if ai and li:
                return 2
            if ai or li:
                e = lm if ai else am
                if not e.second():
                    return 4 * (e.ref0 == LAST)
                return 1 + (e.ref0 == LAST or e.ref1 == LAST)
            a2, l2 = am.second(), lm.second()
            if a2 and l2:
                return 1 + (am.ref0 == LAST or am.ref1 == LAST or lm.ref0 == LAST or lm.ref1 == LAST)
            if a2 or l2:
                rfs = am.ref0 if not a2 else lm.ref0
                crf1, crf2 = (am.ref0, am.ref1) if a2 else (lm.ref0, lm.ref1)
                if rfs == LAST:
                    return 3 + (crf1 == LAST or crf2 == LAST)
                return int(crf1 == LAST or crf2 == LAST)
            return 2 * (am.ref0 == LAST) + 2 * (lm.ref0 == LAST)
        if am or lm:
            e = am or lm
            if not e.inter():
                return 2
            if not e.second():
                return 4 * (e.ref0 == LAST)
            return 1 + (e.ref0 == LAST or e.ref1 == LAST)
        return 2

    def single_p2(self):
        am, lm = self.above_mi, self.left_mi
        if am and lm:
            ai, li = not am.inter(), not lm.inter()
            if ai and li:
                return 2
            if ai or li:
                e = lm if ai else am
                if not e.second():
                    if e.ref0 == LAST:
                        return 3
                    return 4 * (e.ref0 == GOLDEN)
                return 1 + 2 * (e.ref0 == GOLDEN or e.ref1 == GOLDEN)
            a2, l2 = am.second(), lm.second()
            a0, a1, l0, l1 = am.ref0, am.ref1, lm.ref0, lm.ref1
            if a2 and l2:
                if a0 == l0 and a1 == l1:
                    return 3 * (a0 == GOLDEN or a1 == GOLDEN or l0 == GOLDEN or l1 == GOLDEN)
                return 2
            if a2 or l2:
                rfs = a0 if not a2 else l0
                crf1, crf2 = (a0, a1) if a2 else (l0, l1)
                if rfs == GOLDEN:
                    return 3 + (crf1 == GOLDEN or crf2 == GOLDEN)
                if rfs == ALTREF:
                    return int(crf1 == GOLDEN or crf2 == GOLDEN)
                return 1 + 2 * (crf1 == GOLDEN or crf2 == GOLDEN)
            if a0 == LAST and l0 == LAST:
                return 3
            if a0 == LAST or l0 == LAST:
                e0 = l0 if a0 == LAST else a0
                return 4 * (e0 == GOLDEN)
            return 2 * (a0 == GOLDEN) + 2 * (l0 == GOLDEN)
        if am or lm:
            e = am or lm
            if not e.inter() or (e.ref0 == LAST and not e.second()):
                return 2
            if not e.second():
                return 4 * (e.ref0 == GOLDEN)
            return 3 * (e.ref0 == GOLDEN or e.ref1 == GOLDEN)
        return 2

    def inside(self, pos):
        r, c = self.mi_row + pos[0], self.mi_col + pos[1]
        return not (r < 0 or c < self.col0 or r >= self.mi_rows or c >= self.col1)

    def cand(self, pos):
        m = self.grid[(self.mi_row + pos[0]) * self.mi_cols + self.mi_col + pos[1]]
        if m is None:
            raise Unsupported('candidate position not yet decoded')
        return m

    def mode_ctx(self, search, crafted):
        cc = 0
        for pos in search[:2]:
            if self.inside(pos):
                m = self.cand(pos)
                cc += MODE_2_COUNTER[m.craft_mode if crafted else m.mode]
        return COUNTER_TO_CONTEXT[cc]

    def find_mv_refs(self, mode, ref, search, block, noprev):
        """dec_find_mv_refs, early break included; returns (list of 2, count)."""
        lst = [Z, Z]
        cnt = [0]
        early = mode != NEARMV
        bias = self.bias

        def add(mv):
            if cnt[0]:
                if mv != lst[0]:
                    lst[cnt[0]] = mv
                    cnt[0] += 1
                    return True
                return False
            lst[0] = mv
            cnt[0] = 1
            return early

        def done():
            n = cnt[0]
            for i in range(n):
                r, c = lst[i]
                r = min(max(r, self.to_top - MV_BORDER), self.to_bottom + MV_BORDER)
                c = min(max(c, self.to_left - MV_BORDER), self.to_right + MV_BORDER)
                lst[i] = (r, c)
            return lst, n

        prev = None
        if self.prev is not None and not noprev:
            prev = self.prev[self.mi_row * self.mi_cols + self.mi_col]
        diff = False
        i = 0
        if block >= 0:
            for i in range(2):
                pos = search[i]
                if self.inside(pos):
                    m = self.cand(pos)
                    diff = True
                    for w, rf in ((0, m.ref0), (1, m.ref1)):
                        if rf == ref:
                            if m.sb < BLOCK_8X8:
                                mv = m.bmv[IDX_N_COLUMN_TO_SUBBLOCK[block][1 if pos[1] == 0 else 0]][w]
                            else:
                                mv = m.mv[w]
                            if add(mv):
                                return done()
                            break
            i = 2
        for pos in search[i:]:
            if self.inside(pos):
                m = self.cand(pos)
                diff = True
                if m.ref0 == ref:
                    if add(m.mv[0]):
                        return done()
                elif m.ref1 == ref:
                    if add(m.mv[1]):
                        return done()
        if prev is not None:
            if prev.ref0 == ref:
                if add(prev.mv[0]):
                    return done()
            elif prev.ref1 == ref:
                if add(prev.mv[1]):
                    return done()
        if diff:
            for pos in search:
                if self.inside(pos):
                    m = self.cand(pos)
                    if m.inter():
                        if m.ref0 != ref:
                            mv = m.mv[0]
                            if bias[m.ref0] != bias[ref]:
                                mv = (-mv[0], -mv[1])
                            if add(mv):
                                return done()
                        if m.second() and m.ref1 != ref and m.mv[1] != m.mv[0]:
                            mv = m.mv[1]
                            if bias[m.ref1] != bias[ref]:
                                mv = (-mv[0], -mv[1])
                            if add(mv):
                                return done()
        if prev is not None:
            if prev.ref0 != ref and prev.ref0 > INTRA:
                mv = prev.mv[0]
                if bias[prev.ref0] != bias[ref]:
                    mv = (-mv[0], -mv[1])
                if add(mv):
                    return done()
            if prev.ref1 > INTRA and prev.ref1 != ref and prev.mv[1] != prev.mv[0]:
                mv = prev.mv[1]
                if bias[prev.ref1] != bias[ref]:
                    mv = (-mv[0], -mv[1])
                if add(mv):
                    return done()
        cnt[0] = 2 if mode == NEARMV else 1
        return done()

    def sub8x8_mv(self, mi, search, b_mode, block, ref, noprev):
        """append_sub8x8_mvs_for_idx."""
        bm = mi.bmv
        rf = (mi.ref0, mi.ref1)[ref]
        if block == 0:
            lst, n = self.find_mv_refs(b_mode, rf, search, block, noprev)
            return lst[n - 1]
        if block in (1, 2):
            if b_mode == NEARESTMV:
                return bm[0][ref]
            lst, n = self.find_mv_refs(b_mode, rf, search, block, noprev)
            for k in range(2):
                if bm[0][ref] != lst[k]:
                    return lst[k]
            return Z
        if b_mode == NEARESTMV:
            return bm[2][ref]
        if bm[2][ref] != bm[1][ref]:
            return bm[1][ref]
        if bm[2][ref] != bm[0][ref]:
            return bm[0][ref]
        lst, n = self.find_mv_refs(b_mode, rf, search, block, noprev)
        for k in range(2):
            if bm[2][ref] != lst[k]:
                return lst[k]
        return Z

    def read_mv(self, ref, use_hp_allowed):
        R, P = self.R, self.P
        j = R.tree(MV_JOINT_TREE, P, O_MVJ)
        hp = use_hp_allowed and use_mv_hp(ref)
        d = [0, 0]
        for comp, on in ((0, j in (2, 3)), (1, j in (1, 3))):
            if not on:
                continue
            o = O_MVC + 33 * comp
            sign = R.b(P[o])
            cl = R.tree(MV_CLASS_TREE, P, o + 1)
            if cl == 0:
                dd = R.b(P[o + 11])
                mag = 0
            else:
                dd = 0
                for i in range(cl + 0):  # n = mv_class + CLASS0_BITS - 1 = mv_class
                    dd |= R.b(P[o + 12 + i]) << i
                mag = 2 << (cl + 2)
            fr = R.tree(MV_FP_TREE, P, (o + 22 + 3 * dd) if cl == 0 else (o + 28))
            h = R.b(P[o + 31] if cl == 0 else P[o + 32]) if hp else 1
            mag += ((dd << 3) | (fr << 1) | h) + 1
            d[comp] = -mag if sign else mag
        return (ref[0] + d[0], ref[1] + d[1])

    # the patch's writers: emit (prob, bit) into the log at a position
    def emit_tree(self, out, tree, P, o, v):
        for node, bit in PATHS[id(tree)][v]:
            out.append(P[o + node])
            out.append(bit)

    def emit_mv(self, out, mv, ref):
        P = self.P
        d = (mv[0] - ref[0], mv[1] - ref[1])
        hp = self.allow_hp and use_mv_hp(ref)
        j = (0 if d[1] == 0 else 1) if d[0] == 0 else (2 if d[1] == 0 else 3)
        self.emit_tree(out, MV_JOINT_TREE, P, O_MVJ, j)
        for comp, on in ((0, j in (2, 3)), (1, j in (1, 3))):
            if not on:
                continue
            o = O_MVC + 33 * comp
            v = d[comp]
            sign, mag = int(v < 0), abs(v)
            cl, off = mv_class(mag - 1)
            dd, fr, h = off >> 3, (off >> 1) & 3, off & 1
            out += (P[o], sign)
            self.emit_tree(out, MV_CLASS_TREE, P, o + 1, cl)
            if cl == 0:
                out += (P[o + 11], dd)
            else:
                for i in range(cl):
                    out += (P[o + 12 + i], (dd >> i) & 1)
            self.emit_tree(out, MV_FP_TREE, P, (o + 22 + 3 * dd) if cl == 0 else (o + 28), fr)
            if hp:
                out += (P[o + 31] if cl == 0 else P[o + 32], h)

    def mv_ok(self, mv, ref):
        if self.allow_hp and use_mv_hp(ref):
            return True
        return not ((mv[0] - ref[0]) & 1) and not ((mv[1] - ref[1]) & 1)

    def inter_mode_info(self, mi, bsize):
        R, P, h = self.R, self.P, self.h
        allow_hp = self.allow_hp
        self.read_refs(mi)
        comp = mi.second()
        nref = 1 + comp
        search = MV_REF_BLOCKS[bsize]
        ctx = self.mode_ctx(search, False)
        CR = self.craft
        st = self.stats
        L = R.L
        if CR:
            if comp and self.refuse_compound:
                raise Unsupported('compound prediction in the crafted frame')
            cctx = self.mode_ctx(search, True)
            st[0] += 1
            st[6] += N8W[bsize] * N8H[bsize]
            st[5] += comp
            st[4] += bsize < BLOCK_8X8
        cmark = 0
        refs = (mi.ref0, mi.ref1)
        if bsize >= BLOCK_8X8:
            if CR:
                cmark = len(L)
                R.supp = True
            mi.mode = NEARESTMV + R.tree(INTER_MODE_TREE, P, O_INTERMODE + 3 * ctx)
            R.supp = False
        mi.filt = R.tree(INTERP_TREE, P, O_INTERP + 2 * self.interp_ctx()) if h['switchable'] else h.get('interp_filter', 0)
        if bsize < BLOCK_8X8:
            n4w, n4h = 1 << self.bwl, 1 << self.bhl
            mi.bmv = [[Z, Z] for _ in range(4)]
            best = [Z, Z]
            got_new = False
            b_mode = None
            for idy in range(0, 2, n4h):
                for idx in range(0, 2, n4w):
                    j = idy * 2 + idx
                    if CR:
                        cmark = len(L)
                        R.supp = True
                    b_mode = NEARESTMV + R.tree(INTER_MODE_TREE, P, O_INTERMODE + 3 * ctx)
                    if b_mode in (NEARESTMV, NEARMV):
                        bs = [self.sub8x8_mv(mi, search, b_mode, j, k, False) for k in range(nref)]
                        mi.bmv[j] = [bs[0], bs[1] if nref == 2 else Z]
                    elif b_mode == NEWMV:
                        if not got_new:
                            for k in range(nref):
                                lst, n = self.find_mv_refs(NEWMV, refs[k], search, -1, False)
                                best[k] = lower(lst[0], allow_hp)
                            got_new = True
                        mi.bmv[j] = [self.read_mv(best[k], allow_hp) if k < nref else Z for k in range(2)]
                    else:
                        mi.bmv[j] = [Z, Z]
                    R.supp = False
                    if CR:
                        cn, cr, cw = [], [], []
                        eqn = eqr = ok = True
                        odd = False
                        for k in range(nref):
                            cn.append(self.sub8x8_mv(mi, search, NEARESTMV, j, k, True))
                            cr.append(self.sub8x8_mv(mi, search, NEARMV, j, k, True))
                            lst, n = self.find_mv_refs(NEWMV, refs[k], search, -1, True)
                            cw.append(lower(lst[0], allow_hp))
                            if mi.bmv[j][k] != cn[k]:
                                eqn = False
                            if mi.bmv[j][k] != cr[k]:
                                eqr = False
                        m = ZEROMV if (self.zero or b_mode == ZEROMV) else NEARESTMV if eqn else NEARMV if eqr else NEWMV
                        ins = []
                        self.emit_tree(ins, INTER_MODE_TREE, P, O_INTERMODE + 3 * cctx, m - NEARESTMV)
                        L[cmark:cmark] = ins
                        if m == NEWMV:
                            for k in range(nref):
                                v = mi.bmv[j][k]
                                if (v[0] & 1) or (v[1] & 1):
                                    odd = True
                                if not self.mv_ok(v, cw[k]):
                                    ok = False
                                self.emit_mv(L, v, cw[k])
                        st[1] += m != b_mode
                        if not ok:
                            st[2] += 1
                            st[3] += 1
                        st[7] += odd
                        mi.craft_mode = m
                    if n4h == 2:
                        mi.bmv[j + 2] = mi.bmv[j]
                    if n4w == 2:
                        mi.bmv[j + 1] = mi.bmv[j]
            mi.mode = b_mode
            mi.mv = list(mi.bmv[3])
        else:
            if CR:
                R.supp = True
            best = [Z, Z]
            if mi.mode != ZEROMV:
                for k in range(nref):
                    lst, n = self.find_mv_refs(mi.mode, refs[k], search, -1, False)
                    best[k] = lower(lst[n - 1], allow_hp)
            if mi.mode == NEWMV:
                mi.mv = [self.read_mv(best[k], allow_hp) if k < nref else Z for k in range(2)]
            elif mi.mode == ZEROMV:
                mi.mv = [Z, Z]
            else:
                mi.mv = [best[0], best[1]]
            R.supp = False
            if CR:
                eqn = eqr = ok = True
                odd = False
                cn = []
                for k in range(nref):
                    lst, n = self.find_mv_refs(NEARMV, refs[k], search, -1, True)
                    a, b2 = lower(lst[0], allow_hp), lower(lst[1], allow_hp)
                    cn.append(a)
                    if mi.mv[k] != a:
                        eqn = False
                    if mi.mv[k] != b2:
                        eqr = False
                m = ZEROMV if (self.zero or mi.mode == ZEROMV) else NEARESTMV if eqn else NEARMV if eqr else NEWMV
                ins = []
                self.emit_tree(ins, INTER_MODE_TREE, P, O_INTERMODE + 3 * cctx, m - NEARESTMV)
                L[cmark:cmark] = ins
                if m == NEWMV:
                    for k in range(nref):
                        v = mi.mv[k]
                        if (v[0] & 1) or (v[1] & 1):
                            odd = True
                        if not self.mv_ok(v, cn[k]):
                            ok = False
                        self.emit_mv(L, v, cn[k])
                st[1] += m != mi.mode
                if not ok:
                    st[2] += 1
                    st[3] += N8W[bsize] * N8H[bsize]
                st[7] += odd
                mi.craft_mode = m
            else:
                mi.craft_mode = mi.mode
        if not CR:
            mi.craft_mode = mi.mode

    def interp_ctx(self):
        lm, am = self.left_mi, self.above_mi
        lt = lm.filt if lm else 3
        at = am.filt if am else 3
        if lt == at:
            return lt
        if lt == 3:
            return at
        if at == 3:
            return lt
        return 3


# ---- headers -----------------------------------------------------------------------------------------------------
def compressed(data, h, fc):
    """tool/vp9hdr.py apply_compressed, plus the two fields the tiles need (tx_mode, reference mode); fc is
    changed in place. A copy because the tool's function returns only the context."""
    r = vp9hdr.BoolDec(data)
    P = fc
    inv_remap = vp9hdr.inv_remap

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
    mode = 0
    if not (h['key'] or h['intra_only']):
        for o in range(O_INTERMODE, O_INTERMODE + 21):
            diff(o)
        if h['switchable']:
            for o in range(O_INTERP, O_INTERP + 8):
                diff(o)
        for o in range(O_INTRAINTER, O_INTRAINTER + 4):
            diff(o)
        if h['bias'][1] != h['bias'][0] or h['bias'][2] != h['bias'][0]:
            if r.b(128):
                mode = 2 if r.b(128) else 1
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
    return tx_mode, mode


class _TileBR(vp9hdr.BR):
    """vp9hdr.BR that remembers its reads, so the tile-size bits (parsed but not kept by vp9hdr) can be replayed."""

    def u(self, n):
        v = super().u(n)
        self.reads = getattr(self, 'reads', [])
        self.reads.append((n, v))
        return v


def headers(frames):
    """Per frame: the uncompressed header fields, the tile layout, tx_mode, reference mode and the frame's own
    context after its deltas (fc, a bytearray), plus useprev, following tool/vp9hdr.py parse_stream."""
    default = open(vp9hdr.DEFAULT_CTX, 'rb').read()
    st = {'w': 0, 'h': 0, 'lfref': [1, 0, -1, -1], 'lfmode': [0, 0]}
    slot_size = [(0, 0)] * 8
    ctx = [default] * 4
    last = {'w': 0, 'h': 0, 'intra_only': 0, 'show': 0, 'key': 0}
    out = []
    orig_br, orig_tl = vp9hdr.BR, vp9hdr.tile_log2
    mark = {}

    def tl(mi_cols):
        mark['i'] = len(mark['br'].reads) if hasattr(mark['br'], 'reads') else 0
        return orig_tl(mi_cols)

    def mkbr(d):
        b = _TileBR(d)
        mark['br'] = b
        return b

    vp9hdr.BR, vp9hdr.tile_log2 = mkbr, tl
    try:
        for f in frames:
            h = vp9hdr.parse_uncompressed(f, slot_size, st)
            if h['existing']:
                out.append(h)
                continue
            reads = mark['br'].reads[mark['i']:-1]
            mn, mx = orig_tl((h['w'] + 7) >> 3)
            k, i = 0, 0
            while k < mx - mn:
                bit = reads[i][1]
                i += 1
                if not bit:
                    break
                k += 1
            h['log2_tile_cols'] = mn + k
            h['log2_tile_rows'] = reads[i][1] + (reads[i + 1][1] if reads[i][1] else 0)
            h['useprev'] = int(not h['errres'] and (h['w'], h['h']) == (last['w'], last['h']) and not last['intra_only']
                               and last['show'] and not last['key'])
            if h['key'] or h['errres'] or (h['intra_only'] and h['reset'] == 3):
                ctx = [default] * 4
            elif h['intra_only'] and h['reset'] == 2:
                ctx = list(ctx)
                ctx[h['ctxidx_coded']] = default
            base = ctx[h['ctxidx']]
            fc = bytearray(base) if base is not None else None
            if fc is not None:
                h['tx_mode'], h['ref_mode'] = compressed(f[h['hdr_bytes']:h['hdr_bytes'] + h['comp_size']], h, fc)
            h['fc'] = fc
            h['adapts'] = int(not h['errres'] and not h['fpar'])
            if h['refresh_ctx']:
                ctx = list(ctx)
                ctx[h['ctxidx']] = bytes(fc) if (fc is not None and not h['adapts']) else None
            for s in range(8):
                if h['refresh'] >> s & 1:
                    slot_size[s] = (h['w'], h['h'])
            last = {'w': h['w'], 'h': h['h'], 'intra_only': h['intra_only'], 'show': h['show'], 'key': h['key']}
            out.append(h)
    finally:
        vp9hdr.BR, vp9hdr.tile_log2 = orig_br, orig_tl
    return out


def parse_to(frames, f, craft=True, refuse_compound=False, hdrs=None):
    """Parse frames[1..f] (frames[0] is the window's keyframe) and return frame f's Frame (its .logs, .stats,
    .hdr_len). Frames before f are parsed only for their vector field (no log)."""
    hdrs = hdrs or headers(frames)
    prev = None
    for i in range(0, f + 1):
        h = hdrs[i]
        if h['existing']:
            continue  # show_existing: libvpx keeps prev_frame as it was; useprev of the next frame says the rest
        if h['key']:
            prev = [INTRA_MI] * (((h['w'] + 7) >> 3) * ((h['h'] + 7) >> 3))
            continue
        if h['intra_only']:
            raise Unsupported('intra-only frame in the chain')
        if h['seg_en']:
            raise Unsupported('segmentation')
        if h['fc'] is None:
            raise Unsupported('context unknown (an adapting frame saved into it)')
        fr = Frame(frames[i], h, prev, craft=craft and i == f, refuse_compound=refuse_compound)
        if i == f:
            return fr
        prev = fr.grid
    raise Unsupported('frame f is not a decoded frame')


def crafted_frame(src, fr):
    """The crafted frame: the source's headers, then each tile re-encoded from the log (tool/vp9cut.py's Bool)."""
    import vp9cut
    out = bytearray(src[:fr.hdr_len])
    for i, log in enumerate(fr.logs):
        if log[0] != 128 or log[1] != 0:
            raise RuntimeError('log does not start on the marker bit')
        b = vp9cut.Bool()
        w = b.w
        for k in range(2, len(log), 2):
            w(log[k + 1], log[k])
        e = b.done()
        if i < len(fr.logs) - 1:
            out += len(e).to_bytes(4, 'big')
        out += e
    return bytes(out)
