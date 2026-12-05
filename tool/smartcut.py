"""smartcut.py: the T4 smart cut and the --speed choice (docs/design/smart-cut-and-choice.md; METHOD.md "Smart cut").

Called by pcmcut.py's main() on every single cut. --speed=V (integer 0..100, experimental: the scale may change;
default 0) chooses between
  exact  the method of METHOD.md (pcmcut.py's own path; its output files are byte-identical to v9 whenever V selects it);
  smart  head: display N .. k'-1 re-encoded with libx264 (one IDR, no other, exactly k'-N pictures), then the copy piece
         from k', the first sync sample after N (an IDR): every NAL unit from k' on copied, only the SPS rewritten as
         M3.8 says (pcmcut.py --copy-from-idr);
  copy   N is itself an IDR sync sample: the copy piece from N, no head.
V = 0: always exact. V = 100: smart (or copy) whenever the design's section 5 allows it. Between: smart when
V x T_exact >= (100 - V) x T_smart, with T_exact = decoded / D + R x w and T_smart = G / D + F / E + the smart cut's
fixed costs (the head's setup; the start of the copy piece's process when there is one), measured with the calibration
(design section 6; the M3.7 patch term P x c is left out in this build).
The head's encoder is set from libavcodec's values for the source in the way skeskinen/smartcut does (MIT, see NOTICE):
encoder(), enc_frame(), x264_profile(). plan() reads the SPS with sps_fields (no subprocess per cut); tests/selfcheck.py
compares every field it returns with ffmpeg's CBS parser (pcmcut.trace). One stderr line 'METHOD: <method> (<reason>)' on every run; the
JSON summary gets method, speed, reason, choice (and head, tail, actual_s on a smart cut).
Calibration (D decode fps, E libx264 veryfast CRF 18 encode fps, w seconds per raw picture), one entry per
(width x height, host, CPU count, PyAV build, preset): default file ~/.cache/idrcut/speed.json, measured on the first
run that needs it and updated after every smart run (mean of the last 5); --recalibrate measures it again.
--calibration=FILE: that file instead, READ-ONLY (an entry it lacks is measured once and added; an entry it has is never
changed), so the same inputs give the same choice. Joins (--ranges), raw .h264 input, --level, --profile, --only-cut:
exact, with the reason named.
"""
import json, os, socket, subprocess, sys, tempfile, time
from fractions import Fraction

PRESET, CRF, CAL_FRAMES = 'veryfast', 18, 60
PROFILES = {66: 'baseline', 77: 'main', 100: 'high'}
RULE = 'V*T_exact >= (100-V)*T_smart'


def opt(name, default=None):
    return next((a.split('=', 1)[1] for a in sys.argv if a.startswith(name + '=')), default)


class Refused(Exception):
    """the smart cut is not possible for this cut: the text is the reason (design section 5)"""


# ---------- small parsers ----------
HIGH = (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135)


def sps_fields(pc, sps):
    """the fields of an SPS NAL unit the smart cut uses (7.3.2.1.1, E.1.1), read from the whole NAL unit: id, profile,
    level, max_num_ref_frames, coded size, frame cropping (pixels: left, top, right, bottom), HRD flags"""
    r = pc._R(pc.unescape(sps[1:]), short=ValueError)
    prof = r.u(8); cs = r.u(8); lvl = r.u(8)
    sid, cf = r.ue(), 1
    if prof in HIGH:
        cf = r.ue()
        if cf == 3: r.u(1)
        r.ue(); r.ue(); r.u(1)
        if r.u(1):
            for i in range(12 if cf == 3 else 8):
                if r.u(1):
                    last = nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + r.se() + 256) % 256
                        last = nxt or last
    r.ue()
    pt = r.ue()
    if pt == 0: r.ue()
    elif pt == 1:
        r.u(1); r.se(); r.se()
        for _ in range(r.ue()): r.se()
    max_refs = r.ue(); r.u(1)
    wmb, hmu = r.ue() + 1, r.ue() + 1
    fmo = r.u(1)  # frame_mbs_only_flag
    if not fmo: r.u(1)
    r.u(1)
    crop = [0, 0, 0, 0]
    if r.u(1):
        l, rt, t, bt = r.ue(), r.ue(), r.ue(), r.ue()
        ux, uy = (1, 2 - fmo) if cf == 0 else ((2 if cf in (1, 2) else 1), (2 if cf == 1 else 1) * (2 - fmo))
        crop = [l * ux, t * uy, rt * ux, bt * uy]
    hrd = False
    if r.u(1):  # VUI
        if r.u(1) and r.u(8) == 255: r.u(32)
        if r.u(1): r.u(1)
        if r.u(1):
            r.u(4)
            if r.u(1): r.u(24)
        if r.u(1): r.ue(); r.ue()
        if r.u(1): r.u(32); r.u(32); r.u(1)
        for _ in range(2):  # nal_hrd_parameters_present_flag, vcl_hrd_parameters_present_flag
            if r.u(1):
                hrd = True
                cnt = r.ue() + 1; r.u(8)
                for _c in range(cnt): r.ue(); r.ue(); r.u(1)
                r.u(20)
    return dict(id=sid, profile=prof, constraints=cs, level=lvl, max_refs=max_refs, wmb=wmb, hmb=hmu * (2 - fmo),
                frame_mbs_only=fmo, crop=crop, hrd=hrd, chroma=cf)


def pps_ids(pc, pps):
    r = pc._R(pc.unescape(pps[1:16]), short=ValueError)
    return r.ue(), r.ue()


# ---------- calibration ----------
def cal_key(w, h):
    import av
    return f'{w}x{h}|{socket.gethostname()}|{os.cpu_count()}cpu|pyav-{av.__version__}-libx264|{PRESET}'


def load_cal(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return {}


X264_PROFILES = ('baseline', 'main', 'high', 'high10', 'high422', 'high444')


def x264_profile(name, idc):
    """libavcodec's profile name as an x264 profile. The mapping is skeskinen/smartcut's (smartcut/video_cutter.py,
    init_encoder; MIT, see NOTICE): Baseline and High 4:4:4 by name, any other name lower-cased without ':' and ' '.
    A name x264 does not have (Constrained High, Progressive High) falls back to the profile_idc table."""
    p = None
    if name:
        if 'Baseline' in name: p = 'baseline'
        elif 'High 4:4:4' in name: p = 'high444'
        else: p = name.lower().replace(':', '').replace(' ', '')
    return p if p in X264_PROFILES else PROFILES.get(idc)


SRC_FIELDS = ('color_range', 'colorspace', 'color_primaries', 'color_trc')


def encoder(src, frame, rate, sps_id, keyint, crop=None, profile_idc=None, level=None):
    """the head's libx264 context, set from the source as skeskinen/smartcut sets its own (smartcut/video_cutter.py,
    _ensure_enc_codec and init_encoder; MIT, see NOTICE): width, height and pixel format as the decoder gives them (no
    conversion), the sample aspect ratio copied, the profile mapped from the decoder's profile name, x264-params sps-id
    for a free id. src: libavcodec's parsed values for the head window (decode_window). Added here: the colour fields
    copied (libx264 writes them and the full-range flag into its VUI), the level, and the source SPS's frame cropping
    as x264's crop-rect (frame: a coded picture, decoded with apply_cropping=0; crop: pixels left, top, right, bottom),
    so the head's SPS has the source's coded size and the source's display rectangle."""
    import av
    e = av.CodecContext.create('libx264', 'w')
    e.width, e.height, e.pix_fmt = frame.width, frame.height, frame.format.name
    if src.get('sar'): e.sample_aspect_ratio = src['sar']
    for a in SRC_FIELDS:
        if src.get(a) is not None: setattr(e, a, src[a])
    e.framerate = rate
    e.time_base = 1 / rate
    xp = [f'keyint={keyint}', f'min-keyint={keyint}', 'scenecut=0', f'sps-id={sps_id}', 'bframes=0',
          'repeat-headers=1', 'annexb=1', 'aud=0']
    if crop and any(crop): xp.append('crop-rect=' + ','.join(map(str, crop)))
    o = {'preset': PRESET, 'crf': str(CRF), 'x264-params': ':'.join(xp)}
    prof = x264_profile(src.get('profile'), profile_idc)
    if prof: o['profile'] = prof
    level = level or src.get('level')
    if level and level > 0: o['level'] = f'{level // 10}.{level % 10}'
    e.options = o
    return e


def enc_frame(f, n):
    """the decoded picture as the encoder takes it: its own pixel format and samples, no conversion, picture type left
    to the encoder (skeskinen/smartcut recode_segment: pict_type NONE; MIT, see NOTICE)"""
    import av
    f.pts = n
    f.pict_type = av.video.frame.PictureType.NONE
    return f


def decode_window(path, n_skip, n_keep):
    """decode the Annex B window; frames come out in display order from its first picture (an IDR shown first).
    Returns (frames, src): src holds libavcodec's values for the stream (profile name, level, sample aspect ratio,
    display size, colour range and description), which the head's encoder is set from"""
    import av
    c = av.open(path, format='h264')
    s = c.streams.video[0]
    s.thread_type = 'AUTO'
    # apply_cropping 0: the coded pictures (the head carries the source's crop itself). strict 1: an SPS without
    # bitstream_restriction gets the full reorder buffer from the start; otherwise libavcodec guesses the depth, grows it
    # on the way and drops a picture when it does (r_reference_b_reorder: 20 of 21 pictures)
    s.codec_context.options = {'apply_cropping': '0', 'strict': '1'}
    out, i = [], 0
    for f in c.decode(s):
        if i >= n_skip:
            out.append(f)
        i += 1
        if i >= n_skip + n_keep: break
    cc = s.codec_context  # libavcodec's parsed values of the SPS the window's pictures use
    src = dict(profile=cc.profile, level=getattr(cc, 'level', None), sar=cc.sample_aspect_ratio or None,
               width=cc.width, height=cc.height, **{a: getattr(cc, a, None) for a in SRC_FIELDS})
    c.close()
    return out, src


HEAD_FIXED_S, COPY_FIXED_S = 0.10, 0.15  # used when a calibration entry was written before these were measured


def calibrate(pc, win_path, w, h, rate):
    """D, E measured on this source's window (up to CAL_FRAMES frames), w on one raw picture by pcmcut's writer; the
    smart cut's fixed costs, which the exact method does not pay a second time: head_fixed_s (open the window, set up
    the decoder and libx264, one picture through both) and copy_fixed_s (start of the copy piece's process: Python and
    pcmcut's import, timed on `pcmcut.py --help`)"""
    t = time.time()
    frames, src = decode_window(win_path, 0, CAL_FRAMES)
    td = max(time.time() - t, 1e-3)
    e = encoder(src, frames[0], rate, 1, len(frames) + 10)
    t = time.time()
    for n, f in enumerate(frames):
        e.encode(enc_frame(f, n))
    e.encode(None)
    te = max(time.time() - t, 1e-3)
    t = time.time()
    raw_picture(pc, frames[0], w, h)
    tw = time.time() - t
    t = time.time()
    one, src = decode_window(win_path, 0, 1)
    e = encoder(src, one[0], rate, 1, 11)
    e.encode(enc_frame(one[0], 0)); e.encode(None)
    th = time.time() - t
    t = time.time()
    subprocess.run([sys.executable, os.path.abspath(pc.__file__), '--help'], capture_output=True)
    tc = time.time() - t
    return dict(decode_fps=round(len(frames) / td, 1), encode_fps=round(len(frames) / te, 1), raw_write_s=round(tw, 4),
                head_fixed_s=round(th, 3), copy_fixed_s=round(tc, 3),
                measured_at=time.strftime('%Y-%m-%d %H:%M'), host=socket.gethostname(), preset=PRESET,
                frames=len(frames), history=[])


def raw_picture(pc, frame, w, h):
    """one all-I_PCM picture of this size with pcmcut's writer (its time is w; the samples' values do not change it)"""
    wmb, hmb = (w + 15) // 16, (h + 15) // 16
    Wp, Hp = wmb * 16, hmb * 16
    f = bytes([128]) * (Wp * Hp * 3 // 2)
    planes = (f[:Wp * Hp], f[Wp * Hp:Wp * Hp * 5 // 4], f[Wp * Hp * 5 // 4:])
    sps = dict(log2_max_frame_num=4, poc_type=0, log2_max_poc_lsb=4, max_refs=1, wmb=wmb, hmb=hmb, sps_id=0)

    class Zero(dict):
        def __missing__(self, k): return 0
    pc.write_pcm_slice(planes, sps, Zero(id=0, sps_id=0), True, 3, 0, 0)


# ---------- the plan (MP4 index and the GOP's sample headers; no decode) ----------
HRD_TEXT = 'smart cut: HRD signalled (the CPB across the head/tail join is not modelled)'
INTERLACED_TEXT = 'smart cut: interlaced/field coding (the head would be re-encoded as progressive frames)'


def plan(pc, inp, N, B):
    try:
        ix = pc.mp4_index(inp)
    except pc.WindowFallback as ex:
        raise Refused(f'smart cut: the MP4 index could not be read ({ex})')
    n, cts = ix['n'], ix['cts']
    if not 0 <= N < n: raise Refused(f'smart cut: N={N} outside 0..{n - 1}')
    # 11.8.2: an end point outside N..last goes to the exact method, which refuses it (before: B = N - 1 raised IndexError
    # in the head's plan, and a B past the last frame was ignored)
    if B is not None and not N <= B < n: raise Refused(f'smart cut: end point B={B} outside {N}..{n - 1}')
    # N counts the pictures of the README extraction: it is the MP4's sample order only under this rule, so it is
    # tested before anything below reads a sample by N (build attempt 5: on r_intra_refresh picture N is sample N+1,
    # and a test on sample N said 'no IDR at or before the cut' at an IDR)
    try:
        pc.extraction_keeps_all(ix)
    except pc.WindowFallback:
        raise Refused("smart cut: the track's first sample is not a sync sample or its edit list drops samples "
                      '(the cut index does not name an MP4 sample)')
    rank = sorted(range(n), key=cts.__getitem__)
    d_N = rank[N]
    f = open(inp, 'rb')
    try:
        def nals(s): return pc.sample_nals(f, ix, s)
        def is_idr(s): return any(x[0] & 0x1f == 5 for x in nals(s))
        sync = sorted(ix['sync'])
        k = next((s for s in reversed(sync) if s <= d_N and is_idr(s)), None)
        if k is None: raise Refused('smart cut: no IDR at or before the cut')
        if k and min(cts[k:]) <= max(cts[:k]):
            raise Refused('smart cut: the IDR before the cut is not first in output order')
        nxt = next((s for s in sync if s > d_N), None)
        kn = nxt if nxt is not None else n  # k'; n when no keyframe follows N (the head runs to the last frame)
        sps_k, pps_k = pc.active_sets(f, ix, k)
        sps_n, pps_n = pc.active_sets(f, ix, nxt) if nxt is not None else ({}, {})
        try:
            infos = {x: sps_fields(pc, x) for x in list(sps_k.values()) + list(sps_n.values())}
            # the SPS the IDR at k uses: its first slice's PPS (7.3.3: first_mb_in_slice, slice_type, pic_parameter_set_id)
            r = pc._R(pc.unescape(next(x for x in nals(k) if x[0] & 0x1f == 5)[1:17]), short=ValueError)
            r.ue(); r.ue()
            sps = sps_k[pps_ids(pc, pps_k[r.ue()])[1]]
        except (ValueError, KeyError, StopIteration):
            raise Refused('smart cut: a parameter set could not be read')
        if any(i['hrd'] for i in infos.values()): raise Refused(HRD_TEXT)
        # 11.8.3: an interlaced source goes to the exact method, which refuses it. The head is re-encoded as progressive
        # frames, so it would lose the source's field coding; with a keyframe after N the copy piece already refused it
        # (pcmcut's SPS check), but a cut with no keyframe after N was written as a smart cut of progressive frames
        if any(not i['frame_mbs_only'] for i in infos.values()): raise Refused(INTERLACED_TEXT)
        used = set(sps_k) | set(pps_k) | set(sps_n) | set(pps_n)
        H = next((i for i in range(32) if i not in used), None)
        info = infos[sps]
        # the exact head (design section 6): decode from k to the last picture shown up to N; R rebuilt references
        d_max = max(rank[d] for d in range(k, N + 1))
        refs = sum(1 for s in range(k, d_max + 1) if any(x[0] & 0x1f in (1, 5) and x[0] & 0x60 for x in nals(s)))
    finally:
        f.close()
    return dict(ix=ix, n=n, k=k, kn=kn, d_N=d_N, has_next=nxt is not None, N=N, B=B, profile_idc=info['profile'],
                level_idc=info['level'], H=H, decoded=d_max - k + 1, R=min(info['max_refs'], refs),
                max_refs=info['max_refs'], sps=info, copy=N == k and d_N == N,
                next_idr=nxt is None or any(x[0] & 0x1f == 5 for x in pc.sample_nals(open(inp, 'rb'), ix, nxt)))


def head_slices_ok(pc, win, p):
    """design section 5: a Baseline (without constraint_set1) or Extended stream may use arbitrary slice order,
    redundant pictures or SP/SI slices, which the head's decoder does not decode: looked for in the head window itself"""
    if not (p['profile_idc'] == 88 or (p['profile_idc'] == 66 and not p['sps']['constraints'] & 0x40)):
        return
    key = prev = None
    for u in pc.trace(win):
        if u['kind'] == 'Picture Parameter Set' and pc.v(u, 'num_slice_groups_minus1'):
            raise Refused('smart cut: the head was refused (slice groups (FMO))')
        if u['kind'] != 'Slice Header': continue
        k_ = (pc.v(u, 'frame_num'), pc.v(u, 'pic_order_cnt_lsb', 0), pc.v(u, 'nal_unit_type'), pc.v(u, 'idr_pic_id', 0))
        mb = pc.v(u, 'first_mb_in_slice')
        aso = (mb != 0) if k_ != key else mb <= prev
        if aso or pc.v(u, 'redundant_pic_cnt', 0) or pc.v(u, 'slice_type') % 5 > 2:
            raise Refused(f"smart cut: the head window uses arbitrary slice order, redundant pictures or SP/SI slices "
                          f"(profile {p['profile_idc']})")
        key, prev = k_, mb


def predict(p, cal, head_only):
    """T_exact = decoded / D + R x w; T_smart = G / D + F / E + the head's fixed cost + the copy piece's (when there is one)"""
    D, E, w = cal['decode_fps'], cal['encode_fps'], cal['raw_write_s']
    t_exact = p['decoded'] / D + p['R'] * w
    if head_only:
        G, F = p['B'] - p['k'] + 1, p['B'] - p['N'] + 1
    else:
        G, F = p['kn'] - p['k'], p['kn'] - p['N']
    fixed = cal.get('head_fixed_s', HEAD_FIXED_S) + (cal.get('copy_fixed_s', COPY_FIXED_S) if p['has_next'] and not head_only else 0)
    return t_exact, G / D + F / E + fixed, G, F


# ---------- dispatch ----------
def emit(line):
    sys.stderr.write('METHOD: ' + line + '\n')
    sys.stderr.flush()


def run_exact(main_exact, fields):
    """the exact method; its stdout summary gets the method fields (its output files are not touched)"""
    import io, contextlib
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = main_exact()
    finally:
        out = buf.getvalue()
        lines = out.rstrip('\n').split('\n') if out else []
        try:
            j = json.loads(lines[-1]); j.update(fields); lines[-1] = json.dumps(j)
        except (ValueError, IndexError, AttributeError):
            pass
        if lines: sys.stdout.write('\n'.join(lines) + '\n')
        sys.stdout.flush()
    return rc


def exact_because(main_exact, V, why, choice=None):
    emit(f'exact (speed={V}: {why})')
    return run_exact(main_exact, dict(method='exact', speed=V, reason=f'speed={V}: {why}', choice=choice,
                                      smart_refused=why))


def dispatch(pc, main_exact):
    V = pc.SPEED
    if not 0 <= V <= 100: pc.refuse(f'--speed={V}: the value is an integer 0..100')
    pos = [a for a in sys.argv[1:] if not a.startswith('--')]
    if V == 0:
        emit('exact (speed=0)')
        return run_exact(main_exact, dict(method='exact', speed=0, reason='speed=0', choice=None))
    if pc.RANGES is not None:  # each range is cut by its own call with the same --speed (design section 8)
        return run_join(main_exact, V)
    if not pc.is_mp4(pos[0]):
        return exact_because(main_exact, V, 'smart cut: the input is not an MP4 (the smart cut reads the MP4 index)')
    if any(a.startswith(('--level=', '--profile=', '--only-cut', '--full-parse', '--decode-from-start')) for a in sys.argv):
        return exact_because(main_exact, V, 'smart cut: --level, --profile, --only-cut, --full-parse and '
                                            '--decode-from-start use the exact method in this build')
    import atexit, shutil
    td = tempfile.mkdtemp(prefix='smartcut-')
    atexit.register(shutil.rmtree, td, True)
    t_start = time.time()
    try:
        return smart_or_exact(pc, main_exact, pos[0], int(pos[1]), pos[2], pc.END_B, V, td, t_start)
    except Refused as ex:
        return exact_because(main_exact, V, str(ex))
    except (OSError, ValueError) as ex:  # av.error.FFmpegError is an OSError: a decoder or encoder error in the head
        return exact_because(main_exact, V, f'smart cut: the head could not be made ({type(ex).__name__}: {str(ex)[:120]})')


def run_join(main_exact, V):
    """join_main runs; then one METHOD line per range, from each range's own summary"""
    import io, contextlib
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = main_exact()
    finally:
        out = buf.getvalue()
        lines = out.rstrip('\n').split('\n') if out else []
        try:
            j = json.loads(lines[-1])
            rs = j.get('ranges') if isinstance(j.get('ranges'), list) else [j]
            spans = (j.get('join') or {}).get('ranges') or []
            for i, r in enumerate(rs):
                a_b = f' [{spans[i][0]},{spans[i][1]}]' if i < len(spans) else ''
                emit(f"range {i + 1}{a_b}: {r.get('method', 'exact')} ({r.get('reason', f'speed={V}')})")
            j['speed'] = V
            j['methods'] = [r.get('method', 'exact') for r in rs]
            lines[-1] = json.dumps(j)
        except (ValueError, IndexError, AttributeError):
            pass
        if lines: sys.stdout.write('\n'.join(lines) + '\n')
        sys.stdout.flush()
    return rc


def copy_piece(pc, inp, kn, out, B):
    """pcmcut.py --copy-from-idr at k' (a subprocess: pcmcut reads its options from its own argv)"""
    cmd = [sys.executable, os.path.abspath(pc.__file__), inp, str(kn), out, '--copy-from-idr']
    if B is not None: cmd.append(f'--end={B}')
    cmd += [a for a in sys.argv if a == '--keep-sps' or a.startswith('--join-reorder=')]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise Refused(f'smart cut: the copy piece at {kn} was refused ({r.stderr.strip()[-200:]})')
    j = json.loads(r.stdout.strip().split('\n')[-1])
    if not j.get('copied_unchanged'):
        raise Refused(f'smart cut: the copy piece at {kn} was refused (it did not run as a byte copy)')
    return j


def smart_or_exact(pc, main_exact, inp, N, outp, B, V, td, t_start):
    p = plan(pc, inp, N, B)
    if p['copy']:  # N is an IDR sync sample, first in output order from it on: no head, so no head condition applies
        reason = f'speed={V}: N is an IDR; byte copy from N, no head'
        j = copy_piece(pc, inp, N, outp, B)  # refused: the exact method (Refused, caught by dispatch)
        emit(f'copy ({reason})')
        j.update(method='copy', speed=V, reason=reason, smart_refused=None,
                 choice=dict(rule=RULE, predicted_s=None, inputs=dict(position=0, reencoded_frames=0,
                                                                      gop_frames=p['kn'] - p['k']), smart_refused=None))
        j['actual_s'] = round(time.time() - t_start, 2)
        print(json.dumps(j))
        return 0
    if not p['next_idr']:
        raise Refused(f"smart cut: next keyframe d={p['kn']} is not an IDR")
    try:
        import av
        av.codec.Codec('libx264', 'w')
    except Exception:
        raise Refused('smart cut: libx264 not available in PyAV')
    if p['profile_idc'] not in PROFILES:
        raise Refused(f"smart cut: profile {p['profile_idc']} has no matching libx264 profile")
    if p['H'] is None:
        raise Refused('smart cut: no free parameter-set id for the head')
    head_only = B is not None and B < p['kn']
    # the head window k .. k'-1 (or to the end), written once with the sets in effect at k: the calibration and the head
    # decode read it. It needs only an IDR at k shown first from k on (plan); pcmcut's bounded-window rules are not its
    win = os.path.join(td, 'head.h264')
    try:
        with open(inp, 'rb') as f_:
            pc.write_span(f_, p['ix'], p['k'], p['kn'] - 1, win)
    except pc.WindowFallback as ex:
        raise Refused(f'smart cut: the head window could not be read ({ex})')
    head_slices_ok(pc, win, p)
    si = p['sps']
    CW, CH, crop = si['wmb'] * 16, si['hmb'] * 16, si['crop']
    W, Hh = CW - crop[0] - crop[2], CH - crop[1] - crop[3]  # the display size, as the source's SPS gives it
    with av.open(inp) as c:
        vs = c.streams.video[0]
        rate = vs.average_rate or vs.guessed_rate or Fraction(30)
    p['pic_mbs'] = si['wmb'] * si['hmb']
    ro = opt('--calibration')
    cal_path = ro or os.path.join(os.path.expanduser('~'), '.cache', 'idrcut', 'speed.json')
    cals = load_cal(cal_path)
    key = cal_key(W, Hh)
    if key not in cals or (not ro and '--recalibrate' in sys.argv):
        cals[key] = calibrate(pc, win, W, Hh, rate)
        os.makedirs(os.path.dirname(os.path.abspath(cal_path)), exist_ok=True)
        json.dump(cals, open(cal_path, 'w'), indent=1)
    cal = cals[key]
    t_ex, t_sm, G, F = predict(p, cal, head_only)
    # the choice is made on the values that are printed (3 decimals), so the printed rule and the method always agree
    t_ex, t_sm = round(t_ex, 3), round(t_sm, 3)
    fx = (cal.get('head_fixed_s', HEAD_FIXED_S), cal.get('copy_fixed_s', COPY_FIXED_S))
    smart = V == 100 or V * t_ex >= (100 - V) * t_sm
    choice = dict(rule=RULE, predicted_s=dict(exact=t_ex, smart=t_sm), smart_refused=None,
                  inputs=dict(codec='h264', profile_idc=p['profile_idc'], level_idc=p['level_idc'], gop_frames=G,
                              position=N - p['k'], reencoded_frames=F, raw_pictures=p['R'], decoded_exact=p['decoded'],
                              decode_fps=cal['decode_fps'], encode_fps=cal['encode_fps'], raw_write_s=cal['raw_write_s'],
                              head_fixed_s=fx[0], copy_fixed_s=fx[1], display=[W, Hh], coded=[CW, CH], crop=crop,
                              calibration=dict(file=cal_path, read_only=bool(ro), key=key, measured_at=cal['measured_at'],
                                               host=cal['host'], preset=cal['preset'])))
    detail = (f'predicted exact {t_ex:.3f} s, smart {t_sm:.3f} s; GOP {G}, cut at +{N - p["k"]}, {F} frames '
              f're-encoded, {p["R"]} raw pictures avoided; libx264 {PRESET} {cal["encode_fps"]:.0f} fps, decode '
              f'{cal["decode_fps"]:.0f} fps, measured {cal["measured_at"][:10]} {cal["host"]}')
    reason = f'speed={V}: {detail}'
    if not smart:
        emit(f'exact ({reason})')
        return run_exact(main_exact, dict(method='exact', speed=V, reason=reason, choice=choice))
    # the copy piece first: when it cannot be a plain copy, the exact method runs before any head is encoded
    tail = os.path.join(td, 'tail.h264')
    tj = copy_piece(pc, inp, p['kn'], tail, B) if p['has_next'] and not head_only else None
    emit(f'smart ({reason})')
    t = time.time()
    frames, src = decode_window(win, N - p['k'], F)
    t_dec = time.time() - t
    vui = {a: (str(v_) if a == 'sar' else getattr(v_, 'value', v_)) for a, v_ in src.items()
           if a in SRC_FIELDS + ('sar',) and v_ is not None}
    if len(frames) != F or (frames[0].width, frames[0].height) != (CW, CH):
        raise Refused(f'smart cut: the head decode gave {len(frames)} of {F} frames'
                      + (f' of {frames[0].width}x{frames[0].height} for a {CW}x{CH} stream' if frames else ''))
    t = time.time()
    head = encode_head(pc, frames, src, rate, p, tail if tj else None, crop)
    t_enc = time.time() - t
    meta = write_output(pc, outp, head, N, tail if tj else None, p, B, head_only)
    summ = dict(cut_display=N, method='smart', speed=V, reason=reason, choice=choice, synthesized=0, pcm_bytes=0,
                extra_idr=False, copied_unchanged=False, level=meta['level'], reorder=(tj or {}).get('reorder', 0),
                head=dict(first=N, last=N + F - 1, frames=F, bytes=sum(len(x) for x in head), encoder='libx264',
                          preset=PRESET, crf=CRF, sps_id=p['H'], pps_id=p['H'], profile_idc=p['profile_idc'],
                          display=[W, Hh], coded=[CW, CH], crop=crop, pix_fmt=frames[0].format.name,
                          x264_profile=x264_profile(src.get('profile'), p['profile_idc']),
                          level_idc=p['level_idc'], bframes=0, vui=vui, seconds_decode=round(t_dec, 2),
                          seconds_encode=round(t_enc, 2)),
                tail=None if not tj else dict(first=p['kn'], copied_unchanged=True, sps_rewritten=tj.get('sps_rewritten'),
                                               parse=tj.get('parse')),
                avcc_sets=meta['avcc_sets'], access_units=len(meta['aus']))
    summ['actual_s'] = round(time.time() - t_start, 2)
    print(json.dumps(summ))
    update_cal(cal_path, ro, key, cals, (F + N - p['k'], t_dec), (F, t_enc))
    return 0


def update_cal(path, ro, key, cals, dec, enc):
    """design section 6: the entry follows this machine's measured rates (mean of the last 5); never under --calibration"""
    if ro: return
    c = cals[key]
    h = c.setdefault('history', [])
    h.append(dict(dec=dec, enc=enc))
    del h[:-5]
    ds = [x['dec'][0] / x['dec'][1] for x in h if x['dec'][1] > 0]
    es = [x['enc'][0] / x['enc'][1] for x in h if x['enc'][1] > 0 and x['enc'][0] >= 10]  # 1-frame heads say little
    if ds: c['decode_fps'] = round(sum(ds) / len(ds), 1)
    if es: c['encode_fps'] = round(sum(es) / len(es), 1)
    try:
        json.dump(cals, open(path, 'w'), indent=1)
    except OSError:
        pass


def encode_head(pc, frames, src, rate, p, tail, crop=None):
    """libx264, closed: one IDR first, exactly len(frames) pictures; returns the access units (Annex B bytes).
    Two IDRs in a row must differ in idr_pic_id (7.4.3): the head's IDR avoids the next IDR's id when the head is one
    picture, and 0 when a join range before it ends on an IDR with id 0 (--join-idr-pic-id=1, as the exact method)."""
    import av

    def enc(fr, dup):
        e = encoder(src, fr[0], rate, p['H'], len(fr) + 10, crop, p['profile_idc'], p['level_idc'])
        if dup: e.options = dict(e.options, **{'forced-idr': '1'})
        aus = []
        for n, f in enumerate(([fr[0]] if dup else []) + list(fr)):
            g = enc_frame(f, n)
            if dup and n <= 1:
                g.pict_type = av.video.frame.PictureType.I
            aus += [bytes(x) for x in e.encode(g)]
        aus += [bytes(x) for x in e.encode(None)]
        # x264 writes 3-byte start codes before some NAL units; every NAL unit gets a 4-byte one, as pcmcut writes
        # (mux.py splits access units at 4-byte start codes)
        aus = [b''.join(b'\x00\x00\x00\x01' + n for n in pc.split_nals(a)) for a in aus]
        return aus[1:] if dup else aus
    avoid = set()
    if len(frames) == 1 and tail: avoid.add(idr_pic_id(pc, first_au(tail)))
    if '--join-idr-pic-id=1' in sys.argv: avoid.add(0)
    aus = enc(frames, False)
    if len(aus) != len(frames):
        raise Refused(f'smart cut: the encoder wrote {len(aus)} access units for {len(frames)} pictures')
    if idr_pic_id(pc, aus[0]) in avoid:
        # x264 alternates idr_pic_id per IDR: the second of two IDR encodes of the first picture carries the other value;
        # the first is dropped (nothing after an IDR refers to a picture before it)
        aus = enc(frames, True)
        if len(aus) != len(frames) or idr_pic_id(pc, aus[0]) in avoid or not any(
                x[0] & 0x1f == 7 for x in pc.split_nals(aus[0])):
            raise Refused("smart cut: the head's IDR could not get an idr_pic_id other than its neighbour's")
    return aus


def idr_pic_id(pc, data):
    fd, path = tempfile.mkstemp(suffix='.h264')
    os.write(fd, data); os.close(fd)
    try:
        return next((pc.v(u, 'idr_pic_id') for u in pc.trace(path) if u['kind'] == 'Slice Header'), None)
    finally:
        os.unlink(path)


def first_au(path):
    j = json.load(open(path + '.aus.json'))
    with open(path, 'rb') as f:
        return f.read(j['aus'][1][0]) if len(j['aus']) > 1 else f.read()


def write_output(pc, outp, head, N, tail, p, B, head_only):
    """OUT.h264 = the head's access units, then the copy piece; OUT.h264.aus.json in pcmcut's layout (mux.py reads it)"""
    aus, au_bytes, off, tmeta = [], [], 0, None
    with open(outp, 'wb') as o:
        for i, a in enumerate(head):
            aus.append([off, N + i]); au_bytes.append(len(a)); o.write(a); off += len(a)
        if tail:
            tmeta = json.load(open(tail + '.aus.json'))
            with open(tail, 'rb') as t:
                for b in iter(lambda: t.read(1 << 24), b''):
                    o.write(b)
            aus += [[off + a[0], a[1]] for a in tmeta['aus']]
            au_bytes += tmeta['au_bytes']
    meta = dict(N=N, aus=aus, au_bytes=au_bytes, synthesized_aus=0, pcm_after_aus=[],
                level=max(p['level_idc'], (tmeta or {}).get('level') or 0), profile=p['profile_idc'],
                pic_mbs=(tmeta or {}).get('pic_mbs') or p['pic_mbs'], slices_per_au=None, method='smart', head_aus=len(head),
                tail_au0=len(head) if tail else None,
                avcc_sets=dict(sps=[p['H']], pps=[p['H']], tail_sets=bool(tail)))
    if B is not None and B < p['n'] - 1:
        meta.update(ranges=[dict(A=N, B=B, S=0, d_max=None, parse_window=None)], range=[0] * len(aus),
                    last_display=p['n'] - 1)
    json.dump(meta, open(outp + '.aus.json', 'w'))
    return meta
