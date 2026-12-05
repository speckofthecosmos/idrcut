"""T3 join for mux.py (docs/design/end-points-and-joins.md sections 5, 6, 7): called by mux.py when CUT.h264.aus.json holds
a join (`pcmcut.py IN A1 OUT --ranges=A1-B1,...`). Each range is muxed as its lone cut by mux.py itself (the range's own
.h264 and .aus.json, exactly what `pcmcut.py IN A_i OUT --end=B_i` writes), so every range's timing, audio pre-roll,
end trim and subtitle clip are the end-point code's, unchanged. The k per-range MP4s are then laid one after another on
each track's media timeline (range i shifted by O_i: its first decode and composition times at or after the end of range
i-1's last sample) and written with libavformat (PyAV, stream copy); the edit lists are then rewritten by hand
(libavformat's mov muxer writes at most one edit per track; MP4Box's -edits would do it but GPAC is not available here):
the video `elst` gets one entry per range (media_time = O_i + the range's own media time, duration = the range's own
exact duration), every audio track one entry per range with the same duration as the video entry (an empty entry where
the track has no packets in that range), so each range starts at the same presentation time on every track. mov_text
cues are moved onto the output timeline (range i's presentation start P_i plus their time in the range), with an empty
sample after each range's last cue; no subtitle edit list. Movie timescale = the video track's timescale.
Video placement (v9.8): ffmpeg's mov demuxer places a later entry by the decode time of its first in-edit sample, so each
range's composition times are laid later than its decode times by delta_i = max_j e_j - e_i (e_i = the range's media time
minus that sample's decode time); every range then has the same e and ffmpeg shows every frame at its edit-list time.
Chromium play-through (T9, v11.3): the written file's video tables are then re-laid as layout JPR (docs/design/skip-list.md
section 5: _join_layout; rules 3 and 4 and the timescale rule are the skip list's functions), so that the hidden pre-roll
of ranges 2..k and the hidden pictures before each join carry timestamps Chromium's renderer drops.
Seeks from a join on (T9, v11.4, _join_seek_order): the earlier range's decode-last shown sample is kept under the join in
ffmpeg's index time where a few ticks do it; where not, `video_layout.seek_unordered` and a WARNING line name the join.
Audio: the JSON summary's `audio_head_ffmpeg` gives, per range, the head ffmpeg drops at a later entry (it starts at its
first whole packet; only the first entry is trimmed), i.e. how early that range's audio plays in ffmpeg-based players.
Refused (exit 3): --match-implicit-priming; any range's own refusal (`range i [A,B]: ` + its text); a video duration
that is not a whole number of movie ticks; a track whose timescale differs between ranges."""
import json, os, struct, subprocess, sys, tempfile, shutil
from fractions import Fraction


def _refuse(msg):
    sys.stderr.write('REFUSED: ' + msg + '\n')
    return 3


def _boxes(b, start, end):
    i = start
    while i + 8 <= end:
        size, typ, hdr = int.from_bytes(b[i:i + 4], 'big'), b[i + 4:i + 8], 8
        if size == 1:
            size, hdr = int.from_bytes(b[i + 8:i + 16], 'big'), 16
        elif size == 0:
            size = end - i
        yield typ, i, size, hdr
        i += size


def _kid(b, o, s, h, typ):
    return next(((o2, s2, h2) for t, o2, s2, h2 in _boxes(b, o + h, o + s) if t == typ), None)


def _moov(path):
    """(moov offset, moov bytes): the moov must be the file's last top-level box (libavformat's default layout)"""
    with open(path, 'rb') as f:
        size, i, top = os.fstat(f.fileno()).st_size, 0, []
        while i + 8 <= size:
            f.seek(i)
            h = f.read(16)
            n = int.from_bytes(h[:4], 'big')
            if n == 1: n = int.from_bytes(h[8:16], 'big')
            elif n == 0: n = size - i
            top.append((h[4:8], i, n))
            i += n
        mo = [x for x in top if x[0] == b'moov']
        if not mo or mo[-1] != top[-1]:
            raise RuntimeError('the moov box is not the last box of the file')
        f.seek(mo[0][1])
        return mo[0][1], f.read(mo[0][2])


def _info(path):
    """movie timescale; per track_ID: media timescale and sync sample numbers (None: every sample is a sync sample)"""
    _, m = _moov(path)
    mv = _kid(m, 0, len(m), 8, b'mvhd')
    body = m[mv[0] + mv[2]:]
    mts = int.from_bytes(body[20:24] if body[0] == 1 else body[12:16], 'big')
    tracks = {}
    for t, o, s, h in _boxes(m, 8, len(m)):
        if t != b'trak': continue
        th = _kid(m, o, s, h, b'tkhd'); tb = m[th[0] + th[2]:]
        tid = int.from_bytes(tb[20:24] if tb[0] == 1 else tb[12:16], 'big')
        md = _kid(m, o, s, h, b'mdia')
        mh = _kid(m, *md, b'mdhd'); mb = m[mh[0] + mh[2]:]
        ts = int.from_bytes(mb[20:24] if mb[0] == 1 else mb[12:16], 'big')
        stbl = _kid(m, *_kid(m, *md, b'minf'), b'stbl')
        ss = _kid(m, *stbl, b'stss')
        sync = None
        if ss:
            sb = m[ss[0] + ss[2]:ss[0] + ss[1]]
            n = int.from_bytes(sb[4:8], 'big')
            sync = set(struct.unpack(f'>{n}I', sb[8:8 + 4 * n]))
        tracks[tid] = dict(ts=ts, sync=sync)
    return mts, tracks


def _write_edits(path, edits, movie_ts):
    """replace the edts of every track in `edits` ({track_ID: [(duration in movie ticks, media_time)], or None: no
    edts}); tkhd durations become the sum of the entries, mvhd's timescale movie_ts and its duration the longest track.
    The moov is the file's last box: it is rewritten in place and no chunk offset moves."""
    off, m = _moov(path)

    def box(typ, payload):
        return struct.pack('>I4s', 8 + len(payload), typ) + payload
    total, kids = {}, []
    for t, o, s, h in _boxes(m, 8, len(m)):
        raw = m[o:o + s]
        if t == b'trak':
            th = _kid(m, o, s, h, b'tkhd'); tb = bytearray(m[th[0] + th[2]:th[0] + th[1]])
            tid = int.from_bytes(tb[20:24] if tb[0] == 1 else tb[12:16], 'big')
            if tid in edits:
                ents, parts = edits[tid], []
                for t2, o2, s2, h2 in _boxes(m, o + h, o + s):
                    if t2 == b'edts': continue
                    if t2 == b'tkhd' and ents:
                        d = sum(e[0] for e in ents)
                        if tb[0] == 1: struct.pack_into('>Q', tb, 28, d)
                        else: struct.pack_into('>I', tb, 20, d)
                        total[tid] = d
                        parts.append(m[o2:o2 + h2] + bytes(tb))
                        v1 = any(e[0] >= 1 << 32 or not -(1 << 31) <= e[1] < 1 << 31 for e in ents)
                        el = bytes([1 if v1 else 0, 0, 0, 0]) + struct.pack('>I', len(ents)) + b''.join(
                            struct.pack('>QqhH' if v1 else '>IihH', e[0], e[1], 1, 0) for e in ents)
                        parts.append(box(b'edts', box(b'elst', el)))
                        continue
                    parts.append(m[o2:o2 + s2])
                raw = box(b'trak', b''.join(parts))
        kids.append((t, raw))
    out = []
    for t, raw in kids:
        if t == b'mvhd':
            r, d = bytearray(raw), max(total.values(), default=0)
            if r[8] == 1:
                struct.pack_into('>I', r, 8 + 20, movie_ts); struct.pack_into('>Q', r, 8 + 24, d)
            else:
                struct.pack_into('>I', r, 8 + 12, movie_ts); struct.pack_into('>I', r, 8 + 16, d)
            raw = bytes(r)
        out.append(raw)
    with open(path, 'r+b') as f:
        f.seek(off)
        f.write(box(b'moov', b''.join(out)))
        f.truncate()


def _ffmpeg_audio(path, tid, T, entries, P, vts, lead=0):
    """what libavformat (the same build as PyAV's) does with the join's audio track `tid`: replays its demuxer on the written
    file (mov.c mov_fix_index: discarded packets, skip_samples on the first entry) and returns, per range, how early the
    range's audio is in the decoded stream (samples, positive = early: the sample at the entry's media_time is decoded
    `samples` before the range's presentation start), and the decoded sample count. Measured, not modelled, so PCM
    chunking, Opus pre-skip and priming are whatever the demuxer does with them. `entries`: per range
    {range, mt (media_time of its entry), gap (its empty entries before it, video ticks), sr}. `lead`: the track's
    leading empty entries (video ticks), which ffmpeg turns into the stream's start time, so the offset is in the
    times a player shows: range i's media entry is meant at P_i + gap_i and decoded sample d plays at lead + d."""
    import av
    sr = entries[0]['sr']
    ts = None
    by_pos = {o: k for k, o in enumerate(T['offsets'])}
    kept, D, rem, last = [], 0, 0, (None,)
    with av.open(path) as c:
        st = next((s for s in c.streams if s.index + 1 == tid), None)
        if st is None:
            return dict(ranges=None, samples=None, note='track not found by libavformat')
        ts = st.time_base.denominator if st.time_base.numerator == 1 else None
        if ts is None:
            return dict(ranges=None, samples=None, note=f'time base {st.time_base}')
        for pk in c.demux(st):
            if pk.size == 0:
                continue
            k = by_pos.get(pk.pos)
            if k is None:
                return dict(ranges=None, samples=None, note=f'packet at byte {pk.pos} is not a sample start')
            # the packet's decoded length: the stts durations of the table samples its bytes hold (one sample, or a
            # chunk of PCM samples); its demuxed duration is not used (mov_fix_index sets an entry's last one to fit)
            k2, dur = k, 0
            while k2 < T['n'] and T['offsets'][k2] < pk.pos + pk.size:
                dur += T['dur'][k2]
                k2 += 1
            end = 0
            if pk.has_sidedata('skip_samples'):  # libavcodec's skip: counted from this packet's first sample on
                b = bytes(pk.get_sidedata('skip_samples'))
                rem, end = int.from_bytes(b[0:4], 'little'), int.from_bytes(b[4:8], 'little')
            n = Fraction(dur * sr, ts)
            if n.denominator != 1:
                return dict(ranges=None, samples=None, note=f'packet duration {dur} is not whole samples')
            n = int(n)
            skip = min(rem, n)
            rem -= skip
            if pk.is_discard:  # decoded, output dropped (it still uses up the skip)
                continue
            # media time of the packet's first decoded sample, its end, decoded position of that sample
            kept.append((T['dts'][k] + Fraction(skip * ts, sr), T['dts'][k] + dur, D))
            D += n - skip - end
            prev, last = (last[0] if kept[1:] else None), (pk, n, skip, end)
        # the stream's last packet decodes to the codec's full frame even where its stts duration is shorter (a source's
        # own last AAC frame, 768 of 1024): its decoded length is taken by decoding that packet after the one before it
        # (a fresh Opus decoder trims its first frame)
        if kept:
            pk, n, skip, end = last
            try:
                ctx = av.CodecContext.create(st.codec_context.name, 'r')
                if st.codec_context.extradata: ctx.extradata = st.codec_context.extradata
                ctx.sample_rate, ctx.layout = st.codec_context.sample_rate, st.codec_context.layout
                if prev is not None: ctx.decode(av.Packet(bytes(prev)))
                got = sum(f.samples for f in ctx.decode(av.Packet(bytes(pk)))) + sum(f.samples for f in ctx.decode(None))
                if got > n:
                    D += got - n
            except Exception:
                pass
    out = []
    for e in entries:
        x = next(((m0, m1, d) for m0, m1, d in kept if m1 > e['mt']), None)
        if x is None:
            out.append(dict(range=e['range'], samples=None, ms=None))
            continue
        m0, _, d = x
        pos = Fraction((P[e['range'] - 1] + e.get('gap', 0) - lead) * sr, vts)  # where its media entry is meant to play
        lag = pos - (d + Fraction((e['mt'] - m0) * sr, ts))
        out.append(dict(range=e['range'], samples=int(round(lag)), ms=round(float(lag * 1000 / sr), 1)))
    return dict(ranges=out, samples=D, note='measured through libavformat on the output')


def _avcc_sets(x):
    """SPS and PPS NAL units of an AVCDecoderConfigurationRecord"""
    out, o = [], 6
    try:
        for cnt_mask in (0x1f, 0xff):
            c = x[o - 1] & cnt_mask
            for _ in range(c):
                n = int.from_bytes(x[o:o + 2], 'big'); out.append(bytes(x[o + 2:o + 2 + n])); o += 2 + n
            o += 1
    except IndexError:
        return []
    return out


def _ps_union(st, s, outs):
    """when a range's lone cut lists parameter sets that range 1's avcC lacks (a smart range's head), the output's avcC
    lists them all; nothing changes otherwise (every exact range carries range 1's sets)"""
    import av
    have = _avcc_sets(s.codec_context.extradata or b'')
    extra = []
    for o in outs[1:]:
        with av.open(o) as c:
            for n in _avcc_sets(c.streams.video[0].codec_context.extradata or b''):
                if n not in have and n not in extra: extra.append(n)
    if extra:
        ps = have + extra
        spss, ppss = [n for n in ps if n[0] & 0x1f == 7], [n for n in ps if n[0] & 0x1f == 8]
        b = bytearray([1, spss[0][1], spss[0][2], spss[0][3], 0xFF, 0xE0 | len(spss)])  # as mux.py make_avcc
        for n in spss: b += len(n).to_bytes(2, 'big') + n
        b.append(len(ppss))
        for n in ppss: b += len(n).to_bytes(2, 'big') + n
        if spss[0][1] in (100, 110, 122, 144): b += bytes([0xFC | 1, 0xF8, 0xF8, 0])
        st.codec_context.extradata = bytes(b)


def _preroll_scale(nmax, vt):
    """docs/design/skip-list.md rule 3's timescale rule (shared by the skip list and the join): the factor for the video
    media timescale that puts the longest pre-roll's ticks (with the spike's margin of 2) inside 1 ms"""
    return max(1, -(-1000 * (nmax + 2) // vt)) if nmax else 1


def _lay_preroll(dts, cts, K, s, lo, f, wins=()):
    """rules 2, 3 and 4 for one later range, in place (shared by the skip list and the join). K..s-1: the hidden
    pre-roll in decode order, s the range's first in-edit sample, lo the composition time of its first shown frame,
    f one frame. `wins` (the join): edit windows whose samples rule 4 leaves alone."""
    npre = s - K
    order = sorted(range(K, s), key=cts.__getitem__)
    for j in range(npre): dts[K + j] = dts[s] - npre + j          # rule 2
    for rank, q in enumerate(order): cts[q] = lo - f - npre + rank  # rule 3
    late = sorted((q for q in range(s + 1, len(cts)) if lo - f < cts[q] < lo
                   and not any(a <= cts[q] < b for a, b in wins)), key=cts.__getitem__)
    for rank, q in enumerate(late): cts[q] = lo - f + rank         # rule 4


def _whole_frame_shift(dts, cts, fd):
    """rule 6 (shared): the whole frames every composition time has to move later so that no offset is negative"""
    x = max(0, max(a - b for a, b in zip(dts, cts)))
    return -(-x // fd) * fd


def _join_seek_order(dts, cts, s0, K, s, B, f, win, wins):
    """T9, v11.4 (in place, one join): ffmpeg's mov demuxer seeks by a binary search over its index, whose time for a
    shown sample of the earlier range is dts - dts(s0) and for the later range's first in-edit sample the earlier
    window's length (mov.c mov_fix_index, mov_seek_stream; seek.c ff_index_search_timestamp). A shown sample of the
    earlier range at or past that length leaves the index unsorted at the join: a search for a time from the join on
    that probes it starts decoding at the earlier range's keyframe, and B (lengthened by 5a and rule 2's move) then
    covers the target. So the earlier range's decode-last shown sample D is brought one tick under the window's
    length: the x ticks are taken from B's duration above its slot f (when B is decoded before D), then from hidden
    samples of the earlier range decoded before D (each keeps one tick), and given to the hidden sample that follows
    D (K, or a hidden sample of the earlier range's tail). No shown sample other than B changes its duration; no
    composition time moves. K's index time goes x ticks further under the join (design section 4: a pre-roll decode
    span of a frame gives wrong seeks before the join), so this is done only while pre-roll + x stays within a
    quarter of the slot f; otherwise, or when the ticks cannot be taken, nothing is changed.
    Returns (ticks given, ticks the index stays unsorted by at this join: 0 when it is sorted)."""
    a, b = win
    D = max(q for q in range(s0, K) if a <= cts[q] < b)
    x = dts[D] - dts[s0] - (b - a - 1)
    if x <= 0: return 0, 0
    if (s - K if D + 1 == K else 0) + x > f // 4: return 0, x
    hidden = lambda q: not any(lo <= cts[q] < hi for lo, hi in wins)
    was, left = dts[s0:D + 2], x
    for q in ([B] if B < D else []) + [q for q in range(D - 1, s0, -1) if q != B and hidden(q)]:
        t = min(left, dts[q + 1] - dts[q] - (f if q == B else 1))
        if t > 0:
            for j in range(q + 1, D + 2): dts[j] -= t
            left -= t
        if not left: return x, 0
    dts[s0:D + 2] = was
    return 0, x


def _join_layout(path, mts):
    """T9, layout JPR (docs/design/skip-list.md section 5, join: rules 3, 4, 5 and 5a) on the join main() has just
    written with the v9.11 tables: returns (video track_ID, stts durations, ctts offsets, timescale factor, video edit
    entries, info) for _rewrite_video and _write_edits, or raises _Refusal when the layout cannot be expressed (the
    file then stays as v9.11 wrote it). Per later range i: K = the keyframe of its hidden pre-roll, s = its first
    in-edit sample in decode order, n = s - K, f = the display slot of range i-1's last shown frame B. Rule 5 wants
    f + n + 1 ticks between range i-1's window and range i's first frame; what is missing (G) is made by 5a: every
    sample from K on moves G later on both timelines (and the later entries with it), the samples decoded between B
    and K move G later in decode time only, so the G lands on B's decode duration. Then rules 2, 3 and 4. Where rule
    2 moves K later than v9.11 had it (v9.11 put a decode gap on the pre-roll's first sample), the samples decoded
    between B and K move with it, so that gap lands on B's duration too and no other shown sample gets longer."""
    T = _skip_tables(path)
    vid = next(t for t in T if T[t]['kind'] == b'vide' and T[t]['n'])
    V = T[vid]; vt, n = V['ts'], V['n']
    el = [(e[0], e[1]) for e in (V['elst'] or [])]
    if len(el) < 2 or any(m == -1 for _, m in el):
        raise _Refusal('the video track does not have one media entry per range')
    dts, cts = list(V['dts']), [d + c for d, c in zip(V['dts'], V['off'])]
    wins = [(m, m + du * vt // mts) for du, m in el]
    pr = []
    for lo, hi in wins:
        s = min(q for q in range(n) if lo <= cts[q] < hi)
        pr.append((max(x - 1 for x in V['sync'] if x - 1 <= s) if V['sync'] else s, s))
    scale = _preroll_scale(max(s - K for K, s in pr[1:]), vt)
    if scale > 1:
        dts = [x * scale for x in dts]; cts = [x * scale for x in cts]
        wins = [(a * scale, b * scale) for a, b in wins]; el = [(du, m * scale) for du, m in el]
    room, last_shown, slot, given, unordered = [], [], [], [], []
    for i in range(1, len(pr)):
        K, s = pr[i]
        B = max((q for q in range(pr[i - 1][1], K) if wins[i - 1][0] <= cts[q] < wins[i - 1][1]), key=cts.__getitem__)
        f = wins[i - 1][1] - cts[B]
        G = max(0, f + (s - K) + 1 - (wins[i][0] - wins[i - 1][1]))
        if G:  # rule 5a
            for q in range(B + 1, K): dts[q] += G
            for q in range(K, n): dts[q] += G; cts[q] += G
            wins = wins[:i] + [(a + G, b + G) for a, b in wins[i:]]; el = el[:i] + [(du, m + G) for du, m in el[i:]]
        if s > K:
            was = dts[K]
            _lay_preroll(dts, cts, K, s, wins[i][0], f, wins)
            for q in range(B + 1, K): dts[q] += dts[K] - was
        g, u = _join_seek_order(dts, cts, pr[i - 1][1], K, s, B, f, wins[i - 1], wins)
        given.append(g); unordered.append(u)
        room.append(G); last_shown.append(B); slot.append(f)
    X = _whole_frame_shift(dts, cts, slot[0])  # whole frames of range 1's last shown frame
    cts = [c + X for c in cts]
    el = [(du, m + X) for du, m in el]; wins = [(a + X, b + X) for a, b in wins]
    dur = [dts[q + 1] - dts[q] for q in range(n - 1)] + [V['dur'][-1] * scale]
    off = [c - t for c, t in zip(cts, dts)]
    if min(off) < 0 or min(dur) < 1:
        raise _Refusal('a negative composition offset or a decode duration under one tick')
    if (scale > 1 and V['mdhd_v'] == 0 and (vt * scale >= 1 << 32 or V['mdur'] * scale >= 1 << 32)) \
            or max(dur) >= 1 << 32 or max(off) >= 1 << 31:
        raise _Refusal(f'the video timescale multiplied by {scale} does not fit 32 bits')
    # v9.11's invariant, restated for JPR and recomputed on these tables: every shown sample ends (composition time +
    # decode duration) at or before the next shown composition time of its range, the range's display-last sample B_i
    # excepted for i < k: B_i carries the room (5a) and lasts at most one frame slot + its room + what rule 2 moved
    inv = 0
    for i, (a, b) in enumerate(wins):
        sh = sorted((cts[q], dur[q]) for q in range(n) if a <= cts[q] < b)
        inv += sum(1 for (c0, d0), (c1, _) in zip(sh, sh[1:]) if c0 + d0 > c1)
    return vid, dur, off, scale, el, dict(
        layout='JPR', timescale_factor=scale, video_timescale=vt * scale, preroll=[s - K for K, s in pr],
        room_added=room, whole_frame_shift=X, last_shown_duration=[dur[q] for q in last_shown], invariant_broken=inv,
        last_shown_slot=slot, seek_order_ticks=given, seek_unordered=unordered)


def main(inp, orig, outp, meta, track_tables):
    if '--match-implicit-priming' in sys.argv:
        return _refuse('--match-implicit-priming applies to one range only')
    import av
    ranges = meta['ranges']
    opts = [a for a in sys.argv[1:] if a.startswith('--')]
    me = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'mux.py')
    td = tempfile.mkdtemp(prefix='mux-join-')
    warnings = []

    def warn(msg):
        warnings.append(msg)
        sys.stderr.write('WARNING: ' + msg + '\n')
    try:
        # 1. every range muxed as its lone cut (mux.py on the range's own .h264 / .aus.json)
        outs, summaries = [], []
        with open(inp, 'rb') as f:
            for i, r in enumerate(ranges):
                h = os.path.join(td, f'range{i + 1}.h264')
                f.seek(r['byte_start'])
                with open(h, 'wb') as g: g.write(f.read(r['byte_end'] - r['byte_start']))
                with open(h + '.aus.json', 'w') as g: json.dump(r['cut'], g)
                o = os.path.join(td, f'range{i + 1}.mp4')
                p = subprocess.run([sys.executable, me, h, orig, o, *opts], capture_output=True, text=True)
                ref = [l_[9:] for l_ in p.stderr.splitlines() if l_.startswith('REFUSED: ')]
                if p.returncode == 3 and ref:
                    return _refuse(f'range {i + 1} [{r["A"]},{r["B"]}]: ' + ref[0])
                if p.returncode:
                    sys.stderr.write(p.stderr)
                    return p.returncode
                for l_ in p.stderr.splitlines():
                    if l_.startswith('WARNING: '):
                        warn(f'range {i + 1}: {l_[9:]}')
                summaries.append(json.loads(p.stdout.strip().splitlines()[-1]))
                outs.append(o)
        tabs = [track_tables(o) for o in outs]
        infos = [_info(o) for o in outs]
        conts = [av.open(o) for o in outs]

        # 2. streams matched across ranges by the source stream each lone cut's stream comes from (mux.py writes the
        # video, then the audio tracks it carries, then the mov_text tracks it carries, each in source order; its JSON
        # names them); a stream a range lacks gets an empty entry there (an audio track that ends before that range
        # starts, or starts after its end, which mux.py omits). The output's tracks are in that order too, so a track a
        # range lacks keeps its place. Up to 11.8.2 they were matched by (type, codec, language) in order, which put a
        # range's track into another track's place when two tracks share those and one of them is missing from a range,
        # and a track missing from range 1 came after the others.
        def sources(c, sm):
            dropped = {x['stream'] for x in sm.get('dropped_streams', []) if x.get('type') == 'subtitle'}
            aud = [x['stream'] for x in sm.get('audio', []) if 'omitted' not in x]
            sub = [x['stream'] for x in sm.get('subtitles', []) if x['stream'] not in dropped]
            if [s.type for s in c.streams] != ['video'] + ['audio'] * len(aud) + ['subtitle'] * len(sub):
                return None
            return [-1] + aud + sub
        per, first = [], {}
        for r_, (c, sm) in enumerate(zip(conts, summaries)):
            ids = sources(c, sm)
            if ids is None:
                return _refuse(f'range {r_ + 1}: the lone cut\'s streams do not match the source streams its JSON names')
            per.append([((s.type, i), s) for s, i in zip(c.streams, ids)])
            for t, s in per[-1]:
                first.setdefault(t, s)
        order = sorted(first, key=lambda t: (('video', 'audio', 'subtitle').index(t[0]), t[1]))
        # key: (type, codec, language, source stream; -1 for the video)
        out_streams = [((t[0], first[t].codec_context.name, first[t].metadata.get('language'), t[1]), first[t]) for t in order]
        rmap = [{order.index(t): s for t, s in pr} for pr in per]
        vj = next(j for j, (k_, _) in enumerate(out_streams) if k_[0] == 'video')
        vts = infos[0][1][rmap[0][vj].index + 1]['ts']

        # 3. each range's video entry: the lone cut's own (exact with an end point, whose movie timescale is the video's)
        segs, vmt, lead, vtab = [], [], [], []
        for r_, (tab, (mts, tinfo), mp) in enumerate(zip(tabs, infos, rmap)):
            tid = mp[vj].index + 1
            T = tab[tid]
            if tinfo[tid]['ts'] != vts:
                return _refuse(f'range {r_ + 1}: video timescale {tinfo[tid]["ts"]} differs from range 1\'s {vts}')
            if any(e[1] == -1 for e in (T['elst'] or [])):
                return _refuse(f'range {r_ + 1}: the video track of the lone cut starts with an empty edit')
            media = [e for e in (T['elst'] or []) if e[1] != -1]
            mt = media[0][1] if media else min(T['cts'])
            seg = Fraction(media[0][0] * vts, mts) if media else None
            if seg is None or seg.denominator != 1:
                if ranges[r_].get('d_max') is not None:
                    return _refuse(f'edit entry {r_ + 1} is not a whole number of movie ticks')
                # B = the last frame (no end point filtered): every sample from mt on is shown, to its end
                seg = Fraction(max(c + d for c, d in zip(T['cts'], T['dur']) if c >= mt) - mt)
            segs.append(int(seg)); vmt.append(mt)
            # ffmpeg's mov demuxer (mov.c mov_fix_index) gives an entry's first in-edit sample in decode order the
            # entry's start as its decode time and shifts the whole track once so that entry 1 starts at 0: range i is
            # shown at entry start + (t - mt_i) + (e_i - e_1), e_i = mt_i - that sample's decode time
            k0 = next((k for k in range(T['n']) if mt <= T['cts'][k] < mt + seg), None)
            if k0 is None:
                return _refuse(f'range {r_ + 1}: no video sample inside its edit entry')
            # Chromium (v9.10): after a seek its video renderer drops a decoded frame only when its timestamp plus its
            # frame duration (the packet's stts duration) is before the seek target (video_renderer_impl.cc
            # IsBeforeStartTime), so a shown sample whose decode duration is longer than its display slot is shown in
            # place of the frames after it (the lone cut's pre-roll stretch, 2059 ticks on a01; the bridge from range i's
            # last sample to range i+1's decode times, 9768). So in the join every sample from k0 on gets the decode
            # duration min(its own, the range's median frame duration), decode times are laid from k0 on with those and
            # moved earlier as far as a composition time needs (never later than it); the samples decoded before k0
            # (all hidden) are laid 1 tick apart before it (the v9.9 seek layout: ffmpeg back-dates them by their
            # durations, mov.c fix_index_entry_timestamps). Ranges 2..k: their hidden pictures composed before the entry
            # get composition times just below it, 1 tick apart in their own order (hidden, so no shown time changes;
            # the decoder orders by POC), so range i+1 can start right after range i in decode order without its hidden
            # pictures falling inside range i's edit window.
            n, cts, du = T['n'], list(T['cts']), T['dur']
            win = sorted(du[k] for k in range(n) if mt <= cts[k] < mt + seg)
            nom = win[len(win) // 2]
            # v9.11: never longer than the window's smallest display slot (a 3-frame range's median is a stretched
            # end-point duration: s12_keyint5_bf3 7-9, 780 ticks for 512-tick frames)
            sc = sorted(c for c in cts if mt <= c < mt + seg)
            if len(sc) > 1: nom = min(nom, min(b - a for a, b in zip(sc, sc[1:])) or nom)
            if r_ > 0:
                hb = sorted((k for k in range(n) if cts[k] < mt), key=lambda k: cts[k])
                for q, k in enumerate(hb): cts[k] = mt - len(hb) + q
            nd = [0] * n
            for k in range(k0 + 1, n): nd[k] = nd[k - 1] + min(du[k - 1], nom)
            sh = max(nd[k] - cts[k] for k in range(k0, n))
            for k in range(k0, n): nd[k] -= sh
            for k in range(k0 - 1, -1, -1): nd[k] = min(nd[k + 1] - 1, cts[k])
            # v9.11: range i<k's hidden pictures composed after its window (the end point keeps the references up to the
            # next IDR) get composition times 1 tick apart from the window's end on, in their own order (hidden: no shown
            # time changes; their decode times are before range i's last one, so still at or before them). Range i+1's
            # pictures then need to be composed only after the window, not after those pictures' slots (s1 1-45,135-179:
            # one at 23552 + 512 held range 2's decode times 513 ticks after range 1's last, a shown B-frame bridging B1)
            end = mt + int(seg)
            if r_ < len(ranges) - 1:
                ht = sorted((k for k in range(n) if cts[k] >= end), key=lambda k: cts[k])
                for q, k in enumerate(ht): cts[k] = end + q
                end += len(ht)
            # decode gap to range i+1 (v9.11): the last sample in decode order lasts at most until the next shown frame
            # of its range (a B-frame decoded after B_i is shown before it), so no shown frame bridges to range i+1
            L, gap = n - 1, nom
            if mt <= cts[L] < mt + seg:
                nxt = [cts[k] for k in range(n) if cts[L] < cts[k] < mt + seg]
                if nxt: gap = max(1, min(nom, min(nxt) - cts[L]))
            vtab.append(dict(cts=cts, dts=nd, nom=nom, last=min(du[n - 1], nom), end=end, gap=gap, k0=k0))
            lead.append(mt - nd[k0])
        P = [sum(segs[:i]) for i in range(len(segs))]  # presentation start of each range (movie = video ticks)
        # every range laid with the same e (the largest): its composition times move later by delta_i = max e - e_i
        # against its decode times (ctts offsets only grow), so ffmpeg's placement equals the edit list's
        E = max(lead)
        delta = [E - e for e in lead]

        # 4. the packets of every range on one media timeline per track, and the edit entries
        plan = []  # (dts in seconds, j, range, sample, pts, dts, duration, sync)
        edits = {j: [] for j in range(len(out_streams))}
        offset = {j: 0 for j in range(len(out_streams))}
        tsj, heads = {}, {}
        for r_, (tab, (mts, tinfo), mp) in enumerate(zip(tabs, infos, rmap)):
            for j, (k_, _) in enumerate(out_streams):
                s = mp.get(j)
                if s is None:
                    if k_[0] != 'subtitle': edits[j].append((segs[r_], -1))
                    continue
                tid = s.index + 1
                T, ti = tab[tid], tinfo[tid]
                if tsj.setdefault(j, ti['ts']) != ti['ts']:
                    return _refuse(f'range {r_ + 1}: track {tid} timescale {ti["ts"]} differs from range 1\'s {tsj[j]}')
                ts = ti['ts']
                if k_[0] == 'subtitle':
                    el = T['elst'] or []
                    empty = sum((Fraction(e[0], mts) for e in el if e[1] == -1), Fraction(0))
                    mt = next((e[1] for e in el if e[1] != -1), 0)
                    seg_s, p0, last_end = Fraction(segs[r_], vts), Fraction(P[r_], vts), None
                    for k in range(T['n']):
                        a = Fraction(T['cts'][k] - mt, ts) + empty
                        b = min(a + Fraction(T['dur'][k], ts), seg_s)
                        a = max(a, Fraction(0))
                        if b <= a or T['sizes'][k] <= 2: continue  # empty filler samples are rewritten below
                        start, end = round((p0 + a) * ts), round((p0 + b) * ts)
                        if last_end is not None:
                            if start > last_end:
                                plan.append((Fraction(last_end, ts), j, None, None, last_end, last_end, start - last_end, True))
                            start = max(start, last_end)
                        if end <= start: continue
                        plan.append((Fraction(start, ts), j, r_, k, start, start, end - start, True))
                        last_end = end
                    if last_end is not None:  # the range's last cue ends here
                        plan.append((Fraction(last_end, ts), j, None, None, last_end, last_end, 1, True))
                    continue
                O, sync = offset[j], ti['sync']
                dc = delta[r_] if k_[0] == 'video' else 0  # composition shift against decode (video only)
                cts_r, dts_r, last_du = T['cts'], T['dts'], T['dur'][T['n'] - 1]
                if k_[0] == 'video':
                    V = vtab[r_]
                    cts_r, dts_r, last_du = V['cts'], V['dts'], V['last']
                    # range i: right after range i-1 in decode order (its last sample keeps its own duration where
                    # range i's composition times allow) and after its end in composition order
                    O = 0 if r_ == 0 else max(vend[0] - (min(cts_r) + dc), vend[1] + vend[2] - min(dts_r))
                nd = [d + O for d in dts_r]
                if k_[0] == 'video' and r_ > 0 and V['k0'] > 0:
                    # v9.11: where composition, not decode, sets O (range i+1's pictures composed after range i's window),
                    # the decode gap above the bound goes on range i+1's first sample, a hidden pre-roll picture (never
                    # shown, so Chromium never keeps it), not on range i's last, which may be a shown B-frame
                    nd[0] = min(nd[0], vend[1] + vend[2])
                for k in range(T['n']):
                    plan.append((Fraction(nd[k], ts), j, r_, k, cts_r[k] + O + dc, nd[k],
                                 (nd[k + 1] if k + 1 < T['n'] else nd[k] + last_du) - nd[k],
                                 sync is None or (k + 1) in sync))
                if k_[0] == 'video':
                    vend = (O + dc + V['end'], nd[-1], V['gap'])
                offset[j] = O + max(max(d + du for d, du in zip(dts_r, T['dur'])),
                                    dc + max(c + du for c, du in zip(cts_r, T['dur'])))
                if k_[0] == 'video':
                    if any(c + dc < d for c, d in zip(cts_r, dts_r)):
                        return _refuse(f'range {r_ + 1}: its video cannot be laid with the composition offset of the '
                                       'other ranges (a composition time before its decode time)')
                    edits[j].append((segs[r_], vmt[r_] + O + dc))
                    continue
                # audio: the lone cut's entries moved by O; its media entry gets the duration that makes the range's
                # entries sum to the video entry's (design section 6)
                ent = [[round(Fraction(e[0] * vts, mts)), -1] if e[1] == -1 else [None, e[1] + O]
                       for e in (T['elst'] or [(0, min(T['cts']), 1, 0)])]
                fixed = sum(e[0] for e in ent if e[0] is not None)
                media = [e for e in ent if e[0] is None]
                for e in media[:-1]: e[0] = 0
                if media: media[-1][0] = max(segs[r_] - fixed, 0)
                edits[j] += [tuple(e) for e in ent if e[0] > 0]
                # where this range's audio starts on the output's media timeline (measured in ffmpeg after the write)
                mt_a = next((e[1] for e in ent if e[1] != -1 and e[0] > 0), None)
                if mt_a is not None:
                    # gap: the range's empty entries before its media entry (audio that starts after the range does)
                    gap = sum(e[0] for e in ent[:next(q for q, e in enumerate(ent) if e[1] == mt_a)] if e[1] == -1)
                    heads.setdefault(j, []).append(dict(range=r_ + 1, mt=mt_a, gap=gap,
                                                        sr=s.codec_context.sample_rate or ts))

        # audio with no packets in the last ranges (its source audio ends earlier, e.g. src-subs-v6/s4): the track ends
        # with its last media entry. ffmpeg's mov demuxer skips only LEADING empty entries (mov.c mov_fix_index,
        # `found_non_empty_edit`); a later media_time -1 entry is read as media from the track's first sample, so a
        # trailing empty entry would replay the track's start there. An empty entry between two media entries is kept
        # (the gap is exact in the file) and the WARNING below says what ffmpeg does with it.
        interior = []
        for j, (k_, _) in enumerate(out_streams):
            if k_[0] != 'audio': continue
            while edits[j] and edits[j][-1][1] == -1: edits[j].pop()
            m_ = [q for q, e in enumerate(edits[j]) if e[1] != -1]
            if m_ and any(e[1] == -1 for e in edits[j][m_[0]:]): interior.append(j)

        # 5. write (stream copy), then the edit lists
        oc = av.open(outp, 'w', format='mp4', options={'movie_timescale': str(vts)})
        ostreams = []
        for j, (k_, s) in enumerate(out_streams):
            st = oc.add_stream_from_template(s)
            st.time_base = Fraction(1, tsj.get(j, vts))
            if s.metadata.get('language'): st.metadata['language'] = s.metadata['language']
            # v9.11: the pixel aspect ratio as the lone cut states it ('pasp'; mux.py takes it from the container where
            # the bitstream's VUI SAR disagrees): the template carries the VUI's, and the mov muxer writes 'pasp' (and
            # Chromium sizes the frame) from it (src/r_moviedispmat.mp4: pasp 93207:65536, VUI 1:1)
            if s.type == 'video' and s.sample_aspect_ratio and s.sample_aspect_ratio != st.codec_context.sample_aspect_ratio:
                st.codec_context.sample_aspect_ratio = s.sample_aspect_ratio
            if s.type == 'video' and j == vj:
                _ps_union(st, s, outs)  # T4: a smart range's head sets join the avcC (design sections 3, 8)
            ostreams.append(st)
        otid = [st.index + 1 for st in ostreams]  # track_IDs (read before the container closes)
        # the mov muxer starts each track's decode times at 0 (it moves the samples, not our edit entries): the video
        # track is moved to start there itself, with its entries
        vb = min(x[5] for x in plan if x[1] == vj)
        plan = [(x[0] - Fraction(vb, vts), *x[1:4], x[4] - vb, x[5] - vb, *x[6:]) if x[1] == vj else x for x in plan]
        edits[vj] = [(d, m - vb if m != -1 else -1) for d, m in edits[vj]]
        plan.sort(key=lambda x: (x[0], x[1]))
        files = [open(o, 'rb') for o in outs]
        for _, j, r_, k, pts, dts, dur, kf in plan:
            if r_ is None:
                data = b'\x00\x00'  # an empty mov_text sample
            else:
                T = tabs[r_][rmap[r_][j].index + 1]
                files[r_].seek(T['offsets'][k])
                data = files[r_].read(T['sizes'][k])
            pk = av.Packet(data)
            pk.stream = ostreams[j]
            pk.time_base = Fraction(1, tsj[j])
            pk.pts, pk.dts, pk.duration = pts, dts, dur
            pk.is_keyframe = kf
            oc.mux(pk)
        oc.close()
        for f in files: f.close()
        for c in conts: c.close()
        _write_edits(outp, {otid[j]: (None if out_streams[j][0][0] == 'subtitle' else edits[j])
                            for j in range(len(out_streams))}, vts)
        # T9: the video tables re-laid as layout JPR (Chromium's play-through; docs/design/skip-list.md section 5)
        layout = dict(layout='9.11')
        if len(ranges) > 1:
            try:
                vid_, dur_, off_, scale_, vel, layout = _join_layout(outp, vts)
                _rewrite_video(outp, vid_, dur_, off_, scale_)
                edits[vj] = vel
                _write_edits(outp, {otid[j]: (None if out_streams[j][0][0] == 'subtitle' else edits[j])
                                    for j in range(len(out_streams))}, vts)
                for i_, (u_, d_, f_) in enumerate(zip(layout['seek_unordered'], layout['last_shown_duration'],
                                                     layout['last_shown_slot'])):
                    if u_ and d_ > f_:
                        warn(f'join {i_ + 1}: a seek to the first {min(u_, d_ - f_)} ticks (1/{layout["video_timescale"]} s) '
                             f'of range {i_ + 2} can start decoding in range {i_ + 1} (ffmpeg\'s index is not in time '
                             'order at this join and could not be put in order), and Chromium then shows range '
                             f'{i_ + 1}\'s last frame there; play-through and seeks to later times are not affected '
                             '(docs/CHECKS.md, joins)')
            except _Refusal as ex:
                warn(f'the join\'s hidden pre-roll could not be laid for Chromium\'s play-through ({ex}): the video '
                     'tables are v9.11\'s, and Chromium, playing straight through, does not show the first frame of '
                     'each later range and shows one hidden picture just before each join (seeks are right; docs/CHECKS.md, joins)')
        warn('joined ranges need a player that honours multi-entry edit lists (ffmpeg does; others untested, '
             'docs/design/end-points-and-joins.md section 5); the per-range --end cuts are the portable alternative')
        for j in interior:
            warn(f'audio track {otid[j]}: a range without audio between two ranges with audio is an empty edit entry; '
                 'ffmpeg\'s mov demuxer reads a non-leading empty entry as media from the track\'s start (mov.c '
                 'mov_fix_index), so ffmpeg-based players play the track\'s first samples there instead of silence')
        aud = {}
        for j, hs in heads.items():
            lead_j = sum(e[0] for e in edits[j][:next((q for q, e in enumerate(edits[j]) if e[1] != -1), 0)])
            aud[j] = _ffmpeg_audio(outp, otid[j], track_tables(outp)[otid[j]], hs, P, vts, lead_j)
            if len(hs) > 1:
                if aud[j]['ranges'] is None:
                    warn(f'audio track {otid[j]}: where an ffmpeg-based player (ffmpeg, Chromium) places each later '
                         f'range\'s audio is unknown ({aud[j]["note"]}); the edit list itself is exact (docs/CHECKS.md, joins)')
                else:
                    warn(f'audio track {otid[j]}: an ffmpeg-based player (ffmpeg, Chromium) plays each later range\'s '
                         'audio early by (measured on this output through libavformat) ' + ', '.join(
                             f'range {h["range"]}: {h["samples"]} samples ({h["ms"]} ms)' for h in aud[j]['ranges'][1:])
                         + '; the edit list itself is exact (docs/CHECKS.md, joins)')
        print(json.dumps(dict(join=dict(ranges=[[r['A'], r['B']] for r in ranges], movie_timescale=vts, segments=segs,
                                        presentation_starts=P,
                                        video_layout=layout,
                                        edits={str(otid[j]): edits[j] for j in edits
                                               if out_streams[j][0][0] != 'subtitle'},
                                        audio_head_ffmpeg={str(otid[j]): a['ranges'] for j, a in aud.items()},
                                        audio_ffmpeg={str(otid[j]): a for j, a in aud.items()}),
                              ranges=summaries, warnings=warnings)))
        return 0
    finally:
        shutil.rmtree(td, True)


# ---------- T5 skip list (docs/design/skip-list.md, decision (a): layout P, rules 1 to 6 with the timescale rule) ----------
# `muxjoin.py IN.mp4 OUT.mp4 --keep=A1-B1,...` (or --skip=...): OUT is IN with another moov. The mdat is the source's byte
# for byte; every track gets one edit-list entry per kept range and the video stts/ctts are laid as layout P
# (spikes/t5-layout/layout.py `skip ... P` / `Ps`, turned into tool code). Shared with the join since T9: _skip_tables,
# _rewrite_video and the rule functions above main() (_preroll_scale, _lay_preroll, _whole_frame_shift).
class _Refusal(Exception):
    pass


class _RefusalNoAlt(_Refusal):
    """a refusal whose message names no other way to make the cut (none was measured right on such a file)"""
    pass


# T14 attempt 2: a skip-list refusal says --ranges makes the cut only when --ranges accepts those ranges on that file.
# The claim is written between these marks; _ranges_claim decides it by running --ranges itself (pcmcut.py, the join's
# own refusal logic, no second copy of its rules) into a temporary directory that is deleted after.
_C0, _C1 = '\x01', '\x02'


def _claim(sep, text):
    """text: the claim with its own leading punctuation, as written when --ranges accepts; sep: what stands before
    --ranges' refusal or the neutral hint in its place"""
    return _C0 + sep + '\x03' + text + _C1


def _ranges_refusal(src, R):
    """None when `pcmcut.py IN A1 OUT --ranges=R` writes the cut (exit 0 or 4), else its REFUSED text (exit 3), else
    False (it failed in another way: not known)"""
    here = os.path.dirname(os.path.abspath(__file__))
    d = tempfile.mkdtemp(prefix='muxjoin-ranges-')
    try:
        p = subprocess.run([sys.executable, os.path.join(here, 'pcmcut.py'), os.path.abspath(src), str(R[0][0]),
                            os.path.join(d, 'x.h264'), '--ranges=' + ','.join(f'{a}-{b}' for a, b in R)],
                           capture_output=True, text=True, cwd=d)
    except OSError:
        return False
    finally:
        shutil.rmtree(d, ignore_errors=True)
    if p.returncode in (0, 4): return None
    ref = [l_[len('REFUSED: '):] for l_ in p.stderr.splitlines() if l_.startswith('REFUSED: ')]
    return ref[0] if p.returncode == 3 and ref else False


def _ranges_claim(msg, src, R):
    """the refusal text with its marked --ranges claim kept (--ranges accepts R on src), or replaced by --ranges' own
    refusal (it refuses R too), or by the neutral hint (not known)"""
    if _C0 not in msg: return msg
    why = _ranges_refusal(src, R) if R else False
    keep = why is None
    alt = (f'--ranges refuses this cut on this file too: {why}' if why else
           '--ranges is the other way to make a cut (pcmcut.py IN A1 OUT --ranges=A1-B1,...: it writes a new stream '
           'instead of a skip list)')
    out = msg
    while _C0 in out:
        i, j = out.index(_C0), out.index(_C1)
        sep, text = out[i + 1:j].split('\x03')
        out = out[:i] + (text if keep else sep + alt) + out[j + 1:]
    return out


def _stssless_non_idr(src, n):
    """T10: for a video track without an stss box (which says every sample is a sync sample), the first sample (0-based,
    decode order) whose NAL units hold no IDR slice (type 5), read with pcmcut's reader; None when every sample holds
    one, or when that reader cannot read the track (not H.264, a damaged sample: then nothing changes here)"""
    _here = os.path.dirname(os.path.abspath(__file__))
    if _here not in sys.path: sys.path.insert(0, _here)
    import pcmcut
    try:
        ix = pcmcut.mp4_index(src)
        if ix['n'] != n: return None
        with open(src, 'rb') as f:
            for q in range(n):
                if not any(x[0] & 0x1f == 5 for x in pcmcut.sample_nals(f, ix, q)): return q
    except pcmcut.WindowFallback:
        return None
    return None


def _sync_kinds(src, n, sync):
    """T14: {q: (kind, recovery_frame_cnt)} for each sync sample q (0-based, decode order; sync: the stss's 1-based
    numbers), read with pcmcut's reader: 'idr' (an IDR slice, NAL type 5), 'rp' (no IDR slice, a recovery point SEI,
    payload type 6, D.1.8; its recovery_frame_cnt), 'other' (no IDR slice, no recovery point SEI that could be read).
    A sync sample is a clean start for a range's decoding when it is 'idr' or 'rp' with recovery_frame_cnt 0. None
    when that reader cannot read the track (not H.264, a damaged sample): then every sync sample is taken as before."""
    _here = os.path.dirname(os.path.abspath(__file__))
    if _here not in sys.path: sys.path.insert(0, _here)
    import pcmcut

    def ue(b):  # the first ue(v) of an RBSP (9.1)
        bits = ''.join(f'{x:08b}' for x in b[:8])
        z = bits.index('1')
        return int(bits[z:2 * z + 1], 2) - 1
    out = {}
    try:
        ix = pcmcut.mp4_index(src)
        if ix['n'] != n: return None
        with open(src, 'rb') as f:
            for x in sorted(sync):
                q = x - 1
                if not 0 <= q < n: return None
                nals = pcmcut.sample_nals(f, ix, q)
                if any(y[0] & 0x1f == 5 for y in nals):
                    out[q] = ('idr', None); continue
                rfc = None
                for y in nals:
                    if y[0] & 0x1f != 6: continue
                    try:
                        rfc = next((ue(pl) for t, pl in pcmcut.sei_msgs(y) if t == 6), None)
                    except (IndexError, ValueError):
                        rfc = None
                    if rfc is not None: break
                out[q] = ('other', None) if rfc is None else ('rp', rfc)
    except (pcmcut.WindowFallback, OSError, IndexError, KeyError, ValueError, TypeError):
        return None
    return out


def _top_boxes(path):
    with open(path, 'rb') as f:
        size, i, top = os.fstat(f.fileno()).st_size, 0, []
        while i + 8 <= size:
            f.seek(i)
            h = f.read(16)
            n = int.from_bytes(h[:4], 'big')
            if n == 1: n = int.from_bytes(h[8:16], 'big')
            elif n == 0: n = size - i
            if n < 8: break
            top.append((h[4:8], i, n))
            i += n
    return top


def _skip_tables(path):
    """{track_ID: kind (hdlr), ts, mdhd version, n, dur, dts, off (ctts, 0 without the box), has_ctts, sync (sorted
    1-based sample numbers or None), elst [(duration, media_time, rate, rate fraction)] or None, sizes, offsets}"""
    _, m = _moov(path)
    out = {}
    for t, o, s, h in _boxes(m, 8, len(m)):
        if t != b'trak': continue
        th = _kid(m, o, s, h, b'tkhd'); tb = m[th[0] + th[2]:]
        tid = int.from_bytes(tb[20:24] if tb[0] == 1 else tb[12:16], 'big')
        md = _kid(m, o, s, h, b'mdia')
        mh = _kid(m, *md, b'mdhd'); mb = m[mh[0] + mh[2]:mh[0] + mh[1]]
        ts, mdur = ((int.from_bytes(mb[20:24], 'big'), int.from_bytes(mb[24:32], 'big')) if mb[0] == 1 else
                    (int.from_bytes(mb[12:16], 'big'), int.from_bytes(mb[16:20], 'big')))
        hd = _kid(m, *md, b'hdlr'); kind = bytes(m[hd[0] + hd[2] + 8:hd[0] + hd[2] + 12])
        stbl = _kid(m, *_kid(m, *md, b'minf'), b'stbl')

        def body(typ):
            x = _kid(m, *stbl, typ)
            return None if not x else m[x[0] + x[2]:x[0] + x[1]]
        st = body(b'stts'); dur = []
        for i in range(int.from_bytes(st[4:8], 'big')):
            c, d = struct.unpack('>II', st[8 + 8 * i:16 + 8 * i]); dur += [d] * c
        n = len(dur)
        ct = body(b'ctts'); off = [0] * n
        if ct:
            off = []
            for i in range(int.from_bytes(ct[4:8], 'big')):
                c, d = struct.unpack('>Ii', ct[8 + 8 * i:16 + 8 * i]); off += [d] * c
            if len(off) != n: raise RuntimeError(f'track {tid}: ctts counts {len(off)} samples, stts {n}')
        ss = body(b'stss'); sync = None
        if ss:
            k = int.from_bytes(ss[4:8], 'big'); sync = sorted(struct.unpack(f'>{k}I', ss[8:8 + 4 * k]))
        ed = _kid(m, o, s, h, b'edts'); el = None
        e = _kid(m, *ed, b'elst') if ed else None
        if e:
            eb = m[e[0] + e[2]:e[0] + e[1]]; k = int.from_bytes(eb[4:8], 'big')
            fmt, w = ('>QqhH', 20) if eb[0] == 1 else ('>IihH', 12)
            el = [struct.unpack(fmt, eb[8 + w * i:8 + w * (i + 1)]) for i in range(k)]
        dts = [0] * n
        for i in range(1, n): dts[i] = dts[i - 1] + dur[i - 1]
        sizes = offsets = None
        sz, sc, co, c8 = body(b'stsz'), body(b'stsc'), body(b'stco'), body(b'co64')
        if sz and sc and (co or c8):  # byte position of every sample (the audio measurement needs it)
            fixed, k = struct.unpack('>II', sz[4:12])
            sizes = [fixed] * k if fixed else list(struct.unpack(f'>{k}I', sz[12:12 + 4 * k]))
            cb = co or c8; nc = int.from_bytes(cb[4:8], 'big')
            chunks = struct.unpack(f'>{nc}{"I" if co else "Q"}', cb[8:8 + (4 if co else 8) * nc])
            ne = int.from_bytes(sc[4:8], 'big')
            runs = [struct.unpack('>III', sc[8 + 12 * i:20 + 12 * i]) for i in range(ne)]
            offsets, q = [], 0
            for i, (first, per, _) in enumerate(runs):
                last = runs[i + 1][0] - 1 if i + 1 < ne else nc
                for c in range(first - 1, last):
                    p = chunks[c]
                    for _ in range(per):
                        if q >= k: break
                        offsets.append(p); p += sizes[q]; q += 1
        out[tid] = dict(kind=kind, ts=ts, mdhd_v=mb[0], mdur=mdur, n=n, dur=dur, dts=dts, off=off, has_ctts=bool(ct),
                        sync=sync, elst=el, sizes=sizes, offsets=offsets)
    return out


def _rewrite_video(path, vid, dur, off, scale):
    """the video track's stts and ctts replaced (a ctts box is added where the source has none and an offset is not 0)
    and, with scale > 1, its mdhd timescale and duration multiplied. The moov is the last box: rewritten in place."""
    pos, m = _moov(path)

    def box(typ, payload):
        return struct.pack('>I4s', 8 + len(payload), typ) + payload

    def rl(v, fmt):
        runs = []
        for x in v:
            if runs and runs[-1][1] == x: runs[-1][0] += 1
            else: runs.append([1, x])
        return bytes(4) + struct.pack('>I', len(runs)) + b''.join(struct.pack(fmt, c, x) for c, x in runs)

    def rebuild(o, s, h, inside):
        typ, out = m[o + 4:o + 8], b''
        for t, o2, s2, h2 in _boxes(m, o + h, o + s):
            if t == b'trak':
                th = _kid(m, o2, s2, h2, b'tkhd'); tb = m[th[0] + th[2]:]
                tid = int.from_bytes(tb[20:24] if tb[0] == 1 else tb[12:16], 'big')
                out += rebuild(o2, s2, h2, True) if tid == vid else m[o2:o2 + s2]
            elif inside and t in (b'mdia', b'minf', b'stbl'):
                out += rebuild(o2, s2, h2, True)
            elif inside and t == b'mdhd' and scale > 1:
                r = bytearray(m[o2:o2 + s2]); b = h2
                if r[b] == 1:
                    ts, du = struct.unpack('>IQ', r[b + 20:b + 32]); struct.pack_into('>IQ', r, b + 20, ts * scale, du * scale)
                else:
                    ts, du = struct.unpack('>II', r[b + 12:b + 20]); struct.pack_into('>II', r, b + 12, ts * scale, du * scale)
                out += bytes(r)
            elif inside and t == b'stts':
                out += box(b'stts', rl(dur, '>II'))
            elif inside and t == b'ctts':
                out += box(b'ctts', rl(off, '>Ii'))
            else:
                out += m[o2:o2 + s2]
        if inside and typ == b'stbl' and any(off) and not _kid(m, o, s, h, b'ctts'):
            out += box(b'ctts', rl(off, '>Ii'))  # rule 6 on a source without B-frames
        return box(typ, out)
    nm = rebuild(0, len(m), 8, False)
    with open(path, 'r+b') as f:
        f.seek(pos); f.write(nm); f.truncate()


def _parse_ranges(spec, what):
    try:
        rs = [tuple(int(x) for x in part.split('-')) for part in spec.split(',')]
        if any(len(r) != 2 for r in rs): raise ValueError
    except ValueError:
        raise _Refusal(f'{what} must be A1-B1,A2-B2,... (display frame numbers, first frame 0, B inclusive): {spec}')
    if any(a > b for a, b in rs) or any(rs[i + 1][0] <= rs[i][1] for i in range(len(rs) - 1)):
        raise _Refusal(f'{what}: ranges must be ascending and disjoint: {spec}')
    return rs


def _ps_carried(src, n):
    """T11: ({(NAL type, id): bytes} of the sample entry (avcC), {sample: [((type, id), bytes), ...]} of the SPS and PPS
    the video samples carry), read with pcmcut's reader (mp4_index, sample_nals, _set_id; a set is taken as
    pcmcut.active_sets takes it). Raises pcmcut.WindowFallback where that reader cannot read the track."""
    import pcmcut
    ix = pcmcut.mp4_index(src)
    if ix['n'] != n: raise pcmcut.WindowFallback(f'the first video track has {ix["n"]} samples, the track of the ranges {n}')

    def sets(nals):
        out = []
        for x in nals:
            t = x[0] & 0x1f
            if t in (7, 8) and len(x) > (4 if t == 7 else 1):
                try:
                    out.append(((t, pcmcut._set_id(x)), bytes(x)))
                except ValueError:
                    pass
        return out
    entry, carried = dict(sets(list(ix['sps']) + list(ix['pps']))), {}
    with open(src, 'rb') as f:
        for q in range(n):
            c = sets(pcmcut.sample_nals(f, ix, q))
            if c: carried[q] = c
    return entry, carried, ix['length_size']


_HIGH = (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135)  # profiles whose SPS and avcC carry the chroma format


def _ps_repair(entry, carried, length_size):
    """T11 attempt 2, the sample entry a skip list is written with instead of being refused for parameter sets:
    (sets {(type, id): bytes}, AVCDecoderConfigurationRecord bytes), or (None, why not). Taken only when every set id
    the samples carry has ONE content in the whole stream (so the sample entry can say it for every sample): the
    source's sample entry with each such id replaced by the carried content; ids no sample carries stay. The caller
    still asks _ps_rule whether a decoder that starts with these sets holds F(q) at every decoded sample."""
    import pcmcut
    one = {}
    for q in sorted(carried):
        for key, x in carried[q]:
            if one.setdefault(key, x) != x:
                return None, (f'the stream carries more than one content for {"SPS" if key[0] == 7 else "PPS"} {key[1]} '
                              f'(sample {q + 1} and an earlier one), which one sample entry cannot hold')
    sets = dict(entry); sets.update(one)
    spss = [sets[k_] for k_ in sorted(sets) if k_[0] == 7]; ppss = [sets[k_] for k_ in sorted(sets) if k_[0] == 8]
    if not spss or not ppss or len(spss) > 31 or len(ppss) > 255 or max(map(len, spss + ppss)) > 0xffff:
        return None, 'the sets do not fit an avcC box'
    if len({x[1:4] for x in spss}) > 1:
        return None, 'the stream\'s SPSs differ in profile or level, and an avcC box states one'
    b = bytearray([1, spss[0][1], spss[0][2], spss[0][3], 0xFC | (length_size - 1), 0xE0 | len(spss)])  # as mux.py make_avcc
    for x in spss: b += len(x).to_bytes(2, 'big') + x
    b.append(len(ppss))
    for x in ppss: b += len(x).to_bytes(2, 'big') + x
    if spss[0][1] in _HIGH:  # chroma_format_idc and the bit depths, from the SPS (pcmcut's bit reader)
        try:
            r = pcmcut._R(pcmcut.unescape(spss[0][4:24]), short=ValueError)
            r.ue(); cf = r.ue()
            if cf == 3: r.u(1)
            bl, bc = r.ue(), r.ue()
        except ValueError:
            return None, 'the SPS could not be read for the avcC box\'s chroma format'
        if cf > 3 or bl > 7 or bc > 7: return None, 'the SPS could not be read for the avcC box\'s chroma format'
        b += bytes([0xFC | cf, 0xF8 | bl, 0xF8 | bc, 0])
    return sets, bytes(b)


def _rewrite_avcc(path, vid, record):
    """T11 attempt 2: the avcC box of track vid's (one) sample entry replaced by `record`; the sizes of the boxes around
    it follow. The moov is the last box: rewritten in place, nothing before it moves. False (nothing written) when the
    box is not found where mp4_index reads it (one avc1/avc3 entry)."""
    pos, m = _moov(path)
    chain, o, s, h = [(0, len(m), 8)], 0, len(m), 8
    tr = None
    for t, o2, s2, h2 in _boxes(m, 8, len(m)):
        if t != b'trak': continue
        th = _kid(m, o2, s2, h2, b'tkhd'); tb = m[th[0] + th[2]:]
        if int.from_bytes(tb[20:24] if tb[0] == 1 else tb[12:16], 'big') == vid: tr = (o2, s2, h2)
    if tr is None: return False
    chain.append(tr); o, s, h = tr
    for typ in (b'mdia', b'minf', b'stbl', b'stsd'):
        x = _kid(m, o, s, h, typ)
        if x is None: return False
        chain.append(x); o, s, h = x
    if int.from_bytes(m[o + h + 4:o + h + 8], 'big') != 1: return False
    ent = next(((o2, s2, h2) for t, o2, s2, h2 in _boxes(m, o + h + 8, o + s) if t in (b'avc1', b'avc3')), None)
    if ent is None: return False
    chain.append(ent); o, s, h = ent
    ac = next(((o2, s2, h2) for t, o2, s2, h2 in _boxes(m, o + h + 78, o + s) if t == b'avcC'), None)
    if ac is None or ac[2] != 8: return False
    box = struct.pack('>I4s', 8 + len(record), b'avcC') + record
    delta = len(box) - ac[1]
    nm = bytearray(m[:ac[0]] + box + m[ac[0] + ac[1]:])
    for o2, s2, h2 in chain:  # every one starts before the avcC box, so its offset is unchanged
        if h2 == 16: nm[o2 + 8:o2 + 16] = (s2 + delta).to_bytes(8, 'big')
        elif int.from_bytes(m[o2:o2 + 4], 'big') == 0: pass  # "to the end of the file"
        else: nm[o2:o2 + 4] = (s2 + delta).to_bytes(4, 'big')
    with open(path, 'r+b') as f:
        f.seek(pos); f.write(nm); f.truncate()
    return True


def _ps_rule(entry, carried, n, decoded, sync, held=None):
    """T11, the rule (docs/design/skip-list.md section 6, "parameter sets"). F(q): the sets in effect at sample q when
    the source is decoded from its first sample: the sample entry's, each replaced, by NAL type and id, by every set
    carried in samples 0..q (all of sample q's included). H(q): the sets a decoder holds at q in the play-through of
    the list: the sample entry's, replaced by the sets carried in the DECODED samples up to q (decoded = every range's
    samples from its keyframe to its last sample in decode order). Returns (refuse, seek):
    refuse = (q, (type, id), carrier sample) for the first decoded q with H(q) != F(q) (byte comparison), else None;
    seek = (K, (type, id), carrier sample) for the first sync sample K of the decoded samples, other than the first
    decoded sample, at which a decoder that starts there (the sample entry's sets replaced by the sets K carries)
    does not hold F(K), else None. held (T11 attempt 2): the sets the OUTPUT's sample entry holds when they are not the
    source's (_ps_repair): H and the seek start from them; F is the source's own, always. With held, H can hold an id
    before the source does (a set first carried in a later sample): that is H != F too (T12; the carrier named is then
    the first sample that carries the id)."""
    F, H, where = dict(entry), dict(entry if held is None else held), {}
    refuse = seek = None

    def differs(A):  # the first id A and F do not agree on, and the sample named as its carrier
        key = next(k_ for k_ in list(F) + sorted(A) if A.get(k_) != F.get(k_))
        return key, where.get(key, next((s_ for s_ in sorted(carried) if any(k_ == key for k_, _ in carried[s_])), 0))
    first = min(decoded)
    for q in range(n):
        c = carried.get(q, ())
        for key, x in c:
            if F.get(key) != x: where[key] = q
            F[key] = x
        if q not in decoded: continue
        for key, x in c: H[key] = x
        if refuse is None and H != F:
            refuse = (q,) + differs(H)
        if seek is None and q != first and q in sync:
            S = dict(entry if held is None else held); S.update(c)
            if S != F:
                seek = (q,) + differs(S)
    return refuse, seek


def skip_main(src, outp, keep=None, skip=None):
    """T5 skip list: OUT plays only the kept ranges of IN and holds IN's mdat unchanged. keep / skip: 'A1-B1,...' in
    display frames (as `--ranges` counts them). Returns the exit code (0; 3 refused, nothing written)."""
    warnings = []
    asked = False  # True once the file is read and the ranges are valid frames of it (a refusal after that is of the cut)

    def warn(msg):
        warnings.append(msg)
        sys.stderr.write('WARNING: ' + msg + '\n')
    try:
        if os.path.exists(outp) and os.path.samefile(src, outp):
            raise _Refusal('OUT is IN: a skip list is written to a new file')
        # ---- the container (design section 6)
        top = [t for t, _, _ in _top_boxes(src)]
        if b'moov' not in top:
            raise _Refusal('no moov box: not an MP4 or MOV file a skip list can be written for')
        frag = ('fragmented MP4 (moof boxes): a skip list is an edit list with several entries, which players do not '
                'apply to a fragmented file (ffmpeg: "multiple edit list entries, not supported in fragmented MP4 '
                'files"); --ranges writes the cut as a new file')
        if b'moof' in top: raise _Refusal(frag)
        try:
            _, moov = _moov(src)
        except RuntimeError as ex:
            raise _Refusal(f'{ex}: a skip list leaves the mdat where it is and rewrites the moov in place, which needs '
                           'the moov at the end of the file (a stream copy with ffmpeg\'s default mp4 muxer writes it '
                           'there); --ranges does not need it')
        if _kid(moov, 0, len(moov), 8, b'mvex'): raise _Refusal(frag)
        try:
            T = _skip_tables(src)
            mts, _ = _info(src)
        except (RuntimeError, struct.error, TypeError, IndexError, KeyError) as ex:
            raise _Refusal(f'the sample tables could not be read ({type(ex).__name__}: {ex})')
        vid = next((t for t in T if T[t]['kind'] == b'vide' and T[t]['n']), None)
        if vid is None: raise _Refusal('no video track')
        if sum(1 for t in T if T[t]['kind'] == b'vide') > 1:
            warn(f'more than one video track: the ranges are counted on track {vid}; the others get the same times '
                 '(untested)')
        V = T[vid]; vt, n = V['ts'], V['n']
        cts0 = [d + c for d, c in zip(V['dts'], V['off'])]
        el = V['elst'] or []
        media = [e for e in el if e[1] != -1]
        if len(media) > 1 or any(e[2:] != (1, 0) for e in media) or any(e[1] == -1 for e in el[1:]):
            raise _Refusal('the source\'s video track already has an edit list with several entries, an empty entry '
                           'after its start or a rate other than 1: its frames cannot be counted for a skip list')
        lead_v = Fraction(sum(e[0] for e in el if e[1] == -1), mts)
        v0 = media[0][1] if media else min(cts0)
        disp = sorted((k for k in range(n) if cts0[k] >= v0), key=cts0.__getitem__)  # display order, as ffmpeg shows it
        N = len(disp)
        if any(cts0[disp[i]] == cts0[disp[i + 1]] for i in range(N - 1)):
            raise _Refusal('two video samples with one composition time: frames cannot be counted')

        # ---- the request
        if (keep is None) == (skip is None):
            raise _Refusal('give the ranges to keep (--keep=A1-B1,...) or the ranges to skip (--skip=A1-B1,...), one of the two')
        req = _parse_ranges(keep if keep is not None else skip, '--keep' if keep is not None else '--skip')
        if req[-1][1] >= N:
            raise _Refusal(f'frame {req[-1][1]} is past the last frame ({N - 1})')
        if skip is not None:
            edge = [-1] + [x for a, b in req for x in (a, b)] + [N]
            R = [(edge[i] + 1, edge[i + 1] - 1) for i in range(0, len(edge), 2) if edge[i] + 1 <= edge[i + 1] - 1]
            if not R: raise _Refusal('--skip names every frame: nothing is left to play')
        else:
            R = list(req)
        merged = [R[0]]
        for a, b in R[1:]:  # touching ranges (nothing skipped between them) are one range
            if a == merged[-1][1] + 1: merged[-1] = (merged[-1][0], b)
            else: merged.append((a, b))
        if len(merged) < len(R):
            sys.stderr.write(f'NOTE: ranges that touch (nothing skipped between them) are merged: {len(R)} ranges '
                             f'given, {len(merged)} written\n')
        R = merged
        asked = True
        # T10 (review 261130-014813-idrcut): no stss box means "every sample is a sync sample"; a stream with non-IDR
        # pictures under that table has no sync sample a skip list can start a range's decoding at
        if V['sync'] is None:
            q = _stssless_non_idr(src, n)
            if q is not None:
                raise _RefusalNoAlt(
                    f'the video track has no sync sample table (no stss box, which says every sample is a sync sample), '
                    f'but its stream has non-IDR pictures, first at sample {q + 1} (display frame '
                    f'{disp.index(q) if q in set(disp) else "hidden"}): a skip list cannot say where decoding starts, '
                    'and the output, which keeps the source\'s missing stss, would give players no keyframe to seek to')
        if len(R) == 1:
            sys.stderr.write(f'NOTE: one range ({R[0][0]}-{R[0][1]}): nothing is skipped between ranges, so this is not '
                             'a skip list; the file is written with a single edit-list entry per track (an ordinary '
                             'trimmed view of the source, mdat unchanged, sample tables unchanged)\n')

        def show(j):  # display duration of frame j
            return cts0[disp[j + 1]] - cts0[disp[j]] if j + 1 < N else V['dur'][disp[j]]
        seg_v = [cts0[disp[b]] + show(b) - cts0[disp[a]] for a, b in R]
        segs = []
        for i, sv in enumerate(seg_v):
            x = Fraction(sv * mts, vt)
            if x.denominator != 1:
                q = Fraction(show(R[i][0]) * mts, vt).denominator
                raise _Refusal(f'range {i + 1} [{R[i][0]},{R[i][1]}]: its video duration ({sv}/{vt} s) is not a whole '
                               f'number of movie ticks (movie timescale {mts}); an edit-list entry cannot say it. On '
                               f'this file a range of a multiple of {q} frames can be')
            segs.append(int(x))

        # ---- each range's first in-edit sample s in decode order and the keyframe K at or before it (sample tables)
        # T14: a range's decoding starts only at a clean start, a sync sample that is an IDR picture or a recovery point
        # with recovery_frame_cnt 0. A range the stss serves from another sync sample (a recovery point with
        # recovery_frame_cnt > 0, gradual decoding refresh as x264 --intra-refresh writes it; or a non-IDR picture with
        # no recovery point SEI) is refused: players start its decoding at that sample (measured with ffmpeg on an
        # intra-refresh file, for a first and for a later range), and the pictures before the recovered one
        # are not defined (README, skip lists)
        kinds = None if V['sync'] is None else _sync_kinds(src, n, V['sync'])
        pr, last_prev = [], -1
        for i, (a, b) in enumerate(R):
            mine = disp[a:b + 1]
            s = min(mine)
            K = s if V['sync'] is None else max((x - 1 for x in V['sync'] if x - 1 <= s), default=0)
            if kinds is not None and K in kinds and kinds[K][0] != 'idr' and kinds[K] != ('rp', 0):
                k_, c_ = kinds[K]
                raise _Refusal(
                    f'range {i + 1} [{a},{b}] is served by the sync sample in sample {K + 1} (display frame '
                    f'{disp.index(K) if K in set(disp) else "hidden"}), which is not an IDR picture but '
                    + (f'a recovery point with recovery_frame_cnt {c_} (gradual decoding refresh)' if k_ == 'rp' else
                       'a non-IDR picture with no recovery point SEI')
                    + ': a decoder that starts there does not show the stream\'s pictures until the recovered one '
                    '(ffmpeg shows wrong pictures or none), and a skip list cannot start the range\'s decoding at an '
                    'earlier keyframe (players start it at the sync sample before the range).'
                    + _claim(' ', ' --ranges makes this cut (pcmcut.py IN A1 OUT --ranges=A1-B1,...: it writes a new '
                             'stream instead of a skip list)'))
            if i and K <= last_prev:
                raise _Refusal(
                    f'range {i + 1} [{a},{b}] is served by the same keyframe as an earlier range: decoding it starts '
                    f'at the keyframe in sample {K + 1} (display frame '
                    f'{disp.index(K) if K in set(disp) else "hidden"}), which is at or before sample {last_prev + 1}, a '
                    f'shown frame of range{"s 1 to " + str(i) if i > 1 else " 1"}. The frames between that keyframe '
                    'and the range would have to be hidden and shown in one file, which the skip list\'s layout does '
                    'not express (docs/design/skip-list.md section 6); a later range must start in a GOP that holds '
                    'no frame of an earlier range.'
                    + _claim(' ', ' --ranges makes this cut (it removes the skipped frames and rebuilds each range\'s '
                             'start)'))
            last_prev = max(last_prev, max(mine))
            pr.append((K, s))

        # ---- T11: the parameter sets the play-through never gives the decoder (rule: _ps_rule)
        ps_state, seek_bad, repair = 'equal to the sample entry\'s or carried where decoding starts', None, None
        seek_fixed = seek_why = None  # T12: the seek fault a rewritten sample entry removes / why it is not rewritten
        decoded = set()
        for (a, b), (K, _) in zip(R, pr): decoded.update(range(K, max(disp[a:b + 1]) + 1))
        _here = os.path.dirname(os.path.abspath(__file__))
        if _here not in sys.path: sys.path.insert(0, _here)  # `python -I` leaves the script's folder out
        import pcmcut
        try:
            entry, carried, nal_len = _ps_carried(src, n)
        except pcmcut.WindowFallback as ex:  # a track pcmcut's reader does not read (not H.264, a damaged sample)
            entry = None
            ps_state = f'not compared ({ex})'
        if entry is not None:
            name_ = {7: 'SPS', 8: 'PPS'}
            sync_ = set(range(n)) if V['sync'] is None else {x - 1 for x in V['sync']}
            bad, seek_bad = _ps_rule(entry, carried, n, decoded, sync_)
            if bad:
                # T11 attempt 2: a request that would be refused here is written with the stream's own sets in OUT's
                # sample entry when one sample entry can be right for it (design section 6, "repaired"); nothing else
                # of T11 reaches this branch (T12's branch for a list that is not refused is below)
                held, rec = _ps_repair(entry, carried, nal_len)
                if held is not None:
                    bad2, seek2 = _ps_rule(entry, carried, n, decoded, sync_, held=held)
                    if bad2: held, rec = None, ('with the carried sets in the sample entry a decoded sample '
                                                f'(sample {bad2[0] + 1}) would still be decoded with a set that is not the stream\'s')
            if bad and held is not None:
                repair, seek_bad = rec, seek2
                changed = sorted(k_ for k_ in held if entry.get(k_) != held[k_])
                ps_state = ('sample entry rewritten: ' + ', '.join(f'{name_[t_]} {i_}' for t_, i_ in changed)
                            + f' taken from the samples (first carried in sample {bad[2] + 1})')
            elif bad:
                q, key, w = bad
                raise _Refusal(
                    f'parameter sets: sample {w + 1} carries {name_[key[0]]} {key[1]} with a content that differs from '
                    f'the one a decoder holds when this list is played (the sample entry\'s, avcC, and the sets carried '
                    f'in the samples the list decodes), and the list never decodes sample {w + 1}: decoding starts at '
                    f'the keyframe in sample {min(decoded) + 1} and sample {q + 1} would be decoded with the wrong '
                    f'{name_[key[0]]} (ffmpeg shows damaged or no pictures; measured, docs/design/skip-list.md section '
                    '6). The source plays from its start only because its first samples carry the sets. Start the '
                    'first range at frame 0'
                    + _claim('; ', ', or use --ranges, which rebuilds the stream with its own parameter sets and makes '
                             'this cut') + f'. (The sample entry of OUT is not rewritten for this file: {rec}.)')
            elif seek_bad:
                # T12: a list that is not refused (typically: first range from frame 0) but whose later keyframes would
                # start a decoder without the stream's sets gets the same repair, when the rule then reports neither
                # fault; otherwise it is written as before and the WARNING says why (design section 6)
                held, rec = _ps_repair(entry, carried, nal_len)
                if held is not None:
                    bad2, seek2 = _ps_rule(entry, carried, n, decoded, sync_, held=held)
                    if bad2: held, rec = None, (
                        f'with the carried sets in the sample entry, sample {bad2[0] + 1} would be decoded with a '
                        f'{name_[bad2[1][0]]} {bad2[1][1]} that the source, decoded from its start, does not hold there (the '
                        f'stream carries it in sample {bad2[2] + 1})')
                    elif seek2: held, rec = None, ('with the carried sets in the sample entry a decoder that starts at the '
                                                   f'keyframe in sample {seek2[0] + 1} would still not hold the stream\'s '
                                                   f'{name_[seek2[1][0]]} {seek2[1][1]}')
                if held is not None:
                    repair, seek_fixed, seek_bad = rec, seek_bad, None
                    changed = sorted(k_ for k_ in held if entry.get(k_) != held[k_])
                    ps_state = ('sample entry rewritten: ' + ', '.join(f'{name_[t_]} {i_}' for t_, i_ in changed)
                                + f' taken from the samples (first carried in sample {seek_fixed[2] + 1})')
                else:
                    seek_why = rec
            if seek_bad and not repair:
                ps_state = 'in-band sets differ from the sample entry\'s: seeks to a later keyframe are wrong, as in the source'
        else:
            warn(f'parameter sets {ps_state}: whether a decoder that starts at a later keyframe holds the stream\'s '
                 'SPS and PPS is not known for this file')

        # ---- layout (rules 1 to 6)
        k = len(R)
        dts, cts = list(V['dts']), list(cts0)
        # rule 1 (9.8 placement): every entry the same distance from its media time to the decode time of s
        e = [cts[disp[a]] - dts[s] for (a, _), (_, s) in zip(R, pr)]
        d = [max(e) - x for x in e]
        C = S = prev = 0; zc, zs = [], []
        for x in d:
            if x > prev: C += x - prev
            else: S += prev - x
            prev = x; zc.append(C); zs.append(S)
        from bisect import bisect_right
        keys = [K for K, _ in pr]
        zone = [max(0, bisect_right(keys, q) - 1) for q in range(n)]
        dts = [dts[q] + zs[zone[q]] for q in range(n)]
        cts = [cts[q] + zc[zone[q]] for q in range(n)]
        # rule 3's timescale rule: the pre-roll's ticks (with the spike's margin of 2) inside 1 ms, else multiply
        nmax = max((s - K for K, s in pr[1:]), default=0)
        scale = _preroll_scale(nmax, vt)
        if scale > 1:
            dts = [x * scale for x in dts]; cts = [x * scale for x in cts]
        for i in range(1, k):
            K, s = pr[i]; npre = s - K
            if not npre: continue
            lo = cts[disp[R[i][0]]]
            f = show(R[i - 1][1]) * scale  # one frame: the previous range's last shown frame ends at this range's start
            # rule 5: at least f + n + 1 ticks between the end of the previous range's window and this range's first
            # frame. One skipped frame is not enough when it is this range's own keyframe (fixture 0-24,26-40: ffmpeg
            # shows the keyframe)
            if lo - (cts[disp[R[i - 1][1]]] + f) < f + npre + 1:
                raise _Refusal(f'range {i + 1} [{R[i][0]},{R[i][1]}]: no whole hidden frame between range {i} and its '
                               f'hidden pre-roll ({npre} sample{"s" if npre > 1 else ""} from the keyframe in sample '
                               f'{K + 1}): the layout needs one frame and {npre + 1} ticks of room before the range '
                               '(docs/design/skip-list.md rule 5 and section 6). Start the range on that keyframe, skip '
                               'one more frame' + _claim('; ', ', or use --ranges, which makes this cut'))
            _lay_preroll(dts, cts, K, s, lo, f)  # rules 2, 3, 4
        # rule 6: no negative composition offset: everything composed later by whole frames
        fd = (V['dur'][0] or 1) * scale
        X = _whole_frame_shift(dts, cts, fd)
        cts = [c + X for c in cts]
        dur = [dts[q + 1] - dts[q] for q in range(n - 1)] + [V['dur'][-1] * scale]
        off = [c - t for c, t in zip(cts, dts)]
        if min(off) < 0 or min(dur) < 0:
            raise _Refusal('the placement needs a negative composition offset or decode duration that a whole-frame '
                           'shift does not remove (docs/design/skip-list.md rule 6)')
        if scale > 1 and V['mdhd_v'] == 0 and (vt * scale >= 1 << 32 or V['mdur'] * scale >= 1 << 32):
            raise _Refusal(f'the pre-roll of {nmax} samples needs the video timescale multiplied by {scale} '
                           f'({vt} -> {vt * scale}, duration {V["mdur"]} -> {V["mdur"] * scale}), which does not fit '
                           'the 32 bits of the track\'s mdhd box (version 0)' + _claim('; ', '; --ranges makes this cut'))
        if max(dur) >= 1 << 32 or max(off) >= 1 << 31:
            raise _Refusal(f'with the video timescale multiplied by {scale} a sample duration or composition offset '
                           'does not fit the 32 bits of stts/ctts' + _claim('; ', '; --ranges makes this cut'))

        # ---- edit lists: one entry per kept range on every track
        P = [sum(segs[:i]) for i in range(k)]  # presentation start of each range, movie ticks
        edits = {vid: [(segs[i], cts[disp[R[i][0]]]) for i in range(k)]}
        spans = [(lead_v + Fraction(cts0[disp[a]] - v0, vt), lead_v + Fraction(cts0[disp[a]] - v0 + sv, vt))
                 for (a, _), sv in zip(R, seg_v)]  # each range on the source's presentation timeline, seconds
        heads = {}
        for t, A in T.items():
            if t == vid or not A['n']: continue
            ael = A['elst'] or []
            am = [e_ for e_ in ael if e_[1] != -1]
            if len(am) > 1 or any(e_[2:] != (1, 0) for e_ in am):
                warn(f'track {t}: the source\'s edit list has several entries or a rate other than 1; the skip list '
                     'uses its first media entry at rate 1')
            a0 = am[0][1] if am else 0
            first_m = next((q for q, e_ in enumerate(ael) if e_[1] != -1), len(ael))
            lead = Fraction(sum(e_[0] for e_ in ael[:first_m]), mts)
            ents = []
            for i, ((p0, p1), seg) in enumerate(zip(spans, segs)):
                if p1 <= lead:
                    ents.append((seg, -1)); continue
                gap = 0
                if p0 < lead:
                    gap = min(seg, int((lead - p0) * mts)); mt = a0
                    if gap: ents.append((gap, -1))
                else:
                    mt = a0 + int((p0 - lead) * A['ts'])
                if seg - gap > 0:
                    ents.append((seg - gap, mt))
                    heads.setdefault(t, []).append(dict(range=i + 1, mt=mt, gap=gap))
            while ents and ents[-1][1] == -1: ents.pop()
            if any(e_[1] == -1 for e_ in ents[next((q for q, e_ in enumerate(ents) if e_[1] != -1), 0):]):
                warn(f'track {t}: a range before the track\'s own start, after a range with media, is an empty edit '
                     'entry; ffmpeg\'s mov demuxer reads a non-leading empty entry as media from the track\'s start')
            if ents: edits[t] = ents
            if A['kind'] not in (b'soun', b'vide'):
                warn(f'track {t} ({A["kind"].decode("latin-1")}): given the same edit-list entries as the video; '
                     'players\' handling of several edits on this kind of track is untested')
    except _Refusal as ex:
        # T11 attempt 2: every refusal of the --keep/--skip path names --ranges, here, once, when its own text does not
        msg = str(ex)
        if '--ranges' not in msg and not isinstance(ex, _RefusalNoAlt):
            msg += (_claim('. ', '. --ranges makes this cut (pcmcut.py IN A1 OUT --ranges=A1-B1,...: it writes a new '
                           'stream instead of a skip list)') if asked else
                    '. --ranges is the other way to make a cut (pcmcut.py IN A1 OUT --ranges=A1-B1,...: it writes a new '
                    'stream instead of a skip list)')
        # T14 attempt 2: a claim that --ranges makes the cut stays only when --ranges accepts these ranges on this file
        return _refuse(_ranges_claim(msg, src, R if asked else None))

    # ---- write: a copy of the source, then its moov
    tmp = outp + '.part'
    try:
        shutil.copyfile(src, tmp)
        if repair and not _rewrite_avcc(tmp, vid, repair):
            os.remove(tmp)
            return _refuse(_ranges_claim(
                'parameter sets: the list needs the stream\'s own SPS and PPS in OUT\'s sample entry, and the avcC box '
                'was not found where it is read' + _claim('; ', '; --ranges rebuilds the stream with its own parameter '
                                                          'sets and makes this cut'), src, R))
        if k > 1:
            _rewrite_video(tmp, vid, dur, off, scale)
        else:
            edits[vid] = [(segs[0], cts0[disp[R[0][0]]])]
        _write_edits(tmp, edits, mts)
        os.replace(tmp, outp)
    finally:
        if os.path.exists(tmp): os.remove(tmp)
    if k > 1:
        warn('a skip list needs a player that honours multi-entry edit lists (ffmpeg and Chromium\'s <video src> do, '
             'author-run; Firefox and Chromium MSE are sourced as not; others untested, docs/design/skip-list.md '
             'section 7). Nothing is removed: the file does not shrink, the skipped material is still in it, and a '
             'player that ignores edit lists shows all of it; --ranges is the alternative that removes it')
    if repair:
        sys.stderr.write(f'NOTE: parameter sets: {ps_state}. The source\'s sample entry (avcC) does not hold the sets its '
                         'stream is coded with, and '
                         + (f'the keyframe in sample {seek_fixed[0] + 1}, where a seek into a later range starts decoding, '
                            'does not carry them' if seek_fixed else 'this list never decodes the sample that carries them')
                         + ', so OUT\'s sample entry is written with them (the avcC box in the moov; the mdat is IN\'s, '
                         'unchanged; docs/design/skip-list.md section 6)\n')
    if seek_bad:
        q, key, w_ = seek_bad
        warn(f'parameter sets: sample {w_ + 1} carries {name_[key[0]]} {key[1]} with a content that differs from the '
             f'sample entry\'s (avcC), and the keyframe in sample {q + 1} does not carry it. Played from the start the '
             'file is right; a seek in ffmpeg to a later range (any seek that starts decoding at that keyframe) lands '
             'on wrong or damaged pictures, as it does in the source itself. --ranges rebuilds the stream with its '
             'own parameter sets and does not have this (docs/design/skip-list.md section 6)'
             + (f'. (The sample entry of OUT is not rewritten for this file: {seek_why}.)' if seek_why else ''))
    aud = {}
    if heads:
        try:
            import av
            with av.open(outp) as c:
                rate = {s_.index + 1: s_.codec_context.sample_rate for s_ in c.streams if s_.type == 'audio'}
        except Exception as ex:
            rate = {}
            warn(f'audio placement not measured: libavformat could not open the output ({ex})')
        for t, hs in heads.items():
            A = T[t]
            if A['kind'] != b'soun' or t not in rate or A['offsets'] is None: continue
            for h_ in hs: h_['sr'] = rate[t] or A['ts']
            lead_t = sum(e_[0] for e_ in edits[t][:next((q for q, e_ in enumerate(edits[t]) if e_[1] != -1), 0)])
            try:
                aud[t] = _ffmpeg_audio(outp, t, A, hs, P, mts, lead_t)
            except Exception as ex:
                aud[t] = dict(ranges=None, samples=None, note=f'{type(ex).__name__}: {ex}')
            if len(hs) > 1:
                if aud[t]['ranges'] is None:
                    warn(f'audio track {t}: where an ffmpeg-based player (ffmpeg, Chromium) places each later '
                         f'range\'s audio is unknown ({aud[t]["note"]}); the edit list itself is exact')
                else:
                    warn(f'audio track {t}: an ffmpeg-based player (ffmpeg, Chromium) plays each later range\'s '
                         'audio early by (measured on this output through libavformat) ' + ', '.join(
                             f'range {h_["range"]}: {h_["samples"]} samples ({h_["ms"]} ms)' for h_ in aud[t]['ranges'][1:])
                         + '; it starts each later entry at its first whole packet and trims no entry\'s end; the '
                         'edit list itself is exact (docs/design/skip-list.md section 8)')
    print(json.dumps(dict(skip_list=dict(
        ranges=[list(r) for r in R], requested=dict(keep=keep) if keep is not None else dict(skip=skip),
        frames=N, layout=('single entry' if k == 1 else 'Ps' if scale > 1 else 'P'), timescale_factor=scale if k > 1 else 1,
        video_timescale=vt * (scale if k > 1 else 1), preroll=[s - K for K, s in pr], whole_frame_shift=X if k > 1 else 0,
        ctts_added=bool(k > 1 and not V['has_ctts'] and any(off)), movie_timescale=mts, segments=segs,
        presentation_starts=P, edits={str(t): [list(e_) for e_ in v] for t, v in edits.items()},
        audio_head_ffmpeg={str(t): a['ranges'] for t, a in aud.items()},
        audio_ffmpeg={str(t): a for t, a in aud.items()}, parameter_sets=ps_state,
        sample_entry_rewritten=bool(repair)), warnings=warnings)))
    return 0


if __name__ == '__main__':
    _a = [x for x in sys.argv[1:] if not x.startswith('--')]
    _keep = next((x.split('=', 1)[1] for x in sys.argv[1:] if x.startswith('--keep=')), None)
    _skip = next((x.split('=', 1)[1] for x in sys.argv[1:] if x.startswith('--skip=')), None)
    if len(_a) != 2 or any(not x.startswith(('--keep=', '--skip=')) for x in sys.argv[1:] if x.startswith('--')):
        sys.exit('usage: muxjoin.py IN.mp4 OUT.mp4 --keep=A1-B1,A2-B2,...   (skip list: OUT plays only these display '
                 'frame ranges of IN)\n       muxjoin.py IN.mp4 OUT.mp4 --skip=A1-B1,...        (the ranges to leave out '
                 'instead)\n  OUT holds IN\'s mdat unchanged; only edit lists and the video stts/ctts differ '
                 '(docs/design/skip-list.md). Exit 0 written, 3 refused (nothing written).')
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import remuxin  # T6: a skip list needs IN's own mdat, so a container that must be remuxed first is refused
    _why = remuxin.skip_list_refusal(_a[0])
    if _why is not None:
        sys.stderr.write('REFUSED: ' + _why + '\n')
        sys.exit(3)
    sys.exit(skip_main(_a[0], _a[1], _keep, _skip))
