#!/usr/bin/env python3
"""Fast self-check: make synthetic H.264 clips with ffmpeg's test sources, cut each at a few frames with
tool/pcmcut.py + tool/mux.py, decode the cut and compare it frame by frame with the source.

usage: FFMPEG=/path/to/ffmpeg .venv/bin/python tests/selfcheck.py [--keep DIR]
       FFMPEG=/path/to/ffmpeg .venv/bin/python tests/selfcheck.py --source YOUR.mp4 [--step K] [--keep DIR]

Needs: the Python packages in requirements.txt (run it with that Python) and an ffmpeg built with libx264
(FFMPEG, else ffmpeg on PATH). The built-in set prints 314 PASS lines without the optional AV1 helper build and 373 with it (version 13.6). Exit 0 when every check passes.

--source cuts your own H.264 MP4/MOV at every K-th frame (default K=10) instead of the built-in clips. A refusal
(pcmcut exit 3: a stream feature the tool does not model) is reported as REFUSED and is not a failure.

Per cut it checks:
  - pcmcut.py and mux.py exit 0 (or pcmcut exit 4: written, HRD timing cannot conform; reported), each within 120 s;
  - the cut MP4 shows exactly the source's frames N..end: count, and every decoded frame's MD5 (ffmpeg framemd5,
    software decoder) equal to the source frame's;
  - every frame's presentation time equals the source frame's time minus frame N's time, within 1.1 ms (read with
    PyAV, edit lists applied);
  - every source stream is in the cut or named in one of mux.py's WARNING lines: a stream dropped silently fails;
  - the sync samples (stss) are access unit 0 and every IDR access unit of the cut, nothing else;
  - between two copied access units, every decode-time interval is at least the A.3.1 a minimum or the source's own
    interval for the same two pictures, whichever is smaller.
In the built-in set a negative control (a raw copy of frame N alone, --only-cut) must DIFFER from the source, which
shows the frame comparison can fail. Further built-in cases, one per defect fixed in version 6 (each fails on version 5):
streams (subtitle carried with the right times, timecode track named, --refuse-dropped-streams), decode_gap (irregular
source presentation times), implicit_priming (picture at time 0), chromium_warning, n0_copy (N=0 copies the source),
keyframes (a copied IDR is a sync sample; a seek lands on the right frame), damaged (a stream that makes the decoder log
a lot must not hang the cut), mux_doc (mux.py's docstring names its options and not the old last-packet guard).
Version 7 cases (each fails on version 6, whose summary has no reference_decode entry): the reference decode from the last
IDR before the cut is byte-identical to the whole-file decode (--decode-from-start) on a clip with an IDR every 30 frames,
a single-IDR clip, an open-GOP clip and a lossless clip that needs the x264 version string carried, and falls back to the
whole-file decode on a stream that sends one PPS id with two contents before the cut's IDR; languages (each carried
track keeps its language tag; a tag MP4 cannot hold is named in a WARNING and refused under --refuse-dropped-streams).
Version 9 case mp4_input: pcmcut.py on the MP4 itself gives what it gives on the raw stream (bounded path from a later
IDR included), falls back on an MP4 without composition offsets, and cuts frame-exactly a stream with MMCO 5 before
the start IDR that the raw stream path refuses.
"""
import hashlib, json, os, re, shutil, struct, subprocess, sys, tempfile, time
from fractions import Fraction

import av

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, '..', 'tool')
FF = os.environ.get('FFMPEG') or shutil.which('ffmpeg') or sys.exit('no ffmpeg: set FFMPEG or put ffmpeg on PATH')
ENV = dict(os.environ, FFMPEG=FF)  # pcmcut.py runs the same ffmpeg as this check
TIMEOUT = 120

# name, video filter, x264 params, audio?, cut points N (display index of the first kept frame; 90 frames each)
CASES = [
    ('bpyramid_ref4_aac', 'testsrc2=s=512x288:r=30', 'bframes=3:b-pyramid=normal:weightp=1:ref=4:keyint=90',
     True, [1, 47, 89]),
    ('ref1_no_bframes', 'testsrc2=s=320x240:r=25', 'bframes=0:ref=1:keyint=90', False, [45]),
    ('cavlc_ref3_b2', 'testsrc=s=320x240:r=30', 'cabac=0:bframes=2:ref=3:keyint=90', False, [30]),
    ('open_gop_keyint30', 'testsrc2=s=320x240:r=30', 'bframes=3:open-gop=1:keyint=30:min-keyint=30:scenecut=0',
     False, [29, 31, 62]),
    ('odd_size_350x198', 'testsrc2=s=350x198:r=24', 'bframes=2:ref=2:keyint=90', False, [20]),
    ('x264_defaults_720p', 'testsrc2=s=1280x720:r=30', 'keyint=90', True, [45]),
]
NEG = ('bpyramid_ref4_aac', range(44, 51))  # first N whose frame is a reference picture (--only-cut needs one)
MAXMBPS = {9: 1485, 10: 1485, 11: 3000, 12: 6000, 13: 11880, 20: 11880, 21: 19800, 22: 20250, 30: 40500, 31: 108000,
           32: 216000, 40: 245760, 41: 245760, 42: 522240, 50: 589824, 51: 983040, 52: 2073600, 60: 4177920,
           61: 8355840, 62: 16711680}  # Table A-1


def run(cmd, timeout=TIMEOUT, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, env=ENV, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 'timeout', '', f'TIMEOUT after {timeout} s')


def ffq(*args):
    r = run([FF, '-v', 'error', '-y', *args])
    if r.returncode:
        sys.exit(f'ffmpeg failed: {" ".join(args)}\n{r.stderr}')


def frame_md5s(path, pre=()):
    # -fps_mode passthrough: without it the CLI may drop or repeat a frame when it guesses an output time base from
    # the cut's spaced decode times (an artefact of the measurement, not of the cut)
    r = run([FF, '-v', 'error', *pre, '-i', path, '-map', '0:v:0', '-fps_mode', 'passthrough', '-f', 'framemd5', '-'])
    return [ln.split(',')[-1].strip() for ln in r.stdout.splitlines() if ln and not ln.startswith('#')]


def frame_times(path):
    with av.open(path) as c:
        s = c.streams.video[0]
        return [f.time for f in c.decode(s)], any(st.type == 'audio' for st in c.streams)


def make_source(d, name, vf, x264, audio):
    mp4 = os.path.join(d, name + '.mp4')
    a_in = ['-f', 'lavfi', '-i', 'sine=f=440:r=48000'] if audio else []
    a_out = ['-c:a', 'aac', '-b:a', '96k'] if audio else []
    ffq('-f', 'lavfi', '-i', vf + ',format=yuv420p', *a_in, '-frames:v', '90', '-t', '3.0',
        '-c:v', 'libx264', '-preset', 'fast', '-x264-params', x264, *a_out, mp4)
    return mp4


def annexb(d, name, mp4):
    h264 = os.path.join(d, name + '.h264')
    ffq('-i', mp4, '-map', '0:v:0', '-c', 'copy', '-bsf:v', 'h264_mp4toannexb', '-f', 'h264', h264)
    return h264


def cut(d, name, mp4, h264, n, extra=(), mux_extra=(), pin=None):
    """returns (out.mp4 or None, note, refused, mux stderr); pin: pcmcut's input when not the raw stream (v9: the MP4)"""
    base = os.path.join(d, f'{name}_{n}' + ('_only' if extra else ''))
    p = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), pin or h264, str(n), base + '.h264', *extra])
    if p.returncode == 3:
        return None, p.stderr.strip().splitlines()[-1][:160], True, ''
    if p.returncode not in (0, 4):
        return None, f'pcmcut exit {p.returncode}: {p.stderr.strip()[-200:]}', False, ''
    note = ' (pcmcut exit 4: HRD timing cannot conform)' if p.returncode == 4 else ''
    m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, base + '.mp4', *mux_extra])
    if m.returncode:
        return None, f'mux exit {m.returncode}: {m.stderr.strip()[-200:]}', m.returncode == 3, m.stderr
    return base + '.mp4', note, False, m.stderr


def boxes(b, off, end):
    while off + 8 <= end:
        size, typ = struct.unpack('>I4s', b[off:off + 8]); hdr = 8
        if size == 1:
            size, hdr = struct.unpack('>Q', b[off + 8:off + 16])[0], 16
        elif size == 0:
            size = end - off
        yield typ, off + hdr, off + size
        off += size


def video_stss(path):
    """1-based sync sample numbers of the video track, or None when there is no stss box (every sample is sync)"""
    b = open(path, 'rb').read()
    for t, mb, me in boxes(b, 0, len(b)):
        if t != b'moov':
            continue
        for t2, tb, te in boxes(b, mb, me):
            if t2 != b'trak':
                continue
            md = next(((x, y) for t3, x, y in boxes(b, tb, te) if t3 == b'mdia'), None)
            hd = next(((x, y) for t3, x, y in boxes(b, *md) if t3 == b'hdlr'), None)
            if b[hd[0] + 8:hd[0] + 12] != b'vide':
                continue
            mi = next(((x, y) for t3, x, y in boxes(b, *md) if t3 == b'minf'))
            st = next(((x, y) for t3, x, y in boxes(b, *mi) if t3 == b'stbl'))
            ss = next(((x, y) for t3, x, y in boxes(b, *st) if t3 == b'stss'), None)
            if ss is None:
                return None
            n = struct.unpack('>I', b[ss[0] + 4:ss[0] + 8])[0]
            return [struct.unpack('>I', b[ss[0] + 8 + 4 * i:ss[0] + 12 + 4 * i])[0] for i in range(n)]


def stream_check(src, out, mux_err):
    """every source stream is in the cut or named in a WARNING line ('stream K ' or 'audio stream K '): '' or a note"""
    warned = '\n'.join(ln for ln in mux_err.splitlines() if ln.startswith('WARNING:'))
    with av.open(src) as a, av.open(out) as b:
        need = {}
        for s in a.streams:
            if s.index == a.streams.video[0].index or re.search(rf'\bstream {s.index}\b', warned):
                continue
            need[s.type] = need.get(s.type, 0) + 1
        have = {}
        for s in b.streams:
            have[s.type] = have.get(s.type, 0) + 1
        have['video'] = have.get('video', 0) - 1
    silent = {t: k - have.get(t, 0) for t, k in need.items() if k > have.get(t, 0)}
    return f'SILENTLY DROPPED {silent}' if silent else ''


def sync_check(out):
    """the cut's sync samples are access unit 0 and every IDR access unit: '' or a note"""
    h264 = out[:-4] + '.h264'
    data, aus = open(h264, 'rb').read(), json.load(open(h264 + '.aus.json'))['aus']
    idr = []
    for j, (off, _) in enumerate(aus):
        end = aus[j + 1][0] if j + 1 < len(aus) else len(data)
        chunk = data[off:end]
        if j == 0 or any(chunk[m.end()] & 0x1f == 5 for m in re.finditer(b'\x00\x00\x00\x01', chunk)
                         if m.end() < len(chunk)):
            idr.append(j + 1)
    got = video_stss(out)
    got = list(range(1, len(aus) + 1)) if got is None else got
    return '' if got == idr else f'sync samples {got[:6]} want {idr[:6]}'


def gap_check(src, out):
    """A.3.1 a between copied access units: cut interval >= min(minimum, source interval for the same pictures)"""
    h264 = out[:-4] + '.h264'
    meta = json.load(open(h264 + '.aus.json'))
    if meta.get('level') not in MAXMBPS:
        return ''
    with av.open(src) as c:
        sp = sorted((p.pts, p.dts) for p in c.demux(c.streams.video[0]) if p.pts is not None)
    with av.open(out) as c:
        s = c.streams.video[0]; tb = Fraction(s.time_base.numerator, s.time_base.denominator)
        cd = [Fraction(p.dts) * tb for p in c.demux(s) if p.size]
    with av.open(src) as c:
        stb = Fraction(c.streams.video[0].time_base.numerator, c.streams.video[0].time_base.denominator)
    lvl = meta['level']
    mind = max(Fraction(meta['pic_mbs'], MAXMBPS[lvl]), Fraction(1, 300 if lvl >= 60 else 172))
    bad = []
    for n in range(meta['synthesized_aus'] + 1, len(cd)):
        a, b = meta['aus'][n - 1][1], meta['aus'][n][1]
        if a is None or b is None or sp[a][1] is None or sp[b][1] is None:
            continue
        src_dt = (sp[b][1] - sp[a][1]) * stb
        if cd[n] - cd[n - 1] < min(mind, src_dt):
            bad.append(n)
    return f'decode interval below the minimum and below the source\'s at access units {bad[:5]}' if bad else ''


def check(d, name, mp4, h264, ns, want_md5, want_t, audio, allow_refusal, mux_extra=(), pin=None):
    """cut at every n in ns; returns (passed, failed, refused)"""
    ok_n = bad_n = ref_n = 0
    for n in ns:
        out, note, refused, mux_err = cut(d, name, mp4, h264, n, mux_extra=mux_extra, pin=pin)
        if refused and allow_refusal:
            ref_n += 1
            print(f'REFUSED {name:20s} N={n:<4d} {note}')
            continue
        if out:
            got_md5, (got_t, has_audio) = frame_md5s(out), frame_times(out)
            exp_t = [t - want_t[n] for t in want_t[n:]]
            bad_t = sum(1 for a, b in zip(got_t, exp_t) if abs(a - b) > 0.0011) + abs(len(got_t) - len(exp_t))
            same = sum(1 for a, b in zip(got_md5, want_md5[n:]) if a == b)
            extra = [x for x in (stream_check(mp4, out, mux_err), sync_check(out), gap_check(mp4, out)) if x]
            ok = got_md5 == want_md5[n:] and bad_t == 0 and has_audio == audio and not extra
            note = (f'{len(got_md5)} frames shown (want {len(want_md5) - n}), {same} identical, '
                    f'{bad_t} times off, audio {"carried" if has_audio else "none"}' + note +
                    ''.join('; ' + x for x in extra))
            os.remove(out)
        else:
            ok = False
        ok_n += ok
        bad_n += not ok
        print(f'{"PASS" if ok else "FAIL"}    {name:20s} N={n:<4d} {note}')
    return ok_n, bad_n, ref_n


def report(ok, name, n, note):
    print(f'{"PASS" if ok else "FAIL"}    {name:20s} N={n:<4d} {note}')
    return int(ok), int(not ok)


def srt_cues(path):
    r = run([FF, '-v', 'error', '-i', path, '-map', '0:s:0', '-f', 'srt', '-'])
    t = lambda s: int(s[:2]) * 3600000 + int(s[3:5]) * 60000 + int(s[6:8]) * 1000 + int(s[9:12])
    return [(t(a), t(b), txt) for a, b, txt in re.findall(r'(\S+) --> (\S+)\n(.*)\n', r.stdout)]


def case_streams(d):
    """mov_text subtitle (a gap, a cue spanning the cut) is carried with the right times; a timecode track is named;
    --refuse-dropped-streams refuses. Version 5 left both out with no word."""
    srt = os.path.join(d, 'subs.srt')
    open(srt, 'w').write('1\n00:00:00,000 --> 00:00:01,000\none\n\n2\n00:00:01,400 --> 00:00:02,000\ntwo\n\n'
                         '3\n00:00:02,300 --> 00:00:02,900\nthree\n')
    mov = os.path.join(d, 'streams.mov')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
        '-i', srt, '-map', '0:v', '-map', '1:a', '-map', '2:s', '-frames:v', '90', '-t', '3.0', '-c:v', 'libx264',
        '-preset', 'fast', '-x264-params', 'bframes=2:keyint=90', '-c:a', 'aac', '-c:s', 'mov_text',
        '-timecode', '01:00:00:00', mov)
    h264 = annexb(d, 'streams', mov)
    n = 45  # t_N = 1.5 s: cue "two" spans the cut, "one" ends before it
    want_md5, (want_t, _) = frame_md5s(mov), frame_times(mov)
    p, f, _ = check(d, 'streams', mov, h264, [n], want_md5, want_t, True, False)
    out, _, _, err = cut(d, 'streams_cues', mov, h264, n)
    t_n = round(want_t[n] * 1000)
    want = [(max(a - t_n, 0), b - t_n, txt) for a, b, txt in srt_cues(mov) if b > t_n]
    got = srt_cues(out) if out else None
    tmcd = bool(re.search(r'WARNING: stream \d+ \(data, QuickTime timecode', err))
    ok = got == want and tmcd
    p2, f2 = report(ok, 'streams_subtitles', n, f'cues {got} (want {want}); timecode track named in a WARNING: {tmcd}')
    _, note, refused, _ = cut(d, 'streams_refuse', mov, h264, n, mux_extra=['--refuse-dropped-streams'])
    exists = os.path.exists(os.path.join(d, f'streams_refuse_{n}.mp4'))
    p3, f3 = report(refused and not exists, 'streams_refuse', n,
                    f'--refuse-dropped-streams: refused {refused}, file written {exists}')
    return p + p2 + p3, f + f2 + f3


def case_decode_gap(d):
    """Source presentation times one tick off at one picture (as some encoders write them): the cut's decode times
    come from sorted presentation times, and version 5 left one interval between copied pictures one tick below the
    A.3.1 a minimum although the source's interval for the same pictures meets it. 176x144 at level 1.0 and 15 fps:
    the minimum, PicSizeInMbs / MaxMBPS = 99 / 1485 s, is exactly the frame interval."""
    raw = os.path.join(d, 'gap_raw.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=176x144:r=15,format=yuv420p', '-frames:v', '45', '-c:v', 'libx264',
        '-preset', 'fast', '-x264-params', 'bframes=1:b-adapt=0:keyint=45:level=1.0', '-video_track_timescale',
        '15360', raw)
    mp4 = os.path.join(d, 'gap.mp4')
    with av.open(raw) as a, av.open(mp4, 'w') as b:
        sa = a.streams.video[0]
        sb = b.add_stream_from_template(sa)
        sb.time_base = sa.time_base
        moved = False
        for k, pk in enumerate(p for p in a.demux(sa) if p.size):
            if k >= 20 and not moved and pk.pts > pk.dts:
                pk.pts -= 1  # one picture's presentation time one tick early; decode times untouched
                moved = True
            pk.stream = sb
            b.mux(pk)
    h264 = annexb(d, 'gap', mp4)
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    p = f = 0
    for n in (10, 15):
        p_, f_, _ = check(d, 'decode_gap', mp4, h264, [n], want_md5, want_t, False, False)
        p, f = p + p_, f + f_
    return p, f


def implicit_source(d, name, extra):
    aac = os.path.join(d, name + '.aac')
    ffq('-f', 'lavfi', '-i', 'sine=f=440:r=48000', '-t', '3', '-c:a', 'aac', '-b:a', '96k', aac)
    mp4 = os.path.join(d, name + '.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-i', aac, '-frames:v', '90', '-c:v',
        'libx264', '-preset', 'fast', '-x264-params', 'bframes=2:keyint=90', '-c:a', 'copy', '-use_editlist', '0',
        *extra, mp4)
    return mp4, annexb(d, name, mp4)


def case_implicit_priming(d):
    """AAC with no edit list and uniform packets, --match-implicit-priming: the cut must show frame N at time 0 (version
    5 showed nothing before D: black in AVFoundation), frames N..end exact, every later picture exactly D later."""
    mp4, h264 = implicit_source(d, 'implicit', ['-avoid_negative_ts', 'disabled'])
    n = 40
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    out, note, _, err = cut(d, 'implicit', mp4, h264, n, mux_extra=['--match-implicit-priming'])
    if not out:
        return report(False, 'implicit_priming', n, note)
    m = re.search(r'held ([\d.]+) ms longer', err)
    D = float(m[1]) / 1000 if m else None
    got_md5, (got_t, _) = frame_md5s(out), frame_times(out)
    later_ok = D is not None and all(abs(g - (w - want_t[n] + D)) < 0.0011 for g, w in zip(got_t[1:], want_t[n + 1:]))
    ok = got_md5 == want_md5[n:] and got_t and got_t[0] == 0 and later_ok
    return report(ok, 'implicit_priming', n, f'first picture at {got_t[0] if got_t else None} s, frames N..end '
                                             f'identical {got_md5 == want_md5[n:]}, later pictures D={D} s later {later_ok}')


def case_chromium_warning(d):
    """A source whose first AAC packet is stamped longer than it plays (ffmpeg -use_editlist 0): the warning must say
    that Chromium places such audio by its stamps (version 5's warning did not)."""
    mp4, h264 = implicit_source(d, 'stretched', [])
    out, note, _, err = cut(d, 'stretched', mp4, h264, 40)
    ok = bool(out) and 'Chromium' in err and 'not contiguous' in err
    return report(ok, 'chromium_warning', 40, 'warning names Chromium' if ok else f'no such warning ({note})')


def case_n0_copy(d, srcs):
    """N=0 on a stream that starts with an IDR shown first: the cut's slice NAL units are the source's, unchanged and
    in the same order, and nothing is added (version 5 synthesized raw pictures here)"""
    name = 'bpyramid_ref4_aac'
    mp4 = os.path.join(d, name + '.mp4')
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    p, f, _ = check(d, name, mp4, srcs[name], [0], want_md5, want_t, True, False)
    nals = lambda b: [x.rstrip(b'\x00') for x in re.split(b'\x00\x00\x01', b)[1:] if x[0] & 0x1f in (1, 5)]
    out_h264 = os.path.join(d, f'{name}_0.h264')
    same = os.path.exists(out_h264) and nals(open(out_h264, 'rb').read()) == nals(open(srcs[name], 'rb').read())
    p2, f2 = report(same, 'n0_copy', 0, 'cut slices identical to the source\'s' if same else 'cut is not the source')
    return p + p2, f + f2


def case_keyframes(d):
    """Closed GOPs (an IDR every 30 frames): the copied IDRs are sync samples, and a seek to a frame after the second
    copied IDR decodes the right frame (ffmpeg -ss, accurate seek)."""
    name = 'idr_keyint30'
    mp4 = make_source(d, name, 'testsrc2=s=320x240:r=30', 'bframes=2:keyint=30:min-keyint=30:scenecut=0', False)
    h264 = annexb(d, name, mp4)
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    p, f, _ = check(d, name, mp4, h264, [10], want_md5, want_t, False, False)
    out, note, _, _ = cut(d, name + '_seek', mp4, h264, 10)
    stss = video_stss(out) if out else None
    k = 75  # source frame 75: after the IDRs at 30 and 60
    got = frame_md5s(out, pre=['-ss', f'{want_t[k] - want_t[10]:.6f}'])[:1] if out else []
    ok = bool(stss) and len(stss) >= 3 and got == [want_md5[k]]
    p2, f2 = report(ok, 'keyframes_seek', 10, f'sync samples {stss}; seek to source frame {k}: '
                                              f'{"right frame" if got == [want_md5[k]] else "WRONG frame"}')
    return p + p2, f + f2


def case_damaged(d):
    """A stream whose slice data is damaged in most pictures before the cut: ffmpeg logs a few thousand error lines in
    the reference decode. Version 5 read the decoder's stderr through a pipe nobody drained, so the cut hung. The cut
    must end (any exit code) within the timeout, with a WARNING or a refusal."""
    mp4 = os.path.join(d, 'damaged_src.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-frames:v', '600', '-c:v', 'libx264',
        '-preset', 'ultrafast', '-x264-params', 'bframes=0:ref=1:keyint=600:slices=15:cabac=0', mp4)
    h264 = annexb(d, 'damaged_src', mp4)
    data = bytearray(open(h264, 'rb').read())
    starts = [m.end() for m in re.finditer(b'\x00\x00\x01', bytes(data))]
    pic = -1
    for k, s in enumerate(starts):
        e = (starts[k + 1] - 3) if k + 1 < len(starts) else len(data)
        if data[s] & 0x1f in (1, 5):
            pic += data[s + 1] >> 7  # first_mb_in_slice == 0: a new picture
            if 1 <= pic <= 560 and e - s > 12:
                data[s + 8:e - 2] = b'\xff' * (e - 2 - s - 8)  # slice data replaced, header bytes kept
    bad = os.path.join(d, 'damaged.h264')
    open(bad, 'wb').write(data)
    t0 = time.time()
    r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), bad, '590', os.path.join(d, 'damaged_cut.h264')], timeout=60)
    ended = r.returncode != 'timeout'
    said = 'WARNING' in r.stderr or 'REFUSED' in r.stderr
    return report(ended and said, 'damaged_stream', 590, f'pcmcut ended: {ended} (exit {r.returncode}, '
                                                         f'{time.time() - t0:.1f} s); WARNING or REFUSED: {said}')


def case_mux_doc(d):
    """mux.py's docstring names every option mux.py reads and no longer describes the version 4 guard"""
    src = open(os.path.join(TOOL, 'mux.py')).read()
    doc = src.split('"""')[1]
    opts = sorted(set(re.findall(r"'(--[a-z-]+)", src)))
    missing = [o for o in opts if o not in doc]
    stale = [s for s in ('zero-duration copy', 'used only for the no-edit-list') if s in doc]
    return report(not missing and not stale, 'mux_doc', 0, f'options not described {missing}; stale text {stale}')


def decode_identity(d, label, mp4, h264, n, want, frames=True):
    """Version 7: the cut with the default reference decode and with --decode-from-start (the version 6 decode) must be
    byte-identical (.h264, .aus.json, MP4), the default cut must show the source's frames, and the summary must say which
    decode ran: want 'idr' (started at an IDR after the first picture), 'first' (started at the first picture, input
    shortened) or a phrase of the fallback reason (whole-file decode). Fails on version 6, which has no reference_decode
    entry in its summary. frames=False skips the frame comparison with the source (see case_decode_start)."""
    p = f = 0
    if frames:
        want_md5, (want_t, audio) = frame_md5s(mp4), frame_times(mp4)
        p, f, _ = check(d, label, mp4, h264, [n], want_md5, want_t, audio, False)
    outs = {}
    for tag, extra in (('dflt', []), ('v6dec', ['--decode-from-start'])):
        base = os.path.join(d, f'{label}_{n}_{tag}')
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), h264, str(n), base + '.h264', *extra])
        m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, base + '.mp4']) if r.returncode in (0, 4) \
            else None
        try:
            summ = json.loads(r.stdout.strip().splitlines()[-1]).get('reference_decode')
        except Exception:
            summ = None
        files = [open(base + x, 'rb').read() if os.path.exists(base + x) else None for x in ('.h264', '.h264.aus.json', '.mp4')]
        outs[tag] = (r.returncode, m.returncode if m else None, files, summ)
    a, b = outs['dflt'], outs['v6dec']
    same = a[0] == b[0] and a[1] == b[1] and a[2] == b[2] and a[2][0] is not None
    rd = a[3] or {}
    if want == 'idr':
        path_ok = not rd.get('whole_file', True) and (rd.get('start_decode') or 0) > 0
    elif want == 'first':
        path_ok = rd.get('whole_file') is False and rd.get('start_decode') == 0
    else:
        path_ok = bool(rd.get('whole_file')) and want in (rd.get('fallback') or '')
    v6_ok = (b[3] or {}).get('fallback') == '--decode-from-start'
    p2, f2 = report(same and path_ok and v6_ok, label + '_ident', n,
                    f'default and --decode-from-start byte-identical (h264, aus, mp4): {same}; default decode {rd}')
    return p + p2, f + f2


def case_parse(d, srcs):
    """Version 8 cheap parse: canonical() agrees with the definition (escape(unescape(x)) == x) on random and crafted NAL
    units; a normal clip takes the light path and gives the same raw stream, access-unit list and summary (timing and
    parse keys aside) as --full-parse; --full-parse says so; a stream with a NAL unit type the cheap parser does not cover
    (type 14, inserted before the second IDR) falls back to the v7 parse, names the reason, and still gives the same output."""
    import random
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'tool'))
    import pcmcut
    p = f = 0
    rnd = random.Random(8)
    cases = [bytes(rnd.choice((0, 0, 0, 1, 2, 3, 3, 4, 255)) for _ in range(rnd.randint(1, 12))) for _ in range(20000)]
    cases += [b'\x41\x00\x00\x03', b'\x41\x00\x00\x03\x05', b'\x41\x00\x00\x03\x00\x00\x03', b'\x41\x00\x00\x00\x02']
    wrong = [c for c in cases if c[-1:] != b'\x00' and pcmcut.canonical(c) != (pcmcut.escape(pcmcut.unescape(c)) == c)]
    ok = not wrong
    print(f'{"PASS" if ok else "FAIL"}    parse canonical      {len(cases)} NAL units: canonical() == the slow definition' + ('' if ok else f' (first mismatch {wrong[0]!r})'))
    p, f = p + ok, f + (not ok)
    # v8.1: light_slice reads 64 bytes first and re-reads 512 when they run out; it must equal one 512-byte read, also on
    # headers longer than 64 bytes (a weighted prediction table with 16 references) and on random bytes with escapes
    pps_plain = {0: {'f': {}}}
    pps_wp = {0: {'f': {'weighted_pred_flag': (0, 1, 1), 'num_ref_idx_l0_default_active_minus1': (0, 0, 15)}}}
    nals_ = [bytes([rnd.choice((1, 5)) | (rnd.randint(0, 3) << 5)]) +
             bytes(rnd.choice((0, 0, 0, 1, 3, rnd.randint(0, 255))) for _ in range(rnd.randint(1, 140))) for _ in range(4000)]
    nals_.append(b'\x41\x9a' + b'\xff' * 100)  # P slice, weighted table: every flag 1 and every se() 0, about 70 bytes
    diff_ = retried = 0
    for nal in nals_:
        for pm in (pps_plain, pps_wp):
            outs = []
            for read in (lambda: pcmcut.light_slice(nal, pm, 8, 8),
                         lambda: pcmcut._light_slice(pcmcut._R(pcmcut.unescape(nal[:512])), nal, pm, 8, 8)):
                try:
                    outs.append(read())
                except Exception as ex:
                    outs.append((type(ex).__name__, str(ex)))
            diff_ += outs[0] != outs[1]
            if len(nal) > 64:
                try:
                    pcmcut._light_slice(pcmcut._R(pcmcut.unescape(nal[:64]), pcmcut._Short), nal, pm, 8, 8)
                except pcmcut._Short:
                    retried += 1
                except Exception:
                    pass
    ok = diff_ == 0 and retried > 0
    print(f'{"PASS" if ok else "FAIL"}    parse two-step read  {2 * len(nals_)} slice headers: 64-then-512 read == one 512-byte read'
          f' ({diff_} differ, {retried} needed the second read)')
    p, f = p + ok, f + (not ok)
    name = 'idr30_parse'
    mp4 = make_source(d, name, 'testsrc2=s=320x240:r=30', 'bframes=2:keyint=30:min-keyint=30:scenecut=0', False)
    h = annexb(d, name, mp4)
    data = open(h, 'rb').read()
    nals = pcmcut.split_nals(data)
    idr = [i for i, n in enumerate(nals) if n[0] & 0x1f == 5]
    odd = os.path.join(d, 'odd_nal.h264')
    open(odd, 'wb').write(b''.join(b'\x00\x00\x00\x01' + (b'\x0e\x80' if i == idr[1] else b'') * 0 + n if i != idr[1] else
                                   b'\x00\x00\x00\x01\x0e\x80\x00\x00\x00\x01' + n for i, n in enumerate(nals)))
    for label, src, want_path in (('light path', h, 'light'), ('uncovered NAL type', odd, 'full')):
        res = []
        for extra in ([], ['--full-parse']):
            out = os.path.join(d, f'parse_{label[:3]}_{len(extra)}.h264')
            r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'tool', 'pcmcut.py'),
                                src, '50', out] + extra, capture_output=True, text=True, env=dict(os.environ))
            try:
                j = json.loads(r.stdout)
            except ValueError:
                j = {}
            info = j.pop('parse', None)
            for k_ in [k_ for k_ in j if k_.startswith('seconds')]:
                j.pop(k_)
            res.append((r.returncode, j, open(out, 'rb').read() if os.path.exists(out) else None,
                        open(out + '.aus.json').read() if os.path.exists(out + '.aus.json') else None, info))
        same = res[0][:4] == res[1][:4] and res[0][0] == 0
        paths = (res[0][4] or {}).get('path'), (res[1][4] or {}).get('path'), (res[0][4] or {}).get('fallback')
        ok = bool(same and paths[0] == want_path and paths[1] == 'full' and (want_path == 'light' or paths[2]))
        print(f'{"PASS" if ok else "FAIL"}    parse {label:<14s} N=50   path {paths[0]} (want {want_path}), identical to --full-parse: {same}'
              + (f', reason: {paths[2]}' if paths[2] else ''))
        p, f = p + ok, f + (not ok)
    return p, f


def case_decode_start(d, srcs):
    """Version 7 reference decode from the last IDR before the cut: byte-identical to the version 6 decode on a clip with
    an IDR every 30 frames (starts at an IDR), a single-IDR clip and an open-GOP clip (start at the first picture), a
    lossless High 4:4:4 Predictive clip whose x264 version string is set to 150 (ffmpeg's decoding of lossless 8x8 intra
    blocks depends on it, and x264 writes it only in the first access unit: the decode from a later IDR must carry it), and
    a concatenation of a CABAC and a CAVLC clip that sends PPS id 0 with two contents before the cut's IDR (must fall back
    to the whole-file decode). The lossless clip is not compared with its source frame by frame: the cut does not carry
    the x264 version string, so ffmpeg decodes the copied pictures of a stream that claims an x264 build before 151 by the
    standard, not by its emulation of the old encoder, as in version 6 (author-run; a limit of the cut, not of the decode
    start)."""
    p = f = 0
    name = 'idr30_dec'
    mp4 = make_source(d, name, 'testsrc2=s=320x240:r=30', 'bframes=2:keyint=30:min-keyint=30:scenecut=0', False)
    for args in ((name, mp4, annexb(d, name, mp4), 40, 'idr'),
                 ('single_idr_dec', os.path.join(d, 'bpyramid_ref4_aac.mp4'), srcs['bpyramid_ref4_aac'], 47, 'first'),
                 ('open_gop_dec', os.path.join(d, 'open_gop_keyint30.mp4'), srcs['open_gop_keyint30'], 62, 'first')):
        p_, f_ = decode_identity(d, *args)
        p, f = p + p_, f + f_
    # lossless, x264 version string 150 (the source's own build number replaced, same length)
    raw = make_source(d, 'lossless_src', 'testsrc2=s=160x96:r=30', 'qp=0:bframes=0:keyint=20:min-keyint=20:scenecut=0', False)
    h = annexb(d, 'lossless_src', raw)
    data = open(h, 'rb').read()
    m = re.search(rb'x264 - core \d{3}', data)
    old = os.path.join(d, 'lossless150.h264')
    open(old, 'wb').write(data[:m.start()] + b'x264 - core 150' + data[m.end():])
    mp4 = os.path.join(d, 'lossless150.mp4')
    ffq('-framerate', '30', '-i', old, '-c', 'copy', mp4)
    p_, f_ = decode_identity(d, 'lossless_x264_150', mp4, old, 45, 'idr', frames=False)
    p, f = p + p_, f + f_
    # CABAC clip then CAVLC clip (90 frames each), same SPS, PPS id 0 with two contents; cut in the second GOP of the
    # CAVLC part (its IDR at 120 has both PPS contents before it)
    parts = []
    for k, cab in enumerate(('1', '0')):
        m_ = make_source(d, f'cat{k}', 'testsrc2=s=320x240:r=30', f'cabac={cab}:bframes=0:ref=2:keyint=30:min-keyint=30:'
                         f'scenecut=0', False)
        parts.append(open(annexb(d, f'cat{k}', m_), 'rb').read())
    cat = os.path.join(d, 'cat.h264')
    open(cat, 'wb').write(b''.join(parts))
    mp4 = os.path.join(d, 'cat.mp4')
    ffq('-framerate', '30', '-i', cat, '-c', 'copy', mp4)
    p_, f_ = decode_identity(d, 'pps_two_contents', mp4, cat, 125, 'is sent with two different contents')
    return p + p_, f + f_


def pcm_run(d, tag, inp, n, extra=()):
    """one pcmcut run: (exit code, .h264 bytes, .aus.json bytes, stderr, summary dict)"""
    base = os.path.join(d, tag)
    r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), inp, str(n), base + '.h264', *extra])
    rd = lambda x: open(base + x, 'rb').read() if os.path.exists(base + x) else None
    try:
        summ = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        summ = {}
    out = (r.returncode, rd('.h264'), rd('.h264.aus.json'), r.stderr, summ)
    for x in ('.h264', '.h264.aus.json'):
        if os.path.exists(base + x): os.remove(base + x)
    return out


def same_as_raw(d, label, mp4, h264, n, extra=()):
    """the MP4 input gives what the raw stream gives: exit code, .h264, .aus.json, stderr, summary (timing and parse aside)"""
    a, b = pcm_run(d, label + '_raw', h264, n, extra), pcm_run(d, label + '_mp4', mp4, n, extra)
    strip = lambda j: {k: x for k, x in j.items() if not k.startswith('seconds') and k != 'parse'}
    return a[:4] == b[:4] and strip(a[4]) == strip(b[4]) and a[1] is not None, (b[4].get('parse') or {}).get('window') or {}


def mmco5_stream(d, name):
    """two pictures written here (a DC IDR and a P_Skip picture with MMCO 5, PPS id 1, CAVLC) in front of an x264 clip
    (no B frames, an IDR every 30 frames, the clip's own SPS): memory reset syntax before every IDR of the clip. Raw
    stream and its MP4 (wrapped by ffmpeg: no B frames, so decode order is composition order)."""
    sys.path.insert(0, TOOL)
    import pcmcut
    mp4 = make_source(d, name + '_b', 'testsrc2=s=320x240:r=30', 'bframes=0:keyint=30:min-keyint=30:scenecut=0', False)
    h = annexb(d, name + '_b', mp4)
    data = open(h, 'rb').read()
    nals = pcmcut.split_nals(data)
    u = next(x for x in pcmcut.trace(h) if x['kind'] == 'Sequence Parameter Set')
    v = pcmcut.v
    sps = dict(log2_max_frame_num=v(u, 'log2_max_frame_num_minus4') + 4, poc_type=v(u, 'pic_order_cnt_type'),
               log2_max_poc_lsb=v(u, 'log2_max_pic_order_cnt_lsb_minus4', 0) + 4,
               wmb=v(u, 'pic_width_in_mbs_minus1') + 1, hmb=v(u, 'pic_height_in_map_units_minus1') + 1)
    pps = dict(id=1, bottom_field_poc=0, redundant_pic_cnt=0, weighted_pred=0, cabac=0, deblock_ctrl=1, init_qp_m26=0)
    b = pcmcut.BitStream()
    b.append('uint:1=0, uint:2=2, uint:5=1')
    b.append(f'ue=0, ue=5, ue=1, uint:{sps["log2_max_frame_num"]}=1')
    if sps['poc_type'] == 0:
        b.append(f'uint:{sps["log2_max_poc_lsb"]}=2')
    b.append('0b1, ue=0, 0b0')       # num_ref_idx_active_override: 1 reference, no list modification
    b.append('0b1, ue=5, ue=0')      # adaptive marking: memory_management_control_operation 5, end
    b.append(f'se=0, ue=1, ue={sps["wmb"] * sps["hmb"]}, 0b1')  # qp delta, no deblocking, every MB skipped, stop bit
    b.append(pcmcut.zeros(-len(b) % 8))
    sps_nal = next(x for x in nals if x[0] & 0x1f == 7)
    head = [sps_nal, pcmcut.write_pps(1, v(u, 'seq_parameter_set_id')), pcmcut.write_dc_idr(sps, pps, 0),
            pcmcut.escape(b.bytes)]
    raw = os.path.join(d, name + '.h264')
    open(raw, 'wb').write(b''.join(b'\x00\x00\x00\x01' + x for x in head) + data)
    out = os.path.join(d, name + '.mp4')
    ffq('-framerate', '30', '-i', raw, '-c', 'copy', out)
    return out, annexb(d, name + '_x', out)


def case_mp4_input(d, srcs):
    """Version 9: pcmcut takes the MP4 and reads it from the IDR before the cut on (the bounded path). (a) On the built-in
    clips and on a clip with an IDR every 30 frames, the MP4 input gives exactly what the raw stream gives (exit code,
    .h264, .aus.json, stderr, summary apart from timing and parse), and from a later IDR the summary says the window
    started there. (b) Fallback: an MP4 wrapped from a raw stream with B frames has no composition offsets, so its
    composition order is not its POC order: the summary names that reason and the output is still the raw stream's.
    (c) A stream with MMCO 5 before every IDR of the cut's GOP: the raw stream is refused (memory reset syntax before
    the first copied picture); the MP4 input cuts it from the IDR before the cut, and every frame from N equals the
    source decode."""
    p = f = 0
    for name, _, _, _, ns in CASES:
        mp4 = os.path.join(d, name + '.mp4')
        res = [same_as_raw(d, f'mp4in_{name}_{n}', mp4, srcs[name], n) for n in ns]
        p_, f_ = report(all(ok for ok, _ in res) and all(w.get('path') == 'bounded' for _, w in res), 'mp4in_' + name,
                        ns[-1], f'MP4 input == raw stream at N={ns}: {[ok for ok, _ in res]}; windows {[w for _, w in res]}')
        p, f = p + p_, f + f_
    name = 'idr30_mp4'
    mp4 = make_source(d, name, 'testsrc2=s=320x240:r=30', 'bframes=2:keyint=30:min-keyint=30:scenecut=0', False)
    h = annexb(d, name, mp4)
    for n, extra in ((0, ()), (40, ()), (77, ('--no-space',)), (89, ())):
        ok, w = same_as_raw(d, f'{name}_{n}', mp4, h, n, extra)
        p_, f_ = report(ok and w.get('path') == 'bounded' and (n < 30 or w.get('start_sample', 0) >= 30), name, n,
                        f'MP4 input == raw stream {" ".join(extra)}: {ok}; window {w}')
        p, f = p + p_, f + f_
    # (b) fallback
    wrapped = os.path.join(d, 'idr30_wrapped.mp4')
    ffq('-framerate', '30', '-i', h, '-c', 'copy', wrapped)
    ok, w = same_as_raw(d, 'mp4in_fallback', wrapped, h, 40)
    # v9.1: this wrap's edit list (media_time > earliest composition time) now falls back first; either reason is a fallback
    p_, f_ = report(ok and w.get('path') == 'whole' and any(x in (w.get('fallback') or '') for x in ('composition order', 'edit list')), 'mp4in_fallback',
                    40, f'MP4 without composition offsets == raw stream: {ok}; window {w}')
    p, f = p + p_, f + f_
    # (d) v9.1, built like r_intra_refresh: the MP4's first samples are non-sync P pictures (the raw stream cut at a P
    # picture, muxed with -copy_initial_nonkeyframes). The README extraction drops them (stream copy starts at the first
    # key frame), so the window's offset is not the sample count: the path falls back and equals the raw extraction.
    lead = os.path.join(d, 'lead_src.h264')
    src = make_source(d, 'lead_b', 'testsrc2=s=320x240:r=30', 'bframes=0:keyint=30:min-keyint=30:scenecut=0', False)
    sys.path.insert(0, TOOL)
    import pcmcut
    nl = pcmcut.split_nals(open(annexb(d, 'lead_b', src), 'rb').read())
    sl = [k for k, x in enumerate(nl) if x[0] & 0x1f in (1, 5)]
    ps = [x for x in nl[:sl[0]] if x[0] & 0x1f in (7, 8)]
    open(lead, 'wb').write(b''.join(b'\x00\x00\x00\x01' + x for x in ps + nl[sl[25]:]))  # 5 P pictures, then IDR 30
    lead_mp4 = os.path.join(d, 'lead.mp4')
    ffq('-framerate', '30', '-i', lead, '-c', 'copy', '-copyinkf',
        lead_mp4)
    lead_h = annexb(d, 'lead', lead_mp4)
    for n in (0, 10, 40):
        ok, w = same_as_raw(d, f'lead_{n}', lead_mp4, lead_h, n)
        p_, f_ = report(ok and w.get('path') == 'whole' and 'not a sync sample' in (w.get('fallback') or ''), 'mp4in_leadP',
                        n, f'MP4 with leading non-sync samples == its extraction: {ok}; window {w}')
        p, f = p + p_, f + f_
    # (e) v9.1: N out of range on MP4 input gives the whole-file path's refusal text
    idr30_mp4, idr30_h = os.path.join(d, 'idr30_mp4.mp4'), os.path.join(d, 'idr30_mp4.h264')
    for n in (90, 10 ** 6):
        a, b = pcm_run(d, f'range_{n}_raw', idr30_h, n), pcm_run(d, f'range_{n}_mp4', idr30_mp4, n)
        w = (b[4].get('parse') or {}).get('window') or {}
        p_, f_ = report(a[0] == b[0] == 3 and a[3] == b[3] and 'outside' in a[3], 'mp4in_n_range', n,
                        f'N out of range: exit {a[0]}/{b[0]}, same refusal text: {a[3] == b[3]} ({a[3].strip()[-60:]})')
        p, f = p + p_, f + f_
    # (c) memory reset before the start IDR
    mp4, h = mmco5_stream(d, 'mmco5')
    n = 2 + 40  # display index 42: in the clip's second GOP (IDR at 32)
    r_raw = pcm_run(d, 'mmco5_raw', h, n)
    refused = r_raw[0] == 3 and 'memory reset syntax' in r_raw[3]
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    p_, f_, _ = check(d, 'mmco5_mp4', mp4, h, [n], want_md5, want_t, False, False, pin=mp4)
    r_mp4 = pcm_run(d, 'mmco5_mp4s', mp4, n)
    w = (r_mp4[4].get('parse') or {}).get('window') or {}
    p2, f2 = report(refused and w.get('path') == 'bounded' and w.get('start_sample') == 32, 'mmco5_window', n,
                    f'raw stream refused for memory reset before the cut: {refused} ({r_raw[3].strip()[-80:]}); MP4 window {w}')
    return p + p_ + p2, f + f_ + f2


def case_dropped_refusals(d):
    """v9.2: one fixture per refusal the MP4 path may drop when its cause lies before the start IDR (design doc,
    "fact -> fixture"). Each puts the offending NAL unit in sample 1 of an x264 clip (no B frames, an IDR every 30
    frames, its own SPS / PPS at every IDR): the raw stream is refused with that refusal's text; the MP4 input cuts
    N = 42 from the IDR at 30 (bounded path), every frame from N equal to the source decode. A last case: a Baseline
    profile stream falls back (arbitrary slice order, redundant pictures and SP/SI before the window are closed by
    that fallback, not by a fixture each)."""
    sys.path.insert(0, TOOL)
    import pcmcut
    p = f = 0
    base = make_source(d, 'drop_b', 'testsrc2=s=320x240:r=30', 'bframes=0:keyint=30:min-keyint=30:scenecut=0', False)
    nl = pcmcut.split_nals(open(annexb(d, 'drop_b', base), 'rb').read())
    sl = [k for k, x in enumerate(nl) if x[0] & 0x1f in (1, 5)]
    other = make_source(d, 'drop_o', 'testsrc2=s=160x96:r=30', 'bframes=0:sps-id=3', False)
    sps3 = next(x for x in pcmcut.split_nals(open(annexb(d, 'drop_o', other), 'rb').read()) if x[0] & 0x1f == 7)
    b = pcmcut.BitStream()
    b.append('uint:8=104')  # PPS id 3 (never referenced) with two slice groups, interleaved map
    b.append('ue=3, ue=0, 0b0, 0b0, ue=1, ue=0, ue=0, ue=0, ue=0, ue=0, 0b0, uint:2=0, se=0, se=0, se=0, 0b1, 0b0, 0b0, 0b1')
    b.append(pcmcut.zeros(-len(b) % 8))
    fmo = pcmcut.escape(b.bytes)
    ep = b'\x06\x05\x14' + b'\x11' * 16 + b'\x00\x00\x03\x07\x78\x80'  # SEI with 00 00 03 07: not canonical
    ins = lambda extra: nl[:sl[1]] + [extra] + nl[sl[1]:]  # before picture 1's slice: in sample 1
    # v9.3: frame_num gap: picture 5 (a reference P picture of the first GOP, no B frames) removed, so picture 6's
    # frame_num jumps by 2 in an SPS without gaps_in_frame_num_allowed_flag; the second IDR is then sample 29
    gap = nl[:sl[5]] + nl[sl[6]:]
    for name, units, text, start in (
            ('ep', ins(ep), 'emulation-prevention round trip failed', 30),
            ('sps', ins(sps3), 'SPS changes size, POC/frame_num layout or format mid-stream', 30),
            ('fmo', ins(fmo), 'slice groups (FMO)', 30),
            ('gap', gap, 'frame_num gap in a stream whose SPS does not allow gaps', 29)):
        raw = os.path.join(d, f'drop_{name}.h264')
        open(raw, 'wb').write(b''.join(b'\x00\x00\x00\x01' + x for x in units))
        mp4 = os.path.join(d, f'drop_{name}.mp4')
        ffq('-framerate', '30', '-i', raw, '-c', 'copy', mp4)
        h = annexb(d, f'drop_{name}_x', mp4)
        n = 42
        r_raw = pcm_run(d, f'drop_{name}_raw', h, n)
        refused = r_raw[0] == 3 and text in r_raw[3]
        want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
        p_, f_, _ = check(d, f'drop_{name}_mp4', mp4, h, [n], want_md5, want_t, False, False, pin=mp4)
        r_mp4 = pcm_run(d, f'drop_{name}_mp4s', mp4, n)
        w = (r_mp4[4].get('parse') or {}).get('window') or {}
        p2, f2 = report(refused and w.get('path') == 'bounded' and w.get('start_sample') == start, f'drop_{name}', n,
                        f'raw stream refused ({text}): {refused} ({r_raw[3].strip()[-70:]}); MP4 window {w}')
        p, f = p + p_ + p2, f + f_ + f2
    # v9.3: sample 0's IDR rewritten with nal_ref_idc 0: its picture is no reference picture, so the whole-file path's
    # 'B picture ... with an empty list 1' is no longer provably unreachable before the window: the window falls back
    # (the closing rule for that refusal, design doc 'Version 9.3'); the output is the raw stream's
    nr = [bytes([x[0] & 0x9f]) + x[1:] if k == sl[0] else x for k, x in enumerate(nl)]
    nr_h = os.path.join(d, 'drop_nr.h264')
    open(nr_h, 'wb').write(b''.join(b'\x00\x00\x00\x01' + x for x in nr))
    nr_mp4 = os.path.join(d, 'drop_nr.mp4')
    ffq('-framerate', '30', '-i', nr_h, '-c', 'copy', nr_mp4)
    ok, w = same_as_raw(d, 'drop_nr', nr_mp4, annexb(d, 'drop_nr_x', nr_mp4), 42)
    p_, f_ = report(ok and w.get('path') == 'whole' and 'empty list 1' in (w.get('fallback') or ''), 'drop_nonref0', 42,
                    f'sample 0 not a reference picture: MP4 == its extraction: {ok}; window {w}')
    p, f = p + p_, f + f_
    # Baseline profile (constraint_set1 off, as a Baseline encoder that may use ASO / redundant pictures writes it):
    # the window falls back, the output is the raw stream's
    blsrc = make_source(d, 'drop_blsrc', 'testsrc2=s=320x240:r=30', 'cabac=0:8x8dct=0:weightp=0:bframes=0:keyint=30:'
                        'min-keyint=30:scenecut=0', False)
    bnl = pcmcut.split_nals(open(annexb(d, 'drop_blsrc', blsrc), 'rb').read())
    assert all(x[1] == 66 for x in bnl if x[0] & 0x1f == 7), 'x264 did not pick Baseline'
    clear = lambda x: x[:2] + bytes([x[2] & 0xbf]) + x[3:] if x[0] & 0x1f == 7 else x  # constraint_set1 off
    bl = os.path.join(d, 'drop_bl.h264')
    open(bl, 'wb').write(b''.join(b'\x00\x00\x00\x01' + clear(x) for x in bnl))
    bl_mp4 = os.path.join(d, 'drop_bl.mp4')
    ffq('-framerate', '30', '-i', bl, '-c', 'copy', bl_mp4)
    ok, w = same_as_raw(d, 'drop_bl', bl_mp4, annexb(d, 'drop_bl_x', bl_mp4), 42)
    p_, f_ = report(ok and w.get('path') == 'whole' and 'profile_idc 66' in (w.get('fallback') or ''), 'drop_baseline', 42,
                    f'Baseline profile MP4 == its extraction: {ok}; window {w}')
    return p + p_, f + f_


# the T1 snapshot's (v7's) answer to the truncated-SEI stream below, author-run with snapshot T1-check-2ed338562a; set
# T1_PCMCUT to that snapshot's tool/pcmcut.py to compare with a live run of it instead
SEI_TRUNC_T1 = 'REFUSED: frame_num gap in a stream whose SPS does not allow gaps (decoder error concealment, not modelled)'


def case_sei_truncated(d):
    """v9.3 (review 261125-065005-idrcut): an SEI NAL unit whose payload is the single byte 05 (truncated), put after
    the fifth slice of a 160x96 clip (B frames, an IDR every 25), made the cheap parse's SEI reader raise IndexError
    (v8 to v9.2). The raw .h264 input must give v7's refusal, text for text."""
    sys.path.insert(0, TOOL)
    import pcmcut
    src = make_source(d, 'seit', 'testsrc2=s=160x96:r=30', 'bframes=2:keyint=25:min-keyint=25:scenecut=0', False)
    nl = pcmcut.split_nals(open(annexb(d, 'seit', src), 'rb').read())
    sl = [k for k, x in enumerate(nl) if x[0] & 0x1f in (1, 5)]
    raw = os.path.join(d, 'sei_trunc.h264')
    open(raw, 'wb').write(b''.join(b'\x00\x00\x00\x01' + x for x in nl[:sl[4] + 1] + [b'\x06\x05'] + nl[sl[4] + 1:]))
    want = SEI_TRUNC_T1
    if os.environ.get('T1_PCMCUT'):
        r1 = run([sys.executable, os.environ['T1_PCMCUT'], raw, '60', os.path.join(d, 'seit_t1.h264')])
        want = (r1.stderr.strip().splitlines() or [''])[-1]
    r = pcm_run(d, 'seit_now', raw, 60)
    got = (r[3].strip().splitlines() or [''])[-1]
    return report(r[0] == 3 and got == want, 'sei_truncated_raw', 60, f'exit {r[0]}, {got[:90]!r} (want {want[:60]!r}...)')


def case_languages(d):
    """Version 7: every carried track keeps its source language (version 6 wrote every track as und): a source with the
    video tagged swe, AAC eng, AC-3 fra and two mov_text tracks eng and fra, cut at frame 40, must show the same
    languages per track in the cut (read with PyAV), with its frames right. A Matroska source whose audio is tagged
    en-US (not a three-letter code, so MP4 cannot hold it) must name that tag in a WARNING and be refused under
    --refuse-dropped-streams."""
    srt = []
    for k, txt in enumerate(('hello', 'bonjour')):
        srt.append(os.path.join(d, f'lang{k}.srt'))
        open(srt[-1], 'w').write(f'1\n00:00:00,500 --> 00:00:02,500\n{txt}\n')
    mp4 = os.path.join(d, 'lang.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
        '-f', 'lavfi', '-i', 'sine=f=660:r=48000', '-i', srt[0], '-i', srt[1], '-map', '0:v', '-map', '1:a', '-map', '2:a',
        '-map', '3:s', '-map', '4:s', '-frames:v', '90', '-t', '3.0', '-c:v', 'libx264', '-preset', 'fast',
        '-x264-params', 'bframes=2:keyint=30', '-c:a:0', 'aac', '-c:a:1', 'ac3', '-c:s', 'mov_text',
        '-metadata:s:v:0', 'language=swe', '-metadata:s:a:0', 'language=eng', '-metadata:s:a:1', 'language=fra',
        '-metadata:s:s:0', 'language=eng', '-metadata:s:s:1', 'language=fra', mp4)
    h264 = annexb(d, 'lang', mp4)
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    p, f, _ = check(d, 'languages', mp4, h264, [40], want_md5, want_t, True, False)
    out, note, _, _ = cut(d, 'languages_tags', mp4, h264, 40)
    langs = lambda path: [(s.type, s.metadata.get('language', 'und')) for s in av.open(path).streams]
    want, got = langs(mp4), langs(out) if out else None
    p2, f2 = report(got == want, 'languages_tags', 40, f'cut {got} (want {want})')
    mkv = os.path.join(d, 'lang.mkv')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
        '-frames:v', '90', '-t', '3.0', '-c:v', 'libx264', '-preset', 'fast', '-x264-params', 'bframes=2:keyint=30',
        '-c:a', 'aac', '-metadata:s:a:0', 'language=en-US', mkv)
    h = annexb(d, 'langmkv', mkv)
    out, note, _, err = cut(d, 'languages_mkv', mkv, h, 40)
    named = bool(re.search(r'WARNING: stream 1 \(audio, aac\): its language tag "en-US" is not carried', err))
    _, _, refused, _ = cut(d, 'languages_mkv_refuse', mkv, h, 40, mux_extra=['--refuse-dropped-streams'])
    p3, f3 = report(bool(out) and named and refused, 'languages_not_carried', 40,
                    f'en-US tag named in a WARNING: {named}; --refuse-dropped-streams refused: {refused}')
    return p + p2 + p3, f + f2 + f3


def case_bounded_mux(d):
    """v9.4: mux.py's bounded reads (video timestamps, audio, mov_text) give the whole-file read's output: the same
    MP4 bytes, WARNING lines and JSON summary (read_path aside) as --whole-read, on a source with AAC (with and without
    an edit list, so --match-implicit-priming also runs) and mov_text, for an early and a late cut; read_path names the
    bounded path for each. A source whose AAC has two edits falls back for that track and still gives the same output."""
    srt = os.path.join(d, 'bm.srt')
    open(srt, 'w').write(''.join(f'{i + 1}\n00:00:0{i // 2},{(i % 2) * 500:03d} --> 00:00:0{i // 2},{(i % 2) * 500 + 300:03d}\n'
                                 f'cue {i}\n\n' for i in range(12)))
    srcs = {}
    for tag, extra in (('elst', []), ('noelst', ['-use_editlist', '0'])):
        mp4 = srcs[tag] = os.path.join(d, f'bm_{tag}.mp4')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
            '-i', srt, '-map', '0:v', '-map', '1:a', '-map', '2:s', '-frames:v', '180', '-t', '6.0', '-c:v', 'libx264',
            '-preset', 'fast', '-x264-params', 'bframes=2:keyint=60', '-c:a', 'aac', '-c:s', 'mov_text', *extra, mp4)
    # two edits on the audio track (an empty one first): the bounded read must fall back for it
    two = os.path.join(d, 'bm_twoedits.mp4')
    b = bytearray(open(srcs['elst'], 'rb').read())
    els = [m.start() for m in re.finditer(b'elst', bytes(b))]
    srcs['twoedits'] = None
    if len(els) >= 2:
        k = els[1] - 4  # the audio trak's elst (video is track 1): rewrite its one edit as an empty edit + the edit
        size = struct.unpack('>I', b[k:k + 4])[0]
        body = bytes(b[k + 8:k + size])
        v, n_ = body[0], struct.unpack('>I', body[4:8])[0]
        w = 20 if v else 12
        if n_ == 1:
            ent = body[8:8 + w]
            empty = (struct.pack('>Qq', 1, -1) if v else struct.pack('>Ii', 1, -1)) + b'\x00\x01\x00\x00'
            new = struct.pack('>I4s', size + w, b'elst') + body[:4] + struct.pack('>I', 2) + empty + ent
            # grow the parents (elst -> edts -> trak -> moov) by w bytes; moov is after mdat, so no offset moves
            out, grow = bytes(b[:k]) + new + bytes(b[k + size:]), w
            out = bytearray(out)
            for typ in (b'edts', b'trak', b'moov'):
                p_ = max(m.start() - 4 for m in re.finditer(typ, bytes(out[:k])))
                out[p_:p_ + 4] = struct.pack('>I', struct.unpack('>I', out[p_:p_ + 4])[0] + grow)
            open(two, 'wb').write(out)
            srcs['twoedits'] = two
    tot_p = tot_f = 0
    for tag, mp4 in srcs.items():
        if mp4 is None:
            p_, f_ = report(False, 'bounded_mux_' + tag, 0, 'could not build the two-edit source')
            tot_p, tot_f = tot_p + p_, tot_f + f_
            continue
        for n in (10, 170):
            base = os.path.join(d, f'bm_{tag}_{n}')
            r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(n), base + '.h264'])
            if r.returncode not in (0, 4):
                p_, f_ = report(False, 'bounded_mux_' + tag, n, f'pcmcut exit {r.returncode}')
                tot_p, tot_f = tot_p + p_, tot_f + f_
                continue
            for opt in ([], ['--match-implicit-priming']):
                res = []
                for mode in ([], ['--whole-read']):
                    o = base + ('_w' if mode else '_b') + ('_i' if opt else '') + '.mp4'
                    m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, o, *opt, *mode])
                    try:
                        js = json.loads(m.stdout)
                    except Exception:
                        js = {}
                    rp = js.pop('read_path', {})
                    res.append((m.returncode, open(o, 'rb').read() if os.path.exists(o) else None,
                                [x for x in m.stderr.splitlines() if x.startswith(('WARNING', 'REFUSED', 'NOTE'))], js, rp))
                rp = res[0][4]
                if tag == 'twoedits':
                    want = rp.get('video') == 'bounded' and rp.get('audio 1', '').startswith('whole file: edit list') \
                        and rp.get('subtitle 2', '').startswith('bounded')
                else:
                    want = all(rp.get(k, '').startswith('bounded') for k in ('video', 'audio 1', 'subtitle 2'))
                ok = res[0][:4] == res[1][:4] and res[0][1] is not None and want
                p_, f_ = report(ok, 'bounded_mux_' + tag + ('_i' if opt else ''), n,
                                f'same bytes/warnings/summary as --whole-read: {res[0][:4] == res[1][:4]}; read_path {rp}')
                tot_p, tot_f = tot_p + p_, tot_f + f_
    return tot_p, tot_f


IOCOUNT = r'''
import builtins, json, os, runpy, sys
script, cut, outp, stats = sys.argv[1], sys.argv[2], sys.argv[4], os.environ['IOCOUNT_STATS']
st = dict(cut_reads=[], out_read=0)
_open = builtins.open


class Counted:
    def __init__(self, f, k):
        self._f, self._k = f, k

    def read(self, n=-1):
        b = self._f.read(n)
        if self._k == 'cut':
            st['cut_reads'].append(len(b))
        else:
            st['out_read'] += len(b)
        return b

    def __getattr__(self, a):
        return getattr(self._f, a)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return self._f.__exit__(*a)


def counted_open(path, mode='r', *a, **k):
    f = _open(path, mode, *a, **k)
    if isinstance(path, str) and 'b' in mode:
        rp = os.path.realpath(path)
        if rp == os.path.realpath(cut):
            return Counted(f, 'cut')
        ro = os.path.realpath(outp)  # T6 attempt 2: mux.py writes and patches .OUT.<pid>.part.mp4, renamed to OUT at the end
        if rp == ro or (os.path.dirname(rp) == os.path.dirname(ro) and rp.endswith('.part.mp4')
                        and os.path.basename(rp).startswith('.' + os.path.basename(ro) + '.')):
            return Counted(f, 'out')
    return f


builtins.open = counted_open
sys.argv = sys.argv[1:]
try:
    runpy.run_path(script, run_name='__main__')
finally:
    builtins.open = _open
    with _open(stats, 'w') as f:
        json.dump(st, f)
'''


def case_end_point(d):
    """T3 end point (`pcmcut.py IN N OUT --end=B`, design docs/design/end-points-and-joins.md): on a clip with an IDR every
    30 frames, B-pyramid, AAC and mov_text, the cut shows exactly frames A..B of the source (framemd5 equal, in order,
    presentation times relative to A), the audio decodes to (B-A+1) frames of samples, a mov_text cue is clipped to the
    end; cases: B mid-GOP, B the frame before a keyframe, A = B (one frame), A = 0 (N=0 copy), and B = the last display
    index, whose .h264 and .mp4 must equal the plain cut at A byte for byte. A window that ends before the file does
    (bounded path) is reported."""
    name = 'endpt'
    mp4 = os.path.join(d, name + '.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
        '-frames:v', '90', '-t', '3.0', '-c:v', 'libx264', '-preset', 'fast', '-x264-params',
        'bframes=3:b-pyramid=normal:ref=4:keyint=30:min-keyint=30:scenecut=0', '-c:a', 'aac', '-b:a', '64k', mp4)
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    p = f = 0
    for a, b, label in ((40, 52, 'B mid-GOP'), (35, 59, 'B the frame before a keyframe'), (45, 45, 'A = B'),
                        (0, 20, 'A = 0 (N=0 copy)'), (61, 89, 'B = last display index')):
        base = os.path.join(d, f'{name}_{a}_{b}')
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(a), base + '.h264', f'--end={b}'])
        m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, base + '.mp4']) if r.returncode == 0 else r
        if r.returncode or m.returncode:
            p_, f_ = report(False, 'end_point', a, f'{label}: pcmcut exit {r.returncode} mux exit {m.returncode}: {(r.stderr + m.stderr).strip()[-200:]}')
            p, f = p + p_, f + f_
            continue
        win = (json.loads(r.stdout).get('parse') or {}).get('window') or {}
        got_md5, (got_t, has_audio) = frame_md5s(base + '.mp4'), frame_times(base + '.mp4')
        exp_t = [t - want_t[a] for t in want_t[a:b + 1]]
        bad_t = sum(1 for x, y in zip(got_t, exp_t) if abs(x - y) > 0.0011) + abs(len(got_t) - len(exp_t))
        with av.open(base + '.mp4') as c:
            samples = sum(fr.samples for fr in c.decode(audio=0))
        extra = [x for x in (sync_check(base + '.mp4'), gap_check(mp4, base + '.mp4')) if x]
        ok = got_md5 == want_md5[a:b + 1] and bad_t == 0 and samples == (b - a + 1) * 1600 and not extra
        p_, f_ = report(ok, 'end_point', a, f'{label}: A={a} B={b}: {len(got_md5)} frames shown (want {b - a + 1}), '
                        f'identical {got_md5 == want_md5[a:b + 1]}, {bad_t} times off, {samples} audio samples '
                        f'(want {(b - a + 1) * 1600}); window {win}' + ''.join('; ' + x for x in extra))
        p, f = p + p_, f + f_
    # B = the last display index: nothing is filtered, the output is the plain cut's
    for a in (40, 61):
        plain = os.path.join(d, f'{name}_plain_{a}')
        run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(a), plain + '.h264'])
        run([sys.executable, os.path.join(TOOL, 'mux.py'), plain + '.h264', mp4, plain + '.mp4'])
        last = os.path.join(d, f'{name}_last_{a}')
        run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(a), last + '.h264', '--end=89'])
        run([sys.executable, os.path.join(TOOL, 'mux.py'), last + '.h264', mp4, last + '.mp4'])
        same = all(open(plain + x, 'rb').read() == open(last + x, 'rb').read() for x in ('.h264', '.mp4', '.h264.aus.json'))
        p_, f_ = report(same, 'end_last', a, f'--end=89 (the last display index) == the plain cut at {a}: .h264, .mp4, .aus.json {same}')
        p, f = p + p_, f + f_
    # refusals: B before A, B past the last frame; nothing written
    for a, b in ((50, 49), (10, 90)):
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(a), os.path.join(d, f'{name}_ref.h264'), f'--end={b}'])
        p_, f_ = report(r.returncode == 3 and 'REFUSED:' in r.stderr, 'end_refuse', a, f'A={a} B={b}: exit {r.returncode}: {r.stderr.strip()[-90:]}')
        p, f = p + p_, f + f_
    # mov_text: a cue clipped to the end, a cue after the end left out
    srt = os.path.join(d, 'endpt.srt')
    open(srt, 'w').write('1\n00:00:00,500 --> 00:00:01,900\nfirst\n\n2\n00:00:02,100 --> 00:00:02,900\nsecond\n')
    sub = os.path.join(d, 'endpt_sub.mp4')
    ffq('-i', mp4, '-i', srt, '-map', '0', '-map', '1', '-c', 'copy', '-c:s', 'mov_text', sub)
    base = os.path.join(d, 'endpt_sub_out')
    r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), sub, '20', base + '.h264', '--end=50'])
    m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', sub, base + '.mp4'])
    cues = srt_cues(base + '.mp4') if m.returncode == 0 else None
    # A = 20 (0.667 s), B = 50 (1.667 s, ends 1.700 s): cue 1 on screen from the start to the end; cue 2 starts after it
    ok = r.returncode == 0 and m.returncode == 0 and cues and len(cues) == 1 and cues[0][0] == 0 and 1000 <= cues[0][1] <= 1040
    p_, f_ = report(bool(ok), 'end_subtitles', 20, f'cues {cues} (want one cue from 0 to the range end, 1033 ms)')
    return p + p_, f + f_


def case_streamed_mux(d):
    """v9.5: mux.py reads the cut .h264 one access unit at a time (after one prefix read of at most 1 MiB for the first
    slice and the parameter sets), never the whole file, and patch_moov reads only the box headers and the moov of the
    file it wrote, not the mdat. Checked by running mux.py with its open() counted, on a cut of more than 4 MiB of a
    source with AAC and mov_text; the output must be the same bytes as an uncounted run."""
    srt = os.path.join(d, 'sm.srt')
    open(srt, 'w').write(''.join(f'{i + 1}\n00:00:0{i},000 --> 00:00:0{i},500\ncue {i}\n\n' for i in range(4)))
    mp4 = os.path.join(d, 'sm.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=1280x720:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
        '-i', srt, '-map', '0:v', '-map', '1:a', '-map', '2:s', '-frames:v', '120', '-t', '4.0', '-c:v', 'libx264',
        '-preset', 'ultrafast', '-crf', '6', '-x264-params', 'keyint=60', '-c:a', 'aac', '-c:s', 'mov_text',
        '-use_editlist', '0', mp4)  # AAC without an edit list: --match-implicit-priming then always runs patch_moov
    cut = os.path.join(d, 'sm.h264')
    r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, '10', cut])
    if r.returncode != 0 or not os.path.exists(cut):
        return report(False, 'streamed_mux', 10, f'pcmcut exit {r.returncode}')
    script = os.path.join(d, 'iocount.py')
    open(script, 'w').write(IOCOUNT)
    stats, o1, o2 = os.path.join(d, 'sm_io.json'), os.path.join(d, 'sm_c.mp4'), os.path.join(d, 'sm_u.mp4')
    m1 = subprocess.run([sys.executable, script, os.path.join(TOOL, 'mux.py'), cut, mp4, o1,
                         '--match-implicit-priming'], capture_output=True, text=True,
                        env=dict(ENV, IOCOUNT_STATS=stats), timeout=TIMEOUT)
    m2 = run([sys.executable, os.path.join(TOOL, 'mux.py'), cut, mp4, o2, '--match-implicit-priming'])
    if m1.returncode or m2.returncode or not os.path.exists(stats):
        return report(False, 'streamed_mux', 10, f'mux exit {m1.returncode}/{m2.returncode}: {m1.stderr[-300:]}')
    st = json.load(open(stats))
    size, out = os.path.getsize(cut), open(o1, 'rb').read()
    moov, i = 0, 0
    while i + 8 <= len(out):
        n, t = struct.unpack('>I4s', out[i:i + 8])
        if n == 1:
            n = struct.unpack('>Q', out[i + 8:i + 16])[0]
        if t == b'moov':
            moov = n
        i += max(n, 8)
    offs = [a[0] for a in json.load(open(cut + '.aus.json'))['aus']] + [size]
    au_max = max(offs[i + 1] - offs[i] for i in range(len(offs) - 1))
    big = [n for n in st['cut_reads'][1:] if n > au_max]  # after the prefix read, no read is larger than one access unit
    ok = (size > 4 << 20 and st['cut_reads'] and st['cut_reads'][0] <= 1 << 20 and not big and
          sum(st['cut_reads']) < size + (1 << 20) + 1 and 0 < moov and 0 < st['out_read'] <= moov + 4096 and
          out == open(o2, 'rb').read() and 'empty_edit_seconds' in m1.stdout)
    return report(ok, 'streamed_mux', 10, f'cut {size} B read in {len(st["cut_reads"])} reads, first '
                  f'{st["cut_reads"][0] if st["cut_reads"] else None} B, {len(big)} later reads over the largest access unit ({au_max} B); output read '
                  f'{st["out_read"]} B for a {moov} B moov in a {len(out)} B file; same bytes uncounted: {out == open(o2, "rb").read()}')


def case_join(d):
    """T3 join (`pcmcut.py IN A1 OUT --ranges=A1-B1,...`, design docs/design/end-points-and-joins.md sections 4-9), on
    case_end_point's clip (IDR every 30 frames, B-pyramid, AAC, mov_text): a 3-range join and a 2-range join whose second
    range starts mid-GOP show exactly the kept frames of the source, in order (presentation times P_i + (t - t_A_i));
    the video edit list has one entry per range of exactly B-A+1 frames and the audio one entry per range of the same
    duration, and each entry alone shows the range at the source's relative times with exactly (B-A+1) frames of audio
    samples; with every entry at once ffmpeg shows every frame at its edit-list time (v9.8: each range's composition
    times laid so that ffmpeg's placement of entries 2..k equals the edit list's), an ffmpeg input seek to every output
    frame returns that frame (v9.9), and the JSON summary's ffmpeg audio offsets (range 1: 0) and decoded sample count
    (measured through libavformat) agree with a decode of the joined file; a mov_text cue is clipped to
    each range and moved; refusals."""
    sys.path.insert(0, TOOL)
    import muxjoin
    name = 'endpt'
    mp4 = os.path.join(d, name + '.mp4')
    if not os.path.exists(mp4):
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
            '-frames:v', '90', '-t', '3.0', '-c:v', 'libx264', '-preset', 'fast', '-x264-params',
            'bframes=3:b-pyramid=normal:ref=4:keyint=30:min-keyint=30:scenecut=0', '-c:a', 'aac', '-b:a', '64k', mp4)
    want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
    p = f = 0
    for rs, label in (([(10, 25), (40, 52), (70, 80)], '3 ranges'), ([(5, 20), (44, 60)], '2 ranges, range 2 mid-GOP')):
        spec = ','.join(f'{a}-{b}' for a, b in rs)
        base = os.path.join(d, f'join_{len(rs)}')
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(rs[0][0]), base + '.h264', f'--ranges={spec}'])
        m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, base + '.mp4']) if r.returncode == 0 else r
        if r.returncode or m.returncode:
            p_, f_ = report(False, 'join', rs[0][0], f'{label}: pcmcut exit {r.returncode} mux exit {m.returncode}: {(r.stderr + m.stderr).strip()[-200:]}')
            p, f = p + p_, f + f_
            continue
        j = json.loads(m.stdout.strip().splitlines()[-1])['join']
        got_md5, (got_t, _) = frame_md5s(base + '.mp4'), frame_times(base + '.mp4')
        exp_md5 = [want_md5[i] for a, b in rs for i in range(a, b + 1)]
        exp_t, start = [], 0.0
        for a, b in rs:
            exp_t += [start + t - want_t[a] for t in want_t[a:b + 1]]
            start += want_t[b] - want_t[a] + 1 / 30
        bad_t = sum(1 for x, y in zip(got_t, exp_t) if abs(x - y) > 0.0011) + abs(len(got_t) - len(exp_t))
        v_e, a_e = j['edits']['1'], j['edits']['2']
        same_dur = [e[0] for e in v_e] == [e[0] for e in a_e] and len(v_e) == len(rs)
        alone, alone_t = [], 0
        for i, (a, b) in enumerate(rs):
            one = base + f'_entry{i}.mp4'
            shutil.copy(base + '.mp4', one)
            muxjoin._write_edits(one, {int(t): [tuple(e[i])] for t, e in j['edits'].items()}, j['movie_timescale'])
            with av.open(one) as c:
                alone.append(sum(fr.samples for fr in c.decode(audio=0)))
            t1 = frame_times(one)[0]
            e1 = [t - want_t[a] for t in want_t[a:b + 1]]
            alone_t += sum(1 for x, y in zip(t1, e1) if abs(x - y) > 0.0011) + abs(len(t1) - len(e1))
        want_a = [(b - a + 1) * 1600 for a, b in rs]
        # the entries are the tool's: exact durations (B-A+1 frames of 512 ticks), each entry alone shown at the source's
        # relative times with (B-A+1)*1600 samples; joined, every frame at P_i + (t - t_A_i) in ffmpeg (CHANGELOG 9.8)
        durs_ok = [e[0] for e in v_e] == [(b - a + 1) * 512 for a, b in rs]
        # the reported ffmpeg audio offsets (v9.9: measured through libavformat on the output): range 1 at 0, each later
        # one within a packet, and the reported decoded sample count equal to an actual decode of the joined file
        heads = [h['samples'] for h in j.get('audio_head_ffmpeg', {}).get('2', [])]
        with av.open(base + '.mp4') as c:
            dec_n = sum(fr.samples for fr in c.decode(audio=0))
        rep_n = j.get('audio_ffmpeg', {}).get('2', {}).get('samples')
        heads_ok = len(heads) == len(rs) and heads[0] == 0 and all(abs(h) < 2048 for h in heads) and rep_n == dec_n
        # seek (v9.9): an ffmpeg input seek to every output frame returns that frame (a seek inside range i decoded from
        # range i's own IDR; before v9.9 a seek inside range i < k landed on range i+1's)
        seek_bad = 0
        for q, t in enumerate(got_t):
            sm = frame_md5s(base + '.mp4', pre=('-ss', f'{max(0.0, t - 0.0002):.6f}'))[:1]
            seek_bad += sm != [got_md5[q]]
        # Chromium (v9.10): after a seek it drops a decoded frame only when its pts + its packet duration is before the
        # seek target, so a shown frame whose packet duration passes the next shown frame's pts is shown in its place
        # (before v9.10: the pre-roll stretch and range i's last sample bridging to range i+1). Every shown packet's
        # duration, as libavformat demuxes it, reaches no further than the next shown frame
        with av.open(base + '.mp4') as c:
            shown = sorted((pk.pts, pk.duration) for pk in c.demux(c.streams.video[0])
                           if pk.size and pk.pts is not None and not pk.is_discard)
        # v9.11 invariant of the join's video tables, per range (B_i excepted): pts_f + dur_f <= the next shown pts of
        # range i (range i's last decoded sample, a shown B-frame, used to bridge to range i+1's decode times).
        # Restated for layout JPR (T9, v11.3): B_i, the display-last frame of range i < k, is the one sample that may
        # last past its slot: it carries the room of rule 5a (and any decode gap v9.11 had put on the next pre-roll's
        # first sample), by at most 2 frames here; no other shown packet reaches past the next shown frame, in its
        # range or across a join (`long_dur` used to count B_i too, which v9.11 kept at its slot)
        inv_bad, c0, last_i, b_long = 0, 0, set(), []
        for q_, (a, b) in enumerate(rs):
            rg = shown[c0:c0 + b - a + 1]; c0 += b - a + 1
            inv_bad += sum(1 for (t0, du), (t1_, _) in zip(rg, rg[1:]) if t0 + du > t1_)
            if q_ < len(rs) - 1:
                last_i.add(c0 - 1); b_long.append(rg[-1][1])
        long_dur = sum(1 for q_, ((t0, du), (t1_, _)) in enumerate(zip(shown, shown[1:])) if t0 + du > t1_ and q_ not in last_i)
        long_dur += sum(1 for du in b_long if du > 3 * 512)
        # T9 (v11.3), Chromium play-through without a browser (docs/design/skip-list.md section 2: a hidden picture
        # that reaches the renderer is dropped when its timestamp is within 1 ms of a frame already queued or shown):
        # as libavformat demuxes the join, the n discarded packets right before each later range's first shown packet
        # (its pre-roll, n from the summary) have distinct timestamps inside the 1 ms before the previous range's last
        # shown frame (rule 3), and a discarded packet demuxed inside the range and timed before its first frame sits
        # within 1 ms from that frame on (rule 4). v9.11 had both in the 1 ms before the range's own first frame
        vl = j.get('video_layout', {})
        with av.open(base + '.mp4') as c:
            vs_ = c.streams.video[0]
            ms = vs_.time_base.denominator // 1000 if vs_.time_base.numerator == 1 else 0
            pk_all = [(pk.pts, pk.is_discard, pk.dts) for pk in c.demux(vs_) if pk.size and pk.pts is not None]
            pk_ = [x[:2] for x in pk_all]
        pre_bad = late_bad = pre_n = late_n = 0
        si = [q_ for q_, x in enumerate(pk_) if not x[1]]
        c0 = 0
        for q_, (a, b) in enumerate(rs):
            mine = si[c0:c0 + b - a + 1]; c0 += b - a + 1
            if q_ == 0:
                prevB = max(pk_[x][0] for x in mine); continue
            npre = (vl.get('preroll') or [0] * len(rs))[q_]
            first = min(mine)
            pre = [pk_[x][0] for x in range(first - npre, first)]
            pre_n += npre
            pre_bad += sum(1 for t in pre if not prevB - ms < t < prevB) + (len(set(pre)) != len(pre)) \
                + sum(1 for x in range(first - npre, first) if not pk_[x][1])
            lo_ = min(pk_[x][0] for x in mine)
            late = [pk_[x][0] for x in range(first, max(mine)) if pk_[x][1] and pk_[x][0] < lo_]
            late_n += len(late)
            late_bad += sum(1 for t in late if not prevB <= t < prevB + ms)
            prevB = max(pk_[x][0] for x in mine)
        jpr_ok = vl.get('layout') == 'JPR' and vl.get('invariant_broken') == 0 and ms > 0 and pre_n > 0 \
            and pre_bad == 0 and late_bad == 0
        p_, f_ = report(jpr_ok, 'join', rs[0][0], f'{label} {spec}: layout {vl.get("layout")} (Chromium play-through, '
                        f'T9): pre-roll per range {vl.get("preroll")}, room added per join {vl.get("room_added")} ticks, '
                        f'timescale x{vl.get("timescale_factor")}, whole-frame shift {vl.get("whole_frame_shift")}; hidden '
                        f'pre-roll packets not inside the 1 ms before the previous range\'s last shown frame or not distinct: '
                        f'{pre_bad} of {pre_n}; hidden pictures inside a later range timed before it and not within 1 ms '
                        f'from that frame on: {late_bad} of {late_n}; each range\'s last shown frame lasts {b_long} ticks '
                        f'(slot 512); invariant broken in the tool\'s tables: {vl.get("invariant_broken")}')
        p, f = p + p_, f + f_
        # T9 (v11.4), seeks from a join on, without a browser: ffmpeg's demuxer seeks by a binary search over its index
        # (the packets' dts in file order, the discarded ones skipped). It is right for every time only when the shown
        # packets' dts rise in file order; a shown packet of range i at or past range i+1's first shown dts lets a seek
        # just after the join start decoding in range i, where Chromium keeps range i's lengthened last frame. The
        # tool's `seek_unordered` must say 0 at every join exactly when the demuxed index is in order
        sd_ = [x[2] for x in pk_all if not x[1]]
        unsorted_ = sum(1 for a_, b_ in zip(sd_, sd_[1:]) if b_ <= a_)
        told_ = vl.get('seek_unordered')
        warn_want = sum(1 for u_, d_, f_ in zip(told_ or [], vl.get('last_shown_duration', []), vl.get('last_shown_slot', []))
                        if u_ and d_ > f_)  # an unordered join whose last frame is not lengthened is as v9.11: no WARNING
        so_ok = told_ is not None and (unsorted_ == 0) == (not any(told_)) and m.stderr.count('WARNING: join ') == warn_want
        p_, f_ = report(so_ok, 'join', rs[0][0], f'{label} {spec}: seeks from a join on (T9, v11.4): shown packets whose '
                        f'dts does not rise in ffmpeg\'s index order: {unsorted_}; the tool reports per join '
                        f'seek_unordered {told_} after giving {vl.get("seek_order_ticks")} ticks to the hidden sample '
                        f'after the earlier range\'s decode-last shown sample; WARNING lines for unordered joins with a '
                        f'lengthened last frame: {m.stderr.count("WARNING: join ")} (want {warn_want})')
        p, f = p + p_, f + f_
        ok = (got_md5 == exp_md5 and same_dur and durs_ok and alone == want_a and alone_t == 0 and bad_t == 0
              and heads_ok and seek_bad == 0 and long_dur == 0 and inv_bad == 0)
        p_, f_ = report(ok, 'join', rs[0][0], f'{label} {spec}: {len(got_md5)} frames shown (want {len(exp_md5)}), identical '
                        f'{got_md5 == exp_md5}, {len(v_e)} video entries of exact duration {durs_ok}, audio durations equal '
                        f'{same_dur}; per entry alone: {alone_t} times off, audio {alone} (want {want_a}); joined in '
                        f'ffmpeg: {bad_t} times off; ffmpeg -ss to each frame: {seek_bad} wrong; shown packets lasting past the next frame (Chromium; the last frame of each range excepted, at most 2 frames longer): {long_dur}, within a range (invariant, v9.11 as restated in v11.3): {inv_bad}; ffmpeg audio offset per range {heads}, '
                        f'decoded samples reported {rep_n} / decoded {dec_n}')
        p, f = p + p_, f + f_
    # mov_text across a join: cue 1 (0.5-1.9 s) clipped to range [20, 30] (0.667-1.033 s), cue 2 (2.1-2.9 s) inside [66, 80]
    srt = os.path.join(d, 'join.srt')
    open(srt, 'w').write('1\n00:00:00,500 --> 00:00:01,900\nfirst\n\n2\n00:00:02,100 --> 00:00:02,900\nsecond\n')
    sub = os.path.join(d, 'join_sub.mp4')
    ffq('-i', mp4, '-i', srt, '-map', '0', '-map', '1', '-c', 'copy', '-c:s', 'mov_text', sub)
    base = os.path.join(d, 'join_sub_out')
    r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), sub, '20', base + '.h264', '--ranges=20-30,66-80'])
    m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', sub, base + '.mp4']) if r.returncode == 0 else r
    cues = srt_cues(base + '.mp4') if m.returncode == 0 else None
    want = [(0, 367, 'first'), (367, 867, 'second')]
    ok = bool(cues) and len(cues) == 2 and all(abs(x[0] - y[0]) <= 2 and abs(x[1] - y[1]) <= 2 and x[2] == y[2]
                                              for x, y in zip(cues, want))
    p_, f_ = report(ok, 'join_subtitles', 20, f'cues {cues} (want {want}, +-2 ms)')
    p, f = p + p_, f + f_
    # refusals: overlapping ranges, N != A1 (pcmcut); --match-implicit-priming with a join (mux); nothing written
    for args, label in (([mp4, '10', 'x', '--ranges=10-20,15-30'], 'overlap'), ([mp4, '11', 'x', '--ranges=10-20,40-50'], 'N != A1')):
        out = os.path.join(d, 'join_ref.h264')
        args[2] = out
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), *args])
        ok = r.returncode == 3 and 'REFUSED:' in r.stderr and not os.path.exists(out)
        p_, f_ = report(ok, 'join_refuse', int(args[1]), f'{label}: exit {r.returncode}: {r.stderr.strip()[-90:]}')
        p, f = p + p_, f + f_
    out = os.path.join(d, 'join_ref_mip.mp4')
    m = run([sys.executable, os.path.join(TOOL, 'mux.py'), os.path.join(d, 'join_3.h264'), mp4, out, '--match-implicit-priming'])
    ok = m.returncode == 3 and 'REFUSED:' in m.stderr and not os.path.exists(out)
    p_, f_ = report(ok, 'join_refuse', 10, f'--match-implicit-priming: exit {m.returncode}: {m.stderr.strip()[-90:]}')
    return p + p_, f + f_


def case_smart_cut(d):
    """T4 smart cut and --speed (docs/design/smart-cut-and-choice.md), with a read-only calibration (--calibration=FILE,
    made by the first run and never changed after): on a clip with an IDR every 30 frames, B-pyramid and AAC,
    --speed=100 at N = k+1, mid-GOP and k'-1 gives method 'smart', exactly the source's frames N..end (count), every
    frame from the next keyframe on bit-identical, a 'METHOD: smart (...)' stderr line; at an IDR, method 'copy' with
    every frame bit-identical; --speed=0 gives 'METHOD: exact (speed=0)' and every frame bit-identical; the choice over
    --speed = 0, 10, ..., 100 changes once at most, from exact to smart; the calibration file is unchanged; an open-GOP
    clip at --speed=100 falls back to exact with 'next keyframe ... is not an IDR'; a join at --speed=100 prints one
    METHOD line per range and shows exactly the ranges' frames, copied keyframes on bit-identical; a track whose first
    sample is not a sync sample, or whose edit list drops samples, falls back with section 5's text, and with 'no IDR
    at or before the cut' where both hold."""
    name = 'smart'
    mp4 = os.path.join(d, name + '.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
        '-frames:v', '90', '-t', '3.0', '-c:v', 'libx264', '-preset', 'fast', '-x264-params',
        'bframes=3:b-pyramid=normal:ref=4:keyint=30:min-keyint=30:scenecut=0', '-c:a', 'aac', '-b:a', '64k', mp4)
    want = frame_md5s(mp4)
    cal = os.path.join(d, name + '-speed.json')
    p = f = 0

    def one(n, V, extra=(), src=mp4):
        base = os.path.join(d, f'{name}_{os.path.basename(src)[:6]}_{n}_{V}')
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), src, str(n), base + '.h264', f'--speed={V}',
                 f'--calibration={cal}', *extra])
        line = next((ln for ln in r.stderr.splitlines() if ln.startswith('METHOD: ')), '')
        if r.returncode:
            return None, None, line, r.stderr.strip()[-200:]
        m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', src, base + '.mp4'])
        if m.returncode:
            return None, None, line, m.stderr.strip()[-200:]
        return frame_md5s(base + '.mp4'), json.loads(r.stdout.strip().splitlines()[-1]), line, ''

    def rep(ok, label, note):
        nonlocal p, f
        p, f = p + ok, f + (not ok)
        print(f'{"PASS" if ok else "FAIL"}    smart_cut            {label}: {note}')
    for n, want_m in ((31, 'smart'), (45, 'smart'), (59, 'smart'), (30, 'copy'), (45, 'exact')):
        V = 0 if want_m == 'exact' else 100
        got, j, line, err = one(n, V)
        if got is None:
            rep(False, f'N={n} speed={V}', err); continue
        kn = 60 if n > 30 else 30
        same_from = sum(1 for a, b in zip(got[kn - n:], want[kn:]) if a == b)
        whole = sum(1 for a, b in zip(got, want[n:]) if a == b)
        ok = (j.get('method') == want_m and line.startswith(f'METHOD: {want_m} (') and len(got) == 90 - n
              and same_from == 90 - kn and (want_m == 'smart' or whole == 90 - n))
        rep(ok, f'N={n} speed={V}', f'method {j.get("method")}, {len(got)} frames (want {90 - n}), '
            f'{same_from}/{90 - kn} identical from the keyframe at {kn}, {whole} identical in all; "{line[:50]}"')
    before = open(cal, 'rb').read() if os.path.exists(cal) else None
    seq = []
    for V in range(0, 101, 10):
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, '45', os.path.join(d, 'smart_v.h264'),
                 f'--speed={V}', f'--calibration={cal}'])
        seq.append(next((ln.split()[1] for ln in r.stderr.splitlines() if ln.startswith('METHOD: ')), '?'))
    mono = all(not (a == 'smart' and b == 'exact') for a, b in zip(seq, seq[1:])) and seq[0] == 'exact' and seq[-1] == 'smart'
    rep(mono and before is not None and open(cal, 'rb').read() == before, 'N=45 speed=0..100',
        f'methods {" ".join(x[0] for x in seq)} (e exact, s smart; monotonic), calibration file unchanged: '
        f'{before is not None and open(cal, "rb").read() == before}')
    og = os.path.join(d, 'smart_og.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-frames:v', '90', '-c:v', 'libx264',
        '-preset', 'fast', '-x264-params', 'bframes=3:open-gop=1:keyint=30:min-keyint=30:scenecut=0', og)
    got, j, line, err = one(31, 100, src=og)
    ok = got is not None and j.get('method') == 'exact' and 'is not an IDR' in line and got == frame_md5s(og)[31:]
    rep(ok, 'open GOP N=31 speed=100', f'"{line[:90]}" {err}')
    base = os.path.join(d, 'smart_join')  # range 1: head 35..59, keyframe 60..70 copied; range 2: head 75..89 (no keyframe after)
    r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, '35', base + '.h264', '--ranges=35-70,75-89',
             '--speed=100', f'--calibration={cal}'])
    m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, base + '.mp4']) if r.returncode == 0 else r
    lines = [ln for ln in r.stderr.splitlines() if ln.startswith('METHOD: range')]
    got = frame_md5s(base + '.mp4') if m.returncode == 0 else []
    w = want[35:71] + want[75:90]
    ok = len(lines) == 2 and len(got) == len(w) and got[25:36] == w[25:36]
    rep(ok, 'join 35-70,75-89 speed=100', f'{len(got)} frames (want {len(w)}), copied 60..70 identical: '
        f'{got[25:36] == w[25:36]}, METHOD lines: {[ln.split(": ")[2].split()[0] for ln in lines]}')
    # design section 5, third added row (build attempt 4; tested first since attempt 5): the cut index does not name an MP4 sample. Two tracks made
    # from the clip: (a) its stss box patched so that sample 1 is not a sync sample (the first entry 1 -> 2; the picture
    # is still an IDR, so the exact method's own outcome on this file is not asserted, only the METHOD line, which is
    # printed before it runs); (b) a stream copy from 0.5 s, whose edit list starts after the earliest composition time
    TEXT = ("smart cut: the track's first sample is not a sync sample or its edit list drops samples "
            '(the cut index does not name an MP4 sample)')

    def method_line(src, n):
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), src, str(n), os.path.join(d, 'smart_ns.h264'),
                 '--speed=100', f'--calibration={cal}'])
        return next((ln for ln in r.stderr.splitlines() if ln.startswith('METHOD: ')), r.stderr.strip()[-120:])
    ns = os.path.join(d, 'smart_nosync.mp4')
    data = bytearray(open(mp4, 'rb').read())
    i = data.find(b'stss')
    made = i > 0 and data[i + 12:i + 16] == b'\x00\x00\x00\x01'
    if made:
        data[i + 12:i + 16] = b'\x00\x00\x00\x02'
        open(ns, 'wb').write(data)
        l35, l5 = method_line(ns, 35), method_line(ns, 5)
        rep(l35.startswith('METHOD: exact (') and TEXT in l35, 'first sample not sync, N=35 speed=100', f'"{l35[:150]}"')
        # build attempt 5: the row is tested before every test that reads a sample by N, so it is the text at every
        # N of such a track. N=5: sample 5 has no IDR sync sample at or before it in the patched table (the old order
        # printed 'no IDR at or before the cut'). N=29: the extraction drops sample 0, so picture 29 is sample 30, the
        # clip's second IDR; the old order looked at sample 29 and printed the no-IDR text at an IDR
        rep(l5.startswith('METHOD: exact (') and TEXT in l5 and 'no IDR' not in l5,
            'first sample not sync, N=5 speed=100 (the row wins over no IDR before the cut)', f'"{l5[:150]}"')
        l29 = method_line(ns, 29)
        rep(l29.startswith('METHOD: exact (') and TEXT in l29 and 'no IDR' not in l29,
            'first sample not sync, N=29 speed=100 (the picture is an IDR, one sample on)', f'"{l29[:150]}"')
    else:
        rep(False, 'first sample not sync', 'the stss box of the clip was not found as expected')
    el = os.path.join(d, 'smart_elst.mp4')
    ffq('-ss', '0.5', '-i', mp4, '-map', '0:v', '-c', 'copy', el)
    le = method_line(el, 20)
    rep(le.startswith('METHOD: exact (') and TEXT in le, 'edit list drops samples, N=20 speed=100', f'"{le[:150]}"')
    # 'no IDR at or before the cut' on a track that passes extraction_keeps_all: a stream copy of the open-GOP clip
    # from 1 s without an edit list starts at a recovery-point I picture, a sync sample that is not an IDR, and has
    # no IDR anywhere
    ri = os.path.join(d, 'smart_noidr.mp4')
    ffq('-ss', '1.0', '-i', og, '-map', '0:v', '-c', 'copy', '-use_editlist', '0', ri)
    lr = method_line(ri, 5)
    rep(lr.startswith('METHOD: exact (') and 'smart cut: no IDR at or before the cut' in lr and TEXT not in lr,
        'first sample a sync sample but no IDR, N=5 speed=100', f'"{lr[:110]}"')
    return p, f


def sps_from_trace(u, v):
    """the fields smartcut.sps_fields returns, from one trace_headers SPS unit (ffmpeg's CBS parser)"""
    cf, fmo = v(u, 'chroma_format_idc', 1), v(u, 'frame_mbs_only_flag')
    ux, uy = (1, 2 - fmo) if cf == 0 else ((2 if cf in (1, 2) else 1), (2 if cf == 1 else 1) * (2 - fmo))
    cs = sum(v(u, f'constraint_set{i}_flag', 0) << (7 - i) for i in range(6)) | v(u, 'reserved_zero_2bits', 0)
    return dict(id=v(u, 'seq_parameter_set_id'), profile=v(u, 'profile_idc'), constraints=cs, level=v(u, 'level_idc'),
                max_refs=v(u, 'max_num_ref_frames'), wmb=v(u, 'pic_width_in_mbs_minus1') + 1,
                hmb=(v(u, 'pic_height_in_map_units_minus1') + 1) * (2 - fmo), frame_mbs_only=fmo,
                crop=[v(u, 'frame_crop_left_offset', 0) * ux, v(u, 'frame_crop_top_offset', 0) * uy,
                      v(u, 'frame_crop_right_offset', 0) * ux, v(u, 'frame_crop_bottom_offset', 0) * uy],
                hrd=bool(v(u, 'nal_hrd_parameters_present_flag', 0) or v(u, 'vcl_hrd_parameters_present_flag', 0)),
                chroma=cf)


def luma_psnr(a, b):
    """PSNR of two decoded frames' luma planes (same size), dB"""
    pa, pb = bytes(a.planes[0]), bytes(b.planes[0])
    if len(pa) != len(pb) or not pa: return 0.0
    se = sum((x - y) * (x - y) for x, y in zip(pa, pb))
    return 99.0 if se == 0 else 10 * __import__('math').log10(255 * 255 * len(pa) / se)


def frames_of(path, idx):
    out = {}
    with av.open(path) as c:
        for i, fr in enumerate(c.decode(video=0)):
            if i in idx: out[i] = fr
            if len(out) == len(idx): break
    return out


def case_smart_sources(d):
    """T4 build attempt 3. (a) smartcut.sps_fields (the hand-written SPS reader plan() uses) returns, for every SPS of
    every test source, the values ffmpeg's CBS parser (trace_headers) gives: sources made here with scaling lists (a
    long SPS), frame cropping on all four sides, full range, NAL HRD and x264 defaults; with SELFCHECK_MEDIA=DIR also
    c_FRExt1_Panasonic, c_FRExt3_Panasonic, c_Freh2_B, c_CVFC1_Sony_C, s16_fullrange, s21_nalhrd_cbr and 720p_1min
    where DIR holds them. (b) --speed=100: the scaling-list source gives 'smart' and, at an IDR, 'copy'; the cropped
    source gives 'smart' with the source's display size in the muxed MP4 and a first head frame of at least 25 dB
    against the source's frame; the full-range source the same with the source's pixel format and colour range; the
    HRD source gives 'exact' with the design's HRD text; an open-GOP clip at N=0 gives 'copy'. (c) pcmcut.active_sets
    keeps a 4-byte PPS a sample carries in-band over the avcC's PPS of the same id."""
    sys.path.insert(0, TOOL)
    import pcmcut, smartcut
    p = f = 0

    def rep(ok, label, note):
        nonlocal p, f
        p, f = p + bool(ok), f + (not ok)
        print(f'{"PASS" if ok else "FAIL"}    smart_sources        {label}: {note}')
    base_x = 'keyint=30:min-keyint=30:scenecut=0:bframes=2'
    specs = [('sl', 'testsrc2=s=320x240:r=30,format=yuv420p', base_x + ':cqm=jvt', []),
             ('crop', 'testsrc2=s=352x288:r=30,format=yuv420p', base_x + ':crop-rect=26,60,26,60', []),
             ('full', 'testsrc2=s=320x240:r=30,format=yuvj420p', base_x, ['-color_range', 'pc']),
             ('hrd', 'testsrc2=s=320x240:r=30,format=yuv420p',
              base_x + ':nal-hrd=vbr:vbv-maxrate=8000:vbv-bufsize=8000', []),
             ('og', 'testsrc2=s=320x240:r=30,format=yuv420p', base_x + ':open-gop=1', []),
             ('plain', 'testsrc2=s=320x240:r=30,format=yuv420p', base_x, [])]
    src = {}
    for name, vf, xp, extra in specs:
        src[name] = os.path.join(d, f'ss_{name}.mp4')
        ffq('-f', 'lavfi', '-i', vf, '-frames:v', '60', '-c:v', 'libx264', '-preset', 'fast', '-x264-params', xp,
            *extra, src[name])
    named = dict(src)
    media = os.environ.get('SELFCHECK_MEDIA')
    for n in ('c_FRExt1_Panasonic', 'c_FRExt3_Panasonic', 'c_Freh2_B', 'c_CVFC1_Sony_C', 's16_fullrange',
              's21_nalhrd_cbr', '720p_1min'):
        for dd in (media.split(os.pathsep) if media else []):
            if os.path.exists(os.path.join(dd, n + '.mp4')): named[n] = os.path.join(dd, n + '.mp4')
    for name, path in named.items():
        try:
            ix = pcmcut.mp4_index(path)
            nals = set(ix['sps'])
            with open(path, 'rb') as fh:
                for k in range(ix['n']):
                    nals |= {x for x in pcmcut.sample_nals(fh, ix, k) if x[0] & 0x1f == 7}
            mine = {json.dumps(smartcut.sps_fields(pcmcut, x), sort_keys=True) for x in nals}
            cbs = {json.dumps(sps_from_trace(u, pcmcut.v), sort_keys=True) for u in pcmcut.trace(path)
                   if u['kind'] == 'Sequence Parameter Set'}
            sizes = sorted(len(x) for x in nals)
            rep(mine == cbs and mine, f'sps_fields {name}', f'{len(nals)} SPS ({sizes[0]}..{sizes[-1]} bytes), '
                f'{len(mine)} distinct field sets, equal to trace_headers: {mine == cbs}'
                + ('' if mine == cbs else f'; differing {sorted(mine ^ cbs)[:2]}'))
        except Exception as ex:
            rep(False, f'sps_fields {name}', f'{type(ex).__name__}: {ex}')
    cal = os.path.join(d, 'ss-speed.json')

    def one(name, n):
        base = os.path.join(d, f'ss_{name}_{n}')
        r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), src[name], str(n), base + '.h264', '--speed=100',
                 f'--calibration={cal}'])
        line = next((ln for ln in r.stderr.splitlines() if ln.startswith('METHOD: ')), '')
        if r.returncode: return None, {}, line, r.stderr.strip()[-200:]
        m = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', src[name], base + '.mp4'])
        if m.returncode: return None, {}, line, m.stderr.strip()[-200:]
        return base + '.mp4', json.loads(r.stdout.strip().splitlines()[-1]), line, ''
    for name, n, want_m in (('sl', 1, 'smart'), ('sl', 30, 'copy'), ('og', 0, 'copy'), ('hrd', 1, 'exact')):
        out, j, line, err = one(name, n)
        got = frame_md5s(out) if out else []
        want = frame_md5s(src[name])[n:]
        ok = (j.get('method') == want_m and len(got) == len(want) and (want_m == 'smart' or got == want)
              and (want_m != 'smart' or got[-30:] == want[-30:])
              and (name != 'hrd' or smartcut.HRD_TEXT in line) and 'Traceback' not in err)
        rep(ok, f'{name} N={n} speed=100', f'method {j.get("method")}, {len(got)} frames (want {len(want)}); '
            f'"{line[:100]}" {err}')
    for name, n in (('crop', 1), ('full', 29)):
        out, j, line, err = one(name, n)
        if not out:
            rep(False, f'{name} N={n} speed=100', f'"{line[:100]}" {err}'); continue
        with av.open(src[name]) as a, av.open(out) as b:
            ca, cb = a.streams.video[0].codec_context, b.streams.video[0].codec_context
            geo = [(c.width, c.height, c.pix_fmt, getattr(c.color_range, 'value', c.color_range),
                    str(c.sample_aspect_ratio)) for c in (ca, cb)]
        fa, fb = frames_of(src[name], {n})[n], frames_of(out, {0})[0]
        db = luma_psnr(fa, fb) if (fa.width, fa.height) == (fb.width, fb.height) else 0.0
        got, want = frame_md5s(out), frame_md5s(src[name])[n:]
        ok = (j.get('method') == 'smart' and geo[0] == geo[1] and db >= 25 and len(got) == len(want)
              and got[-30:] == want[-30:])
        rep(ok, f'{name} N={n} speed=100', f'method {j.get("method")}, {len(got)} frames (want {len(want)}), the 30 from the keyframe identical: '
            f'{got[-30:] == want[-30:]}; source '
            f'{geo[0]}, output {geo[1]} (width, height, pixel format, colour range, SAR); first head frame {db:.1f} dB')
    # (c) a short in-band PPS replaces the avcC's PPS of the same id (c_BA_MW_D: a 4-byte PPS)
    pps4, pps6, sps_, idr = b'\x68\xce\x38\x80', b'\x68\xce\x3c\x80\x40\x80', b'\x67\x42\xe0\x0a\x8d\x68\x58\x9a\x80', b'\x65\x88\x80\x40'
    blob = b''.join(len(x).to_bytes(4, 'big') + x for x in (sps_, pps4, idr))
    pth = os.path.join(d, 'ss_pps.bin')
    open(pth, 'wb').write(blob)
    ix = dict(offsets=[0], sizes=[len(blob)], length_size=4, sync={0}, sps=[sps_], pps=[pps6], n=1)
    with open(pth, 'rb') as fh:
        got = pcmcut.active_sets(fh, ix, 0)[1].get(0)
    rep(got == pps4, 'active_sets short PPS', f'PPS 0 in effect is the in-band {len(pps4)}-byte one: {got == pps4}')
    return p, f


def case_skip_list(d):
    """T5 skip list (`muxjoin.py IN OUT --keep=A1-B1,...`, docs/design/skip-list.md layout P): the output's bytes before
    the moov are the source's (mdat untouched); ffmpeg shows exactly the kept frames, in order, each at its edit-list
    slot (within one video tick), and an input seek to every kept slot returns that slot's frame. Three layouts: P
    (GOP 25, 2 B-frames, AAC), Ps (GOP 50: a pre-roll whose ticks are 1 ms or more, timescale multiplied), rule 6 (no
    B-frames: whole-frame shift, ctts box added). The reported audio count equals ffmpeg's decode; --skip gives the
    same bytes as the complementary --keep; touching ranges are merged into one entry; refusals: two ranges served by
    one keyframe (names --ranges, writes nothing), one skipped frame that is the range's own keyframe, moov not last.
    T10: a clip with its stss box removed (non-IDR pictures) is refused with the no-sync-table message; an all-intra
    clip with no stss box is written, its bytes equal to the writer's without that test."""
    tool = os.path.join(TOOL, 'muxjoin.py')
    p = f = 0

    def rep(ok, n, note):
        nonlocal p, f
        p_, f_ = report(ok, 'skip_list', n, note)
        p, f = p + p_, f + f_

    def moov_at(path):
        b = open(path, 'rb').read()
        return next(a - 8 for t, a, _ in boxes(b, 0, len(b)) if t == b'moov'), b

    def has_ctts(path):
        return b'ctts' in moov_at(path)[1][moov_at(path)[0]:]
    clips = {}
    for name, fps, x264, audio in (('skipA', 25, 'keyint=25:min-keyint=25:scenecut=0:bframes=2', True),
                                   ('skipB', 25, 'keyint=50:min-keyint=50:scenecut=0:bframes=2', False),
                                   ('skipC', 30, 'keyint=30:min-keyint=30:scenecut=0:bframes=0', False)):
        mp4 = os.path.join(d, name + '.mp4')
        a_in = ['-f', 'lavfi', '-i', 'sine=f=440:r=48000'] if audio else []
        ffq('-f', 'lavfi', '-i', f'testsrc2=s=320x240:r={fps},format=yuv420p', *a_in, '-frames:v', '75', '-t', '3.0',
            '-c:v', 'libx264', '-preset', 'fast', '-x264-params', x264, *(['-c:a', 'aac', '-b:a', '64k'] if audio else []), mp4)
        clips[name] = (mp4, fps, frame_md5s(mp4))
    for name, rs, want_layout, label in (('skipA', [(0, 9), (33, 42), (60, 64)], 'P', 'layout P'),
                                         ('skipB', [(0, 9), (66, 73)], 'Ps', 'layout Ps (pre-roll ticks of 1 ms or more)'),
                                         ('skipC', [(0, 8), (40, 51)], 'P', 'rule 6 (no B-frames)')):
        mp4, fps, want_md5 = clips[name]
        spec, out = ','.join(f'{a}-{b}' for a, b in rs), os.path.join(d, name + '_skip.mp4')
        r = run([sys.executable, tool, mp4, out, f'--keep={spec}'])
        if r.returncode:
            rep(False, len(rs), f'{label}: exit {r.returncode}: {r.stderr.strip()[-200:]}')
            continue
        j = json.loads(r.stdout.strip().splitlines()[-1])['skip_list']
        (m0, src_b), (m1, out_b) = moov_at(mp4), moov_at(out)
        mdat = m0 == m1 and src_b[:m0] == out_b[:m1] and len(out_b) >= len(src_b)
        exp = [want_md5[i] for a, b in rs for i in range(a, b + 1)]
        got, (got_t, _) = frame_md5s(out), frame_times(out)
        tick = 1 / j['video_timescale']
        bad_t = sum(1 for k, t in enumerate(got_t) if abs(t - k / fps) > tick + 1e-9) + abs(len(got_t) - len(exp))
        bad_ss = sum(1 for k in range(len(exp))
                     if (frame_md5s(out, ('-ss', f'{max(0, k / fps - 0.0002):.6f}')) or [None])[0] != exp[k])
        n_ms = [n * 1000 / (j['video_timescale'] // j['timescale_factor']) for n in j['preroll']]
        kind = (j['layout'] == want_layout and (want_layout != 'Ps' or (max(n_ms) >= 1 and j['timescale_factor'] > 1))
                and (name != 'skipC' or (j['ctts_added'] and j['whole_frame_shift'] > 0 and not has_ctts(mp4) and has_ctts(out)))
                and (name == 'skipC' or max(n_ms) > 0))
        warned = 'multi-entry edit lists' in r.stderr and 'shows all of it' in r.stderr
        aud = ''
        ok_a = True
        if name == 'skipA':
            pcm = subprocess.run([FF, '-v', 'error', '-i', out, '-map', '0:a:0', '-f', 's16le', '-ac', '1', '-'], capture_output=True).stdout
            a = j['audio_ffmpeg'].get('2') or {}
            heads = j['audio_head_ffmpeg'].get('2') or []
            ok_a = a.get('samples') == len(pcm) // 2 and len(heads) == len(rs) and heads[0]['samples'] == 0
            aud = f'; audio: reported {a.get("samples")} samples, ffmpeg decodes {len(pcm) // 2}, offsets {[h["samples"] for h in heads]}'
            r2 = run([sys.executable, tool, mp4, out + '.skip.mp4', '--skip=10-32,43-59,65-74'])
            same = r2.returncode == 0 and open(out + '.skip.mp4', 'rb').read() == out_b
            ok_a = ok_a and same
            aud += f'; --skip of the complement byte-identical: {same}'
        rep(mdat and got == exp and not bad_t and not bad_ss and kind and warned and ok_a, len(rs),
            f'{label} {spec}: mdat equal {mdat}; {len(got)} of {len(exp)} frames, identical in order {got == exp}; times off '
            f'{bad_t}; -ss wrong {bad_ss} of {len(exp)}; layout {j["layout"]} x{j["timescale_factor"]}, pre-roll {j["preroll"]} '
            f'({max(n_ms):.2f} ms), shift {j["whole_frame_shift"]}, ctts added {j["ctts_added"]}; WARNING line {warned}{aud}')
    mp4, fps, want_md5 = clips['skipA']
    # touching ranges: merged, one entry, not a refusal
    out = os.path.join(d, 'skipA_touch.mp4')
    r = run([sys.executable, tool, mp4, out, '--keep=0-9,10-20'])
    ok = r.returncode == 0 and 'merged' in r.stderr and 'not a skip list' in r.stderr
    if ok:
        j = json.loads(r.stdout.strip().splitlines()[-1])['skip_list']
        got = frame_md5s(out)
        ok = j['ranges'] == [[0, 20]] and j['layout'] == 'single entry' and got == want_md5[:21]
    rep(ok, 1, f'touching ranges 0-9,10-20: exit {r.returncode}, merged into one single-entry range and said so, 21 frames: {ok}')
    # refusals: exit 3, nothing written
    fast = os.path.join(d, 'skipA_faststart.mp4')
    ffq('-i', mp4, '-c', 'copy', '-movflags', '+faststart', fast)
    for src_, spec, words, label in ((mp4, '0-9,15-20', ('same keyframe', '--ranges'), 'two ranges served by one keyframe'),
                                     (mp4, '0-24,26-40', ('no whole hidden frame', '--ranges'), 'one skipped frame, the range\'s own keyframe'),
                                     (fast, '0-9,33-42', ('moov box is not the last',), 'moov not last')):
        out = os.path.join(d, 'skipA_refused.mp4')
        if os.path.exists(out): os.remove(out)
        r = run([sys.executable, tool, src_, out, f'--keep={spec}'])
        ok = r.returncode == 3 and r.stderr.startswith('REFUSED: ') and all(w in r.stderr for w in words) and not os.path.exists(out)
        rep(ok, 2, f'refusal, {label} ({spec}): exit {r.returncode}, message names {" and ".join(words)}, no file written: {ok}')
    # T11 attempt 2: a tick refusal names --ranges too (the line is added where REFUSED is printed). A 30 fps clip in a
    # file with movie timescale 1000: one frame is 33.33 ticks.
    tk = os.path.join(d, 'skipTick.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=160x120:r=30,format=yuv420p', '-frames:v', '12', '-c:v', 'libx264', '-preset', 'fast',
        '-x264-params', 'keyint=3:min-keyint=3:scenecut=0:bframes=0', tk)
    if os.path.exists(out): os.remove(out)
    r = run([sys.executable, tool, tk, out, '--keep=3-3'])
    ok = (r.returncode == 3 and 'REFUSED: ' in r.stderr and 'not a whole number of movie ticks' in r.stderr
          and 'a multiple of 3 frames can be' in r.stderr and '--ranges' in r.stderr and not os.path.exists(out))
    rep(ok, 2, f'refusal, a range that is not whole movie ticks (3-3 at 30 fps, movie timescale 1000): exit {r.returncode}, '
               f'message keeps the multiple and names --ranges, no file written: {ok}')
    # T11: the first sample carries an SPS and PPS that differ from the sample entry's and no later sample carries any.
    # Built from an x264 clip that repeats its sets at every keyframe: the sets of every later keyframe are turned into
    # NAL type 12 (filler) in place, and one bit of the sample entry's SPS copy (constraint_set3_flag) is flipped.
    if os.path.abspath(TOOL) not in sys.path: sys.path.insert(0, os.path.abspath(TOOL))
    import pcmcut
    ps = os.path.join(d, 'skipPS.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25,format=yuv420p', '-frames:v', '75', '-c:v', 'libx264', '-preset', 'fast',
        '-x264-params', 'keyint=25:min-keyint=25:scenecut=0:bframes=0:repeat-headers=1', ps)
    ix = pcmcut.mp4_index(ps)
    b = bytearray(open(ps, 'rb').read())
    L, carried0 = ix['length_size'], 0
    for q in range(ix['n']):
        i, end = ix['offsets'][q], ix['offsets'][q] + ix['sizes'][q]
        while i < end:
            n_ = int.from_bytes(b[i:i + L], 'big')
            if b[i + L] & 0x1f in (7, 8):
                if q == 0: carried0 += 1
                else: b[i + L] = (b[i + L] & 0xe0) | 12
            i += L + n_
    k_ = b.find(bytes(ix['sps'][0]), b.find(b'avcC'))
    b[k_ + 2] ^= 0x10
    open(ps, 'wb').write(b)
    want_ps = frame_md5s(ps)
    out = os.path.join(d, 'skipPS_out.mp4')
    # T11 attempt 2: every carried set id has one content in the stream, so these requests are written with the carried
    # sets in OUT's sample entry (not refused): the frames are the source's, the bytes before the moov are the source's
    src_b = open(ps, 'rb').read()
    for spec, label, want_ in (('30-40,60-70', 'two ranges, first past the start', want_ps[30:41] + want_ps[60:71]),
                               ('30-40', 'one range past the start', want_ps[30:41])):
        if os.path.exists(out): os.remove(out)
        r = run([sys.executable, tool, ps, out, f'--keep={spec}'])
        ok = carried0 >= 2 and r.returncode == 0 and 'NOTE: parameter sets: sample entry rewritten' in r.stderr
        if ok:
            j = json.loads(r.stdout.strip().splitlines()[-1])['skip_list']
            at, ob = moov_at(out)
            got = frame_md5s(out)
            ok = (j['sample_entry_rewritten'] is True and ob[:at] == src_b[:at] and got == want_
                  and 'WARNING: parameter sets' not in r.stderr)
        rep(ok, 2, f'parameter sets only in sample 0, differing from the sample entry ({label}, {spec}): exit {r.returncode}, '
                   f'written with the carried sets in the sample entry and said so, mdat unchanged, {len(want_)} frames '
                   f'identical in order: {ok}')
    # still refused: the same stream with a second content for SPS 0 carried at sample 50 (one sample entry cannot hold
    # both); the list 30-40 decodes neither carrier
    ps2 = os.path.join(d, 'skipPS2.mp4')
    b2 = bytearray(src_b)
    i, end = ix['offsets'][50], ix['offsets'][50] + ix['sizes'][50]
    two = 0
    while i < end:
        n_ = int.from_bytes(b2[i:i + L], 'big')
        if b2[i + L] & 0x1f == 12 and two == 0 and b2[i + L + 1:i + L + 4] == src_b[k_ + 1:k_ + 2] + bytes([src_b[k_ + 2] ^ 0x10]) + src_b[k_ + 3:k_ + 4]:
            b2[i + L] = (b2[i + L] & 0xe0) | 7; b2[i + L + 2] ^= 0x20; two = 1  # the SPS again, constraint_set2_flag flipped
        i += L + n_
    open(ps2, 'wb').write(b2)
    if os.path.exists(out): os.remove(out)
    r = run([sys.executable, tool, ps2, out, '--keep=30-40'])
    ok = (two == 1 and r.returncode == 3 and 'REFUSED: ' in r.stderr and 'parameter sets' in r.stderr
          and 'more than one content' in r.stderr and '--ranges' in r.stderr and not os.path.exists(out))
    rep(ok, 2, f'two contents for SPS 0 in the stream, first range past the start (30-40): exit {r.returncode}, refused, '
               f'message names the parameter sets, why the sample entry is not rewritten, and --ranges, no file written: {ok}')
    # T12: the same source from frame 0. The list is not refused (sample 0 is decoded), but the keyframes of its later
    # ranges carry no sets, so a decoder that starts there would hold the sample entry's: the entry is rewritten here too,
    # and an input seek to every kept slot returns that slot's frame
    if os.path.exists(out): os.remove(out)
    r = run([sys.executable, tool, ps, out, '--keep=0-10,30-40'])
    got = frame_md5s(out) if r.returncode == 0 else []
    exp = want_ps[0:11] + want_ps[30:41]
    ok = (r.returncode == 0 and 'NOTE: parameter sets: sample entry rewritten' in r.stderr
          and 'WARNING: parameter sets' not in r.stderr and got == exp and len(want_ps) == 75)
    bad_ss = -1
    if ok:
        j = json.loads(r.stdout.strip().splitlines()[-1])['skip_list']
        at, ob = moov_at(out)
        k0 = ob.find(b'avcC', at)
        bad_ss = sum(1 for k in range(len(exp))
                     if (frame_md5s(out, ('-ss', f'{max(0, k / 25 - 0.0002):.6f}')) or [None])[0] != exp[k])
        ok = (j['sample_entry_rewritten'] is True and ob[:at] == src_b[:at] and not bad_ss
              and bytes(ix['sps'][0]) in ob[k0:k0 + 200] and src_b[k_:k_ + len(ix['sps'][0])] not in ob[k0:k0 + 200])
    rep(ok, 2, f'same source from frame 0 (0-10,30-40): exit {r.returncode}, written with the carried sets in the sample '
               f'entry and said so, no seek WARNING, mdat unchanged, {len(got)} of 22 frames identical in order, -ss wrong '
               f'{bad_ss} of 22: {ok}')
    # T12: where the repair cannot be right (two contents for SPS 0, skipPS2) a frame-0 list is written as before: the
    # source's sample entry, the seek WARNING, and in it why the sample entry is not rewritten
    if os.path.exists(out): os.remove(out)
    r = run([sys.executable, tool, ps2, out, '--keep=0-10,30-40'])
    got = frame_md5s(out) if r.returncode == 0 else []
    ok = (r.returncode == 0 and 'WARNING: parameter sets' in r.stderr and 'seek' in r.stderr
          and 'sample entry rewritten' not in r.stderr and 'not rewritten for this file: the stream carries more than one content' in r.stderr
          and got == want_ps[0:11] + want_ps[30:41])
    if ok:
        j = json.loads(r.stdout.strip().splitlines()[-1])['skip_list']
        at, ob = moov_at(out)
        k0 = ob.find(b'avcC', at)
        ok = j['sample_entry_rewritten'] is False and ob[:at] == bytes(b2[:at]) and src_b[k_:k_ + len(ix['sps'][0])] in ob[k0:k0 + 200]
    rep(ok, 2, f'two contents for SPS 0, from frame 0 (0-10,30-40): exit {r.returncode}, written with the source\'s sample '
               f'entry and the WARNING about seeks, which says why the entry is not rewritten, {len(got)} of 22 frames '
               f'identical in order: {ok}')
    r = run([sys.executable, tool, clips['skipA'][0], out, '--keep=33-42,60-64'])
    ok = r.returncode == 0 and 'parameter sets' not in r.stderr and frame_md5s(out) == clips['skipA'][2][33:43] + clips['skipA'][2][60:65]
    rep(ok, 2, f'control, sets in the sample entry only, first range past the start (33-42,60-64): written, no '
               f'parameter-set line, 15 frames identical in order: {ok}')
    # T10 (review 261130-014813-idrcut): a video track with no stss box reads as "every sample is a sync sample".
    # (a) skipA with its stss box removed (its type renamed to 'free' in place, so no offset moves): the stream has
    # non-IDR pictures, so every skip list is refused with the no-sync-table message, which names no alternative
    nost = os.path.join(d, 'skipA_nostss.mp4')
    b = bytearray(open(clips['skipA'][0], 'rb').read())
    at = moov_at(clips['skipA'][0])[0]
    k_ = b.find(b'stss', at)
    if k_ > 0: b[k_:k_ + 4] = b'free'
    open(nost, 'wb').write(b)
    for spec in ('0-9,33-42', '33-42,60-64'):
        if os.path.exists(out): os.remove(out)
        r = run([sys.executable, tool, nost, out, f'--keep={spec}'])
        ok = (k_ > 0 and r.returncode == 3 and r.stderr.startswith('REFUSED: ') and 'no sync sample table' in r.stderr
              and 'non-IDR pictures, first at sample 2' in r.stderr and '--ranges' not in r.stderr and not os.path.exists(out))
        rep(ok, 2, f'refusal, no stss box and non-IDR pictures ({spec}): exit {r.returncode}, no-sync-table message naming '
                   f'sample 2 and no alternative, no file written: {ok}')
    # (b) an all-intra clip, which ffmpeg's mp4 muxer writes with no stss box: written, and its bytes equal the
    # writer's with the T10 test switched off (the file is written exactly as before T10)
    ai = os.path.join(d, 'skipAllIntra.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=160x120:r=25,format=yuv420p', '-frames:v', '50', '-c:v', 'libx264', '-preset', 'fast',
        '-x264-params', 'keyint=1:min-keyint=1:scenecut=0:bframes=0', ai)
    no_stss = b'stss' not in moov_at(ai)[1][moov_at(ai)[0]:]
    want_ai = frame_md5s(ai)
    before = os.path.join(d, 'skipAllIntra_before.mp4')
    for x in (out, before):
        if os.path.exists(x): os.remove(x)
    r = run([sys.executable, tool, ai, out, '--keep=0-9,30-40'])
    r0 = run([sys.executable, '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import muxjoin; '
              'muxjoin._stssless_non_idr = lambda *a: None; sys.exit(muxjoin.skip_main(sys.argv[2], sys.argv[3], keep=sys.argv[4]))',
              os.path.abspath(TOOL), ai, before, '0-9,30-40'])
    got = frame_md5s(out) if r.returncode == 0 else []
    same = r.returncode == 0 and r0.returncode == 0 and open(out, 'rb').read() == open(before, 'rb').read()
    ok = no_stss and same and got == want_ai[0:10] + want_ai[30:41]
    rep(ok, 2, f'all-intra clip with no stss box (0-9,30-40): stss absent {no_stss}, exit {r.returncode}, bytes equal to the '
               f'writer without the T10 test {same}, {len(got)} of 21 frames identical in order: {ok}')
    # T14: an x264 --intra-refresh clip; its stss lists sample 1 (IDR) and samples 25 and 52, recovery points with
    # recovery_frame_cnt 20 (gradual decoding refresh). A range served by one of them is refused (a later range and a
    # single range), with the sample, recovery_frame_cnt and --ranges named, no file written; the writer with the T14
    # test switched off writes 0-9,40-49 and ffmpeg shows wrong frames in range 2 (reported, not judged)
    ir = os.path.join(d, 'skipIntraRefresh.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25,format=yuv420p', '-frames:v', '75', '-c:v', 'libx264', '-preset', 'fast',
        '-x264-params', 'intra-refresh=1:keyint=25:bframes=2', ir)
    for spec, rng in (('0-9,40-49', 'range 2 [40,49]'), ('30-44', 'range 1 [30,44]')):
        if os.path.exists(out): os.remove(out)
        r = run([sys.executable, tool, ir, out, f'--keep={spec}'])
        ok = (r.returncode == 3 and 'REFUSED: ' in r.stderr and f'{rng} is served by the sync sample in sample 25' in r.stderr
              and 'recovery point with recovery_frame_cnt 20' in r.stderr and '--ranges' in r.stderr and not os.path.exists(out))
        rep(ok, 1, f'refusal, range served by a recovery point with recovery_frame_cnt > 0 ({spec}): exit {r.returncode}, '
                   f'names sample 25, recovery_frame_cnt 20 and --ranges, no file written: {ok}')
    if os.path.exists(before): os.remove(before)
    r0 = run([sys.executable, '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import muxjoin; '
              'muxjoin._sync_kinds = lambda *a: None; sys.exit(muxjoin.skip_main(sys.argv[2], sys.argv[3], keep=sys.argv[4]))',
              os.path.abspath(TOOL), ir, before, '0-9,40-49'])
    if r0.returncode == 0:
        want_ir, got = frame_md5s(ir), frame_md5s(before)
        right = sum(1 for x, y in zip(got, want_ir[0:10] + want_ir[40:50]) if x == y)
        print(f'  info: T14 test switched off, 0-9,40-49 written; ffmpeg: {len(got)} frames, {right} of 20 right')
    # T14 attempt 2: a skip-list refusal claims --ranges makes the cut only when --ranges accepts it on that file. An
    # interlaced (field-coded, frame_mbs_only_flag 0) clip, two ranges in the GOP of sample 1: the skip list refuses
    # (same keyframe), --ranges refuses the file too (interlaced/field coding), and the message says so with --ranges'
    # reason, not "--ranges makes this cut"; no file written. The GOP-25 clip of the same refusal above still claims it.
    il = os.path.join(d, 'skipInterlaced.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=160x120:r=25,format=yuv420p', '-frames:v', '20', '-c:v', 'libx264', '-preset', 'fast',
        '-flags', '+ildct+ilme', '-x264-params', 'keyint=25:min-keyint=25:scenecut=0:bframes=0:tff=1', il)
    if os.path.exists(out): os.remove(out)
    r = run([sys.executable, tool, il, out, '--keep=0-4,10-14'])
    ok = (r.returncode == 3 and 'same keyframe as an earlier range' in r.stderr and '--ranges makes this cut' not in r.stderr
          and '--ranges refuses this cut on this file too: range 1 [0,4]: interlaced/field coding' in r.stderr
          and not os.path.exists(out))
    rep(ok, 1, f'refusal on an interlaced clip that --ranges refuses too (0-4,10-14): exit {r.returncode}, no claim that '
               f'--ranges makes the cut, names --ranges\' reason (interlaced/field coding), no file written: {ok}')
    return p, f


def case_vp9(d):
    """T7 VP9 mode (tool/vp9tiers.py; docs/design/vp9-exact-start.md): WebM and MP4 sources read directly. One cut per
    method each source has, per container: every frame from N equal to the source decode (md5) in ffmpeg's vp9 AND in
    libvpx-vp9 with the frame count equal, every frame's color_space and color_range equal to the source's in both
    decoders, packet times equal to the source's from N shifted to 0, packet 0 a key packet, the JSON fields present.
    A negative control (VP9CUT_NO_STATE=1) on a tier-1 cut must differ or fail; N past the end is refused, exit 3.
    WebM/Matroska (T7 build attempt 2): every packet's duration as ffprobe reports it and the end (last pts + duration)
    equal the source's from N, and the Track's DefaultDuration equals the source's (none where it has none; read with
    the tool's own Tracks reader), on every cut, the bt709 source also as .mkv. A stream with NO keyframe
    (vp9_keyless: the error-resilient encode with its keyframe rewritten here into a hidden intra-only frame plus a
    show-existing frame, the other packets untouched; it must decode to the encode's own pictures in both decoders)
    is cut at 0, 3 and its last frame, tier 3 each; the libvpx vector vp90-2-16-intra-only too when it can be fetched
    (a line says so when it cannot; no failure). T7 crafted-build: the methods include crafted and crafted2 (each with
    its negative control, VP9CUT_NO_STATE=1, which also writes a zero vector field); vp9_compound, a 2-pass alt-ref
    encode, has compound blocks (counted with tool/vp9tile.py): the crafted methods refuse those frames at N and at every
    m, and the cuts through them go to the next method, exact in both decoders, WebM and MP4."""
    passed = failed = 0
    probe = os.path.join(os.path.dirname(FF), 'ffprobe')
    probe = probe if os.path.exists(probe) else (shutil.which('ffprobe') or 'ffprobe')
    tool = os.path.join(TOOL, 'vp9tiers.py')
    enc = ['-c:v', 'libvpx-vp9', '-b:v', '150k', '-cpu-used', '5', '-threads', '1', '-pix_fmt', 'yuv420p']
    made = {}
    for name, extra in (('vp9_altref_bt709', ['-auto-alt-ref', '1', '-lag-in-frames', '12', '-g', '30', '-colorspace', 'bt709',
                                              '-color_range', 'tv']),
                        ('vp9_nohidden', ['-auto-alt-ref', '0', '-lag-in-frames', '0', '-g', '24']),
                        ('vp9_errres', ['-auto-alt-ref', '0', '-lag-in-frames', '0', '-g', '100', '-error-resilient', '1'])):
        webm = os.path.join(d, name + '.webm')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', '-frames:v', '40', *enc, *extra, webm)
        mp4 = os.path.join(d, name + '.mp4')
        ffq('-i', webm, '-c', 'copy', mp4)
        made[name] = (webm, mp4)
    mkv = os.path.join(d, 'vp9_altref_bt709.mkv')
    ffq('-i', made['vp9_altref_bt709'][0], '-c', 'copy', mkv)
    made['vp9_altref_bt709'] += (mkv,)
    # T7 crafted-build: a 2-pass alt-ref encode, whose inter frames use compound prediction (counted below with the tool's
    # own tile parse): the crafted methods must refuse such a frame, at N and at every m, and the cut go to the next method
    cw = os.path.join(d, 'vp9_compound.webm')
    for ps in ('1', '2'):
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', '-frames:v', '48', '-c:v', 'libvpx-vp9', '-b:v', '200k', '-cpu-used', '5',
            '-threads', '1', '-pix_fmt', 'yuv420p', '-auto-alt-ref', '1', '-lag-in-frames', '16', '-g', '60', '-pass', ps,
            '-passlogfile', os.path.join(d, 'vp9_compound'), '-f', 'webm', os.devnull if ps == '1' else cw)
    cm = os.path.join(d, 'vp9_compound.mp4')
    ffq('-i', cw, '-c', 'copy', cm)
    made['vp9_compound'] = (cw, cm)
    sys.path.insert(0, TOOL)
    import vp9cut, vp9hdr, vp9tiers, vp9tile

    def md5s(path, dec):
        return frame_md5s(path, pre=('-c:v', dec))

    def keyless(src, dst):
        """src's packets with the first one (an error-resilient keyframe) rewritten: a hidden error-resilient intra-only
        frame refreshing all eight slots, then a show-existing frame of slot 0. No packet is a key packet; the WebM
        written here has no DefaultDuration."""
        with av.open(src) as inp:
            st = inp.streams.video[0]
            pk = [(bytes(q), q.pts, q.dts, q.duration) for q in inp.demux(st) if q.size]
            kf = pk[0][0]
            h = vp9hdr.parse_uncompressed(kf, [(0, 0)] * 8, {'w': 0, 'h': 0, 'lfref': [1, 0, -1, -1], 'lfmode': [0, 0]})
            assert h['key'] and h['errres'] and len(vp9cut.split_superframe(kf)) == 1
            o = vp9cut.BW()  # marker, profile 0, not show-existing, non-key, hidden, error resilient, intra-only, sync, refresh
            o.u(2, 2); o.u(0, 2); o.u(0, 1); o.u(1, 1); o.u(0, 1); o.u(1, 1); o.u(1, 1); o.u(0x498342, 24); o.u(0xff, 8)
            o.bits(vp9cut.all_bits(kf[:h['hdr_bytes']])[36:h['hdr_bits']])  # from the frame size on, unchanged
            first = vp9cut.make_superframe([o.bytes() + kf[h['hdr_bytes']:], b'\x88'])
            with av.open(dst, 'w') as out:
                ost = out.add_stream_from_template(st)
                ost.time_base = st.time_base
                for i, (data, pts, dts, dur) in enumerate(pk):
                    q = av.Packet(first if i == 0 else data)
                    q.stream, q.time_base, q.pts, q.dts, q.duration, q.is_keyframe = ost, st.time_base, pts, dts, dur, False
                    out.mux(q)

    kl = os.path.join(d, 'vp9_keyless.webm')
    keyless(made['vp9_errres'][0], kl)
    klmp4 = os.path.join(d, 'vp9_keyless.mp4')
    ffq('-i', kl, '-c', 'copy', '-copyinkf', klmp4)
    same = [md5s(x, dec) == md5s(made['vp9_errres'][0], dec) and len(md5s(x, dec)) == 40 for x in (kl, klmp4)
            for dec in ('vp9', 'libvpx-vp9')]
    nokey = [not any('K' in ln for ln in run([probe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=flags',
                                              '-of', 'csv=p=0', x]).stdout.splitlines()) for x in (kl, klmp4)]
    p, f = report(all(same) and all(nokey), 'vp9_keyless', 0, f'the stream built without a keyframe decodes to the 40 pictures of the '
                  f'encode it was made from, WebM and MP4, vp9 and libvpx-vp9: {same}; no key packet: {nokey}')
    passed, failed = passed + p, failed + f
    made['vp9_keyless'] = (kl, klmp4)
    vec = os.path.join(d, 'vp9_intra_only_vector.webm')
    try:  # the address spikes/vp9/setup.sh fetches from
        import urllib.request
        with urllib.request.urlopen('https://storage.googleapis.com/downloads.webmproject.org/test_data/libvpx/'
                                    'vp90-2-16-intra-only.webm', timeout=15) as u:
            open(vec, 'wb').write(u.read())
        made['vp9_intra_only_vector'] = (vec,)
    except Exception as e:
        print(f'NOTE    vp9_intra_only_vector: not fetched ({type(e).__name__}); the keyframeless stream built here is the case')

    def colours(path, dec):
        r = run([probe, '-v', 'error', '-c:v', dec, '-select_streams', 'v:0', '-show_entries', 'frame=color_space,color_range',
                 '-of', 'csv=p=0', path])
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]

    def pkts(path):
        r = run([probe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=pts_time,flags', '-of', 'csv=p=0', path])
        rows = [ln.split(',') for ln in r.stdout.splitlines() if ln.strip()]
        return [float(x[0]) for x in rows], [i for i, x in enumerate(rows) if 'K' in x[1]]

    def durs(path):  # (pts, duration) per packet as ffprobe prints them, in the stream's time base
        r = run([probe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=pts,duration', '-of', 'csv=p=0', path])
        return [tuple(ln.strip().split(',')[:2]) for ln in r.stdout.splitlines() if ln.strip()]

    # T7 build attempt 3: a WebM whose one duration source is a Video FrameRate (no DefaultDuration, no BlockDuration;
    # as tv_vp90-2-02-size-08x10.webm), made from an own encode by muxing its packets with no duration and adding the
    # element to the head with the tool's own head rewrite; and an MP4 remux (-use_editlist 0) of the no-duration WebM,
    # (PyAV, use_editlist 0) of the own encode's MP4 whose last sample stores 0 (as tv_vp90-2-10-show-existing-frame.mp4)
    nd, frw, frmp4 = (os.path.join(d, x) for x in ('vp9_nodur.webm', 'vp9_framerate.webm', 'vp9_framerate.mp4'))
    for dst in (nd, frw):
        with av.open(made['vp9_nohidden'][0]) as inp, av.open(dst, 'w') as out:
            st = inp.streams.video[0]
            ost = out.add_stream_from_template(st)
            ost.time_base = st.time_base
            for q in inp.demux(st):
                if q.size:
                    q.duration, q.stream = 0, ost
                    out.mux(q)
    fr = struct.pack('>d', 25.0)
    put = vp9tiers.mkv_track(frw, frame_rate=fr)
    with av.open(made['vp9_nohidden'][1]) as inp, av.open(frmp4, 'w', options={'use_editlist': '0'}) as out:
        st = inp.streams.video[0]
        ost = out.add_stream_from_template(st)
        ost.time_base = st.time_base
        qs = [q for q in inp.demux(st) if q.size]
        for i, q in enumerate(qs):
            q.stream = ost
            if i == len(qs) - 1:
                q.duration = 0
            out.mux(q)
    nddur = durs(nd)
    p, f = report(put and vp9tiers.mkv_video_timing(frw) == (None, fr) and vp9tiers.mkv_video_timing(nd) == (None, None)
                  and all(x[1] == 'N/A' for x in nddur) and durs(frw) == [(a, '40') for a, _ in nddur]
                  and vp9tiers.mp4_video_timing(frmp4)[1][-1] == 0, 'vp9_framerate', 0,
                  f'own WebM with FrameRate 25 and no DefaultDuration: head rewritten {put}, Tracks read '
                  f'{vp9tiers.mkv_video_timing(frw)}, packet durations {durs(frw)[:2]}... (the same packets without it: '
                  f'{nddur[:2]}...); MP4 stts last two {vp9tiers.mp4_video_timing(frmp4)[1][-2:]} (must end 0)')
    passed, failed = passed + p, failed + f
    made['vp9_framerate'] = (frw, frmp4)
    seen, control_done, crafted_ctl = set(), False, set()
    for name, paths in made.items():
        for src in paths:
            ext = os.path.splitext(src)[1]
            plan = run([sys.executable, tool, src, '--plan']).stdout
            first = {}
            for ln in plan.splitlines():
                m = re.match(r'PLAN d=(\d+) METHOD: (\w+)', ln)
                if m:
                    first.setdefault(m.group(2), int(m.group(1)))
                    last = int(m.group(1))
            want = {dec: md5s(src, dec) for dec in ('vp9', 'libvpx-vp9')}
            wcol = {dec: colours(src, dec) for dec in want}
            st, _ = pkts(src)
            keyl = name in ('vp9_keyless', 'vp9_intra_only_vector')
            mk = ext in ('.webm', '.mkv')
            sd, sdd = durs(src), vp9tiers.mkv_video_timing(src) if mk else None
            sdl = vp9tiers.mp4_video_timing(src)[1] if ext == '.mp4' else None
            for meth, n in sorted(first.items()) + ([('tier3', 3)] if keyl else []) + [('last', last)]:
                out = os.path.join(d, f'{name}_{n}_cut{ext}')
                r = run([sys.executable, tool, src, str(n), out])
                ok, note = r.returncode == 0 and os.path.exists(out), ''
                if ok:
                    j = json.loads(r.stdout)
                    seen.add(j['method'])
                    got_m = re.search(r'^METHOD: (\w+) \(', r.stderr, re.M)
                    exact = all(md5s(out, dec) == want[dec][n:] and len(want[dec]) > n for dec in want)
                    col = all(colours(out, dec) == wcol[dec][n:] for dec in want)
                    ot, keys = pkts(out)
                    times = len(ot) == len(st) - n and all(abs(a - (b - st[n])) < 0.0011 for a, b in zip(ot, st[n:]))
                    fields = all(k in j for k in ('method', 'reason', 'recoded_frames', 'bytes_added', 'state'))
                    ok = bool(exact and col and times and keys[:1] == [0] and fields and got_m and got_m.group(1) == j['method']
                              and (meth == 'last' or j['method'] == meth) and (not keyl or (j['method'] == 'tier3' and keys == [0])))
                    dnote = ''
                    if mk:  # stored: the Track's DefaultDuration and Video FrameRate; seen: every packet's duration and the end
                        od, odd = durs(out), vp9tiers.mkv_video_timing(out)
                        t0 = int(sd[n][0])
                        dsame = od == [(str(int(a) - t0), b) for a, b in sd[n:]]
                        ok = bool(ok and dsame and odd == sdd and (sdd == (None, None)) == (od[0][1] == 'N/A'))
                        dnote = (f', DefaultDuration/FrameRate {odd} (source {sdd}), packet durations and end equal {dsame} '
                                 f'(last {"+".join(od[-1])}, source {"+".join(sd[-1])} less {t0})')
                    else:  # MP4, stored: every sample's stts delta from N, the last one included (own stts read)
                        odl = vp9tiers.mp4_video_timing(out)[1]
                        ok = bool(ok and odl == sdl[n:])
                        dnote = f', stts deltas equal the source\'s from N {odl == sdl[n:]} (last {odl[-1:]}, source {sdl[-1]})'
                        if name == 'vp9_framerate' and meth == 'last' and ok:  # the in-place route, forced on a copy
                            cp = out + '.patch.mp4'
                            shutil.copy(out, cp)
                            got = vp9tiers.mp4_last_delta(cp, sdl[-1] + 7, len(odl))
                            pok = got == (sdl[-1] + 7, 'stts patched') and vp9tiers.mp4_video_timing(cp)[1] == odl[:-1] + [sdl[-1] + 7] \
                                and os.path.getsize(cp) == os.path.getsize(out) and md5s(cp, 'vp9') == md5s(out, 'vp9')
                            p, f = report(pok, name + ext, n, f'stts last delta rewritten in place to source+7: {got}, size and '
                                                              f'frames unchanged: {pok}')
                            passed, failed = passed + p, failed + f
                    note = (f'{j["method"]}: frames exact in vp9 and libvpx-vp9 {exact} ({len(want["vp9"]) - n}), colour per frame '
                            f'equal {col} ({wcol["vp9"][n]}), times {times}, key packets {keys}, re-coded {j["recoded_frames"]}, '
                            f'+{j["bytes_added"]} bytes' + dnote)
                else:
                    note = f'no output: {r.stderr.strip()[-200:]}'
                p, f = report(ok, name + ext, n, note)
                passed, failed = passed + p, failed + f
                if ok and j['method'] == 'tier1' and not control_done and name != 'vp9_errres':
                    control_done = True
                    ctl = os.path.join(d, f'{name}_{n}_ctl{ext}')
                    r = subprocess.run([sys.executable, tool, src, str(n), ctl], capture_output=True, text=True,
                                       env=dict(ENV, VP9CUT_NO_STATE='1'))
                    differs = [r.returncode != 0 or md5s(ctl, dec) != want[dec][n:] for dec in want]
                    p, f = report(all(differs), name + ext, n, f'negative control, state frames left out: differs or fails in '
                                                                 f'vp9 and libvpx-vp9 {differs} (must be both)')
                    passed, failed = passed + p, failed + f
                if ok and j['method'] in ('crafted', 'crafted2') and j['method'] not in crafted_ctl:
                    crafted_ctl.add(j['method'])  # the same switch: state frames out and a zero vector field in the crafted frame
                    ctl = os.path.join(d, f'{name}_{n}_zctl{ext}')
                    r = subprocess.run([sys.executable, tool, src, str(n), ctl], capture_output=True, text=True,
                                       env=dict(ENV, VP9CUT_NO_STATE='1'))
                    zj = json.loads(r.stdout) if r.returncode == 0 else {}
                    differs = [r.returncode != 0 or md5s(ctl, dec) != want[dec][n:] for dec in want]
                    zok = all(differs) and (r.returncode != 0 or ((zj.get('crafted') or {}).get('zero_vectors') is True
                                                                  and zj['method'] == j['method']))
                    p, f = report(zok, name + ext, n, f'negative control of {j["method"]} (VP9CUT_NO_STATE=1: zero vector field in the '
                                                      f'crafted frame, state frames out): differs or fails in vp9 and libvpx-vp9 '
                                                      f'{differs} (must be both), crafted {zj.get("crafted")}')
                    passed, failed = passed + p, failed + f
    # compound refusal reached: the frames the plan sends past the crafted methods for a compound block, counted with the
    # tool's own parse (stat 5 of the crafted re-code, compound not refused); the cuts through the first such N, exact
    cw, cm = made['vp9_compound']
    with av.open(cw) as inp:
        cpk = [bytes(q) for q in inp.demux(inp.streams.video[0]) if q.size]
    Wc = vp9tiers.Window(cpk, 0, False)
    Hc, prev, comp = vp9tile.headers(Wc.frames), None, {}
    for i, h in enumerate(Hc):
        if h['existing']:
            continue
        if h['key']:
            prev = [vp9tile.INTRA_MI] * (((h['w'] + 7) >> 3) * ((h['h'] + 7) >> 3))
            continue
        fr = vp9tile.Frame(Wc.frames[i], h, prev, craft=True)
        prev, comp[i] = fr.grid, fr.stats[5]
    plan = run([sys.executable, tool, cw, '--plan']).stdout
    refused = []
    for ln in plan.splitlines():
        m = re.match(r'PLAN d=(\d+) METHOD: (\w+) .*crafted not at N: the tile parse refuses it: compound', ln)
        if m:
            refused.append((int(m.group(1)), m.group(2)))
    hit = [(n, meth) for n, meth in refused if comp.get(Wc.shown_n[n], 0) > 0]
    tested = []
    for n, meth in hit[:1] + [x for x in hit if x[1] == 'tier3'][:1]:
        mm = n + 1
        if meth == 'crafted2':  # every frame from N to before the crafted m was refused for a compound block too
            mm = int(re.search(r'start at d=(\d+)', [ln for ln in plan.splitlines() if ln.startswith(f'PLAN d={n} ')][0]).group(1))
        between = [comp.get(Wc.shown_n[k], 0) for k in range(n, mm)]
        for src in (cw, cm):
            ext = os.path.splitext(src)[1]
            out = os.path.join(d, f'vp9_compound_{n}_ref{ext}')
            r = run([sys.executable, tool, src, str(n), out])
            j = json.loads(r.stdout) if r.returncode == 0 else {}
            exact = r.returncode == 0 and all(md5s(out, dec) == md5s(src, dec)[n:] for dec in ('vp9', 'libvpx-vp9'))
            tested.append(bool(exact and j.get('method') == meth and all(b > 0 for b in between)
                               and (meth != 'crafted2' or j['crafted']['compound_blocks'] == 0)))
            p, f = report(tested[-1], 'vp9_compound' + ext, n, f'compound refusal: compound blocks at N..m-1 {between}, METHOD '
                                                                f'{j.get("method")} (plan {meth}), crafted at d={(j.get("crafted") or {}).get("frame_d")}, '
                                                                f'exact in vp9 and libvpx-vp9 {exact}')
            passed, failed = passed + p, failed + f
    p, f = report(len(hit) >= 3 and len(tested) >= 2 and all(tested), 'vp9_compound', 0,
                  f'frames whose crafted start the plan refuses for a compound block: {len(refused)}, of them with compound blocks '
                  f'by the parse: {len(hit)} (at least 3), frames with compound blocks {sum(1 for v in comp.values() if v)} of '
                  f'{len(comp)} decoded non-key frames; cuts through them exact {tested}')
    passed, failed = passed + p, failed + f
    src = made['vp9_nohidden'][0]
    out = os.path.join(d, 'vp9_refused.webm')
    r = run([sys.executable, tool, src, '40', out])
    p, f = report(r.returncode == 3 and not os.path.exists(out) and 'REFUSED: N outside the stream' in r.stderr, 'vp9_nohidden.webm', 40,
                  f'N past the end: exit {r.returncode}, no file, {r.stderr.strip()[-60:]!r}')
    passed, failed = passed + p, failed + f
    # display size and colour tags of the container: a 16:11 copy of the bt709 source, as WebM, Matroska and MP4
    def tags(path):
        r = run([probe, '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                 'stream=width,height,sample_aspect_ratio,display_aspect_ratio,color_range,color_space,color_transfer,color_primaries',
                 '-of', 'csv=p=0', path])
        return r.stdout.strip()

    for ext in ('.webm', '.mkv', '.mp4'):
        src = os.path.join(d, 'vp9_aspect' + ext)
        ffq('-i', made['vp9_altref_bt709'][0], '-c', 'copy', '-aspect', '16:11', '-color_primaries', 'bt709', '-color_trc', 'bt709',
            '-colorspace', 'bt709', '-color_range', 'tv', src)
        out = os.path.join(d, 'vp9_aspect_cut' + ext)
        r = run([sys.executable, tool, src, '3', out])
        a, b = tags(src), tags(out) if r.returncode == 0 else 'no output'
        ok = r.returncode == 0 and a == b and 'N/A' not in a and md5s(out, 'vp9') == md5s(src, 'vp9')[3:]
        # a seek must still land (the Matroska head is rewritten in place for the display size)
        sk = run([FF, '-v', 'error', '-ss', '1.2', '-i', out, '-frames:v', '1', '-f', 'framemd5', '-']) if ok else None
        ok = bool(ok and sk.returncode == 0 and not sk.stderr.strip() and md5s(src, 'vp9')[33] in sk.stdout)
        p, f = report(ok, 'vp9_aspect' + ext, 3, f'display size and colour tags as ffprobe reports them: source {a} / cut {b}; '
                                                  f'frames exact and a seek to 1.2 s gives display frame 33 of the source: {ok}')
        passed, failed = passed + p, failed + f
    need = {'copy', 'tier1', 'tier3', 'crafted', 'crafted2'}
    p, f = report(need <= seen and control_done and crafted_ctl == {'crafted', 'crafted2'}, 'vp9 methods', 0,
                  f'methods produced: {sorted(seen)} (copy, tier1, crafted, crafted2 and tier3 required; tier2 when the encoder '
                  f'gives one), control run {control_done}, crafted controls {sorted(crafted_ctl)}')
    return passed + p, failed + f


def case_av1(d):
    """T8 AV1 mode (tool/av1tiers.py; docs/design/av1-exact-start.md). Sources are own SVT-AV1 encodes (libsvtav1 in
    the ffmpeg under test), 8-bit bt709-tagged in WebM, MP4 and MKV, and 10-bit 4:2:0 in MP4. Per cut: every frame from
    N equal to the source's decode (md5) in libdav1d, and in libaom's decoder too when the helper (AV1CUT_HELPER, the
    patched aomdec; it decodes like stock aomdec) is found (a line says so when it is not); frame count equal; packet
    times equal to the source's from N shifted to 0; every packet marked key starts with a shown key frame and holds a
    sequence header before its first frame header (own OBU parse); MP4: every stts delta from N equal to the source's,
    the last included; Matroska: DefaultDuration and FrameRate as the source's (own Tracks reader); METHOD line tier
    and lossless count equal to the JSON's. Without the helper every non-key cut must be tier 3. Cut points: a
    show_existing_frame one, a show_frame one, a key frame (copy), the last frame. Extra sources: an MP4 whose last
    sample stores 0, a WebM with Video FrameRate and no DefaultDuration. Negative controls: the source's packets from N
    alone must differ (shows the comparison can fail); with the helper, a tier 1 cut with AV1CUT_NO_STATE=1 must differ
    or fail (skipped with a line when there is no helper or no tier 1 cut). Tier 1 source: av1_t1 (SVT-AV1 with
    enable-mfmv=0) in MP4 and WebM: with the helper its tier 1 cuts (show_frame and show_existing_frame) and a forced
    tier 2 cut (AV1CUT_FORCE_TIER=2) must be exact in both decoders; without it the plan must say
    smaller-with-helper=yes at display frame 1."""
    passed = failed = 0
    probe = os.path.join(os.path.dirname(FF), 'ffprobe')
    probe = probe if os.path.exists(probe) else (shutil.which('ffprobe') or 'ffprobe')
    tool = os.path.join(TOOL, 'av1tiers.py')
    sys.path.insert(0, TOOL)
    import av1obu, vp9tiers
    helper = os.environ.get('AV1CUT_HELPER')
    helper = helper if helper and os.access(helper, os.X_OK) else None
    if helper is None:
        print('NOTE    av1: no helper (AV1CUT_HELPER unset or not executable): libdav1d only, tier 1/2 and the '
              'state control skipped; tier 3 must serve every non-key cut')
    enc = ['-c:v', 'libsvtav1', '-preset', '8', '-g', '16', '-svtav1-params', 'lp=1']
    made = {}
    webm = os.path.join(d, 'av1_svt.webm')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', '-frames:v', '30', *enc, '-pix_fmt', 'yuv420p', '-colorspace', 'bt709',
        '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv', webm)
    mp4, mkv = os.path.join(d, 'av1_svt.mp4'), os.path.join(d, 'av1_svt.mkv')
    ffq('-i', webm, '-c', 'copy', mp4)
    ffq('-i', webm, '-c', 'copy', mkv)
    made['av1_svt'] = (webm, mp4, mkv)
    w10 = os.path.join(d, 'av1_10bit.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', '-frames:v', '20', *enc, '-pix_fmt', 'yuv420p10le', w10)
    made['av1_10bit'] = (w10,)
    # a source tier 1 can start on: SVT-AV1 with motion field projection off (use_ref_frame_mvs = 0)
    t1w, t1m = os.path.join(d, 'av1_t1.webm'), os.path.join(d, 'av1_t1.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', '-frames:v', '30', '-c:v', 'libsvtav1', '-preset', '8', '-g', '16',
        '-svtav1-params', 'lp=1:enable-mfmv=0', '-pix_fmt', 'yuv420p', t1w)
    ffq('-i', t1w, '-c', 'copy', t1m)
    made['av1_t1'] = (t1m, t1w)
    # an MP4 whose last sample stores stts delta 0 (PyAV, use_editlist 0), and a WebM whose one duration source is a
    # Video FrameRate (packets muxed without duration, the element put in by the VP9 mode's head rewrite)
    l0, frw = os.path.join(d, 'av1_last0.mp4'), os.path.join(d, 'av1_framerate.webm')
    with av.open(mp4) as inp, av.open(l0, 'w', options={'use_editlist': '0'}) as out:
        st = inp.streams.video[0]
        ost = out.add_stream_from_template(st, opaque=True)
        ost.time_base = st.time_base
        qs = [q for q in inp.demux(st) if q.size]
        for i, q in enumerate(qs):
            q.stream = ost
            if i == len(qs) - 1:
                q.duration = 0
            out.mux(q)
    with av.open(webm) as inp, av.open(frw, 'w') as out:
        st = inp.streams.video[0]
        ost = out.add_stream_from_template(st, opaque=True)
        ost.time_base = st.time_base
        for q in inp.demux(st):
            if q.size:
                q.duration, q.stream = 0, ost
                out.mux(q)
    put = vp9tiers.mkv_track(frw, frame_rate=struct.pack('>d', 25.0))
    p, f = report(put and vp9tiers.mkv_video_timing(frw) == (None, struct.pack('>d', 25.0))
                  and vp9tiers.mp4_video_timing(l0)[1][-1] == 0, 'av1 sources', 0,
                  f'WebM FrameRate 25 without DefaultDuration {vp9tiers.mkv_video_timing(frw)}; MP4 last stts '
                  f'{vp9tiers.mp4_video_timing(l0)[1][-2:]} (must end 0)')
    passed, failed = passed + p, failed + f
    made['av1_last0'], made['av1_framerate'] = (l0,), (frw,)

    def md5s(path):
        return frame_md5s(path, pre=('-c:v', 'libdav1d'))

    def aom_frames(path, pix):
        """Per-frame md5 of libaom's decode (the helper binary) of path's video, via an ffmpeg -c copy .obu remux."""
        ob = path + '.obu'
        ffq('-i', path, '-map', '0:v:0', '-c', 'copy', '-f', 'obu', ob)
        yv = path + '.aom.yuv'
        r = run([helper, '--rawvideo', '-o', yv, ob])
        if r.returncode or not os.path.exists(yv):
            return None
        fs = 320 * 240 * 3 // 2 * (2 if pix == 'yuv420p10le' else 1)
        b = open(yv, 'rb').read()
        return [hashlib.md5(b[i:i + fs]).hexdigest() for i in range(0, len(b), fs)]

    def raw_frames(path, pix):
        r = subprocess.run([FF, '-v', 'error', '-c:v', 'libdav1d', '-i', path, '-f', 'rawvideo', '-pix_fmt', pix, '-'],
                           capture_output=True)
        fs = 320 * 240 * 3 // 2 * (2 if pix == 'yuv420p10le' else 1)
        return [hashlib.md5(r.stdout[i:i + fs]).hexdigest() for i in range(0, len(r.stdout), fs)]

    def pkts(path):
        """(pts, duration, key) per packet and the count of key packets that break the sync rule (own OBU parse)."""
        rows, bad = [], 0
        with av.open(path) as inp:
            st = inp.streams.video[0]
            for q in inp.demux(st):
                if not q.size:
                    continue
                rows.append((q.pts, q.duration, q.is_keyframe))
                if q.is_keyframe:
                    seq_seen, ok = False, False
                    for t, e, pl in av1obu.obus(bytes(q)):
                        if t == av1obu.OBU_SEQ:
                            seq_seen = True
                        elif t in (av1obu.OBU_FRAME, av1obu.OBU_FRAME_HEADER):
                            ok = seq_seen and (pl[0] >> 4) == 0b0001  # show_existing 0, KEY_FRAME, show_frame 1
                            break
                    bad += not ok
        return rows, bad

    tool_secs = 0.0
    seen, control_done = set(), False
    for name, paths in made.items():
        for src in paths:
            ext = os.path.splitext(src)[1]
            plan = run([sys.executable, tool, src, '--plan']).stdout
            picks = {}
            for ln in plan.splitlines():
                m = re.match(r'PLAN d=(\d+) tier=(\S+) shown-by=(\S+)', ln)
                if m:
                    k = 'copy' if m.group(2) == 'copy' else f'tier{m.group(2)}:{m.group(3)}'
                    if int(m.group(1)) > 0:
                        picks.setdefault(k, int(m.group(1)))
                    last = int(m.group(1))
            if name in ('av1_last0', 'av1_framerate') or (name == 'av1_10bit' and not helper):
                picks = {k: v for k, v in picks.items() if k.startswith('tier3:show_frame')}
            picks['last'] = last
            want = md5s(src)
            pix = 'yuv420p10le' if name == 'av1_10bit' else 'yuv420p'
            wraw = raw_frames(src, pix) if helper else None
            sp, _ = pkts(src)
            mk = ext in ('.webm', '.mkv')
            stime = vp9tiers.mkv_video_timing(src) if mk else vp9tiers.mp4_video_timing(src)[1]
            for meth, n in sorted(picks.items(), key=lambda kv: kv[1]):
                out = os.path.join(d, f'{name}_{n}_cut{ext}')
                t0 = time.time()
                r = run([sys.executable, tool, src, str(n), out])
                tool_secs += time.time() - t0
                ok, note = r.returncode == 0 and os.path.exists(out), ''
                if ok:
                    j = json.loads(r.stdout)
                    seen.add(str(j['tier']))
                    ml = re.search(r'^METHOD (.*)$', r.stderr, re.M)
                    mline = ml.group(1) if ml else ''
                    mt = re.search(r'tier=(\w+)', mline)
                    mlo = re.search(r'lossless=(\d+)', mline)
                    mline_ok = (j['tier'] == 'copy' and mline.startswith('av1-copy')) or (
                        mt and mlo and mt.group(1) == str(j['tier']) and int(mlo.group(1)) == j['lossless_frames']
                        and f'helper={"yes" if j["helper"] else "no"}' in mline)
                    got = md5s(out)
                    exact = got == want[n:] and len(want) > n
                    aom = None
                    if helper:
                        aom = aom_frames(out, pix) == wraw[n:]
                    op, obad = pkts(out)
                    times = [x[0] for x in op] == [x[0] - sp[n][0] for x in sp[n:]] and op[0][2]
                    if mk:
                        otime = vp9tiers.mkv_video_timing(out)
                        tsame = otime == stime and [x[1] for x in op] == [x[1] for x in sp[n:]]
                    else:
                        otime = vp9tiers.mp4_video_timing(out)[1]
                        tsame = otime == stime[n:]
                    t3 = helper or j['tier'] in ('copy', 3)
                    fields = all(k in j for k in ('tier', 'lossless_frames', 'to', 'recoded_frames', 'helper',
                                                  'bytes_added', 'seconds', 'no_state_frames'))
                    ok = bool(exact and aom is not False and times and tsame and obad == 0 and mline_ok and t3 and fields)
                    note = (f'{meth} -> tier {j["tier"]} lossless {j["lossless_frames"]} to={j["to"]}: libdav1d exact {exact} '
                            f'({len(want) - n}), libaom {"n/a" if aom is None else aom}, times {times}, '
                            f'{"DefaultDuration/FrameRate" if mk else "stts from N"} equal {tsame} '
                            f'({otime if mk else otime[-1:]}), key packets breaking the sync rule {obad}, METHOD ok '
                            f'{bool(mline_ok)}, +{j["bytes_added"]} bytes, {j["seconds"]} s')
                    if helper and j['tier'] == 1 and not control_done:
                        control_done = True
                        ctl = os.path.join(d, f'{name}_{n}_ctl{ext}')
                        rc = subprocess.run([sys.executable, tool, src, str(n), ctl], capture_output=True, text=True,
                                            env=dict(ENV, AV1CUT_NO_STATE='1'))
                        jc = json.loads(rc.stdout) if rc.returncode == 0 else {}
                        differs = rc.returncode != 0 or md5s(ctl) != want[n:]
                        p, f = report(differs and (rc.returncode != 0 or jc.get('no_state_frames')), name + ext, n,
                                      f'negative control AV1CUT_NO_STATE=1 on the tier 1 cut: differs or fails {differs}, '
                                      f'JSON no_state_frames {jc.get("no_state_frames")}')
                        passed, failed = passed + p, failed + f
                else:
                    note = f'{meth}: no output: {r.stderr.strip()[-200:]}'
                p, f = report(ok, name + ext, n, note)
                passed, failed = passed + p, failed + f
    # without the helper the plan says where tier 1 or 2 would have been smaller
    env_nh = {k: v for k, v in ENV.items() if k != 'AV1CUT_HELPER'}
    pl = subprocess.run([sys.executable, tool, made['av1_t1'][0], '--plan'], capture_output=True, text=True, env=env_nh).stdout
    m1 = re.search(r'^PLAN d=1 tier=(\S+) .*smaller-with-helper=(\S+)', pl, re.M)
    p, f = report(bool(m1) and m1.groups() == ('3', 'yes'), 'av1_t1.mp4', 1,
                  f'no helper: plan at display frame 1 {m1.groups() if m1 else None} (must be tier 3, smaller-with-helper=yes)')
    passed, failed = passed + p, failed + f
    if helper:
        src, n = made['av1_t1'][0], 1
        out = os.path.join(d, 'av1_t1_forced2.mp4')
        r = subprocess.run([sys.executable, tool, src, str(n), out, '--allow-apple-unplayable'], capture_output=True,
                           text=True, env=dict(ENV, AV1CUT_FORCE_TIER='2'))
        j = json.loads(r.stdout) if r.returncode == 0 else {}
        ex = r.returncode == 0 and md5s(out) == md5s(src)[n:]
        aom = r.returncode == 0 and aom_frames(out, 'yuv420p') == raw_frames(src, 'yuv420p')[n:]
        p, f = report(ex and aom and j.get('tier') == 2 and j.get('recoded_frames', 0) > 0, 'av1_t1.mp4', n,
                      f'AV1CUT_FORCE_TIER=2: tier {j.get("tier")} lossless {j.get("lossless_frames")} to={j.get("to")} '
                      f'recoded {j.get("recoded_frames")}, libdav1d exact {ex}, libaom exact {aom}')
        passed, failed = passed + p, failed + f
        seen.add('2')
        # 13.6: a hidden-frame cut whose samples stay within 8 frames keeps its method in MP4 (av1_t1 at 1: 2 stand-ins)
        out = os.path.join(d, 'av1_t1_apple_under.mp4')
        r = subprocess.run([sys.executable, tool, src, str(n), out], capture_output=True, text=True, env=ENV)
        j = json.loads(r.stdout) if r.returncode == 0 else {}
        ex = r.returncode == 0 and md5s(out) == md5s(src)[n:]
        p, f = report(ex and j.get('tier') == 1 and j.get('apple_fallback') is False and 0 < j.get('max_frames_per_sample', 99) <= 8,
                      'av1 apple under', n, f'MP4 default: tier {j.get("tier")}, frames per sample max '
                      f'{j.get("max_frames_per_sample")} (8 or fewer: no fallback), apple_fallback {j.get("apple_fallback")}, '
                      f'libdav1d exact {ex}')
        passed, failed = passed + p, failed + f
    else:
        print('SKIP    av1 tier 2 (forced) and tier 1 cuts: no helper (set AV1CUT_HELPER to the patched aomdec, docs/CHECKS.md)')
        print('SKIP    av1 apple limit (MP4 fallback / --allow-apple-unplayable): no helper, so no hidden-frame cut')
    if helper:
        p, f = report('1' in seen, 'av1 methods', 0, f'tiers produced with the helper: {sorted(seen)} (tier 1 required)')
        passed, failed = passed + p, failed + f
    # comparison control: the source's packets from a non-key frame on, copied alone, must not give the source's frames
    src, n = made['av1_svt'][1], 5
    raw = os.path.join(d, 'av1_rawcopy.mp4')
    with av.open(src) as inp, av.open(raw, 'w') as out:
        st = inp.streams.video[0]
        ost = out.add_stream_from_template(st, opaque=True)
        ost.time_base = st.time_base
        for i, q in enumerate(x for x in inp.demux(st) if x.size):
            if i >= n:
                q.stream = ost
                out.mux(q)
    got, want = md5s(raw), md5s(src)[n:]
    p, f = report(got != want, 'av1 raw copy control', n, f'the packets from N alone: {sum(a == b for a, b in zip(got, want))} '
                                                          f'of {len(want)} frames equal, {len(got)} decoded (must differ)')
    passed, failed = passed + p, failed + f
    if helper and not control_done:
        print('NOTE    av1: the helper is there but no cut of the set was tier 1, so the state control did not run')
    elif not helper:
        print('SKIP    av1 tier 1 / negative state control: no helper')
    # refusal: N past the end
    out = os.path.join(d, 'av1_refused.mp4')
    r = run([sys.executable, tool, made['av1_svt'][1], '30', out])
    p, f = report(r.returncode == 3 and not os.path.exists(out) and 'REFUSED: N outside the stream' in r.stderr, 'av1_svt.mp4', 30,
                  f'N past the end: exit {r.returncode}, no file')
    passed, failed = passed + p, failed + f
    print(f'NOTE    av1: tool time over the cuts {tool_secs:.1f} s; tiers produced {sorted(seen)}')
    return passed, failed


def av1_apple(d, tool, srcs, n, md5s):
    """Version 13.6, the Apple limit (AVFoundation decodes at most 8 frames per AV1 MP4 sample): on case_av1_inter's
    source (MP4, and a WebM copy) at display frame n, the plan's first inter point (13 lossless frames; needs the
    helper build). MP4 by default: METHOD apple-fallback=yes and tier 3, JSON apple_fallback
    with the hidden-frame method it replaced, a 'NOTE: Apple limit' line naming --allow-apple-unplayable, every sample
    at most 8 frames (own OBU count: OBU_FRAME + OBU_FRAME_HEADER), exact in libdav1d; --plan gives tier 3 with
    apple-fallback=yes at n. MP4 with --allow-apple-unplayable: the hidden-frame method, a sample over 8 frames, a
    WARNING, METHOD apple-unplayable=yes, exact. WebM: the hidden-frame method with and without the flag, the two
    outputs byte-identical, no apple_fallback."""
    passed = failed = 0
    import av1obu

    def frames_per_sample(path):
        with av.open(path) as inp:
            return [sum(1 for t, e, p in av1obu.obus(bytes(q)) if t in (av1obu.OBU_FRAME, av1obu.OBU_FRAME_HEADER))
                    for q in inp.demux(inp.streams.video[0]) if q.size]

    def go(src, out, *extra):
        r = subprocess.run([sys.executable, tool, src, str(n), out, *extra], capture_output=True, text=True, env=ENV)
        return r, (json.loads(r.stdout) if r.returncode == 0 else {})
    mp4, webm = srcs
    want = md5s(mp4)[n:]
    o1 = os.path.join(d, 'av1_apple_default.mp4')
    r, j = go(mp4, o1)
    fs = frames_per_sample(o1) if r.returncode == 0 else [99]
    ml = next((l for l in r.stderr.splitlines() if l.startswith('METHOD')), '')
    note = next((l for l in r.stderr.splitlines() if l.startswith('NOTE: Apple limit')), '')
    ex = r.returncode == 0 and md5s(o1) == want
    frm = j.get('apple_fallback_from') or {}
    ok = (ex and max(fs) <= 8 and j.get('tier') == 3 and j.get('apple_fallback') is True and ' apple-fallback=yes' in ml
          and frm.get('method') in ('tier1', 'tier2', 'inter') and frm.get('max_frames_per_sample', 0) > 8
          and j.get('max_frames_per_sample') == max(fs) and '--allow-apple-unplayable' in note)
    p, f = report(ok, 'av1 apple mp4', n, f'default: {ml[7:]}; replaced {frm}; frames per sample max {max(fs)} '
                  f'(JSON {j.get("max_frames_per_sample")}); NOTE names the flag {"--allow-apple-unplayable" in note}; '
                  f'libdav1d exact {ex}')
    passed, failed = passed + p, failed + f
    pl = subprocess.run([sys.executable, tool, mp4, '--plan'], capture_output=True, text=True, env=ENV).stdout
    m = re.search(r'^PLAN d=%d tier=(\S+) .*' % n, pl, re.M)
    plf = subprocess.run([sys.executable, tool, mp4, '--plan', '--allow-apple-unplayable'], capture_output=True, text=True,
                         env=ENV).stdout
    mf = re.search(r'^PLAN d=%d tier=(\S+) .*' % n, plf, re.M)
    ok = bool(m and mf) and m.group(1) == '3' and 'apple-fallback=yes' in m.group(0) and mf.group(1) != '3' \
        and 'apple-unplayable=yes' in mf.group(0)
    p, f = report(ok, 'av1 apple plan', n, f'--plan: {m.group(0) if m else None}; with the flag: {mf.group(0) if mf else None}')
    passed, failed = passed + p, failed + f
    o2 = os.path.join(d, 'av1_apple_flag.mp4')
    r, j = go(mp4, o2, '--allow-apple-unplayable')
    fs = frames_per_sample(o2) if r.returncode == 0 else [0]
    ml = next((l for l in r.stderr.splitlines() if l.startswith('METHOD')), '')
    warn = any(l.startswith('WARNING: --allow-apple-unplayable') for l in r.stderr.splitlines())
    ex = r.returncode == 0 and md5s(o2) == want
    ok = (ex and max(fs) > 8 and j.get('tier') in (1, 2, 'inter') and j.get('apple_unplayable') is True
          and not j.get('apple_fallback') and warn and ' apple-unplayable=yes' in ml)
    p, f = report(ok, 'av1 apple mp4 flag', n, f'--allow-apple-unplayable: {ml[7:]}; frames per sample max {max(fs)}; '
                  f'WARNING {warn}; libdav1d exact {ex}')
    passed, failed = passed + p, failed + f
    o3, o4 = os.path.join(d, 'av1_apple_default.webm'), os.path.join(d, 'av1_apple_flag.webm')
    r3, j3 = go(webm, o3)
    r4, j4 = go(webm, o4, '--allow-apple-unplayable')
    # FFmpeg's Matroska muxer writes a random TrackUID (EBML 73C5, and TagTrackUID 63C5) per run: masked
    uid = lambda b: re.sub(rb'([\x73\x63]\xc5\x88).{8}', rb'\1' + b'\0' * 8, b, flags=re.S)
    same = r3.returncode == r4.returncode == 0 and uid(open(o3, 'rb').read()) == uid(open(o4, 'rb').read())
    ok = same and j3.get('tier') in (1, 2, 'inter') and not j3.get('apple_fallback') and not j3.get('apple_unplayable') \
        and not any(l.startswith(('NOTE: Apple', 'WARNING: --allow')) for l in r3.stderr.splitlines())
    p, f = report(ok, 'av1 apple webm', n, f'WebM: tier {j3.get("tier")} with and without the flag, byte-identical but the TrackUIDs {same}, '
                  f'apple_fallback {j3.get("apple_fallback")}, frames per sample max {j3.get("max_frames_per_sample")}')
    return passed + p, failed + f


def case_av1_inter(d):
    """T8 inter-build: the hidden-inter method (tool/av1inter.py) and the N = next key frame - 1 fix. Needs the helper
    build of tool/av1helper/build.sh (aomdec with RP_MVS, aomenc with IDR_FIELD beside it or AV1CUT_AOMENC); without
    it one SKIP line. Source: own SVT-AV1 encode (320x240, 40 frames, key frame every 20, motion field projection
    on), MP4. Cuts: the first display frame the plan gives to the inter method; N = 19 (next key frame - 1) and N = 38
    (last - 1) forced to tier 1 and to the inter method (AV1CUT_FORCE_TIER; tier 1 is not allowed at 38 on this
    source, so there the plan's pick is taken and only exactness is asked). Each: METHOD tier as asked, every frame
    from N equal to the source's in libdav1d and libaom (the helper as decoder), frame count equal, every packet
    flagged key (PyAV: stss and ffmpeg's own key test) starts with a sequence header and a shown key frame (own
    parse). Negative control: the inter cut with AV1CUT_NO_STATE=1 (grey stand-ins, zero vectors) must differ."""
    passed = failed = 0
    sys.path.insert(0, TOOL)
    import av1obu
    # (T, attempt 2) the tool's check before muxing, helper-free: one shown frame per temporal unit, else UnitError
    # (a tool error, not a Refuse); units built here: a shown frame, a hidden frame + a show_existing_frame header,
    # two shown frames, and a unit that does not parse as OBUs
    import av1tiers as T1
    shown_f = av1obu.obu(av1obu.OBU_FRAME, bytes([0x30, 0]))  # inter frame, show_frame = 1
    hidden_f = av1obu.obu(av1obu.OBU_FRAME, bytes([0x20, 0]))  # inter frame, show_frame = 0
    sef = av1obu.obu(av1obu.OBU_FRAME_HEADER, bytes([0xe8]))  # show_existing_frame = 1, slot 6
    res = []
    for b, want in ((shown_f, True), (hidden_f + sef, True), (shown_f + sef, False), (hidden_f, False),
                    (shown_f + b'\x80', False), (shown_f + b'\x32\x05', False)):
        try:
            T1.check_unit(0, b)
            res.append(want)
        except T1.UnitError:
            res.append(not want)
    p_, f_ = report(all(res), 'av1 unit check', 0, f'one shown frame per unit, else UnitError: {res}')
    passed, failed = passed + p_, failed + f_
    helper = os.environ.get('AV1CUT_HELPER')
    helper = helper if helper and os.access(helper, os.X_OK) else None
    aomenc = os.environ.get('AV1CUT_AOMENC') or (helper and os.path.join(os.path.dirname(helper), 'aomenc'))
    if not helper or not aomenc or not os.access(aomenc, os.X_OK) or b'IDR_FIELD' not in open(aomenc, 'rb').read() \
            or b'RP_MVS' not in open(helper, 'rb').read():
        print('SKIP    av1 inter: no helper build with the hidden-inter patches (tool/av1helper/build.sh; AV1CUT_HELPER)')
        return passed, failed
    tool = os.path.join(TOOL, 'av1tiers.py')
    src = os.path.join(d, 'av1_inter.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', '-frames:v', '40', '-c:v', 'libsvtav1', '-preset', '8', '-g', '20',
        '-svtav1-params', 'lp=1:enable-mfmv=1', '-pix_fmt', 'yuv420p', src)
    fs = 320 * 240 * 3 // 2

    def dav(p):
        r = subprocess.run([FF, '-v', 'error', '-c:v', 'libdav1d', '-i', p, '-f', 'rawvideo', '-pix_fmt', 'yuv420p', '-'],
                           capture_output=True)
        return [hashlib.md5(r.stdout[i:i + fs]).hexdigest() for i in range(0, len(r.stdout), fs)]

    def aom(p):
        ob = p + '.obu'
        ffq('-i', p, '-map', '0:v:0', '-c', 'copy', '-f', 'obu', ob)
        r = subprocess.run([helper, '--rawvideo', '-o', '-', ob], capture_output=True)
        return [hashlib.md5(r.stdout[i:i + fs]).hexdigest() for i in range(0, len(r.stdout), fs)]

    def sync_bad(p):
        bad = 0
        with av.open(p) as inp:
            for q in inp.demux(inp.streams.video[0]):
                if not q.size or not q.is_keyframe:
                    continue
                seq, good = False, False
                for t, e, pl in av1obu.obus(bytes(q)):
                    if t == av1obu.OBU_SEQ:
                        seq = True
                    if t in (av1obu.OBU_FRAME, av1obu.OBU_FRAME_HEADER):
                        good = seq and (pl[0] >> 4) == 0b0001
                        break
                bad += not good
        return bad
    ref = dav(src)
    plan = run([sys.executable, tool, src, '--plan', '--allow-apple-unplayable'], timeout=600)
    pts = [int(m) for m in re.findall(r'PLAN d=(\d+) tier=inter', plan.stdout)]
    p_, f_ = report(bool(pts), 'av1 inter plan', pts[0] if pts else 0,
                    f'display frames the plan gives to the inter method: {len(pts)} ({pts[:6]}); '
                    + (plan.stdout.strip().splitlines() or [''])[-1])
    passed, failed = passed + p_, failed + f_
    if pts:
        wsrc = os.path.join(d, 'av1_inter.webm')
        ffq('-i', src, '-c', 'copy', wsrc)
        p_, f_ = av1_apple(d, tool, (src, wsrc), pts[0], dav)
        passed, failed = passed + p_, failed + f_
    cuts = ([(pts[0], None, 'inter')] if pts else []) + [(19, '1', '1'), (19, 'inter', 'inter'), (38, '1', None),
                                                         (38, 'inter', 'inter')]
    for n, force, want in cuts:
        out = os.path.join(d, f'av1_inter_{n}_{force}.mp4')
        env = dict(ENV, AV1CUT_FORCE_TIER=force) if force else ENV
        # MP4: N = 19 (next key frame - 1) writes no stand-ins, so it keeps its method without the flag (13.6)
        flag = [] if n == 19 else ['--allow-apple-unplayable']
        r = subprocess.run([sys.executable, tool, src, str(n), out, *flag], capture_output=True, text=True, env=env, timeout=900)
        line = next((l for l in r.stderr.splitlines() if l.startswith('METHOD')), r.stderr.strip()[-200:])
        if r.returncode:
            p_, f_ = report(False, 'av1 inter cut', n, f'exit {r.returncode}: {line}')
        else:
            a, b, sb = dav(out), aom(out), sync_bad(out)
            # want None: the forced tier is not allowed there (tier 1 at last - 1 of this source: projected motion);
            # the plan's own pick must still be exact
            ok = (want is None or f' tier={want} ' in line) and a == ref[n:] and b == ref[n:] and sb == 0
            p_, f_ = report(ok, 'av1 inter cut', n, f'forced {force}: {line}; libdav1d {sum(x == y for x, y in zip(a, ref[n:]))}/'
                            f'{len(ref) - n} ({len(a)} frames), libaom {sum(x == y for x, y in zip(b, ref[n:]))}/{len(ref) - n} '
                            f'({len(b)}), key packets breaking the sync rule {sb}')
        passed, failed = passed + p_, failed + f_
    # (attempt 2) the buck_svt N = 139 shape: unit N+1 of the source is a lone show_existing_frame header, so the
    # inter method's unit N+1 ends in it (after the stand-ins and the hidden frame N); muxed (no crash), every output
    # unit one shown frame by own parse, exact in both decoders
    Sx = T1.Stream(src)
    keys = {k for k in range(Sx.nt) if Sx.disp[k]['key']}
    cand = [n for n in range(1, Sx.nt - 1) if n not in keys and n + 1 not in keys
            and Sx.disp[n + 1]['by'] == 'show_existing_frame' and Sx.disp[n]['by'] == 'show_frame']
    cand = [n for n in cand if n in pts] + [n for n in cand if n not in pts]
    if not cand:
        p_, f_ = report(False, 'av1 inter show-existing', 0, 'the selfcheck source has no unit shown by show_existing_frame')
    else:
        n = cand[0]
        out = os.path.join(d, f'av1_inter_{n}_sef.mp4')
        r = subprocess.run([sys.executable, tool, src, str(n), out, '--allow-apple-unplayable'], capture_output=True,
                           text=True, env=dict(ENV, AV1CUT_FORCE_TIER='inter'), timeout=900)
        line = next((l for l in r.stderr.splitlines() if l.startswith('METHOD')), r.stderr.strip()[-200:])
        if r.returncode:
            p_, f_ = report(False, 'av1 inter show-existing', n, f'exit {r.returncode}: {line}')
        else:
            with av.open(out) as inp:
                us = [bytes(q) for q in inp.demux(inp.streams.video[0]) if q.size]
            ones = sum(T1.unit_shown(u) == 1 for u in us)
            last = av1obu.obus(us[1])[-1] if len(us) > 1 else (0, 0, b'')
            ends_sef = last[0] == av1obu.OBU_FRAME_HEADER and last[2][:1] and last[2][0] & 0x80
            a, b, sb = dav(out), aom(out), sync_bad(out)
            ok = ' tier=inter ' in line and bool(ends_sef) and ones == len(us) and a == ref[n:] and b == ref[n:] and sb == 0
            p_, f_ = report(ok, 'av1 inter show-existing', n, f'{line}; unit {n + 1} ends in a show_existing_frame header '
                            f'{bool(ends_sef)}; units with one shown frame {ones}/{len(us)}; libdav1d '
                            f'{sum(x == y for x, y in zip(a, ref[n:]))}/{len(ref) - n}, libaom '
                            f'{sum(x == y for x, y in zip(b, ref[n:]))}/{len(ref) - n}, sync-rule breaks {sb}')
    passed, failed = passed + p_, failed + f_
    if pts:
        n = pts[0]
        out = os.path.join(d, f'av1_inter_{n}_nostate.mp4')
        r = subprocess.run([sys.executable, tool, src, str(n), out, '--allow-apple-unplayable'], capture_output=True,
                           text=True, env=dict(ENV, AV1CUT_NO_STATE='1'), timeout=900)
        a = dav(out) if r.returncode == 0 else []
        b = aom(out) if r.returncode == 0 else []
        ok = r.returncode == 0 and (a != ref[n:] and b != ref[n:])
        p_, f_ = report(ok, 'av1 inter control', n, f'AV1CUT_NO_STATE=1 exit {r.returncode}: libdav1d equal '
                        f'{sum(x == y for x, y in zip(a, ref[n:]))}/{len(ref) - n}, libaom {sum(x == y for x, y in zip(b, ref[n:]))}/'
                        f'{len(ref) - n} (must differ in both)')
        passed, failed = passed + p_, failed + f_
    return passed, failed


def case_av1_sb128(d):
    """T8 build item 8: sources with 128x128 superblocks (use_128x128_superblock = 1). (a) A 640x360 sb128 source with
    filter-intra 1 and intra-edge 1 (PyAV SVT-AV1 lossless preset -1, the one encoder the tool uses; the README's table:
    SVT-AV1 writes sb128 = 1 only at preset -1 from 640x360 up): without the helper it must be tier 3 by SVT-AV1 preset
    -1, exact in libdav1d (and libaom when the helper is found). (b) A small sb128 source (stock libaom aomenc at
    --cpu-used=0, its best-quality setting, 176x144, 8 and 10 bit; made by the helper build's aomenc, AV1CUT_AOMENC or
    beside AV1CUT_HELPER): with that aomenc tier 3 with lossless-encoder=libaom, exact in libdav1d and libaom; without
    it refused, the reason naming the sequence header switches and the helper's libaom encoder, JSON helper_needed and
    METHOD helper-needed=yes. With no aomenc the refusal is tested on an SVT-AV1 preset -1 lossy 640x360 source
    (sb128 with filter-intra 0, which no SVT-AV1 lossless configuration gives) and the served cases print SKIP."""
    passed = failed = 0
    tool = os.path.join(TOOL, 'av1tiers.py')
    helper = os.environ.get('AV1CUT_HELPER')
    helper = helper if helper and os.access(helper, os.X_OK) else None
    aomenc = os.environ.get('AV1CUT_AOMENC') or (os.path.join(os.path.dirname(os.path.abspath(helper)), 'aomenc') if helper else None)
    aomenc = aomenc if aomenc and os.access(aomenc, os.X_OK) else None
    sys.path.insert(0, TOOL)
    import av1obu
    env_none = {k: v for k, v in ENV.items() if k not in ('AV1CUT_HELPER', 'AV1CUT_AOMENC')}
    env_aom = dict(env_none, AV1CUT_AOMENC=aomenc) if aomenc else None

    def switches(path):
        with av.open(path) as inp:
            for q in inp.demux(inp.streams.video[0]):
                for t, e, pl in av1obu.obus(bytes(q)):
                    if t == av1obu.OBU_SEQ:
                        s = av1obu.parse_seq(pl)
                        return s['sb128'], s['filter_intra'], s['intra_edge']
                ex = bytes(inp.streams.video[0].codec_context.extradata or b'')
                for t, e, pl in av1obu.obus(ex[4:]):
                    if t == av1obu.OBU_SEQ:
                        s = av1obu.parse_seq(pl)
                        return s['sb128'], s['filter_intra'], s['intra_edge']
        return None

    def raw(path, pix, dec):
        if dec == 'aom':
            ob = path + '.obu'
            ffq('-i', path, '-map', '0:v:0', '-c', 'copy', '-f', 'obu', ob)
            r = subprocess.run([helper, '--rawvideo', '-o', '-', ob], capture_output=True)
            return r.stdout if r.returncode == 0 else None
        r = subprocess.run([FF, '-v', 'error', '-c:v', 'libdav1d', '-i', path, '-fps_mode', 'passthrough', '-f', 'rawvideo',
                            '-pix_fmt', pix, '-'], capture_output=True)
        return r.stdout

    def first_nonkey(src):
        pl = subprocess.run([sys.executable, tool, src, '--plan'], capture_output=True, text=True, env=env_none).stdout
        return next((int(m.group(1)) for m in re.finditer(r'^PLAN d=(\d+) tier=(\S+)', pl, re.M) if m.group(2) != 'copy'), None)

    def cut(src, n, env, pix, fs, want_enc):
        ext = os.path.splitext(src)[1]
        out = os.path.join(d, os.path.basename(src) + f'_{n}_{"aom" if env is env_aom else "none"}{ext}')
        r = subprocess.run([sys.executable, tool, src, str(n), out], capture_output=True, text=True, env=env)
        if r.returncode:
            return False, f'no output: {r.stderr.strip()[-300:]}'
        j = json.loads(r.stdout)
        ml = re.search(r'^METHOD (.*)$', r.stderr, re.M)
        res = {}
        for dec in ('dav1d',) + (('aom',) if helper else ()):
            a, b = raw(out, pix, dec), raw(src, pix, dec)
            res[dec] = a is not None and b is not None and a == b[n * fs:] and len(a) > 0
        ok = j['tier'] == 3 and all(res.values()) and str(j.get('lossless_encoder')).startswith(want_enc) and bool(ml) \
            and (('lossless-encoder=libaom' in ml.group(1) and 'helper=yes' in ml.group(1)) if want_enc == 'libaom'
                 else 'helper=no' in ml.group(1))
        return ok, (f'tier {j["tier"]} lossless {j["lossless_frames"]} encoder {j.get("lossless_encoder")!r}, exact '
                    f'{res}{"" if helper else " (libaom n/a: no helper)"}, METHOD {ml.group(1) if ml else None}')

    # (a) sb128 served without the helper by SVT-AV1 preset -1. The source must have inter frames with sb128 1/1/1:
    # SVT-AV1 preset -1 lossless writes every frame as a key frame and its lossy preset -1 writes filter-intra 0
    # (author-run), so the source is libaom's (the helper build's aomenc, --sb-size=128 as libaom's default at HD);
    # the cut itself runs with no helper and no aomenc.
    hd, hdm = os.path.join(d, 'av1_sb128_640.webm'), os.path.join(d, 'av1_sb128_640.mp4')
    if not aomenc:
        print('SKIP    av1 sb128 640x360 source served by SVT-AV1 preset -1 without the helper: no aomenc to make '
              'the source (set AV1CUT_AOMENC, docs/CHECKS.md)')
    else:
        y6 = os.path.join(d, 'sb128_640.y4m')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=25', '-frames:v', '3', '-pix_fmt', 'yuv420p', y6)
        iv = os.path.join(d, 'av1_sb128_640.ivf')
        subprocess.run([aomenc, '--cpu-used=6', '--sb-size=128', '--threads=1', '--limit=3', '--end-usage=q',
                        '--cq-level=40', '--ivf', '-o', iv, y6], capture_output=True)
        ffq('-i', iv, '-c', 'copy', hd)
        ffq('-i', iv, '-c', 'copy', hdm)
    sw = switches(hd) if aomenc else None
    for src in (hd, hdm) if aomenc else ():
        if sw != (1, 1, 1):
            p, f = report(False, os.path.basename(src), 1, f'source switches sb128/filter-intra/intra-edge {sw} (want 1/1/1)')
        else:
            n = first_nonkey(src)
            ok, note = cut(src, n, env_none, 'yuv420p', 640 * 360 * 3 // 2, 'preset -1') if n else (False, 'no non-key frame')
            p, f = report(ok, os.path.basename(src), n or 0, 'sb128 1/1/1 640x360, no helper: ' + note)
        passed, failed = passed + p, failed + f
    # (b) small sb128 sources: stock libaom at --cpu-used=0
    refs = []
    if aomenc:
        y4 = os.path.join(d, 'sb128_144.y4m')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=176x144:r=25', '-frames:v', '3', '-pix_fmt', 'yuv420p', y4)
        for bd, pix in ((8, 'yuv420p'), (10, 'yuv420p10le')):
            iv = os.path.join(d, f'av1_sb128_144_{bd}.ivf')
            subprocess.run([aomenc, '--cpu-used=0', '--threads=1', '--limit=3', f'--bit-depth={bd}', '--end-usage=q',
                            '--cq-level=40', '--ivf', '-o', iv, y4], capture_output=True)
            for ext in ('.mp4', '.webm') if bd == 8 else ('.mp4',):
                src = iv[:-4] + ext
                ffq('-i', iv, '-c', 'copy', src)
                fs = 176 * 144 * 3 // 2 * (2 if bd == 10 else 1)
                sw = switches(src)
                if sw is None or sw[0] != 1:
                    p, f = report(False, os.path.basename(src), 2, f'source switches {sw} (want sb128 = 1)')
                else:
                    ok, note = cut(src, 2, env_aom, pix, fs, 'libaom')
                    p, f = report(ok, os.path.basename(src), 2, f'sb128 {sw} 176x144 {bd}-bit, aomenc of the helper build: ' + note)
                    refs.append(src)
                passed, failed = passed + p, failed + f
    else:
        print('SKIP    av1 sb128 small sources served by libaom\'s encoder: no aomenc (set AV1CUT_AOMENC, or put the '
              'helper build\'s aomenc beside AV1CUT_HELPER; docs/CHECKS.md)')
        lo = os.path.join(d, 'av1_sb128_fi0.webm')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=25', '-frames:v', '3', '-c:v', 'libsvtav1', '-preset', '-1',
            '-g', '30', '-svtav1-params', 'lp=1', '-pix_fmt', 'yuv420p', lo)
        if switches(lo) in ((1, 1, 1), (1, 1, 0)):
            print(f'SKIP    av1 sb128 refusal without the helper: the SVT-AV1 preset -1 lossy source has switches '
                  f'{switches(lo)}, which SVT-AV1 lossless gives (no aomenc to make a small sb128 source)')
        else:
            refs.append(lo)
    for src in refs[:2]:
        sw = switches(src)
        n = first_nonkey(src)
        out = os.path.join(d, os.path.basename(src) + '_refused' + os.path.splitext(src)[1])
        r = subprocess.run([sys.executable, tool, src, str(n), out], capture_output=True, text=True, env=env_none)
        j = json.loads(r.stdout) if r.stdout.strip() else {}
        ok = (r.returncode == 3 and not os.path.exists(out) and j.get('helper_needed') is True
              and 'use_128x128_superblock=1' in r.stderr and "helper's libaom encoder" in r.stderr
              and re.search(r'^METHOD av1-refused frame=%d .*helper-needed=yes' % n, r.stderr, re.M) is not None)
        p, f = report(ok, os.path.basename(src), n, f'sb128 {sw}, no helper: exit {r.returncode}, helper_needed '
                      f'{j.get("helper_needed")}, reason {j.get("refused", "")[:160]!r}')
        passed, failed = passed + p, failed + f
    return passed, failed


def case_remux_in(d):
    """T6: H.264 in Matroska and MPEG-TS is remuxed to MP4 first (ffmpeg -c copy). The cut of the .mkv / .ts (pcmcut.py
    and mux.py given the .mkv / .ts) is byte-identical (.h264, .aus.json, .mp4) to the cut of an MP4 made from that same
    file with ffmpeg -c copy; every frame from N equals the original MP4's; both summaries carry 'remux' and stderr says
    so. A skip list (muxjoin.py --keep) on the .mkv / .ts is refused: exit 3, no file, the message names the container
    and the two steps."""
    p = f = 0
    name, n = 'bpyramid_ref4_aac', 47
    mp4 = os.path.join(d, name + '.mp4')
    want = frame_md5s(mp4)[n:]
    for ext, cname in (('mkv', 'Matroska'), ('ts', 'MPEG-TS')):
        src, via = os.path.join(d, f'remux_{ext}.{ext}'), os.path.join(d, f'remux_{ext}_via.mp4')
        ffq('-i', mp4, '-c', 'copy', src)
        ffq('-i', src, '-c', 'copy', via)
        outs, notes = [], []
        for tag, inp in (('in', src), ('via', via)):
            base = os.path.join(d, f'remux_{ext}_{tag}')
            a = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), inp, str(n), base + '.h264'])
            b = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', inp, base + '.mp4'])
            rd = lambda x: open(base + x, 'rb').read() if os.path.exists(base + x) else None
            js = []
            for r in (a, b):
                try:
                    js.append(json.loads(r.stdout.strip().splitlines()[-1]))
                except (ValueError, IndexError):
                    js.append({})
            outs.append((a.returncode, b.returncode, rd('.h264'), rd('.h264.aus.json'), rd('.mp4')))
            notes.append((all('remux' in j for j in js), a.stderr.count('NOTE: remuxed') + b.stderr.count('NOTE: remuxed'),
                          base + '.mp4'))
        ident = outs[0] == outs[1] and outs[0][:2] == (0, 0) and outs[0][4] is not None
        said = notes[0][0] and notes[0][1] == 2 and not notes[1][0] and notes[1][1] == 0
        got = frame_md5s(notes[0][2]) if outs[0][4] else []
        p_, f_ = report(ident and said and got == want, f'remux_in_{ext}', n,
                        f'{cname}: cut == cut of its ffmpeg -c copy MP4 (.h264, .aus.json, .mp4): {ident}; remux said in '
                        f'JSON and stderr (and not for the MP4): {said}; frames from N == source: {got == want} '
                        f'({len(got)}/{len(want)})')
        p, f = p + p_, f + f_
        out = os.path.join(d, f'remux_{ext}_skip.mp4')
        r = run([sys.executable, os.path.join(TOOL, 'muxjoin.py'), src, out, '--keep=0-29,60-89'])
        ok = (r.returncode == 3 and not os.path.exists(out) and cname in r.stderr and 'Two steps' in r.stderr
              and 'Traceback' not in r.stderr)
        p_, f_ = report(ok, f'remux_skip_{ext}', 0, f'skip list on {cname} refused: exit {r.returncode}, no file '
                        f'{not os.path.exists(out)}, message names {cname} and the two steps: {ok}')
        p, f = p + p_, f + f_
    return p, f


def case_av_audio(d):
    """Versions 12.4 (VP9) and 13.5 (AV1): audio carried by packet copy (tool/avaudio.py). Sources made here: VP9 or AV1
    video with an audio signal whose offset is measurable (white noise plus a sine sweep, so a window of it matches the
    source at one lag only): VP9 + Opus WebM, VP9 + Vorbis MKV, VP9 + Opus MP4, AV1 + Opus MP4, AV1 + AAC MP4, AV1 + Opus
    WebM; a VP9 MKV with two audio tracks (Opus 'eng', Vorbis 'fre'), a WebVTT subtitle and two chapters; VP9 + AAC MP4
    and VP9 + Vorbis MKV whose audio starts 0.5 s after the video. AV1 is SVT-AV1 without the helper (copy and tier 3).
    Per cut (a key frame, cuts off key frames, the last frame): exit 0; every video frame from N equal to the source's
    (md5); the video packet times the source's from N shifted to the cut's first video time, by the same amount for
    every packet, and that amount 0 except Matroska tracks other than Opus (the JSON's video_shift_seconds); every source
    audio track present; per audio track, both files decoded by ffmpeg to PCM (channel 0) and the cut's samples from 60 ms
    on compared with the source's aligned at the cut frame's time: the lag with the smallest error, searched over +-200
    samples, must be within the design's bound of the expected one (MP4 and Opus: 1 sample; other Matroska codecs: 1 ms,
    Matroska's stamps) and the residual below 0.6 of the signal (about 0.01 for Opus and Vorbis, about 0.33 for
    ffmpeg's AAC, whose noise substitution draws from a generator the cut starts afresh, about 1 at a wrong lag); the lead-in (frame N's time minus the first audio frame's) 0 within one
    sample for MP4 and Opus, between 0 and the pre-roll plus one packet for the others, 0 or below when the audio starts
    after the cut. Negative controls: the same cuts with the audio moved one packet later (remuxed here) must fail the
    sync comparison. Also: the subtitle and the chapters are named in WARNING lines and 'dropped_streams'; the language
    tags arrive; --refuse-dropped-streams refuses (exit 3, no file); --no-audio writes no audio and moves no video."""
    from array import array
    p = f = 0
    probe = os.path.join(os.path.dirname(FF), 'ffprobe')
    probe = probe if os.path.exists(probe) else (shutil.which('ffprobe') or 'ffprobe')
    encs = run([FF, '-hide_banner', '-encoders']).stdout
    aenc = lambda lib, native: ['-c:a', lib] if f' {lib} ' in encs else ['-c:a', native, '-strict', '-2']
    opus, vorbis, aac = aenc('libopus', 'opus') + ['-b:a', '128k'], aenc('libvorbis', 'vorbis'), ['-c:a', 'aac', '-b:a', '128k']
    vp9 = ['-c:v', 'libvpx-vp9', '-b:v', '150k', '-cpu-used', '5', '-threads', '1', '-auto-alt-ref', '0', '-lag-in-frames', '0',
           '-g', '24', '-pix_fmt', 'yuv420p']
    av1 = ['-c:v', 'libsvtav1', '-preset', '8', '-g', '16', '-svtav1-params', 'lp=1', '-pix_fmt', 'yuv420p']

    def sig(sr):
        x = os.path.join(d, f'aud_sig{sr}.wav')
        ffq('-f', 'lavfi', '-i', f'anoisesrc=c=white:a=0.3:r={sr}:seed=7', '-f', 'lavfi', '-i', f'aevalsrc=0.3*sin(2*PI*(200*t+400*t*t)):s={sr}',
            '-filter_complex', '[0][1]amix=inputs=2:normalize=0,aformat=channel_layouts=stereo', '-t', '2.4', '-c:a', 'pcm_s16le', x)
        return x

    def make(name, venc, wav, aopts, late=False):
        """50 frames of video at 25 fps and the audio of wav (from 0, or starting 0.5 s after the video when late)"""
        out = os.path.join(d, name)
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', *(['-itsoffset', '0.5'] if late else []), '-i', wav, '-map', '0:v', '-map', '1:a',
            '-frames:v', '50', *venc, *aopts, '-t', '2.4', out)
        return out

    def ptimes(path, sel):
        r = run([probe, '-v', 'error', '-select_streams', sel, '-show_entries', 'frame=best_effort_timestamp:stream=time_base,sample_rate',
                 '-of', 'json', path])
        j = json.loads(r.stdout or '{}')
        st = (j.get('streams') or [{}])[0]
        tb = Fraction(st.get('time_base', '1/1'))
        return [Fraction(x['best_effort_timestamp']) * tb for x in j.get('frames', []) if 'best_effort_timestamp' in x], st

    def pcm(path, a):
        r = subprocess.run([FF, '-v', 'error', '-i', path, '-map', f'0:a:{a}', '-ac', '1', '-af', 'pan=mono|c0=c0', '-f', 's16le',
                            '-c:a', 'pcm_s16le', '-'], capture_output=True, env=ENV, timeout=TIMEOUT)
        return array('h', r.stdout[:len(r.stdout) // 2 * 2])

    def sync(src, cut, n, a):
        """(lag error in samples, relative residual, lead-in in s, sample rate): the cut's audio against the source's"""
        vs, _ = ptimes(src, 'v:0')
        vc, _ = ptimes(cut, 'v:0')
        As, st = ptimes(src, f'a:{a}')
        Ac, _ = ptimes(cut, f'a:{a}')
        if not (vs and vc and As and Ac):
            return None
        sr = int(st['sample_rate'])
        s, c = pcm(src, a), pcm(cut, a)
        D = (Ac[0] - min(vc) + sorted(vs)[n] - As[0]) * sr
        w0, wl, Dr = int(0.06 * sr), 1024, round(D)
        if len(c) < w0 + wl or Dr + w0 + wl + 200 > len(s):
            return None
        seg = c[w0:w0 + wl]
        e0 = sum(x * x for x in seg) or 1
        best = min((sum((x - y) * (x - y) for x, y in zip(seg, s[Dr + L + w0:Dr + L + w0 + wl])), L)
                   for L in range(-200, 201) if Dr + L + w0 >= 0)
        return best[1] + (Dr - D), (best[0] / e0) ** 0.5, float(min(vc) - Ac[0]), sr

    def shifted(cut, dst):
        """the cut with its audio one packet later (remuxed with PyAV): the negative control"""
        with av.open(cut) as inp, av.open(dst, 'w') as out:
            m = {}
            for s in inp.streams:
                m[s.index] = out.add_stream_from_template(s, opaque=True)
                m[s.index].time_base = s.time_base
            first = {}
            for q in inp.demux():
                if not q.size or q.pts is None:
                    continue
                if q.stream.type == 'audio':
                    first.setdefault(q.stream.index, q.duration)
                    q.pts += first[q.stream.index]
                    q.dts = q.pts
                q.stream = m[q.stream.index]
                out.mux(q)

    s48, s44 = sig(48000), sig(44100)
    srcs = {
        'vp9_opus.webm': ('vp9tiers.py', make('aud_vp9_opus.webm', vp9, s48, opus)),
        'vp9_vorbis.mkv': ('vp9tiers.py', make('aud_vp9_vorbis.mkv', vp9, s44, vorbis)),
        'vp9_opus.mp4': ('vp9tiers.py', make('aud_vp9_opus.mp4', vp9, s48, opus)),
        'av1_opus.mp4': ('av1tiers.py', make('aud_av1_opus.mp4', av1, s48, opus)),
        'av1_aac.mp4': ('av1tiers.py', make('aud_av1_aac.mp4', av1, s48, aac)),
        'av1_opus.webm': ('av1tiers.py', make('aud_av1_opus.webm', av1, s48, opus)),
        'vp9_late_aac.mp4': ('vp9tiers.py', make('aud_vp9_late_aac.mp4', vp9, s48, aac, late=True)),
        'vp9_late_vorbis.mkv': ('vp9tiers.py', make('aud_vp9_late_vorbis.mkv', vp9, s44, vorbis, late=True)),
    }
    vtt, chap = os.path.join(d, 'aud.vtt'), os.path.join(d, 'aud_chapters.txt')
    open(vtt, 'w').write('WEBVTT\n\n00:00.500 --> 00:01.500\nhello\n')
    open(chap, 'w').write(';FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=one\n[CHAPTER]\nTIMEBASE=1/1000\n'
                          'START=1000\nEND=2000\ntitle=two\n')
    two = os.path.join(d, 'aud_vp9_two.mkv')
    ffq('-i', srcs['vp9_opus.webm'][1], '-i', srcs['vp9_vorbis.mkv'][1], '-i', vtt, '-i', chap, '-map', '0:v', '-map', '0:a', '-map', '1:a',
        '-map', '2', '-map_chapters', '3', '-c', 'copy', '-metadata:s:a:0', 'language=eng', '-metadata:s:a:1', 'language=fre', two)
    srcs['vp9_two.mkv'] = ('vp9tiers.py', two)
    # cut points: 0 and 24 / 16 are key frames (copy); the others are off key frames (VP9: crafted or tier 3, AV1: tier 3)
    plan = {'vp9_opus.webm': [0, 7, 22, 24, 49], 'vp9_vorbis.mkv': [0, 7, 22], 'vp9_opus.mp4': [7, 24], 'av1_opus.mp4': [0, 5, 13, 49],
            'av1_aac.mp4': [5, 16], 'av1_opus.webm': [5, 13], 'vp9_late_aac.mp4': [3, 30], 'vp9_late_vorbis.mkv': [3, 30], 'vp9_two.mkv': [7]}
    controls = {('vp9_opus.webm', 7), ('av1_aac.mp4', 5), ('vp9_vorbis.mkv', 22), ('vp9_opus.mp4', 7)}
    for key, ns in plan.items():
        tool, src = srcs[key]
        ext = os.path.splitext(src)[1]
        with av.open(src) as c:
            n_audio = len(c.streams.audio)
            st = c.streams.video[0]
            svid = [(q.pts, q.dts) for q in c.demux(st) if q.size]
            vtb = Fraction(st.time_base.numerator, st.time_base.denominator)
        want = frame_md5s(src)
        for n in ns:
            out = os.path.join(d, f'aud_{key.replace(".", "_")}_{n}{ext}')
            r = run([sys.executable, os.path.join(TOOL, tool), src, str(n), out])
            if r.returncode or not os.path.exists(out):
                p_, f_ = report(False, 'audio ' + key, n, f'no output: {r.stderr.strip()[-200:]}')
                p, f = p + p_, f + f_
                continue
            j = json.loads(r.stdout)
            frames = frame_md5s(out) == want[n:]
            with av.open(out) as c:
                ovid = [(q.pts, q.dts) for q in c.demux(c.streams.video[0]) if q.size]
                got_audio = len(c.streams.audio)
                langs = [s.metadata.get('language') for s in c.streams.audio]
            shift = Fraction(j['video_shift_seconds']).limit_denominator(1000000) / vtb
            times = len(ovid) == len(svid) - n and all(o[0] - (s_[0] - svid[n][0]) == shift and o[1] - (s_[1] - svid[n][1]) == shift
                                                     for o, s_ in zip(ovid, svid[n:]))
            mk_other = ext in ('.webm', '.mkv') and any(a['codec'] != 'opus' for a in j['audio'])
            ok = frames and times and got_audio == n_audio and (shift == 0 or mk_other)
            notes = []
            for a, ai in enumerate(j['audio']):
                m = sync(src, out, n, a)
                exact = ai['codec'] == 'opus' or ext not in ('.webm', '.mkv')
                if m is None:
                    notes.append(f'a{a} {ai["codec"]}: too short to compare')
                    continue
                err, res, lead, sr = m
                bound = 1 if exact else sr // 1000
                late = ai.get('first_audible_s', 0) > 0
                lead_ok = (abs(lead) * sr <= 1 if exact else 0 <= lead <= j['video_shift_seconds'] + 0.001) if not late else lead <= 0
                ok = ok and abs(err) <= bound and res < 0.6 and lead_ok
                notes.append(f'a{a} {ai["codec"]}: lag error {float(err):+.1f} samples (bound {bound}), residual {res:.3f}, '
                             f'lead-in {lead * 1000:.3f} ms, pre-roll packets {ai.get("preroll_packets")}'
                             + (f', pre-skip {ai["pre_skip"]}' if ai.get('pre_skip') is not None else ''))
            p_, f_ = report(ok, 'audio ' + key, n, f'{j["method"]}: frames from N exact {frames}, video times = source\'s shifted by '
                            f'{float(shift * vtb) * 1000:.0f} ms {times}, audio tracks {got_audio}/{n_audio}; ' + '; '.join(notes))
            p, f = p + p_, f + f_
            if (key, n) in controls:
                ctl = os.path.join(d, f'aud_{key.replace(".", "_")}_{n}_ctl{ext}')
                shifted(out, ctl)
                m = sync(src, ctl, n, 0)
                bound = 1 if (j['audio'][0]['codec'] == 'opus' or ext not in ('.webm', '.mkv')) else (m[3] // 1000 if m else 0)
                caught = m is None or abs(m[0]) > bound or m[1] >= 0.6
                p_, f_ = report(caught, 'audio ' + key, n, 'negative control, audio one packet later: the sync comparison must fail: '
                                + (f'lag error {float(m[0]):+.1f} samples, residual {m[1]:.3f}' if m else 'no measure'))
                p, f = p + p_, f + f_
            if key == 'vp9_two.mkv':
                names = [(x['type'], x['stream']) for x in j['dropped_streams']]
                warned = 'WARNING: stream 3 (subtitle, webvtt) is not carried' in r.stderr and 'WARNING: 2 chapters' in r.stderr
                p_, f_ = report(warned and names == [('subtitle', 3), ('chapters', None)] and langs == ['eng', 'fre'], 'audio ' + key, n,
                                f'not carried named: {names}, WARNING lines {warned}; language tags {langs}')
                p, f = p + p_, f + f_
                ref = os.path.join(d, 'aud_two_refused.mkv')
                rr = run([sys.executable, os.path.join(TOOL, tool), src, str(n), ref, '--refuse-dropped-streams'])
                left = [x for x in os.listdir(d) if x.startswith('aud_two_refused')]
                p_, f_ = report(rr.returncode == 3 and not left and 'REFUSED: --refuse-dropped-streams' in rr.stderr, 'audio ' + key, n,
                                f'--refuse-dropped-streams: exit {rr.returncode}, files left {left}')
                p, f = p + p_, f + f_
                na = os.path.join(d, 'aud_two_noaudio.mkv')
                rn = run([sys.executable, os.path.join(TOOL, tool), src, str(n), na, '--no-audio'])
                with av.open(na) as c:
                    nv = [(q.pts, q.dts) for q in c.demux(c.streams.video[0]) if q.size]
                    na_audio = len(c.streams.audio)
                okn = (rn.returncode == 0 and na_audio == 0 and nv == [(a - svid[n][0], b - svid[n][1]) for a, b in svid[n:]]
                       and rn.stderr.count('is not carried: --no-audio') == 2 and frame_md5s(na) == want[n:])
                p_, f_ = report(okn, 'audio ' + key, n, f'--no-audio: exit {rn.returncode}, audio tracks {na_audio}, video times the '
                                f'source\'s from N shifted to 0 (no shift), frames exact: {okn}')
                p, f = p + p_, f + f_
    p_, f_ = av1_apple_audio(d, make, sync, s48, opus, aac)
    return p + p_, f + f_


def av1_apple_audio(d, make, sync, s48, opus, aac):
    """Version 13.6, the Apple limit (at most 8 frames per AV1 MP4 sample) on a file with audio. Needs the helper build
    with the hidden-inter patches, as case_av1_inter; else one SKIP line. Sources: SVT-AV1 with motion field projection
    on (key frame every 20) + Opus, and + AAC, in MP4, made by case_av_audio's make(). N: the first display frame that
    --plan --allow-apple-unplayable gives the inter method (its stand-ins and frames exceed 8 in one sample here; a
    tier 1 cut on this source can stay within 8, as at N=1). Each source, default: exit 0, tier 3
    with apple_fallback, every video sample at most 8 frames (own OBU count), every frame from N equal to the source's,
    video times the source's from N shifted to 0, the audio track carried and in sync by case_av_audio's measure (lag
    error within 1 sample, residual below 0.6, lead-in within 1 sample). Opus source also: --no-audio gives no audio
    track, the same video packets (bytes, times, key flags) as the default cut, apple_fallback; --allow-apple-unplayable
    gives the hidden-frame method, a sample above 8 frames, apple_unplayable, the audio in sync."""
    p = f = 0
    helper = os.environ.get('AV1CUT_HELPER')
    helper = helper if helper and os.access(helper, os.X_OK) else None
    aomenc = os.environ.get('AV1CUT_AOMENC') or (helper and os.path.join(os.path.dirname(helper), 'aomenc'))
    if not helper or not aomenc or not os.access(aomenc, os.X_OK) or b'IDR_FIELD' not in open(aomenc, 'rb').read() \
            or b'RP_MVS' not in open(helper, 'rb').read():
        print('SKIP    audio av1 apple: no helper build with the hidden-inter patches, so no hidden-frame cut (AV1CUT_HELPER)')
        return p, f
    sys.path.insert(0, TOOL)
    import av1obu
    tool = os.path.join(TOOL, 'av1tiers.py')
    mfmv = ['-c:v', 'libsvtav1', '-preset', '8', '-g', '20', '-svtav1-params', 'lp=1:enable-mfmv=1', '-pix_fmt', 'yuv420p']

    def fps(path):
        with av.open(path) as c:
            return [sum(1 for t, e, pl in av1obu.obus(bytes(q)) if t in (av1obu.OBU_FRAME, av1obu.OBU_FRAME_HEADER))
                    for q in c.demux(c.streams.video[0]) if q.size] or [0]

    def vpk(path):
        with av.open(path) as c:
            return [(bytes(q), q.pts, q.dts, q.is_keyframe) for q in c.demux(c.streams.video[0]) if q.size]

    def cut(src, n, out, *extra):
        r = run([sys.executable, tool, src, str(n), out, *extra], timeout=900)
        ok = r.returncode == 0 and os.path.exists(out)
        j = json.loads(r.stdout) if ok else {}
        return ok, j, r

    def audio_ok(src, out, n):
        with av.open(out) as c:
            if len(c.streams.audio) != 1:
                return False, f'audio tracks {len(c.streams.audio)}'
        m = sync(src, out, n, 0)
        if m is None:
            return False, 'audio too short to compare'
        err, res, lead, sr = m
        return (abs(err) <= 1 and res < 0.6 and abs(lead) * sr <= 1,
                f'lag error {float(err):+.1f} samples, residual {res:.3f}, lead-in {lead * 1000:.3f} ms')

    for codec, aopts in (('opus', opus), ('aac', aac)):
        src = make(f'aud_av1mf_{codec}.mp4', mfmv, s48, aopts)
        pl = run([sys.executable, tool, src, '--plan', '--allow-apple-unplayable'], timeout=900)
        m = re.search(r'^PLAN d=(\d+) tier=inter ', pl.stdout, re.M)
        if not m:
            p_, f_ = report(False, 'audio av1 apple', 0, f'{codec}: the plan gives the inter method nowhere: '
                            + (pl.stdout.strip().splitlines() or [pl.stderr.strip()[-200:]])[-1])
            p, f = p + p_, f + f_
            continue
        n = int(m.group(1))
        want = frame_md5s(src)[n:]
        svid = vpk(src)
        o1 = os.path.join(d, f'aud_av1mf_{codec}_{n}_default.mp4')
        ok, j, r = cut(src, n, o1)
        if not ok:
            p_, f_ = report(False, 'audio av1 apple', n, f'{codec} default: exit {r.returncode}: {r.stderr.strip()[-200:]}')
            p, f = p + p_, f + f_
            continue
        fs, frames, ov = fps(o1), frame_md5s(o1) == want, vpk(o1)
        times = len(ov) == len(svid) - n and all(o[1] == s_[1] - svid[n][1] and o[2] == s_[2] - svid[n][2]
                                                 for o, s_ in zip(ov, svid[n:]))
        a_ok, a_note = audio_ok(src, o1, n)
        frm = j.get('apple_fallback_from') or {}
        okd = (frames and times and a_ok and max(fs) <= 8 and j.get('tier') == 3 and j.get('apple_fallback') is True
               and frm.get('method') in ('tier1', 'tier2', 'inter') and frm.get('max_frames_per_sample', 0) > 8)
        p_, f_ = report(okd, 'audio av1 apple', n, f'{codec} MP4 default: tier {j.get("tier")}, apple_fallback '
                        f'{j.get("apple_fallback")} from {frm.get("method")} ({frm.get("max_frames_per_sample")} frames in a '
                        f'sample), frames per sample max {max(fs)}, frames from N exact {frames}, video times the '
                        f'source\'s shifted to 0 {times}; {a_note}')
        p, f = p + p_, f + f_
        if codec != 'opus':
            continue
        o2 = os.path.join(d, f'aud_av1mf_{codec}_{n}_noaudio.mp4')
        ok, j2, r = cut(src, n, o2, '--no-audio')
        na = None
        if ok:
            with av.open(o2) as c:
                na = len(c.streams.audio)
        okn = ok and na == 0 and vpk(o2) == ov and frame_md5s(o2) == want and j2.get('apple_fallback') is True
        p_, f_ = report(okn, 'audio av1 apple', n, f'{codec} MP4 --no-audio: exit {r.returncode}, audio tracks {na}, '
                        f'apple_fallback {j2.get("apple_fallback")}, video packets equal to the default cut\'s and frames '
                        f'exact: {okn}')
        p, f = p + p_, f + f_
        o3 = os.path.join(d, f'aud_av1mf_{codec}_{n}_flag.mp4')
        ok, j3, r = cut(src, n, o3, '--allow-apple-unplayable')
        fs3 = fps(o3) if ok else [0]
        frames3 = ok and frame_md5s(o3) == want
        a_ok3, a_note3 = audio_ok(src, o3, n) if ok else (False, f'exit {r.returncode}: {r.stderr.strip()[-200:]}')
        okf = (frames3 and a_ok3 and max(fs3) > 8 and j3.get('tier') in (1, 2, 'inter') and j3.get('apple_unplayable') is True
               and not j3.get('apple_fallback'))
        p_, f_ = report(okf, 'audio av1 apple', n, f'{codec} MP4 --allow-apple-unplayable: tier {j3.get("tier")}, '
                        f'apple_unplayable {j3.get("apple_unplayable")}, frames per sample max {max(fs3)}, frames from N '
                        f'exact {frames3}; {a_note3}')
        p, f = p + p_, f + f_
    return p, f


def case_ts_contradict(d):
    """T6 attempt 2: an input whose timestamps contradict the H.264 stream's reordering (ffmpeg's -c copy into Matroska
    gives some B-frame streams pts == dts in decode order; an MP4 made from that .mkv carries the same). mux.py builds the
    cut's timestamps from the bitstream (display order from POC, the source's frame duration), says so (stderr NOTE,
    JSON 'timestamps'), exits 0, and every frame from N equals the original's from N. Made here: bpyramid_ref4_aac's video
    rewritten with pts = dts = decode index (PyAV), its .mkv copy, and, when the media set is found (SELFCHECK_MEDIA or
    $W/media/src), the .mkv copy of r_reference_b_reorder and the MP4 made from it with ffmpeg -c copy. Also: a mux.py
    run that fails (an empty cut) prints no traceback and leaves no output file."""
    p = f = 0
    srcs = []
    name = 'bpyramid_ref4_aac'
    mp4 = os.path.join(d, name + '.mp4')
    flat = os.path.join(d, 'tsc_flat.mp4')
    with av.open(mp4) as ic, av.open(flat, 'w', format='mp4') as oc:
        vi = ic.streams.video[0]
        vo = oc.add_stream_from_template(vi)
        dur = None
        for k, pk in enumerate(q for q in ic.demux(vi) if q.size):
            dur = dur or pk.duration or 512
            pk.stream, pk.pts, pk.dts, pk.duration = vo, k * dur, k * dur, dur
            oc.mux(pk)
    fmkv = os.path.join(d, 'tsc_flat.mkv')
    ffq('-i', flat, '-c', 'copy', fmkv)
    srcs += [('flat_mp4', flat, mp4, 47), ('flat_mkv', fmkv, mp4, 47)]
    media = [x for x in (os.environ.get('SELFCHECK_MEDIA') or '').split(os.pathsep) if x]
    if os.environ.get('W'):
        media.append(os.path.join(os.environ['W'], 'media', 'src'))
    rb = next((os.path.join(x, 'r_reference_b_reorder.mp4') for x in media
               if os.path.exists(os.path.join(x, 'r_reference_b_reorder.mp4'))), None)
    if rb:
        rmkv, rvia = os.path.join(d, 'tsc_rb.mkv'), os.path.join(d, 'tsc_rb_via.mp4')
        ffq('-i', rb, '-c', 'copy', rmkv)
        ffq('-i', rmkv, '-c', 'copy', rvia)
        srcs += [('rb_mkv', rmkv, rb, 1), ('rb_mkv', rmkv, rb, 10), ('rb_mkv_mp4', rvia, rb, 1), ('rb_mkv_mp4', rvia, rb, 10)]
    else:
        print('SKIP    ts_contradict_rb    r_reference_b_reorder.mp4 not found (SELFCHECK_MEDIA or $W/media/src)')
    for tag, inp, orig, n in srcs:
        base = os.path.join(d, f'tsc_{tag}_{n}')
        a = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), inp, str(n), base + '.h264'])
        b = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', inp, base + '.mp4'])
        try:
            js = json.loads(b.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            js = {}
        want = frame_md5s(orig)[n:]
        got = frame_md5s(base + '.mp4') if os.path.exists(base + '.mp4') else []
        said = (js.get('timestamps') or {}).get('rebuilt') is True and 'contradict' in b.stderr
        tb = 'Traceback' in a.stderr + b.stderr
        p_, f_ = report(a.returncode == 0 and b.returncode == 0 and said and got == want and not tb, f'ts_contradict_{tag}', n,
                        f'pcmcut/mux exit {a.returncode}/{b.returncode}; rebuilt timestamps said in NOTE and JSON: {said}; '
                        f'frames from N == original: {got == want} ({len(got)}/{len(want)}); traceback: {tb}')
        p, f = p + p_, f + f_
    # a failing run: no traceback, no output, no temporary file left beside it
    empty, out = os.path.join(d, 'tsc_empty.h264'), os.path.join(d, 'tsc_fail', 'out.mp4')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    open(empty, 'wb').close()
    with open(empty + '.aus.json', 'w') as fh:
        json.dump({'N': 0, 'aus': [[0, 0]], 'synthesized_aus': 0}, fh)
    r = run([sys.executable, os.path.join(TOOL, 'mux.py'), empty, mp4, out])
    left = os.listdir(os.path.dirname(out))
    p_, f_ = report(r.returncode != 0 and not left and 'Traceback' not in r.stderr, 'mux_fail_no_output', 0,
                    f'exit {r.returncode}, files left {left}, traceback {"Traceback" in r.stderr}: {r.stderr.strip()[:120]}')
    return p + p_, f + f_


def case_join_lost_streams(d):
    """Version 11.8.2: a join (--ranges) of H.264 in Matroska or MPEG-TS with two audio tracks, the second of which
    ffmpeg's remux to MP4 leaves out (default stream selection): mux.py names it as for a single cut (a WARNING line, and
    the join's JSON 'dropped_streams') and refuses under --refuse-dropped-streams (exit 3, no file). Up to 11.8.1 the
    join left it out without a word and --refuse-dropped-streams wrote the file."""
    p = f = 0
    for ext in ('mkv', 'ts'):
        src = os.path.join(d, f'lost2.{ext}')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-f', 'lavfi', '-i', 'sine=f=440:r=48000',
            '-f', 'lavfi', '-i', 'sine=f=660:r=48000', '-map', '0:v', '-map', '1:a', '-map', '2:a', '-frames:v', '90',
            '-t', '3.0', '-c:v', 'libx264', '-preset', 'fast', '-x264-params', 'bframes=2:keyint=30:min-keyint=30:scenecut=0',
            '-c:a', 'aac', src)
        base = os.path.join(d, f'lost2_{ext}')
        a = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), src, '10', base + '.h264', '--ranges=10-40,60-80'])
        b = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', src, base + '.mp4']) if a.returncode == 0 else a
        try:
            js = json.loads(b.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            js = {}
        named = 'WARNING: stream 2 (audio, aac) is not carried' in b.stderr
        listed = any(x.get('stream') == 2 and x.get('type') == 'audio' for x in js.get('dropped_streams') or [])
        ref = base + '_refuse.mp4'
        c = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', src, ref, '--refuse-dropped-streams'])
        refused = (c.returncode == 3 and 'REFUSED: --refuse-dropped-streams' in c.stderr and 'stream 2' in c.stderr
                   and not os.path.exists(ref))
        joined = a.returncode == 0 and b.returncode == 0 and 'join' in js
        p_, f_ = report(joined and named and listed and refused and 'Traceback' not in b.stderr + c.stderr,
                        f'join_lost_{ext}', 10, f'pcmcut/mux exit {a.returncode}/{b.returncode}, join JSON {joined}; stream 2 '
                        f'named in a WARNING: {named}, in the join\'s dropped_streams: {listed}; --refuse-dropped-streams: '
                        f'exit {c.returncode}, no file {not os.path.exists(ref)}')
        p, f = p + p_, f + f_
    return p, f


def case_audio_after_end(d):
    """Version 11.8.2: an audio track that starts after the end of the cut (--end, or a range of --ranges) has no
    sample to carry there: mux.py omits it with a WARNING line and names it in 'dropped_streams' (refused under
    --refuse-dropped-streams: exit 3, no file), as it does a track that ends before the cut. A join whose first range ends
    before the audio starts carries the audio from its second range. Up to 11.8.1 mux.py stopped with
    'ValueError: max() iterable argument is empty' (exit 1, no file) in both."""
    p = f = 0
    mp4 = os.path.join(d, 'late_audio.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-itsoffset', '2.0', '-f', 'lavfi', '-i',
        'sine=f=440:r=48000:d=1', '-frames:v', '90', '-c:v', 'libx264', '-preset', 'fast', '-x264-params',
        'bframes=2:keyint=30:min-keyint=30:scenecut=0', '-c:a', 'aac', mp4)
    want = frame_md5s(mp4)
    with av.open(mp4) as c:
        late = c.streams.audio[0].start_time * c.streams.audio[0].time_base
    for tag, extra, kept, want_audio in (('end', ['--end=40'], list(range(10, 41)), False),
                                         ('join', ['--ranges=10-40,65-80'], list(range(10, 41)) + list(range(65, 81)), True)):
        base = os.path.join(d, f'late_{tag}')
        a = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, '10', base + '.h264', *extra])
        b = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, base + '.mp4']) if a.returncode == 0 else a
        try:
            js = json.loads(b.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            js = {}
        got = frame_md5s(base + '.mp4') if os.path.exists(base + '.mp4') else []
        has_audio = os.path.exists(base + '.mp4') and frame_times(base + '.mp4')[1]
        named = bool(re.search(r'WARNING: (range 1: )?audio stream 1 \(aac\) starts [0-9.]+ ms after the end of the cut', b.stderr))
        drops = js.get('dropped_streams') if tag == 'end' else (js.get('ranges') or [{}])[0].get('dropped_streams')
        listed = any(x.get('stream') == 1 for x in drops or [])
        ref = base + '_refuse.mp4'
        c = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', mp4, ref, '--refuse-dropped-streams'])
        refused = c.returncode == 3 and 'REFUSED:' in c.stderr and 'stream 1' in c.stderr and not os.path.exists(ref)
        ok = (a.returncode == 0 and b.returncode == 0 and got == [want[k] for k in kept] and has_audio == want_audio
              and named and listed and refused and 'Traceback' not in b.stderr + c.stderr)
        p_, f_ = report(ok, f'audio_after_end_{tag}', 10, f'audio from {float(late):.3f} s, {extra[0]}: pcmcut/mux exit '
                        f'{a.returncode}/{b.returncode}; frames == source\'s kept frames: {got == [want[k] for k in kept]} '
                        f'({len(got)}/{len(kept)}); audio in the output {has_audio} (want {want_audio}); omitted track named '
                        f'in a WARNING: {named}, in dropped_streams: {listed}; --refuse-dropped-streams exit {c.returncode}, '
                        f'no file {not os.path.exists(ref)}; {b.stderr.strip()[-100:] if b.returncode else ""}')
        p, f = p + p_, f + f_
    return p, f


def case_smart_end(d):
    """Version 11.8.2: --speed with an end point B outside N..last (B before N, or past the last display index) is
    refused as the exact method (--speed=0) refuses it: exit 3, the same REFUSED line, no traceback, nothing written. Up
    to 11.8.1 the smart path's plan did not check B: B = N - 1 gave an IndexError traceback (exit 1), and a B past the last
    frame was ignored (a cut written to the end, exit 0)."""
    p = f = 0
    mp4 = os.path.join(d, 'smart_end.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-frames:v', '90', '-c:v', 'libx264', '-preset',
        'fast', '-x264-params', 'bframes=3:b-pyramid=normal:ref=4:keyint=30:min-keyint=30:scenecut=0', mp4)
    cal = os.path.join(d, 'smart_end-speed.json')
    for a_, b_ in ((40, 39), (40, 90), (70, 500), (30, 29)):
        lines, outs = [], []
        for V in (0, 100):
            base = os.path.join(d, f'smart_end_{a_}_{b_}_{V}')
            r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(a_), base + '.h264', f'--end={b_}',
                     f'--speed={V}', f'--calibration={cal}'])
            lines.append((r.returncode, (r.stderr.strip().splitlines() or [''])[-1], 'Traceback' in r.stderr))
            outs += [x for x in (base + '.h264', base + '.h264.aus.json') if os.path.exists(x)]
        ok = lines[0][0] == lines[1][0] == 3 and lines[0][1] == lines[1][1] and lines[1][1].startswith('REFUSED: ') \
            and not lines[1][2] and not outs
        p_, f_ = report(ok, 'smart_end_refused', a_, f'B={b_}: --speed=0 exit {lines[0][0]} "{lines[0][1][:70]}"; '
                        f'--speed=100 exit {lines[1][0]} "{lines[1][1][:70]}", traceback {lines[1][2]}; files written {outs}')
        p, f = p + p_, f + f_
    return p, f


def case_opus_tracks(d):
    """Versions 12.4.1 (VP9) and 13.5.1 (AV1): Matroska and WebM with several Opus tracks. Each Opus TrackEntry gets the
    cut's pre-skip in the output's head, and up to 12.4/13.5 each rewrite wrote the entry 7 bytes shorter and moved the
    Tracks element by as much in the SeekHead, whose position field the muxer writes 1 byte wide: the third Opus track in
    Matroska (the seventh in WebM) overflowed it and the cut stopped with a RuntimeError traceback (exit 1, no file).
    Sources made here: a VP9 MKV and an AV1 MKV (SVT-AV1, no helper) with three Opus tracks of three different signals,
    and a WebM with eight Opus tracks (the three, stream-copied, repeated). Per source, one cut: exit 0, no traceback,
    every video frame from N equal to the source's (md5), and every audio track's ffmpeg decode equal to the decode of
    the same cut of a copy of the source that holds only that track (the one-track case, which 12.4 and 13.5 already
    handled)."""
    p = f = 0
    encs = run([FF, '-hide_banner', '-encoders']).stdout
    opus = (['-c:a', 'libopus'] if ' libopus ' in encs else ['-c:a', 'opus', '-strict', '-2']) + ['-b:a', '96k']
    vp9 = ['-c:v', 'libvpx-vp9', '-b:v', '150k', '-cpu-used', '5', '-threads', '1', '-auto-alt-ref', '0', '-lag-in-frames', '0',
           '-g', '24', '-pix_fmt', 'yuv420p']
    av1 = ['-c:v', 'libsvtav1', '-preset', '8', '-g', '16', '-svtav1-params', 'lp=1', '-pix_fmt', 'yuv420p']
    lav = []
    for k, (seed, f0) in enumerate(((7, 200), (8, 500), (9, 900))):
        lav += ['-f', 'lavfi', '-i', f'anoisesrc=c=white:a=0.2:r=48000:seed={seed}', '-f', 'lavfi', '-i', f'sine=f={f0}:r=48000']
    fc = ';'.join(f'[{1 + 2 * k}][{2 + 2 * k}]amix=inputs=2:normalize=0,aformat=channel_layouts=stereo[a{k}]' for k in range(3))

    def make(name, venc):
        out = os.path.join(d, name)
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=25', *lav, '-filter_complex', fc, '-map', '0:v', '-map', '[a0]',
            '-map', '[a1]', '-map', '[a2]', '-frames:v', '50', *venc, *opus, '-t', '2.4', out)
        return out
    three_vp9 = make('opus3_vp9.mkv', vp9)
    three_av1 = make('opus3_av1.mkv', av1)
    eight = os.path.join(d, 'opus8_vp9.webm')
    ffq('-i', three_vp9, '-map', '0:v', *[x for k in range(8) for x in ('-map', f'0:a:{k % 3}')], '-c', 'copy', eight)

    def pcm(path, a):
        r = subprocess.run([FF, '-v', 'error', '-i', path, '-map', f'0:a:{a}', '-f', 's16le', '-c:a', 'pcm_s16le', '-'],
                           capture_output=True, env=ENV, timeout=TIMEOUT)
        return r.stdout
    for tool, src, n, tracks in (('vp9tiers.py', three_vp9, 7, 3), ('av1tiers.py', three_av1, 5, 3),
                                 ('vp9tiers.py', eight, 7, 8)):
        stem, ext = os.path.splitext(os.path.basename(src))
        out = os.path.join(d, f'{stem}_{n}{ext}')
        r = run([sys.executable, os.path.join(TOOL, tool), src, str(n), out])
        made = r.returncode == 0 and os.path.exists(out)
        frames = made and frame_md5s(out) == frame_md5s(src)[n:]
        same, notes = 0, []
        for a in range(tracks):
            one_src = os.path.join(d, f'{stem}_only{a % 3}{ext}')
            if not os.path.exists(one_src):
                ffq('-i', src, '-map', '0:v', '-map', f'0:a:{a % 3}', '-c', 'copy', one_src)
            one = os.path.join(d, f'{stem}_only{a % 3}_{n}{ext}')
            if not os.path.exists(one):
                run([sys.executable, os.path.join(TOOL, tool), one_src, str(n), one])
            got, want = (pcm(out, a) if made else b''), (pcm(one, 0) if os.path.exists(one) else b'')
            same += bool(got) and got == want
            if made and got != want:
                notes.append(f'a{a}: {len(got)} vs {len(want)} bytes')
        ok = made and frames and same == tracks and 'Traceback' not in r.stderr
        p_, f_ = report(ok, f'opus_tracks {stem}{ext}', n, f'{tracks} Opus tracks: exit {r.returncode}, file {made}, frames from '
                        f'N exact {frames}, audio tracks decoding as the one-track cut\'s: {same}/{tracks}'
                        + (f' ({"; ".join(notes)})' if notes else '') + ('' if made else f'; {(r.stderr.strip().splitlines() or [""])[-1][:120]}'))
        p, f = p + p_, f + f_
    return p, f


def case_refusal_order(d):
    """Versions 12.4.1 (VP9) and 13.5.1 (AV1): with --refuse-dropped-streams, an N outside the stream is refused with
    the range reason ('N outside the stream'), not the dropped-streams one. Up to 12.4 the VP9 mode named the streams
    first (the AV1 mode already checked the range first). Sources made here: VP9 and AV1 MKV with a subtitle. Both: exit
    3, the range reason, no file."""
    p = f = 0
    srt = os.path.join(d, 'ro.srt')
    open(srt, 'w').write('1\n00:00:00,100 --> 00:00:00,500\nhello\n')
    for tool, venc in (('vp9tiers.py', ['-c:v', 'libvpx-vp9', '-b:v', '100k', '-cpu-used', '8', '-g', '10']),
                       ('av1tiers.py', ['-c:v', 'libsvtav1', '-preset', '10', '-g', '10', '-svtav1-params', 'lp=1'])):
        src = os.path.join(d, f'ro_{tool[:3]}.mkv')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=160x120:r=25', '-i', srt, '-map', '0:v', '-map', '1', '-frames:v', '20',
            *venc, '-pix_fmt', 'yuv420p', '-c:s', 'srt', src)
        out = os.path.join(d, f'ro_{tool[:3]}_out.mkv')
        r = run([sys.executable, os.path.join(TOOL, tool), src, '999', out, '--refuse-dropped-streams'])
        line = next((ln for ln in r.stderr.splitlines() if ln.startswith('REFUSED: ')), '')
        ok = r.returncode == 3 and line.startswith('REFUSED: N outside the stream') and not os.path.exists(out)
        p_, f_ = report(ok, f'refusal_order {tool[:3]}', 999, f'--refuse-dropped-streams, a subtitle in the source: exit '
                        f'{r.returncode}, "{line[:90]}", no file {not os.path.exists(out)}')
        p, f = p + p_, f + f_
    return p, f


def case_join_track_identity(d):
    """Version 11.8.3: a join (--ranges) of a source with two audio tracks of the same codec and language, one of which
    has no audio in one range: it starts after that range's end (new in 11.8.2) or ends before that range starts. Each
    output audio track must hold only its own source track (an empty edit where it has no audio), in source order. Up
    to 11.8.2 the ranges' tracks were matched by (type, codec, language) in order, so the range's one surviving track
    was written into the first output track (exit 0, no warning): output track 1 played the other track's sound there.
    Made here: 120 frames at 30 fps, AAC 'und' tracks of a 440 Hz sine (track 1) and an 880 Hz sine (track 2); track 1
    starts at 2.0 s, or (second source) ends at 2.0 s; ranges 10-40 and 80-110. Measure: each output audio track decoded
    by ffmpeg (edit lists applied), its zero crossings per second over its first and its second half."""
    p = f = 0
    for tag, a1 in (('starts_late', ['-itsoffset', '2.0', '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=2']),
                    ('ends_early', ['-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=2'])):
        src = os.path.join(d, f'jti_{tag}.mp4')
        ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', *a1, '-f', 'lavfi', '-i', 'sine=f=880:r=48000:d=4',
            '-map', '0:v', '-map', '1:a', '-map', '2:a', '-frames:v', '120', '-c:v', 'libx264', '-preset', 'fast',
            '-x264-params', 'bframes=2:keyint=30:min-keyint=30:scenecut=0', '-c:a', 'aac', src)
        base = os.path.join(d, f'jti_{tag}')
        a = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), src, '10', base + '.h264', '--ranges=10-40,80-110'])
        b = run([sys.executable, os.path.join(TOOL, 'mux.py'), base + '.h264', src, base + '.mp4']) if a.returncode == 0 else a
        rates = []
        if b.returncode == 0:
            with av.open(base + '.mp4') as c:
                n_audio = len(c.streams.audio)
            for k in range(n_audio):
                r = subprocess.run([FF, '-v', 'error', '-i', base + '.mp4', '-map', f'0:a:{k}', '-ac', '1', '-f', 's16le',
                                    '-c:a', 'pcm_s16le', '-ar', '48000', '-'], capture_output=True, env=ENV, timeout=TIMEOUT)
                x = struct.unpack(f'<{len(r.stdout) // 2}h', r.stdout[:len(r.stdout) // 2 * 2])
                halves = (x[:len(x) // 2], x[len(x) // 2:])
                rates.append([round(sum(1 for u, v in zip(h, h[1:]) if (u < 0) != (v < 0)) * 48000 / max(len(h), 1))
                              for h in halves])
        want = [440 * 2, 880 * 2]  # zero crossings per second of each source track
        ok = (b.returncode == 0 and len(rates) == 2 and 'Traceback' not in b.stderr
              and all(abs(r_ - w) <= 0.05 * w for rr, w in zip(rates, want) for r_ in rr))
        p_, f_ = report(ok, f'join_track_identity_{tag}', 10, f'pcmcut/mux exit {a.returncode}/{b.returncode}; output audio '
                        f'tracks\' zero crossings per s, first half / second half: {rates} (want {want[0]} on track 1, '
                        f'{want[1]} on track 2)')
        p, f = p + p_, f + f_
    return p, f


def case_smart_interlaced(d):
    """Version 11.8.3: --speed above 0 on an interlaced source (frame_mbs_only_flag = 0) is refused as the exact method
    (--speed=0) refuses it: exit 3, the same REFUSED line, nothing written. Up to 11.8.2 a cut with no keyframe after N
    was written as a smart cut whose re-encoded frames are coded progressive (a cut with a keyframe after N was already
    refused, by the copy piece). Made here: 60 frames of x264 interlaced (top field first), keyframes at 0 and 30; N=45
    (no keyframe after it) and N=10 (one after it)."""
    p = f = 0
    mp4 = os.path.join(d, 'smart_il.mp4')
    ffq('-f', 'lavfi', '-i', 'testsrc2=s=320x240:r=30,format=yuv420p', '-frames:v', '60', '-c:v', 'libx264', '-preset',
        'fast', '-flags', '+ilme+ildct', '-x264-params', 'interlaced=1:tff=1:bframes=2:keyint=30:min-keyint=30:scenecut=0', mp4)
    cal = os.path.join(d, 'smart_il-speed.json')
    for n in (45, 10):
        lines, outs = [], []
        for V in (0, 100):
            base = os.path.join(d, f'smart_il_{n}_{V}')
            r = run([sys.executable, os.path.join(TOOL, 'pcmcut.py'), mp4, str(n), base + '.h264', f'--speed={V}',
                     f'--calibration={cal}'])
            lines.append((r.returncode, next((ln for ln in r.stderr.splitlines() if ln.startswith('REFUSED: ')), ''),
                          'Traceback' in r.stderr))
            outs += [x for x in (base + '.h264', base + '.h264.aus.json') if os.path.exists(x)]
        ok = (lines[0][0] == lines[1][0] == 3 and lines[0][1] == lines[1][1] and 'interlaced' in lines[1][1]
              and not lines[1][2] and not outs)
        p_, f_ = report(ok, 'smart_interlaced', n, f'--speed=0 exit {lines[0][0]} "{lines[0][1][:60]}"; --speed=100 exit '
                        f'{lines[1][0]} "{lines[1][1][:60]}", traceback {lines[1][2]}; files written {outs}')
        p, f = p + p_, f + f_
    return p, f


def main():
    argv = sys.argv
    opt = lambda k, dflt=None: argv[argv.index(k) + 1] if k in argv else dflt
    keep, source, step = opt('--keep'), opt('--source'), int(opt('--step', 10))
    d = keep or tempfile.mkdtemp(prefix='selfcheck-')
    os.makedirs(d, exist_ok=True)
    t0 = time.time()
    print(f'ffmpeg: {run([FF, "-version"]).stdout.splitlines()[0]}')
    print(f'python {sys.version.split()[0]}, PyAV {av.__version__}')
    passed = failed = refused = 0
    if source:
        name = os.path.splitext(os.path.basename(source))[0][:20]
        h264 = annexb(d, name, source)
        want_md5, (want_t, audio) = frame_md5s(source), frame_times(source)
        raw = frame_md5s(h264)
        if not (len(want_md5) == len(want_t) == len(raw)):
            # e.g. a raw conformance stream wrapped with `ffmpeg -r 30 -i x.264 -c copy x.mp4` can get colliding
            # timestamps, and then the MP4 shows fewer frames than its own stream holds
            sys.exit(f'the source MP4 shows {len(want_md5)} frames (ffmpeg) / {len(want_t)} (PyAV), but its video '
                     f'stream decodes to {len(raw)}: its timestamps are off, so a frame comparison would be meaningless')
        p, f, r = check(d, name, source, h264, range(0, len(want_md5), step), want_md5, want_t, audio, True)
        passed, failed, refused = p, f, r
    else:
        srcs = {}
        for name, vf, x264, audio, ns in CASES:
            mp4 = make_source(d, name, vf, x264, audio)
            h264 = srcs[name] = annexb(d, name, mp4)
            want_md5, (want_t, _) = frame_md5s(mp4), frame_times(mp4)
            p, f, _ = check(d, name, mp4, h264, ns, want_md5, want_t, audio, False)
            passed, failed = passed + p, failed + f
        # negative control: a raw copy of frame N alone, without rebuilding the reference buffer, must drift
        name, ns = NEG
        mp4 = os.path.join(d, name + '.mp4')
        for n in ns:
            out, note, _, _ = cut(d, name, mp4, srcs[name], n, extra=['--only-cut'])
            if out:
                break
        want = frame_md5s(mp4)[n:]
        diff = sum(1 for a, b in zip(frame_md5s(out), want) if a != b) if out else None
        passed, failed = passed + bool(diff), failed + (not diff)
        print(f'{"PASS" if diff else "FAIL"}    negative control     N={n:<4d} frame N alone (--only-cut): '
              f'{diff} of {len(want)} frames differ (must be > 0)')
        for c in (case_streams, case_decode_gap, case_implicit_priming, case_chromium_warning,
                  lambda d: case_n0_copy(d, srcs), case_keyframes, case_damaged, case_mux_doc,
                  lambda d: case_decode_start(d, srcs), case_languages, lambda d: case_parse(d, srcs),
                  lambda d: case_mp4_input(d, srcs), case_dropped_refusals, case_sei_truncated,
                  case_bounded_mux, case_streamed_mux, case_end_point, case_join, case_smart_cut,
                  case_smart_sources, case_skip_list, case_vp9, case_av1, case_av1_sb128, case_av1_inter,
                  case_remux_in, case_ts_contradict, case_av_audio, case_join_lost_streams, case_audio_after_end,
                  case_smart_end, case_opus_tracks, case_refusal_order, case_join_track_identity,
                  case_smart_interlaced):
            p, f = c(d)
            passed, failed = passed + p, failed + f
    print(f'{passed} passed, {failed} failed' + (f', {refused} refused' if source else '')
          + f' in {time.time() - t0:.1f} s' + (f'; files kept in {d}' if keep else ''))
    if not keep:
        shutil.rmtree(d, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
