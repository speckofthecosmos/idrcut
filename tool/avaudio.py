"""idrcut VP9 and AV1 modes (vp9tiers.py, av1tiers.py; versions 12.4 and 13.5): the source's audio tracks carried by
packet copy (never re-encoded) and every other stream named. The audio rule is mux.py's (the H.264 mode), applied to the
cut frame's time t_N, the time of the output's first packet: in both modes frame N is the first output sample (VP9: the
hidden frames share frame N's superframe; AV1: they sit in the sample of frame N+1), so the first SHOWN frame is at t_N.

Per audio track, k is the packet holding the first sample to play (the one at t_N, or the track's first sample when the
track starts later); copying starts at k0 = k minus the codec's pre-roll (one packet for most codecs and for Vorbis,
none for ALAC, FLAC and PCM, for Opus at least 80 ms, RFC 7845) and runs to the end of the track. Where a packet plays
is its played position: in MP4 the time stamps (1/sample rate), with mux.py's correction for fixed-frame codecs whose
stamps are not contiguous; in Matroska/WebM the stamps (1 ms), except Opus, whose positions are counted in samples from
the first packet (each packet's sample count from its TOC byte, RFC 6716 3.1), as decoders play it.

  MP4      the audio packets keep their played positions relative to t_N; those before t_N get negative times, which
           libavformat's mov muxer writes as the track's own edit list, so presentation starts at t_N to the sample.
           The video timing is unchanged. An MP4 cut written without edit lists (the source's last video sample stores a
           duration of 0) cannot start an audio track at t_N: its audio is named as not carried.
  WebM/MKV Matroska has no edit list. Opus: the output's OpusHead pre-skip and its TrackEntry CodecDelay are both set to
           P, the samples from the start of packet k0 to the first sample to play, so a decoder discards exactly the
           pre-roll; packet k0's block is at frame N's time. Other codecs (Vorbis, AAC, FLAC ...) have no trim: the audio
           starts with packet k0, up to the pre-roll before t_N, and the VIDEO is shifted later by that lead-in L, so every
           block keeps its source time stamp relative to every other block. Without carried audio nothing is shifted.

Not carried, each named in a WARNING line and in the JSON summary ('dropped_streams'; refused under
--refuse-dropped-streams): subtitles, data and attachment streams, further video streams, chapters, an audio track that
ends before t_N or has no packets, and (MP4) a language tag the muxer cannot write. --no-audio leaves the audio out
(named in a WARNING line and 'not_carried', not refused). An audio codec the output muxer does not take is refused."""
import io, math, struct, sys
from collections import Counter
from fractions import Fraction

import av
from vp9cut import Refuse

PREROLL_PACKETS = {'aac': 1, 'mp3': 1, 'mp2': 1, 'ac3': 1, 'eac3': 1, 'vorbis': 1, 'alac': 0, 'flac': 0}  # mux.py's, + Vorbis
PREROLL_SECONDS = {'opus': Fraction(80, 1000)}  # RFC 7845: 80 ms of pre-roll for Opus after a seek
FIXED_FRAME = ('aac', 'ac3', 'eac3', 'mp2', 'mp3')  # every packet decodes to the same number of samples


def describe(s):
    """'type, codec' for a warning (mux.py's)"""
    if s.type == 'data':
        if 'timecode' in s.metadata:
            return 'data, QuickTime timecode track (tmcd)'
        return 'data' + (f', handler "{s.metadata["handler_name"]}"' if s.metadata.get('handler_name') else '')
    name = s.codec_context.name if s.codec_context else '?'
    return f'{s.type}, {name}' + (', attached picture' if s.disposition & 1024 else '')


def rescale(a, src, dst):
    """av_rescale_q(a, src, dst): a * src / dst rounded to the nearest, halves away from zero (AV_ROUND_NEAR_INF)"""
    x = Fraction(a) * Fraction(src) / Fraction(dst)
    r = (abs(x.numerator) * 2 + x.denominator) // (2 * x.denominator)
    return r if x >= 0 else -r


def opus_samples(data):
    """samples at 48 kHz in one Opus packet (RFC 6716 3.1: the TOC byte's configuration and frame count code)"""
    if not data:
        return 0
    c = data[0] >> 3
    fs = (480, 960, 1920, 2880)[c % 4] if c < 12 else (480, 960)[c % 2] if c < 16 else (120, 240, 480, 960)[c % 4]
    code = data[0] & 3
    return fs * (1 if code == 0 else 2 if code < 3 else (data[1] & 0x3F if len(data) > 1 else 0))


def preroll_packets(name):
    return 0 if name.startswith('pcm_') else PREROLL_PACKETS.get(name, 1)


class Streams:
    """Every stream of the source other than the cut video stream: the audio tracks to carry, the rest named.
    fmt: the output muxer ('webm', 'matroska', 'mp4', 'mov'); tool: 'VP9' or 'AV1'."""

    def __init__(self, path, inp, vst, fmt, no_audio, refuse_dropped, tool):
        self.audio, self.warnings, self.dropped, self.not_carried, self.langs = [], [], [], [], {}
        self.mp4, self.refuse_dropped = fmt in ('mp4', 'mov'), refuse_dropped
        for s in inp.streams:
            if s.index == vst.index:
                continue
            if s.type == 'audio':
                if no_audio:
                    self.warn(f'stream {s.index} ({describe(s)}) is not carried: --no-audio')
                    self.not_carried.append(f'{s.index}:audio:{s.codec_context.name}')
                    continue
                why = muxer_refuses(path, s.index, fmt)
                if why:
                    raise Refuse(f'audio stream {s.index} ({s.codec_context.name}) cannot be written to {fmt} by this '
                                 f'libavformat ({why}); use --no-audio to cut without audio')
                self.audio.append(s)
            elif s.type == 'subtitle':
                self.drop(s, f'subtitles are not carried in the {tool} mode')
            elif s.type == 'video':
                self.drop(s, 'only the first video stream is cut')
            elif s.type == 'data':
                self.drop(s, 'data tracks are not carried (their samples can carry their own timing, which this tool '
                             'does not rewrite)')
            elif s.type == 'attachment':
                self.drop(s, 'attachments are not carried')
            else:
                self.drop(s, 'stream type not handled')
        for s in self.audio:  # language tags of the carried audio tracks (MP4: three letters, ISO 639-2, as mux.py)
            lang = s.metadata.get('language')
            if not lang or lang == 'und':
                continue
            if not self.mp4 or (len(lang) == 3 and all(0x60 <= ord(c) <= 0x7f for c in lang)):
                self.langs[s.index] = lang
            else:
                reason = 'the MP4 muxer writes a language as three letters (ISO 639-2), so the track is written as "und"'
                self.warn(f'stream {s.index} ({describe(s)}): its language tag "{lang}" is not carried: {reason}')
                self.dropped.append(dict(stream=s.index, type='language', description=f'language tag "{lang}" of stream {s.index}',
                                         reason=reason))
                self.not_carried.append(f'{s.index}:language:{lang}')
        chapters = inp.chapters()
        if chapters:
            self.warn(f'{len(chapters)} chapters in the source are not carried')
            self.dropped.append(dict(stream=None, type='chapters', description=f'{len(chapters)} chapters',
                                     reason='chapters are not carried'))
        self.check_refusal()

    def warn(self, msg):
        self.warnings.append(msg)
        sys.stderr.write('WARNING: ' + msg + '\n')

    def drop(self, s, reason, warned=False):
        if not warned:
            self.warn(f'stream {s.index} ({describe(s)}) is not carried: {reason}')
        self.dropped.append(dict(stream=s.index, type=s.type, description=describe(s), reason=reason))
        self.not_carried.append(f'{s.index}:{s.type}:{s.codec_context.name if s.codec_context else "?"}')

    def check_refusal(self):
        if self.dropped and self.refuse_dropped:
            raise Refuse('--refuse-dropped-streams: the cut would not carry ' + '; '.join(
                f'stream {d["stream"]} ({d["description"]}): {d["reason"]}' if d['stream'] is not None else d['description']
                for d in self.dropped))

    def summary(self):
        return dict(dropped_streams=self.dropped, not_carried=self.not_carried,
                    languages={str(k): v for k, v in self.langs.items()})


def muxer_refuses(path, index, fmt):
    """None when libavformat's fmt muxer takes stream `index` by copy (its first packet muxed into memory), else the
    error text"""
    try:
        with av.open(path) as c:
            s = c.streams[index]
            pk = next((p for p in c.demux(s) if p.size), None)
            if pk is None:
                return None  # no packets: named later as not carried
            with av.open(io.BytesIO(), 'w', format=fmt) as o:
                a = o.add_stream_from_template(s)
                a.time_base = s.time_base
                q = av.Packet(bytes(pk))
                q.stream, q.time_base, q.pts, q.dts, q.duration = a, s.time_base, 0, 0, pk.duration
                o.mux(q)
    except Exception as e:  # noqa: BLE001 (any libavformat error is this stream's refusal)
        return f'{type(e).__name__}: {e}'
    return None


def frame_ticks(path, index, atb):
    """ticks of atb one packet of a fixed-frame codec plays for, from a few decoded packets (mux.py's)"""
    got = []
    try:
        with av.open(path) as c2:
            s2 = c2.streams[index]
            for n, p in enumerate(q for q in c2.demux(s2) if q.size):
                if n:
                    got += [Fraction(f.samples, f.sample_rate) / atb for f in s2.codec_context.decode(p)]
                if n >= 6:
                    break
    except Exception:  # noqa: BLE001
        return None
    e = Counter(got).most_common(1)[0][0] if got else None
    return int(e) if e and e.denominator == 1 else None


def plan_track(path, s, t_cut, mp4, warn):
    """The packets of audio stream s to copy and where each plays; t_cut is frame N's time in seconds (Fraction).
    (None, info) when the track has nothing to carry, else (plan, info). The plan holds the packets from k0 on (the
    demuxed packet objects, so side data such as Matroska's end discard padding stays with them), their played positions
    in the plan's unit, t_N and the first sample to play in that unit."""
    atb = Fraction(s.time_base.numerator, s.time_base.denominator)
    name = s.codec_context.name
    info = dict(stream=s.index, codec=name, time_base=str(atb))
    with av.open(path) as c:
        pk = [p for p in c.demux(c.streams[s.index]) if p.size and p.pts is not None]
    if not pk:
        warn(f'audio stream {s.index} ({name}) has no packets: track omitted')
        return None, dict(info, omitted='no packets')
    pk.sort(key=lambda p: p.pts)  # stable: presentation order
    durs = [p.duration or 0 for p in pk]
    ex = bytes(s.codec_context.extradata or b'')
    opus_mkv = name == 'opus' and not mp4 and ex[:8] == b'OpusHead' and len(ex) >= 19
    skip = 0
    if name == 'opus' and (mp4 or opus_mkv):
        # positions in samples at 48 kHz counted from the first packet (its TOC byte gives each packet's samples), as
        # decoders play the track, back to back. MP4: the first packet's stamp (the edit list is in it). Matroska: the
        # demuxer takes the CodecDelay off the stamps (rounded to 1 ms) and has the decoder skip as many samples; ffmpeg
        # puts the first sample it plays at the stamp of the packet where that skip ends plus the rest of the skip
        unit = Fraction(1, 48000)
        raw = [opus_samples(bytes(p)) for p in pk]
        if opus_mkv:
            skip = s.codec_context.initial_padding or struct.unpack('<H', ex[10:12])[0]
            j, c0 = 0, 0
            while j + 1 < len(pk) and c0 + raw[j] <= skip:
                c0, j = c0 + raw[j], j + 1
            a0 = (pk[j].pts + rescale(skip - c0, unit, atb)) * atb / unit  # the first sample played, in 1/48000
            n = a0 - skip
            info.update(pre_skip_source=skip)
        else:
            n = round(pk[0].pts * atb / unit)
        pos = []
        for r in raw:
            pos.append(n)
            n += r
        end = n
        if mp4 and any(round(p.pts * atb / unit) != x for p, x in zip(pk, pos)):
            i = next(i for i, (p, x) in enumerate(zip(pk, pos)) if round(p.pts * atb / unit) != x)
            warn(f'audio stream {s.index} (opus): packet timestamps are not contiguous: packet {i} is stamped '
                 f'{float(pk[i].pts * atb - pos[i] * unit) * 1000:+.3f} ms from where its samples play (decoders play the '
                 f'packets back to back from the first one); the cut follows the played position')
            info['played_minus_stamped_ticks'] = float(pos[i] * unit / atb - pk[i].pts)
        durs = [opus_samples(bytes(p)) for p in pk]
        if pk[-1].duration:  # the last packet as stored (an MP4's stts, Matroska's discard padding)
            durs[-1] = min(durs[-1], round(pk[-1].duration * atb / unit)) or durs[-1]
    else:
        unit, pos, e = atb, [p.pts for p in pk], None
        if name in FIXED_FRAME and mp4:
            e = frame_ticks(path, s.index, atb)
        elif name in FIXED_FRAME and s.codec_context.sample_rate:
            # Matroska: the stamps are rounded to 1 ms, the samples are not; positions in 1/sample rate from the first
            # packet's stamp, packets back to back (where decoders play them)
            e = frame_ticks(path, s.index, Fraction(1, s.codec_context.sample_rate))
            if e is not None:
                unit = Fraction(1, s.codec_context.sample_rate)
                pos, durs = [p.pts * atb / unit for p in pk], [Fraction(d) * atb / unit for d in durs]
        if e is not None and sum(abs(d - e) * unit <= (0 if mp4 else atb) for d in durs[:-1]) >= 0.9 * (len(pk) - 1):
            played = [pos[0] + i * e for i in range(len(pk))]
            if any(abs(a - b) * unit > (0 if mp4 else atb) for a, b in zip(played, pos)):
                # mux.py's rule: follow where decoders play the packets (back to back from the first one)
                i = next(i for i in range(len(pk)) if abs(played[i] - pos[i]) * unit > (0 if mp4 else atb))
                warn(f'audio stream {s.index} ({name}): packet timestamps are not contiguous: packet {i} is stamped '
                     f'{float((pos[i] - played[i]) * unit) * 1000:+.3f} ms from where its samples play (decoders play the '
                     f'packets back to back from the first one); the cut follows the played position, as ffmpeg plays the '
                     f'source. Chromium places such audio by its stamped times, so in Chromium this cut plays its audio about '
                     f'{abs(float((pos[i] - played[i]) * unit)) * 1000:.1f} ms off from where Chromium plays the source\'s')
                info['played_minus_stamped_s'] = float((played[i] - pos[i]) * unit)
            pos, durs = played, [e] * (len(pk) - 1) + [min(durs[-1], e) or e]
        elif mp4 and any(pos[i + 1] != pos[i] + durs[i] for i in range(len(pk) - 1)):
            warn(f'audio stream {s.index} ({name}): packet timestamps are not contiguous; the cut follows the timestamps, '
                 f'a decoder that plays the packets back to back may place this audio differently than in the source')
        end = pos[-1] + durs[-1]
    t = t_cut / unit
    if t.denominator != 1:  # as mux.py: the cut time rounded to the audio's unit
        info['rounding_error_us'] = round(float((round(t) - t) * unit * 1000000), 3)
    t = round(t)
    if end <= t:
        warn(f'audio stream {s.index} ({name}) ends {float((t - end) * unit) * 1000:.3f} ms before the cut time: no audio '
             f'to carry, track omitted')
        return None, dict(info, omitted='audio ends before the cut')
    target = max(t, pos[0] + skip)  # the first sample to play: t_N, or the track's own first one
    # Matroska, every codec but Opus: the output keeps the source's CodecDelay (the stamps keep their meaning), and a
    # decoder may discard that many samples from the start of what it decodes (ffmpeg does for AAC, Chromium for Vorbis),
    # so the copy starts that much earlier
    cd = Fraction(s.codec_context.initial_padding, s.codec_context.sample_rate) / unit \
        if not mp4 and not opus_mkv and s.codec_context.initial_padding and s.codec_context.sample_rate else 0
    k = max((i for i in range(len(pk)) if pos[i] <= target - cd), default=0)  # the packet holding it
    k0 = k - preroll_packets(name)
    if name in PREROLL_SECONDS:
        k0 = min(k0, max((i for i in range(len(pk)) if pos[i] <= target - PREROLL_SECONDS[name] / unit), default=0))
    k0 = max(k0, 0)
    info.update(packets=len(pk) - k0, preroll_packets=k - k0, first_packet_offset_s=float((pos[k0] - t) * unit))
    if cd:
        info['codec_delay_s'] = float(cd * unit)
    plan = dict(s=s, pk=pk[k0:], pos=pos[k0:], durs=durs[k0:], unit=unit, atb=atb, t=t, target=target, opus_mkv=opus_mkv)
    if opus_mkv:
        plan['pre_skip'] = int(target - pos[k0])
        if plan['pre_skip'] > 0xFFFF:
            raise Refuse(f'audio stream {s.index}: an Opus pre-skip of {plan["pre_skip"]} samples does not fit its OpusHead')
        plan['initial_padding'] = s.codec_context.initial_padding
    return plan, info


class Audio:
    """The carried audio of one cut: the plans, the video shift (Matroska tracks without a trim), the packets to mux
    in time order with the video, and the Matroska head rewrite of the Opus tracks."""

    def __init__(self, path, streams, t_cut, vtb, mp4, warn):
        self.plans, self.info, self.mp4 = [], [], mp4
        for s in streams.audio:
            plan, info = plan_track(path, s, t_cut, mp4, warn)
            self.info.append(info)
            if plan is None:
                streams.drop(s, info['omitted'], warned=True)
            else:
                plan['info'] = info
                self.plans.append(plan)
        streams.check_refusal()
        # Matroska: the lead-in of the tracks without a trim (all but Opus); the video moves that much later, less what
        # the muxer itself lets the track start before 0 (its time stamp offset: the source's CodecDelay, which the
        # template carries; libavformat's demuxer takes it off the stamps, so a Vorbis source made by ffmpeg starts at -23 ms)
        lead = [(p['t'] - p['pos'][0]) * p['unit'] - self.offset(p) * p['atb'] for p in self.plans if not mp4 and not p['opus_mkv']]
        vt = Fraction(vtb.numerator, vtb.denominator)
        self.vshift = math.ceil(max([Fraction(0)] + lead) / vt)  # in whole video ticks (Matroska: 1 ms), rounded up
        self.shift = self.vshift * vt
        for p in self.plans:  # first_audible_s: where the first sample a decoder plays is, against frame N (< 0: before it)
            info, u = p['info'], p['unit']
            if p['opus_mkv']:
                info.update(pre_skip=p['pre_skip'], codec_delay_ns=rescale(p['pre_skip'], Fraction(1, 48000), Fraction(1, 10 ** 9)),
                            trim='OpusHead pre-skip and CodecDelay', first_audible_s=float((p['target'] - p['t']) * u))
            elif mp4:
                info.update(trim='edit list', first_audible_s=float((p['target'] - p['t']) * u))
            else:  # a Vorbis decoder gives no samples for the first packet it gets
                first = p['pos'][1] if p['s'].codec_context.name == 'vorbis' and len(p['pos']) > 1 else p['pos'][0]
                info.update(trim=None, first_audible_s=float((first - p['t']) * u))

    @staticmethod
    def offset(p):
        """libavformat's Matroska muxer: a track with initial padding (CodecDelay) may start that much before 0
        (ts_offset, lowest_ts_allowed), in the stream's ticks"""
        cc = p['s'].codec_context
        return rescale(cc.initial_padding, Fraction(1, cc.sample_rate), p['atb']) if cc.initial_padding and cc.sample_rate else 0

    def add_streams(self, out, langs):
        for p in self.plans:
            s = p['s']
            a = out.add_stream_from_template(s)
            a.time_base = s.time_base
            if s.index in langs:
                a.metadata['language'] = langs[s.index]
            p['out'] = a

    def feed(self, out):
        """A Feed of every audio packet, with its output time stamp, in time order (stream order on equal times)"""
        items = []
        for j, p in enumerate(self.plans):
            atb, ost = p['atb'], p['out']
            if p['opus_mkv']:
                # packet k0's block at the first sample's time (the spec's place: block - CodecDelay + pre-skip); the others
                # back to back from it, except packet j, where the pre-skip ends: ffmpeg puts the first sample at that
                # packet's stamp less the CodecDelay (rounded) plus the rest of the skip (rounded), so packet j's stamp is
                # set to give exactly the first sample's time there too. The muxer adds its own offset (the template's
                # initial padding, in ticks) to every stamp, so it is taken off here.
                first = (p['target'] - p['t']) * p['unit'] / atb + self.shift / atb
                if first.denominator != 1:
                    raise Refuse(f'audio stream {p["s"].index}: the Opus start is not a whole number of ticks')
                first, P, u48 = int(first), p['pre_skip'], Fraction(1, 48000)
                blk = [first + rescale(x - p['pos'][0], u48, atb) for x in p['pos']]
                je = max(i for i in range(len(blk)) if p['pos'][i] - p['pos'][0] <= P)
                if je:
                    ns = rescale(P, u48, Fraction(1, 10 ** 9))
                    want = first + rescale(ns, Fraction(1, 10 ** 9), atb) - rescale(P - (p['pos'][je] - p['pos'][0]), u48, atb)
                    blk[je] = min(max(want, blk[je - 1]), blk[je + 1] if je + 1 < len(blk) else want)
                off = rescale(p['initial_padding'], u48, atb)
                stamps = [b - off for b in blk]
            else:  # in the stream's ticks (an Opus MP4's unit is 1/48000, its time base too as libavformat writes it)
                stamps = [math.floor((x - p['t']) * p['unit'] / atb + self.shift / atb + Fraction(1, 2)) for x in p['pos']]
            for i, (q, ts) in enumerate(zip(p['pk'], stamps)):
                d = q.duration if p['opus_mkv'] else math.floor(p['durs'][i] * p['unit'] / atb + Fraction(1, 2))
                q.stream, q.time_base, q.pts, q.dts, q.duration = ost, ost.time_base, ts, ts, d
                items.append((Fraction(ts) * atb, j, i, q))
        items.sort(key=lambda x: x[:3])
        return Feed(out, items)

    def finish(self, path):
        """Matroska: each Opus track gets the pre-skip P in its OpusHead and CodecDelay = P (written into the head)"""
        import vp9tiers as V
        for j, p in enumerate(self.plans):
            if not p['opus_mkv']:
                continue
            num, P = j + 2, p['pre_skip']  # TrackNumber: the video is track 1, the audio tracks follow in stream order
            ns = rescale(P, Fraction(1, 48000), Fraction(1, 10 ** 9))

            def pick(b, e, num=num):
                return any(x[0] == b'\xd7' and int.from_bytes(b[x[2]:x[3]], 'big') == num for x in V._kids(b, e[2], e[3]))

            def rebuild(b, e, P=P, ns=ns):
                out, priv, w = b'', False, 1
                for x in V._kids(b, e[2], e[3]):
                    raw = bytes(b[x[1]:x[3]])
                    if x[0] == b'\x56\xaa':  # CodecDelay: written anew below, in at least as many bytes as the muxer's
                        w = x[3] - x[2]
                        continue
                    if x[0] == b'\x63\xa2':  # CodecPrivate: the OpusHead, pre-skip at bytes 10-11
                        pl = bytearray(b[x[2]:x[3]])
                        if pl[:8] != b'OpusHead' or len(pl) < 19:
                            return None
                        pl[10:12] = struct.pack('<H', P)
                        raw, priv = V._el(b'\x63\xa2', bytes(pl)), True
                    out += raw
                if not priv:
                    return None
                # the entry keeps its own size (its size field as wide as the room needs: the muxer writes 8 bytes), so
                # the Tracks element, the Void and the SeekHead's positions do not change. Up to 12.4/13.5 it was
                # written in its shortest form, 7 bytes shorter: each Opus track moved Info and Tracks 7 bytes later,
                # and the third one overflowed the SeekHead's 1-byte position of Tracks
                cd = V._el(b'\x56\xaa', ns.to_bytes(max(w, (ns.bit_length() + 7) // 8), 'big'))
                return V._el_sized(b'\xae', out + cd, e[3] - e[1])
            if not V.mkv_entry(path, pick, rebuild):
                raise Refuse(f'the Opus pre-skip of audio track {num} could not be written into the output\'s head '
                             f'(its TrackEntry or SeekHead is not laid out as expected); use --no-audio to cut without audio')

    def summary(self):
        return dict(audio=self.info, video_shift_seconds=float(self.shift))


class Feed:
    """Audio packets muxed in time order with the video: before(t) muxes the ones stamped before t seconds."""

    def __init__(self, out, items):
        self.out, self.items, self.i = out, items, 0

    def before(self, t):
        while self.i < len(self.items) and self.items[self.i][0] < t:
            self.out.mux(self.items[self.i][3])
            self.i += 1

    def rest(self):
        while self.i < len(self.items):
            self.out.mux(self.items[self.i][3])
            self.i += 1
