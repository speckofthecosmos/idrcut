#!/usr/bin/env python3
"""Extract the H.264 CABAC tables from the ITU-T H.264 specification PDF.

Usage:  python3 -I gen_cabac_tables.py SPEC.pdf [OUT.json]

Tables read: 9-12..9-33 (m, n per ctxIdx for I slices and cabac_init_idc 0, 1, 2),
9-44 (rangeTabLPS), 9-45 (transIdxLPS, transIdxMPS).

Tool: `pdftotext -bbox` from poppler (tested with poppler 26.11.0; Homebrew:
`brew install poppler`). No Python packages needed (standard library only).
Words come out with page coordinates and each word is assigned to its table cell by
position, so a number the typesetter wrapped over two lines (for example "-4" above
"6" for -46 in Table 9-14) is rejoined by column. No value is typed in by hand; any
irregularity (wrong token count, a ctxIdx missing or defined twice) is an error.
"""
import json, re, subprocess, sys

KINDS = ["I", "0", "1", "2"]
ANOMALIES = []  # places where the printed spec breaks its own pattern (reported, never silent)


def read_pages(pdf):
    out = subprocess.run(["pdftotext", "-bbox", pdf, "-"], check=True, timeout=300,
                         capture_output=True, text=True, encoding="utf-8").stdout
    pages = []
    for chunk in out.split("<page ")[1:]:
        pages.append([(*map(float, m.groups()[:4]), m.group(5).replace("−", "-"))
                      for m in re.finditer(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', chunk)])
    return pages


def titles(words):
    """[(table number, y, title words)] for real table captions on a page (not the contents list)."""
    if any(w[4].startswith("....") for w in words):
        return []
    res = []
    for i, w in enumerate(words[:-3]):
        m = re.fullmatch(r"9-(\d+)", words[i + 1][4]) if w[4] == "Table" else None
        if m and words[i + 2][4] == "–" and words[i + 3][4] in ("Values", "Specification", "State"):
            res.append((int(m.group(1)), w[1], [x[4] for x in words if abs(x[1] - w[1]) < 4 and x[0] >= w[0]]))
    return res


def rows(words, tol=3.0):
    """Group words into visual rows by vertical centre; each row sorted by x."""
    out = []
    for w in sorted(words, key=lambda w: w[1] + w[3]):
        c = (w[1] + w[3]) / 2
        if out and abs(out[-1][0] - c) < tol:
            out[-1][1].append(w)
        else:
            out.append([c, [w]])
    return [(c, sorted(r)) for c, r in out]


def is_num(t):
    return re.fullmatch(r"-?\d+", t) is not None


def val(t):
    return None if t == "na" else int(t)


def put(init, kind, ctx, cell):
    if ctx in init[kind]:
        raise ValueError("ctxIdx %d kind %s defined twice" % (ctx, kind))
    init[kind][ctx] = cell


def vertical(region, lo, hi, init):
    """Tables 9-18..9-33: one text row per one or two ctxIdx, 9 tokens each: ctxIdx, (m, n) x 4 kinds."""
    for _, r in rows(region):
        toks = [w[4] for w in r]
        if not all(is_num(t) or t == "na" for t in toks):
            continue
        if len(toks) == 1 or (len(toks) <= 6 and all(t in ("0", "1", "2") for t in toks)):
            continue  # page number, or the header digits "0 1 2"
        if len(toks) not in (9, 18):
            raise ValueError("unexpected token row %r" % toks)
        for k in range(0, len(toks), 9):
            ctx, v = int(toks[k]), [val(t) for t in toks[k + 1:k + 9]]
            if k:  # right-hand half: ctxIdx is the left one plus half the table (rounded up)
                want = int(toks[0]) + (hi - lo + 2) // 2
                if ctx != want:
                    ANOMALIES.append("table range %d..%d: printed ctxIdx %d beside %s, expected %d; used %d"
                                     % (lo, hi, ctx, toks[0], want, want))
                    ctx = want
            if not lo <= ctx <= hi:
                raise ValueError("ctxIdx %d outside table range %d..%d" % (ctx, lo, hi))
            for j, kind in enumerate(KINDS):
                put(init, kind, ctx, None if None in v[2 * j:2 * j + 2] else v[2 * j:2 * j + 2])


def horizontal(region, init):
    """Tables 9-12..9-17: ctxIdx across the top, rows m and n, optionally one pair of rows per kind."""
    hdr = None
    for _, r in rows(region):
        t = [w[4] for w in r]
        if len(t) >= 6 and all(x.isdigit() for x in t) and [int(x) for x in t] == sorted(set(map(int, t))):
            hdr = r
            break
    if hdr is None:
        raise ValueError("no ctxIdx header row")
    hy = (hdr[0][1] + hdr[0][3]) / 2
    cols = [((w[0] + w[2]) / 2, int(w[4])) for w in hdr]
    left = cols[0][0] - (cols[1][0] - cols[0][0]) / 2  # data starts right of the row labels
    body = [w for w in region if (w[1] + w[3]) / 2 > hy + 3]
    labels = sorted((w for w in body if w[0] < left and w[4] in ("m", "n")), key=lambda w: w[1])
    kinds = [w for w in body if w[0] < left - 40 and w[4] in KINDS]
    # Each data word goes to its nearest ctxIdx column and nearest m/n label; pieces of a
    # wrapped number share a column and are joined top to bottom.
    cells = {}
    for w in body:
        if w[0] < left:
            continue
        cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
        ci = min(range(len(cols)), key=lambda i: abs(cols[i][0] - cx))
        if abs(cols[ci][0] - cx) > 8:
            raise ValueError("word %r not under a ctxIdx column" % (w,))
        li = min(range(len(labels)), key=lambda i: abs((labels[i][1] + labels[i][3]) / 2 - cy))
        cells.setdefault((li, ci), []).append((cy, w[4]))
    for li, m in enumerate(labels):
        if m[4] != "m":
            continue
        # kind: the kind label on this row; no kind labels at all means the one m,n pair applies to every kind
        kind_list = [min(kinds, key=lambda k: abs(k[1] - m[1]))[4]] if kinds else KINDS
        for ci, (_, ctx) in enumerate(cols):
            pair = ["".join(t for _, t in sorted(cells.get((i, ci), []))) for i in (li, li + 1)]
            cell = None if "" in pair or "na" in pair else [int(p) for p in pair]
            for k in kind_list:
                put(init, k, ctx, cell)


def main():
    pdf = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else "cabac_tables.json"
    init = {k: {} for k in KINDS}
    t44 = t45 = None
    for words in read_pages(pdf):
        ts = titles(words)
        for i, (n, y, tw) in enumerate(ts):
            end = ts[i + 1][1] if i + 1 < len(ts) else 1e9
            region = [w for w in words if y + 5 < w[1] < end - 5 and w[1] < 795]  # 795: above the page footer
            nums = [int(x) for x in tw if x.isdigit()]
            if 12 <= n <= 17:
                horizontal(region, init)
            elif 18 <= n <= 33:
                vertical(region, min(nums), max(nums), init)
            elif n == 44:
                t44 = region
            elif n == 45:
                t45 = region
    lps = {}  # Table 9-44: pStateIdx, 4 values, then the same again for the right-hand half
    for _, r in rows(t44):
        t = [w[4] for w in r]
        if len(t) == 10 and all(x.isdigit() for x in t):
            for k in (0, 5):
                lps[int(t[k])] = [int(x) for x in t[k + 1:k + 5]]
    assert sorted(lps) == list(range(64)), "Table 9-44 incomplete"
    tl, tm, cur = {}, {}, None  # Table 9-45: blocks of pStateIdx / transIdxLPS / transIdxMPS rows
    for _, r in rows(t45):
        t = [w[4] for w in r]
        if t[0] == "pStateIdx":
            cur = [int(x) for x in t[1:]]
        elif t[0] in ("transIdxLPS", "transIdxMPS"):
            assert len(t) == 17 and cur and len(cur) == 16
            (tl if t[0] == "transIdxLPS" else tm).update(zip(cur, (int(x) for x in t[1:])))
    assert sorted(tl) == sorted(tm) == list(range(64)), "Table 9-45 incomplete"
    # Every ctxIdx except 276 (end_of_slice_flag / I_PCM bin, no table entry) must appear once per kind;
    # for I slices ctxIdx 11-53 are P/B only and have no I row in Tables 9-13 to 9-15.
    for k in KINDS:
        missing = [c for c in range(1024) if c != 276 and c not in init[k] and not (k == "I" and 11 <= c <= 53)]
        if missing:
            raise ValueError("kind %s: ctxIdx not found in any table: %s" % (k, missing[:20]))
    result = {
        "source": pdf.rsplit("/", 1)[-1] + ": ITU-T H.264, Tables 9-12 to 9-33 (m, n), 9-44 (rangeTabLPS), 9-45 (transIdxLPS, transIdxMPS)",
        "notes": "null = 'na' in the spec, or ctxIdx 276 (no table entry), or ctxIdx 11-53 for I slices (Tables 9-13 to 9-15 "
                 "give no I row). Tables 9-12 and 9-17 have one m,n row for all slice kinds, so those ctxIdx hold the "
                 "same pair under I, 0, 1 and 2.",
        "anomalies": ANOMALIES,
        "rangeTabLPS": [lps[p] for p in range(64)],
        "transIdxLPS": [tl[p] for p in range(64)],
        "transIdxMPS": [tm[p] for p in range(64)],
        "init": {k: [init[k].get(c) for c in range(1024)] for k in KINDS},
    }
    with open(out, "w") as f:
        json.dump(result, f, separators=(",", ":"))
        f.write("\n")
    print("anomalies:", ANOMALIES or "none")
    for k in KINDS:
        d = result["init"][k]
        print("kind %s: %d defined, %d null" % (k, sum(c is not None for c in d), sum(c is None for c in d)))


main()
