#!/usr/bin/env python3
"""Arm's official PDF manuals for arm-ref: fetch the latest, index page anchors, extract FEAT_ definitions.

    python3 pdfs.py            # fetch new versions if any, then (re)index
    python3 pdfs.py --index    # only re-index

PDFs go to $ARMREF_PDF_DIR (default ./pdfs) and are served next to the site at /pdf/. Writes
pdf/index.json for build.py: documents, page numbers of the named destinations we link to (registers,
fields, instructions), and the FEAT_ definitions from the Arm ARM. Needs poppler (pdfinfo, pdftotext) on
PATH, or set $POPPLER_IMAGE to a docker image that has them. Arm's PDFs are under Arm's proprietary
notice: download them for your own use only, never redistribute or publish them.
"""
import json, os, re, shutil, subprocess, sys, urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.abspath(os.environ.get("ARMREF_PDF_DIR") or os.path.join(ROOT, "pdfs"))
OUT = os.path.join(ROOT, "pdf")
DOCS = [  # (document id, short label, group)
    ("ddi0487", "Arm ARM", "Architecture"),
    ("ddi0601", "Registers", "Architecture"),
    ("ddi0602", "A64 ISA", "Architecture"),
    ("ddi0597", "A32/T32 ISA", "Architecture"),
    ("102105", "Arm ARM known issues", "Architecture"),
    ("ihi0069", "GIC v3/v4", "Interrupts & memory system"),
    ("ihi0070", "SMMU v3", "Interrupts & memory system"),
    ("ddi0598", "MPAM", "Interrupts & memory system"),
    ("den0129", "RME system architecture", "Interrupts & memory system"),
    ("ihi0022", "AMBA AXI", "Buses (AMBA)"),
    ("ihi0050", "AMBA CHI", "Buses (AMBA)"),
    ("ihi0024", "AMBA APB", "Buses (AMBA)"),
    ("ihi0033", "AMBA AHB", "Buses (AMBA)"),
    ("den0022", "PSCI", "Firmware & platform"),
    ("den0028", "SMCCC", "Firmware & platform"),
    ("den0094", "BSA", "Firmware & platform"),
    ("den0029", "SBSA", "Firmware & platform"),
    ("ihi0074", "ADIv6", "Debug & trace"),
    ("ihi0029", "CoreSight v3", "Debug & trace"),
    ("ihi0064", "ETMv4", "Debug & trace"),
]
API = "https://documentation-service.arm.com/documentation/{}/latest"


def poppler(*args):
    """Run a poppler tool (pdfinfo/pdftotext) locally, or in $POPPLER_IMAGE with the same paths mounted."""
    if shutil.which(args[0]) or not os.environ.get("POPPLER_IMAGE"):
        cmd = list(args)
    else:
        cmd = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{LIB}:{LIB}:ro",
               "-v", f"{OUT}:{OUT}", os.environ["POPPLER_IMAGE"], *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace").stdout
    except FileNotFoundError:
        print(f"{args[0]} not found: install poppler-utils (or set POPPLER_IMAGE); skipping PDF page links")
        return ""


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|]+', "-", s).strip()


def fetch():
    os.makedirs(LIB, exist_ok=True)
    for doc, _, _ in DOCS:
        try:
            with urllib.request.urlopen(API.format(doc), timeout=30) as r:
                meta = json.load(r)
        except Exception as e:
            print(f"{doc}: metadata failed ({e}); keeping what we have")
            continue
        pdfs = [x for x in meta.get("_links", {}).get("resources", []) if x.get("extension") == "pdf"]
        if not pdfs:
            continue
        label, title = meta.get("versionLabel", ""), meta.get("title", "")
        name = safe_name(f"{doc.upper()} {label} {title}") + ".pdf"
        dest = os.path.join(LIB, name)
        if os.path.exists(dest):
            continue
        url = pdfs[0]["href"]
        print(f"{doc}: downloading {label} -> {name}")
        try:
            urllib.request.urlretrieve(url, dest + ".part")
            with open(dest + ".part", "rb") as f:
                if f.read(5) != b"%PDF-":
                    raise ValueError("not a PDF")
            os.replace(dest + ".part", dest)
        except Exception as e:
            print(f"{doc}: download failed ({e})")
            if os.path.exists(dest + ".part"):
                os.remove(dest + ".part")
            continue
        for old in os.listdir(LIB):              # drop older versions of the same document
            if old != name and old.lower().startswith(doc.lower() + " ") and old.endswith(".pdf"):
                os.remove(os.path.join(LIB, old))
                print(f"{doc}: removed old {old}")


def current_files():
    files = {}
    for doc, label, _ in DOCS:
        for f in sorted(os.listdir(LIB)) if os.path.isdir(LIB) else []:
            if f.lower().startswith(doc.lower() + " ") and f.endswith(".pdf"):
                files[doc] = f
    return files


def dests(fname):
    """{destination name: page} via pdfinfo -dests (cached next to index.json)."""
    cache = os.path.join(OUT, fname[:-4] + ".dests")
    if not os.path.exists(cache) or os.path.getmtime(cache) < os.path.getmtime(os.path.join(LIB, fname)):
        open(cache, "w").write(poppler("pdfinfo", "-dests", os.path.join(LIB, fname)))
    out = {}
    for line in open(cache, errors="replace"):
        m = re.match(r'\s*(\d+)\s+\[.*\]\s+"(.*)"\s*$', line)
        if m:
            out.setdefault(m.group(2), int(m.group(1)))
    return out


def features(fname):
    """FEAT_X definitions ("FEAT_X, Name" + text) from the Arm ARM's chapter A2."""
    txt = os.path.join(OUT, fname[:-4] + ".a2.txt")
    if not os.path.exists(txt) or os.path.getmtime(txt) < os.path.getmtime(os.path.join(LIB, fname)):
        poppler("pdftotext", "-layout", "-f", "1", "-l", "450", os.path.join(LIB, fname), txt)
    if not os.path.exists(txt):
        return {}
    pages = open(txt, errors="replace").read().split("\f")
    from collections import Counter
    freq = Counter(ln.strip() for pg in pages for ln in set(pg.splitlines()) if ln.strip())
    lines = []                                   # (page, text) without running headers/footers
    for i, pg in enumerate(pages, 1):
        for ln in pg.splitlines():
            s = ln.strip()
            if re.match(r"^(ARM DDI 0487|[A-Z]\.[a-z]\s+Non-Confidential|Copyright ©)", s) or re.search(r"\b[A-Z]\d+-\d+$", s) and "Copyright" in s:
                continue
            if re.match(r"^[A-Z]\.[a-z]\b", s) and "Non-Confidential" in s:
                continue
            if s and freq[s] > 12 and not s.startswith(("FEAT_", "•")):   # running page headers
                continue
            lines.append((i, ln.rstrip()))
    out, cur = {}, None
    for page, ln in lines:
        m = re.match(r"^\s*(FEAT_[A-Za-z0-9_]+), (.+)$", ln)
        heading = re.match(r"^\s*(A\d+(\.\d+)+|Chapter A\d+)\s+\S", ln)
        if m:
            name = m.group(1)
            cur = {"page": page, "title": m.group(2).strip(), "text": []} if name not in out else None
            if cur:
                out[name] = cur
            continue
        if heading:
            cur = None
            continue
        if cur is not None and len(cur["text"]) < 60:
            cur["text"].append(ln.strip())
    for v in out.values():                       # lines -> paragraphs / bullets
        paras, buf = [], []
        for ln in v["text"] + [""]:
            if not ln:
                if buf:
                    paras.append(" ".join(buf))
                    buf = []
            elif ln.startswith("•"):
                if buf:
                    paras.append(" ".join(buf))
                buf = [ln]
            else:
                buf.append(ln)
        v["text"] = [p for p in paras if p]
    return out


def index():
    os.makedirs(OUT, exist_ok=True)
    files = current_files()
    idx = {"docs": [], "pages": {}, "features": {}}
    for doc, label, group in DOCS:
        f = files.get(doc)
        if not f:
            continue
        idx["docs"].append({"doc": doc, "label": label, "group": group, "file": f, "size": os.path.getsize(os.path.join(LIB, f))})
        if doc in ("ddi0601", "ddi0602", "ddi0487", "ddi0597"):
            d = dests(f)
            keep = {}
            for k, p in d.items():
                if doc == "ddi0601" and re.match(r"^(AArch64|AArch32|ext|[a-z0-9_]+)[-.]", k) and not k.startswith(("page.", "section", "table", "figure", "lstnumber", "lstlisting", "Item.", "chapter")):
                    keep[k] = p
                elif doc in ("ddi0602", "ddi0597") and re.match(r"^[a-z0-9_]+(-[A-Za-z0-9_]+)?$", k):
                    keep[k] = p
                elif doc == "ddi0487" and k.startswith(("reg:", "isa:")):
                    base = k.rsplit(".", 1)[0]
                    keep[base] = min(p, keep.get(base, p))
            idx["pages"][doc] = keep
        if doc == "ddi0487":
            idx["features"] = features(f)
    with open(os.path.join(OUT, "index.json"), "w") as fh:
        json.dump(idx, fh)
    print(f"pdf index: {len(idx['docs'])} documents, {sum(len(v) for v in idx['pages'].values())} anchors, {len(idx['features'])} feature definitions")


if __name__ == "__main__":
    if "--index" not in sys.argv and os.environ.get("ARMREF_FETCH_PDFS", "1") != "0":
        fetch()
    index()
