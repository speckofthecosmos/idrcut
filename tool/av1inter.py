"""idrcut AV1 mode, the hidden-inter method (docs/design/av1-exact-start.md section 5; ported from the inter-spike's
spikes/av1/inter/counts.py and standin_cut.py, which stay as the record).

A slot that a copied frame would project motion from (use_ref_frame_mvs = 1) gets a hidden INTER stand-in instead of
tier 1's hidden intra-only one: the helper build's aomenc (patches aom-v3.12.1-standin-enc and -standin-seq) encodes
the clip [P, P] (P = the slot's picture) losslessly and error resilient with frame 1's blocks forced to the source
frame's saved motion field (labels and vectors, from the helper aomdec's RP_MVS dump, patch
aom-v3.12.1-repack-mvs); frame 1's header is re-written under the source's sequence header with the source frame's
order hint and slots, and hidden lossless intra-only placeholders of P stand at the reference order hints the field
reads. The units themselves are built by av1tiers.tier1_units (inter=True); this module holds the parse of the dump,
the plan of the stand-ins and the stand-in encode. Nothing here runs without the helper."""
import os, shutil, struct, subprocess, tempfile

import av1obu as O
from vp9cut import Refuse

R_PROJ = 'motion projected from a slot an inter frame wrote before the cut'


def rel_dist(a, b, bits):
    m = 1 << (bits - 1)
    d = a - b
    return (d & (m - 1)) - (d & m)


# ---------------------------------------------------------------- the helper's saved-field dump (RP_MVS)
def dump(helper, obu_path, d):
    """One helper pass with RP_MVS=d over the source's Section 5 .obu: per decoded frame mvs%05d.txt (type, show,
    order_hint, refresh, refslot, refoh, ref_mvs, ...) and mvs%05d.bin (the saved field, 7-byte records).
    Returns the rows in decode order, or None when the helper wrote none (a helper without the repack-mvs patch)."""
    os.makedirs(d, exist_ok=True)
    r = subprocess.run([helper, '--rawvideo', '-o', os.devnull, obu_path], env=dict(os.environ, RP_MVS=d),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    fr, k = [], 0
    while os.path.exists(os.path.join(d, 'mvs%05d.txt' % k)):
        row = {}
        for t in open(os.path.join(d, 'mvs%05d.txt' % k)).read().split():
            a, b = t.split('=')
            row[a] = [int(x) for x in b.split(',')] if ',' in b else int(b)
        row['bin'] = os.path.join(d, 'mvs%05d.bin' % k)
        fr.append(row)
        k += 1
    if r.returncode or not fr:
        return None
    displays(fr)
    return fr


def displays(fr):
    """Order hints unwrapped in decode order (re-based at each shown key frame); refu = reference order hints
    unwrapped near the frame's own."""
    bits = 8 if max(f['order_hint'] for f in fr) >= 128 else 7
    m = 1 << bits
    prev = None
    keydisp, keyoh, maxdisp = 0, 0, -1
    for f in fr:
        oh = f['order_hint']
        if f['type'] == 0 and f['show']:
            keydisp, keyoh, prev = maxdisp + 1, oh, oh
            f['u'] = oh
        else:
            c = prev + ((oh - prev) % m)
            if c - prev > m // 2:
                c -= m
            f['u'] = c
            prev = c
        f['disp'] = keydisp + f['u'] - keyoh
        maxdisp = max(maxdisp, f['disp'])
        if 'refoh' in f:
            f['refu'] = [f['u'] + (((r - oh + m // 2) % m) - m // 2) for r in f['refoh']]
    return bits


def read_field(f):
    raw = open(f['bin'], 'rb').read()
    return [struct.unpack('<bhhBB', raw[i:i + 7]) for i in range(0, len(raw), 7)]


def need_at(fr, p):
    """The stand-ins needed when the copy starts at decode index p: the frames in the slots at the cut that an inter
    frame wrote and that a copied frame (up to the next shown key frame) with use_ref_frame_mvs = 1 names as LAST or
    LAST2, or as BWDREF / ALTREF2 / ALTREF with an order hint after its own (the design's tier 1 rule, a superset of
    the real projections). Returns (slot writer at the cut per slot, set of frames needing an inter stand-in)."""
    slot = [None] * 8
    for i in range(p):
        for s in range(8):
            if fr[i]['refresh'] >> s & 1:
                slot[s] = i
    at_cut, rewritten, need = list(slot), [False] * 8, set()
    for i in range(p, len(fr)):
        f = fr[i]
        if f['type'] == 0 and f['show']:
            break
        if f['type'] in (1, 3) and f.get('ref_mvs'):
            for r in range(7):
                s = f['refslot'][r]
                proj = r in (0, 1) or (r >= 4 and f['refu'][r] > f['u'])
                if proj and not rewritten[s] and slot[s] is not None and fr[slot[s]]['type'] in (1, 3):
                    need.add(slot[s])
        for s in range(8):
            if f['refresh'] >> s & 1:
                rewritten[s] = True
                slot[s] = i
    return at_cut, need


def standin_plan(fr, at_cut, need):
    """The order of the hidden frames, as the spike wrote them: per stand-in frame X (ascending), its placeholders
    (the used labels' reference order hints first, then ALTREF's, then the others, as many as the slots not yet
    holding a finished stand-in allow) in those slots, then X's stand-in into every slot that holds X; after them one
    intra-only stand-in per remaining slot picture. Returns (per-stand-in list, slots left for intra-only stand-ins,
    hidden frame count)."""
    done, per, n = set(), [], 0
    for X in sorted(need):
        refoh = fr[X]['refoh']
        used = sorted({e[0] for e in read_field(fr[X]) if e[0] > 0})
        order = [refoh[j - 1] for j in used] + [refoh[6]] + list(refoh)
        free = [s for s in range(8) if s not in done]
        hints = []
        for x in order:
            if x not in hints and len(hints) < len(free):
                hints.append(x)
        if not {refoh[j - 1] for j in used} <= set(hints):
            raise Refuse('stand-in %d needs %d placeholders for its used labels, %d slots free'
                         % (X, len({refoh[j - 1] for j in used}), len(free)))
        slots = [s for s in range(8) if at_cut[s] == X]
        per.append({'frame': X, 'slots': slots, 'hints': hints, 'free': free[:len(hints)], 'used': used})
        n += len(hints) + 1
        done |= set(slots)
    rest = [s for s in range(8) if s not in done]
    writers = {at_cut[s] for s in rest}
    n += len(writers) + (1 if len(rest) == 8 and len(writers) == 1 else 0)
    return per, rest, n


# ---------------------------------------------------------------- the stand-in encode and its header
def skip_mode_allowed(cur, hints, bits):
    """5.9.22 skipModeAllowed for reference_select = 1 (enable_order_hint on)."""
    rd = lambda a, b: rel_dist(a, b, bits)
    fwd = bwd = None
    for h in hints:
        if rd(h, cur) < 0 and (fwd is None or rd(h, fwd) > 0):
            fwd = h
        elif rd(h, cur) > 0 and (bwd is None or rd(h, bwd) < 0):
            bwd = h
    if fwd is None:
        return False
    if bwd is not None:
        return True
    return any(rd(h, fwd) < 0 for h in hints)


def parse_inter(p, lseq):
    """The patched aomenc's frame 1 (inter, error resilient, lossless, one tile) under its own sequence header: the
    fields to carry and the bit span tile_info..delta_lf_params (copied as written)."""
    r, f = O.Bits(p), {}
    if not (r.f(1) == 0 and r.f(2) == 1):
        raise Refuse('the stand-in encode\'s second frame is not an inter frame')
    f['show'] = r.f(1)
    f['showable'] = 1 if f['show'] else r.f(1)
    if r.f(1) != 1:
        raise Refuse('the stand-in encode is not error resilient')
    f['dcu'] = r.f(1)
    sct = r.f(1) if lseq['sct_select'] else lseq['sct_force']
    if sct:
        raise Refuse('the stand-in encode has allow_screen_content_tools = 1')
    fid = lseq.get('fid')
    if fid:
        r.f(fid[0] + fid[1])  # current_frame_id
    if r.f(1):
        raise Refuse('the stand-in encode overrides the frame size')
    f['oh'] = r.f(lseq['oh_bits'])
    f['refresh'] = r.f(8)
    for _ in range(8):
        r.f(lseq['oh_bits'])
    if r.f(1):
        raise Refuse('the stand-in encode uses frame_refs_short_signaling')
    f['idx'] = []
    for _ in range(7):
        f['idx'].append(r.f(3))
        if fid:
            r.f(fid[0])  # delta_frame_id_minus_1
    if lseq['superres'] and r.f(1):
        raise Refuse('the stand-in encode uses superres')
    if r.f(1):
        raise Refuse('the stand-in encode has a render size')
    f['hp'] = r.f(1)
    f['sw'] = r.f(1)
    f['interp'] = None if f['sw'] else r.f(2)
    f['mms'] = r.f(1)
    f['dfeuc'] = 1 if f['dcu'] else r.f(1)
    a = r.p
    w, hgt = lseq['max_w'], lseq['max_h']
    mic, mir = 2 * ((w + 7) >> 3), 2 * ((hgt + 7) >> 3)
    sbs = 5 if lseq['sb128'] else 4
    sbc, sbr = (mic + (1 << sbs) - 1) >> sbs, (mir + (1 << sbs) - 1) >> sbs
    max_ta = (4096 * 2304) >> (2 * (sbs + 2))
    min_lc = O._tile_log2(4096 >> (sbs + 2), sbc)
    max_lc, max_lr = O._tile_log2(1, min(sbc, 64)), O._tile_log2(1, min(sbr, 64))
    min_lt = max(min_lc, O._tile_log2(max_ta, sbr * sbc))
    if r.f(1) != 1:
        raise Refuse('the stand-in encode has non-uniform tiles')
    lc = min_lc
    while lc < max_lc and r.f(1):
        lc += 1
    lr = max(min_lt - lc, 0)
    while lr < max_lr and r.f(1):
        lr += 1
    if lc or lr:
        raise Refuse('the stand-in encode has several tiles')
    if r.f(8) != 0 or r.f(1) != 0:
        raise Refuse('the stand-in encode is not lossless (base_q_idx / delta)')
    if lseq['planes'] > 1:
        du = r.f(1) if lseq['sep_uv'] else 0
        if r.f(1) or r.f(1) or (du and (r.f(1) or r.f(1))):
            raise Refuse('the stand-in encode has chroma q deltas')
    if r.f(1):
        raise Refuse('the stand-in encode uses quantizer matrices')
    if r.f(1):
        raise Refuse('the stand-in encode uses segmentation')
    # base_q_idx 0: no delta_q / delta_lf; CodedLossless: no loop filter, cdef, lr, tx_mode
    f['span'] = O.bitstr(p)[a:r.p]
    f['refsel'] = r.f(1)
    if f['refsel'] and skip_mode_allowed(f['oh'], [0] * 7, lseq['oh_bits']):
        raise Refuse('skip mode allowed in the stand-in encode')
    f['rts'] = r.f(1)
    for _ in range(7):
        if r.f(1):
            raise Refuse('the stand-in encode uses global motion')
    if lseq['film_grain']:
        raise Refuse('film grain in the stand-in encode')
    head = (r.p + 7) // 8
    if '1' in O.bitstr(p[:head])[r.p:]:
        raise Refuse('the stand-in frame header is not followed by its tile data')
    f['tiles'] = p[head:]
    return f


def standin_obu(f, sseq, oh, refresh, idx, refhints, showable):
    """The stand-in's frame header re-written under the source's sequence header: inter, hidden, showable as the
    slot, error_resilient_mode 0, primary_ref_frame NONE, the source frame's order hint and slots, ref_frame_idx =
    the placeholders, use_ref_frame_mvs 0, the clip's span and tile data as encoded."""
    b = '0' + '01' + '0' + str(showable) + '0' + str(f['dcu'])
    if sseq['sct_select']:
        b += '0'
    elif sseq['sct_force']:
        raise Refuse('the source\'s sequence header forces screen content tools')
    b += '0' + '{:0{}b}'.format(oh, sseq['oh_bits']) + '111' + '{:08b}'.format(refresh)
    if sseq['order_hint']:
        b += '0'
    b += ''.join('{:03b}'.format(i) for i in idx)
    b += ('0' if sseq['superres'] else '') + '0' + str(f['hp']) + str(f['sw'])
    b += '' if f['sw'] else '{:02b}'.format(f['interp'])
    b += str(f['mms']) + ('0' if sseq['ref_frame_mvs'] else '') + ('' if f['dcu'] else '1')
    b += f['span'] + str(f['refsel'])
    if f['refsel'] and skip_mode_allowed(oh, refhints, sseq['oh_bits']):
        b += '0'
    b += ('0' if sseq['warped'] else '') + str(f['rts']) + '0' * 7
    if sseq['film_grain'] and showable:
        b += '0'
    return O.frombits(b) + f['tiles']


STANDIN_SWITCHES = ('sb128', 'filter_intra', 'intra_edge', 'interintra', 'masked', 'dual_filter', 'jnt_comp',
                    'bitdepth', 'mono', 'sub', 'sep_uv', 'max_w', 'max_h', 'planes')


def encode_clip(enc, pic, w, h, sseq, field, work):
    """The patched aomenc on the clip [P, P] (P a 4:2:0 picture as the helper dumps it, 16-bit LE samples when the
    source is 10-bit), IDR_FIELD = field;
    returns parse_inter of frame 1. The clip's sequence header must match the source's in STANDIN_SWITCHES."""
    d = tempfile.mkdtemp(prefix='standin.', dir=work)
    hbd = sseq['bitdepth'] > 8
    try:
        y4m, ivf = os.path.join(d, 'in.y4m'), os.path.join(d, 'standin.ivf')
        with open(y4m, 'wb') as fo:
            fo.write(b'YUV4MPEG2 W%d H%d F30:1 Ip A1:1 %s\n' % (w, h, b'C420p10' if hbd else b'C420jpeg'))
            fo.write(b'FRAME\n' + pic + b'FRAME\n' + pic)
        r = subprocess.run([enc, '--ivf', *(['--bit-depth=10', '--input-bit-depth=10'] if hbd else []), '--limit=2', '--lag-in-frames=0', '--lossless=1', '--cpu-used=4', '--passes=1',
                            '--enable-global-motion=0', '--enable-warped-motion=0', '--enable-obmc=0',
                            '--error-resilient=1', '--sb-size=%d' % (128 if sseq['sb128'] else 64),
                            '--enable-filter-intra=%d' % sseq['filter_intra'],
                            '--enable-intra-edge-filter=%d' % sseq['intra_edge'],
                            '--enable-interintra-comp=%d' % sseq['interintra'], '--enable-masked-comp=%d' % sseq['masked'],
                            '--enable-dual-filter=%d' % sseq['dual_filter'], '--enable-dist-wtd-comp=%d' % sseq['jnt_comp'],
                            '--tile-columns=0', '--tile-rows=0', '--threads=1', '-q', '-o', ivf, y4m],
                           env=dict(os.environ, IDR_FIELD=field), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if r.returncode or not os.path.exists(ivf):
            raise Refuse('the stand-in encode failed (exit %d): %s' % (r.returncode, r.stderr[-300:]))
        b = open(ivf, 'rb').read()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    off, seq, fr = int.from_bytes(b[6:8], 'little'), None, []
    while off + 12 <= len(b):
        n = int.from_bytes(b[off:off + 4], 'little')
        for t, e, pl in O.obus(b[off + 12:off + 12 + n]):
            if t == O.OBU_SEQ:
                seq = pl
            elif t == O.OBU_FRAME:
                fr.append(pl)
        off += 12 + n
    if seq is None:
        raise Refuse('the stand-in encode wrote no sequence header')
    lseq = O.parse_seq(seq, frame_ids=True)
    bad = [k for k in STANDIN_SWITCHES if lseq[k] != sseq[k]]
    if bad or len(fr) != 2:
        raise Refuse('the stand-in encode: %d frames, sequence header differs in %s' % (len(fr), bad))
    return parse_inter(fr[1], lseq)


def zero_field(src, dst):
    """The negative control's field (AV1CUT_NO_STATE): the source's labels with every vector zero."""
    raw = open(src, 'rb').read()
    out = bytearray()
    for i in range(0, len(raw), 7):
        ref, r, c, fl, md = struct.unpack('<bhhBB', raw[i:i + 7])
        out += struct.pack('<bhhBB', ref, 0, 0, fl, md)
    open(dst, 'wb').write(bytes(out))
    return dst
