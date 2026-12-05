#!/usr/bin/env python3
"""idrcut VP9 mode: start a VP9 stream at DISPLAY frame N exactly (docs/design/vp9-exact-start.md).

  vp9tiers.py IN.webm|IN.mkv|IN.mp4 N OUT [--summary=FILE] [--no-audio] [--refuse-dropped-streams]
  vp9tiers.py IN --plan            the method for every display frame, nothing written

  copy   N is a keyframe: the packets from N, untouched.
  tier1  the hidden-frame start at N (vp9cut.cut): no shown frame re-coded.
  tier2  the shown frames N..m-1 re-encoded lossless by libvpx, then the tier-1 superframe at m, the
         next display frame tier 1 can start before the next keyframe.
  tier3  the shown frames N..K-1 re-encoded lossless (K = the next keyframe, or the end of the
         stream), then the packets from K untouched. Needs no decoder state.
  crafted  tier 1's hidden head, then frame N re-coded at the symbol level (vp9tile.py: its inter modes and
         vectors written against candidate lists without the previous frame's vectors, every other symbol
         kept), then the packets after N. For a frame tier 1 refuses only because it reads the vectors of a
         shown predecessor. Not where frame N adapts its probabilities, has a compound block, or has a block
         whose vector cannot be written exactly (an odd vector without the high-precision bit); never a
         nearby vector instead.
  crafted2 the shown frames N..m-1 re-encoded lossless, then the crafted start at m: the first m after N
         where tier 1 or crafted applies (tier 1 first: that is tier2).
Order: copy, tier1, crafted, then per m from N+1: tier2, crafted2; then tier3. The crafted methods are tried at
a frame m only when the next keyframe K (or the end of the stream) is at least 4 frames on (K - m >= 4): nearer,
tier 3's lossless frames cost less than tier 1's head (crafted-spike sweep, design section 2). The first method
that applies is used. The crafted parse reads every frame from the keyframe before N to the crafted frame (N, or
m), never more; --plan parses every frame of the file (seconds per frame at 720p). Display frame d = packet d: every packet must hold exactly one
shown frame, as its last frame. Decoder state comes from the frame headers only (vp9hdr.py); there
is no compiled helper and no ffmpeg binary: demux, decode, the lossless encodes and the mux are PyAV.

Tool form of spikes/vp9/vp9tiers.py (the checked prototype). Changed: WebM/Matroska and MP4 read
and written directly (the same container out, source times shifted so that frame N is at 0, the
stream's parameters, display size and colour tags copied); the headers are parsed from the last
keyframe packet at or before N up to the next keyframe, not over the file; the lossless frames carry
the source stream's colour space and range. One stderr line 'METHOD: <method> (<reason>)' per cut and
a JSON summary on stdout (method, reason, recoded_frames, bytes_added, state). A refusal prints
'REFUSED: <reason>', writes no file and exits 3.
Audio (version 12.4, avaudio.py): every audio track is copied packet by packet from before frame N, never re-encoded,
in sync with frame N's time: MP4 by the track's edit list; WebM/MKV Opus by the OpusHead pre-skip and CodecDelay; other
Matroska codecs start up to the pre-roll before frame N and the video moves that much later (JSON video_shift_seconds).
Every other stream (subtitles, data, attachments, further video, chapters) is named in a WARNING line and in the JSON's
dropped_streams. --no-audio: no audio (named in WARNING lines); --refuse-dropped-streams: refuse (exit 3, nothing written)
when anything of the source would not be carried, --no-audio's tracks excepted. Without audio the output is the same
as version 12.3's.
VP9CUT_NO_STATE=1 leaves the state frames out and, in the crafted methods, re-codes every inter block of the
crafted frame as ZEROMV (zero vector field, same labels): a check aid (negative control), never a way to cut.
"""
import json, os, sys
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import av  # noqa: E402
import vp9cut, vp9hdr, vp9tile  # noqa: E402
import avaudio  # noqa: E402
from vp9cut import Refuse  # noqa: E402

R_PROFILE = 'profile other than 0: hidden frames and the lossless head are built for 8-bit 4:2:0 only'
R_SIZE = 'the frame size changes in the file: slot pictures and the head are encoded at one size; reference scaling not handled'
R_PACKET = 'packet %d does not hold exactly one shown frame as its last frame: display frames cannot be named by packet'
R_RENDER = 'render size differs from frame size: the lossless frames would show at another size'
R_NOSTART = 'the stream cannot be read: it starts on neither a keyframe nor an intra-only frame'
R_RANGE = 'N outside the stream: N=%d, the stream has %s display frames'
# VP9 color_space (keyframe header) -> libavcodec AVCOL_SPC; the color_range bit + 1 is AVCOL_RANGE
CRAFT_MIN = 4  # K - m at least this for a crafted frame at m (crafted-spike sweep: crafted smaller at K-N >= 4, tier 3 at <= 2)
SPC = {0: 2, 1: 5, 2: 1, 3: 6, 4: 7, 5: 9, 6: 3}


def unsupported(e):
    t = str(e)
    return Refuse(R_PROFILE if 'profile' in t else R_RENDER if 'render' in t else 'the stream cannot be read: ' + t)


class Codec:
    """Decode and lossless encode through PyAV (libavcodec's vp9 decoder, the libvpx-vp9 encoder)."""

    def __init__(self, w, h, color_space, color_range):
        self.w, self.h, self.cs, self.cr = w, h, color_space, color_range

    def decode(self, packets):
        c = av.CodecContext.create('vp9', 'r')
        c.thread_count = 1
        out = []
        for p in packets:
            out += c.decode(av.Packet(p))
        out += c.decode(None)
        for f in out:
            if (f.width, f.height, f.format.name) != (self.w, self.h, 'yuv420p'):
                raise Refuse('the decode gave a %dx%d %s picture, expected %dx%d yuv420p' % (f.width, f.height, f.format.name, self.w, self.h))
        return out

    def slot_pictures(self, packets, count):
        pics = self.decode(packets)
        if len(pics) != len(packets):  # every probe packet shows one picture
            raise Refuse('the probe decode gave %d pictures, expected %d' % (len(pics), len(packets)))
        return pics[-count:]

    def lossless(self, pics, pair=False, one_tile=True):
        c = av.CodecContext.create('libvpx-vp9', 'w')
        c.width, c.height, c.pix_fmt, c.gop_size, c.thread_count = self.w, self.h, 'yuv420p', 100000, 1
        c.time_base = Fraction(1, 1000)
        o = {'lossless': '1', 'lag-in-frames': '0', 'auto-alt-ref': '0', 'colorspace': str(SPC[self.cs]), 'color_range': str(self.cr + 1)}
        if one_tile:
            o['tile-columns'] = '0'
        if pair:
            o['error-resilient'] = 'default'
        c.options = o
        out = []
        for i, f in enumerate(pics):
            f.pts, f.pict_type = i, 0  # no picture type: the decoder's 'I' would force a keyframe
            out += [bytes(p) for p in c.encode(f)]
        out += [bytes(p) for p in c.encode(None)]
        if len(out) != len(pics):
            raise Refuse('the lossless encode gave %d packets for %d pictures' % (len(out), len(pics)))
        return out


def is_key(data):
    """The packet's first frame is a keyframe (one byte read; raises on a profile other than 0)."""
    if data[0] & 0x30:
        raise Refuse(R_PROFILE)
    return (data[0] & 0xfc) == 0x80


class Window:
    """The packets from a keyframe packet (display frame `base`) up to the next keyframe packet or the end.
    keyless: the stream has no keyframe before these packets; they start at the stream's first packet (base 0),
    which must start on an intra-only frame. Every display frame of such a window is tier 3: decoded from the
    stream's first packet and re-coded lossless up to the next keyframe or the end, N = 0 included, so the output
    starts on a keyframe. A profile-0 intra-only frame is BT.601, studio range (it has no colour fields)."""

    def __init__(self, pk, base, ends_on_key, keyless=False):
        self.pk, self.base, self.ends_on_key, self.keyless = pk, base, ends_on_key, keyless
        self.frames, self.pkt_of, self.shown_n, self.heads = [], [], [], []
        for i, p in enumerate(pk):
            fr = vp9cut.split_superframe(p)
            heads = [vp9cut.parse_head(f) for f in fr]
            if sum(1 for h in heads if h['show'] or h['existing']) != 1 or not (heads[-1]['show'] or heads[-1]['existing']):
                raise Refuse(R_PACKET % (base + i))
            self.frames += fr
            self.heads += heads
            self.pkt_of += [i] * len(fr)
            self.shown_n.append(len(self.frames) - 1)
        try:
            recs, ctxs = vp9hdr.parse_stream(self.frames)
        except vp9hdr.Unsupported as e:
            raise unsupported(e)
        self.recs = recs
        if keyless:
            if recs[0]['intra_only'] != '1':
                raise Refuse(R_NOSTART)
            recs[0].update(color_space='1', color_range='0')
        if len(set((r['w'], r['h']) for r in recs)) != 1:
            raise Refuse(R_SIZE)
        self.w, self.h = int(recs[0]['w']), int(recs[0]['h'])
        self.codec = Codec(self.w, self.h, int(recs[0]['color_space']), int(recs[0]['color_range']))
        self.hstate = (recs, lambda j, k: ctxs[j][k], open(vp9hdr.DEFAULT_CTX, 'rb').read())
        self.plans = {}
        self.crafts, self._hdrs, self._chain = {}, None, (0, None, None)  # crafted methods: per m, and the parse cursor
        self.parse_s = 0.0  # seconds spent in the tile parse (summary field)

    def _cut(self, m, plan_only):
        return vp9cut.cut(self.pk, self.shown_n[m], self.hstate, self.codec, plan_only, (self.frames, self.pkt_of, self.heads))

    def plan(self, m):  # ('ok', 'hdr') or ('no', reason); m is a packet index in the window
        if m not in self.plans:
            try:
                self._cut(m, True)
                self.plans[m] = ('ok', 'hdr')
            except Refuse as e:
                self.plans[m] = ('no', str(e))
        return self.plans[m]

    def _parse(self, f, craft):
        """vp9tile.Frame of frame f (craft: the crafted re-code, compound refused), parsing the chain from the window's
        keyframe only once: the cursor keeps the vector field of the last decoded frame parsed (frames are asked for in
        increasing order by method(); an earlier one restarts from the keyframe). Raises vp9tile.Unsupported."""
        import time
        t0 = time.time()
        try:
            if self._hdrs is None:
                self._hdrs = vp9tile.headers(self.frames)
            i, prev, err = self._chain
            if err is not None and f >= i:
                raise vp9tile.Unsupported(err)
            if f < i:
                i, prev = 0, None
            H = self._hdrs
            while i <= f:
                h = H[i]
                if h['existing']:
                    i += 1
                    continue
                if h['key']:
                    prev = [vp9tile.INTRA_MI] * (((h['w'] + 7) >> 3) * ((h['h'] + 7) >> 3))
                    i += 1
                    continue
                why = ('intra-only frame in the chain' if h['intra_only'] else 'segmentation' if h['seg_en']
                       else 'context unknown (an adapting frame saved into it)' if h['fc'] is None else None)
                if why:
                    self._chain = (i, prev, why)
                    raise vp9tile.Unsupported(why)
                if i == f and craft:
                    self._chain = (i, prev, None)  # a refusal inside f (compound) leaves the cursor before f
                    fr = vp9tile.Frame(self.frames[i], h, prev, craft=True, refuse_compound=True)
                    self._chain = (i + 1, fr.grid, None)  # the crafted parse keeps the source's vectors in its grid
                    if os.environ.get('VP9CUT_NO_STATE'):  # the control's bytes; the choice above stays the true parse's
                        fr.zero_frame = vp9tile.Frame(self.frames[i], h, prev, craft=True, refuse_compound=True, zero=True)
                    return fr
                fr = vp9tile.Frame(self.frames[i], h, prev)
                prev = fr.grid
                i += 1
                self._chain = (i, prev, None)
                if i - 1 == f:
                    return fr
            raise vp9tile.Unsupported('frame f is not a decoded frame')
        finally:
            self.parse_s += time.time() - t0

    def crafted(self, m):
        """('ok', crafted frame bytes, stats) or ('no', reason): can frame N = m (a packet index in the window) start
        with a crafted shown frame? Tier 1's head plus frame m re-coded at the symbol level (vp9tile.py) against
        candidate lists without the previous frame's vectors, every other symbol kept (design 5.2, 5.3)."""
        if m in self.crafts:
            return self.crafts[m]
        f = self.shown_n[m]
        R = self.recs[f]
        res = None
        if self.keyless:
            res = ('no', 'no keyframe at or before N')
        else:
            recs = [dict(x) for x in self.recs]
            recs[f]['useprev'] = '0'
            try:
                vp9cut.cut(self.pk, f, (recs, self.hstate[1], self.hstate[2]), self.codec, True, (self.frames, self.pkt_of, self.heads))
            except Refuse as e:
                res = ('no', 'tier 1 refuses it without the vector read too: %s' % e)
        if res is None and R['fpar'] == '0' and R['errres'] == '0':
            res = ('no', 'frame N adapts its probabilities (the re-coded symbols change the counts, so the saved context would differ)')
        if res is None:
            try:
                fr = self._parse(f, True)
            except vp9tile.Unsupported as e:
                res = ('no', 'the tile parse refuses it: %s' % e)
            else:
                if fr.stats[2]:
                    res = ('no', '%d unwritable blocks (an odd vector with no high-precision bit at the new best candidate)' % fr.stats[2])
                else:
                    res = ('ok', vp9tile.crafted_frame(self.frames[f], getattr(fr, 'zero_frame', fr)), fr.stats)
        self.crafts[m] = res
        return res

    def _crafted_cut(self, m):
        f = self.shown_n[m]
        frames = list(self.frames)
        frames[f] = self.crafts[m][1]
        recs = [dict(x) for x in self.recs]
        recs[f]['useprev'] = '0'
        return vp9cut.cut(self.pk, f, (recs, self.hstate[1], self.hstate[2]), self.codec, False, (frames, self.pkt_of, self.heads))

    def lossless(self, a, b):
        pics = self.codec.decode(self.pk[:b])
        if len(pics) != b:
            raise Refuse('the source decode gave %d pictures for %d packets' % (len(pics), b))
        return self.codec.lossless(pics[a:b], one_tile=False)

    def method(self, n):
        """(tier, packet index m or end, reason text, re-coded frames, state, why tier 1 is not at N)."""
        B, end = self.base, len(self.pk)
        if self.keyless:
            return ('tier3', end, '%d shown frames re-coded lossless up to %s; no decoder state used; no keyframe at or before N, '
                    'decoded from the stream\'s first packet' % (end - n, 'the keyframe at d=%d' % (B + end) if self.ends_on_key
                                                                 else 'the end of the stream'), end - n, 'none', None)
        if n == 0:
            return 'copy', 0, 'N is a keyframe; packets copied from N', 0, 'none', None
        if self.plan(n)[0] == 'ok':
            return 'tier1', n, 'hidden-frame start at N, no shown frame re-coded; state=hdr', 0, 'hdr', None
        why = self.plan(n)[1]
        # crafted methods: only where the next keyframe (or the end) is at least CRAFT_MIN frames after the crafted
        # frame, the byte crossover against tier 3 (design section 2); nearer, tier 3 is smaller and no parse is run
        self.craft_why = None
        if end - n >= CRAFT_MIN:
            c = self.crafted(n)
            if c[0] == 'ok':
                return ('crafted', n, 'hidden-frame start at N with frame N re-coded at the symbol level (crafted, no previous-frame '
                        'vectors); state=hdr', 0, 'hdr', why)
            self.craft_why = c[1]
        else:
            self.craft_why = 'the next keyframe or the end is %d frames from N, under %d (tier 3 is smaller)' % (end - n, CRAFT_MIN)
        for m in range(n + 1, end):
            if self.plan(m)[0] == 'ok':
                return 'tier2', m, '%d shown frames re-coded lossless, then hidden-frame start at d=%d; state=hdr' % (m - n, B + m), m - n, 'hdr', why
            if end - m >= CRAFT_MIN and self.crafted(m)[0] == 'ok':
                return ('crafted2', m, '%d shown frames re-coded lossless, then hidden-frame start at d=%d with that frame crafted; state=hdr'
                        % (m - n, B + m), m - n, 'hdr', why)
        return ('tier3', end, '%d shown frames re-coded lossless up to %s; no decoder state used'
                % (end - n, 'the keyframe at d=%d' % (B + end) if self.ends_on_key else 'the end of the stream'), end - n, 'none', why)

    def build(self, n):
        """The output packets for the window's display frames n.. as [(data, key packet)], and the method."""
        M = self.method(n)
        tier, x = M[0], M[1]
        self.t1 = None  # the tier-1 packet's make-up, for the summary
        if tier in ('tier1', 'tier2', 'crafted', 'crafted2'):
            t = self._cut(x, False) if tier in ('tier1', 'tier2') else self._crafted_cut(x)
            first, self.t1 = t['first'], {'slot_pictures': t['slot_contents'], 'state_frames': t['hidden_frames'] - t['slot_contents'],
                                          'contexts': t['contexts'], 'bytes': len(t['first'])}
        if tier == 'copy':
            pk = [(self.pk[0], True)]
        elif tier in ('tier1', 'crafted'):
            pk = [(first, True)]
        elif tier in ('tier2', 'crafted2'):
            pk = [(p, i == 0) for i, p in enumerate(self.lossless(n, x))] + [(first, True)]
        else:
            pk = [(p, i == 0) for i, p in enumerate(self.lossless(n, x))]
        pk += [(p, False) for p in self.pk[n + len(pk):]]
        return pk, M


def packets_of(container, stream):
    for p in container.demux(stream):
        if p.size:
            yield bytes(p), p.pts, p.dts, p.duration


def tail_check(state, data, d):
    """A copied packet after the window: one shown frame as its last frame, profile 0, one frame size, render size."""
    fr = vp9cut.split_superframe(data)
    shown = 0
    for i, f in enumerate(fr):
        try:
            h = vp9hdr.parse_uncompressed(f, state['slots'], state['st'])
        except vp9hdr.Unsupported as e:
            raise unsupported(e)
        if h['show'] or h['existing']:
            shown += 1
            if i != len(fr) - 1:
                raise Refuse(R_PACKET % d)
        if h['existing']:
            continue
        if (h['w'], h['h']) != state['size']:
            raise Refuse(R_SIZE)
        if h.get('render', state['size']) != state['size']:
            raise Refuse(R_RENDER)
        for s in range(8):
            if h['refresh'] >> s & 1:
                state['slots'][s] = (h['w'], h['h'])
    if shown != 1:
        raise Refuse(R_PACKET % d)


# ---------------------------------------------------------------- Matroska display size and DefaultDuration
# libavformat's Matroska muxer writes DisplayWidth/DisplayHeight from the stream's aspect ratio and DefaultDuration
# from its average frame rate, neither of which PyAV lets a mux stream set (the MP4 muxer reads the codec parameters,
# which the template carries, and stores every sample's duration). So the elements are added to the written file's
# TrackEntry, and the Void element the muxer leaves after its SeekHead shrinks by the same number of bytes: nothing
# after the Tracks element moves, and only the SeekHead's positions of Info and Tracks change. Without a
# DefaultDuration a demuxer has no duration for a SimpleBlock; the value written is the source Track's own.
def _eid(b, p):
    n = 9 - b[p].bit_length()
    return b[p:p + n], p + n


def _esize(b, p):
    n = 9 - b[p].bit_length()
    return int.from_bytes(b[p:p + n], 'big') & ((1 << 7 * n) - 1), p + n


def _el(eid, payload):
    n = 1
    while len(payload) >= (1 << 7 * n) - 1:
        n += 1
    return eid + ((1 << 7 * n) | len(payload)).to_bytes(n, 'big') + payload


def _el_sized(eid, payload, total):
    """the element in `total` bytes when a size field of 1 to 8 bytes that holds the payload's size gives that (a size
    written in more bytes than it needs is valid EBML; the muxer writes a TrackEntry's in 8), else as _el writes it"""
    w = total - len(eid) - len(payload)
    if not 1 <= w <= 8 or len(payload) >= (1 << 7 * w) - 1:
        return _el(eid, payload)
    return eid + ((1 << 7 * w) | len(payload)).to_bytes(w, 'big') + payload


def _kids(b, p, end):
    out = []
    while p < end:
        eid, q = _eid(b, p)
        size, q = _esize(b, q)
        out.append((bytes(eid), p, q, q + size))
        p = q + size
    return out


def _crc(payload):
    """An element's payload with its CRC-32 child (if it has one, it is first) recomputed."""
    import zlib
    if payload[:2] == b'\xbf\x84':
        return b'\xbf\x84' + zlib.crc32(payload[6:]).to_bytes(4, 'little') + payload[6:]
    return payload


def mkv_default_duration(path):
    """The DefaultDuration (ns) of the first video Track of a Matroska/WebM file, None when it has none. Reads the
    Tracks element only (found before the first Cluster, or through the SeekHead); raises ValueError when there is none."""
    return mkv_video_timing(path)[0]


def mkv_frame_rate(path):
    """The payload bytes of the first video Track's Video FrameRate element (0x2383E3, a float), None when it has none."""
    return mkv_video_timing(path)[1]


def mkv_video_timing(path):
    """(DefaultDuration in ns or None, the Video element's FrameRate payload bytes or None) of the first video Track.
    libavformat's Matroska demuxer takes a packet's duration from DefaultDuration, else from FrameRate (1/FrameRate)."""
    SEEKHEAD, TRACKS, CLUSTER = b'\x11\x4d\x9b\x74', b'\x16\x54\xae\x6b', b'\x1f\x43\xb6\x75'
    with open(path, 'rb') as f:
        def el(p):  # (id, payload start, payload size or None when unknown)
            f.seek(p)
            b = f.read(16)
            eid, q = _eid(b, 0)
            n = 9 - b[q].bit_length()
            raw = int.from_bytes(b[q:q + n], 'big') & ((1 << 7 * n) - 1)
            return bytes(eid), p + q + n, None if raw == (1 << 7 * n) - 1 else raw

        def payload(e):
            f.seek(e[1])
            return f.read(e[2])

        e = el(0)
        if e[0] != b'\x1a\x45\xdf\xa3' or e[2] is None:
            raise ValueError('no EBML head')
        seg = el(e[1] + e[2])
        if seg[0] != b'\x18\x53\x80\x67':
            raise ValueError('no Segment')
        p, tracks, seekpos = seg[1], None, None
        for _ in range(64):
            e = el(p)
            if e[0] == TRACKS:
                tracks = e
                break
            if e[0] == CLUSTER or e[2] is None:
                break
            if e[0] == SEEKHEAD:
                b = payload(e)
                for sk in _kids(b, 0, len(b)):
                    if sk[0] == b'\x4d\xbb':
                        parts = {x[0]: bytes(b[x[2]:x[3]]) for x in _kids(b, sk[2], sk[3])}
                        if parts.get(b'\x53\xab') == TRACKS:
                            seekpos = seg[1] + int.from_bytes(parts[b'\x53\xac'], 'big')
            p = e[1] + e[2]
        if tracks is None and seekpos is not None:
            tracks = el(seekpos)
        if tracks is None or tracks[0] != TRACKS or tracks[2] is None:
            raise ValueError('no Tracks element')
        b = payload(tracks)
        for ent in _kids(b, 0, len(b)):
            if ent[0] != b'\xae':
                continue
            kids = {x[0]: bytes(b[x[2]:x[3]]) for x in _kids(b, ent[2], ent[3])}
            if kids.get(b'\x83') == b'\x01':
                vid = [x for x in _kids(b, ent[2], ent[3]) if x[0] == b'\xe0']
                fr = {x[0]: bytes(b[x[2]:x[3]]) for x in _kids(b, vid[0][2], vid[0][3])}.get(b'\x23\x83\xe3') if vid else None
                return (int.from_bytes(kids[b'\x23\xe3\x83'], 'big') if b'\x23\xe3\x83' in kids else None), fr
        raise ValueError('no video Track')


def mkv_track(path, disp=None, default_duration=None, frame_rate=None):
    """Add to the one video track of a Matroska/WebM file written by this tool: disp = (DisplayWidth, DisplayHeight,
    DisplayUnit; 3 = the two numbers are an aspect ratio, 0 = pixels, not written), DefaultDuration (ns) and/or
    frame_rate (the source's Video FrameRate payload bytes, written unchanged inside the Video element).
    False (file untouched) when the file's head is not laid out as expected."""
    VIDEO = b'\xe0'

    def rebuild(b, e):
        vids = [x for x in _kids(b, e[2], e[3]) if x[0] == VIDEO]
        if len(vids) != 1 or (disp and any(x[0] in (b'\x54\xb0', b'\x54\xba') for x in _kids(b, vids[0][2], vids[0][3]))):
            return None
        v = vids[0]
        num = lambda x: x.to_bytes(max(1, (x.bit_length() + 7) // 8), 'big')
        video = bytes(b[v[1]:v[3]])
        if disp or frame_rate:
            # without an aspect ratio the muxer's Matroska (not WebM) mode writes DisplayUnit 'unknown' (54B2): dropped
            drop = ([b'\x54\xb2'] if disp else []) + ([b'\x23\x83\xe3'] if frame_rate else [])
            keep = b''.join(bytes(b[x[1]:x[3]]) for x in _kids(b, v[2], v[3]) if x[0] not in drop)
            if disp:
                dw, dh, unit = disp
                keep += _el(b'\x54\xb0', num(dw)) + _el(b'\x54\xba', num(dh)) + (_el(b'\x54\xb2', num(unit)) if unit else b'')
            if frame_rate:
                keep += _el(b'\x23\x83\xe3', frame_rate)
            video = _el(VIDEO, keep)
        before = bytes(b[e[2]:v[1]])
        if default_duration:  # before the Video element, where the muxer itself writes it; one it wrote is replaced
            before = b''.join(bytes(b[x[1]:x[3]]) for x in _kids(b, e[2], v[1]) if x[0] != b'\x23\xe3\x83')
            before += _el(b'\x23\xe3\x83', num(default_duration))
        return _el(b'\xae', before + video + b[v[3]:e[3]])
    # the video TrackEntry: the one entry with a Video element (version 12.4: audio entries may follow it)
    return mkv_entry(path, lambda b, e: any(x[0] == VIDEO for x in _kids(b, e[2], e[3])), rebuild)


def mkv_entry(path, pick, rebuild):
    """Rewrite one TrackEntry of a Matroska/WebM file written by this tool, in its head: pick(b, entry) selects the one
    entry (exactly one must match), rebuild(b, entry) gives its new bytes (None: file untouched). The Void element the
    muxer leaves after its SeekHead absorbs the size change, so nothing after the Tracks element moves.
    False (file untouched) when the file's head is not laid out as expected."""
    SEEKHEAD, VOID, INFO, TRACKS, ENTRY = b'\x11\x4d\x9b\x74', b'\xec', b'\x15\x49\xa9\x66', b'\x16\x54\xae\x6b', b'\xae'
    with open(path, 'r+b') as f:
        b = f.read(1 << 20)
        try:
            top = _kids(b, 0, 1)[0]
            if top[0] != b'\x1a\x45\xdf\xa3':
                return False
            eid, q = _eid(b, top[3])
            _, seg = _esize(b, q)
            if bytes(eid) != b'\x18\x53\x80\x67':
                return False
            k = []
            p = seg
            for _ in range(4):
                k.append(_kids(b, p, p + 1)[0])
                p = k[-1][3]
            if [x[0] for x in k] != [SEEKHEAD, VOID, INFO, TRACKS] or p > len(b):
                return False
            sh, vo, info, tr = k
            entries = [x for x in _kids(b, tr[2], tr[3]) if x[0] == ENTRY and pick(b, x)]
            if len(entries) != 1:
                return False
            e = entries[0]
            entry = rebuild(b, e)
            if entry is None:
                return False
            tracks = _el(TRACKS, _crc(b[tr[2]:e[1]] + entry + b[e[3]:tr[3]]))
            delta = len(tracks) - (tr[3] - tr[1])
            T = (vo[3] - vo[1]) - delta
            if T < 2:
                return False
            void = b'\xec' + (bytes([0x80 | (T - 2)]) + bytes(T - 2) if T < 10 else b'\x01' + (T - 9).to_bytes(7, 'big') + bytes(T - 9))
            head = bytearray(b[sh[1]:sh[3]])
            for sk in _kids(b, sh[2], sh[3]):
                if sk[0] != b'\x4d\xbb':
                    continue
                parts = {x[0]: x for x in _kids(b, sk[2], sk[3])}
                if bytes(b[parts[b'\x53\xab'][2]:parts[b'\x53\xab'][3]]) in (INFO, TRACKS):
                    pos = parts[b'\x53\xac']
                    val = int.from_bytes(b[pos[2]:pos[3]], 'big') - delta
                    head[pos[2] - sh[1]:pos[3] - sh[1]] = val.to_bytes(pos[3] - pos[2], 'big')
            hl = sh[2] - sh[1]
            head = bytes(head[:hl]) + _crc(bytes(head[hl:]))
            new = head + void + b[info[1]:info[3]] + tracks
            if len(new) != tr[3] - sh[1]:
                return False
        except (IndexError, KeyError, ValueError, OverflowError):
            return False
        f.seek(sh[1])
        f.write(new)
    return True


# ---------------------------------------------------------------- MP4 stored sample deltas
# PyAV reports a duration for the last packet that libavformat's mov demuxer derives (the mean delta, or the frame rate),
# not the delta the source's stts stores for that sample (0 included). The tool writes the stored one.
def _boxes(f, start, end):
    p = start
    while p + 8 <= end:
        f.seek(p)
        h = f.read(16)
        size, typ, hl = int.from_bytes(h[:4], 'big'), h[4:8], 8
        if size == 1:
            size, hl = int.from_bytes(h[8:16], 'big'), 16
        elif size == 0:
            size = end - p
        if size < hl:
            return
        yield typ, p + hl, p + size
        p += size


def mp4_video_timing(path):
    """(timescale, [stored delta per sample], elst entries [(segment_duration, media_time, rate)] or None) of the first
    video track (hdlr 'vide'), read from moov/trak/mdia/{mdhd,hdlr,minf/stbl/stts} and edts/elst; ValueError when absent."""
    with open(path, 'rb') as f:
        f.seek(0, 2)
        end = f.tell()
        kid = lambda b, t: next(((s, e) for ty, s, e in _boxes(f, b[0], b[1]) if ty == t), None)
        moov = next(((s, e) for ty, s, e in _boxes(f, 0, end) if ty == b'moov'), None)
        if moov is None:
            raise ValueError('no moov box')
        for ty, s, e in _boxes(f, *moov):
            if ty != b'trak':
                continue
            mdia = kid((s, e), b'mdia')
            hdlr = mdia and kid(mdia, b'hdlr')
            if not hdlr:
                continue
            f.seek(hdlr[0] + 8)
            if f.read(4) != b'vide':
                continue
            mdhd = kid(mdia, b'mdhd')
            f.seek(mdhd[0])
            v = f.read(1)[0]
            f.seek(mdhd[0] + (20 if v == 1 else 12))
            scale = int.from_bytes(f.read(4), 'big')
            stts = kid(kid(kid(mdia, b'minf'), b'stbl'), b'stts')
            f.seek(stts[0] + 4)
            n = int.from_bytes(f.read(4), 'big')
            raw = f.read(8 * n)
            deltas = []
            for i in range(n):
                deltas += [int.from_bytes(raw[8 * i + 4:8 * i + 8], 'big')] * int.from_bytes(raw[8 * i:8 * i + 4], 'big')
            elst, edts = None, kid((s, e), b'edts')
            el = edts and kid(edts, b'elst')
            if el:
                f.seek(el[0])
                v = f.read(1)[0]
                f.seek(el[0] + 4)
                m, w = int.from_bytes(f.read(4), 'big'), (8 if v == 1 else 4)
                elst = []
                for _ in range(m):
                    r = f.read(2 * w + 4)
                    elst.append((int.from_bytes(r[:w], 'big'), int.from_bytes(r[w:2 * w], 'big', signed=True),
                                 int.from_bytes(r[2 * w:], 'big') / 65536))
            return scale, deltas, elst, stts[0]
        raise ValueError('no video track')


def mp4_last_delta(path, want, nsamples):
    """Make the last stts delta of the written MP4 equal want (the source's stored one). libavformat's mov muxer is
    checked first; when it stored another value, the last stts entry is rewritten in place (4 bytes, no box moves) if
    it covers that sample alone. Returns (the delta the file stores, route); warns when it is not want."""
    scale, deltas, _, at = mp4_video_timing(path)
    if len(deltas) != nsamples:
        raise ValueError('the written file has %d samples, %d muxed' % (len(deltas), nsamples))
    if deltas[-1] == want:
        return want, 'muxer'
    with open(path, 'r+b') as f:
        f.seek(at + 4)
        n = int.from_bytes(f.read(4), 'big')
        f.seek(at + 8 + 8 * (n - 1))
        if int.from_bytes(f.read(4), 'big') == 1:
            f.write(want.to_bytes(4, 'big'))
            return want, 'stts patched'
    sys.stderr.write('WARNING: the last sample\'s stts delta is %d, the source stores %d\n' % (deltas[-1], want))
    return deltas[-1], 'not carried'


def open_in(path):
    inp = av.open(path)
    vs = [s for s in inp.streams if s.type == 'video']
    if not vs or vs[0].codec_context.name != 'vp9':
        raise Refuse('the first video stream is not VP9')
    fam = 'matroska' if 'matroska' in inp.format.name else 'mp4' if 'mp4' in inp.format.name else None
    if fam is None:
        raise Refuse('the container is not WebM/Matroska or MP4 (%s)' % inp.format.name)
    return inp, vs[0], fam


def plan_all(path):
    inp, st, _ = open_in(path)
    wins, cur, base, i = [], [], 0, 0
    for data, _, _, _ in packets_of(inp, st):
        if is_key(data) and cur:
            wins.append((cur, base, True))
            cur, base = [], i
        cur.append(data)
        i += 1
    wins.append((cur, base, False))
    count = {}
    for pk, base, eok in wins:
        W = Window(pk, base, eok, not is_key(pk[0]))
        for n in range(len(pk)):
            M = W.method(n)
            count[M[0]] = count.get(M[0], 0) + 1
            cw = W.craft_why if M[0] in ('tier2', 'crafted2', 'tier3') and getattr(W, 'craft_why', None) else None
            print('PLAN d=%d METHOD: %s (%s%s%s)' % (base + n, M[0], M[2], '; tier 1 not at N: ' + M[5] if M[5] else '',
                                                    '; crafted not at N: ' + cw if cw else ''))
    print('PLANSUM %s frames=%d %s' % (os.path.basename(path), i, ' '.join('%s=%d' % kv for kv in sorted(count.items()))))


def cut(path, N, outp, no_audio=False, refuse_dropped=False):
    inp, st, fam = open_in(path)
    if N < 0:
        raise Refuse(R_RANGE % (N, 'only'))
    ext = os.path.splitext(outp)[1].lower()
    fmt = ('webm' if ext == '.webm' else 'matroska') if fam == 'matroska' else ('mov' if ext == '.mov' else 'mp4')
    it = packets_of(inp, st)
    buf, base, i, pending = [], 0, -1, None
    for rec in it:  # one byte per packet (keyframe or not); nothing is kept from before the last keyframe at or before N
        i += 1
        if is_key(rec[0]):
            if i > N:
                pending = rec
                break
            buf, base = [], i
        buf.append(rec)
    count = i + 1 if pending is None else i
    if N >= count and pending is None:
        raise Refuse(R_RANGE % (N, count))
    # version 12.4: audio tracks carried by packet copy (avaudio.py), every other stream named in a WARNING line; after
    # the range check (12.4.1), so an N outside the stream is refused as such under --refuse-dropped-streams too
    others = avaudio.Streams(path, inp, st, fmt, no_audio, refuse_dropped, 'VP9')
    W = Window([r[0] for r in buf], base, pending is not None, not is_key(buf[0][0]))  # no keyframe at or before N: from packet 0
    n = N - base
    head, M = W.build(n)
    tier, _, text, recoded, state, why = M
    warnings = others.warnings

    n_samples = last_delta = route = None  # MP4: the source's stored stts delta of its last sample goes on the last packet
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
    audio = avaudio.Audio(path, others, buf[n][1] * Fraction(st.time_base.numerator, st.time_base.denominator), st.time_base,
                          fam == 'mp4', others.warn) if others.audio else None
    vshift = audio.vshift if audio else 0  # Matroska: the video moves later by the audio's lead-in (no trim there)
    tmp = outp + '.part'
    # a sample whose stored delta is 0 cannot lie inside an edit: the muxer's edit list would end at its start and a
    # demuxer would drop the last frame, so such an output (as its source, an MP4 that stores 0 there) has no edit list
    out = av.open(tmp, 'w', format=fmt, options={'use_editlist': '0'} if last_delta == 0 else {})
    try:
        ost = out.add_stream_from_template(st)
        ost.time_base = st.time_base
        sar = st.sample_aspect_ratio  # as the source container gives it (WebM DisplayWidth/Height, MP4 pasp)
        if sar and sar != ost.codec_context.sample_aspect_ratio:
            ost.codec_context.sample_aspect_ratio = sar  # MP4: the muxer writes pasp and the track size from it
        t0 = buf[n][1] - vshift
        nbytes = [0, 0, N]  # output bytes, source bytes, source packets up to here
        feed = None
        if audio:
            audio.add_streams(out, others.langs)
            feed = audio.feed(out)

        def mux(data, src, key, last=False):
            p = av.Packet(data)
            p.stream, p.time_base = ost, st.time_base
            p.pts = src[1] - t0
            p.dts = (src[2] if src[2] is not None else src[1]) - t0
            # the last packet: the source's stored stts delta, when the source has one sample per packet
            p.duration = last_delta if last and nbytes[2] + 1 == n_samples else src[3]
            p.is_keyframe = key
            if feed:
                feed.before(Fraction(p.dts) * Fraction(st.time_base.numerator, st.time_base.denominator))
            out.mux(p)
            nbytes[0] += len(data)
            nbytes[1] += len(src[0])
            nbytes[2] += 1

        for k, ((data, key), src) in enumerate(zip(head, buf[n:])):
            mux(data, src, key, pending is None and k == len(head) - 1)
        added = nbytes[0] - nbytes[1]
        if pending is not None:  # the packets from the next keyframe on: copied one at a time, never held
            ts = {'slots': [(0, 0)] * 8, 'st': {'w': 0, 'h': 0, 'lfref': [1, 0, -1, -1], 'lfmode': [0, 0]}, 'size': (W.w, W.h)}
            d = base + len(buf)
            tail_check(ts, pending[0], d)
            prev = (pending[0], pending, True)  # held one packet, so the last one is known when it is muxed
            for rec in it:
                d += 1
                tail_check(ts, rec[0], d)
                mux(*prev)
                prev = (rec[0], rec, is_key(rec[0]))
            mux(*prev, last=True)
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
    dd = fr = None
    if fam == 'mp4' and n_samples is not None:
        if nbytes[2] != n_samples:
            warnings.append('the source has %d packets and %d stts samples: the last sample keeps PyAV\'s duration' % (nbytes[2], n_samples))
            sys.stderr.write('WARNING: ' + warnings[-1] + '\n')
            last_delta = None
        else:
            last_delta, route = mp4_last_delta(tmp, last_delta, n_samples - N)
    if fam == 'matroska':
        disp = None
        if sar and sar != 1:
            # as libavformat's muxer writes them: WebM whole pixels (width scaled, rounded), Matroska the reduced aspect ratio
            dar = Fraction(W.w * sar.numerator, W.h * sar.denominator)
            disp = ((W.w * sar.numerator + sar.denominator // 2) // sar.denominator, W.h, 0) if fmt == 'webm' else (dar.numerator, dar.denominator, 3)
        fr = None
        try:
            dd, fr = mkv_video_timing(path)
        except (IndexError, KeyError, ValueError, OverflowError, OSError):
            warnings.append('the source\'s Tracks element could not be read: no DefaultDuration or FrameRate is written')
            sys.stderr.write('WARNING: ' + warnings[-1] + '\n')
        if (disp or dd or fr) and not mkv_track(tmp, disp, dd, fr):
            warnings.append('%s of the source container not carried (the output file\'s head is not laid out as expected)'
                            % ' and '.join(x for x in ('the display size %s' % (st.display_aspect_ratio,) if disp else '',
                                                       'the DefaultDuration %s' % dd if dd else '',
                                                       'the FrameRate' if fr else '') if x))
            sys.stderr.write('WARNING: ' + warnings[-1] + '\n')
    if audio and fam == 'matroska':
        try:
            audio.finish(tmp)
        except BaseException:
            os.remove(tmp)
            raise
    os.replace(tmp, outp)
    tail = '; tier 1 not at N: ' + why if why else ''
    cw = getattr(W, 'craft_why', None)
    if tier in ('tier2', 'crafted2', 'tier3') and cw:
        tail += '; crafted not at N: ' + cw
    crafted = None
    if tier in ('crafted', 'crafted2'):
        f = W.shown_n[M[1]]
        st6 = W.crafts[M[1]][2]
        crafted = {'frame_d': base + M[1], 'crafted_frame_bytes': len(W.crafts[M[1]][1]), 'source_frame_bytes': len(W.frames[f]),
                   'distance_from_keyframe': M[1], 'inter_blocks': st6[0], 'mode_changed': st6[1], 'compound_blocks': st6[5],
                   'zero_vectors': bool(os.environ.get('VP9CUT_NO_STATE'))}
    sys.stderr.write('METHOD: %s (%s; %+d bytes over the copied frames, %d in all%s)\n' % (tier, text, added, nbytes[0], tail))
    return {'method': tier, 'reason': text + tail, 'recoded_frames': recoded, 'bytes_added': added, 'state': state, 'bytes_total': nbytes[0],
            'N': N, 'container': fmt, 'color_space': W.codec.cs, 'color_range': W.codec.cr, 'default_duration': dd,
            'frame_rate': fr.hex() if fam == 'matroska' and fr else None, 'last_sample_delta': last_delta, 'last_sample_route': route,
            'tier1_packet': W.t1, 'crafted': crafted, 'crafted_not_at_n': cw if tier in ('tier2', 'crafted2', 'tier3') else None,
            'parse_seconds': round(W.parse_s, 3), 'no_state_frames': bool(os.environ.get('VP9CUT_NO_STATE')), 'warnings': warnings,
            **others.summary(), **(audio.summary() if audio else {'audio': [], 'video_shift_seconds': 0.0})}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    opts = dict(a[2:].split('=', 1) if '=' in a else (a[2:], '1') for a in sys.argv[1:] if a.startswith('--'))
    try:
        if 'plan' in opts and len(args) == 1:
            plan_all(args[0])
            return 0
        if len(args) != 3 or not args[1].isdigit():
            sys.stderr.write(__doc__)
            return 2
        s = cut(args[0], int(args[1]), args[2], 'no-audio' in opts, 'refuse-dropped-streams' in opts)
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
