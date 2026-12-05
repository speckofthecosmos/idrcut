"""remuxin.py: H.264 in other containers (T6). Used by pcmcut.py and mux.py (remux first) and muxjoin.py (skip list: refuse).

An input the tool reads directly is left alone, with no probe and no change to any output: an MP4/MOV file whose first box
pcmcut.is_mp4 recognises (ftyp, moov, mdat, free, wide, skip, pnot) and a raw H.264 stream (Annex B start code at the
start, or a file libavformat reads as raw 'h264', or one it cannot read at all: the raw path then fails as before).

Any other file is probed with PyAV (libavformat). Matroska/WebM ('matroska,webm'), MPEG-TS ('mpegts', M2TS included) and
MOV-family files whose first box is not one of the above ('mov,mp4,m4a,3gp,3g2,mj2') whose first video stream is H.264
are remuxed to a temporary MP4 with the ffmpeg command-line tool (FFMPEG, else ffmpeg on PATH):

    ffmpeg -i IN -c copy -f mp4 TMP.mp4

(stream selection is ffmpeg's default: one video, one audio, one subtitle stream). If ffmpeg cannot write that (for
example a SubRip subtitle stream, which MP4 cannot take as a copy), it runs once more with -sn -dn (no subtitle and data
streams) and says so. The cut is then the cut of that MP4, byte for byte. Other containers, and other video codecs in
these containers, are refused (exit 3, nothing written) with a message naming the container and the two-step way.
"""
import atexit, os, shutil, subprocess, sys, tempfile

CONTAINERS = {'matroska,webm': 'Matroska/WebM', 'mpegts': 'MPEG-TS', 'mov,mp4,m4a,3gp,3g2,mj2': 'MOV-family'}
OTHER_TOOLS = {'vp9': 'tool/vp9tiers.py cuts VP9', 'av1': 'tool/av1tiers.py cuts AV1'}
MP4_HEADS = (b'ftyp', b'moov', b'mdat', b'free', b'wide', b'skip', b'pnot')  # pcmcut.is_mp4


class NotRemuxable(Exception):
    pass


def ffmpeg():
    return os.environ.get('FFMPEG') or shutil.which('ffmpeg') or 'ffmpeg'


def probe(path):
    """None: read directly as today (MP4/MOV by its first box, raw H.264, or unreadable). Else a dict naming the
    container; 'ok' False with 'why' when it cannot be remuxed for the cut."""
    try:
        with open(path, 'rb') as f:
            head = f.read(12)
    except OSError:
        return None
    if len(head) == 12 and head[4:8] in MP4_HEADS:
        return None
    if head.startswith((b'\x00\x00\x01', b'\x00\x00\x00\x01')):
        return None
    try:
        import av
        with av.open(path) as c:
            fmt = c.format.name
            vids = [s for s in c.streams if s.type == 'video']
            codec = vids[0].codec_context.name if vids else None
    except Exception:
        return None
    if fmt == 'h264':
        return None
    name = CONTAINERS.get(fmt)
    info = dict(container=name or fmt, format=fmt, codec=codec)
    two = f'remux it to MP4 yourself first (ffmpeg -i {os.path.basename(path)} -c copy IN.mp4), then give the tool that MP4'
    if name is None:
        info.update(ok=False, why=f'the input is a {fmt} file (libavformat format "{fmt}"): this tool remuxes '
                                  f'Matroska/WebM, MPEG-TS and MOV-family files only; {two}')
    elif codec != 'h264':
        what = 'no video stream' if codec is None else f'{codec} video'
        alt = f' ({OTHER_TOOLS[codec]} from {name} directly)' if codec in OTHER_TOOLS else ''
        info.update(ok=False, why=f'the input is {name} (libavformat format "{fmt}") with {what}: this tool cuts '
                                  f'H.264{alt}')
    else:
        info.update(ok=True)
    return info


def remux(path, info):
    """the temporary MP4 (removed at exit) and the report dict; NotRemuxable when ffmpeg fails both ways"""
    td = tempfile.mkdtemp(prefix='idrcut-remux-')
    atexit.register(shutil.rmtree, td, True)
    out = os.path.join(td, 'remuxed.mp4')
    tries = (['-c', 'copy'], ['-c', 'copy', '-sn', '-dn'])
    err = ''
    for k, opts in enumerate(tries):
        p = subprocess.run([ffmpeg(), '-nostdin', '-v', 'info', '-y', '-i', path, *opts, '-f', 'mp4', out],
                           capture_output=True, text=True)  # -v info: the 'Stream mapping' lines (no byte changes)
        if p.returncode == 0:
            rep = dict(container=info['container'], format=info['format'],
                       command='ffmpeg -i IN ' + ' '.join(opts) + ' -f mp4 TMP.mp4', mp4_bytes=os.path.getsize(out))
            lost = lost_in_remux(path, out, p.stderr)
            if lost:
                rep['lost'] = lost
            if k:
                rep['note'] = ('the plain remux failed (' + err.strip().splitlines()[-1][:160] + '); subtitle and data '
                               'streams were left out (-sn -dn)') if err.strip() else 'subtitle and data streams left out'
            return out, rep
        err = '\n'.join(l for l in p.stderr.splitlines() if 'rror' in l or 'not supported' in l or 'Could not' in l) or p.stderr
    raise NotRemuxable(f'the input is {info["container"]} (libavformat format "{info["format"]}") and ffmpeg could not '
                       f'remux it to MP4 with -c copy: {err.strip()[-200:]}')


def lost_in_remux(src, out, log):
    """what the remux did not keep: source streams ffmpeg's default selection left out, and language tags the MP4 muxer
    could not write (it packs ISO 639-2 three-letter codes; 'en-US' becomes 'und'). Each with the source stream index and
    'type, codec', for mux.py's dropped_streams (so --refuse-dropped-streams refuses, as for an MP4 source)"""
    import re, av
    mapping = {int(a): int(b) for a, b in re.findall(r'Stream #0:(\d+) -> #0:(\d+)', log)}
    lost = []
    with av.open(src) as c, av.open(out) as o:
        for s in c.streams:
            name = s.codec_context.name if s.type in ('video', 'audio', 'subtitle') and s.codec_context else None
            desc = f'{s.type}, {name or "?"}' if s.type != 'data' else 'data'
            if s.index not in mapping:
                lost.append(dict(stream=s.index, type=s.type, description=desc,
                                 reason='ffmpeg\'s remux to MP4 (default stream selection) left it out'))
                continue
            lang = s.metadata.get('language')
            got = o.streams[mapping[s.index]].metadata.get('language', 'und') if mapping[s.index] < len(o.streams) else None
            if lang and lang != 'und' and got != lang:
                lost.append(dict(stream=s.index, type='language', description=f'language tag "{lang}" of stream {s.index}',
                                 stream_desc=desc, lang=lang, reason='the MP4 muxer writes a language as three letters '
                                 f'(ISO 639-2), so the remuxed track has "{got}"'))
        if c.chapters() if hasattr(c, 'chapters') else False:
            if not (o.chapters() if hasattr(o, 'chapters') else False):
                lost.append(dict(stream=None, type='chapters', description=f'{len(c.chapters())} chapters',
                                 reason='chapters are not carried by the remux'))
    return lost


def note_line(rep, tool):
    return (f'NOTE: remuxed: the input is {rep["container"]} (libavformat format "{rep["format"]}"), not MP4/MOV; '
            f'{tool} read an MP4 made from it with `{rep["command"]}` (stream copy, no re-encode)'
            + (f'; {rep["note"]}' if rep.get('note') else '') + '\n')


def prepare(path, tool):
    """(path to read, remux report or None); refuses (exit 3) for a container or codec the tool cannot take"""
    info = probe(path)
    if info is None:
        return path, None
    if not info['ok']:
        sys.stderr.write('REFUSED: ' + info['why'] + '\n')
        sys.exit(3)
    try:
        out, rep = remux(path, info)
    except NotRemuxable as ex:
        sys.stderr.write(f'REFUSED: {ex}\n')
        sys.exit(3)
    sys.stderr.write(note_line(rep, tool))
    return out, rep


def skip_list_refusal(path):
    """muxjoin.py --keep/--skip on a container it cannot rewrite in place: the message, or None (MP4/MOV, read as today)"""
    info = probe(path)
    if info is None:
        return None
    b = os.path.basename(path)
    return (f'the input is {info["container"]} (libavformat format "{info["format"]}"), not MP4/MOV: a skip list keeps '
            'IN\'s mdat unchanged and rewrites only its moov, so it needs an MP4 or MOV input, and a remux would change '
            f'every byte. Two steps: ffmpeg -i {b} -c copy IN.mp4, then muxjoin.py IN.mp4 OUT.mp4 with the same '
            '--keep/--skip (the list is then IN.mp4\'s). --ranges is the other way to make a cut (pcmcut.py IN A1 OUT '
            '--ranges=A1-B1,...: it remuxes the input itself and writes a new stream instead of a skip list)')


def with_field(fn, key, value):
    """T6: run fn with stdout held; the last line, when it is a JSON object, gains key (the remux report)"""
    import contextlib, io, json
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = fn()
    finally:
        lines = buf.getvalue().rstrip('\n').split('\n') if buf.getvalue() else []
        try:
            j = json.loads(lines[-1])
            if isinstance(j, dict):
                j[key] = value; lines[-1] = json.dumps(j)
        except (ValueError, IndexError):
            pass
        if lines: sys.stdout.write('\n'.join(lines) + '\n')
        sys.stdout.flush()
    return rc
