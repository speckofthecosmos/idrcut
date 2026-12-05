"""pcmcut.py: start an H.264 stream at any frame without re-encoding (v9).

Replaces everything before the cut with all-I_PCM pictures holding the decoder's exact reference pictures (and the
displayed frames decoded before the first kept anchor), then stream-copies every following coded slice with only
frame_num / pic_order_cnt_lsb rewritten.

Parsing uses ffmpeg's own CBS parser through the trace_headers bitstream filter (bit offsets and values of every
SPS/PPS/slice-header/SEI field); the reference pictures come from ffmpeg's decoder (stream wrapped in NUT by PyAV with
pts = display index, so every decoded frame is matched to its picture by timestamp). CABAC tables: cabac_tables.json,
generated from the H.264 specification by gen_cabac_tables.py. Hand-written parts: Annex B split, emulation prevention,
frame_num / POC patch, the I_PCM picture / PPS / AUD / SEI writers (bitstring for exp-Golomb), the CABAC encoder
(clause 9.3.4), POC / display order, the sliding-window + MMCO 1 reference buffer simulation, the timing SEI values.
v5: the timing SEI removal spacing also meets A.3.1 a / A.3.2 a; a hand-built C.1 / C.3 HRD model (hrd_check; no
reference H.264 HRD verifier was found) checks the cut as written and adds the smallest lead that removes CPB underflow;
what cannot conform exits 4 with a warning on stderr. Works with bitstring 4 (BitStream) and 5 (BitArray + Reader).
v6: N=0 on a stream whose first picture is an IDR shown first is copied unchanged (copy_unchanged); a picture rebuilt
after the copy point is written against the PPS version in force at that picture; the reference decode's stderr goes to
a file (a damaged stream that makes ffmpeg log a lot no longer blocks the pipe and hangs the cut; its error count is a
WARNING); the reorder depth is counted in O(n log n) (v5 compared every pair of pictures: minutes on an hour of video).
v7: the reference decode starts at the last IDR at or before every picture it must deliver, not at the start of the
file, and its input ends a fixed margin after the last of them (decode_shortcut; v6 wrapped and fed the whole stream).
It falls back to the v6 whole-file decode whenever that start is not provably the same (see decode_shortcut), when the
shortened decode logs an error or misses a picture, and under --decode-from-start. The parse and the reference-buffer
simulation still cover the whole stream; the output is byte-identical either way.
v9: IN may be the MP4 itself (pcmcut.py IN.mp4 N OUT.h264). The cut then reads the moov sample tables and only the
samples from the last IDR at or before the cut picture to the end of the file, converted to Annex B as ffmpeg's
h264_mp4toannexb converts them, and runs on that window; checks after the parse fall back to the whole-file extraction
(summary: parse.window). A refusal caused only by content before that IDR does not happen on this path
(docs/design/bounded-parse.md lists them). A raw .h264 input takes the v8.1 path, unchanged.

usage: pcmcut.py IN.h264|IN.mp4 N OUT.h264 [options]   (N = display index of the first kept frame)
  --no-small-idr         do not start with the tiny I_16x16 IDR (default since v4: on, so access unit 0 meets
                         A.3.1 c / A.3.3 i; --small-idr is accepted and changes nothing)
  --level=L|auto         write level_idc L (e.g. 51), or the smallest level whose Annex A limits the synthesized access
                         units meet (needs VUI timing or --frame-interval=SECONDS)
  --profile=110          declare High 10 (no MinCR limit; A.3.3 k slice limit applies) - High sources only
  --pcm-slices=K|auto    PCM pictures as K slices; auto: as many as A.3.3 k needs for High 10 below level 6
  --no-space             timing SEI removal times at the source's frame interval (default since v4: spaced as A.3.1 d
                         needs for each synthesized access unit, as mux.py does for MP4 decode times)
  --only-cut             negative control: PCM copy of the cut frame only
  --allow-hrd-violation  exit 0 even when the timing SEI written cannot conform (still reported on stderr)
  --decode-from-start    reference decode from the first picture of the file, as v6 did (for comparison)
  --speed=V              v10, experimental (the scale may change): 0..100, exact method (0, default) .. smart cut
                         (100: re-encode N up to the next keyframe, copy the rest; 'copy' when N is an IDR); between:
                         smart when V x T_exact >= (100 - V) x T_smart. Prints 'METHOD: <method> (<reason>)' on stderr.
  --calibration=FILE     v10: the machine speeds for --speed from FILE, read-only (a missing entry is measured once)
  --recalibrate          v10: measure the default calibration (~/.cache/idrcut/speed.json) again
  --help                 print this text
exit codes: 0 written; 3 refused (nothing written); 4 written, but the source signals an HRD and the timing SEI written
does not conform in the tool's own C.1 model (e.g. a PCM access unit larger than the CPB), reported on stderr.
writes OUT.h264 and OUT.h264.aus.json (access units, sizes, level/profile for mux.py), prints a JSON summary (with a
'warnings' list when there are WARNING lines).
"""
import json, os, re, subprocess, sys, time
from collections import Counter
from fractions import Fraction
try:  # bitstring 4
    from bitstring import BitStream as _Bits

    def zeros(n): return _Bits(n)
    def overwrite(b, piece, pos): b.overwrite(piece, pos)
    def reader(data): return _Bits(data)  # .read(fmt) from bit 0
except ImportError:  # bitstring 5 removed BitStream: BitArray + Reader, no int initialiser, overwrite(pos, bits)
    from bitstring import BitArray as _Bits, Reader as _Reader

    def zeros(n): return _Bits.from_zeros(n)
    def overwrite(b, piece, pos): b.overwrite(pos, piece)

    class reader:
        def __init__(self, data): self.r = _Reader(_Bits(data))
        def read(self, fmt): return self.r.read_value(fmt)


def BitStream(x=None):
    """a mutable bit string (bitstring 4 or 5): empty, from a format string ('ue=3, 0b1') or from bytes"""
    return _Bits() if x is None else _Bits(x)

FF = os.environ.get('FFMPEG') or 'ffmpeg'


# ---------- Annex B / emulation prevention ----------
def split_nals(data):
    out, i, n = [], 0, len(data)
    starts = [m.end() for m in re.finditer(b'\x00\x00\x01', data)]
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        out.append(data[s:e].rstrip(b'\x00'))
    return out


# v9.2: the MP4 bounded path holds the window's slice NAL units as their first NAL_HEAD bytes (all light_slice reads) and
# their place in the window file; full() reads one back when it is written out. Every other NAL unit is held whole.
NAL_HEAD = 512
_WINF = None  # open window file of the bounded path


class NalRef(bytes):
    """a slice NAL unit of the window file: the bytes are its first NAL_HEAD bytes, len() is its real length"""
    def __len__(self): return self.size


def full(nal):
    if type(nal) is not NalRef:
        return nal
    _WINF.seek(nal.off)
    b = _WINF.read(nal.size)
    if len(b) != nal.size: raise IOError('the window file is shorter than a NAL unit in it')
    return b


def iter_nals_file(f, block=1 << 24):
    """(file offset, NAL unit) for every NAL unit of an Annex B file, read block by block: the same units, start code
    for start code, as split_nals over the whole file"""
    sc = re.compile(b'\x00\x00\x01')
    buf, base, s, p = bytearray(), 0, None, 0  # s: start of the current NAL unit in buf; p: where the search resumes
    while True:
        chunk = f.read(block)
        buf += chunk
        for m in sc.finditer(buf, p):
            if s is not None:
                yield base + s, bytes(buf[s:m.start()]).rstrip(b'\x00')
            s = m.end()
        p = max(s if s is not None else 0, len(buf) - 2)  # a start code across the block end is found next time
        if not chunk:
            if s is not None:
                yield base + s, bytes(buf[s:]).rstrip(b'\x00')
            return
        cut = min(s, p) if s is not None else p
        del buf[:cut]
        base += cut; p -= cut
        if s is not None: s -= cut


def window_nals(path):
    """the window's NAL units, slices longer than NAL_HEAD as NalRef (canonical() computed on the whole unit as it is read)"""
    global _WINF
    _WINF = open(path, 'rb')
    out = []
    for off, nal in iter_nals_file(open(path, 'rb')):
        if nal and nal[0] & 0x1f in (1, 5) and len(nal) > NAL_HEAD:
            r = NalRef(nal[:NAL_HEAD]); r.off, r.size, r.canon = off, len(nal), canonical(nal)
            nal = r
        out.append(nal)
    return out


def unescape(nal):
    return re.sub(b'\x00\x00\x03', b'\x00\x00', nal)


def escape(rbsp):
    out, zeros = bytearray(), 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3); zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    if out and out[-1] == 0:
        out.append(3)
    return bytes(out)


# ---------- trace_headers parse (ffmpeg CBS as the parser) ----------
FIELD = re.compile(r'^\[trace_headers @ \S+\] (\d+)\s+(\S+)\s+([01]+) = (-?\d+)$')
HEAD = re.compile(r'^\[trace_headers @ \S+\] ([A-Za-z].*)$')


def trace(path):
    p = subprocess.run([FF, '-hide_banner', '-v', 'info', '-i', path, '-c', 'copy', '-bsf:v', 'trace_headers',
                        '-f', 'null', '-'], capture_output=True, text=True)
    units, cur = [], None
    in_extradata = False
    for line in p.stderr.splitlines():
        m = FIELD.match(line)
        if m:
            if cur is not None:
                pos, name, bits, val = int(m[1]), m[2], m[3], int(m[4])
                cur['f'].setdefault(name, (pos, len(bits), val))
                cur['seq'].append((name, val))
            continue
        h = HEAD.match(line)
        if not h:
            continue
        t = h[1]
        if t == 'Extradata':
            in_extradata = True; cur = None; continue
        if t.startswith('Packet:'):
            in_extradata = False; cur = None; continue
        if t in ('Sequence Parameter Set', 'Picture Parameter Set', 'Slice Header',
                 'Supplemental Enhancement Information', 'Access Unit Delimiter', 'End of Sequence', 'End of Stream'):
            cur = {'kind': t, 'f': {}, 'seq': [], 'extradata': in_extradata}
            units.append(cur)
        # sub-headings (SEI payload names etc.) keep cur
    return units


def v(u, name, default=None):
    return u['f'][name][2] if name in u['f'] else default


def mmco_ops(u):
    ops, seq = [], u['seq']
    for i, (n, val) in enumerate(seq):
        if n == 'memory_management_control_operation' and val != 0:
            args = []
            for n2, v2 in seq[i + 1:]:
                if n2 == 'memory_management_control_operation':
                    break
                args.append((n2, v2))
            ops.append((val, dict(args)))
    return ops


# ---------- v8: cheap parse (the same facts as trace(), without running ffmpeg's trace over every NAL unit) ----------
# trace() makes ffmpeg print every field of every NAL unit and parses that text: seconds per hour of video, for every cut.
# Search first (see docs/design/bounded-parse.md): ffmpeg / ffprobe expose no per-slice export of frame_num, POC lsb, slice
# type and marking syntax short of that trace or a full decode; the h264 parser's own fields (output_picture_number,
# pict_type) are not reachable from the ffmpeg CLI or PyAV. So the slice headers are read here by a small parser (only the
# prefix of each slice NAL unit, up to the end of dec_ref_pic_marking), and ffmpeg's CBS trace is run on the few distinct
# SPS / PPS NAL units only. Anything the small parser does not model makes it raise LightFallback: main() then runs the
# v7 parse unchanged.
KEYF = ('seq_parameter_set_id', 'log2_max_frame_num_minus4', 'pic_order_cnt_type', 'log2_max_pic_order_cnt_lsb_minus4',
        'pic_width_in_mbs_minus1', 'pic_height_in_map_units_minus1', 'frame_mbs_only_flag', 'chroma_format_idc',
        'bit_depth_luma_minus8', 'bit_depth_chroma_minus8', 'separate_colour_plane_flag', 'qpprime_y_zero_transform_bypass_flag',
        'max_num_ref_frames')


class LightFallback(Exception):
    pass


_NONCANON = re.compile(b'\x00\x00(?:[\x00-\x02]|\x03[\x04-\xff])')
LIGHT_TYPES = {1, 5, 6, 7, 8, 9, 10, 11, 12}
KINDS = {1: 'Slice Header', 5: 'Slice Header', 6: 'Supplemental Enhancement Information', 9: 'Access Unit Delimiter',
         10: 'End of Sequence', 11: 'End of Stream'}


def canonical(nal):
    """escape(unescape(nal)) == nal, at C speed: every pair of zero bytes is followed by 0x03 (an inserted emulation
    prevention byte) and that 0x03 by a byte <= 3 or the end of the NAL unit (checked against the slow definition in
    tests/selfcheck.py)"""
    if type(nal) is NalRef: return nal.canon  # v9.2: computed on the whole unit when the window was read
    return _NONCANON.search(nal) is None


class _Short(Exception):
    """the first, short read of a slice header ran out of bits: read again with the full 512-byte prefix"""


class _R:
    """bits of the unescaped head of a NAL unit (an int, not a string of '0'/'1': v8.1; the same values and the same
    out-of-bits condition as v8's string reader)"""
    def __init__(self, b, short=LightFallback):
        self.n = len(b) * 8
        self.x = int.from_bytes(b, 'big')
        self.p = 0
        self.short = short

    def u(self, k):
        if self.p + k > self.n: raise self.short('slice header longer than the part read')
        r = (self.x >> (self.n - self.p - k)) & ((1 << k) - 1)
        self.p += k
        return r

    def ue(self):
        rem = self.n - self.p
        tail = self.x & ((1 << rem) - 1)
        if not tail: raise self.short('slice header longer than the part read')
        z = rem - tail.bit_length()
        if self.p + 2 * z + 1 > self.n: raise self.short('slice header longer than the part read')
        r = (tail >> (rem - 2 * z - 1)) - 1
        self.p += 2 * z + 1
        return r

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def light_slice(nal, ppsmap, nb_fn, nb_lsb):
    """a unit dict shaped like trace()'s 'Slice Header' unit for the fields pcmcut reads (names, values, the bit
    positions of frame_num and pic_order_cnt_lsb, and the order of the modification / marking entries in 'seq').
    v8.1: reads the first 64 bytes first and only re-reads the 512-byte prefix v8 used when those run out. The unescaped
    64-byte head is a prefix of the unescaped 512-byte head, so every value read, and every LightFallback raised before
    running out, is the same in both reads."""
    if len(nal) > 64:
        try:
            return _light_slice(_R(unescape(nal[:64]), _Short), nal, ppsmap, nb_fn, nb_lsb)
        except _Short:
            pass
    return _light_slice(_R(unescape(nal[:512])), nal, ppsmap, nb_fn, nb_lsb)


def _light_slice(r, nal, ppsmap, nb_fn, nb_lsb):
    t, ref = nal[0] & 0x1f, (nal[0] >> 5) & 3
    r.p = 8
    f = {'nal_unit_type': (0, 5, t), 'nal_ref_idc': (0, 2, ref)}
    seq = []
    first_mb = r.ue(); f['first_mb_in_slice'] = (8, 0, first_mb)
    st = r.ue(); f['slice_type'] = (0, 0, st)
    pid = r.ue(); f['pic_parameter_set_id'] = (0, 0, pid)
    pps = ppsmap.get(pid)
    if pps is None: raise LightFallback('slice refers to a PPS that has not been sent')
    pos = r.p; f['frame_num'] = (pos, nb_fn, r.u(nb_fn))
    if t == 5: f['idr_pic_id'] = (0, 0, r.ue())
    if nb_lsb is not None:
        pos = r.p; f['pic_order_cnt_lsb'] = (pos, nb_lsb, r.u(nb_lsb))
        if v(pps, 'bottom_field_pic_order_in_frame_present_flag', 0): r.se()
    if v(pps, 'redundant_pic_cnt_present_flag', 0): f['redundant_pic_cnt'] = (0, 0, r.ue())
    stm = st % 5
    if stm > 2: return dict(kind='Slice Header', f=f, seq=seq, extradata=False)  # refused by main() for SP / SI
    if stm == 1: r.u(1)
    n = [v(pps, 'num_ref_idx_l0_default_active_minus1', 0), v(pps, 'num_ref_idx_l1_default_active_minus1', 0)]
    if stm != 2 and r.u(1):
        n[0] = r.ue()
        if stm == 1: n[1] = r.ue()
    for lst in range(2 if stm == 1 else (1 if stm == 0 else 0)):
        flag = r.u(1)
        if lst == 1: f['ref_pic_list_modification_flag_l1'] = (0, 1, flag); seq.append(('ref_pic_list_modification_flag_l1', flag))
        if flag:
            while True:
                idc = r.ue(); seq.append(('modification_of_pic_nums_idc', idc))
                if idc == 3: break
                if idc > 5: raise LightFallback('unknown list modification')
                seq.append(('abs_diff_pic_num_minus1' if idc < 2 else 'long_term_pic_num', r.ue()))
    if (v(pps, 'weighted_pred_flag', 0) and stm == 0) or (v(pps, 'weighted_bipred_idc', 0) == 1 and stm == 1):
        r.ue(); r.ue()
        for lst in range(2 if stm == 1 else 1):
            for _ in range(n[lst] + 1):
                if r.u(1): r.se(); r.se()
                if r.u(1):
                    for _ in range(4): r.se()
    if ref:
        if t == 5:
            r.u(1)
            lt = r.u(1); f['long_term_reference_flag'] = (0, 1, lt)
        else:
            ad = r.u(1); f['adaptive_ref_pic_marking_mode_flag'] = (0, 1, ad)
            if ad:
                while True:
                    op = r.ue(); seq.append(('memory_management_control_operation', op))
                    if op == 0: break
                    if op > 6: raise LightFallback('unknown memory management operation')
                    if op in (1, 3): seq.append(('difference_of_pic_nums_minus1', r.ue()))
                    if op == 2: seq.append(('long_term_pic_num', r.ue()))
                    if op in (3, 6): seq.append(('long_term_frame_idx', r.ue()))
                    if op == 4: seq.append(('max_long_term_frame_idx_plus1', r.ue()))
    seq.append(('slice_qp_delta', 0))  # the trace goes on after the marking syntax; lookups past the lists find something
    return dict(kind='Slice Header', f=f, seq=seq, extradata=False)


def light_units(nals):
    """units for every NAL unit, as the v7 pairing gives them: SPS / PPS from ffmpeg's CBS trace of the distinct ones,
    slice headers from light_slice, the rest as stubs. Raises LightFallback when equivalence is not provable (the
    stream-wide SPS-consistency refusal stays in main(), run on the same distinct SPS set)."""
    types = {nal[0] & 0x1f for nal in nals}
    if not types <= LIGHT_TYPES: raise LightFallback(f'NAL unit types {sorted(types - LIGHT_TYPES)} are not covered')
    if any(nal[0] & 0x80 for nal in nals): raise LightFallback('forbidden_zero_bit set')
    ps = {}
    for nal in nals:
        if nal[0] & 0x1f in (7, 8): ps.setdefault(nal, None)
    if ps:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fn = os.path.join(td, 'ps.h264')
            # a file of parameter sets alone has no packet and ffmpeg traces nothing: one slice NAL unit goes after them
            first_slice = next(n for n in nals if n[0] & 0x1f in (1, 5))
            open(fn, 'wb').write(b''.join(b'\x00\x00\x00\x01' + n for n in list(ps) + [full(first_slice)]))
            tr = [u for u in trace(fn) if not u['extradata'] and u['kind'] != 'Slice Header']
        if len(tr) != len(ps) or any(v(u, 'nal_unit_type') != n[0] & 0x1f for u, n in zip(tr, ps)):
            raise LightFallback("ffmpeg's trace of the parameter sets does not line up")
        ps = dict(zip(ps, tr))
    sps_list = [u for u in ps.values() if u['kind'] == 'Sequence Parameter Set']
    if not sps_list: raise LightFallback('no SPS')
    for f_ in KEYF:  # one SPS layout for the whole stream, as main() requires; otherwise main() refuses on the full parse
        if len({v(u, f_) for u in sps_list}) != 1: raise LightFallback('SPS differs in a field main() keys on')
    s0 = sps_list[0]
    if (v(s0, 'frame_mbs_only_flag') != 1 or v(s0, 'chroma_format_idc', 1) != 1 or v(s0, 'pic_order_cnt_type') not in (0, 2)
            or v(s0, 'separate_colour_plane_flag', 0)):
        raise LightFallback('SPS format the cheap parser does not cover')
    nb_fn = v(s0, 'log2_max_frame_num_minus4') + 4
    nb_lsb = v(s0, 'log2_max_pic_order_cnt_lsb_minus4', 0) + 4 if v(s0, 'pic_order_cnt_type') == 0 else None
    units, ppsmap = [], {}
    for nal in nals:
        t = nal[0] & 0x1f
        if t == 7 or t == 8:
            u = ps[nal]; units.append(u)
            if t == 8: ppsmap[v(u, 'pic_parameter_set_id')] = u
        elif t in (1, 5):
            units.append(light_slice(nal, ppsmap, nb_fn, nb_lsb))
        else:
            if t == 6:  # v9.3: a malformed SEI (truncated payload) gives the v7 parse's answer, not an IndexError later
                try:
                    sei_msgs(full(nal))
                except Exception as ex:
                    raise LightFallback(f'an SEI NAL unit could not be parsed ({type(ex).__name__})')
            units.append({'kind': KINDS.get(t, f'NAL type {t}'), 'f': {'nal_unit_type': (3, 5, t)}, 'seq': []})
    return units


# ---------- PCM picture writer ----------
# CABAC tables: cabac_tables.json, generated from the H.264 specification text itself (Tables 9-12..9-33, 9-44, 9-45)
# by gen_cabac_tables.py, kept beside it. The coder below keeps one state number per context,
# state = ((63 - pStateIdx) << 1) | valMPS, so the spec tables are re-indexed to that form here (9.3.3.2.1.1, 9.3.3.2.2);
# the arithmetic coder follows the spec's 9.3.4 encoder.
def _load_spec_tables():
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    path = next(p for p in (os.path.join(here, 'cabac_tables.json'), os.path.join(here, 'spec-tables', 'cabac_tables.json'))
                if os.path.exists(p))
    t = json.load(open(path))
    lps, tl, tm = t['rangeTabLPS'], t['transIdxLPS'], t['transIdxMPS']
    range_lps = [lps[63 - i] for i in range(64)]  # indexed by state >> 1 = 63 - pStateIdx
    trans = []
    for s in range(128):
        p, mps = 63 - (s >> 1), s & 1
        row = []
        for b in (0, 1):
            if b == mps:
                p2, m2 = tm[p], mps
            else:
                p2, m2 = tl[p], (1 - mps if p == 0 else mps)
            row.append(((63 - p2) << 1) | m2)
        trans.append(row)
    init = {k: {i: tuple(mn) for i, mn in enumerate(v) if mn is not None} for k, v in t['init'].items()}
    return range_lps, trans, init['I'], init['0']
RANGE_LPS, TRANS, CTX_INIT_I, CTX_INIT_P0 = _load_spec_tables()


class Bits:
    def __init__(self):
        self.buf, self.acc, self.n = bytearray(), 0, 0
    def put(self, b):
        self.acc = (self.acc << 1) | b; self.n += 1
        if self.n == 8:
            self.buf.append(self.acc); self.acc = self.n = 0
    def put_bs(self, bs):
        for b in bs: self.put(int(b))
    def align(self, bit=0):
        while self.n: self.put(bit)
    def raw(self, data):
        assert self.n == 0; self.buf += data


class Cabac:
    def __init__(self, out, qp, inits):  # inits: {ctxIdx: (m, n)}
        self.o, self.st = out, {}
        for k, (m, n) in inits.items():
            pre = max(1, min(126, ((m * max(0, min(51, qp))) >> 4) + n))
            self.st[k] = (min(pre, 127 - pre) << 1) | (pre >> 6)
        self.start()
    def start(self):
        self.low, self.rng, self.first, self.outstanding = 0, 510, True, 0
    def putbit(self, b):
        if self.first: self.first = False
        else: self.o.put(b)
        while self.outstanding:
            self.o.put(1 - b); self.outstanding -= 1
    def renorm(self):
        while self.rng < 256:
            if self.low < 256: self.putbit(0)
            elif self.low >= 512: self.low -= 512; self.putbit(1)
            else: self.low -= 256; self.outstanding += 1
            self.rng <<= 1; self.low <<= 1
    def decision(self, ctx, b):
        s = self.st[ctx]
        lps = RANGE_LPS[s >> 1][(self.rng >> 6) & 3]
        self.rng -= lps
        if b != (s & 1):
            self.low += self.rng; self.rng = lps
        self.st[ctx] = TRANS[s][b]
        self.renorm()
    def terminate(self, b):
        self.rng -= 2
        if b:
            self.low += self.rng
            self.rng = 2; self.renorm()
            self.putbit((self.low >> 9) & 1)
            self.o.put((self.low >> 8) & 1); self.o.put(1)  # WriteBits(((low >> 7) & 3) | 1, 2)
        else:
            self.renorm()


def write_pps(pps_id, sps_id):
    b = BitStream()
    b.append('uint:8=104')  # nal_ref_idc 3, type 8
    b.append(f'ue={pps_id}, ue={sps_id}, 0b0, 0b0, ue=0, ue=0, ue=0, 0b0, uint:2=0, se=0, se=0, se=0, 0b1, 0b0, 0b0')
    b.append('0b1'); b.append(zeros(-len(b) % 8))
    return escape(b.bytes)


def slice_header(sps, pps, idr, nal_ref_idc, frame_num, poc_lsb, slice_type, mmco, first_mb=0):
    b = BitStream()
    b.append(f'uint:1=0, uint:2={nal_ref_idc}, uint:5={5 if idr else 1}')
    b.append(f'ue={first_mb}, ue={slice_type + 5}, ue={pps["id"]}, uint:{sps["log2_max_frame_num"]}={frame_num}')
    if idr:
        b.append(f'ue={JOIN_IDR_PIC_ID}')  # idr_pic_id (0; a join can ask for 1, design section 4)
    if sps['poc_type'] == 0:
        b.append(f'uint:{sps["log2_max_poc_lsb"]}={poc_lsb}')
        if pps['bottom_field_poc']:
            b.append('se=0')
    if pps['redundant_pic_cnt']:
        b.append('ue=0')
    if slice_type == 0:  # P (dummy reference): one active ref, no list modification
        b.append('0b1, ue=0, 0b0')
        if pps['weighted_pred']:
            b.append('ue=0, ue=0, 0b0, 0b0')  # pred_weight_table: denoms 0, no explicit weights for ref 0
    if nal_ref_idc:
        if idr:
            b.append('0b00')
        elif mmco is not None:  # None: sliding window; a list (possibly empty): adaptive marking
            b.append('0b1')
            for diff in mmco:
                b.append(f'ue=1, ue={diff}')
            b.append('ue=0')
        else:
            b.append('0b0')
    if pps['cabac'] and slice_type != 2:
        b.append('ue=0')  # cabac_init_idc
    b.append('se=0')  # slice_qp_delta
    if pps['deblock_ctrl']:
        b.append('ue=1')  # disable_deblocking_filter_idc=1 (moot for all-PCM: qP=0 => alpha=0)
    return b


def mb_samples(planes, W, mx, my):
    Y, U, Vp = planes
    d = bytearray()
    for r in range(16):
        q = (my * 16 + r) * W + mx * 16; d += Y[q:q + 16]
    for P in (U, Vp):
        for r in range(8):
            q = (my * 8 + r) * (W // 2) + mx * 8; d += P[q:q + 8]
    return bytes(d)


def write_pcm_slice(planes, sps, pps, idr, nal_ref_idc, frame_num, poc_lsb, mmco=None, nslices=1):
    """All-I_PCM picture as a list of slice NAL units (nslices contiguous runs of macroblocks, 7.3.4). The IDR is made of
    I slices; every other one of P slices made only of I_PCM macroblocks (decodes identically, uses no reference) so
    demuxer keyframe heuristics never take it for a random access point (ffmpeg's h264 parser flags I pictures as
    keyframes when max_num_ref_frames <= 1). Several slices keep each slice within a profile's per-slice macroblock limit
    (A.3.3 k); CABAC context selection only looks at neighbours in the same slice (6.4.4: other slices are unavailable)."""
    wmb, hmb = sps['wmb'], sps['hmb']
    W, n = wmb * 16, wmb * hmb
    st = 2 if idr else 0
    bounds = [n * k // nslices for k in range(nslices + 1)]
    out_nals = []
    for s0, s1 in zip(bounds, bounds[1:]):
        o = Bits()
        o.put_bs(slice_header(sps, pps, idr, nal_ref_idc, frame_num, poc_lsb, st, mmco, first_mb=s0))
        if not pps['cabac']:
            # I: mb_type ue(25) = I_PCM; P: mb_skip_run ue(0) then mb_type ue(30) = I_PCM in a P slice; then
            # pcm_alignment_zero_bits and the samples (7.3.5)
            o.put_bs(BitStream('ue=25' if idr else 'ue=0, ue=30')); o.align()
            buf = o.buf
            for a in range(s0, s1):
                if a > s0:
                    buf += b'\x0d\x00' if idr else b'\x87\xc0'
                buf += mb_samples(planes, W, a % wmb, a // wmb)
            buf.append(0x80)  # rbsp_stop_one_bit + alignment
            out_nals.append(escape(bytes(buf)))
            continue
        o.align(1)  # cabac_alignment_one_bit
        qp = 26 + pps['init_qp_m26']
        if idr:
            c = Cabac(o, qp, {3: (20, -15), 4: (2, 54), 5: (3, 74)})  # mb_type, I slice (Table 9-12)
        else:
            c = Cabac(o, qp, {k: CTX_INIT_P0[k] for k in (11, 12, 13, 14, 17)})  # cabac_init_idc 0
        for a in range(s0, s1):
            mx, my = a % wmb, a // wmb
            inc = (1 if mx and a - 1 >= s0 else 0) + (1 if my and a - wmb >= s0 else 0)  # neighbours in this slice
            if idr:
                c.decision(3 + inc, 1)  # mb_type bin0 = 1 (not I_NxN; neighbours are I_PCM, not I_NxN)
            else:
                c.decision(11 + inc, 0)  # mb_skip_flag 0 (neighbours available and not skipped)
                c.decision(14, 1)        # P mb_type prefix: intra
                c.decision(17, 1)        # suffix bin0: not I_NxN
            c.terminate(1)          # mb_type bin: I_PCM (encode flush)
            o.align(0)              # pcm_alignment_zero_bit
            o.raw(mb_samples(planes, W, mx, my))
            c.start()               # 9.3.1.2: engine re-initialised after pcm samples
            c.terminate(1 if a == s1 - 1 else 0)  # end_of_slice_flag
        o.align(0)  # the flush wrote rbsp_stop_one_bit
        out_nals.append(escape(bytes(o.buf)))
    return out_nals


def write_skip_slice(sps, pps, nal_ref_idc, frame_num, poc_lsb, mmco=None):
    """Dummy reference picture: P slice, every macroblock P_Skip (a copy of ref 0). Holds a frame_num slot."""
    o = Bits()
    o.put_bs(slice_header(sps, pps, False, nal_ref_idc, frame_num, poc_lsb, 0, mmco))
    n = sps['wmb'] * sps['hmb']
    if not pps['cabac']:
        o.put_bs(BitStream(f'ue={n}')); o.put(1); o.align()
        return escape(bytes(o.buf))
    o.align(1)
    c = Cabac(o, 26 + pps['init_qp_m26'], {11: (23, 33), 12: (23, 2), 13: (21, 0)})  # mb_skip_flag, cabac_init_idc 0
    for a in range(n):
        c.decision(11, 1)  # neighbours skipped -> ctxIdxInc 0
        c.terminate(1 if a == n - 1 else 0)
    o.align(0)
    return escape(bytes(o.buf))


def write_dc_idr(sps, pps, poc_lsb):
    """Cheapest IDR: every macroblock I_16x16, DC prediction, no residual (content irrelevant: it is hidden and
    unmarked by the next reference picture). Used only when a synthesized picture would precede the IDR in output."""
    o = Bits()
    o.put_bs(slice_header(sps, pps, True, 3, 0, poc_lsb, 2, None))
    n = sps['wmb'] * sps['hmb']
    if not pps['cabac']:
        # per MB: mb_type ue(3)=00100, intra_chroma_pred_mode ue(0)=1, mb_qp_delta se(0)=1, DC coeff_token(0,0) nC=0: 1
        for b in '00100111' * n: o.put(int(b))
        o.put(1); o.align()
        return escape(bytes(o.buf))
    o.align(1)
    ctx = [3, 4, 5, 6, 7, 8, 9, 10, 60, 61, 62, 63, 64, 65, 66, 67, 85, 86, 87, 88]
    c = Cabac(o, 26 + pps['init_qp_m26'], {k: CTX_INIT_I[k] for k in ctx})
    w = sps['wmb']
    for a in range(n):
        mx, my = a % w, a // w
        c.decision(3 + (1 if mx else 0) + (1 if my else 0), 1)  # mb_type bin0: not I_NxN
        c.terminate(0)                                           # bin1: not I_PCM
        c.decision(3 + 3, 0)                                     # bin2: luma cbp 0
        c.decision(3 + 4, 0)                                     # bin3: chroma cbp 0
        c.decision(3 + 6, 1); c.decision(3 + 7, 0)               # bins 4,5: pred mode 2 (DC)
        c.decision(64, 0)                                        # intra_chroma_pred_mode 0
        c.decision(60, 0)                                        # mb_qp_delta 0
        c.decision(85 + (0 if mx else 1) + 2 * (0 if my else 1), 0)  # Intra16x16DC coded_block_flag 0
        c.terminate(1 if a == n - 1 else 0)
    o.align(0)
    return escape(bytes(o.buf))


def write_aud(primary_pic_type):
    return bytes([0x09, (primary_pic_type << 5) | 0x10])


MAX_DPB_MBS = {9: 396, 10: 396, 11: 900, 12: 2376, 13: 2376, 20: 2376, 21: 4752, 22: 8100, 30: 8100, 31: 18000,
               32: 20480, 40: 32768, 41: 32768, 42: 34816, 50: 110400, 51: 184320, 52: 184320, 60: 696320,
               61: 696320, 62: 696320}


def rewrite_sps(nal, u, reorder, frame_mbs, level=None, profile=None):
    """Return a new SPS NAL whose VUI bitstream_restriction declares max_num_reorder_frames >= reorder (so a
    decoder of the raw stream does not have to guess the output delay), optionally with a new level_idc.
    Returns None when the original SPS already says enough. Bit positions come from ffmpeg's trace of the SPS."""
    lvl = level if level is not None else v(u, 'level_idc')
    dpb_max = min(MAX_DPB_MBS.get(lvl, 696320) // frame_mbs, 16)
    old_reorder = v(u, 'max_num_reorder_frames')
    if (old_reorder is not None and old_reorder >= reorder) and level is None and profile is None:
        return None
    r = BitStream(unescape(nal))
    if profile is not None:  # only between profiles whose SPS syntax is identical (checked by the caller)
        overwrite(r, BitStream(f'uint:8={profile}'), 8)
    if level is not None:
        overwrite(r, BitStream(f'uint:8={level}'), u['f']['level_idc'][0])
    if old_reorder is not None and old_reorder >= reorder:
        return escape(r.bytes)
    # motion_vectors_over_pic_boundaries=1, max_bytes_per_pic_denom=0 and max_bits_per_mb_denom=0 (no limit),
    # log2_max_mv_length 15/15, max_num_reorder_frames, max_dec_frame_buffering
    restr = BitStream(f'0b1, ue=0, ue=0, ue=15, ue=15, ue={reorder}, ue={max(dpb_max, reorder, v(u, "max_num_ref_frames"))}')
    if old_reorder is not None:  # replace the last two fields
        cut = u['f']['max_num_reorder_frames'][0]
        dpb = max(v(u, 'max_dec_frame_buffering'), reorder)
        b = r[:cut] + BitStream(f'ue={reorder}, ue={dpb}')
    elif v(u, 'bitstream_restriction_flag') is not None:  # flag present and 0: it is the last VUI field
        cut = u['f']['bitstream_restriction_flag'][0]
        b = r[:cut] + BitStream('0b1') + restr  # bitstream_restriction_flag=1 + fields
    else:  # no VUI: add one holding only bitstream_restriction
        cut = u['f']['vui_parameters_present_flag'][0]
        b = r[:cut] + BitStream('0b1, 0b0, 0b0, 0b0, 0b0, 0b0, 0b0, 0b0, 0b0, 0b1') + restr
    b.append('0b1'); b.append(zeros(-len(b) % 8))
    return escape(b.bytes)


# Table A-1 (Rec. ITU-T H.264 06/2019): level_idc -> (MaxMBPS, MaxFS, MinCR)
A1 = {9: (1485, 99, 2), 10: (1485, 99, 2), 11: (3000, 396, 2), 12: (6000, 396, 2), 13: (11880, 396, 2), 20: (11880, 396, 2),
      21: (19800, 792, 2), 22: (20250, 1620, 2), 30: (40500, 1620, 2), 31: (108000, 3600, 4), 32: (216000, 5120, 4),
      40: (245760, 8192, 4), 41: (245760, 8192, 2), 42: (522240, 8704, 2), 50: (589824, 22080, 2), 51: (983040, 36864, 2),
      52: (2073600, 36864, 2), 60: (4177920, 139264, 2), 61: (8355840, 139264, 2), 62: (16711680, 139264, 2)}


def sei_msgs(nal):
    """[(payloadType, payload bytes)] of an SEI NAL unit (7.3.2.3.1)."""
    rb, i, out = unescape(nal)[1:], 0, []
    while i < len(rb) and not (i == len(rb) - 1 and rb[i] == 0x80):
        t = 0
        while rb[i] == 0xFF: t += 255; i += 1
        t += rb[i]; i += 1
        z = 0
        while rb[i] == 0xFF: z += 255; i += 1
        z += rb[i]; i += 1
        out.append((t, rb[i:i + z])); i += z
    return out


def sei_nal(msgs):
    b = bytearray([0x06])
    for t, pl in msgs:
        for x in (t, len(pl)):
            while x >= 255: b.append(0xFF); x -= 255
            b.append(x)
        b += pl
    b.append(0x80)
    return escape(bytes(b))


def put_bits(payload, pos, n, value):
    r = BitStream(payload)
    overwrite(r, BitStream(f'uint:{n}={value}'), pos)
    return r.bytes


def timing_sei(sps_u, pics, synth, copies, d_N, E, N, space, level, profile, mbs=None, extra=0):
    """Picture timing SEI for every synthesized access unit and a buffering period SEI for the new IDR, when the
    source carries them (D.2.2: a buffering period SEI in every IDR access unit when NalHrdBpPresentFlag or
    VclHrdBpPresentFlag; D.2.3: a picture timing SEI in every access unit when CpbDpbDelaysPresentFlag or
    pic_struct_present_flag).

    Values (C.1.2, D.2.3), in clock ticks t_c: the source's nominal removal times R and output times O = R + dpb_output_delay
    are reconstructed from its own SEI. Copied access units keep R and O. The synthesized ones are removed before the
    first copied one, spaced by the source's usual removal interval (with --space: at least the interval A.3.1 d)
    needs for their size), and never after their own output time; a synthesized copy of a shown picture keeps the
    original's output time; hidden ones are output as soon as they are removed, in POC order (D.2.3: output order by
    dpb_output_delay must equal POC order). cpb_removal_delay counts from the new IDR (the new buffering period), so the
    copied access units up to the source's next buffering period get theirs re-counted from it (SEI rewritten; slices
    untouched). The buffering period message is the source's last one before the cut, unchanged: D.2.2 requires
    initial_cpb_removal_delay + offset constant over the coded video sequence, and the source's later buffering
    periods, copied unchanged, carry that sum. Whether the CPB can actually hold the synthesized access units is a
    separate question (C.3): an access unit larger than the CPB can never conform; counted in the summary.
    v5: the spacing also keeps every removal interval >= Max(PicSizeInMbs / MaxMBPS, fR) (A.3.1 a / A.3.2 a), and
    `extra` clock ticks are added before the first synthesized access unit's successor (the new IDR is removed that
    much earlier, everything after it keeps its place): main() raises it until the C.1 arrival model (hrd_check)
    shows no underflow. res['sched'] holds the removal ticks and buffering period payloads per output access unit."""
    res = dict(sei={}, patch={}, summary={})
    S = res['summary']
    for p in pics:
        for nal, u in p['prefix']:
            if nal[0] & 0x1f == 6:
                for t, pl in sei_msgs(nal):
                    if t == 1: p['pt'] = (nal, pl)
                    if t == 0: p['bp'] = (nal, pl)
    nal_hrd, vcl_hrd = v(sps_u, 'nal_hrd_parameters_present_flag', 0), v(sps_u, 'vcl_hrd_parameters_present_flag', 0)
    hrd, ps_flag = nal_hrd or vcl_hrd, v(sps_u, 'pic_struct_present_flag', 0)
    n_pt, n_bp, n_all = sum(1 for p in pics if 'pt' in p), sum(1 for p in pics if 'bp' in p), len(pics)
    if DOFF:  # v9 bounded path: the counts are over the whole stream; the samples before the window carry none (mp4_window)
        if n_pt or n_bp:
            raise WindowFallback('the window carries timing SEI (the whole-stream counts in the summary start before it)')
        n_all = WIN['n']
    S.update(source_pt=f'{n_pt}/{n_all}', source_bp=n_bp, hrd=bool(hrd), pic_struct=bool(ps_flag))
    if not (hrd or ps_flag):
        return res
    write_pt = n_pt == len(pics)
    bp_src = [p['bp'] for p in pics[:E] if 'bp' in p] or [p['bp'] for p in pics if 'bp' in p]
    write_bp = bool(hrd and bp_src)
    if not write_pt and not write_bp:
        S['note'] = 'the source itself carries no picture timing / buffering period SEI: none written'
        return res
    msgs = {k: [] for k in range(len(synth))}
    if write_bp:
        msgs[0].append((0, bp_src[-1][1]))
    if write_pt:
        tmpl = [pics[r['orig']]['pt'][1] if r['orig'] is not None else None for r in synth]
        first_t = next(t for t in tmpl if t is not None)
        tmpl = [t if t is not None else first_t for t in tmpl]
        if not hrd:  # pic_struct only: nothing time-dependent in the payload
            for k in range(len(synth)): msgs[k].append((1, tmpl[k]))
        else:
            L1, L2 = v(sps_u, 'cpb_removal_delay_length_minus1') + 1, v(sps_u, 'dpb_output_delay_length_minus1') + 1
            crd = [BitStream(p['pt'][1])[:L1].uint for p in pics]
            dpo = [BitStream(p['pt'][1])[L1:L1 + L2].uint for p in pics]
            R, O, nb, prev = [None] * len(pics), [None] * len(pics), None, None
            for i, p in enumerate(pics):
                if nb is None and 'bp' not in p:
                    continue
                r = 0 if nb is None else R[nb] + crd[i]
                while prev is not None and r < prev: r += 1 << L1  # cpb_removal_delay is a modulo counter
                R[i], O[i], prev = r, r + dpo[i], r
                if 'bp' in p: nb = i
            need = [r['orig'] for r in synth if r['orig'] is not None] + [c['orig'] for c in copies]
            if any(R[i] is None for i in need):
                S['note'] = 'source timing incomplete (access units before its first buffering period): PT not written'
                return res
            diffs = sorted(b - a for a, b in zip(R, R[1:]) if a is not None and b is not None and b > a)
            counts = Counter(diffs)  # same choice as max(set(diffs), key=diffs.count), without rescanning per value
            delta = max(set(diffs), key=counts.__getitem__) if diffs else 1
            tick = (v(sps_u, 'num_units_in_tick') / v(sps_u, 'time_scale')) if v(sps_u, 'timing_info_present_flag') else None

            tick_f = Fraction(v(sps_u, 'num_units_in_tick'), v(sps_u, 'time_scale')) if tick else None
            lv1b = level == 11 and profile in (66, 77, 88) and v(sps_u, 'constraint_set3_flag', 0)

            def gap(size):
                g = delta
                if space and tick and level in A1:
                    MaxMBPS, _, MinCR = A1[level]
                    if lv1b:
                        MaxMBPS = 1485  # level 1b (Table A-1)
                    fR = Fraction(1, 300) if level >= 60 else Fraction(1, 172)
                    if mbs:  # A.3.1 a / A.3.2 a, every profile
                        g = max(g, -(-max(Fraction(mbs, MaxMBPS), fR) // tick_f))
                    if profile in (66, 77, 88, 100):  # A.3.1 d / A.3.3 j
                        g = max(g, -(-int(size * MinCR / (384 * MaxMBPS) / tick * 1e9) // int(1e9)))
                return g
            sizes = [sum(len(n) + 4 for n in r['vcl']) for r in synth]
            Rp, lim = [None] * len(synth), (R[copies[0]['orig']] if copies else max(r for r in R if r is not None) + delta)
            lim -= gap(sum(len(n) + 4 for n in copies[0]['vcl']) if copies else 0)
            for k in range(len(synth) - 1, -1, -1):
                i = synth[k]['orig']
                Rp[k] = min(lim, O[i]) if (i is not None and pics[i]['disp'] >= N) else lim
                lim = Rp[k] - gap(sizes[k])
            Rp[0] -= extra
            # output times: shown synthesized pictures keep the original's; hidden ones in POC order, from removal on
            period0 = pics[E]['okey'][0] if E < len(pics) else None
            items = [((-1, -1) if r['orig'] is None else pics[r['orig']]['okey'], 's', k) for k, r in enumerate(synth)]
            items += [(pics[c['orig']]['okey'], 'c', k) for k, c in enumerate(copies) if pics[c['orig']]['okey'][0] == period0]
            Op, last, conflicts = [None] * len(synth), None, []
            for key, kind, k in sorted(items):
                if kind == 's':
                    i = synth[k]['orig']
                    o = O[i] if (i is not None and pics[i]['disp'] >= N) else (Rp[k] if last is None else max(Rp[k], last + 1))
                    Op[k] = o
                else:
                    o = O[copies[k]['orig']]
                if last is not None and o <= last:
                    conflicts.append(f'output order: {kind}{k} at {o} <= {last}')
                last = o if last is None else max(last, o)
            for k in range(len(synth)):
                d = Op[k] - Rp[k]
                if not 0 <= d < (1 << L2):
                    conflicts.append(f'dpb_output_delay {d} out of range for synthesized AU {k}')
                if not 0 <= Rp[k] - Rp[0] < (1 << L1):
                    conflicts.append(f'cpb_removal_delay {Rp[k] - Rp[0]} out of range for synthesized AU {k}')
                pl = put_bits(tmpl[k], 0, L1, (Rp[k] - Rp[0]) % (1 << L1))
                pl = put_bits(pl, L1, L2, d % (1 << L2))
                msgs[k].append((1, pl))
            # copied access units up to (and including) the source's next buffering period: count from the new IDR
            for k, c in enumerate(copies):
                p = pics[c['orig']]
                if 'pt' not in p: break
                nal, pl = p['pt']
                new = sei_nal([(t, put_bits(x, 0, L1, (R[c['orig']] - Rp[0]) % (1 << L1)) if t == 1 else x)
                               for t, x in sei_msgs(nal)])
                if new != nal:
                    res['patch'][(k, nal)] = new
                if not 0 <= R[c['orig']] - Rp[0] < (1 << L1):
                    conflicts.append(f'cpb_removal_delay {R[c["orig"]] - Rp[0]} out of range for copied AU {k}')
                if 'bp' in p: break
            S.update(removal_ticks=[r - Rp[0] for r in Rp], output_ticks=[o - Rp[0] for o in Op], delta_ticks=delta,
                     conflicts=conflicts, copied_pt_rewritten=len(res['patch']), extra_lead_ticks=extra)
            if write_bp:
                res['sched'] = dict(X=Rp + [R[c['orig']] for c in copies], tc=tick_f,
                                    bp=[bp_src[-1][1]] + [None] * (len(synth) - 1) +
                                       [pics[c['orig']]['bp'][1] if 'bp' in pics[c['orig']] else None for c in copies])
            # C.3: the whole access unit sits in the CPB at its removal time, so an access unit bigger than the CPB
            # can never conform, whatever the delays
            sc_, cs = ('', 'cpb_size_value_minus1[0]')
            if v(sps_u, cs) is not None:
                cpb = (v(sps_u, cs) + 1) * 2 ** (4 + v(sps_u, 'cpb_size_scale'))
                br = (v(sps_u, 'bit_rate_value_minus1[0]') + 1) * 2 ** (6 + v(sps_u, 'bit_rate_scale'))
                S.update(cpb_size_bits=cpb, bit_rate=br, au_bits=[z * 8 for z in sizes],
                         aus_larger_than_cpb=sum(1 for z in sizes if z * 8 > cpb))
    for k, m in msgs.items():
        if m:
            res['sei'][k] = [sei_nal(m)]
    S.update(pt_written=write_pt, bp_written=write_bp)
    return res


def hrd_sets(sps_u):
    """[(name, fields)] for the NAL and VCL hrd_parameters() of the SPS VUI (E.1.2), in that order"""
    seq, out = sps_u['seq'], []
    for i, (n, val) in enumerate(seq):
        if n in ('nal_hrd_parameters_present_flag', 'vcl_hrd_parameters_present_flag') and val:
            d = {}
            for n2, v2 in seq[i + 1:]:
                if n2 in d or n2 in ('vcl_hrd_parameters_present_flag', 'low_delay_hrd_flag'):
                    break
                d[n2] = v2
            out.append((n[:3], d))
    return out


def bp_values(payload, sets):
    """{set: (initial_cpb_removal_delay, initial_cpb_removal_delay_offset)} of SchedSelIdx 0 from a buffering period
    SEI payload (D.1.2)"""
    r, out = reader(payload), {}
    r.read('ue')  # seq_parameter_set_id
    for name, d in sets:
        L = d['initial_cpb_removal_delay_length_minus1'] + 1
        vals = [(r.read(f'uint:{L}'), r.read(f'uint:{L}')) for _ in range(d['cpb_cnt_minus1'] + 1)]
        out[name] = vals[0]
    return out


def hrd_check(sets, X, bits, bps, tc):
    """Hand-built C.1 / C.3 model (not a reference verifier), SchedSelIdx 0 of each HRD set, HRD initialised at access
    unit 0 (which carries a buffering period). X: nominal removal time of every access unit in clock ticks (any
    origin); bits[set]: bits per access unit (NAL: every byte of the byte stream, Type II; VCL: VCL and filler data NAL
    units, Type I); bps: buffering period values per access unit or None. tr,n(n) = initial_cpb_removal_delay(0) / 90000
    + (X(n) - X(0)) * tc (C-8, C-9). Arrival: CBR tai(n) = taf(n-1); VBR Max(taf(n-1), tai,earliest(n)) (C-3..C-5);
    taf = tai + b / BitRate (C-6). Underflow: tr,n(n) < taf(n) (C.3 3). Overflow: bits in the CPB just before a removal
    > CpbSize (C.3 2)."""
    res = {}
    for name, d in sets:
        BR = (d['bit_rate_value_minus1[0]'] + 1) * 2 ** (6 + d['bit_rate_scale'])
        CPB = (d['cpb_size_value_minus1[0]'] + 1) * 2 ** (4 + d['cpb_size_scale'])
        cbr, b = d['cbr_flag[0]'], bits[name]
        tr = [Fraction(bps[0][name][0], 90000) + (x - X[0]) * tc for x in X]
        tai, taf, under, cur = [], [], [], bps[0][name]
        for n in range(len(X)):
            if n == 0:
                ai = Fraction(0)
            elif cbr:
                ai = taf[-1]
            else:
                early = tr[n] - Fraction(bps[n][name][0] if bps[n] else sum(cur), 90000)
                ai = max(taf[-1], early)
            if bps[n]:
                cur = bps[n][name]
            af = ai + Fraction(b[n], BR)
            tai.append(ai); taf.append(af)
            if tr[n] < af:
                under.append(n)
        over, removed, j, done = [], 0, 0, 0
        for n in range(len(X)):
            while j < len(X) and taf[j] <= tr[n]:
                done += b[j]; j += 1
            part = min(Fraction(b[j]), (tr[n] - tai[j]) * BR) if j < len(X) and tai[j] < tr[n] else 0
            if done + part - removed > CPB:
                over.append(n)
            removed += b[n]
        res[name] = dict(underflow=under, overflow=over, bit_rate=BR, cpb_size=CPB, cbr=cbr,
                         aus_larger_than_cpb=sum(1 for x in b if x > CPB))
    return res


def refuse(msg):
    sys.stderr.write('REFUSED: ' + msg + '\n')
    sys.exit(3)


def reorder_depth(keys):
    """max over k of the number of keys before position k that are greater than keys[k] (the reorder depth of an
    output order given in decode order). Counted with a Fenwick tree over the keys' ranks: O(n log n); v5 compared
    every pair, which grew with the square of the picture count."""
    rank = {key: r for r, key in enumerate(sorted(set(keys)), 1)}
    tree, best = [0] * (len(rank) + 1), 0
    for k, key in enumerate(keys):
        r, not_greater = rank[key], 0
        while r:
            not_greater += tree[r]; r -= r & -r
        best = max(best, k - not_greater)
        r = rank[key]
        while r < len(tree):
            tree[r] += 1; r += r & -r
    return best


def copy_unchanged(pics, tail_nals, sps_u, sps, outp, t0, parse, end=None, N=0):
    """N=0 on a stream whose first picture in decode order is an IDR that is also shown first: the cut is the source,
    so every NAL unit is copied unchanged (v5 synthesized a raw picture of frame 0 here too; on a source with HRD
    parameters that could give an exit 4 the source itself does not earn). As in every cut, an SPS that does not
    declare the stream's reorder depth gets a VUI max_num_reorder_frames (rewrite_sps; --keep-sps: never), so a decoder
    of the raw stream does not have to grow its reorder buffer mid-stream. Same output files and summary keys as a
    normal cut."""
    if end:  # T3: the end point B (below the last display index), d_max: nothing after d_max, no non-reference picture shown after B
        pics = [p for k, p in enumerate(pics) if k <= end[1] and (p['nal_ref_idc'] or p['disp'] <= end[0])]
        tail_nals = []
    reorder = max(reorder_depth([p['okey'] for p in pics]), JOIN_REORDER)
    sub = {}
    if '--keep-sps' not in sys.argv:
        for p in pics:
            for nal, u in p['prefix']:
                if u['kind'] == 'Sequence Parameter Set' and nal not in sub:
                    sub[nal] = rewrite_sps(nal, u, reorder, sps['wmb'] * sps['hmb']) or nal
    if '--dry' in sys.argv:
        print(json.dumps(dict(N=0, pcm=0, dummies=0, extra_idr=False, max_refs=sps['max_refs'],
                              b_frames=any(p['type'] == 1 for p in pics), copied_unchanged=True)))
        return
    aus, n_out = [], 0  # v9.2: written as it is made
    with open(outp, 'wb') as o:
        for p in pics:
            aus.append((n_out, p['disp']))
            for nal, _ in p['prefix'] + p['slices'] + p['suffix']:
                x = sub.get(nal, nal)
                o.write(b'\x00\x00\x00\x01'); o.write(full(x)); n_out += 4 + len(x)
        for nal, _ in tail_nals:
            o.write(b'\x00\x00\x00\x01'); o.write(full(nal)); n_out += 4 + len(nal)
    ends = [a_[0] for a_ in aus[1:]] + [n_out]
    json.dump({'N': N, 'aus': aus, 'au_bytes': [e_ - a_[0] for a_, e_ in zip(aus, ends)], 'synthesized_aus': 0,
               'pcm_after_aus': [], 'level': v(sps_u, 'level_idc'), 'profile': v(sps_u, 'profile_idc'),
               'pic_mbs': sps['wmb'] * sps['hmb'], 'slices_per_au': [len(p['slices']) for p in pics],
               **(dict(ranges=[dict(A=N, B=end[0], S=0, d_max=end[1], parse_window=parse.get('window'))], range=[0] * len(aus),
                       last_display=end[2]) if end else {})},
              open(outp + '.aus.json', 'w'))
    print(json.dumps(dict(cut_display=N, cut_decode=N, first_kept_decode=N, first_copied_decode=N, synthesized=0,
                          synthesized_types=[], pcm_after_copy=[], dropped_after_copy=[], extra_idr=False, reorder=reorder,
                          sps_rewritten=any(k != x for k, x in sub.items()), pps=None, max_refs=sps['max_refs'], hidden=0, leading_pictures=[],
                          dpb_size=0, pcm_bytes=0, slices_patched=0, level=v(sps_u, 'level_idc'), level_note=None,
                          pcm_slices=0, timing_sei=dict(note='source copied unchanged, with its own timing SEI'),
                          copied_unchanged=True, seconds_total=round(time.time() - t0, 2), seconds_decode=0,
                          seconds_write=0, parse=parse)))


# ---------- v7: where the reference decode starts ----------
# ffmpeg outputs a decoded picture at the latest once more pictures than its reorder delay (at most 16, the largest DPB)
# follow it in decode order, so the shortened decode feeds this many pictures after the last one it must deliver; the
# output of those pictures is never used.
DECODE_MARGIN = 34
X264_SEI = re.compile(rb'x264\s*-\s*core\s*([+-]?\d+)')  # ffmpeg: sscanf(user_data + 16, "x264 - core %d", &build)


class DecodeFallback(Exception):
    """the shortened reference decode cannot be trusted for this cut: use the v6 whole-file decode"""


def decode_shortcut(pics, nals, units, order, need, L_lt):
    """Where the reference decode can start without changing a single decoded sample: (start, end, lead, None), or
    (None, None, None, reason) for the v6 decode of the whole file.

    start is the last IDR at or before the earliest picture to rebuild (every picture the decode must deliver comes at
    or after it, and nothing after an IDR refers back past it: the IDR empties the reference buffer and resets POC and
    frame_num). end is DECODE_MARGIN pictures after the last picture to rebuild. lead are the NAL units put in front of
    the start IDR's own NAL units (after its access unit delimiter): every SPS and PPS id in the version sent last before
    it, SPSs first (the decoder then holds the parameter sets the whole-file decode holds there), and an SEI with the
    last x264 version string before it (ffmpeg keeps that version across IDRs and uses it to decode lossless 8x8 intra
    blocks of High 4:4:4 Predictive streams). Fallback, in this order, when:
      - the first picture of the stream is not an IDR (the stream starts before a recovery point);
      - a picture from the first one up to end has syntax the reference-buffer simulation does not model (MMCO 2-6
        including MMCO 5, a long-term IDR, a list modification to a long-term picture, a frame_num gap: L_lt);
      - before start, an SPS or PPS id is sent with two different contents, or a PPS comes before any SPS of its
        seq_parameter_set_id (ffmpeg's stored parameter sets would then depend on the order of everything before start);
      - an SEI before end carries film grain characteristics (ffmpeg adds grain to the output picture) or cannot be
        parsed."""
    pos = sorted(order[d] for d in need)
    if not pics[0]['idr']:
        return None, None, None, 'the stream does not start with an IDR picture (it starts before a recovery point)'
    start = max(i for i in range(pos[0] + 1) if pics[i]['idr'])
    end = min(len(pics), pos[-1] + 1 + DECODE_MARGIN)
    if L_lt < end:
        return None, None, None, (f'picture {L_lt + DOFF} (decode order) has long-term, MMCO 2-6 or frame_num gap syntax, before '
                                  f'the end of the decoded range ({end})')
    first_nal = (pics[start]['prefix'] + pics[start]['slices'])[0][0]
    end_nal = (pics[end]['prefix'] + pics[end]['slices'])[0][0] if end < len(pics) else None
    inforce, sps_ids, x264, before = {}, set(), None, True
    for nal, u in zip(nals, units):
        if nal is first_nal:
            before = False
        if nal is end_nal:
            break
        t = nal[0] & 0x1f
        if before and t in (7, 8):
            key = ('S', v(u, 'seq_parameter_set_id')) if t == 7 else ('P', v(u, 'pic_parameter_set_id'))
            if key in inforce and inforce[key] != nal:
                return None, None, None, (f'{"SPS" if t == 7 else "PPS"} id {key[1]} is sent with two different contents '
                                          f'before the start IDR')
            if t == 8 and v(u, 'seq_parameter_set_id') not in sps_ids:
                return None, None, None, f'PPS id {key[1]} comes before any SPS it refers to'
            if t == 7:
                sps_ids.add(key[1])
            inforce[key] = nal
        elif t == 6:
            try:
                msgs = sei_msgs(nal)
            except Exception:
                return None, None, None, 'an SEI NAL unit before the end of the decoded range could not be parsed'
            for pt, pl in msgs:
                if pt == 19:
                    return None, None, None, 'film grain characteristics SEI before the end of the decoded range'
                m = X264_SEI.match(pl[16:]) if pt == 5 and before else None
                if m and int(m[1]) > 0:
                    x264 = pl
    lead = [n for k, n in inforce.items() if k[0] == 'S'] + [n for k, n in inforce.items() if k[0] == 'P']
    if x264 is None and WIN is not None and start == 0:
        x264 = WIN['x264']  # v9: the version string the whole stream sends before the window (in its first sample)
    if x264 is not None:
        lead.append(sei_nal([(5, x264)]))
    return start, end, lead, None


# ---------- v9: MP4 input, read from the start IDR on (bounded path) ----------
# The MP4's sample tables are the index a raw Annex B stream lacks: composition times give every picture's display rank,
# the sync-sample table the IDRs, sizes + chunk offsets every sample's bytes. The cut reads only the samples from the
# last IDR at or before the cut picture to the end of the file, converted to Annex B the way ffmpeg's h264_mp4toannexb
# filter converts them (README step 1), and runs the unchanged cut on that window. Every fact the full parse would take
# from before the start IDR is either taken from the tables, not needed (the IDR empties the reference buffer), or
# checked, with the whole-file extraction as the fallback (docs/design/bounded-parse.md). The tables are read from the
# moov here: libavformat's index (PyAV index_entries) carries no composition offsets and is rewritten for edit lists
# (1,803 entries for 1,800 samples on the selfcheck clip), so it does not map one entry to one sample.
class WindowFallback(Exception):
    """the window from the start IDR cannot be shown to give the whole-file cut: extract the whole file instead"""


def _boxes(f, start, end):
    """(type, payload start, end) of the boxes in f[start:end]"""
    import struct
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        size, typ = struct.unpack('>I4s', f.read(8))
        hdr = 8
        if size == 1:
            size, hdr = struct.unpack('>Q', f.read(8))[0], 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            raise WindowFallback(f'box {typ!r} at byte {pos} runs past its parent')
        yield typ.decode('latin-1'), pos + hdr, pos + size
        pos += size


def _arr(buf, fmt, n, off=0):
    import array
    a = array.array(fmt)
    a.frombytes(buf[off:off + n * a.itemsize])
    if len(a) != n: raise WindowFallback('a sample table is shorter than its entry count')
    if sys.byteorder == 'little': a.byteswap()
    return a


def mp4_index(path):
    """the first video track: dict(n, sizes, offsets, cts, sync, length_size, sps, pps)"""
    import struct
    f = open(path, 'rb')
    end = os.fstat(f.fileno()).st_size
    top = {}
    for t, a, b in _boxes(f, 0, end):
        top.setdefault(t, (a, b))
    if 'moov' not in top: raise WindowFallback('no moov box')
    if 'moof' in top: raise WindowFallback('fragmented MP4 (moof)')

    def child(rng, typ):
        return next(((a, b) for t, a, b in _boxes(f, *rng) if t == typ), None) if rng else None

    def data(rng):
        f.seek(rng[0]); return f.read(rng[1] - rng[0])
    for t, a, b in _boxes(f, *top['moov']):
        if t != 'trak': continue
        mdia = child((a, b), 'mdia')
        hd = child(mdia, 'hdlr')
        if not hd or data(hd)[8:12] != b'vide': continue
        stbl = child(child(mdia, 'minf'), 'stbl')
        tb = {t2: data((a2, b2)) for t2, a2, b2 in _boxes(f, *stbl)}
        # v9.1: the edit list and the timescales, for the extraction's picture count before the window (mp4_window)
        el = child(child((a, b), 'edts'), 'elst')
        mdhd = data(child(mdia, 'mdhd'))
        mvhd = child(top['moov'], 'mvhd')
        tb['_elst'] = data(el) if el else None
        tb['_mts'] = struct.unpack('>I', mdhd[20:24] if mdhd[0] == 1 else mdhd[12:16])[0]
        mv = data(mvhd) if mvhd else b''
        tb['_vts'] = struct.unpack('>I', mv[20:24] if mv[:1] == b'\x01' else mv[12:16])[0] if len(mv) >= 24 else None
        break
    else:
        raise WindowFallback('no video track')
    f.close()
    for need in ('stsd', 'stsz', 'stts'):
        if need not in tb: raise WindowFallback(f'no {need} box')
    stsd = tb['stsd']
    if struct.unpack('>I', stsd[4:8])[0] != 1: raise WindowFallback('more than one sample description')
    if stsd[12:16] not in (b'avc1', b'avc3'): raise WindowFallback(f'sample entry {stsd[12:16]!r} is not avc1/avc3')
    k = stsd.find(b'avcC', 16 + 78)  # visual sample entry: 8 + 78 bytes before its child boxes
    if k < 0: raise WindowFallback('no avcC')
    ext = stsd[k + 4:k - 4 + struct.unpack('>I', stsd[k - 4:k])[0]]
    if len(ext) < 7: raise WindowFallback('avcC too short')
    length_size, i, sps, pps = (ext[4] & 3) + 1, 6, [], []
    for lst, cnt in ((sps, ext[5] & 0x1f), (pps, None)):
        if cnt is None:
            cnt = ext[i]; i += 1
        for _ in range(cnt):
            n_ = struct.unpack('>H', ext[i:i + 2])[0]
            lst.append(ext[i + 2:i + 2 + n_]); i += 2 + n_
    fixed, n = struct.unpack('>II', tb['stsz'][4:12])
    ne = struct.unpack('>I', tb['stts'][4:8])[0]
    st = _arr(tb['stts'], 'I', 2 * ne, 8)
    dts, t_ = [], 0
    for c, d in zip(st[0::2], st[1::2]):
        for _ in range(c):
            dts.append(t_); t_ += d
    if len(dts) != n: raise WindowFallback('stts and stsz count different samples')
    cts = dts
    if 'ctts' in tb:  # read signed, as ffmpeg's mov demuxer does
        ne = struct.unpack('>I', tb['ctts'][4:8])[0]
        ct = _arr(tb['ctts'], 'i', 2 * ne, 8)
        off = []
        for c, d in zip(ct[0::2], ct[1::2]):
            off.extend([d] * c)
        if len(off) != n: raise WindowFallback('ctts and stsz count different samples')
        cts = [a_ + b_ for a_, b_ in zip(dts, off)]
    sizes = [fixed] * n if fixed else list(_arr(tb['stsz'], 'I', n, 12))
    sync = list(range(n))
    if 'stss' in tb:
        sync = [s_ - 1 for s_ in _arr(tb['stss'], 'I', struct.unpack('>I', tb['stss'][4:8])[0], 8)]
    if 'stco' in tb:
        co = _arr(tb['stco'], 'I', struct.unpack('>I', tb['stco'][4:8])[0], 8)
    elif 'co64' in tb:
        co = _arr(tb['co64'], 'Q', struct.unpack('>I', tb['co64'][4:8])[0], 8)
    else:
        raise WindowFallback('no chunk offset table')
    if 'stsc' not in tb: raise WindowFallback('no stsc box')
    ne = struct.unpack('>I', tb['stsc'][4:8])[0]
    sc = _arr(tb['stsc'], 'I', 3 * ne, 8)
    offsets = []
    for e_ in range(ne):
        lc = sc[3 * (e_ + 1)] if e_ + 1 < ne else len(co) + 1
        for ch in range(sc[3 * e_], lc):
            o = co[ch - 1]
            for _ in range(sc[3 * e_ + 1]):
                if len(offsets) == n: break
                offsets.append(o); o += sizes[len(offsets) - 1]
    if len(offsets) != n: raise WindowFallback('stsc and the chunk offsets do not cover every sample')
    elst = None
    if tb['_elst'] is not None:
        e, ver, cnt = tb['_elst'], tb['_elst'][0], struct.unpack('>I', tb['_elst'][4:8])[0]
        fmt, w = ('>QqHH', 20) if ver == 1 else ('>IiHH', 12)
        elst = [struct.unpack(fmt, e[8 + w * k:8 + w * (k + 1)]) for k in range(cnt)]  # (duration, media_time, rate)
    return dict(n=n, sizes=sizes, offsets=offsets, cts=cts, sync=sync, length_size=length_size, sps=sps, pps=pps,
                elst=elst, mts=tb['_mts'], vts=tb['_vts'])


def sample_nals(f, ix, k):
    """the NAL units of sample k (length-prefixed in the file)"""
    f.seek(ix['offsets'][k])
    buf, L, out, i = f.read(ix['sizes'][k]), ix['length_size'], [], 0
    if len(buf) != ix['sizes'][k]: raise WindowFallback(f'sample {k} runs past the end of the file')
    while i < len(buf):
        if i + L > len(buf): raise WindowFallback(f'sample {k}: a NAL length field runs past the sample')
        n_ = int.from_bytes(buf[i:i + L], 'big'); i += L
        if n_ > len(buf) - i: raise WindowFallback(f'sample {k}: a NAL unit runs past the sample')
        if n_: out.append(buf[i:i + n_])
        i += n_
    return out


class AnnexB:
    """ffmpeg's h264_mp4toannexb (libavcodec/bsf/h264_mp4toannexb.c) from its initial state, packet by packet: which
    parameter sets it inserts where, and its start codes (4 bytes for parameter sets and a packet's first NAL unit)."""

    def __init__(self, sps, pps):
        self.sps, self.pps = list(sps), list(pps)  # inserted sets: the avcC's, then the last in-band ones
        self.new_idr, self.sps_seen, self.pps_seen = 1, 0, 0

    def packet(self, nals):
        insps = [x for x in nals if x[0] & 0x1f == 7]
        inpps = [x for x in nals if x[0] & 0x1f == 8]
        if insps: self.sps = insps
        if inpps: self.pps = inpps
        out = bytearray()

        def put(x, four):
            out.extend((b'\x00\x00\x00\x01' if four or not out else b'\x00\x00\x01') + x)
        new_idr, sps_seen, pps_seen = self.new_idr, self.sps_seen, self.pps_seen
        for x in nals:
            t = x[0] & 0x1f
            if t == 7:
                sps_seen = new_idr = 1
            elif t == 8:
                pps_seen = new_idr = 1
                if not sps_seen and self.sps:
                    for y in self.sps: put(y, True)
                    sps_seen = 1
            if not new_idr and t == 5 and len(x) > 1 and x[1] & 0x80:
                new_idr = 1
            if t == 6 and len(x) > 1 and x[1] == 0 and not sps_seen and not pps_seen:
                for y in self.sps: put(y, True)
                for y in self.pps: put(y, True)
                sps_seen, pps_seen = sps_seen or bool(self.sps), pps_seen or bool(self.pps)
            if new_idr and t == 5 and not sps_seen and not pps_seen:
                for y in self.sps + self.pps: put(y, True)
                new_idr = 0
            elif new_idr and t == 5 and sps_seen and not pps_seen:
                for y in self.pps: put(y, True)
            put(x, t in (7, 8))
            if t == 1:
                new_idr, sps_seen, pps_seen = 1, 0, 0
        self.new_idr, self.sps_seen, self.pps_seen = new_idr, sps_seen, pps_seen
        return bytes(out)


def is_mp4(path):
    with open(path, 'rb') as f:
        head = f.read(12)
    return len(head) == 12 and head[4:8] in (b'ftyp', b'moov', b'mdat', b'free', b'wide', b'skip', b'pnot')


def extraction_keeps_all(ix):
    """v9.1: the window's display and decode offsets are the sample count S only if the README extraction (ffmpeg -c copy
    through h264_mp4toannexb) has one picture for every sample before S. Two libavformat / ffmpeg rules can drop samples:
    (1) mov_fix_index (libavformat/mov.c) applies the edit list: samples before the key frame it finds at or before the
    edit's media_time leave the index, and samples whose composition time lies outside the edit [media_time,
    media_time + duration) are flagged AVINDEX_DISCARD_FRAME, which the demuxer turns into AV_PKT_FLAG_DISCARD and
    the CLI drops; (2) the CLI's stream copy drops every packet before the first key frame (no -copy_initial_nonkeyframes,
    fftools of_streamcopy). Both drop nothing when the track's first sample is a sync sample and the edit list is absent or
    one entry at rate 1 whose media_time is the earliest composition time and whose duration covers every sample. Any
    other table falls back to the whole-file path (r_intra_refresh: sample 0 is a non-sync P slice; the extraction has
    448 pictures for 449 samples). The rule is a condition under which the count is provably S, not a model of mov.c."""
    n, cts = ix['n'], ix['cts']
    if ix['sync'][:1] != [0]:
        raise WindowFallback("the track's first sample is not a sync sample (the extraction's stream copy drops the "
                             'samples before the first key frame, so its picture count before the window is not the '
                             'sample count)')
    el = ix['elst']
    if not el:
        return
    edits = [x for x in el if x[1] != -1]
    if len(el) != 1 or len(edits) != 1 or edits[0][2:] != (1, 0):
        raise WindowFallback(f'the edit list {el} is not one entry at rate 1 (mov_fix_index may drop or reorder samples)')
    d_, m_, _, _ = edits[0]
    if m_ != min(cts):
        raise WindowFallback(f'the edit list starts at media time {m_}, not at the earliest composition time {min(cts)} '
                             '(mov_fix_index discards the samples shown before it)')
    if d_ and ix['vts'] and m_ + d_ * ix['mts'] / ix['vts'] < max(cts) + 1:
        raise WindowFallback('the edit list ends before the last sample is shown (mov_fix_index discards the rest)')


def mp4_window(path, N, out_path, end=None):
    """write the Annex B window for display index N (samples S..end through the filter from its initial state, S the
    last sync sample at or before the cut picture); returns what main() checks after its parse. end: the end point B
    (display index, --end=B): when it is below the last display index the window stops before the first IDR sample
    after the picture decoded last among [N, B] (d_max), so the read is bounded at the other end too (T3, section 3)"""
    ix = mp4_index(path)
    n, cts = ix['n'], ix['cts']
    extraction_keeps_all(ix)
    if not 0 <= N < n: raise WindowFallback(f'N={N} is outside the {n} samples (the whole-file path gives the refusal)')
    if len(set(cts)) != n: raise WindowFallback('two samples share a composition time')
    d_N = sorted(range(n), key=cts.__getitem__)[N]
    # S: the last sync sample at or before the cut picture whose picture is an IDR (an open-GOP stream also marks its
    # recovery-point I pictures as sync samples: those are skipped, one sample read each)
    f = open(path, 'rb')
    S = first = k1 = None
    for s_ in sorted((s for s in ix['sync'] if s <= d_N), reverse=True):
        nl = sample_nals(f, ix, s_)
        k_ = next((j for j, x in enumerate(nl) if x[0] & 0x1f in (1, 5)), None)
        if k_ is not None and nl[k_][0] & 0x1f == 5:
            S, first, k1 = s_, nl, k_
            break
    if S is None: raise WindowFallback('no sync sample at or before the cut picture is an IDR picture')
    # v9.2: Baseline (without constraint_set1) and Extended profile streams may carry arbitrary slice order, redundant
    # pictures and (Extended) SP/SI slices before S, which the whole-file path refuses: those profiles fall back
    # (A.2.1-A.2.3; Main, High and Constrained Baseline forbid all three)
    for x in [y for y in first[:k1] if y[0] & 0x1f == 7] + list(ix['sps']):
        if len(x) > 2 and (x[1] == 88 or (x[1] == 66 and not x[2] & 0x40)):
            raise WindowFallback(f'profile_idc {x[1]} allows arbitrary slice order, redundant pictures or SP/SI slices '
                                 'before the window (the whole-file path refuses them)')
    if S and min(cts[S:]) <= max(cts[:S]):
        raise WindowFallback('a sample before the start IDR is shown after one from it on')
    last = n - 1  # the window's last sample
    if end is not None:
        if not N <= end < n: raise WindowFallback(f'end point {end} is outside {N}..{n - 1} (the whole-file path gives the refusal)')
        if end < n - 1:
            rank = sorted(range(n), key=cts.__getitem__)
            d_max = max(rank[N:end + 1])
            del rank
            for s_ in sorted(x for x in ix['sync'] if x > d_max):  # the first IDR sample after d_max ends the window
                nl = sample_nals(f, ix, s_)
                if any(x[0] & 0x1f == 5 for x in nl):
                    last = s_ - 1
                    break
            if last < n - 1 and min(cts[last + 1:]) <= max(cts[S:last + 1]):
                raise WindowFallback('a sample after the window is shown before one in it')
    # the filter's state at S equals its initial state when S carries its own SPS and PPS before its first slice, or
    # when no sample before S carries parameter sets (checked on sample 0 and sample S-1: see the design doc)
    own = {x[0] & 0x1f for x in first[:k1]} >= {7, 8}
    first_sps, x264 = None, None
    if S:
        for k in sorted({0, S - 1}):
            if not own and any(x[0] & 0x1f in (7, 8) for x in sample_nals(f, ix, k)):
                raise WindowFallback(f'sample {k}, before the start IDR, carries in-band parameter sets')
        s0 = sample_nals(f, ix, 0)
        k0 = next((j for j, x in enumerate(s0) if x[0] & 0x1f in (1, 5)), len(s0))
        # v9.3: the whole-file path's 'B picture ... with an empty list 1' needs a B picture decoded while its simulated
        # reference buffer is empty. That buffer only empties at an IDR, which puts itself back, and every reference
        # picture appends itself after MMCO 1 / the sliding window (pcmcut.py, 'DPB simulation over the whole stream':
        # `dpb = []` / `dpb.remove` are always followed by `dpb.append(i)`; max(max_refs, 1) keeps one), so it is
        # empty only before the stream's first reference picture. Sample 0 is that first picture: when it is a
        # reference picture without a B slice, no picture before S can be refused that way; otherwise fall back.
        sl0 = [x for x in s0 if x[0] & 0x1f in (1, 5)]
        def slice_type(x):  # first_mb_in_slice, then slice_type (7.3.3)
            r = _R(unescape(x[1:17]))
            r.ue()
            return r.ue() % 5
        try:
            b0 = [slice_type(x) for x in sl0]
        except LightFallback:
            b0 = None
        if not sl0 or not s0[k0][0] & 0x60 or b0 is None or 1 in b0:
            raise WindowFallback("sample 0's picture is not a reference picture without B slices (the whole-file path "
                                 "may refuse a B picture before the first reference picture: 'empty list 1')")
        first_sps = next((x for x in s0[:k0] if x[0] & 0x1f == 7), None) or (ix['sps'][0] if ix['sps'] else None)
        for x in s0:
            if x[0] & 0x1f == 6:
                try:
                    msgs = sei_msgs(x)
                except Exception:
                    raise WindowFallback('an SEI in the first sample could not be parsed')
                for pt, pl in msgs:
                    if pt in (0, 1):
                        raise WindowFallback('the first sample carries timing SEI (buffering period / picture timing)')
                    m = X264_SEI.match(pl[16:]) if pt == 5 else None
                    if m and int(m[1]) > 0: x264 = pl
    bsf = AnnexB(ix['sps'], ix['pps'])
    with open(out_path, 'wb') as o:
        o.write(bsf.packet(first))
        for k in range(S + 1, last + 1):
            o.write(bsf.packet(sample_nals(f, ix, k)))
    f.close()
    return dict(S=S, n=n, last=last, cts=cts[S:last + 1], first_sps=first_sps, x264=x264, own_ps=own)


def _set_id(x):
    """the id a parameter set NAL unit defines (SPS: seq_parameter_set_id; PPS: pic_parameter_set_id)"""
    r = _R(unescape(x[4:12] if x[0] & 0x1f == 7 else x[1:9]), short=ValueError)
    return r.ue()


def active_sets(f, ix, s):
    """T4: the SPS and PPS in effect at sample s, by id: the avcC's, replaced by the in-band sets of sample 0, of every
    sync sample before s and of sample s-1, in that order (parameter sets are read at those samples only), then by the
    sets sample s carries before its first slice. Returns ({id: SPS}, {id: PPS})."""
    sps, pps = {}, {}

    def take(nals):
        for x in nals:
            if x[0] & 0x1f in (7, 8) and len(x) > (4 if x[0] & 0x1f == 7 else 1):  # a PPS can be 4 bytes or fewer
                try:
                    (sps if x[0] & 0x1f == 7 else pps)[_set_id(x)] = x
                except ValueError:
                    pass
    take(list(ix['sps']) + list(ix['pps']))
    for k in sorted({0, max(s - 1, 0)} | {x for x in ix['sync'] if x < s}):
        if k < s: take(sample_nals(f, ix, k))
    own = sample_nals(f, ix, s)
    k1 = next((j for j, x in enumerate(own) if x[0] & 0x1f in (1, 5)), len(own))
    take(own[:k1])
    return sps, pps


def write_span(f, ix, S, last, out_path):
    """T4: samples S..last as Annex B; access unit 0 carries, before its first slice, every SPS and PPS in effect at S
    (active_sets) that sample S does not carry itself there; every other NAL unit as it is in the file"""
    sps, pps = active_sets(f, ix, S)
    first = sample_nals(f, ix, S)
    k1 = next((j for j, x in enumerate(first) if x[0] & 0x1f in (1, 5)), len(first))
    have = set(first[:k1])
    add_s = [x for _, x in sorted(sps.items()) if x not in have]
    add_p = [x for _, x in sorted(pps.items()) if x not in have]
    j_s = next((j for j, x in enumerate(first[:k1]) if x[0] & 0x1f in (7, 8)), k1)
    first = first[:j_s] + add_s + first[j_s:k1] + add_p + first[k1:]
    bsf = AnnexB([], [])
    with open(out_path, 'wb') as o:
        o.write(bsf.packet(first))
        for k in range(S + 1, last + 1):
            o.write(bsf.packet(sample_nals(f, ix, k)))


def mp4_copy_window(path, N, out_path, end=None):
    """T4, the copy piece (METHOD 3.12): the window for a byte copy from display index N, which must be an IDR sync
    sample shown before every sample after it and after every sample before it. Only what the copy needs is checked
    here: the exact method's rules about whether a window stands for the whole stream (mp4_window) do not apply to it.
    The SPS and PPS in effect at N are written in access unit 0 (write_span). end: as mp4_window."""
    ix = mp4_index(path)
    n, cts = ix['n'], ix['cts']
    if not 0 <= N < n: raise WindowFallback(f'N={N} is outside the {n} samples')
    if len(set(cts)) != n: raise WindowFallback('two samples share a composition time')
    rank = sorted(range(n), key=cts.__getitem__)
    S = rank[N]
    with open(path, 'rb') as f:
        if S not in ix['sync'] or not any(x[0] & 0x1f == 5 for x in sample_nals(f, ix, S)):
            raise WindowFallback(f'display index {N} is not an IDR sync sample')
        if S != N or (S and min(cts[S:]) <= max(cts[:S])):
            raise WindowFallback(f'the IDR at {N} is not first in output order from it on')
        last = n - 1
        if end is not None:
            if not N <= end < n: raise WindowFallback(f'end point {end} is outside {N}..{n - 1}')
            if end < n - 1:
                d_max = max(rank[N:end + 1])
                for s_ in sorted(x for x in ix['sync'] if x > d_max):  # the first IDR sample after d_max ends the window
                    if any(x[0] & 0x1f == 5 for x in sample_nals(f, ix, s_)):
                        last = s_ - 1
                        break
                if last < n - 1 and min(cts[last + 1:]) <= max(cts[S:last + 1]):
                    raise WindowFallback('a sample after the window is shown before one in it')
        write_span(f, ix, S, last, out_path)
    return dict(S=S, n=n, last=last, cts=cts[S:last + 1], first_sps=None, x264=None, own_ps=True)


def extract_whole(path, out_path):
    """README step 1: the whole first video track through ffmpeg's own h264_mp4toannexb"""
    p = subprocess.run([FF, '-hide_banner', '-v', 'error', '-y', '-i', path, '-map', '0:v:0', '-c', 'copy',
                        '-bsf:v', 'h264_mp4toannexb', '-f', 'h264', out_path], capture_output=True, text=True)
    if p.returncode:
        refuse(f'ffmpeg could not extract the H.264 stream from the MP4: {p.stderr.strip()[-300:]}')


# ---------- main ----------
END_B = next((int(a.split('=', 1)[1]) for a in sys.argv if a.startswith('--end=')), None)  # T3: the end point B
RANGES = next((a.split('=', 1)[1] for a in sys.argv if a.startswith('--ranges=')), None)  # T3: the join (join_main)
# T3 join, internal (set by join_main on its per-range calls only): a floor for the reorder depth written into the SPS, so
# every range carries the same SPS, and the idr_pic_id of the tool's IDRs (1 after a range that ends on an IDR with id 0)
JOIN_REORDER = int(next((a.split('=', 1)[1] for a in sys.argv if a.startswith('--join-reorder=')), 0))
JOIN_IDR_PIC_ID = int(next((a.split('=', 1)[1] for a in sys.argv if a.startswith('--join-idr-pic-id=')), 0))
COPY_IDR = '--copy-from-idr' in sys.argv  # T4, internal: the smart cut's copy piece (smartcut.py)
SPEED = int(next((a.split('=', 1)[1] for a in sys.argv if a.startswith('--speed=')), 0))  # T4: 0 exact .. 100 smart (PROPOSAL)
DOFF = 0  # v9: decode index of the window's first picture in the whole stream (0 unless the MP4 bounded path runs)
WIN = None  # v9: what mp4_window found, for the checks after the parse


def main():
    """T4: --speed=V chooses the method (smartcut.py); the exact method below runs as before and its output files are
    unchanged; its stdout summary gains the method fields"""
    if '--help' in sys.argv or '-h' in sys.argv[1:]:
        print(__doc__)
        return
    pi = next((i for i, a in enumerate(sys.argv) if i and not a.startswith('--')), None)
    if pi is not None and not COPY_IDR and not is_mp4(sys.argv[pi]):
        import remuxin  # T6: H.264 in Matroska/WebM, MPEG-TS or another MOV-family file is remuxed to MP4 first
        path, rep = remuxin.prepare(sys.argv[pi], 'pcmcut.py')
        if rep is not None:
            sys.argv[pi] = path
            return remuxin.with_field(_dispatch, 'remux', rep)
    return _dispatch()


def _dispatch():
    if COPY_IDR or '--dry' in sys.argv:
        return main_exact()
    import smartcut
    return smartcut.dispatch(sys.modules[__name__], main_exact)



def main_exact():
    """v9: an MP4 input is cut from a window that starts at the IDR before the cut picture; when a check after the parse
    shows the window cannot stand for the whole stream, the cut runs again on the whole-file extraction"""
    import atexit, shutil, tempfile
    pos = [a for a in sys.argv[1:] if not a.startswith('--')]
    if RANGES is not None:
        return join_main(pos)
    if not is_mp4(pos[0]):
        return _main(pos[0], None)
    td = tempfile.mkdtemp(prefix='pcmcut-')
    atexit.register(shutil.rmtree, td, True)
    win_path, whole_path = os.path.join(td, 'window.h264'), os.path.join(td, 'whole.h264')
    t0 = time.time()
    global DOFF, WIN
    if COPY_IDR:  # T4: the copy piece has its own window and no whole-file path (METHOD 3.12)
        try:
            WIN = mp4_copy_window(pos[0], int(pos[1]), win_path, END_B)
            DOFF = WIN['S']
            return _main(win_path, dict(path='bounded', start_sample=DOFF, samples=WIN['last'] + 1 - DOFF, fallback=None,
                                        copy_piece=True, **(dict(end_sample=WIN['last']) if END_B is not None else {})), t0)
        except WindowFallback as ex:
            refuse(f'the copy piece: {ex}')
    try:
        if '--full-parse' in sys.argv: raise WindowFallback('--full-parse')
        WIN = mp4_window(pos[0], int(pos[1]), win_path, END_B)
    except WindowFallback as ex:
        WIN, why = None, str(ex)
    if WIN is not None:
        DOFF = WIN['S']
        try:
            return _main(win_path, dict(path='bounded', start_sample=DOFF, samples=WIN['last'] + 1 - DOFF, fallback=None,
                                        **(dict(end_sample=WIN['last']) if END_B is not None else {})), t0)
        except WindowFallback as ex:
            why = str(ex)
        except Exception as ex:  # anything unexpected on the bounded path (e.g. a PPS id sent only before the window)
            why = f'the bounded path failed ({type(ex).__name__}: {ex})'
        DOFF, WIN = 0, None
        os.remove(win_path)
    extract_whole(pos[0], whole_path)
    return _main(whole_path, dict(path='whole', start_sample=0, fallback=why), t0)


class _Shifted:
    """order[] indexed by the whole stream's display index on the window"""
    def __init__(self, lst, off): self.lst, self.off = lst, off
    def __getitem__(self, d): return self.lst[d - self.off]


def _main(inp, window, t0=None):
    t0 = t0 or time.time()
    warnings = []  # also printed to stderr as 'WARNING: ...' lines; in the JSON summary when there are any

    def warn(msg):
        warnings.append(msg)
        sys.stderr.write('WARNING: ' + msg + '\n')
    pos = [a for a in sys.argv[1:] if not a.startswith('--')]
    N, outp = int(pos[1]), pos[2]
    only_cut = '--only-cut' in sys.argv  # negative control: PCM only the cut frame, ignore the rest of the DPB
    if WIN is not None:
        nals = window_nals(inp)  # v9.2: slice heads and offsets, not the window (read back when written)
    else:
        data = open(inp, 'rb').read()
        nals = split_nals(data)
        del data  # v8.1: the NAL units are copies; holding the file too doubled the memory (3.2 GB at 60 minutes 720p)
    parse = dict(path='full', fallback='--full-parse' if '--full-parse' in sys.argv else None)
    units = None
    if parse['fallback'] is None:
        # v8: the cheap parse (no ffmpeg trace over every NAL unit); any doubt gives the v7 parse below
        try:
            if not all(canonical(nal) for nal in nals): raise LightFallback('emulation-prevention round trip failed')
            units = light_units(nals)
            parse = dict(path='light', fallback=None)
        except LightFallback as ex:
            parse['fallback'] = str(ex)
        except Exception as ex:  # anything unexpected in the cheap parse: the v7 parse decides
            parse['fallback'] = f'the cheap parse failed ({type(ex).__name__}: {ex})'
    if window is not None:
        parse['input'] = 'mp4'; parse['window'] = window
    if units is None:
        nals = [full(nal) for nal in nals]  # v9.2: the v7 parse of an uncovered window holds it whole, as before
        for nal in nals:
            if escape(unescape(nal)) != nal:
                refuse('emulation-prevention round trip failed')
        # pair every NAL with ffmpeg's parse of it; NAL types CBS does not trace (filler data, ...) stay opaque
        tr = [u for u in trace(inp) if not u['extradata']]
        units, k = [], 0
        for nal in nals:
            t = nal[0] & 0x1f
            if k < len(tr) and v(tr[k], 'nal_unit_type') == t:
                units.append(tr[k]); k += 1
            else:
                units.append({'kind': f'NAL type {t}', 'f': {'nal_unit_type': (3, 5, t)}, 'seq': []})
        if k != len(tr):
            refuse(f'could not align ffmpeg header trace with the NAL units ({k}/{len(tr)})')

    # ---- stream-wide support checks (anything not modelled is refused, never guessed) ----
    # SPS may be re-sent with other content at IDRs (e.g. new scaling lists); every field this tool's picture
    # bookkeeping uses must stay the same, the rest is the decoder's business and is copied as sent
    sps_all = [u for u in units if u['kind'] == 'Sequence Parameter Set']
    if len({tuple(v(u, f) for f in KEYF) for u in sps_all}) != 1:
        refuse('SPS changes size, POC/frame_num layout or format mid-stream')
    sps_u = sps_all[0]
    pps_u = [u for u in units if u['kind'] == 'Picture Parameter Set']
    sps = dict(
        log2_max_frame_num=v(sps_u, 'log2_max_frame_num_minus4') + 4,
        poc_type=v(sps_u, 'pic_order_cnt_type'),
        log2_max_poc_lsb=(v(sps_u, 'log2_max_pic_order_cnt_lsb_minus4', 0) + 4),
        max_refs=v(sps_u, 'max_num_ref_frames'),
        wmb=v(sps_u, 'pic_width_in_mbs_minus1') + 1, hmb=v(sps_u, 'pic_height_in_map_units_minus1') + 1,
        sps_id=v(sps_u, 'seq_parameter_set_id'),
    )
    if v(sps_u, 'frame_mbs_only_flag') != 1: refuse('interlaced/field coding (frame_mbs_only_flag=0)')
    if v(sps_u, 'chroma_format_idc', 1) != 1 or v(sps_u, 'bit_depth_luma_minus8', 0) or v(sps_u, 'bit_depth_chroma_minus8', 0):
        refuse('only 8-bit 4:2:0 is implemented')
    if sps['poc_type'] not in (0, 2): refuse('POC type 1 not implemented')
    for u in pps_u:
        if v(u, 'num_slice_groups_minus1'): refuse('slice groups (FMO)')
    pps_by_id = {}
    for u in pps_u:
        pps_by_id[v(u, 'pic_parameter_set_id')] = u
    MaxFN = 1 << sps['log2_max_frame_num']
    MaxLsb = 1 << sps['log2_max_poc_lsb']

    # pictures (access units) in decode order; non-VCL units before a picture are its prefix; filler data, end of
    # sequence and end of stream after its last slice are its suffix
    pics, prefix = [], []
    for nal, u in zip(nals, units):
        t = nal[0] & 0x1f
        if u['kind'] == 'Slice Header':
            key = (v(u, 'frame_num'), v(u, 'pic_order_cnt_lsb', 0), v(u, 'nal_unit_type'), v(u, 'nal_ref_idc') != 0)
            if v(u, 'first_mb_in_slice') == 0:
                pics.append({'slices': [], 'nal_ref_idc': v(u, 'nal_ref_idc'), 'idr': v(u, 'nal_unit_type') == 5,
                             'frame_num': v(u, 'frame_num'), 'lsb': v(u, 'pic_order_cnt_lsb', 0), 'key': key,
                             'types': set(), 'mmco': mmco_ops(u), 'adaptive': v(u, 'adaptive_ref_pic_marking_mode_flag', 0),
                             'prefix': prefix, 'suffix': []})
                prefix = []
            elif not pics or pics[-1]['key'] != key or prefix:
                refuse('slice does not belong to the current picture (arbitrary slice order / missing first slice)')
            st = v(u, 'slice_type') % 5
            if st > 2: refuse('SP/SI slices')
            if v(u, 'redundant_pic_cnt', 0): refuse('redundant pictures')
            if v(u, 'long_term_reference_flag', 0): pics[-1]['lt_idr'] = True  # long-term IDR: see L below
            pics[-1]['types'].add(st)
            pics[-1]['slices'].append((nal, u))
        elif t in (10, 11, 12) and pics and not prefix:
            pics[-1]['suffix'].append((nal, u))
        else:
            prefix.append((nal, u))
    tail_nals = prefix
    for p in pics:
        p['type'] = 1 if 1 in p['types'] else (0 if 0 in p['types'] else 2)
        # long-term references and memory reset (MMCO 2-6, long-term IDR, list modification to a long-term picture) are
        # not modelled; they are accepted only after the cut, once no synthesized picture is left in the buffer (L below)
        p['mmco5'] = any(op == 5 for op, _ in p['mmco'])
        p['ltops'] = (any(op != 1 for op, _ in p['mmco']) or p.get('lt_idr', False) or
                      any(n == 'modification_of_pic_nums_idc' and val in (2, 4, 5) for _, u in p['slices'] for n, val in u['seq']))
    # POC + display order
    prevMsb = prevLsb = 0; prevFNO = prevFN = 0; period = -1; prev_ref_fn = None
    for p in pics:
        if p['idr']:
            period += 1
        elif p['nal_ref_idc'] and prev_ref_fn is not None and p['frame_num'] != (prev_ref_fn + 1) % MaxFN:
            if not v(sps_u, 'gaps_in_frame_num_allowed_flag', 0):  # a gap the SPS forbids is a bitstream error (concealment)
                refuse('frame_num gap in a stream whose SPS does not allow gaps (decoder error concealment, not modelled)')
            p['ltops'] = True  # allowed frame_num gap ("non-existing" frames, 8.2.5.2): not modelled either, same rule as L below
        if p['nal_ref_idc']:
            prev_ref_fn = 0 if p['mmco5'] else p['frame_num']
        if sps['poc_type'] == 0:
            if p['idr']:
                prevMsb = prevLsb = 0
            L = p['lsb']
            if L < prevLsb and prevLsb - L >= MaxLsb // 2: msb = prevMsb + MaxLsb
            elif L > prevLsb and L - prevLsb > MaxLsb // 2: msb = prevMsb - MaxLsb
            else: msb = prevMsb
            p['poc'] = msb + L
            if p['nal_ref_idc']:
                prevMsb, prevLsb = (0, 0) if p['mmco5'] else (msb, L)
        else:
            fno = 0 if p['idr'] else (prevFNO + MaxFN if prevFN > p['frame_num'] else prevFNO)
            p['poc'] = 0 if p['idr'] else 2 * (fno + p['frame_num']) - (0 if p['nal_ref_idc'] else 1)
            prevFNO, prevFN = (0, 0) if p['mmco5'] else (fno, p['frame_num'])
        if p['mmco5']:  # output after every earlier picture, POC 0 (tempPicOrderCnt subtracted), numbering restarts
            period += 1
            p['pre_reset_poc'], p['poc'] = p['poc'], 0
        p['okey'] = (period, p['poc'])
    L_lt = next((i for i, p in enumerate(pics) if p['ltops']), len(pics))  # first picture with unmodelled syntax
    t_parse = time.time() - t0  # v7: parse of the whole stream (trace_headers, pictures, POC) done
    order = sorted(range(len(pics)), key=lambda i: pics[i]['okey'])
    if WIN is not None:
        # v9: the window stands for the whole stream only if each sample is one picture, the composition order of the
        # samples read is the POC order, the first SPS is the whole extraction's, and no timing SEI chain is written
        if len(pics) != WIN['last'] + 1 - DOFF:
            raise WindowFallback(f'the window has {len(pics)} pictures for {WIN["last"] + 1 - DOFF} samples')
        if sorted(range(len(pics)), key=WIN['cts'].__getitem__) != order:
            raise WindowFallback('composition order differs from POC order in the window')
        first_win_sps = next(nal for nal, u in zip(nals, units) if u['kind'] == 'Sequence Parameter Set')
        if DOFF and first_win_sps != WIN['first_sps'] and not COPY_IDR:
            raise WindowFallback("the window's first SPS is not the whole stream's first SPS")
        if (hrd_sets(sps_u) or v(sps_u, 'pic_struct_present_flag', 0)) and not COPY_IDR:
            raise WindowFallback('the SPS signals HRD or pic_struct timing (the timing SEI chain starts before the window)')
    for disp, i in enumerate(order):
        pics[i]['disp'] = disp + DOFF
    if DOFF:
        order = _Shifted(order, DOFF)
    if not 0 <= N - DOFF < len(pics): refuse(f'N={N} outside 0..{len(pics) - 1}')
    # T3 end point B (docs/design/end-points-and-joins.md section 2). It filters the cut at N computed below as always: nothing
    # changes unless B is below the last display index; then pictures after d_max (the largest decode position among the
    # pictures shown in [N, B]) and non-reference pictures shown after B are not written, and there is no tail
    end_on, d_max, last_j, end_nonref = False, None, len(pics), set()
    if END_B is not None:
        last_disp = (WIN['n'] if WIN is not None else len(pics)) - 1
        if END_B < N: refuse(f'ranges must be ascending and disjoint: end point B={END_B} is before A={N}')
        if END_B > last_disp: refuse(f'B={END_B} outside 0..{last_disp}')
        end_on = END_B < last_disp
        if end_on:
            d_max = max(order[d] for d in range(N, END_B + 1))
            last_j = d_max + 1
    if (N == 0 and DOFF == 0 and order[0] == 0 and pics[0]['idr'] and not only_cut
            and not any(a.startswith(('--level=', '--profile=')) for a in sys.argv)):
        return copy_unchanged(pics, tail_nals, sps_u, sps, outp, t0, parse, (END_B, d_max, last_disp) if end_on else None)
    # T4: the copy piece (METHOD "Smart cut", copy from an IDR): only under --copy-from-idr, which smartcut.py passes for
    # the smart cut's tail and the 'copy' method; N is the bounded window's first picture, an IDR shown first in it
    if (COPY_IDR and WIN is not None and order[N] == 0 and pics[0]['idr'] and not only_cut
            and not any(a.startswith(('--level=', '--profile=')) for a in sys.argv)):
        return copy_unchanged(pics, tail_nals, sps_u, sps, outp, t0, parse, (END_B, d_max, last_disp) if end_on else None, N=N)
    if COPY_IDR:
        refuse('the copy piece: the window does not start with an IDR shown first in it')

    # ---- DPB simulation over the whole stream (frames; sliding window + MMCO 1) and, for every B picture,
    # the picture its direct prediction reads motion from: RefPicList1[0] (8.2.4.2.4, 8.2.4.3, 8.4.1.2.1) ----
    def picnum(j, cur):
        return pics[j]['frame_num'] - (MaxFN if pics[j]['frame_num'] > pics[cur]['frame_num'] else 0)
    dpb, dpb_before = [], []
    for i, p in enumerate(pics):
        dpb_before.append(list(dpb))
        if i >= L_lt:
            break  # long-term syntax from here on is not modelled (accepted only if the cut is clear of it, below)
        if p['type'] == 1:
            col = set()
            for _, u in p['slices']:
                cur = p['poc']
                after = sorted((j for j in dpb if pics[j]['poc'] > cur), key=lambda j: pics[j]['poc'])
                before = sorted((j for j in dpb if pics[j]['poc'] < cur), key=lambda j: -pics[j]['poc'])
                l0, l1 = before + after, after + before
                if len(l1) > 1 and l1 == l0:
                    l1[0], l1[1] = l1[1], l1[0]
                seq = u['seq']
                if v(u, 'ref_pic_list_modification_flag_l1', 0):
                    k1 = next(k for k, (n, _) in enumerate(seq) if n == 'ref_pic_list_modification_flag_l1')
                    idc, absd = seq[k1 + 1][1], seq[k1 + 2][1]
                    if idc in (0, 1):
                        pn = (p['frame_num'] + (-(absd + 1) if idc == 0 else absd + 1)) % MaxFN
                        if pn > p['frame_num']: pn -= MaxFN
                        l1 = [j for j in dpb if picnum(j, i) == pn] + l1
                if not l1:
                    refuse(f'B picture {i + DOFF} with an empty list 1')
                col.add(l1[0])
            p['col'] = col
        if not p['nal_ref_idc']:
            continue
        if p['idr']:
            dpb = []
        elif p['adaptive']:
            for op, a in p['mmco']:
                pn = p['frame_num'] - (a['difference_of_pic_nums_minus1'] + 1)
                dpb = [j for j in dpb if picnum(j, i) != pn]
        elif len(dpb) >= max(sps['max_refs'], 1):
            dpb.remove(min(dpb, key=lambda j: picnum(j, i)))
        dpb.append(i)

    d_N = order[N]
    # E: first original picture that can be copied: next non-B picture decoded after the cut frame
    E = next((i for i in range(d_N + 1, len(pics)) if pics[i]['type'] != 1), len(pics))
    if L_lt <= E and L_lt < len(pics):
        refuse('long-term reference / memory reset syntax (MMCO 2-6, long-term IDR or list modification) or a frame_num '
               'gap before the first copied picture')
    target = dpb_before[E] if E < len(pics) else dpb  # reference buffer the copied pictures expect
    if only_cut:
        synth = [d_N]
    else:
        synth = sorted(set(target) | {i for i in range(E) if pics[i]['disp'] >= N})
    # after E: drop non-reference pictures shown before N; re-synthesize (PCM) every B picture whose co-located
    # picture (RefPicList1[0]) is a synthesized one, since a PCM picture carries no motion vectors (8.4.1.2)
    replaced, pcm_after, dropped = set(synth), set(), set()
    # end of the patched run: the next IDR, or the next memory reset (MMCO 5), after which numbering restarts
    nxt_idr = next((i for i in range(E, len(pics)) if pics[i]['idr'] or pics[i]['mmco5']), len(pics))
    for j in range(E, min(nxt_idr, L_lt)):
        p = pics[j]
        if p['disp'] < N and not p['nal_ref_idc']:
            dropped.add(j); continue
        if p['type'] == 1 and p['col'] & replaced and not only_cut:
            pcm_after.add(j); replaced.add(j)
    if L_lt < len(pics) and set(dpb_before[L_lt]) & replaced:
        # From L on the buffer is not simulated. A synthesized picture holds the original's exact samples, frame_num and
        # POC relation, so P prediction and every marking operation (MMCO 1-6, gaps) treat it as the original; it only
        # lacks motion vectors, which B pictures read through direct prediction (8.4.1.2). So this is exact only if no B
        # picture follows until the buffer is emptied (next IDR, or a memory reset picture inclusive).
        reset = next((j + (0 if pics[j]['idr'] else 1) for j in range(L_lt, len(pics)) if pics[j]['idr'] or pics[j]['mmco5']),
                     len(pics))
        if any(pics[j]['type'] == 1 for j in range(L_lt, reset)):
            refuse('long-term reference / memory reset syntax or a frame_num gap while a synthesized picture is still in '
                   'the reference buffer, followed by B pictures (their direct prediction is not modelled past it)')
    first = synth[0]
    if not pics[first]['nal_ref_idc']:
        refuse('first synthesized picture is not a reference picture')
    plan = []  # decode order: ['pcm'|'dummy', index, mmco]
    for i in range(first, E):
        if i in synth:
            plan.append(['pcm', i, None])
        elif pics[i]['nal_ref_idc'] and not only_cut:
            plan.append(['dummy', i, None])  # holds the frame_num slot of a reference the original already dropped
    # POC: the IDR must have POC 0 (8.2.1) and come first in output order. If any emitted picture before the next
    # IDR would be output before the first synthesized picture, put a tiny extra IDR in front.
    rel = lambda i: pics[i]['poc'] - pics[first]['poc']
    emitted_upto_idr = [i for _, i, _ in plan] + [j for j in range(E, nxt_idr) if j not in dropped]
    min_rel = min(rel(i) for i in emitted_upto_idr)
    # default since v4: start with the tiny DC IDR, so access unit 0 meets A.3.1 c / A.3.3 i (--no-small-idr: v3 behaviour)
    idr_needed = min_rel < 0 and sps['poc_type'] == 0
    extra_idr = (idr_needed or '--no-small-idr' not in sys.argv) and not only_cut
    if extra_idr and not idr_needed and sps['poc_type'] == 0 and (2 - min_rel) >= MaxLsb // 2:
        extra_idr = False  # the default small IDR would not fit the POC lsb range: leave it out rather than refuse
    K = (2 - min_rel) if extra_idr else 0          # POC offset of every picture (relative POC unchanged)
    fn_off = 1 if extra_idr else 0                  # frame_num offset
    if K >= MaxLsb // 2:
        refuse('POC range too large for the extra IDR')
    base = pics[first]['frame_num']
    newfn = lambda i: (pics[i]['frame_num'] - base + fn_off) % MaxFN
    newlsb = lambda i: (pics[i]['lsb'] - pics[first]['lsb'] + K) % MaxLsb if sps['poc_type'] == 0 else 0
    # reference marking during the synthesized run: every reference picture uses adaptive marking (no sliding
    # window), unmarking each earlier synthesized reference that is not in the target buffer
    pending = ['extra'] if extra_idr else []
    for item in plan:
        kind, i, _ = item
        if pics[i]['nal_ref_idc'] or only_cut:
            fn = newfn(i)
            item[2] = [((fn - (0 if q == 'extra' else newfn(q))) % MaxFN) - 1 for q in pending]
            if i == first and not extra_idr:
                item[2] = None  # the IDR itself
            pending = [i] if (i not in target and not only_cut) else []
    if pending and E < len(pics):
        refuse('a synthesized reference would stay in the buffer (no later reference picture to unmark it)')
    if end_on:  # the filter: written = emitted up to d_max, except non-reference pictures shown after B
        gone = lambda j: not pics[j]['nal_ref_idc'] and pics[j]['disp'] > END_B
        plan = [it for it in plan if it[1] < last_j and not gone(it[1])]
        end_nonref = {j for j in range(E, last_j) if gone(j)}
        pcm_after = {j for j in pcm_after if j < last_j and j not in end_nonref}

    if '--dry' in sys.argv:
        print(json.dumps(dict(N=N, pcm=sum(1 for k, _, _ in plan if k == 'pcm') + len(pcm_after),
                              dummies=sum(1 for k, _, _ in plan if k == 'dummy'), extra_idr=extra_idr,
                              max_refs=sps['max_refs'], b_frames=any(p['type'] == 1 for p in pics))))
        return
    # decoded pictures (uncropped) for everything synthesized as PCM
    need = {pics[i]['disp'] for k, i, _ in plan if k == 'pcm'} | {pics[j]['disp'] for j in pcm_after}
    fsize = sps['wmb'] * 16 * sps['hmb'] * 16 * 3 // 2
    # The reference decode is matched to display indices by timestamp, never by counting output frames: ffmpeg outputs
    # no picture before a non-IDR stream's recovery point and may drop one when it has to grow its reorder buffer
    # mid-stream (a raw stream without VUI num_reorder_frames). So the stream is wrapped in NUT with pts = display
    # index (PyAV), its SPS declares the true reorder depth (rewrite_sps; slice data untouched, pixels unchanged), and
    # every decoded frame (ffmpeg -> rawvideo in NUT on a pipe) carries its own display index.
    src_keys = [p['okey'] for p in pics]
    src_reorder = reorder_depth(src_keys)
    ref_sps = {}
    for nal, u in zip(nals, units):
        if u['kind'] == 'Sequence Parameter Set' and nal not in ref_sps:
            r_ = rewrite_sps(nal, u, src_reorder, sps['wmb'] * sps['hmb'])
            if r_: ref_sps[nal] = r_

    def reference_decode(want, showall, sc=None):
        """decoded pictures {display index: yuv420p bytes} for the display indices in want. sc None: v6, every access
        unit of the stream from the first. sc = (start, end, lead) from decode_shortcut: access units start..end-1, with
        lead in front of the start IDR's own NAL units; the timestamps are the ones v6 gives those access units, and an
        anomaly raises DecodeFallback instead of refusing."""
        import av, os, tempfile
        from fractions import Fraction
        got, seen = {}, set()
        with tempfile.TemporaryDirectory() as td:
            tmp = os.path.join(td, 'ref.nut')
            with av.open(inp, format='h264') as tpl, av.open(tmp, 'w', format='nut') as o:
                st_ = o.add_stream_from_template(tpl.streams.video[0])
                st_.time_base = Fraction(1, 1000)
                order_pts = sorted(p['disp'] for p in pics)
                shift_ = max(s - p['disp'] for s, p in zip(order_pts, pics))
                for k_ in (range(len(pics)) if sc is None else range(sc[0], sc[1])):
                    p = pics[k_]
                    nl = [n_ for n_, _ in p['prefix'] + p['slices'] + p['suffix']]
                    if sc is not None and k_ == sc[0]:
                        a_ = 0
                        while a_ < len(nl) and nl[a_][0] & 0x1f == 9:
                            a_ += 1
                        nl = nl[:a_] + sc[2] + nl[a_:]
                    au = b''.join(b'\x00\x00\x00\x01' + full(ref_sps.get(n_, n_)) for n_ in nl)
                    pk = av.Packet(au)
                    pk.stream, pk.time_base = st_, Fraction(1, 1000)
                    pk.pts, pk.dts = (p['disp'] + shift_) * 1000, order_pts[k_] * 1000  # all >= 0: no muxer shift
                    pk.is_keyframe = p['idr']
                    o.mux(pk)
            cmd = [FF, '-v', 'error', '-flags2', '+ignorecrop' + ('+showall' if showall else ''), '-apply_cropping', 'none',
                   '-copyts', '-i', tmp,
                   '-map', '0:v:0', '-fps_mode', 'passthrough', '-c:v', 'rawvideo', '-pix_fmt', 'yuv420p', '-f', 'nut', '-']
            # stderr goes to a file, not a pipe: a pipe nobody reads fills up when the decoder logs many errors (a damaged
            # stream), ffmpeg then blocks on it and stops writing frames, and this loop waits forever (v5 did that)
            err = open(os.path.join(td, 'ffmpeg.err'), 'w+b')
            dec = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err)
            try:
                with av.open(dec.stdout, format='nut') as rd:
                    for pk in rd.demux(video=0):
                        if pk.pts is None or not pk.size:
                            continue
                        d_ = round(pk.pts * pk.time_base) - shift_  # seconds - shift == display index
                        if d_ in seen or d_ < 0:
                            if sc is not None:
                                raise DecodeFallback('the decode from the IDR gave two pictures or a negative index '
                                                     'for one display index')
                            refuse('reference decode timestamps do not map one picture to one display index')
                        seen.add(d_)
                        if d_ in want and pk.size == fsize:
                            got[d_] = bytes(pk)
                            if len(got) == len(want):
                                break
            finally:
                dec.kill(); dec.wait(timeout=30)
                err.seek(0)
                lines = err.read().decode('utf-8', 'replace').splitlines()
                err.close()
                decode_log.update(lines=len(lines), last=lines[-1][:200] if lines else '')
        return got

    decode_log = {}

    def decoder_said():
        """for refusal messages: what the reference decoder logged (errors in a damaged stream)"""
        return (f'; the reference decoder logged {decode_log["lines"]} error lines, last: {decode_log["last"]}'
                if decode_log.get('lines') else '')

    # v7: decode from the last IDR at or before the first picture to rebuild when that is provably the same; any doubt,
    # and any error line or missing picture in that decode, gives the v6 decode of the whole file
    if '--decode-from-start' in sys.argv:
        sc_start, sc_end, sc_lead, why = None, None, None, '--decode-from-start'
    else:
        sc_start, sc_end, sc_lead, why = decode_shortcut(pics, nals, units, order, need, L_lt)
    frames = None
    if sc_start is not None:
        try:
            frames = reference_decode(need, False, (sc_start, sc_end, sc_lead))
        except DecodeFallback as ex:
            why = str(ex)
        except Exception as ex:  # anything unexpected in the shortened decode: the whole-file decode decides
            why = f'the decode from the IDR failed ({type(ex).__name__}: {ex})'
        else:
            lost = sorted(need - frames.keys())
            if lost:
                why = f'the decode from the IDR output no picture for display index {lost[0]}'
            elif decode_log.get('lines'):
                why = f'the decoder logged {decode_log["lines"]} error lines in the decode from the IDR'
        if why is not None:
            frames = None
            decode_log.clear()
    if frames is None:
        frames = reference_decode(need, False)
        sc_start, sc_end = 0, len(pics)
    ref_dec = dict(start_decode=None if sc_start is None else sc_start + DOFF,
                   end_decode=None if sc_end is None else sc_end + DOFF, whole_file=why is not None, fallback=why)
    missing = sorted(need - frames.keys())
    if missing:
        shown = [d for d in missing if d >= N]
        if shown:
            refuse(f'the reference decode outputs no picture for display index {shown[0]} (e.g. before the source\'s '
                   f'recovery point: the source itself shows no defined picture there){decoder_said()}')
        # only hidden reference pictures from before the recovery point are missing: take them as the decoder holds them
        # (+showall outputs pictures before recovery); every picture shown from N on is one the normal decode outputs
        extra = reference_decode(set(missing) | (need & frames.keys()), True)
        if any(extra.get(d) != frames[d] for d in need & frames.keys()):
            refuse('reference decode with +showall disagrees with the normal decode on a picture both output')
        if set(missing) - extra.keys():
            refuse(f'the reference decode outputs no picture for display index {sorted(set(missing) - extra.keys())[0]}'
                   f'{decoder_said()}')
        frames.update({d: extra[d] for d in missing})
    t_dec = time.time() - t0
    if decode_log.get('lines'):
        warn(f'the reference decode of the source reported {decode_log["lines"]} error lines (a damaged '
                        f'stream?), last: {decode_log["last"]}. The rebuilt pictures hold what ffmpeg\'s decoder made of '
                        f'it; another decoder may conceal the damage differently')

    def ppsd(u):
        return dict(id=v(u, 'pic_parameter_set_id'), cabac=v(u, 'entropy_coding_mode_flag'),
                    bottom_field_poc=v(u, 'bottom_field_pic_order_in_frame_present_flag'),
                    weighted_pred=v(u, 'weighted_pred_flag'), init_qp_m26=v(u, 'pic_init_qp_minus26'),
                    deblock_ctrl=v(u, 'deblocking_filter_control_present_flag'),
                    redundant_pic_cnt=v(u, 'redundant_pic_cnt_present_flag'))
    # output-order keys of everything emitted, in decode order -> reorder depth the raw stream needs
    keys, period = [], 0
    if extra_idr: keys.append((0, 0))
    keys += [(0, rel(i) + K) for _, i, _ in plan]
    for j in range(E, last_j):
        if pics[j]['idr'] or pics[j]['mmco5']: period += 1  # MMCO 5: output after everything before, POC 0
        if j not in dropped and j not in end_nonref: keys.append((period, rel(j) + K if period == 0 else pics[j]['poc']))
    reorder = max(reorder_depth(keys), JOIN_REORDER)  # T3 join: the joined stream's one SPS (0 otherwise)
    arg = lambda name: next((a.split('=', 1)[1] for a in sys.argv if a.startswith(f'--{name}=')), None)
    lv_arg, pf = arg('level'), (int(arg('profile')) if arg('profile') else None)
    if pf is not None and not (pf in (100, 110) and v(sps_u, 'profile_idc') in (100, 110)):
        refuse('--profile only switches between High (100) and High 10 (110), whose SPS syntax is identical')
    profile = pf if pf is not None else v(sps_u, 'profile_idc')
    has_aud = any((nal[0] & 0x1f) == 9 for nal in nals)
    # parameter sets in force where copying starts (a PPS id can be re-sent with new content mid-stream): the
    # latest version of every id sent before picture E; the PCM pictures use those versions too
    stop = pics[E]['slices'][0][0] if E < len(pics) else None
    inforce = {}
    for nal, u in zip(nals, units):
        if nal is stop:
            break
        if u['kind'] in ('Sequence Parameter Set', 'Picture Parameter Set'):
            key_ = (u['kind'], v(u, 'seq_parameter_set_id') if u['kind'][0] == 'S' else v(u, 'pic_parameter_set_id'))
            inforce[key_] = (nal, u)
    ps = [n for n, _ in sorted(inforce.values(), key=lambda x: x[0][0] & 0x1f)]  # SPS before PPS
    pps = ppsd(inforce[('Picture Parameter Set', v(pics[d_N]['slices'][0][1], 'pic_parameter_set_id'))][1])
    # A picture rebuilt after the copy point (pcm_after) is read by the decoder with the version of PPS pps['id'] in force
    # at that picture: the source may re-send that id with new content after copying starts, and the copied prefixes
    # carry the re-sent PPS into the cut. v5 wrote every such picture with the version in force before copying started.
    pps_after, cur_pps, first_slice_of = {}, {}, {id(pics[j]['slices'][0][0]): j for j in pcm_after}
    if first_slice_of:
        for nal, u in zip(nals, units):
            if u['kind'] == 'Picture Parameter Set':
                cur_pps[v(u, 'pic_parameter_set_id')] = u
            elif id(nal) in first_slice_of:
                pps_after[first_slice_of[id(nal)]] = ppsd(cur_pps[pps['id']])
    W, H = sps['wmb'] * 16, sps['hmb'] * 16
    mbs = sps['wmb'] * sps['hmb']
    tw = time.time()

    # ---- level and slices per PCM picture ----
    src_level = v(sps_u, 'level_idc')
    level = int(lv_arg) if lv_arg not in (None, 'auto') else src_level
    ns_arg = arg('pcm-slices')

    def pcm_nslices(lvl):
        if ns_arg not in (None, 'auto'):
            return max(1, int(ns_arg))
        if ns_arg == 'auto' and profile not in (66, 77, 88, 100) and lvl < 60 and mbs > 1620 and lvl in A1:
            return -(-mbs // (A1[lvl][1] // 4))  # A.3.3 k: at most MaxFS / 4 macroblocks per slice
        return 1

    def build_synth(nsl):
        """synthesized access units in decode order: dict(disp, orig, vcl=[NAL...], ppt)"""
        recs = []
        if extra_idr:
            recs.append(dict(disp=None, orig=None, vcl=[write_dc_idr(sps, pps, 0)], ppt=0))
        for kind, i, mm in plan:
            p = pics[i]
            ref = p['nal_ref_idc'] if not only_cut else 3
            if kind == 'dummy':
                vcl = [write_skip_slice(sps, pps, ref, newfn(i), newlsb(i), mm)]
            else:
                f = frames[p['disp']]
                planes = (f[:W * H], f[W * H:W * H * 5 // 4], f[W * H * 5 // 4:])
                vcl = write_pcm_slice(planes, sps, pps, i == first and not extra_idr, ref, newfn(i), newlsb(i), mm, nsl)
            recs.append(dict(disp=p['disp'], orig=i, vcl=vcl, ppt=0 if (i == first and not extra_idr) else 1))
        return recs

    def pcm_after_vcl(j, nsl):
        p = pics[j]
        f = frames[p['disp']]
        planes = (f[:W * H], f[W * H:W * H * 5 // 4], f[W * H * 5 // 4:])
        return write_pcm_slice(planes, sps, pps_after[j], False, p['nal_ref_idc'], newfn(j), newlsb(j),
                               [a['difference_of_pic_nums_minus1'] for _, a in p['mmco']] if p['adaptive'] else None, nsl)

    nsl = pcm_nslices(level)
    synth_recs = build_synth(nsl)
    level_note = None
    if lv_arg == 'auto':
        # smallest level >= the source's whose Annex A limits every synthesized access unit meets at the frame interval
        # dt: MaxFS (A.3.1 e), MinCR per access unit (A.3.1 c/d, A.3.3 i/j; not imposed for High 10 and up), and, for
        # High 10, the per-slice limit (A.3.3 k) with the slice count chosen for that level
        dt = float(arg('frame-interval')) if arg('frame-interval') else None
        if dt is None and v(sps_u, 'timing_info_present_flag'):
            dt = 2 * v(sps_u, 'num_units_in_tick') / v(sps_u, 'time_scale')
        if dt is None:
            refuse('--level=auto needs the frame interval: VUI timing_info or --frame-interval=SECONDS')
        for lvl in sorted(l for l in A1 if l >= src_level and l != 9):
            MaxMBPS, MaxFS, MinCR = A1[lvl]
            if mbs > MaxFS:
                continue
            recs = build_synth(pcm_nslices(lvl)) if ns_arg == 'auto' else synth_recs
            sizes = [sum(len(n) + 4 for n in r_['vcl']) for r_ in recs]
            if profile in (66, 77, 88, 100):
                lim0 = 384 * max(mbs, MaxMBPS / 172) / MinCR
                lim = 384 * MaxMBPS * dt / MinCR
                if sizes[0] > lim0 or any(z > lim for z in sizes[1:]):
                    continue
            elif lvl < 60 and mbs > 1620 and max(len(r_['vcl']) for r_ in recs if r_['disp'] is not None) * (MaxFS // 4) < mbs:
                continue
            level, synth_recs, nsl = lvl, recs, pcm_nslices(lvl)
            break
        else:
            refuse('--level=auto: no level up to 6.2 meets the limits')
        if src_level <= 30 < level:
            # copied slices were written for the source level; from 3.1 up Annex A adds limits on their macroblocks
            # (MaxMvsPer2Mb 16, A.3.1 m; MinLumaBiPredSize 8x8, A.3.3 e) that this tool does not parse
            level_note = 'raised across level 3.0/3.1: copied slices not checked for MaxMvsPer2Mb / MinLumaBiPredSize'
    new_level = level if level != src_level else None
    sps_sub = {}
    for nal, u in zip(nals, units):
        if u['kind'] == 'Sequence Parameter Set' and nal not in sps_sub and '--keep-sps' not in sys.argv:
            new_sps = rewrite_sps(nal, u, reorder, mbs, new_level, pf)
            if new_sps:
                sps_sub[nal] = new_sps

    # ---- copied access units (slices: frame_num / POC lsb patched; everything else as in the source) ----
    copy_recs, carry = [], []
    patched = 0
    in_cvs, after_reset = True, False
    for j in range(E, last_j):
        p = pics[j]
        if p['idr']:
            in_cvs = False  # next IDR: copied verbatim from here
        if j > E and pics[j - 1]['mmco5'] and pics[j - 1]['nal_ref_idc']:
            after_reset = True  # after a memory reset frame_num / POC restart: copied verbatim from here
        if j in dropped or j in end_nonref:
            carry += [nal for nal, u in p['prefix'] if u['kind'] in ('Sequence Parameter Set', 'Picture Parameter Set')]
            continue
        if j in pcm_after:
            vcl = pcm_after_vcl(j, nsl)
        else:
            vcl = []
            for nal, u in p['slices']:
                if not in_cvs or after_reset:
                    vcl.append(nal); continue
                pos_, nb, val = u['f']['frame_num']
                r = BitStream(unescape(full(nal)))
                overwrite(r, BitStream(f'uint:{nb}={newfn(j)}'), pos_)
                if sps['poc_type'] == 0:
                    pos_, nb, val = u['f']['pic_order_cnt_lsb']
                    overwrite(r, BitStream(f'uint:{nb}={newlsb(j)}'), pos_)
                vcl.append(escape(r.bytes))
                patched += 1
        copy_recs.append(dict(disp=p['disp'], orig=j, carry_before=carry, prefix=[nal for nal, u in p['prefix']], vcl=vcl,
                              suffix=[nal for nal, u in p['suffix']]))
        carry = []

    # ---- timing SEI (D.1.2 buffering period, D.1.3 picture timing) for the synthesized access units ----
    space = '--no-space' not in sys.argv
    t_write = time.time() - tw

    def assemble(timing, sink=None):
        """the output's length; (offset, display index) per access unit; bits per access unit for each HRD set
        (an access unit's bytes run from its first NAL unit, parameter sets carried over from a dropped picture
        included, to the next access unit's: what an Annex B parser counts). v9.2: the bytes go to sink as they are
        made (None: counted only), so the output is never held in memory"""
        aus, hb, pcm_bytes = [], [], 0
        out = [0]  # bytes so far
        sc = b'\x00\x00\x00\x01'

        def put(nal):
            x = sps_sub.get(nal, nal)
            if sink is not None:
                sink.write(sc); sink.write(full(x))
            out[0] += 4 + len(x)
            hb[-1][1] += 4 + len(x)
            if nal[0] & 0x1f in (1, 2, 3, 4, 5, 12):
                hb[-1][2] += len(nal)
        for k, r_ in enumerate(synth_recs):
            aus.append((out[0], r_['disp'])); hb.append([out[0], 0, 0])
            if has_aud:
                put(write_aud(r_['ppt']))  # AUD: I for the IDR, I/P else
            if k == 0:
                for nal in ps: put(nal)
            for nal in timing['sei'].get(k, []):
                put(nal)
            for nal in r_['vcl']:
                put(nal); pcm_bytes += len(nal) + 4
        for k, r_ in enumerate(copy_recs):
            hb.append([out[0], 0, 0])
            for nal in r_['carry_before']:
                put(nal)
            aus.append((out[0], r_['disp']))
            for nal in r_['prefix']:
                put(timing['patch'].get((k, nal), nal))
            for nal in r_['vcl']:
                put(nal)
                if r_['orig'] in pcm_after: pcm_bytes += len(nal) + 4
            for nal in r_['suffix']:
                put(nal)
        for nal, u in (() if end_on else tail_nals):
            put(nal)
        return out[0], aus, {'nal': [x[1] * 8 for x in hb], 'vcl': [x[2] * 8 for x in hb]}, pcm_bytes

    # C.1 arrival model on the cut as written: with spacing on, the new IDR is removed earlier (extra lead) until no
    # access unit underflows; what still does not conform (overflow, an access unit larger than the CPB, delays out of
    # range) is reported on stderr and by exit code 4 (--allow-hrd-violation: exit 0, still reported)
    sets, extra, hrd = hrd_sets(sps_u), 0, None
    for _ in range(6):
        timing = timing_sei(sps_u, pics, synth_recs, copy_recs, d_N, E, N, space, level, profile, mbs, extra)
        out, aus, hbits, pcm_bytes = assemble(timing)
        sch = timing.get('sched')
        if not (sets and sch and sch['tc']):
            break
        bps = [bp_values(x, sets) if x is not None else None for x in sch['bp']]
        X = sch['X']

        def under(e):
            return any(r_['underflow'] for r_ in hrd_check(sets, [X[0] - e] + X[1:], hbits, bps, sch['tc']).values())
        hrd = hrd_check(sets, X, hbits, bps, sch['tc'])
        if not space or not under(0):
            break
        hi = 1
        while under(hi) and hi < 1 << 24:
            hi *= 2
        if under(hi):
            break  # no lead removes the underflow
        lo = hi // 2
        while hi - lo > 1:
            mid = (lo + hi) // 2
            lo, hi = (mid, hi) if under(mid) else (lo, mid)
        extra += hi
    if hrd is not None and extra and any(r_['underflow'] or r_['overflow'] for r_ in hrd.values()):
        # no lead makes it conform (removing the underflow overflows the CPB): keep the plain schedule, report it
        extra = 0
        timing = timing_sei(sps_u, pics, synth_recs, copy_recs, d_N, E, N, space, level, profile, mbs, 0)
        out, aus, hbits, pcm_bytes = assemble(timing)
        hrd = hrd_check(sets, timing['sched']['X'], hbits, bps, timing['sched']['tc'])
        timing['summary']['lead_search'] = 'no extra lead conforms (it trades underflow for overflow): none added'
    if hrd is not None:
        timing['summary']['hrd_model'] = {k: dict(underflow=len(r_['underflow']), overflow=len(r_['overflow']),
                                                  first_underflow=r_['underflow'][:3], first_overflow=r_['overflow'][:3],
                                                  bit_rate=r_['bit_rate'], cpb_size=r_['cpb_size'], cbr=r_['cbr'],
                                                  aus_larger_than_cpb=r_['aus_larger_than_cpb'])
                                          for k, r_ in hrd.items()}
    with open(outp, 'wb') as sink:
        out_len, aus_w, _, _ = assemble(timing, sink)
    if (out_len, aus_w) != (out, aus): raise AssertionError('the written output differs from the counted one')
    ends = [a_[0] for a_ in aus[1:]] + [out]
    au_bytes = [e_ - a_[0] for a_, e_ in zip(aus, ends)]
    json.dump({'N': N, 'aus': aus, 'au_bytes': au_bytes, 'synthesized_aus': len(synth_recs),
               'pcm_after_aus': sorted(k for k, r_ in enumerate(copy_recs) if r_['orig'] in pcm_after),
               'level': level, 'profile': profile, 'pic_mbs': mbs,
               'slices_per_au': [len(r_['vcl']) for r_ in synth_recs] + [len(r_['vcl']) for r_ in copy_recs],
               **(dict(ranges=[dict(A=N, B=END_B, S=DOFF, d_max=d_max + DOFF, parse_window=window)], range=[0] * len(aus),
                       last_display=last_disp) if end_on else {})},
              open(outp + '.aus.json', 'w'))
    shown_from = pics[d_N]['okey']
    hidden = (1 if extra_idr else 0) + sum(1 for _, i, _ in plan if pics[i]['okey'] < shown_from) + \
        sum(1 for j in range(E, last_j) if j not in dropped and j not in end_nonref and pics[j]['okey'] < shown_from)
    copy_from = max(pcm_after | dropped, default=E - 1) + 1  # every slice from here on is copied (headers patched)
    summary = dict(cut_display=N, cut_decode=d_N + DOFF, first_kept_decode=copy_from + DOFF, first_copied_decode=E + DOFF,
                          synthesized=len(plan) + len(pcm_after) + (1 if extra_idr else 0),
                          synthesized_types=(['IDR-dc'] if extra_idr else []) + [('D' if k == 'dummy' else 'PBI'[pics[i]['type']]) + ('r' if pics[i]['nal_ref_idc'] else 'n') + str(pics[i]['disp']) for k, i, mm in plan],
                          pcm_after_copy=sorted(pics[j]['disp'] for j in pcm_after), dropped_after_copy=sorted(pics[j]['disp'] for j in dropped),
                          extra_idr=extra_idr, reorder=reorder, sps_rewritten=bool(sps_sub), pps=pps, max_refs=sps['max_refs'],
                          hidden=hidden, leading_pictures=[], dpb_size=len(target), pcm_bytes=pcm_bytes, slices_patched=patched,
                          level=level, level_note=level_note, pcm_slices=nsl, timing_sei=timing['summary'],
                          seconds_total=round(time.time() - t0, 2), seconds_decode=round(t_dec, 2), seconds_write=round(t_write, 2),
                          seconds_parse=round(t_parse, 2), reference_decode=ref_dec, parse=parse)
    if END_B is not None:
        summary['end_point'] = dict(B=END_B, filtered=end_on, d_max=None if d_max is None else d_max + DOFF,
                                    non_reference_left_out=sorted(pics[j]['disp'] for j in end_nonref))
    if warnings:
        summary['warnings'] = warnings
    print(json.dumps(summary))
    bad = [f'{k.upper()} HRD: {r_["underflow"].__len__()} access units underflow, {len(r_["overflow"])} overflow'
           + (f', {r_["aus_larger_than_cpb"]} access units larger than the CPB ({r_["cpb_size"]} bits): no delay '
              f'values can make them conform' if r_['aus_larger_than_cpb'] else '')
           for k, r_ in (hrd or {}).items() if r_['underflow'] or r_['overflow']]
    bad += timing['summary'].get('conflicts') or []
    if bad:
        sys.stderr.write('WARNING: the timing SEI written does not conform to Annex C in this tool\'s C.1 model (output '
                         'written; frames unaffected): ' + '; '.join(bad) + '\n')
        if '--allow-hrd-violation' not in sys.argv:
            sys.exit(4)


def join_main(pos):
    """T3 join, `--ranges=A1-B1,A2-B2,...` (docs/design/end-points-and-joins.md sections 4, 8, 9). Every range is the lone
    cut at A_i with end point B_i, made by its own call of this tool (`IN A_i OUT_i --end=B_i` with the same options), so
    each range runs the end-point code unchanged; the outputs are concatenated in range order (every range starts with
    the tool's own IDR) and OUT.aus.json carries a `range` per access unit and a `ranges` list holding each range's own
    .aus.json (`cut`), from which mux.py writes the multi-entry edit list. One SPS for every range: when the per-range
    reorder depths (or --level=auto levels) differ, every range is cut again with the largest (--join-reorder /
    --level). Refused (exit 3, nothing written): ranges not ascending and disjoint, N != A1, --end with --ranges, any
    range's own refusal (`range i [A,B]: ` + its text), a join whose SPS signals HRD."""
    import shutil, tempfile
    t0 = time.time()
    inp, N, outp = pos[0], int(pos[1]), pos[2]
    try:
        rs = [tuple(int(x) for x in r.split('-')) for r in RANGES.split(',')]
        if any(len(r) != 2 for r in rs): raise ValueError
    except ValueError:
        refuse(f'--ranges must be A1-B1,A2-B2,... (display indices): {RANGES}')
    if END_B is not None: refuse('--end and --ranges together: give the end point as the last range\'s B')
    for i, (a, b) in enumerate(rs):
        if b < a or (i and a <= rs[i - 1][1]) or a < 0:
            refuse(f'ranges must be ascending and disjoint: {RANGES}')
    if N != rs[0][0]: refuse(f'N={N} must equal A1={rs[0][0]} with --ranges')
    merged = [list(rs[0])]
    for a, b in rs[1:]:  # adjacent ranges (A_{i+1} = B_i + 1) are one range
        if a == merged[-1][1] + 1: merged[-1][1] = b
        else: merged.append([a, b])
    if '--match-implicit-priming' in sys.argv and len(merged) > 1:
        refuse('--match-implicit-priming applies to one range only')
    opts = [a for a in sys.argv[1:] if a.startswith('--') and not a.startswith(('--ranges=', '--join-'))]
    me = os.path.abspath(__file__)
    td = tempfile.mkdtemp(prefix='pcmcut-join-')
    try:
        def cut_all(extra):
            res = []
            for i, (a, b) in enumerate(merged):
                o = os.path.join(td, f'range{i + 1}.h264')
                ex = list(extra(i, res)) if callable(extra) else list(extra)
                p = subprocess.run([sys.executable, me, inp, str(a), o, f'--end={b}', *opts, *ex], capture_output=True,
                                   text=True)
                ref = [l_[len('REFUSED: '):] for l_ in p.stderr.splitlines() if l_.startswith('REFUSED: ')]
                if p.returncode == 3 and ref:
                    refuse(f'range {i + 1} [{a},{b}]: ' + ref[0])
                if p.returncode not in (0, 4):
                    sys.stderr.write(p.stderr)
                    sys.exit(p.returncode or 1)
                summ = json.loads(p.stdout.strip().splitlines()[-1])
                res.append(dict(a=a, b=b, out=o, summary=summ, rc=p.returncode, idr_pic_id=1 if '--join-idr-pic-id=1' in ex else 0,
                                warnings=[l_[len('WARNING: '):] for l_ in p.stderr.splitlines() if l_.startswith('WARNING: ')]))
            return res

        def sps_nals(path):
            return [n_ for n_ in split_nals(open(path, 'rb').read()) if n_ and n_[0] & 31 == 7]

        def idr_id_after(res):  # design section 4: 1 when the previous range's last access unit is an IDR with idr_pic_id 0
            if not res: return ()
            prev = json.load(open(res[-1]['out'] + '.aus.json'))
            data = open(res[-1]['out'], 'rb').read()
            last = data[prev['aus'][-1][0] if isinstance(prev['aus'][-1], list) else prev['aus'][-1]:]
            if not any(n_ and n_[0] & 31 == 5 for n_ in split_nals(last)): return ()
            tmp = os.path.join(td, 'last-au.h264')
            # T4: a smart range's first access unit holds the head's sets; its last IDR needs the source's (the copy piece's)
            ps_end = (len(data) - len(last)) if res[-1]['summary'].get('head') else (
                prev['aus'][1][0] if len(prev['aus']) > 1 and isinstance(prev['aus'][1], list) else len(data))
            with open(tmp, 'wb') as f_:
                for n_ in split_nals(data[:ps_end]):
                    if n_ and n_[0] & 31 in (7, 8): f_.write(b'\x00\x00\x00\x01' + n_)
                f_.write(last)
            ids = [v(u, 'idr_pic_id') for u in trace(tmp) if u['kind'] == 'Slice Header' and v(u, 'idr_pic_id') is not None]
            return ('--join-idr-pic-id=1',) if ids and ids[-1] == 0 else ()

        level_auto = any(a in ('--level=auto',) for a in opts)
        res = cut_all(lambda i, done: idr_id_after(done))
        if len(res) > 1 and any((r_['summary'].get('timing_sei') or {}).get('hrd') for r_ in res):  # the SPS signals NAL or VCL HRD
            refuse('join with HRD signalling: the CPB is not modelled across a join')
        reorders = {r_['summary'].get('reorder', 0) for r_ in res}
        levels = {r_['summary'].get('level') for r_ in res}
        again = len(res) > 1 and (len(reorders) > 1 or (level_auto and len(levels) > 1))
        if again:
            fl = [f'--join-reorder={max(reorders)}'] + ([f'--level={max(levels)}'] if level_auto and len(levels) > 1 else [])
            if level_auto and len(levels) > 1: opts[:] = [a for a in opts if a != '--level=auto']
            res = cut_all(lambda i, done: fl + list(idr_id_after(done)))
        sps_sets = {x for r_ in res for x in sps_nals(r_['out'])}  # distinct SPS contents in the output
        heads = {r_['summary']['head']['sps_id'] for r_ in res if r_['summary'].get('head')}
        if heads:  # T4: a smart range's head carries its own SPS id (design section 3); only the source's id is compared
            import smartcut
            sps_sets = {x for x in sps_sets if smartcut.sps_fields(sys.modules[__name__], x)['id'] not in heads}
        warnings = []
        for i, r_ in enumerate(res):
            for w_ in r_['warnings']:
                warnings.append(f'range {i + 1}: {w_}')
        if len(res) > 1 and len(sps_sets) > 1:
            warnings.append('the ranges carry different SPS contents under one id (the source re-sends a changed SPS between '
                            'ranges); each range keeps its own in-band')
        for w_ in warnings:
            sys.stderr.write('WARNING: ' + w_ + '\n')
        if len(res) == 1:  # adjacent ranges merged into one: the output is the lone cut's (`--end`), byte for byte
            shutil.copyfile(res[0]['out'], outp)
            shutil.copyfile(res[0]['out'] + '.aus.json', outp + '.aus.json')
            print(json.dumps(dict(res[0]['summary'], join=dict(ranges=[[a, b] for a, b in merged],
                                                               requested=[[a, b] for a, b in rs]))))
            if res[0]['rc'] == 4: sys.exit(4)
            return
        # concatenate
        aus, au_bytes, rng, ranges, off = [], [], [], [], 0
        with open(outp, 'wb') as sink:
            for i, r_ in enumerate(res):
                m = json.load(open(r_['out'] + '.aus.json'))
                data = open(r_['out'], 'rb').read()
                sink.write(data)
                for a_ in m['aus']:
                    aus.append([a_[0] + off, *a_[1:]] if isinstance(a_, list) else a_ + off)
                au_bytes += m['au_bytes']
                rng += [i] * len(m['aus'])
                s_ = r_['summary']
                ep = s_.get('end_point') or {}
                pw = (s_.get('parse') or {}).get('window')
                ranges.append(dict(A=r_['a'], B=r_['b'], S=pw.get('start_sample') if pw else 0, d_max=ep.get('d_max'),
                                   parse_window=pw, byte_start=off,
                                   byte_end=off + len(data), cut=m))
                off += len(data)
        first = json.load(open(res[0]['out'] + '.aus.json'))
        meta = {k: first[k] for k in ('level', 'profile', 'pic_mbs') if k in first}
        meta['level'] = max(r_['cut'].get('level') or 0 for r_ in ranges) or first.get('level')
        json.dump(dict(N=merged[0][0], aus=aus, au_bytes=au_bytes, synthesized_aus=first.get('synthesized_aus'),
                       range=rng, ranges=ranges, join=len(res) > 1, **meta), open(outp + '.aus.json', 'w'))
        summary = dict(join=dict(ranges=[[a, b] for a, b in merged], requested=[[a, b] for a, b in rs],
                                 reorder=max(reorders), recut_for_one_sps=again, sps_versions=len(sps_sets),
                                 idr_pic_id=[r_['idr_pic_id'] for r_ in res]),
                       ranges=[r_['summary'] for r_ in res], seconds_total=round(time.time() - t0, 2))
        if warnings: summary['warnings'] = warnings
        print(json.dumps(summary))
        if any(r_['rc'] == 4 for r_ in res):
            sys.exit(4)
    finally:
        shutil.rmtree(td, True)


if __name__ == '__main__':
    main()
