"""mux.py CUT.h264 ORIG.mp4 OUT.mp4 [options] : mux pcmcut's output into MP4 with PyAV (libavformat). v7.

Video: the stream is created from the original file's stream (same avcC unless pcmcut rewrote the SPS), samples are
length-prefixed NAL units. Timestamps come from the original file: an access unit that holds the picture shown k-th in
the source gets the source's k-th presentation time (minus that of the cut frame N) and that frame's duration, in the
source's time base. Pictures before the cut frame get negative times, which the mov muxer turns into an edit list that
hides them; pcmcut's extra IDR (no source picture) goes one frame before the earliest. Sync samples: access unit 0 and
every copied IDR (v5: access unit 0 only).

Decode times: the sorted presentation times, shifted so that no decode time is after its presentation time. Then, unless
--no-space: (1) between two copied access units, an interval shorter than Max(PicSizeInMbs / MaxMBPS, fR) (A.3.1 a /
A.3.2 a; for profiles 66/77/88/100 also the A.3.1 d / A.3.3 j size term) is widened by moving the earlier access units
earlier, but never beyond the source's own decode interval for the same two pictures (v5 could leave such an interval one
tick short where the source's presentation times are irregular); (2) the synthesized access units are moved earlier so
that every removal interval before them and before the first copied one meets those rules (an access unit may hold at
most 384 * MaxMBPS * (tr(n) - tr(n-1)) / MinCR bytes; in MP4 the removal time is the decode time). Presentation times are
unchanged.

Audio: every audio stream of the original is stream-copied (no re-encode), read in ONE demux pass. Placement follows
where decoders PLAY each packet: for fixed-frame codecs (AAC, AC-3, E-AC-3, MP2, MP3) the first packet's time plus the
decoded samples of the packets before it, which equals the packet timestamp unless the source's timestamps are not
contiguous (e.g. ffmpeg -use_editlist 0 stretches the first AAC sample); then the played position is used and a warning
says so, including that Chromium places such audio by its stamps (measured on one source). Copying starts one packet
before the one holding the cut time t_N (decoder pre-roll), with times relative to t_N; the negative times of the
pre-roll become the track's own edit list, so presentation starts at t_N to the sample.
  - AAC whose source track has no edit list and uniform sample timing: AVFoundation drops 2112 priming samples from
    such a track and ffmpeg drops none, so the two decoders play the SOURCE 2112 samples apart, and no cut with an
    explicit audio edit list can match both. By default the cut carries an explicit edit list (exact in ffmpeg, 2112
    samples late in AVFoundation) and says so on stderr. With --match-implicit-priming the cut's AAC track is written
    the same way as the source's (no edit list, starting on a packet boundary D = t_N - start of that packet before
    t_N, one to two packets), every other track gets an empty edit of D, and the video shows frame N from time 0, held
    D longer, with every later picture D later (exact: the video time base becomes one in which the source's ticks and
    D are whole numbers). Each decoder then plays the cut's audio against pictures N+1 on as it plays the source's;
    frame N appears D early (v5 left the first D empty: black in AVFoundation's reader, no image from its generator).
  - The packet holding t_N is the last one of the track (the source's audio ends inside it): ffmpeg's mov demuxer
    gives the last packet the edit's duration and so discards it (mov_fix_index). A copy of the last packet, with its
    full duration, is appended after the end of the audio, and patch_moov cuts the audio edit back to the real end, so
    the copy lies outside the edit and is never presented, and the holding packet is no longer the last.
  - A stream whose audio ends before t_N, or that has no packets, or (with an end point, 11.8.2) starts at or after the
    end of the cut, is omitted with a warning.
Other streams: mov_text subtitles are carried (cues on screen at or after t_N, times relative to t_N, a cue that spans
t_N starts at 0 with the rest of its duration; cue bytes unchanged). Every stream that is not carried (timecode and other
data tracks, other subtitle codecs, further video streams, audio under --no-audio, an omitted audio track) and source
chapters are named in a WARNING line and in the JSON summary ('dropped_streams', 'not_carried').
Language tags (v7; v6 wrote every track as 'und'): the video track and each carried audio and subtitle track keep their
source stream's language tag (the mdhd language; 'languages' in the JSON summary). A tag the MP4 muxer cannot write (it
packs three letters, ISO 639-2) is named in a WARNING line and in 'dropped_streams' (so --refuse-dropped-streams refuses),
and that track is written as 'und'; the written file is read back and any tag that did not arrive is named too.
Options: --no-audio, --audio-preroll=K, --no-space, --match-implicit-priming, --refuse-dropped-streams (exit 3, nothing
written, when any source stream or the chapters would not be carried; --no-audio's streams excepted).
Reads (v9.4): the video timestamps, and the timing of every audio and mov_text packet, come from the source's sample
tables and libavformat's index, checked against the packets demuxed after a seek; packet bytes are read from a seek
before the cut. Where that is not shown to give the whole-file demux's packets, the whole file is read as in v7
('read_path' in the JSON summary; --whole-read forces it).
Exit: 0 written; 3 refused (truncated original: its index has fewer video packets than the pictures the cut holds; an
audio stream the muxer cannot take; --refuse-dropped-streams). Warnings go to stderr as lines starting with 'WARNING:'
and into the JSON summary.
Hand-built: the ISO BMFF edit-list patch (patch_moov), used for the last-packet guard (cut the audio edit back) and for
--match-implicit-priming (remove the AAC track's edts, prepend empty edits); libavformat's mov muxer writes edit lists
for every track or for none (use_editlist is a muxer-wide option)."""
import json, re, struct, sys
from collections import Counter
from fractions import Fraction
from math import gcd
import av

args = [a for a in sys.argv[1:] if not a.startswith('--')]
if len(args) != 3:
    sys.exit('usage: mux.py CUT.h264 ORIG.mp4 OUT.mp4 [--no-audio] [--audio-preroll=K] [--no-space] [--match-implicit-priming] '
             '[--refuse-dropped-streams] [--whole-read]')
inp, orig, outp = args
# T6 attempt 2: a run that fails leaves no output. Everything is written to a temporary name beside OUT (removed at exit
# unless the run succeeded) and renamed to OUT at the end; an error the code does not foresee is one line, no traceback.
import os as _os, atexit as _atexit  # noqa: E402
FINAL_OUT = outp
outp = _os.path.join(_os.path.dirname(FINAL_OUT), '.' + _os.path.basename(FINAL_OUT) + f'.{_os.getpid()}.part.mp4')
_atexit.register(lambda: _os.path.exists(outp) and _os.remove(outp))


def _no_traceback(t, e, _tb):
    sys.stderr.write(f'ERROR: mux.py failed ({t.__name__}: {e}); nothing written to {FINAL_OUT}\n')


sys.excepthook = _no_traceback


def _commit(rc=0):
    """rename the finished output to OUT (only after a run that succeeded)"""
    if not rc and _os.path.exists(outp):
        _os.replace(outp, FINAL_OUT)
    return rc
sys.path.insert(0, __import__('os').path.dirname(__import__('os').path.abspath(__file__)))
import remuxin  # noqa: E402  T6: an ORIG in Matroska/WebM, MPEG-TS or another MOV-family file is remuxed to MP4 first
orig, REMUX = remuxin.prepare(orig, 'mux.py')
NO_AUDIO = '--no-audio' in sys.argv
PREROLL_MIN = next((int(a.split('=')[1]) for a in sys.argv if a.startswith('--audio-preroll=')), 0)  # extra pre-roll packets
PREROLL_PACKETS = {'aac': 1, 'mp3': 1, 'mp2': 1, 'ac3': 1, 'eac3': 1, 'alac': 0, 'flac': 0}  # packets decoded before t_N, minimum (ALAC, FLAC: frames decode independently)
PREROLL_SECONDS = {'opus': Fraction(80, 1000)}  # RFC 7845 recommends 80 ms of pre-roll for Opus after a seek
FIXED_FRAME = ('aac', 'ac3', 'eac3', 'mp2', 'mp3')  # every packet decodes to the same number of samples
MINCR_LEVELS = {9: (1485, 2), 10: (1485, 2), '1b': (1485, 2), 11: (3000, 2), 12: (6000, 2), 13: (11880, 2), 20: (11880, 2),
                21: (19800, 2), 22: (20250, 2), 30: (40500, 2), 31: (108000, 4), 32: (216000, 4), 40: (245760, 4),
                41: (245760, 2), 42: (522240, 2), 50: (589824, 2), 51: (983040, 2), 52: (2073600, 2), 60: (4177920, 2),
                61: (8355840, 2), 62: (16711680, 2)}  # Table A-1: level -> (MaxMBPS, MinCR)
warnings = []


def warn(msg):
    warnings.append(msg)
    sys.stderr.write('WARNING: ' + msg + '\n')


# ---------- v9.4 bounded reads (docs/design/bounded-parse.md "Pipeline") ----------
# Every packet timing this tool used to take from a demux of the whole file is taken from the track's sample tables
# (read from the moov with pcmcut's box reader) and libavformat's index (PyAV index_entries: dts, byte position, size of
# every packet the mov demuxer will return), and the packets near the cut are demuxed after a seek and compared with
# them. Anything the argument does not cover falls back to the whole-file read ('read_path' in the JSON summary).
sys.path.insert(0, __import__('os').path.dirname(__import__('os').path.abspath(__file__)))
from pcmcut import _boxes, _arr, WindowFallback as ReadFallback  # noqa: E402
from itertools import accumulate, chain, repeat  # noqa: E402
read_path = {}


class Packets:
    """v9.5: the packet list of one stream as a view over its arrays (decode time, composition offset, duration), the
    presentation offset C, the last packet's duration and the bytes read so far. Indexing gives a PkRef that reads and
    writes through to this store, so a second read of the stream fills in the same packets (a list of Pk objects cost
    about 130 bytes a packet in v9.4: 22 MB for a 60-minute AAC track)."""
    __slots__ = ('dts', 'rel', 'C', 'dur', 'last_dur', 'raw', 'n')

    def __init__(self, dts, rel, C, dur, n):
        self.dts, self.rel, self.C, self.dur, self.n, self.last_dur, self.raw = dts, rel, C, dur, n, None, {}

    def __len__(self):
        return self.n

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [PkRef(self, k) for k in range(*i.indices(self.n))]
        if i < 0:
            i += self.n
        if not 0 <= i < self.n:
            raise IndexError(i)
        return PkRef(self, i)

    def __iter__(self):
        return (PkRef(self, k) for k in range(self.n))


class PkRef:
    """packet i of a Packets store, with Pk's interface"""
    __slots__ = ('_s', '_i')

    def __init__(self, s, i):
        self._s, self._i = s, i

    @property
    def pts(self):
        s, i = self._s, self._i
        return s.dts[i] + s.rel[i] + s.C

    @property
    def dts(self):
        return self._s.dts[self._i]

    @property
    def duration(self):
        s, i = self._s, self._i
        return s.last_dur if i == s.n - 1 else s.dur[i]

    @duration.setter
    def duration(self, v):
        if self._i != self._s.n - 1:
            raise AttributeError('only the last packet\'s duration is set by a read')
        self._s.last_dur = v

    @property
    def raw(self):
        return self._s.raw.get(self._i)

    @raw.setter
    def raw(self, v):
        self._s.raw[self._i] = v

    def __bytes__(self):
        r = self._s.raw.get(self._i)
        return r if r is not None else b''


_tables = {}


def track_tables(path):
    """{track_ID: dict(n, dts, cts, dur, sizes, offsets, elst, mts)} of every trak, from its stbl (no sample data read);
    mts is the movie timescale (mvhd), the unit of the elst segment durations"""
    if path in _tables:
        return _tables[path]
    import os
    f = open(path, 'rb')
    fsize = os.fstat(f.fileno()).st_size
    out = {}

    def kids(rng):
        return {} if not rng else {t: (a, b) for t, a, b in _boxes(f, *rng)}

    def data(rng):
        f.seek(rng[0]); return f.read(rng[1] - rng[0])
    try:
        top = kids((0, fsize))
        if 'moov' not in top or 'moof' in top:
            raise ReadFallback('no moov box, or a fragmented MP4')
        mv = data(kids(top['moov'])['mvhd'])
        mts = struct.unpack('>I', mv[20:24] if mv[0] == 1 else mv[12:16])[0]
        for t, a, b in _boxes(f, *top['moov']):
            if t != 'trak':
                continue
            tk = kids((a, b))
            th = data(tk['tkhd'])
            tid = struct.unpack('>I', th[20:24] if th[0] == 1 else th[12:16])[0]
            stbl = kids(kids(kids(tk.get('mdia')).get('minf')).get('stbl'))
            tb_ = {k: data(v) for k, v in stbl.items() if k in ('stts', 'ctts', 'stsz', 'stsc', 'stco', 'co64')}
            el = kids(tk.get('edts')).get('elst')
            try:
                # v9.5: every per-sample column is built straight into an array (8 bytes a value), never a list
                from array import array
                fixed, n = struct.unpack('>II', tb_['stsz'][4:12])
                sizes = array('q', repeat(fixed, n)) if fixed else array('q', _arr(tb_['stsz'], 'I', n, 12))
                ne = struct.unpack('>I', tb_['stts'][4:8])[0]
                st = _arr(tb_['stts'], 'I', 2 * ne, 8)
                dur = array('q', chain.from_iterable(repeat(d, c) for c, d in zip(st[0::2], st[1::2])))
                dts = array('q', accumulate(dur, initial=0))
                if len(dts): dts.pop()
                if 'ctts' in tb_:
                    ne = struct.unpack('>I', tb_['ctts'][4:8])[0]
                    ct = _arr(tb_['ctts'], 'i', 2 * ne, 8)
                    off = array('q', chain.from_iterable(repeat(d, c) for c, d in zip(ct[0::2], ct[1::2])))
                else:
                    off = array('q', repeat(0, n))
                co = (_arr(tb_['stco'], 'I', struct.unpack('>I', tb_['stco'][4:8])[0], 8) if 'stco' in tb_ else
                      _arr(tb_['co64'], 'Q', struct.unpack('>I', tb_['co64'][4:8])[0], 8))
                ne = struct.unpack('>I', tb_['stsc'][4:8])[0]
                sc = _arr(tb_['stsc'], 'I', 3 * ne, 8)
                offsets, k = array('q'), 0
                for e_ in range(ne):
                    lc = sc[3 * (e_ + 1)] if e_ + 1 < ne else len(co) + 1
                    per = sc[3 * e_ + 1]
                    for ch in range(sc[3 * e_], lc):
                        if k >= n: break
                        m_ = min(per, n - k)  # a chunk's samples follow each other from the chunk's offset
                        if m_ <= 0: continue
                        offsets.extend(accumulate(sizes[k:k + m_ - 1], initial=co[ch - 1]))
                        k += m_
                if len(dts) != n or len(off) != n or len(offsets) != n:
                    raise ReadFallback('the sample tables count different samples')
                elst = None
                if el:
                    e = data(el)
                    fmt, w = ('>QqhH', 20) if e[0] == 1 else ('>IihH', 12)
                    elst = [struct.unpack(fmt, e[8 + w * k:8 + w * (k + 1)]) for k in range(struct.unpack('>I', e[4:8])[0])]
                for i in range(n):  # cts = dts + composition offset, in place
                    off[i] += dts[i]
                out[tid] = dict(n=n, dts=dts, cts=off, dur=dur, sizes=sizes, offsets=offsets, elst=elst, mts=mts, fsize=fsize)
                del dts, off, dur, sizes, offsets
            except (KeyError, struct.error, ReadFallback) as ex:
                out[tid] = ReadFallback(f'sample tables of track {tid}: {ex}')
    except (KeyError, struct.error, ReadFallback) as ex:
        out = ReadFallback(f'moov: {ex}')
    f.close()
    _tables[path] = out
    return out


def bounded_packets(c, s, want, raw_from=None, raw_to=None):
    """the packets (a Packets view) the mov demuxer returns for stream s, in decode order (= sample order), with the timing a
    whole-file demux gives, and bytes for samples raw_from.. to the end. Timing comes from the sample tables and the
    index; every packet in want (sample indices) and in [raw_from, end) is demuxed after a seek and compared, as are the
    first packets. Raises ReadFallback when the tables and the index are not one entry per sample or a demuxed packet
    differs from what the tables give."""
    if '--whole-read' in sys.argv:
        raise ReadFallback('--whole-read')
    tabs = track_tables(orig)
    if isinstance(tabs, Exception):
        raise tabs
    tab = tabs.get(s.id)
    if tab is None:
        raise ReadFallback(f'no trak with track_ID {s.id}')
    if isinstance(tab, Exception):
        raise tab
    key = s.index  # one source file per run: a stream index names one stream
    if key in _prep:
        n, tab, dts, rel, pos, keys = _prep[key]
    else:
        n, tab, dts, rel, pos, keys = _prep.setdefault(key, prepare(s, tab))
        tabs[s.id] = dict(elst=tabs[s.id]['elst'], mts=tabs[s.id]['mts'])  # the full lists are no longer needed (memory)
    C, read = read_window(c, s, want, raw_from, n, tab, dts, rel, pos, keys, raw_to)
    if key not in _pk:  # the packet list is built once per stream; later reads only add bytes
        # the last packet's duration comes from the edit: only a demux gives it (Packets.last_dur starts as None)
        _pk[key] = (C, Packets(dts, rel, C, tab['dur'], n))
    C0, pk = _pk[key]
    if C != C0:
        raise ReadFallback('two reads of the stream give different presentation offsets')
    for k, (d_, raw) in read.items():
        if k == n - 1:
            if pk[k].duration is not None and pk[k].duration != d_:
                raise ReadFallback('two reads give the last packet different durations')
            pk[k].duration = d_
        if raw is not None:
            pk[k].raw = raw
    return pk


_prep, _pk = {}, {}


def prepare(s, tab):
    """the checks on the tables and the index that do not depend on the cut (once per stream)"""
    n = tab['n']
    # one edit (or none) at normal rate: mov_fix_index then changes only the entries before the edit's media time and
    # after its end, and any such change shows in the entry count, the positions or the first and last packets
    if tab['elst'] is not None and (len(tab['elst']) != 1 or tab['elst'][0][2:] != (1, 0) or tab['elst'][0][1] < 0):
        raise ReadFallback(f'edit list with {len(tab["elst"])} entries or an empty/rate edit')
    ie = s.index_entries
    # the mov demuxer returns exactly its index entries; mov_fix_index can leave out samples at the end of the edit
    # (ffmpeg's mov_text muxer ends a track with an empty sample there). Such a prefix keeps one entry per sample, in
    # order, so the composition offsets still map; for video, whose display rank counts every packet, only n entries.
    if len(ie) != n and (s.type == 'video' or not 0 < len(ie) < n):
        raise ReadFallback(f'the demuxer index has {len(ie)} entries for {n} samples')
    if len(ie) < n:
        n = len(ie)
        tab = {k: (v[:n] if k in ('dts', 'cts', 'dur', 'sizes', 'offsets') else v) for k, v in tab.items()}
    from array import array
    # v9.5: the index is read one entry at a time into arrays (no list of tuples, no dict of positions)
    dts, keys = array('q'), array('q')
    for i, e in enumerate(ie):
        if i >= n:
            break
        if e.pos != tab['offsets'][i] or e.size != tab['sizes'][i]:
            raise ReadFallback('the demuxer index does not list the samples in table order')
        dts.append(e.timestamp)
        if e.is_keyframe:
            keys.append(i)
    if len(dts) != n:
        raise ReadFallback('the demuxer index does not list the samples in table order')
    if min(tab['sizes'], default=1) == 0 or max((o + z for o, z in zip(tab['offsets'], tab['sizes'])), default=0) > tab['fsize']:
        raise ReadFallback('an empty sample, or a sample past the end of the file')
    offs = tab['offsets']
    if all(offs[i] < offs[i + 1] for i in range(n - 1)):
        pos = Positions(offs)  # increasing byte positions: distinct, and found by bisection
    elif len(set(offs)) != n:
        raise ReadFallback('two samples at one byte position')
    else:
        pos = {o: i for i, o in enumerate(offs)}
    if any(dts[i + 1] - dts[i] != tab['dur'][i] for i in range(n - 1)):
        raise ReadFallback('index decode times and stts durations disagree')
    rel = array('q', (c_ - d_ for c_, d_ in zip(tab['cts'], tab['dts'])))  # composition offset of each sample
    # keep only what the reads use, as arrays (a 60-minute AAC track has 168,750 packets)
    tab = dict(sizes=tab['sizes'], dur=tab['dur'])
    return n, tab, dts, rel, pos, keys


class Positions:
    """sample index of a byte position, for increasing positions (an array, searched by bisection; dict.get's interface)"""
    __slots__ = ('a',)

    def __init__(self, a):
        self.a = a

    def get(self, o):
        import bisect
        i = bisect.bisect_left(self.a, o)
        return i if i < len(self.a) and self.a[i] == o else None


def read_window(c, s, want, raw_from, n, tab, dts, rel, pos, keys, raw_to=None):
    """demux the packets bounded_packets needs after a seek and compare them with the tables"""
    read, C = {}, None
    raw_from = n if raw_from is None else raw_from
    raw_to = n if raw_to is None else raw_to  # T3: an end point stops the bytes read at the last packet it keeps
    spans = sorted(set(range(min(n, 8))) | set(want) | set(range(raw_from, raw_to)))
    clusters, cur = [], None
    for k in spans:
        if cur and k - cur[1] <= 64:
            cur[1] = k
        else:
            cur = [k, k]; clusters.append(cur)
    import bisect
    for a, b in clusters:
        ks = keys[bisect.bisect_right(keys, a) - 1] if keys and keys[0] <= a else 0
        c.seek(dts[ks], backward=True, any_frame=False, stream=s)
        for p in c.demux(s):
            if p.pos is None or p.pos < 0 or p.dts is None:
                continue  # the flush packet at the end of the stream
            k = pos.get(p.pos)
            if k is None:
                raise ReadFallback(f'demuxed packet at byte {p.pos} is not a sample of the tables')
            if p.pts is None:
                raise ReadFallback(f'sample {k} has no presentation time')
            if C is None:
                C = p.pts - dts[k] - rel[k]
            if p.dts != dts[k] or p.pts != dts[k] + rel[k] + C or p.size != tab['sizes'][k] or \
                    (k < n - 1 and p.duration != tab['dur'][k]):
                raise ReadFallback(f'sample {k}: demuxed timing differs from the tables')
            read[k] = (p.duration, bytes(p) if raw_from <= k < raw_to else None)
            if k >= b:
                break
        missing = [k for k in range(a, b + 1) if k in want or raw_from <= k < raw_to or k < 8]
        missing = [k for k in missing if k not in read]
        if missing:
            raise ReadFallback(f'sample {missing[0]} was not demuxed after the seek')
    return C, read


def whole(why):
    return 'whole file: ' + str(why)


def name_lost(dropped, not_carried):
    """T6: what the remux to MP4 did not keep is named as a dropped stream would be (11.8.2: the join path too)"""
    for x in (REMUX or {}).get('lost', []):
        if x['type'] == 'language':
            warn(f'stream {x["stream"]} ({x["stream_desc"]}): its language tag "{x["lang"]}" is not carried: {x["reason"]}')
        elif x['stream'] is None:
            warn(f'{x["description"]} in the source are not carried ({x["reason"]})')
        else:
            warn(f'stream {x["stream"]} ({x["description"]}) is not carried: {x["reason"]}')
        dropped.append({k: v for k, v in x.items() if k not in ('stream_desc', 'lang')})
        not_carried.append(f'{x["stream"]}:{x["type"]}:' + (x.get('lang') or x['description']))


def refuse_dropped(dropped):
    """--refuse-dropped-streams: exit 3 before anything is written when a source stream would not be carried"""
    if dropped and '--refuse-dropped-streams' in sys.argv:
        sys.stderr.write('REFUSED: --refuse-dropped-streams: the cut would not carry ' +
                         '; '.join(f'stream {d["stream"]} ({d["description"]}): {d["reason"]}' if d['stream'] is not None
                                   else f'{d["description"]}' for d in dropped) + '\n')
        sys.exit(3)


# v9.5: the cut's access units are read from the file one at a time as they are muxed (au_bytes), never all at once
vf = open(inp, 'rb')
vsize = __import__('os').fstat(vf.fileno()).st_size
meta = json.load(open(inp + '.aus.json'))
if meta.get('join'):  # T3: pcmcut --ranges with two or more ranges: each range muxed as its lone cut, then joined
    import muxjoin
    # 11.8.2: each range is muxed from the remuxed MP4, which no longer has what the remux left out, so the join names
    # those streams here (WARNING lines, the join JSON's 'dropped_streams') and refuses under --refuse-dropped-streams
    # (before: left out without a word)
    lost, lost_nc = [], []
    name_lost(lost, lost_nc)
    refuse_dropped(lost)
    join = lambda: muxjoin.main(inp, orig, outp, meta, track_tables)  # noqa: E731
    named = (lambda: remuxin.with_field(join, 'dropped_streams', lost)) if lost else join  # noqa: E731
    sys.exit(_commit(join() if REMUX is None else remuxin.with_field(named, 'remux', REMUX)))
N, aus = meta['N'], meta['aus']
RANGE = (meta.get('ranges') or [None])[0]  # T3: the end point of the cut (pcmcut writes it only when B is below the last frame)
END_B = RANGE['B'] if RANGE else None

with av.open(orig) as src:
    vs = src.streams.video[0]
    tb = vs.time_base
    try:
        # display index = rank of the composition time (the order the whole-file sort gives); the tables give it for
        # every sample, so only the pictures the cut uses (and the first packets) are demuxed
        tabs = track_tables(orig)
        tv = None if isinstance(tabs, Exception) else tabs.get(vs.id)
        if tv is None or isinstance(tv, Exception):
            raise tabs if isinstance(tabs, Exception) else (tv or ReadFallback('no video trak'))
        from array import array
        cts_ = tv['cts']
        # T6 attempt 2: does the container reorder at all (composition times not in decode order)? and the mean decode
        # interval, the frame duration a rebuild of the timestamps uses (below)
        cont_reorders = any(cts_[i] >= cts_[i + 1] for i in range(tv['n'] - 1))
        n_src, dts_span = tv['n'], (tv['dts'][-1] - tv['dts'][0] if tv['n'] else 0)
        order = array('q', sorted(range(tv['n']), key=cts_.__getitem__))
        if any(cts_[order[i]] == cts_[order[i + 1]] for i in range(len(order) - 1)):
            raise ReadFallback('two video samples with one composition time')
        disp = sorted({d for _, d in aus if d is not None} | {0, N} | ({END_B} if RANGE else set()))
        if disp[-1] >= tv['n']:
            raise ReadFallback('the cut needs a display index past the index')
        vpk = bounded_packets(src, vs, {order[d] for d in disp})
        if any(not vpk[order[d]].duration for d in disp):
            raise ReadFallback('a picture the cut uses has no duration in the source')
        # v9.5: three arrays in display order instead of a list of tuples (a duration the source does not give is 0,
        # which src_dur below treats as v9.4 treated None)
        src_pts = array('q', (vpk[i].pts for i in order))
        src_dts = array('q', (vpk[i].dts for i in order))
        sp_dur = array('q', (vpk[i].duration or 0 for i in order))
        del tv, vpk, order, cts_
        _pk.pop(vs.index, None); _prep.pop(vs.index, None)  # the video stream is not read again
        read_path['video'] = 'bounded'
    except ReadFallback as ex:
        read_path['video'] = whole(ex)
        with av.open(orig) as c2:  # a fresh opening: the bounded attempt may have moved src's read position
            sp = [(p.pts, p.duration, p.dts) for p in c2.demux(c2.streams.video[0]) if p.pts is not None]
        cont_reorders = any(sp[i][0] >= sp[i + 1][0] for i in range(len(sp) - 1))  # T6 attempt 2, as above
        _d = [x[2] if x[2] is not None else x[0] for x in sp]
        n_src, dts_span = len(sp), (_d[-1] - _d[0] if sp else 0)
        del _d
        sp.sort()
        src_pts = [p for p, _, _ in sp]
        src_dts = [d for _, _, d in sp]  # the source's decode time of the picture shown k-th
        sp_dur = [d for _, d, _ in sp]
        del sp
need = max([d for _, d in aus if d is not None] + [N])
# T6 attempt 2: the input's timestamps can contradict the stream's reordering. ffmpeg's -c copy into Matroska (and an MP4
# remuxed from that) keeps the H.264 stream, which reorders, but gives its packets times in decode order (pts == dts, no
# composition offsets). pcmcut's display indices (aus) are POC order; this tool maps display index k to the source's k-th
# composition time, so on such an input the cut got times that do not follow its pictures (and equal decode times: the
# muxer's EINVAL). When the container does not reorder at all but the cut's pictures, in decode order, are not in display
# order (or when the times as they are would give the muxer decode times out of order, below), the cut's timestamps are
# built from the bitstream: display order from POC (pcmcut's index), each picture one frame duration after the last,
# the frame duration being the source's mean decode interval. Inputs whose timestamps agree with the pictures keep the
# times they had (byte-identical outputs).
if need >= len(src_pts):  # e.g. a truncated original: its index ends before the pictures the cut holds
    sys.stderr.write(f'REFUSED: the original has {len(src_pts)} demuxable video packets with a timestamp; the cut needs '
                     f'presentation times up to display index {need}\n')
    sys.exit(3)
TS_REBUILT = None


def _rebuild(why):
    """the source's presentation times, durations and decode times replaced by ones built from the bitstream's order"""
    global src_pts, sp_dur, src_dts, TS_REBUILT
    if n_src < 2 or dts_span <= 0:
        sys.stderr.write('REFUSED: the input\'s timestamps contradict the H.264 stream\'s reordering (' + why + ') and the '
                         'source gives no frame duration to rebuild them from; remux the source with its composition times '
                         '(e.g. from the original MP4)\n')
        sys.exit(3)
    _fd = Fraction(dts_span, n_src - 1)
    _base = src_pts[0]
    src_pts = [_base + round(k * _fd) for k in range(n_src)]
    sp_dur = [src_pts[k + 1] - src_pts[k] for k in range(n_src - 1)] + [round(_fd)]
    src_dts = [None] * n_src  # the source's decode intervals are not the rebuilt pictures' (MinCR widening below skips them)
    TS_REBUILT = dict(rebuilt=True, reason=why, display_order='POC', frame_duration_ticks=str(_fd),
                      time_base=f'{tb.numerator}/{tb.denominator}',
                      frame_duration_seconds=float(_fd * Fraction(tb.numerator, tb.denominator)))
    sys.stderr.write(f'NOTE: the input\'s timestamps contradict the H.264 stream\'s reordering ({why}); the cut\'s '
                     f'timestamps are built from the bitstream: display order from POC, frame duration {float(_fd):g} ticks '
                     f'of {tb.numerator}/{tb.denominator} s (the source\'s mean decode interval)\n')


_disp = [d for _, d in aus if d is not None]
if not cont_reorders and any(_disp[i] > _disp[i + 1] for i in range(len(_disp) - 1)):
    _rebuild('the container has no composition offsets (pts in decode order) but the H.264 pictures reorder (POC order '
             'differs from decode order)')
del _disp


def _plain_times():
    """(src_dur, t0, pts, dur, dts) of the cut from src_pts / sp_dur, before the removal-interval spacing"""
    src_dur = [d if d else (src_pts[k + 1] - src_pts[k] if k + 1 < len(src_pts) else src_pts[k] - src_pts[k - 1])
               for k, d in enumerate(sp_dur)]
    t0 = src_pts[N]
    pts, dur = [], []
    for _, d in aus:
        if d is None:
            pts.append(None); dur.append(src_dur[0])
        else:
            pts.append(src_pts[d] - t0); dur.append(src_dur[d])
    lo = min(p for p in pts if p is not None)
    pts = [lo - src_dur[0] if p is None else p for p in pts]
    S = sorted(pts)
    shift = max(s - p for s, p in zip(S, pts))
    return src_dur, t0, pts, dur, [s - shift for s in S]


src_dur, t0, pts, dur, dts = _plain_times()


def nal_units(chunk):
    starts = [m.end() for m in re.finditer(b'\x00\x00\x00\x01', chunk)]
    return [chunk[s:(starts[k + 1] - 4 if k + 1 < len(starts) else len(chunk))] for k, s in enumerate(starts)]


def avcc(chunk):
    # parameter sets stay in-band as well as in avcC: ffmpeg's VideoToolbox glue hands VT only the active PPS and
    # switches on in-band PPS units, so a stream that alternates PPS ids needs them in the samples
    return b''.join(len(n).to_bytes(4, 'big') + n for n in nal_units(chunk))


def au_bytes(j):
    """bytes of access unit j of the cut (from its offset to the next one's, or to the end of the file)"""
    off = aus[j][0]
    vf.seek(off)
    return vf.read((aus[j + 1][0] if j + 1 < len(aus) else vsize) - off)


def cut_head():
    """(first_slice, head): the byte offset of the first slice NAL unit of the cut, found in a prefix of the file that
    holds it and the byte after its start code (the same match a search of the whole file finds first)"""
    size = 1 << 20
    while True:
        vf.seek(0)
        head = vf.read(size)
        hit = next((m for m in re.finditer(b'\x00\x00\x00\x01', head) if m.end() < len(head) and head[m.end()] & 0x1f in (1, 5)), None)
        if hit is not None or len(head) >= vsize:
            if hit is None:  # as v9.4 (a whole-file search with no slice): StopIteration
                raise StopIteration('no slice NAL unit in the cut')
            return hit.start(), head
        size *= 4


first_slice, _head = cut_head()
cut_ps = [n for n in _head[:first_slice].split(b'\x00\x00\x00\x01') if n and n[0] & 0x1f in (7, 8)]
del _head
if meta.get('tail_au0') is not None:  # T4 smart cut: the avcC lists the head's sets and the copy piece's (design section 3)
    with open(inp, 'rb') as _f:
        _f.seek(aus[meta['tail_au0']][0])
        _t = _f.read(1 << 16)
    _ts = re.search(b'\x00\x00\x00\x01[\x01\x05\x21\x25\x41\x45\x61\x65]', _t)
    cut_ps += [n for n in _t[:_ts.start() if _ts else len(_t)].split(b'\x00\x00\x00\x01')
               if n and n[0] & 0x1f in (7, 8) and n not in cut_ps]
    del _t

level = meta.get('level')
sps0 = next((n for n in cut_ps if n[0] & 0x1f == 7), None)
if level == 11 and sps0 is not None and sps0[1] in (66, 77, 88) and sps0[2] & 0x10:
    level = '1b'  # level_idc 11 with constraint_set3_flag (A.3.1, Table A-1)
if '--no-space' not in sys.argv and level in MINCR_LEVELS and meta.get('pic_mbs'):
    # Before each synthesized access unit and the first copied one, leave at least the removal interval it needs, by
    # moving the synthesized ones earlier (presentation times do not change; the hidden ones are only decoded earlier):
    #   A.3.1 a / A.3.2 a: tr(n) - tr(n-1) >= Max(PicSizeInMbs / MaxMBPS, fR), every profile (fR = 1/172; 1/300 from
    #     level 6). v4 left this out, so a 12-byte placeholder could land 0.06 ms after a large PCM picture;
    #   A.3.1 d / A.3.3 j (profiles 66, 77, 88, 100): tr(n) - tr(n-1) >= NumBytes(n) * MinCR / (384 * MaxMBPS).
    # Access unit 0 has no interval before it (A.3.1 c): pcmcut's small IDR (default) keeps it within that limit.
    MaxMBPS, MinCR = MINCR_LEVELS[level]
    tbf = Fraction(tb.numerator, tb.denominator)
    fR = Fraction(1, 300) if level in (60, 61, 62) else Fraction(1, 172)
    gap_a = max(Fraction(meta['pic_mbs'], MaxMBPS), fR)
    mincr = meta.get('profile') in (66, 77, 88, 100)
    m = meta['synthesized_aus']

    def need(n):  # ticks, rounded up, the removal interval before access unit n must have
        g = max(gap_a, Fraction(meta['au_bytes'][n] * MinCR, 384 * MaxMBPS)) if mincr else gap_a
        return -(-g // tbf)
    # Between two copied access units the decode times above come from the sorted presentation times, and where the
    # source's presentation times are irregular that interval can be shorter than the source's own decode interval for
    # the same two pictures (v5: 511 ticks where the source has 512 and the minimum is 512). Such an interval is
    # widened to what the rule needs, but never beyond the source's own interval: a source that itself breaks the rule
    # keeps its interval, and copied pictures are never spread out further than in the source.
    def _space(dts):
        for n in range(len(dts) - 1, m, -1):
            a_, b_ = aus[n - 1][1], aus[n][1]
            if a_ is None or b_ is None or src_dts[a_] is None or src_dts[b_] is None:
                continue
            dts[n - 1] = min(dts[n - 1], dts[n] - min(need(n), src_dts[b_] - src_dts[a_]))
        for n in range(min(m, len(dts) - 1), 0, -1):
            dts[n - 1] = min(dts[n - 1], dts[n] - need(n))
    _space(dts)
else:
    def _space(dts):
        pass


def _bad_au(pts, dts):
    """the first access unit whose decode time is after its presentation time or not after the one before it, or None"""
    return next((j for j in range(len(dts)) if dts[j] > pts[j] or (j and dts[j] <= dts[j - 1])), None)


# T6 attempt 2: a source whose composition times disagree with the POC order in a way the muxer cannot take (the Matroska
# copy of c_MR4_TANDBERG_C: some packets lost their times and ffmpeg guessed them, so the source's decode intervals of the
# copied pictures go backwards): its timestamps are built from the bitstream as above. Only an input whose times would
# otherwise give the muxer decode times out of order is touched (inputs that cut before keep byte-identical outputs).
if TS_REBUILT is None and _bad_au(pts, dts) is not None:
    _rebuild('the composition times disagree with the POC order: taken as they are, they give the cut decode times '
             'out of order')
    src_dur, t0, pts, dur, dts = _plain_times()
    _space(dts)
t_cut = Fraction(t0) * Fraction(tb.numerator, tb.denominator)  # cut time in seconds, source presentation timeline
# T3 end point: the presentation of the video ends at t_B + dur(B), dur(B) the source sample's own duration (design section 7)
t_end = Fraction(src_pts[END_B] + src_dur[END_B]) * Fraction(tb.numerator, tb.denominator) if RANGE else None


def make_avcc(ps):
    """ISO/IEC 14496-15 AVCDecoderConfigurationRecord from the cut's own SPS/PPS (used when pcmcut rewrote the SPS)."""
    spss, ppss = [n for n in ps if n[0] & 0x1f == 7], [n for n in ps if n[0] & 0x1f == 8]
    sps = spss[0]
    b = bytearray([1, sps[1], sps[2], sps[3], 0xFF, 0xE0 | len(spss)])
    for n in spss: b += len(n).to_bytes(2, 'big') + n
    b.append(len(ppss))
    for n in ppss: b += len(n).to_bytes(2, 'big') + n
    if sps[1] in (100, 110, 122, 144):
        b += bytes([0xFC | 1, 0xF8, 0xF8, 0])  # 4:2:0, 8-bit (pcmcut refuses anything else)
    return bytes(b)


# ---------- ISO BMFF boxes (hand-built, ISO/IEC 14496-12 8.3.2 tkhd, 8.2.2 mvhd, 8.6.6 elst) ----------
def boxes(b, start, end):
    i = start
    while i + 8 <= end:
        size, typ, hdr = int.from_bytes(b[i:i + 4], 'big'), b[i + 4:i + 8], 8
        if size == 1:
            size, hdr = int.from_bytes(b[i + 8:i + 16], 'big'), 16
        elif size == 0:
            size = end - i
        yield typ, i, size, hdr
        i += size


def child(b, off, size, hdr, typ):
    return next(((o, s, h) for t, o, s, h in boxes(b, off + hdr, off + size) if t == typ), None)


def source_edit_lists(path):
    """{track_ID: True if the trak has an edts/elst with at least one entry}"""
    b = open(path, 'rb').read()
    out = {}
    moov = next(((o, s, h) for t, o, s, h in boxes(b, 0, len(b)) if t == b'moov'), None)
    if not moov:
        return out
    for t, o, s, h in boxes(b, moov[0] + moov[2], moov[0] + moov[1]):
        if t != b'trak':
            continue
        tk = child(b, o, s, h, b'tkhd')
        v = b[tk[0] + tk[2]]
        tid = int.from_bytes(b[tk[0] + tk[2] + (20 if v else 12):][:4], 'big')
        ed = child(b, o, s, h, b'edts')
        el = ed and child(b, ed[0], ed[1], ed[2], b'elst')
        out[tid] = bool(el and int.from_bytes(b[el[0] + el[2] + 4:][:4], 'big'))
    return out


def patch_moov(path, drop_edts=(), delay_s=0, media_dur_s=None, no_delay=()):
    """Edit-list patch of the written file (times in seconds, converted with the file's own mvhd timescale):
      drop_edts:   track_IDs whose edts box is removed (the track then starts at movie time 0, all media presented);
      delay_s:     every other track except those in no_delay gets an empty edit of this length in front of its edit
                   list (must be a whole number of movie ticks: returns False otherwise, nothing written);
      media_dur_s: {track_ID: seconds} for the track's last (media) edit, rounded up to a movie tick as the mov
                   muxer itself rounds edit durations.
    Each patched track's tkhd duration becomes the sum of its edits; mvhd duration the longest track. Only for a file
    whose moov comes after mdat (libavformat's default without faststart), so no chunk offset moves."""
    # v9.5: only the top-level box headers are read, then the file from the moov on (moov and anything after it): the
    # mdat before it is never read or rewritten. Offsets below are relative to the moov's start (base).
    import os
    with open(path, 'rb') as f:
        fsize, top, i = os.fstat(f.fileno()).st_size, [], 0
        while i + 8 <= fsize:
            f.seek(i)
            h_ = f.read(16)
            size, typ, hdr = int.from_bytes(h_[:4], 'big'), h_[4:8], 8
            if size == 1:
                size, hdr = int.from_bytes(h_[8:16], 'big'), 16
            elif size == 0:
                size = fsize - i
            top.append((typ, i, size, hdr))
            i += size
        mo = next(x for x in top if x[0] == b'moov')
        md = next(x for x in top if x[0] == b'mdat')
        if mo[1] < md[1]:
            raise RuntimeError('moov before mdat: chunk offsets would move')
        base = mo[1]
        f.seek(base)
        b = f.read()
    mo = (mo[0], 0, mo[2], mo[3])
    mvh = child(b, mo[1], mo[2], mo[3], b'mvhd')
    mts = int.from_bytes(b[mvh[0] + mvh[2] + (20 if b[mvh[0] + mvh[2]] else 12):][:4], 'big')
    delay = Fraction(delay_s) * mts
    if delay.denominator != 1:
        return False
    delay = int(delay)
    media_dur = {k: int(-(-Fraction(v) * mts // 1)) for k, v in (media_dur_s or {}).items()}

    def box(typ, payload):
        return struct.pack('>I', 8 + len(payload)) + typ + payload

    def dfield(v, off0, off1):  # (offset in the full box body, width) of a duration field: version 0 / 1
        return (off1, 8) if v else (off0, 4)
    new_children, longest, mvhd = [], 0, None
    for t, o, s, h in boxes(b, mo[1] + mo[3], mo[1] + mo[2]):
        raw = b[o:o + s]
        if t == b'mvhd':
            mvhd = len(new_children)
        if t == b'trak':
            parts, tid, tk = [], None, None
            for t2, o2, s2, h2 in boxes(b, o + h, o + s):
                body = bytearray(b[o2 + h2:o2 + s2])
                if t2 == b'tkhd':
                    tid = int.from_bytes(body[(20 if body[0] else 12):][:4], 'big')
                    tk = len(parts)
                    parts.append(body)
                elif t2 == b'edts':
                    if tid in drop_edts:
                        continue
                    el = child(b, o2, s2, h2, b'elst')
                    e = bytearray(b[el[0] + el[2]:el[0] + el[1]])
                    v, n, w = e[0], int.from_bytes(e[4:8], 'big'), (20 if e[0] else 12)
                    ents = [e[8 + i * w:8 + (i + 1) * w] for i in range(n)]
                    if tid in media_dur:
                        ents[-1][:w - 4 - (8 if v else 4)] = media_dur[tid].to_bytes(8 if v else 4, 'big')
                    if delay and tid not in no_delay:
                        ents.insert(0, bytearray((delay.to_bytes(8, 'big') + (2 ** 64 - 1).to_bytes(8, 'big') if v else
                                                  delay.to_bytes(4, 'big') + (2 ** 32 - 1).to_bytes(4, 'big')) + b'\x00\x01\x00\x00'))
                    total = sum(int.from_bytes(x[:8 if v else 4], 'big') for x in ents)
                    tb_ = parts[tk]
                    fo, fw = dfield(tb_[0], 20, 28)
                    tb_[fo:fo + fw] = total.to_bytes(fw, 'big')
                    parts.append(box(b'edts', box(b'elst', bytes(e[:4] + len(ents).to_bytes(4, 'big') + b''.join(ents)))))
                else:
                    parts.append(b[o2:o2 + s2])
            tb_ = parts[tk]
            fo, fw = dfield(tb_[0], 20, 28)
            longest = max(longest, int.from_bytes(tb_[fo:fo + fw], 'big'))
            parts[tk] = box(b'tkhd', bytes(tb_))
            raw = box(b'trak', b''.join(parts))
        new_children.append(raw)
    mv = bytearray(new_children[mvhd][8:])
    fo, fw = dfield(mv[0], 16, 24)
    mv[fo:fo + fw] = longest.to_bytes(fw, 'big')
    new_children[mvhd] = box(b'mvhd', bytes(mv))
    with open(path, 'r+b') as f:
        f.seek(base)
        f.write(box(b'moov', b''.join(new_children)) + b[mo[2]:])
        f.truncate()
    return True


def frame_ticks(s, atb):
    """ticks one packet of a fixed-frame codec plays for (decoded samples / output rate), from a few decoded packets
    (decoded on a second opening of the file, so the stream used as the output template is never touched)"""
    got = []
    try:
        with av.open(orig) as c2:
            s2 = c2.streams[s.index]
            for n, p in enumerate(q for q in c2.demux(s2) if q.size):
                if n:
                    got += [Fraction(f.samples, f.sample_rate) / atb for f in s2.codec_context.decode(p)]
                if n >= 6:
                    break
    except Exception:
        return None
    e = Counter(got).most_common(1)[0][0] if got else None
    return int(e) if e and e.denominator == 1 else None


def edit_end(tab, atb):
    """11.8.4: where the source track's presentation ends by its edit list, in ticks of atb (ffmpeg's presentation
    times start at movie time 0, so this is the sum of the segment durations, rounded as av_rescale rounds), for an edit
    list of empty edits followed by one edit at normal rate. None without an edit list, or with any other shape (several
    media edits, a rate, a zero duration): the end is then the last packet's end, as before."""
    el = tab.get('elst') if isinstance(tab, dict) else None
    if not el or not tab.get('mts'):
        return None
    *lead, last = el
    if any(m != -1 for _, m, _, _ in lead) or last[1] < 0 or last[2:] != (1, 0) or last[0] == 0:
        return None
    x = Fraction(sum(e[0] for e in el), tab['mts']) / atb
    return int(x + Fraction(1, 2))


def audio_plan(s, pk, has_elst, implicit_free, t_end=None, src_end=None):
    """Packets of one audio stream to copy: [(bytes, pts, dts, duration)] in the stream's time base, relative to t_N
    (or to the start of the first copied packet in implicit mode), plus a summary. src_end: where the source's edit list
    ends the track's presentation (edit_end), or None."""
    atb = Fraction(s.time_base.numerator, s.time_base.denominator)
    name = s.codec_context.name
    info = dict(codec=name, time_base=str(atb))
    from array import array  # v9.5: per-packet columns as arrays (a 60-minute AAC track has 168,750 packets)
    durs = array('q', (p.duration or 0 for p in pk))
    pp = array('q', (p.pts for p in pk))  # played position of each packet
    e = frame_ticks(s, atb) if name in FIXED_FRAME else None
    uniform = e is not None and all(d == e for d in durs[:-1])
    if e is not None and sum(d == e for d in durs[:-1]) >= 0.9 * (len(pk) - 1):
        played = array('q', (pk[0].pts + i * e for i in range(len(pk))))
        if played != pp:
            i = next(i for i in range(len(pk)) if played[i] != pp[i])
            warn(f'audio stream {s.index} ({name}): packet timestamps are not contiguous: packet {i} is stamped '
                 f'{float((pp[i] - played[i]) * atb) * 1000:+.3f} ms from where its samples play (decoders play the '
                 f'packets back to back from the first one); the cut follows the played position, as ffmpeg and '
                 f'AVFoundation play the source. Chromium places such audio by its stamped times (measured on one '
                 f'source), so in Chromium this cut plays its audio about '
                 f'{abs(float((pp[i] - played[i]) * atb)) * 1000:.1f} ms off from where Chromium plays the source\'s')
            info['played_minus_stamped_ticks'] = played[i] - pp[i]
            pp, durs = played, array('q', repeat(e, len(pk) - 1)) + array('q', [min(durs[-1], e) or e])
    elif any(pk[i + 1].pts != pk[i].pts + durs[i] for i in range(len(pk) - 1)):
        warn(f'audio stream {s.index} ({name}): packet timestamps are not contiguous; the cut follows the timestamps, '
             f'a decoder that plays the packets back to back may place this audio differently than in the source')
    t = round(t_cut / atb)  # cut time in audio ticks (exact for 1/sample_rate when t_cut is a whole sample)
    info.update(cut_ticks=t, rounding_error_us=round(float((t * atb - t_cut) * 1000000), 3))
    end = pp[-1] + durs[-1]
    # 11.8.4: a last AAC packet stored at full length whose end padding is trimmed only by the source's edit list ends
    # the audio where the edit ends, not where the packet ends (11.8.3 carried the padding: 384 samples on one source)
    edit_trim = src_end is not None and src_end < end
    if edit_trim:
        end = src_end
    if end <= t:
        warn(f'audio stream {s.index} ({name}) ends {float((t - end) * atb) * 1000:.3f} ms before the cut time: no audio '
             f'to carry, track omitted')
        return None, dict(info, omitted='audio ends before the cut')
    k = max((i for i in range(len(pk)) if pp[i] <= t), default=0)  # packet holding the cut time
    k0 = k - max(PREROLL_PACKETS.get(name, 1), PREROLL_MIN)
    if name in PREROLL_SECONDS:
        k0 = min(k0, max((i for i in range(len(pk)) if pp[i] <= t - PREROLL_SECONDS[name] / atb), default=0))
    k0 = max(k0, 0)
    implicit_src = name == 'aac' and not has_elst and uniform
    implicit = implicit_src and implicit_free and '--match-implicit-priming' in sys.argv and pp[k0] <= t
    if implicit_src and not implicit:
        warn(f'audio stream {s.index} (AAC) has no edit list in the source: AVFoundation drops 2112 priming samples '
             f'from it and ffmpeg drops none, so they play the source 2112 samples ({2112 / s.codec_context.sample_rate * 1000:.1f} ms) '
             f'apart. The cut carries an explicit edit list (ffmpeg\'s reading): in AVFoundation its audio is '
             f'{2112 / s.codec_context.sample_rate * 1000:.1f} ms later against the picture than AVFoundation plays the '
             f'source. --match-implicit-priming writes it so each decoder plays it as it plays the source (the picture '
             f'then starts up to 2 audio packets late, black in AVFoundation)')
        info['implicit_priming_mismatch_samples'] = 2112
    base = pp[k0] if implicit else t
    # T3: with an end point the copy stops at the packet holding the last sample before t_B + dur(B); the entry's duration
    # (patch_moov, trimmed) cuts the rest of that packet. An audio track that ends before that point is carried whole.
    k_last, te = len(pk) - 1, None
    if t_end is not None and t_end / atb < end:
        te = t_end / atb
        k_last = max((i for i in range(len(pk)) if pp[i] < te), default=None)
        if k_last is None:  # 11.8.2: the track starts at or after the end of the cut (before: ValueError from max())
            warn(f'audio stream {s.index} ({name}) starts {float((pp[0] - te) * atb) * 1000:.3f} ms after the end of the '
                 f'cut: no audio to carry, track omitted')
            return None, dict(info, omitted='audio starts after the end of the cut')
    sel = [(bytes(pk[i]), pp[i] - base, pp[i] - base, durs[i]) for i in range(k0, k_last + 1)]
    info.update(packets=len(sel), preroll_packets=k - k0, first_offset_ticks=pp[k0] - t)
    if t_end is not None:
        info.update(read_to=k_last, trimmed_to_end=te is not None)
    if implicit:
        info.update(edit_list=False, dwell_ticks=t - pp[k0],
                    note='source AAC track has no edit list: written without one (each decoder applies its own '
                         'priming convention, as for the source); the other tracks start after an empty edit')
    else:
        # ffmpeg's mov demuxer (mov_fix_index) gives the LAST packet the edit's duration, so a last packet that starts
        # before the edit and ends inside it is dropped. Then a copy of the last packet goes after the end of the
        # audio and the edit is cut back to the real end (patch_moov): the copy is never presented, and the packet
        # holding t_N is no longer the last one.
        end_k = pp[k_last] + durs[k_last]
        last_rel, edit_start, edit_dur = pp[k_last] - pp[k0], t - pp[k0], (end if te is None else te) - t
        if last_rel < edit_start and last_rel + edit_dur <= edit_start:
            sel.append((bytes(pk[k_last]), end_k - t, end_k - t, durs[k_last]))
            info['tail_guard'] = ('copy of the last packet after the end of the audio, outside the edit (ffmpeg mov '
                                  'demuxer would otherwise drop the packet holding the cut time)')
            if te is None: info['edit_ticks'] = end - t
        if te is None and edit_trim:  # the cut's audio edit ends where the source's does
            info['edit_ticks'] = end - t
    return sel, info


def subtitle_plan(s, pk, t_end=None):
    """mov_text cues to copy: [(bytes, pts, dts, duration)] in the stream's time base, relative to t_N. A cue that
    is on screen at t_N starts at 0 with the rest of its duration; cues that end by t_N are left out; empty samples
    (gaps between cues) are left to the muxer, which writes its own. The cue bytes are not changed."""
    stb = Fraction(s.time_base.numerator, s.time_base.denominator)
    t = round(t_cut / stb)
    info = dict(codec=s.codec_context.name, time_base=str(stb), cut_ticks=t,
                rounding_error_us=round(float((t * stb - t_cut) * 1000000), 3))
    sel, clipped = [], False
    for q in pk:
        if t_end is not None and q.pts >= round(t_end / stb):
            break  # T3: this cue and every later one start at or after the end of the range (their bytes are not read)
        raw = bytes(q)
        if len(raw) <= 2 or not q.duration:
            continue
        end = q.pts + q.duration
        if end <= t:
            continue
        if t_end is not None:  # T3: the end of a cue on screen past t_B + dur(B) is clipped to it
            end = min(end, round(t_end / stb))
        start = max(q.pts, t)
        clipped |= start > q.pts
        sel.append((raw, start - t, start - t, end - start))
    info.update(cues=len(sel), first_cue_clipped=clipped)
    return sel, info


def describe(s):
    """'type, codec' for a warning: data streams have no codec in PyAV, so a timecode track is named by its metadata"""
    if s.type == 'data':
        if 'timecode' in s.metadata:
            return 'data, QuickTime timecode track (tmcd)'
        return 'data' + (f', handler "{s.metadata["handler_name"]}"' if s.metadata.get('handler_name') else '')
    name = s.codec_context.name if s.codec_context else '?'
    return f'{s.type}, {name}' + (', attached picture' if s.disposition & 1024 else '')


with av.open(orig) as src:
    vid = src.streams.video[0]
    audio = [s for s in src.streams if s.type == 'audio'] if not NO_AUDIO else []
    pkts, fetch = {}, {}
    for s in audio:  # v9.4: timing from the tables, the bytes from a seek before the cut (bounded_packets)
        try:
            pk = bounded_packets(src, s, {len(s.index_entries) - 1})
            if any(pk[i + 1].pts < pk[i].pts for i in range(len(pk) - 1)):
                raise ReadFallback('audio presentation times are not in sample order')
            pkts[s.index], fetch[s.index] = pk, True
        except ReadFallback as ex:
            read_path[f'audio {s.index}'] = whole(ex)
    if any(s.index not in pkts for s in audio):
        rest = [s for s in audio if s.index not in pkts]
        for s in rest:
            pkts[s.index] = []
        with av.open(orig) as c2:  # one pass over every audio stream the bounded read did not cover
            for p in c2.demux(*[c2.streams[s.index] for s in rest]):
                if p.pts is not None and p.size:
                    pkts[p.stream.index].append(p)
    tabs = track_tables(orig) if audio else {}
    if isinstance(tabs, Exception) or any(isinstance(tabs.get(s.id), Exception) or s.id not in tabs for s in audio):
        elst = source_edit_lists(orig) if audio else {}
    else:
        elst = {s.id: bool(tabs[s.id]['elst']) for s in audio}
    ends = {s.id: edit_end(tabs[s.id], Fraction(s.time_base.numerator, s.time_base.denominator))
            for s in audio if isinstance(tabs, dict) and isinstance(tabs.get(s.id), dict)}
    summary, plans, implicit_tid = {'audio': [], 'subtitles': [], 'not_carried': [], 'dropped_streams': [],
                                    'warnings': warnings}, [], None
    dropped = summary['dropped_streams']

    def drop(s, reason, warned=False):
        """every source stream that is not in the cut is named here: stderr WARNING, JSON summary, and a refusal
        under --refuse-dropped-streams (v5 left subtitle, timecode and data streams out without a word)"""
        if not warned:
            warn(f'stream {s.index} ({describe(s)}) is not carried: {reason}')
        dropped.append(dict(stream=s.index, type=s.type, description=describe(s), reason=reason))
        summary['not_carried'].append(f'{s.index}:{s.type}:{s.codec_context.name if s.codec_context else "?"}')
    for s in audio:
        # a bounded read's presentation times were checked to be in sample order, so the stable sort keeps that order:
        # v9.5 uses the Packets view itself instead of a sorted list of every packet
        pk = pkts[s.index] if fetch.get(s.index) else sorted(pkts[s.index], key=lambda p: p.pts)
        if not pk:
            warn(f'audio stream {s.index} ({s.codec_context.name}) has no packets: track omitted')
            summary['audio'].append(dict(stream=s.index, omitted='no packets'))
            drop(s, 'no packets', warned=True); continue
        sel, info = audio_plan(s, pk, elst.get(s.id, True), implicit_tid is None, t_end, ends.get(s.id))
        if sel is not None and fetch.get(s.index):
            # the plan copies the packets from k0 to the end (and maybe the last one again): read their bytes now
            k_last = info.get('read_to', len(pk) - 1)  # T3: the last packet an end point keeps
            k0 = k_last + 1 - info['packets']
            try:
                got = bounded_packets(src, s, set(), raw_from=k0, raw_to=k_last + 1)  # the same list as pk, now with these bytes
                if got is not pk:
                    raise ReadFallback('the second bounded read is not the first one\'s packet list')
                sel = [(bytes(got[k0 + j]) if j <= k_last - k0 else bytes(got[k_last]),) + x[1:] for j, x in enumerate(sel)]
                read_path[f'audio {s.index}'] = f'bounded (bytes of packets {k0} to {k_last})'
            except ReadFallback as ex:  # same packets, read the old way (bytes only; the timing was checked)
                read_path[f'audio {s.index}'] = whole(ex)
                with av.open(orig) as c2:
                    allp = sorted((p for p in c2.demux(c2.streams[s.index]) if p.pts is not None and p.size),
                                  key=lambda p: p.pts)
                sel = [(bytes(allp[k0 + j]) if j <= k_last - k0 else bytes(allp[k_last]),) + x[1:] for j, x in enumerate(sel)]
        elif fetch.get(s.index):
            read_path[f'audio {s.index}'] = 'bounded (no bytes needed)'
        summary['audio'].append(dict(stream=s.index, **info))
        if sel is not None:
            plans.append((s, sel, info))
            if 'dwell_ticks' in info:
                implicit_tid = s.id
        else:
            drop(s, info['omitted'], warned=True)
    # every other stream: carried when that is straightforward and checked (mov_text subtitles), otherwise named
    sub_plans = []
    for s in src.streams:
        if s.index == vid.index or s.type == 'audio' and not NO_AUDIO:
            continue
        if s.type == 'audio':
            warn(f'stream {s.index} ({describe(s)}) is not carried: --no-audio')
            summary['not_carried'].append(f'{s.index}:audio:{s.codec_context.name}'); continue
        if s.type == 'subtitle' and s.codec_context and s.codec_context.name == 'mov_text':
            with av.open(orig) as c2:
                s2 = c2.streams[s.index]
                try:  # v9.4: the cues from the first one still on screen at the cut time to the end
                    pk = bounded_packets(c2, s2, {len(s2.index_entries) - 1})
                    if any(pk[i + 1].pts < pk[i].pts for i in range(len(pk) - 1)):
                        raise ReadFallback('subtitle presentation times are not in sample order')
                    t_ = round(t_cut / Fraction(s.time_base.numerator, s.time_base.denominator))
                    k0 = next((i for i, q in enumerate(pk) if q.duration and q.pts + q.duration > t_), len(pk))
                    k1 = len(pk)  # T3: with an end point, the first cue that starts at or after the end of the range
                    if t_end is not None:
                        te_ = round(t_end / Fraction(s.time_base.numerator, s.time_base.denominator))
                        k1 = next((i for i, q in enumerate(pk) if q.pts >= te_), len(pk))
                    bounded_packets(c2, s2, {len(pk) - 1}, raw_from=k0, raw_to=max(k0, k1))  # fills in the bytes of pk[k0:k1]
                    # a cue before k0 ends by the cut time: its bytes stay unread (b''), and subtitle_plan skips it
                    read_path[f'subtitle {s.index}'] = f'bounded (cues {k0} to {max(k0, k1) - 1})'
                except ReadFallback as ex:
                    read_path[f'subtitle {s.index}'] = whole(ex)
                    with av.open(orig) as c3:
                        pk = sorted((q for q in c3.demux(c3.streams[s.index]) if q.pts is not None), key=lambda q: q.pts)
            sel, info = subtitle_plan(s, pk, t_end)
            summary['subtitles'].append(dict(stream=s.index, **info))
            if sel:
                sub_plans.append((s, sel))
            else:
                drop(s, 'no subtitle is on screen at or after the cut time')
        elif s.type == 'subtitle':
            drop(s, 'only mov_text subtitles are carried')
        elif s.type == 'data' and 'timecode' in s.metadata:
            drop(s, f'the cut has no timecode track (the source\'s starts at {s.metadata["timecode"]}; this tool does '
                    f'not compute the timecode of the cut frame)')
        elif s.type == 'data':
            drop(s, 'data tracks are not carried (their samples can carry their own timing, which this tool does not '
                    'rewrite)')
        elif s.type == 'video':
            drop(s, 'only the first video stream is cut')
        else:
            drop(s, 'stream type not handled')
    # v7: each carried track keeps its language tag (the mov muxer writes it into the track's mdhd). In an MP4 file it is
    # packed as three characters of 5 bits each (ISO 639-2/T codes); a tag that does not fit is named like a dropped
    # stream (and refused under --refuse-dropped-streams), and the track is written as 'und' as before. 'und' and no tag:
    # nothing set, so the file is as in v6.
    langs, lang_desc = {}, {}
    for s in [vid] + [s for s, _, _ in plans] + [s for s, _ in sub_plans]:
        lang_desc[s.index] = describe(s)
        lang = s.metadata.get('language')
        if not lang or lang == 'und':
            continue
        if len(lang) == 3 and all(0x60 <= ord(c) <= 0x7f for c in lang):  # ff_mov_iso639_to_lang, MP4 mode
            langs[s.index] = lang
        else:
            reason = 'the MP4 muxer writes a language as three letters (ISO 639-2), so the track is written as "und"'
            warn(f'stream {s.index} ({describe(s)}): its language tag "{lang}" is not carried: {reason}')
            dropped.append(dict(stream=s.index, type='language', description=f'language tag "{lang}" of stream {s.index}',
                                reason=reason))
            summary['not_carried'].append(f'{s.index}:language:{lang}')
    if langs:
        summary['languages'] = {str(k): x for k, x in langs.items()}
    chapters = src.chapters()
    if chapters:
        warn(f'{len(chapters)} chapters in the source are not carried')
        dropped.append(dict(stream=None, type='chapters', description=f'{len(chapters)} chapters',
                            reason='chapters are not carried'))
    name_lost(dropped, summary['not_carried'])  # T6: what the remux to MP4 did not keep
    refuse_dropped(dropped)

    dwell = next(((s, i['dwell_ticks']) for s, _, i in plans if 'dwell_ticks' in i), None)
    opts = {'movie_timescale': str(dwell[0].codec_context.sample_rate)} if dwell else {}
    if dwell and Fraction(dwell[0].time_base.numerator, dwell[0].time_base.denominator) != Fraction(1, dwell[0].codec_context.sample_rate):
        opts = {'movie_timescale': str(dwell[0].time_base.denominator)}
    vtb = Fraction(tb.numerator, tb.denominator)
    if RANGE and dwell:
        sys.stderr.write('REFUSED: --match-implicit-priming with an end point below the last frame is not implemented\n')
        sys.exit(3)
    if RANGE:  # T3: movie timescale = the video track's, so an edit entry of the video is a whole number of movie ticks
        opts = {'movie_timescale': str(vtb.denominator)}
    if dwell:
        # --match-implicit-priming: the AAC track starts D = dwell before t_N. v5 gave the video an empty edit of D, so
        # nothing was shown before D (black in AVFoundation's reader; its image generator failed at time 0). Now frame N
        # is shown from time 0 and held D longer, and every later picture moves D later, exactly: the video time base
        # becomes one in which both the source's ticks and D are whole numbers.
        D = Fraction(dwell[1]) * Fraction(dwell[0].time_base.numerator, dwell[0].time_base.denominator)
        L = vtb.denominator * D.denominator // gcd(vtb.denominator, D.denominator)
        f = int(vtb * L)  # vtb = num/den in lowest terms and den divides L
        pts, dts, dur = [x * f for x in pts], [x * f for x in dts], [x * f for x in dur]
        vtb, hold = Fraction(1, L), int(D * L)
        later = [j for j, (_, d) in enumerate(aus) if d is not None and d > N]
        for j in later:
            pts[j] += hold
        if not later:
            dur[-1] += hold
        summary['first_picture_held_seconds'] = float(D)
    # T6 attempt 2: the muxer needs strictly increasing decode times, none after its presentation time; anything else is
    # refused here, before a byte is written (it used to raise in out.mux and leave a truncated file)
    _bad = _bad_au(pts, dts)
    if _bad is not None:
        sys.stderr.write(f'REFUSED: the timestamps taken from the input give access unit {_bad} of the cut a decode time '
                         f'{"after its presentation time" if dts[_bad] > pts[_bad] else "not after the one before it"} '
                         f'(the input\'s timestamps do not fit its pictures); nothing written\n')
        sys.exit(3)
    with av.open(outp, 'w', format='mp4', options=opts) as out:
        st = out.add_stream_from_template(vid)
        if vid.index in langs:
            st.metadata['language'] = langs[vid.index]
        known = vid.codec_context.extradata
        if any(n not in known for n in cut_ps):
            known = make_avcc(cut_ps)
            st.codec_context.extradata = known
        st.time_base = vtb
        # pixel aspect ratio as the container states it ('pasp', or derived from a scaling matrix): the bitstream's VUI SAR,
        # which the template carries, can disagree with it, and the mov muxer writes 'pasp' from the codec parameters
        sar = vid.sample_aspect_ratio
        if sar and sar != st.codec_context.sample_aspect_ratio:
            st.codec_context.sample_aspect_ratio = sar
        a_out = []
        for s, sel, info in plans:
            try:
                a_st = out.add_stream_from_template(s)
            except Exception as ex:
                sys.stderr.write(f'REFUSED: audio stream {s.index} ({s.codec_context.name}) cannot be written to MP4 '
                                 f'by this libavformat ({ex}); use --no-audio to cut without audio\n')
                sys.exit(3)
            a_st.time_base = s.time_base
            if s.index in langs:
                a_st.metadata['language'] = langs[s.index]
            a_out.append((s, a_st, sel))
        for s, sel in sub_plans:  # after the audio streams, so audio track_IDs stay stream index + 1 as in v5
            s_st = out.add_stream_from_template(s)
            s_st.time_base = s.time_base
            if s.index in langs:
                s_st.metadata['language'] = langs[s.index]
            a_out.append((s, s_st, sel))
        # v9.5: the packets are made as they are muxed and merged in the order v9.4's stable sort of one list gave
        # (key = decode time in seconds; equal keys: video first, then the output streams in a_out order, each stream's
        # packets in their own order): each stream's sequence is put in key order (stably) if it is not already, and
        # heapq.merge breaks ties by the position of the sequence, so the muxer gets the same packets in the same order
        def in_key_order(n, d):  # indices 0..n-1 in stable order of d(i) (d is the decode time, one time base a stream)
            if all(d(i) <= d(i + 1) for i in range(n - 1)):
                return range(n)
            return sorted(range(n), key=d)

        def video_seq():
            for j in in_key_order(len(aus), lambda i: dts[i]):
                raw = au_bytes(j)
                pkt = av.Packet(avcc(raw))
                pkt.stream = st
                pkt.time_base = vtb
                pkt.pts, pkt.dts, pkt.duration = pts[j], dts[j], dur[j]
                # sync samples: access unit 0 and every copied IDR (a new coded video sequence that needs nothing before
                # it). Rebuilt pictures are P pictures that depend on the hidden ones; recovery-point and open-GOP I
                # pictures are not IDRs and stay unmarked. v5 marked access unit 0 only, so a seek had no later sync sample.
                pkt.is_keyframe = j == 0 or any(n[0] & 0x1f == 5 for n in nal_units(raw))
                yield Fraction(dts[j]) * vtb, pkt

        def other_seq(s, a_st, sel):
            atb = Fraction(s.time_base.numerator, s.time_base.denominator)
            for i in in_key_order(len(sel), lambda i: sel[i][2]):
                raw, npts, ndts, d = sel[i]
                q = av.Packet(raw)
                q.stream, q.time_base = a_st, s.time_base
                q.pts, q.dts, q.duration = npts, ndts, d
                q.is_keyframe = True
                yield Fraction(ndts) * atb, q
        import heapq
        for _, p in heapq.merge(video_seq(), *[other_seq(*x) for x in a_out], key=lambda x: x[0]):
            out.mux(p)  # decode-time order across tracks (the muxer interleaves too)
    out_index = [vid.index] + [s.index for s, _, _ in a_out]  # source stream of each output stream, in order
    # track_ID in the output = stream index + 1 (libavformat's mov muxer); video is stream 0
    tid = {s.index: 2 + j for j, (s, _, _) in enumerate(a_out)}
    media_dur = {tid[s.index]: Fraction(i['edit_ticks']) * Fraction(s.time_base.numerator, s.time_base.denominator)
                 for s, _, i in plans if 'edit_ticks' in i}
    if RANGE:  # T3: every track's last edit ends at t_B + dur(B) (patch_moov rounds up to a movie tick; the movie timescale is
        # the video track's, so the video's own is exact), an audio track that ends sooner keeps its own end
        media_dur[1] = t_end - t_cut
        for s, _, i in plans:
            if i.get('trimmed_to_end'): media_dur[tid[s.index]] = t_end - t_cut
    delay, drop_edts = 0, ()
    if dwell:
        s, d = dwell
        delay, drop_edts = Fraction(d) * Fraction(s.time_base.numerator, s.time_base.denominator), (tid[s.index],)
        summary['empty_edit_seconds'] = float(delay)
        sys.stderr.write(f'NOTE: audio stream {s.index} (AAC) has no edit list in the source; written the same way '
                         f'(--match-implicit-priming). Frame N is shown from time 0 and held {float(delay) * 1000:.3f} ms '
                         f'longer, later pictures and the other tracks start {float(delay) * 1000:.3f} ms later\n')
    if (media_dur or delay or drop_edts) and not patch_moov(outp, drop_edts, delay, media_dur, no_delay=(1,)):
        sys.stderr.write('REFUSED: the empty edit is not a whole number of movie ticks\n')
        sys.exit(3)
if langs:  # read back what the muxer wrote: a tag it did not take is named, never left silent
    with av.open(outp) as chk:
        for k, i in enumerate(out_index):
            got = chk.streams[k].metadata.get('language', 'und')
            if i in langs and got != langs[i]:
                warn(f'stream {i} ({lang_desc[i]}): its language tag "{langs[i]}" was written as "{got}"')
summary['read_path'] = read_path
if TS_REBUILT is not None:
    summary['timestamps'] = TS_REBUILT
if REMUX is not None:
    summary['remux'] = REMUX
_commit()
print(json.dumps(summary))
