"""AV1 OBU and header parsing for the AV1 mode (tool/av1tiers.py). Pure Python, no helper.

Tool form of spikes/av1/cut.py and spikes/av1/tiers.py (parse_seq, parse_frame, hidden_frame), with:
- the sequence header parse also reading the operating points (layers), separate_uv_delta_q and the colour fields;
- a frame header parse that reads show_existing_frame headers, the order hints of an error-resilient frame that is
  not a shown key frame, and the frame-size, superres and render-size fields (size changes are found here);
- key_frame_header_bits: the length in bits of a shown key frame's uncompressed header, read to its end
  (tile info, quantizer, segmentation, delta q/lf, loop filter, CDEF, loop restoration, tx mode, reduced tx set),
  which the prototype read from the helper's log (hdr_bits). The tile data of a one-tile OBU_FRAME starts at the
  next byte (5.9.1 byte_alignment, then a tile group with no tile_start_and_end_present_flag).
"""

OBU_SEQ, OBU_TD, OBU_FRAME_HEADER, OBU_TILE_GROUP, OBU_METADATA, OBU_FRAME, OBU_REDUNDANT, OBU_TILE_LIST, OBU_PADDING = \
    1, 2, 3, 4, 5, 6, 7, 8, 15
KEY, INTER, INTRA_ONLY, SWITCH = 0, 1, 2, 3


class Unsupported(Exception):
    """A stream feature the parse does not carry (the AV1 mode refuses the file whole with this text)."""


class Bits:
    def __init__(self, b, pos=0):
        self.b, self.p = b, pos

    def f(self, n):
        v = 0
        for _ in range(n):
            if self.p >> 3 >= len(self.b):
                raise Unsupported('header runs past its OBU')
            v = (v << 1) | ((self.b[self.p >> 3] >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def su(self, n):
        v = self.f(n)
        return v - (1 << n) if v >> (n - 1) else v

    def ns(self, n):
        w = n.bit_length()  # FloorLog2(n) + 1
        m = (1 << w) - n
        v = self.f(w - 1)
        return v if v < m else (v << 1) - m + self.f(1)

    def uvlc(self):
        z = 0
        while self.f(1) == 0:
            z += 1
            if z >= 32:
                raise Unsupported('uvlc')
        return self.f(z)


def bitstr(b):
    return ''.join('{:08b}'.format(x) for x in b)


def frombits(s):
    s += '0' * (-len(s) % 8)
    return bytes(int(s[i:i + 8], 2) for i in range(0, len(s), 8))


def leb128(b, p):
    v = 0
    for i in range(8):
        v |= (b[p + i] & 0x7F) << (7 * i)
        if not b[p + i] & 0x80:
            return v, i + 1
    raise Unsupported('leb128 longer than 8 bytes')


def enc_leb128(v):
    out = bytearray()
    while True:
        byte = v & 0x7F
        v >>= 7
        out.append(byte | (0x80 if v else 0))
        if not v:
            return bytes(out)


def obus(b):
    """[(type, has extension, payload)] of one temporal unit (an MP4 sample or a Matroska block). The last OBU may
    have no size field (it then runs to the end)."""
    out, p = [], 0
    while p < len(b):
        h = b[p]
        if h & 0x80:
            raise Unsupported('OBU forbidden bit set')
        typ, ext, has_size = (h >> 3) & 15, (h >> 2) & 1, (h >> 1) & 1
        hl = 1 + ext
        if has_size:
            size, n = leb128(b, p + hl)
        else:
            size, n = len(b) - p - hl, 0
        if p + hl + n + size > len(b):
            raise Unsupported('OBU runs past its sample')
        out.append((typ, bool(ext), bytes(b[p + hl + n:p + hl + n + size])))
        p += hl + n + size
    return out


def obu(typ, payload):
    return bytes([(typ << 3) | 2]) + enc_leb128(len(payload)) + payload


def parse_seq(p, frame_ids=False):
    """5.5 sequence_header_obu, the fields the AV1 mode uses. frame_ids: read frame_id_numbers_present_flag's two
    lengths (5.5.1) into q['fid'] = (delta_frame_id_length, additional_frame_id_length) instead of refusing them
    (the hidden-inter method's stand-in clip, libaom --error-resilient=1, sets the flag); q['fid'] is None when the
    flag is 0."""
    r, q = Bits(p), {'fid': None}
    q['profile'] = r.f(3)
    q['still'] = r.f(1)
    if r.f(1):
        raise Unsupported('reduced still-picture header')
    if r.f(1):  # timing_info_present_flag
        r.f(32); r.f(32)
        if r.f(1):
            r.uvlc()
        if r.f(1):
            raise Unsupported('decoder model info present')
    idd = r.f(1)
    q['op_idc'] = []
    for _ in range(r.f(5) + 1):
        q['op_idc'].append(r.f(12))
        if r.f(5) > 7:
            r.f(1)
        if idd and r.f(1):
            r.f(4)
    wb, hb = r.f(4) + 1, r.f(4) + 1
    q['max_w'], q['max_h'] = r.f(wb) + 1, r.f(hb) + 1
    q['wb'], q['hb'] = wb, hb
    if r.f(1):
        if not frame_ids:
            raise Unsupported('frame id numbers present')
        q['fid'] = (r.f(4) + 2, r.f(3) + 1)
    q['sb128'], q['filter_intra'], q['intra_edge'] = r.f(1), r.f(1), r.f(1)
    q['interintra'], q['masked'], q['warped'], q['dual_filter'] = r.f(1), r.f(1), r.f(1), r.f(1)
    q['order_hint'] = r.f(1)
    q['ref_frame_mvs'] = 0
    if q['order_hint']:
        q['jnt_comp'] = r.f(1)
        q['ref_frame_mvs'] = r.f(1)
    q['sct_select'] = r.f(1)
    sct = q['sct_force'] = 2 if q['sct_select'] else r.f(1)
    q['imv_select'] = 1
    if sct > 0 and not r.f(1):
        r.f(1)
        q['imv_select'] = 0
    q['oh_bits'] = r.f(3) + 1 if q['order_hint'] else 0
    q['superres'], q['cdef'], q['restoration'] = r.f(1), r.f(1), r.f(1)
    q['hbd'] = r.f(1)
    twelve = r.f(1) if q['profile'] == 2 and q['hbd'] else 0
    q['bitdepth'] = 12 if twelve else 10 if q['hbd'] else 8
    q['mono'] = r.f(1) if q['profile'] != 1 else 0
    cp, tc, mc = (r.f(8), r.f(8), r.f(8)) if r.f(1) else (2, 2, 2)
    q['cp'], q['tc'], q['mc'] = cp, tc, mc
    sx = sy = 1
    q['sep_uv'] = 0
    if q['mono']:
        q['range'] = r.f(1)
    elif (cp, tc, mc) == (1, 13, 0):
        sx = sy = 0
        q['range'] = 1
    else:
        q['range'] = r.f(1)
        if q['profile'] == 1:
            sx = sy = 0
        elif q['profile'] == 2:
            if twelve:
                sx = r.f(1)
                sy = r.f(1) if sx else 0
            else:
                sx, sy = 1, 0
        if sx and sy:
            r.f(2)
    if not q['mono']:
        q['sep_uv'] = r.f(1)
    q['sub'] = (sx, sy)
    q['planes'] = 1 if q['mono'] else 3
    q['film_grain'] = r.f(1)
    return q


def parse_frame(p, seq, slot_type):
    """The frame header fields of an OBU_FRAME / OBU_FRAME_HEADER payload that the plan and the refusals use.
    slot_type: the frame type each of the 8 slots holds (for a show_existing_frame header that shows a key frame)."""
    r, h = Bits(p), {}
    h['existing'] = r.f(1)
    if h['existing']:
        h['slot'] = r.f(3)
        h['type'] = slot_type[h['slot']]
        h['show'] = 1
        h['refresh'] = 0xFF if h['type'] == KEY else 0  # 7.21: showing a key frame loads it and refreshes every slot
        return h
    h['type'], h['show'] = r.f(2), r.f(1)
    h['showable'] = int(h['type'] != KEY) if h['show'] else r.f(1)
    err = 1 if h['type'] == SWITCH or (h['type'] == KEY and h['show']) else r.f(1)
    h['error_res'] = err
    r.f(1)  # disable_cdf_update
    sct = r.f(1) if seq['sct_select'] else seq['sct_force']
    if sct and seq['imv_select']:
        r.f(1)
    h['size_override'] = 1 if h['type'] == SWITCH else r.f(1)
    h['order_hint'] = r.f(seq['oh_bits'])
    intra = h['type'] in (KEY, INTRA_ONLY)
    h['prf'] = 7 if (intra or err) else r.f(3)
    h['refresh'] = 0xFF if (h['type'] == SWITCH or (h['type'] == KEY and h['show'])) else r.f(8)
    if (not intra or h['refresh'] != 0xFF) and err and seq['order_hint']:
        for _ in range(8):
            r.f(seq['oh_bits'])
    h['ref_idx'] = None
    if h['size_override']:
        return h  # the caller refuses: a frame that codes its own size
    if intra:
        h['superres'] = r.f(1) if seq['superres'] else 0
        h['render_diff'] = r.f(1)
    else:
        if seq['order_hint'] and r.f(1):
            raise Unsupported('frame_refs_short_signaling')
        h['ref_idx'] = [r.f(3) for _ in range(7)]
        h['superres'] = r.f(1) if seq['superres'] else 0
        h['render_diff'] = r.f(1)
    return h


def _tile_log2(blk, target):
    k = 0
    while (blk << k) < target:
        k += 1
    return k


SEG_BITS, SEG_SIGNED = (8, 6, 6, 6, 6, 3, 0, 0), (1, 1, 1, 1, 1, 0, 0, 0)


def key_frame_header_bits(p, seq):
    """(bits of the uncompressed header, tiles) of a shown key frame's OBU_FRAME payload p written under seq
    (5.9.2 uncompressed_header to its end, the key-frame paths only). Replaces the helper's hdr_bits."""
    r = Bits(p)
    if r.f(1) or r.f(2) != KEY or r.f(1) != 1:
        raise Unsupported('not a shown key frame')
    dcu = r.f(1)
    sct = r.f(1) if seq['sct_select'] else seq['sct_force']
    if sct and seq['imv_select']:
        r.f(1)
    if r.f(1):
        raise Unsupported('lossless frame codes its own size')
    r.f(seq['oh_bits'])
    w, hgt = seq['max_w'], seq['max_h']
    if seq['superres'] and r.f(1):
        raise Unsupported('lossless frame uses superres')
    if r.f(1):
        r.f(32)  # render size
    intrabc = r.f(1) if sct else 0
    if not dcu:
        r.f(1)  # disable_frame_end_update_cdf
    # tile_info
    mic, mir = 2 * ((w + 7) >> 3), 2 * ((hgt + 7) >> 3)
    sbs = 5 if seq['sb128'] else 4
    sbc, sbr = (mic + (1 << sbs) - 1) >> sbs, (mir + (1 << sbs) - 1) >> sbs
    sbsize = sbs + 2
    max_tw = 4096 >> sbsize
    max_ta = (4096 * 2304) >> (2 * sbsize)
    min_lc = _tile_log2(max_tw, sbc)
    max_lc = _tile_log2(1, min(sbc, 64))
    max_lr = _tile_log2(1, min(sbr, 64))
    min_lt = max(min_lc, _tile_log2(max_ta, sbr * sbc))
    if r.f(1):  # uniform
        lc = min_lc
        while lc < max_lc and r.f(1):
            lc += 1
        tw = (sbc + (1 << lc) - 1) >> lc
        cols = len(range(0, sbc, tw))
        lr = max(min_lt - lc, 0)
        while lr < max_lr and r.f(1):
            lr += 1
        th = (sbr + (1 << lr) - 1) >> lr
        rows = len(range(0, sbr, th))
    else:
        widest, start, cols = 0, 0, 0
        while start < sbc:
            s = r.ns(min(sbc - start, max_tw)) + 1
            widest = max(widest, s)
            start += s
            cols += 1
        lc = _tile_log2(1, cols)
        area = (sbr * sbc) >> (min_lt + 1) if min_lt > 0 else sbr * sbc
        max_th = max(area // widest, 1)
        start, rows = 0, 0
        while start < sbr:
            start += r.ns(min(sbr - start, max_th)) + 1
            rows += 1
        lr = _tile_log2(1, rows)
    if lc > 0 or lr > 0:
        r.f(lr + lc)
        r.f(2)
    # quantization_params
    base_q = r.f(8)
    dq = []

    def delta_q():
        dq.append(r.su(7) if r.f(1) else 0)
    delta_q()
    if seq['planes'] > 1:
        diff_uv = r.f(1) if seq['sep_uv'] else 0
        delta_q(); delta_q()
        if diff_uv:
            delta_q(); delta_q()
    if r.f(1):  # using_qmatrix
        r.f(4); r.f(4)
        if seq['sep_uv']:
            r.f(4)
    # segmentation_params (primary_ref_frame is none on a key frame)
    seg_q = [0] * 8
    if r.f(1):
        for i in range(8):
            for j in range(8):
                if r.f(1):
                    v = r.su(1 + SEG_BITS[j]) if SEG_SIGNED[j] else r.f(SEG_BITS[j])
                    if j == 0:
                        seg_q[i] = v
    # delta_q_params, delta_lf_params
    dqp = 0
    if base_q > 0:
        dqp = r.f(1)
        if dqp:
            r.f(2)
    if dqp and not intrabc and r.f(1):
        r.f(2); r.f(1)
    coded_lossless = all(max(0, min(255, base_q + sq)) == 0 for sq in seg_q) and not any(dq)
    # loop_filter_params
    if not (coded_lossless or intrabc):
        l0, l1 = r.f(6), r.f(6)
        if seq['planes'] > 1 and (l0 or l1):
            r.f(6); r.f(6)
        r.f(3)
        if r.f(1) and r.f(1):
            for _ in range(8):
                if r.f(1):
                    r.su(7)
            for _ in range(2):
                if r.f(1):
                    r.su(7)
    # cdef_params
    if not (coded_lossless or intrabc or not seq['cdef']):
        r.f(2)
        for _ in range(1 << r.f(2)):
            r.f(6)
            if seq['planes'] > 1:
                r.f(6)
    # lr_params (AllLossless = CodedLossless here: no superres)
    if not (coded_lossless or intrabc or not seq['restoration']):
        uses, uses_c = 0, 0
        for i in range(seq['planes']):
            t = r.f(2)
            if t:
                uses = 1
                if i:
                    uses_c = 1
        if uses:
            if seq['sb128']:
                r.f(1)
            elif r.f(1):
                r.f(1)
            if seq['sub'] == (1, 1) and uses_c:
                r.f(1)
    if not coded_lossless:
        r.f(1)  # tx_mode_select
    r.f(1)  # reduced_tx_set
    if seq['film_grain']:
        raise Unsupported('lossless frame under a film-grain sequence header')
    return r.p, cols * rows, coded_lossless


def hidden_frame(lp, hdr_bits, lseq, sseq, order_hint, refresh, key, showable=0):
    """cut.py hidden_frame with hdr_bits from key_frame_header_bits: a shown lossless key frame's OBU_FRAME payload
    re-serialised as a key frame (key=True) or a hidden intra-only frame under the source's sequence header sseq.
    Raises Unsupported when allow_screen_content_tools cannot be carried."""
    head = (hdr_bits + 7) // 8
    bits, r = bitstr(lp[:head])[:hdr_bits], Bits(lp)
    if not (r.f(1) == 0 and r.f(2) == 0 and r.f(1) == 1):
        raise Unsupported('lossless frame is not a shown key frame')
    dcu = r.f(1)
    sct = r.f(1) if lseq['sct_select'] else lseq['sct_force']
    if not sseq['sct_select'] and sct != sseq['sct_force']:
        raise Unsupported('the lossless frame has allow_screen_content_tools = %d, the source\'s sequence header fixes '
                          'it at %d' % (sct, sseq['sct_force']))
    if sct and lseq['imv_select']:
        r.f(1)
    r.f(1)  # frame_size_override_flag (0, key_frame_header_bits checked it)
    r.f(lseq['oh_bits'])
    if lseq['superres']:
        r.f(1)
    if r.f(1):
        raise Unsupported('the lossless frame has a render size')
    intrabc = str(r.f(1)) if sct else ''
    if not dcu:
        r.f(1)
    rest = bits[r.p:]
    oh = '{:0{}b}'.format(order_hint, sseq['oh_bits']) if sseq['oh_bits'] else ''
    common = (str(dcu) + (str(sct) if sseq['sct_select'] else '')
              + ('0' if sct and sseq['imv_select'] else '') + '0' + oh)
    if key:
        out = '0' + '00' + '1' + common
    else:
        out = '0' + '10' + '0' + str(showable) + '0' + common + '{:08b}'.format(refresh)
    out += ('0' if sseq['superres'] else '') + '0' + intrabc + ('' if dcu else '1') + rest
    if sseq.get('film_grain') and (key or showable):
        out += '0'  # apply_grain = 0
    return frombits(out) + lp[head:]
