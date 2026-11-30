#!/usr/bin/env python3
"""Build a static, offline AArch64 reference from Arm's AARCHMRS JSON (BSD-3).

    python3 build.py [--data data] [--out site]

Reads data/Instructions.json, Registers.json, Features.json (see data/docs for the schema)
and writes a static site: index, one page per A64 operation / alias / register / feature,
a precomputed search index (search-index.js) and decoder table (decode-data.js).
Standard library only.
"""
import argparse, html, json, os, re, shutil, subprocess, sys, time
from collections import defaultdict

ROOT = os.path.dirname(os.path.abspath(__file__))
esc = lambda s: html.escape("" if s is None else str(s), quote=True)

# ---------------------------------------------------------------- generic helpers

def strip_q(v):
    """AARCHMRS bit strings are quoted: "'01x'" -> "01x"."""
    if not isinstance(v, str):
        return ""
    return v[1:-1] if len(v) >= 2 and v[0] == v[-1] == "'" else v


def walk(o, fn):
    """Call fn on every dict in a JSON tree."""
    stack = [o]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            fn(x)
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)


def ast(o, link=None, prec=0):
    """Render an AST / Values / Types node as readable text (HTML-escaped).
    link(name) may return an href for identifiers (features, registers)."""
    if o is None:
        return ""
    if isinstance(o, (str, int, float, bool)):
        return esc(o)
    if isinstance(o, list):
        return ", ".join(ast(x, link) for x in o)
    t = o.get("_type", "")
    if t == "AST.Bool":
        return "TRUE" if o.get("value") else "FALSE"
    if t in ("AST.Integer", "AST.Real"):
        return esc(o.get("value"))
    if t == "AST.Identifier":
        v = str(o.get("value"))
        h = link(v) if link else None
        return f'<a href="{h}">{esc(v)}</a>' if h else esc(v)
    if t in ("Values.Value",):
        return esc(o.get("value"))
    if t == "Types.Field":
        v = o.get("value") or {}
        name = v.get("name") or ""
        s = esc(name) + ("." + esc(v["field"]) if v.get("field") else "")
        h = link(name, v.get("state")) if link and name else None
        return f'<a href="{h}">{s}</a>' if h else s
    if t in ("Types.RegisterType", "Types.String"):
        return esc(o.get("value"))
    if t == "AST.BinaryOp":
        op = o.get("op")
        def side(x):
            same = isinstance(x, dict) and x.get("_type") == "AST.BinaryOp" and x.get("op") == op and op in ("&&", "||", "+", "*")
            return ast(x, link, 0 if same else 1)
        inner = f'{side(o.get("left"))} {esc(op)} {side(o.get("right"))}'
        return f"({inner})" if prec else inner
    if t == "AST.UnaryOp":
        return f'{esc(o.get("op"))}{ast(o.get("expr"), link, 1)}'
    if t == "AST.Function":
        params = o.get("parameters") or []
        ps = "{" + ", ".join(ast(a, link) for a in params) + "}" if params else ""
        args = o.get("arguments") or []
        if "Trap" in (o.get("name") or ""):
            args = [dict(a, value=hex(a["value"])) if isinstance(a, dict) and a.get("_type") == "AST.Integer" and isinstance(a.get("value"), int) else a for a in args]
        return f'{esc(o.get("name"))}{ps}({", ".join(ast(a, link) for a in args)})'
    if t == "AST.Assignment":
        return f'{ast(o.get("var"), link)} = {ast(o.get("val"), link)}'
    if t == "AST.Return":
        return f'return {ast(o.get("val"), link)}'
    if t == "AST.Set":
        return "{" + ", ".join(ast(a, link) for a in o.get("values") or []) + "}"
    if t == "AST.Concat":
        return "[" + ", ".join(ast(a, link) for a in o.get("values") or []) + "]"
    if t == "AST.Tuple":
        return "(" + ", ".join(ast(a, link) for a in o.get("values") or []) + ")"
    if t == "AST.DotAtom":
        return ".".join(ast(a, link) for a in o.get("values") or [])
    if t == "AST.SquareOp":
        return f'{ast(o.get("var"), link)}[{", ".join(ast(a, link) for a in o.get("arguments") or [])}]'
    if t == "AST.Slice":
        return f'{ast(o.get("left"), link)}:{ast(o.get("right"), link)}'
    if t == "AST.TypeAnnotation":
        return ast(o.get("var"), link)
    return esc(t or "?")


def access_code(node, link, ind=0):
    """Render an Accessors.Permission.SystemAccess tree as the if/elsif pseudocode Arm prints."""
    pad = "    " * ind
    if isinstance(node, dict) and node.get("_type") == "Accessors.Permission.SystemAccess":
        node = node.get("access")
    if isinstance(node, list):
        lines, first = [], True
        for br in node:
            c, body = br.get("condition"), br.get("access")
            if is_true(c):
                if first:
                    lines.append(access_code(body, link, ind))
                    return "\n".join(lines)
                lines.append(f"{pad}else")
            else:
                lines.append(f"{pad}{'if' if first else 'elsif'} {ast(c, link)} then")
            lines.append(access_code(body, link, ind + 1))
            first = False
            if is_true(c):
                break
        lines.append(f"{pad}end;")
        return "\n".join(lines)
    if isinstance(node, dict):
        return f"{pad}{ast(node, link)};"
    return pad + esc(node)


def is_true(c):
    return c is None or (isinstance(c, dict) and c.get("_type") == "AST.Bool" and c.get("value") is True)


def feats_in(o):
    out = set()
    def f(d):
        if d.get("_type") == "AST.Identifier" and isinstance(d.get("value"), str) and d["value"].startswith("FEAT_"):
            out.add(d["value"])
    walk(o, f)
    return out


VER_RE = re.compile(r"^v(\d+|FAT)Ap(\d+)$")


def ver_key(v):
    m = VER_RE.match(v or "")
    if not m:
        return None
    major = 99 if m.group(1) == "FAT" else int(m.group(1))
    return (major, int(m.group(2)))


def ver_name(v):
    m = VER_RE.match(v)
    return "a future version (not yet numbered)" if m.group(1) == "FAT" else f"Armv{m.group(1)}.{m.group(2)}"


def conj_idents(o):
    """Identifiers of an && chain, or None if it's anything else."""
    if not isinstance(o, dict):
        return None
    if o.get("_type") == "AST.Identifier":
        return [o.get("value")]
    if o.get("_type") == "AST.BinaryOp" and o.get("op") == "&&":
        l, r = conj_idents(o.get("left")), conj_idents(o.get("right"))
        return l + r if l is not None and r is not None else None
    return None


def feature_versions(features):
    """name -> {"optional": ver, "mandatory": [(ver, [conditions])]} from the ==> constraints."""
    out = defaultdict(lambda: {"optional": None, "mandatory": []})
    for p in features.values():
        for c in p.get("constraints") or []:
            if not (isinstance(c, dict) and c.get("op") == "==>"):
                continue
            left, right = conj_idents(c.get("left")), conj_idents(c.get("right"))
            # FEAT_X ==> vNApM : allowed from that version
            if left and len(left) == 1 and left[0].startswith("FEAT_") and right and len(right) == 1 and ver_key(right[0]):
                o = out[left[0]]
                if o["optional"] is None or ver_key(right[0]) > ver_key(o["optional"]):
                    o["optional"] = right[0]
            # vNApM [&& FEAT_a ...] ==> FEAT_X [&& FEAT_Y ...] : mandatory from that version (maybe conditionally)
            if left and right:
                vers = [x for x in left if ver_key(x)]
                if len(vers) == 1:
                    conds = [x for x in left if not ver_key(x)]
                    for f in right:
                        if f.startswith("FEAT_"):
                            out[f]["mandatory"].append((vers[0], conds))
    return out


def detections(p):
    """(register field Types.Field values, rendered-rule source) for FEAT_X <=> <expr over a field>."""
    found = []
    for c in p.get("constraints") or []:
        stack = [c]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                if x.get("_type") == "AST.BinaryOp" and x.get("op") == "<=>":
                    sides = [x.get("left"), x.get("right")]
                    for a, b in (sides, sides[::-1]):
                        if isinstance(a, dict) and a.get("_type") == "AST.Identifier" and a.get("value") == p.get("name"):
                            fields = []
                            walk(b, lambda d: fields.append(d.get("value") or {}) if d.get("_type") == "Types.Field" else None)
                            if fields:
                                found.append((fields, b))
                stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
    return found


def popcount(x):
    return bin(x).count("1")

# ---------------------------------------------------------------- page chrome

CSS = r"""
:root{--bg:#fbfbfa;--fg:#1d1d1f;--muted:#6b6b70;--line:#dcdcde;--soft:#f0f0f2;--acc:#2f5fd0;--fix:#e9eefb;--res:#f4f4f5;--hit:#fff3c4;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,"DejaVu Sans Mono","Liberation Mono",monospace;
--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#121316;--fg:#e6e6e9;--muted:#9a9aa2;--line:#2c2e34;--soft:#1b1d22;--acc:#8fb0ff;--fix:#1d2740;--res:#1a1b1f;--hit:#3a3412}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 var(--sans)}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
code,.mono,pre{font-family:var(--mono);font-size:13px}
header{position:sticky;top:0;z-index:10;background:var(--bg);border-bottom:1px solid var(--line)}
.bar{max-width:1200px;margin:0 auto;padding:8px 16px;display:flex;gap:12px;align-items:center}
.brand{font:700 15px var(--mono);color:var(--fg);white-space:nowrap}
.sbox{position:relative;flex:1;max-width:640px}
#q{width:100%;font:14px var(--mono);padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--soft);color:var(--fg);outline:none}
#q:focus{border-color:var(--acc)}
#res{position:absolute;left:0;right:0;top:100%;margin-top:4px;background:var(--bg);border:1px solid var(--line);border-radius:6px;max-height:70vh;overflow:auto;display:none;box-shadow:0 10px 30px rgba(0,0,0,.18)}
#res a{display:flex;gap:10px;align-items:baseline;padding:5px 10px;color:var(--fg);text-decoration:none;border-bottom:1px solid var(--soft)}
#res a.sel{background:var(--hit)}
#res .k{font:700 10px var(--mono);text-transform:uppercase;color:var(--muted);width:34px;flex:none}
#res .n{font:600 13px var(--mono);white-space:nowrap}
#res .s{color:var(--muted);font:12px var(--mono);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#res .t{font-size:11px;color:var(--muted);padding:4px 10px}
nav.links a{margin-left:10px;white-space:nowrap}
main{max-width:1200px;margin:0 auto;padding:16px}
h1{font:700 22px var(--mono);margin:6px 0 4px}h2{font:700 16px var(--sans);margin:26px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}
h3{font:600 14px var(--mono);margin:18px 0 6px}
.sub{color:var(--muted);font-size:13px}
.pill{display:inline-block;font:12px var(--mono);padding:1px 7px;border:1px solid var(--line);border-radius:999px;margin:2px 4px 2px 0;background:var(--soft)}
table{border-collapse:collapse}
.kv td,.kv th{padding:3px 12px 3px 0;text-align:left;vertical-align:top}.kv th{color:var(--muted);font-weight:500}
.tbl{width:100%}.tbl th,.tbl td{border-bottom:1px solid var(--line);padding:4px 8px;text-align:left;vertical-align:top}.tbl th{font-weight:600;color:var(--muted);font-size:12px}
.enc{border-collapse:collapse;font:12px var(--mono);table-layout:fixed;width:100%;max-width:1100px;margin:6px 0}
.encw{overflow-x:auto;-webkit-overflow-scrolling:touch}.enc{min-width:700px}
.enc td{border:1px solid var(--line);text-align:center;padding:2px 0;overflow:hidden;white-space:nowrap}
.enc tr.bn td{border:0;color:var(--muted);font-size:10px}
.enc td.fx{background:var(--fix);font-weight:700}
.enc td.sb{color:var(--muted)}
.enc td.nm{font-weight:600}
.enc td.rs{background:var(--res);color:var(--muted)}
.enc td a{color:inherit;display:block}
.syntax{font:13px var(--mono);background:var(--soft);border:1px solid var(--line);border-radius:6px;padding:6px 10px;margin:6px 0;overflow-x:auto;white-space:pre}
.cols{columns:4 220px;column-gap:20px;font:12.5px/1.6 var(--mono)}.cols a{display:block;break-inside:avoid;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cols .op{color:var(--muted);font-size:11px}
:target{background:var(--hit)}
details>summary{cursor:pointer}
.card{border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin:12px 0}
.prose{max-width:900px}.prose p{margin:6px 0}.prose ul,.prose ol{margin:4px 0 8px;padding-left:22px}
.adw{font-variant:small-caps;letter-spacing:.02em}
.note{border-left:3px solid var(--line);padding:2px 10px;margin:8px 0;color:var(--muted)}
.xt td{border:1px solid var(--line);padding:3px 6px}
.lead{font-size:15px;margin:8px 0 4px}
td .prose p:first-child{margin-top:0}
footer{max-width:1200px;margin:30px auto;padding:12px 16px;border-top:1px solid var(--line);color:var(--muted);font-size:12px}
.dec input{font:16px var(--mono);padding:8px 10px;width:220px;border:1px solid var(--line);border-radius:6px;background:var(--soft);color:var(--fg)}
.kbd{font:11px var(--mono);border:1px solid var(--line);border-radius:4px;padding:0 5px;color:var(--muted)}
@media (max-width:700px){.brand{display:none}.cols{columns:2 150px}nav.links{display:none}}
"""

SEARCH_JS = r"""
// Instant search over search-index.js (prefix, then substring, then fuzzy subsequence). "/" focuses; arrows + Enter.
(function(){
  var R=document.documentElement.getAttribute('data-root')||'';
  var q=document.getElementById('q'),box=document.getElementById('res');if(!q||!window.ARMREF_INDEX)return;
  var E=window.ARMREF_INDEX.e, K=window.ARMREF_INDEX.k, N=E.length, low=new Array(N), sec=new Array(N);
  for(var i=0;i<N;i++){low[i]=E[i][1].toLowerCase();sec[i]=(E[i][2]||'').toLowerCase();}
  var sel=0,cur=[];
  function fuzzy(s,p){var j=0,gaps=0,last=-1;for(var i=0;i<s.length&&j<p.length;i++){if(s.charCodeAt(i)===p.charCodeAt(j)){if(last>=0)gaps+=i-last-1;last=i;j++;}}return j===p.length?gaps:-1;}
  function search(p){
    p=p.trim().toLowerCase();if(!p)return[];
    var t0=performance.now(),out=[],seen=new Uint8Array(N),i,s;
    for(i=0;i<N;i++){s=low[i];if(s===p){out.push([0,i]);seen[i]=1;}}
    for(i=0;i<N;i++){if(seen[i])continue;s=low[i];if(s.lastIndexOf(p,0)===0){out.push([1+s.length/1000,i]);seen[i]=1;}}
    if(out.length<200)for(i=0;i<N;i++){if(seen[i])continue;s=low[i];var k=s.indexOf(p);if(k>=0){out.push([2+k/100+s.length/1000,i]);seen[i]=1;}else if(sec[i].indexOf(p)>=0){out.push([3+sec[i].length/10000,i]);seen[i]=1;}}
    if(out.length<40&&p.length>1)for(i=0;i<N;i++){if(seen[i])continue;var g=fuzzy(low[i],p);if(g>=0&&g<12){out.push([4+g/10+low[i].length/1000,i]);seen[i]=1;}}
    out.sort(function(a,b){return a[0]-b[0]||E[a[1]][0]-E[b[1]][0];});
    window.__armSearchMs=performance.now()-t0;
    return out.slice(0,60);
  }
  function render(){
    var r=search(q.value);cur=r;sel=0;
    if(!q.value.trim()){box.style.display='none';return;}
    var h=r.length?'':'<div class="t">no matches</div>';
    for(var i=0;i<r.length;i++){var e=E[r[i][1]];
      h+='<a href="'+R+e[3]+'"'+(i===0?' class="sel"':'')+'><span class="k">'+K[e[0]]+'</span><span class="n">'+esc(e[1])+'</span><span class="s">'+esc(e[2]||'')+'</span></a>';}
    box.innerHTML=h;box.style.display='block';
  }
  function esc(s){return s.replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
  function move(d){var a=box.querySelectorAll('a');if(!a.length)return;a[sel]&&a[sel].classList.remove('sel');sel=(sel+d+a.length)%a.length;a[sel].classList.add('sel');a[sel].scrollIntoView({block:'nearest'});}
  q.addEventListener('input',render);
  q.addEventListener('keydown',function(ev){
    if(ev.key==='ArrowDown'){ev.preventDefault();move(1);}
    else if(ev.key==='ArrowUp'){ev.preventDefault();move(-1);}
    else if(ev.key==='Enter'){var a=box.querySelectorAll('a')[sel];if(a){ev.preventDefault();location.href=a.getAttribute('href');}}
    else if(ev.key==='Escape'){q.value='';render();q.blur();}
  });
  document.addEventListener('keydown',function(ev){
    var t=ev.target.tagName;if(ev.key==='/'&&t!=='INPUT'&&t!=='TEXTAREA'){ev.preventDefault();q.focus();q.select();}
  });
  document.addEventListener('click',function(ev){if(!box.contains(ev.target)&&ev.target!==q)box.style.display='none';});
  q.addEventListener('focus',function(){if(q.value.trim())render();});
  window.armSearch=search;
})();
"""

DECODE_JS = r"""
// Decode a 32-bit A64 word: every encoding whose fixed bits match, most specific first.
(function(){
  var R=document.documentElement.getAttribute('data-root')||'';
  var inp=document.getElementById('hex'),out=document.getElementById('decout');if(!inp||!window.ARMREF_DECODE)return;
  var D=window.ARMREF_DECODE;
  function esc(s){return String(s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
  function run(){
    var s=inp.value.trim().replace(/^0x/i,'').replace(/[\s_]/g,'');
    if(!/^[0-9a-f]{1,8}$/i.test(s)){out.innerHTML=s?'<p class="sub">enter up to 8 hex digits, e.g. 91000420</p>':'';return;}
    var w=parseInt(s,16)>>>0, hits=[];
    for(var i=0;i<D.length;i++){var d=D[i];if(((w&d[0])>>>0)===d[1])hits.push(d);}
    hits.sort(function(a,b){return b[5]-a[5];});
    var bin=w.toString(2);while(bin.length<32)bin='0'+bin;
    var h='<p class="mono">0x'+('00000000'+w.toString(16)).slice(-8)+' = '+bin.replace(/(.{4})/g,'$1 ').trim()+'</p>';
    if(!hits.length)h+='<p>No A64 encoding matches (unallocated).</p>';
    for(var j=0;j<hits.length&&j<12;j++){var d=hits[j],f='';
      for(var k=0;k<d[4].length;k++){var fl=d[4][k],hi=fl[1],lo=fl[2],v=(w>>>lo)&((hi-lo===31)?0xffffffff:((1<<(hi-lo+1))-1));
        var b=(v>>>0).toString(2);while(b.length<hi-lo+1)b='0'+b;f+='<span class="pill">'+esc(fl[0])+'='+b+' ('+(v>>>0)+')</span>';}
      h+='<div class="card"><div><a class="mono" href="'+R+d[3]+'">'+esc(d[2])+'</a> <span class="sub">'+d[5]+' fixed bits</span></div><div class="syntax">'+esc(d[6])+'</div>'+f+'</div>';}
    if(hits.length>12)h+='<p class="sub">'+(hits.length-12)+' more, less specific</p>';
    out.innerHTML=h;
  }
  inp.addEventListener('input',run);run();
})();
"""


class Site:
    def __init__(self, out, release, meta):
        self.out, self.release, self.meta = out, release, meta
        self.resolve_reg = lambda f, t: None
        self.prose_release = ""

    def page(self, rel, title, body, extra_js=""):
        depth = rel.count("/")
        root = "../" * depth
        if "@@" in body:
            body = re.sub(r"@@REG:([^|@]*)\|([^@]*)@@", lambda m: root + self.resolve_reg(m.group(1), html.unescape(m.group(2))) if self.resolve_reg(m.group(1), html.unescape(m.group(2))) else "#", body)
            body = body.replace("@@ROOT@@", root)
        v = self.meta.get("version", {})
        foot = (f'Built from <b>{esc(self.release)}</b> (ref {esc(v.get("ref"))}, schema {esc(v.get("schema"))}, '
                f'built {time.strftime("%Y-%m-%d")}). Data: Arm AARCHMRS, '
                f'<a href="{root}notice.html">BSD 3-clause</a>. {esc(self.meta.get("license", {}).get("copyright", ""))} '
                f'Private use only.' + (f' Descriptions: Arm XML {esc(self.prose_release)}, © Arm Limited, Arm proprietary notice; private build, do not publish.' if self.prose_release else ''))
        doc = f"""<!doctype html><html lang="en" data-root="{root}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)} · arm-ref</title>
<link rel="stylesheet" href="{root}style.css"><link rel="icon" href="{root}favicon.svg"></head><body>
<header><div class="bar"><a class="brand" href="{root}index.html">arm-ref</a>
<div class="sbox"><input id="q" type="search" placeholder="Search instructions, registers, fields, FEAT_…  ( / )" autocomplete="off" spellcheck="false" autocapitalize="off"><div id="res"></div></div>
<nav class="links"><a href="{root}decode.html">decode</a><a href="{root}index.html#features">features</a><a href="{root}manuals.html">manuals</a></nav></div></header>
<main>{body}</main><footer>{foot}</footer>
<script src="{root}search-index.js"></script><script src="{root}search.js"></script>{extra_js}</body></html>"""
        p = os.path.join(self.out, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(doc)

# ---------------------------------------------------------------- instructions

class Enc:
    """One A64 encoding (an Instruction node) with its inherited 32-bit pattern."""
    __slots__ = ("name", "op", "path", "bits", "names", "sb", "syntax", "cond_feats", "conds", "aliases", "mask", "value", "node")


def build_bits(chain, width=32):
    bits = ["x"] * width        # '0' / '1' / 'x' per bit (index = bit number)
    names = [None] * width
    sb = [None] * width         # should-be bit value
    for node in chain:
        enc = node.get("encoding") or {}
        for v in enc.get("values") or []:
            r = v.get("range") or {}
            st, w = r.get("start"), r.get("width")
            if st is None or w is None:
                continue
            val = strip_q((v.get("value") or {}).get("value"))
            sbm = strip_q((v.get("should_be_mask") or {}).get("value"))
            for i in range(w):
                b = st + w - 1 - i                    # strings are MSB first
                c = val[i] if i < len(val) else "x"
                if v.get("_type") == "Instruction.Encodeset.Field":
                    names[b] = v.get("name")
                elif v.get("_type") == "Instruction.Encodeset.Bits":
                    names[b] = None
                if c in "01":
                    bits[b] = c
                if i < len(sbm) and sbm[i] == "1" and c in "01":
                    sb[b], bits[b] = c, "x"
    return bits, names, sb


def segments(bits, names, sb, hi, lo):
    """Cells for bits hi..lo: named fields span; unnamed fixed bits one cell each."""
    segs = []
    b = hi
    while b >= lo:
        n = names[b]
        e = b
        if n is not None:
            while e - 1 >= lo and names[e - 1] == n:
                e -= 1
        segs.append((b, e, n))
        b = e - 1
    return segs


def enc_table(bits, names, sb, width=32):
    rows = []
    for hi in range(width - 1, -1, -32):
        lo = max(0, hi - 31)
        segs = segments(bits, names, sb, hi, lo)
        n1 = "".join(f"<td>{b}</td>" for b in range(hi, lo - 1, -1))
        r_names, r_bits = [], []
        for (h, l, n) in segs:
            span = h - l + 1
            if n is not None:
                r_names.append(f'<td class="nm" colspan="{span}" title="{esc(n)} [{h}:{l}]">{esc(n)}</td>' if span > 1 or True else "")
            else:
                r_names.append(f'<td colspan="{span}"></td>')
            for b in range(h, l - 1, -1):
                if bits[b] in "01":
                    r_bits.append(f'<td class="fx">{bits[b]}</td>')
                elif sb[b] is not None:
                    r_bits.append(f'<td class="sb" title="should be {sb[b]}">({sb[b]})</td>')
                else:
                    r_bits.append("<td></td>")
        rows.append(f'<tr class="bn">{n1}</tr><tr>{"".join(r_names)}</tr><tr>{"".join(r_bits)}</tr>')
    return f'<div class="encw"><table class="enc"><colgroup>{"<col>" * 32}</colgroup>{"".join(rows)}</table></div>'


def build_instructions(d, feat_href):
    R = d["assembly_rules"]

    def render(syms, depth=0):
        out = ""
        for s in syms or []:
            t = s.get("_type", "")
            if t.endswith("Literal"):
                out += s.get("value", "")
            elif t.endswith("RuleReference"):
                r = R.get(s.get("rule_id"))
                if r is None:
                    out += "<?>"
                elif r.get("display"):
                    out += r["display"]
                elif r["_type"].endswith("Token"):
                    out += (r.get("default") or "").replace("  ", " ")
                elif r["_type"].endswith("Choice"):
                    alts = [render((c or {}).get("symbols"), depth + 1) for c in r.get("choices") or []]
                    nonempty = [a for a in alts if a]
                    if len(nonempty) < len(alts) and nonempty:
                        out += "{" + nonempty[0] + "}"
                    elif alts:
                        out += alts[0]
                elif depth < 8:
                    sy = r.get("symbols")
                    out += render(sy.get("symbols") if isinstance(sy, dict) else sy, depth + 1)
        return out

    a64 = next(s for s in d["instructions"] if s.get("name") == "A64")
    encs, aliases = [], []
    stack = [(a64, [a64])]
    while stack:
        node, chain = stack.pop()
        t = node.get("_type")
        if t == "Instruction.Instruction":
            e = Enc()
            e.node, e.name, e.op = node, node.get("name"), node.get("operation_id")
            e.path = [n.get("name") for n in chain[1:-1]]
            e.bits, e.names, e.sb = build_bits(chain)
            e.syntax = render((node.get("assembly") or {}).get("symbols"))
            e.conds = [n.get("condition") for n in chain if not is_true(n.get("condition"))]
            e.cond_feats = set().union(*[feats_in(c) for c in e.conds]) if e.conds else set()
            m = v = 0
            for b in range(32):
                if e.bits[b] in "01":
                    m |= 1 << b
                    if e.bits[b] == "1":
                        v |= 1 << b
            e.mask, e.value = m, v
            e.aliases = []
            for c in node.get("children") or []:
                if c.get("_type") == "Instruction.InstructionAlias":
                    a = {"name": c.get("name"), "op": c.get("operation_id"), "syntax": render((c.get("assembly") or {}).get("symbols")),
                         "cond": c.get("condition"), "preferred": c.get("preferred"), "of": e}
                    e.aliases.append(a)
                    aliases.append(a)
            encs.append(e)
        for c in node.get("children") or []:
            if c.get("_type") in ("Instruction.InstructionGroup", "Instruction.Instruction"):
                stack.append((c, chain + [c]))
    return encs, aliases


def category(e):
    top = e.path[0] if e.path else ""
    if top == "sve":
        return "SVE"
    if top == "sme":
        return "SME"
    if top == "simd_dp" or any(re.search(r"asisd|asimd|simd|fp", p or "") for p in e.path) or re.search(r"advsimd|_simd|fp", e.op or ""):
        return "SIMD/FP"
    return "Base"


def mnemonic(syntax, fallback):
    m = re.match(r"[A-Za-z0-9]+(?:\.[A-Za-z0-9]+|\.<[a-z]+>)*\.?", syntax or "")
    return m.group(0) if m else fallback

# ---------------------------------------------------------------- registers

STATE_DIR = {"AArch64": "", "AArch32": "aarch32/", "ext": "ext/"}


def safe(name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "", (name or "").replace("<", "").replace(">", "")) or "x"


def field_info(f):
    """(display name, kind, detail dict) for any Fields.* entry."""
    t = f.get("_type", "")
    if t == "Fields.Reserved":
        v = f.get("value")
        return (v if isinstance(v, str) else "RES"), "rs", {}
    if t == "Fields.ConditionalField":
        variants = [(x.get("condition"), x.get("field") or {}) for x in f.get("fields") or []]
        names = []
        for _, vf in variants:
            n = vf.get("name") or vf.get("value") if isinstance(vf.get("value"), str) else vf.get("name")
            if vf.get("_type") == "Fields.Reserved":
                n = vf.get("value") if isinstance(vf.get("value"), str) else "RES"
            if n and n not in names:
                names.append(n)
        if not names and f.get("reservedtype"):
            names = [f["reservedtype"]]
        return (names[0] if names else "?") + ("*" if len(names) > 1 or f.get("reservedtype") else ""), "nm", {"variants": variants, "names": names, "otherwise": f.get("reservedtype")}
    if t == "Fields.ConstantField":
        return f.get("name") or "const", "nm", {"const": f.get("value")}
    return f.get("name") or t.split(".")[-1], ("rs" if t == "Fields.ImplementationDefined" and not f.get("name") else "nm"), {}


def values_html(vals, link):
    if not vals:
        return ""
    items = []
    def one(v):
        t = v.get("_type", "")
        if t == "Values.Value":
            items.append(f'<span class="pill">{esc(v.get("value"))}{(" " + esc(v.get("meaning"))) if v.get("meaning") else ""}</span>')
        elif t == "Values.ConditionalValue":
            items.append(f'<span class="pill">when {ast(v.get("condition"), link)}: {" ".join(esc(x.get("value")) for x in v.get("values") or [] if isinstance(x, dict))}</span>')
        elif t == "Values.ImplementationDefined":
            items.append('<span class="pill">IMPLEMENTATION DEFINED</span>')
        elif t == "Values.Group":
            items.append(f'<span class="pill">{esc(v.get("value"))}</span>')
        elif t == "Values.Link":
            items.append(f'<span class="pill">{esc(v.get("value"))} → {esc(v.get("links"))}</span>')
    for v in (vals.get("values") if isinstance(vals, dict) else vals) or []:
        if isinstance(v, dict):
            one(v)
    return " ".join(items)


def reg_diagram(fs, fid):
    """Bitfield diagram (rows of 32 bits) for one fieldset. Returns (html, total_width, cells)."""
    width = fs.get("width") or 64
    owner = [None] * width
    cells = []
    for idx, f in enumerate(fs.get("values") or []):
        name, kind, _ = field_info(f)
        for r in f.get("rangeset") or []:
            st, w = r.get("start", 0), r.get("width", 0)
            for b in range(st, st + w):
                if 0 <= b < width:
                    owner[b] = (idx, name, kind)
    total = sum(r.get("width", 0) for f in fs.get("values") or [] for r in f.get("rangeset") or [])
    rows = []
    for hi in range(width - 1, -1, -32):
        lo = max(0, hi - 31)
        n1 = "".join(f"<td>{b}</td>" for b in range(hi, lo - 1, -1))
        r2 = []
        b = hi
        while b >= lo:
            o = owner[b]
            e = b
            while e - 1 >= lo and owner[e - 1] == o and o is not None:
                e -= 1
            span = b - e + 1
            if o is None:
                r2.append(f'<td colspan="{span}" class="rs">?</td>')
            else:
                idx, name, kind = o
                anchor = f"{fid}-{idx}"
                r2.append(f'<td colspan="{span}" class="{kind}" title="{esc(name)} [{b}:{e}]"><a href="#{anchor}">{esc(name)}</a></td>')
            b = e - 1
        pad = "" if hi - lo == 31 else "<td colspan='%d' style='border:0'></td>" % (31 - (hi - lo))
        rows.append(f'<tr class="bn">{n1}</tr><tr>{"".join(r2)}{pad}</tr>')
    return f'<div class="encw"><table class="enc"><colgroup>{"<col>" * 32}</colgroup>{"".join(rows)}</table></div>', total, width


ACC_SYNTAX = {
    "A64.MRS": "MRS <Xt>, {r}", "A64.MSRregister": "MSR {r}, <Xt>", "A64.MSRimmediate": "MSR {r}, #<imm>",
    "A64.MRRS": "MRRS <Xt>, <Xt+1>, {r}", "A64.MSRRregister": "MSRR {r}, <Xt>, <Xt+1>",
    "A64.TLBI": "TLBI {r}{{, <Xt>}}", "A64.TLBIP": "TLBIP {r}{{, <Xt>, <Xt+1>}}", "A64.DC": "DC {r}, <Xt>", "A64.AT": "AT {r}, <Xt>",
    "A64.PLBI": "PLBI {r}{{, <Xt>}}", "A64.GIC": "GIC {r}{{, <Xt>}}", "A64.IC": "IC {r}{{, <Xt>}}",
    "A32.MRC": "MRC <coproc>, <opc1>, <Rt>, <CRn>, <CRm>{{, <opc2>}}  ; {r}", "A32.MCR": "MCR <coproc>, <opc1>, <Rt>, <CRn>, <CRm>{{, <opc2>}}  ; {r}",
    "A32.MRRC": "MRRC <coproc>, <opc1>, <Rt>, <Rt2>, <CRm>  ; {r}", "A32.MCRR": "MCRR <coproc>, <opc1>, <Rt>, <Rt2>, <CRm>  ; {r}",
    "A32.VMRS": "VMRS <Rt>, {r}", "A32.VMSR": "VMSR {r}, <Rt>", "A32.MRSbanked": "MRS <Rd>, {r}", "A32.MSRbanked": "MSR {r}, <Rn>",
}


def to_int(o):
    if isinstance(o, dict):
        if o.get("_type") == "AST.Integer":
            return o.get("value")
        return None
    return o

# ---------------------------------------------------------------- main build

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.join(ROOT, "data"))
    ap.add_argument("--out", default=os.path.join(ROOT, "site"))
    a = ap.parse_args()
    t0 = time.time()
    D = a.data
    insn = json.load(open(os.path.join(D, "Instructions.json")))
    regs_json = json.load(open(os.path.join(D, "Registers.json")))
    feats_json = json.load(open(os.path.join(D, "Features.json")))
    meta = insn.get("_meta", {})
    try:
        release = subprocess.run(["git", "-C", D, "log", "-1", "--format=%s"], capture_output=True, text=True).stdout.strip()
    except Exception:
        release = ""
    release = release or meta.get("version", {}).get("ref", "unknown")

    tmp = a.out + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    site = Site(tmp, release, meta)

    # ---- features
    features = {p["name"]: p for p in feats_json.get("parameters") or [] if p.get("name")}
    feat_url = lambda n: f"feat/{safe(n)}.html"
    field_feats = defaultdict(set)      # (register, field) -> features whose constraints read it
    for fname, p in features.items():
        def grab(o, fname=fname):
            if o.get("_type") == "Types.Field":
                v = o.get("value") or {}
                if v.get("name"):
                    field_feats[(v["name"], v.get("field") or "")].add(fname)
        walk(p.get("constraints"), grab)

    # ---- registers (anywhere in the tree)
    regs = []
    def collect(o):
        if o.get("_type") in ("Register", "RegisterArray"):
            regs.append(o)
    walk(regs_json, collect)
    regs.sort(key=lambda r: (r.get("state") or "", r.get("name") or ""))
    reg_url, used = {}, set()
    reg_rel = []
    for r in regs:
        base = STATE_DIR.get(r.get("state") or "", "other/") + safe(r.get("name"))
        rel, n = base, 2
        while rel in used:
            rel, n = f"{base}_{n}", n + 1
        used.add(rel)
        reg_rel.append(f"reg/{rel}.html")
        reg_url.setdefault((r.get("name"), r.get("state")), f"reg/{rel}.html")
        reg_url.setdefault((r.get("name"), None), f"reg/{rel}.html")

    def linker(depth):
        pre = "../" * depth
        def link(name, state=None):
            if name in features:
                return pre + feat_url(name)
            u = reg_url.get((name, state)) or reg_url.get((name, None))
            return pre + u if u else None
        return link

    # ---- descriptive text from Arm's XML (optional; see prose.py)
    P = {"registers": {}, "instructions": {}, "release": ""}
    xml_dir = os.path.join(ROOT, "xml")
    if os.path.isdir(xml_dir):
        import prose
        P = prose.load(xml_dir, link_reg=lambda st, f, txt: f"@@REG:{f}|{esc(txt)}@@",
                       link_feat=lambda n: f"@@ROOT@@{feat_url(n)}" if n in features else None)
        file_url = {}
        for (st, nm), v in P["registers"].items():
            for part in [nm] + [x.strip() for x in nm.split(",")]:
                u = reg_url.get((part, st if st != "ext" else "ext")) or (reg_url.get((part, None)) if st != "ext" else None)
                if u:
                    file_url.setdefault(v["file"], u)
        def resolve(f, txt):
            return file_url.get(f) or reg_url.get((txt.strip(), None))
        site.resolve_reg = resolve
        site.prose_release = P["release"]
        # also index prose by every comma-separated name ("TLBI VAE1, TLBI VAE1NXS")
        for (st, nm), v in list(P["registers"].items()):
            for part in nm.split(","):
                P["registers"].setdefault((st, part.strip()), v)
        print(f"prose: {len(P['instructions'])} instruction pages, {len(P['registers'])} register entries (Arm XML {P['release']})")

    # ---- Arm's PDF manuals (pdfs.py): page links + FEAT_ definitions
    PDF = {"docs": [], "pages": {}, "features": {}}
    pdf_idx = os.path.join(ROOT, "pdf", "index.json")
    if os.path.exists(pdf_idx):
        PDF = json.load(open(pdf_idx))
    pdf_file = {d["doc"]: d for d in PDF["docs"]}
    import urllib.parse as _up
    def pdf_link(doc, key, label=None, small=False):
        d = pdf_file.get(doc)
        pg = (PDF["pages"].get(doc) or {}).get(key) if d else None
        if not pg:
            return ""
        txt = f"{label or d['label']} p.{pg}" if not small else f"p.{pg}"
        return f'<a href="@@ROOT@@pdf/{_up.quote(d["file"])}#page={pg}" target="_blank" rel="noopener" title="{esc(d["label"])} PDF, page {pg}">📄 {esc(txt)}</a>'

    # ---- instructions
    encs, aliases = build_instructions(insn, None)
    by_op = defaultdict(list)
    for e in encs:
        by_op[e.op].append(e)
    alias_by_op = defaultdict(list)
    for al in aliases:
        alias_by_op[al["op"]].append(al)
    op_url = lambda op: f"insn/{safe(op)}.html"

    feat_insns, feat_regs = defaultdict(set), defaultdict(set)
    search = []        # [kind, name, secondary, url]
    KINDS = ["insn", "alias", "reg", "field", "feat"]

    link1 = linker(1)
    for op, es in sorted(by_op.items()):
        mn = mnemonic(es[0].syntax, op)
        cat = category(es[0])
        feats_all = set().union(*[e.cond_feats for e in es])
        for f in feats_all:
            feat_insns[f].add(op)
        X = P["instructions"].get(op) or {}
        heading = X.get("title") or mn
        parts = [f"<h1>{esc(heading)}</h1><div class='sub'><a href='https://developer.arm.com/search#q={esc(mn)}%20{esc(op)}' target='_blank' rel='noopener'>Arm docs ↗</a> · <code>{esc(op)}</code> · {esc(cat)} · A64 › {esc(' › '.join(es[0].path))}</div>"]
        pl = " · ".join(x for x in [pdf_link("ddi0602", op.lower()), pdf_link("ddi0487", "isa:" + op.lower())] if x)
        if pl:
            parts.append(f"<div class='sub'>{pl}</div>")
        if X.get("brief"):
            parts.append(f"<div class='lead prose'>{X['brief']}</div>")
        if X.get("desc"):
            parts.append(f"<div class='prose'>{X['desc']}</div>")
        if X.get("notes"):
            parts.append(f"<div class='note prose'>{X['notes']}</div>")
        if feats_all:
            parts.append("<div style='margin-top:6px'>" + "".join(f'<a class="pill" href="../{feat_url(f)}">{esc(f)}</a>' for f in sorted(feats_all)) + "</div>")
        parts.append("<h2>Encodings</h2>")
        for e in sorted(es, key=lambda e: e.name):
            segs = segments(e.bits, e.names, e.sb, 31, 0)
            tw = sum(h - l + 1 for h, l, _ in segs)
            assert tw == 32, (e.name, tw)
            fields = []
            for (h, l, n) in segs:
                if n:
                    fields.append(f"<span class='pill'>{esc(n)} [{h}{':' + str(l) if h != l else ''}]</span>")
            cond = "".join(f"<div class='sub mono'>if {c}</div>" for c in dict.fromkeys(ast(c, link1) for c in e.conds))
            klass = (X.get("classes") or {}).get(e.name)
            dec_ps = (X.get("decode") or {}).get(e.name)
            ep = pdf_link("ddi0602", f"{op.lower()}-{e.name}", small=True)
            parts.append(f"""<div class="card" id="{esc(e.name)}"><h3>{esc(e.name)}{(' <span class="sub">· ' + esc(klass) + '</span>') if klass else ''}{(' <span class="sub">· ' + ep + '</span>') if ep else ''}</h3>
<div class="syntax">{esc(e.syntax)}</div>{enc_table(e.bits, e.names, e.sb)}
<div class="sub mono">mask 0x{e.mask:08x} · match 0x{e.value:08x}</div>
<div>{''.join(fields)}</div>{cond}{('<details><summary class="sub">decode pseudocode</summary><pre class="syntax">' + esc(dec_ps) + '</pre></details>') if dec_ps else ''}</div>""")
            search.append([0, mn, f"{X.get('title') or op} · {op} · {e.syntax}", op_url(op) + "#" + e.name])
        syms = X.get("symbols") or []
        if syms:
            parts.append("<h2>Assembler symbols</h2><table class='tbl'>" + "".join(
                f"<tr><td class='mono' style='white-space:nowrap'>{esc(sy['symbol'])}</td><td class='prose'>{sy['html']}"
                f"{('<div class=sub>encoded in ' + esc(sy['encodedin']) + '</div>') if sy.get('encodedin') else ''}</td></tr>" for sy in syms) + "</table>")
        if X.get("execute"):
            parts.append(f"<h2>Operation</h2><pre class='syntax'>{esc(X['execute'])}</pre>")
        als = [al for e in es for al in e.aliases]
        if als:
            parts.append("<h2>Aliases</h2><table class='tbl'><tr><th>Alias</th><th>Syntax</th><th>When</th></tr>")
            for al in als:
                parts.append(f"<tr><td><a href='{safe(al['op'])}.html'>{esc(al['name'])}</a></td><td class='mono'>{esc(al['syntax'])}</td><td class='mono'>{ast(al['cond'], link1)}</td></tr>")
            parts.append("</table>")
        site.page(op_url(op), f"{heading} ({op})", "".join(parts))

    alias_pages = {}
    for op, als in sorted(alias_by_op.items()):
        if op in by_op:
            continue        # an alias that shares its op id with a real instruction page
        al0 = als[0]
        X = P["instructions"].get(op) or {}
        apl = pdf_link("ddi0602", op.lower())
        parts = [f"<h1>{esc(X.get('title') or al0['name'])}</h1><div class='sub'><code>{esc(op)}</code> · alias{(' · ' + apl) if apl else ''}</div>"]
        if X.get("brief"):
            parts.append(f"<div class='lead prose'>{X['brief']}</div>")
        if X.get("desc"):
            parts.append(f"<div class='prose'>{X['desc']}</div>")
        parts.append("<h2>Alias of</h2>")
        for al in als:
            e = al["of"]
            parts.append(f"""<div class="card"><div class="syntax">{esc(al['syntax'])}</div>
<div>is an alias of <a href="{safe(e.op)}.html#{esc(e.name)}">{esc(mnemonic(e.syntax, e.op))} ({esc(e.name)})</a></div>
<div class="sub mono">when {ast(al['cond'], link1)}</div><div class="sub mono">preferred when {ast(al['preferred'], link1)}</div>
<div class="syntax">{esc(e.syntax)}</div>{enc_table(e.bits, e.names, e.sb)}</div>""")
            search.append([1, al["name"], f"{op} · alias of {e.name} · {al['syntax']}", op_url(op)])
        site.page(op_url(op), f"{al0['name']} ({op})", "".join(parts))
        alias_pages[op] = al0

    # ---- registers
    reg_entries = []
    field_anchor = {}                   # (state, register, field) -> url#anchor
    for r, rel in zip(regs, reg_rel):
        depth = rel.count("/")
        link = linker(depth)
        name, state = r.get("name"), r.get("state") or "?"
        docs = f"<a href='https://developer.arm.com/search#q={esc(name)}' target='_blank' rel='noopener'>Arm docs ↗</a>"
        RP = P["registers"].get((state, name)) or {}
        long_name = RP.get("long_name") or r.get("title")
        stem = (RP.get("file") or "")[:-4] or {"AArch64": "AArch64-", "AArch32": "AArch32-", "ext": "ext-"}.get(state, "") + safe(name).lower()
        rpl = " · ".join(x for x in [pdf_link("ddi0601", stem), pdf_link("ddi0487", "reg:" + stem.lower())] if x)
        parts = [f"<h1>{esc(name)}</h1>" + (f"<div class='lead'>{esc(long_name)}</div>" if long_name else "") +
                 f"<div class='sub'>{docs} · {esc(state)}{' · register array' if r.get('_type') == 'RegisterArray' else ''}{(' · ' + rpl) if rpl else ''}</div>"]
        if RP.get("purpose"):
            parts.append(f"<div class='prose'>{RP['purpose']}</div>")
        if RP.get("configuration"):
            parts.append(f"<h2>Configuration</h2><div class='prose'>{RP['configuration']}</div>")
        if RP.get("attributes"):
            parts.append(f"<h2>Attributes</h2><div class='prose'>{RP['attributes']}</div>")
        rf = feats_in(r.get("condition"))
        for f in rf:
            feat_regs[f].add(rel)
        kv = [("State", esc(state))]
        if not is_true(r.get("condition")):
            kv.append(("Present when", f"<span class='mono'>{ast(r.get('condition'), link)}</span>"))
        if r.get("_type") == "RegisterArray":
            kv.append(("Index", f"<span class='mono'>{esc(r.get('index_variable'))} ∈ {ast(r.get('indexes'), link)}</span>"))
        if isinstance(r.get("instances"), list):
            kv.append(("Instances", " ".join(f"<span class='pill'>{esc(i.get('instance'))}</span>" for i in r["instances"] if isinstance(i, dict))))
        parts.append("<table class='kv'>" + "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in kv) + "</table>")
        # accessors
        acc_rows = []
        for acc in r.get("accessors") or []:
            at = acc.get("_type", "")
            cond = "" if is_true(acc.get("condition")) else ast(acc.get("condition"), link)
            for f in feats_in(acc.get("condition")):
                feat_regs[f].add(rel)
            if at in ("Accessors.SystemAccessor", "Accessors.SystemAccessorArray"):
                for en in acc.get("encoding") or []:
                    asm = en.get("asmvalue") or name
                    codes = en.get("encodings") or {}
                    order = [k for k in ("op0", "op1", "CRn", "CRm", "op2", "coproc", "opc1", "opc2", "M", "R", "M1", "reg") if k in codes] + [k for k in codes if k not in ("op0", "op1", "CRn", "CRm", "op2", "coproc", "opc1", "opc2", "M", "R", "M1", "reg")]
                    enc_s = " ".join(f"{k}={esc(strip_q(codes[k].get('value')) if isinstance(codes[k], dict) else codes[k])}" for k in order)
                    syn = ACC_SYNTAX.get(acc.get("name"), (acc.get("name") or "").split(".")[-1] + " {r}").format(r=asm)
                    acc_rows.append(f"<tr><td class='mono'>{esc(acc.get('name'))}</td><td class='mono'>{esc(syn)}</td><td class='mono'>{enc_s}</td><td class='mono'>{cond}</td></tr>")
                    if acc.get("access"):
                        acc_rows.append(f"<tr><td></td><td colspan='3'><details><summary class='sub'>access pseudocode</summary>"
                                        f"<pre class='syntax'>{access_code(acc['access'], link)}</pre></details></td></tr>")
                    search_sec = f"{state} · {syn} · {enc_s}"
            elif at in ("Accessors.MemoryMapped", "Accessors.ExternalDebug"):
                off = to_int(acc.get("offset"))
                off_s = f"0x{off:x}" if isinstance(off, int) else ast(acc.get("offset"), link)
                desc = " · ".join(x for x in [f"component {esc(acc.get('component'))}" if acc.get("component") else "",
                                               f"frame {esc(acc.get('frame'))}" if acc.get("frame") else "", f"offset {off_s}",
                                               f"instance {esc(acc.get('instance'))}" if acc.get("instance") else "",
                                               f"power domain {esc(acc.get('power_domain'))}" if acc.get("power_domain") else ""] if x)
                acc_rows.append(f"<tr><td class='mono'>{esc(at.split('.')[-1])}</td><td class='mono' colspan='2'>{desc}</td><td class='mono'>{cond}</td></tr>")
            elif at == "Accessors.BlockAccess":
                off = to_int(acc.get("offset"))
                acc_rows.append(f"<tr><td class='mono'>BlockAccess</td><td class='mono' colspan='2'>offset {esc(hex(off) if isinstance(off, int) else '')} · {esc(acc.get('references'))}</td><td class='mono'>{cond}</td></tr>")
        if acc_rows:
            if RP.get("access_text"):
                acc_rows.insert(0, f"<tr><td colspan='4' class='prose'>{RP['access_text']}</td></tr>")
            parts.append("<h2>Access</h2><table class='tbl'><tr><th>Accessor</th><th>Syntax</th><th>Encoding</th><th>Condition</th></tr>" + "".join(acc_rows) + "</table>")
        # fieldsets
        for fi, fs in enumerate(r.get("fieldsets") or []):
            fid = f"fs{fi}"
            diagram, total, width = reg_diagram(fs, fid)
            assert total == width, (name, total, width)
            head = f"Fieldset {fi + 1}" + (f" · {esc(fs.get('name'))}" if fs.get("name") else "") + f" · {width} bits"
            cnd = "" if is_true(fs.get("condition")) else f"<div class='sub mono'>when {ast(fs.get('condition'), link)}</div>"
            xfs = (RP.get("fieldsets") or [])
            xf = xfs[fi] if fi < len(xfs) else None
            if xf and xf.get("condition"):
                cnd = f"<div class='prose'><b>{xf['condition']}:</b></div>" + cnd
            if xf and xf.get("before"):
                cnd += f"<div class='prose'>{xf['before']}</div>"
            rows = []
            for idx, f in enumerate(fs.get("values") or []):
                fname, kind, det = field_info(f)
                rng = ", ".join(f"[{rg['start'] + rg['width'] - 1}:{rg['start']}]" if rg["width"] > 1 else f"[{rg['start']}]" for rg in f.get("rangeset") or [])
                detail = []
                if f.get("_type") == "Fields.ConditionalField":
                    for c, vf in det["variants"]:
                        for ff in feats_in(c):
                            feat_regs[ff].add(rel)
                        vn = field_info(vf)[0] if vf else "?"
                        detail.append(f"<div class='mono'>when {ast(c, link)}: <b>{esc(vn)}</b> {values_html(vf.get('values'), link)}</div>")
                    if det.get("otherwise"):
                        detail.append(f"<div class='mono'>otherwise: {esc(det['otherwise'])}</div>")
                elif "const" in det:
                    cv = det["const"]
                    if isinstance(cv, dict) and cv.get("_type") == "Values.ImplementationDefined":
                        detail.append("<span class='pill'>IMPLEMENTATION DEFINED</span> " + values_html(cv.get("constraints"), link))
                    elif isinstance(cv, dict):
                        detail.append(f"<span class='pill'>constant {esc(cv.get('value'))}</span>")
                    else:
                        detail.append(f"<span class='pill'>constant {esc(cv)}</span>")
                fu = field_feats.get((name, (f.get("name") or "")))
                if fu:
                    detail.append("<div>used by " + "".join(f'<a class="pill" href="{"../" * depth}{feat_url(x)}">{esc(x)}</a>' for x in sorted(fu)) + "</div>")
                else:
                    detail.append(values_html(f.get("values"), link))
                if f.get("_type") == "Fields.Array":
                    detail.append(f"<div class='mono'>array {esc(f.get('index_variable'))} ∈ {ast(f.get('indexes'), link)}</div>")
                acc = f.get("access")
                if isinstance(acc, dict) and acc.get("_type"):
                    detail.append(f"<span class='pill'>{esc(acc.get('_type').split('.')[-1])}</span>")
                rgs = f.get("rangeset") or []
                xd = None
                if len(rgs) == 1:
                    key = (rgs[0]["start"] + rgs[0]["width"] - 1, rgs[0]["start"])
                    xd = (xf or {}).get("fields", {}).get(key) if xf else None
                    if xd is None:
                        for other in xfs:
                            if key in other.get("fields", {}):
                                xd = other["fields"][key]
                                break
                if xd:
                    pro = xd.get("desc") or ""
                    if xd.get("values"):
                        pro += "<table class='tbl xt'>" + "".join(f"<tr><td class='mono'>{esc(v)}</td><td>{(c + ' ') if c else ''}{dsc}</td></tr>" for v, dsc, c in xd["values"]) + "</table>"
                    if xd.get("resets"):
                        pro += "<div class='sub'>" + "<br>".join(xd["resets"]) + "</div>"
                    detail.insert(0, f"<div class='prose'>{pro}</div>")
                fpl = ""
                if len(rgs) == 1:
                    hi_, lo_ = rgs[0]["start"] + rgs[0]["width"] - 1, rgs[0]["start"]
                    for k_ in [fi] + list(range(6)):
                        fpl = pdf_link("ddi0601", f"{stem}-fieldset_{k_}-{hi_}_{lo_}", small=True)
                        if fpl:
                            break
                rows.append(f"<tr id='{fid}-{idx}'><td class='mono'>{rng}{('<br><span class=sub>' + fpl + '</span>') if fpl else ''}</td><td class='mono'><b>{esc(fname)}</b></td><td>{''.join(detail)}</td></tr>")
                for nm in (det.get("names") or [fname.rstrip("*")]):
                    field_anchor.setdefault((state, name, nm), f"{rel}#{fid}-{idx}")
                if kind == "nm" and fname not in ("?",):
                    for nm in (det.get("names") or [fname.rstrip("*")]):
                        if nm and not nm.startswith("RES"):
                            search.append([3, f"{name}.{nm}", f"{state} field {rng}", rel + f"#{fid}-{idx}"])
            parts.append(f"<h2>{head}</h2>{cnd}{diagram}<table class='tbl'><tr><th>Bits</th><th>Field</th><th>Values / detail</th></tr>{''.join(rows)}</table>")
        if rf:
            parts.append("<h2>Features</h2>" + "".join(f'<a class="pill" href="{"../" * depth}{feat_url(f)}">{esc(f)}</a>' for f in sorted(rf)))
        site.page(rel, f"{name} ({state})", "".join(parts))
        search.append([2, name, f"{state} register" + (f" · {long_name}" if long_name else ""), rel])
        reg_entries.append((state, name, rel))

    # ---- features
    feat_refs = defaultdict(set)
    for n, p in features.items():
        for other in feats_in(p.get("constraints")):
            if other != n:
                feat_refs[other].add(n)
    link1 = linker(1)
    fvers = feature_versions(features)
    def first_sentence(h):
        t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()
        m = re.match(r"(.{3,160}?[.:])(\s|$)", t)
        return (m.group(1) if m else t[:160]).rstrip(":.").strip()
    for n, p in sorted(features.items()):
        parts = [f"<h1>{esc(n)}</h1>"]
        fv = fvers.get(n) or {}
        vlines = []
        if fv.get("optional"):
            vlines.append(f"Optional from <b>{esc(ver_name(fv['optional']))}</b>")
        mand = sorted(fv.get("mandatory") or [], key=lambda x: ver_key(x[0]))
        if mand:
            v0, c0 = mand[0]
            when = " and ".join(f'<a href="{safe(c)}.html">{esc(c)}</a>' if c in features else esc(c) for c in c0)
            vlines.append(f"Mandatory from <b>{esc(ver_name(v0))}</b>" + (f" when {when}" if c0 else ""))
        if vlines:
            parts.append("<div class='lead'>" + " · ".join(vlines) + "</div>")
        summary = ""
        dets = detections(p)
        if dets:
            parts.append("<h2>Detected by</h2>")
            for fields, expr in dets:
                parts.append(f"<div class='syntax'>{esc(n)} ⇔ {ast(expr, link1)}</div>")
                for fv_ in fields:
                    reg, fld, st = fv_.get("name"), fv_.get("field"), fv_.get("state") or "AArch64"
                    anchor = field_anchor.get((st, reg, fld))
                    label = f"{esc(reg)}.{esc(fld)}"
                    parts.append(f"<h3>{('<a href=../' + anchor + '>' + label + '</a>') if anchor else label}</h3>")
                    RP = P["registers"].get((st, reg)) or {}
                    xd = None
                    for xfs in RP.get("fieldsets") or []:
                        for xfield in xfs.get("fields", {}).values():
                            if xfield.get("name") == fld:
                                xd = xfield
                                break
                        if xd:
                            break
                    if xd:
                        if xd.get("desc"):
                            parts.append(f"<div class='prose'>{xd['desc']}</div>")
                            summary = summary or first_sentence(xd["desc"])
                        if xd.get("values"):
                            parts.append("<table class='tbl xt'>" + "".join(f"<tr><td class='mono'>{esc(v)}</td><td>{(c + ' ') if c else ''}{dsc}</td></tr>" for v, dsc, c in xd["values"]) + "</table>")
        FD = PDF["features"].get(n)
        if FD:
            body_, in_list = "", False
            for x in (FD.get("text") or []) + [""]:          # keep bullets in place, as in the manual
                is_b = x.startswith("•")
                if is_b and not in_list:
                    body_ += "<ul>"
                elif not is_b and in_list:
                    body_ += "</ul>"
                in_list = is_b
                if is_b:
                    body_ += f"<li>{esc(x[1:].strip())}</li>"
                elif x:
                    body_ += f"<p>{esc(x)}</p>"
            d = pdf_file.get("ddi0487")
            link = f'<a href="@@ROOT@@pdf/{_up.quote(d["file"])}#page={FD["page"]}" target="_blank" rel="noopener">📄 Arm ARM p.{FD["page"]}</a>' if d else ""
            parts.insert(1, f"<div class='lead'>{esc(FD['title'])}</div>")
            parts.insert(3 if len(parts) > 2 else 2, f"<h2>Definition</h2><div class='prose'>{body_}</div><div class='sub'>{link}</div>")
            summary = FD["title"]
        elif summary:
            parts.insert(1, f"<div class='sub'>{esc(summary)}</div>")
        cons = p.get("constraints") or []
        if cons:
            parts.append("<h2>Constraints</h2>" + "".join(f"<div class='syntax'>{ast(c, link1)}</div>" for c in cons))
        if feat_refs.get(n):
            parts.append("<h2>Referenced by</h2>" + "".join(f'<a class="pill" href="{safe(x)}.html">{esc(x)}</a>' for x in sorted(feat_refs[n])))
        if feat_insns.get(n):
            parts.append(f"<h2>Instructions ({len(feat_insns[n])})</h2><div class='cols'>" + "".join(
                f'<a href="../{op_url(op)}">{esc(mnemonic(by_op[op][0].syntax, op))} <span class="op">{esc(op)}</span></a>' for op in sorted(feat_insns[n])) + "</div>")
        if feat_regs.get(n):
            parts.append(f"<h2>Registers ({len(feat_regs[n])})</h2><div class='cols'>" + "".join(
                f'<a href="../{rel}">{esc(os.path.basename(rel)[:-5])} <span class="op">{esc(rel.split("/")[1] if rel.count("/") > 1 else "AArch64")}</span></a>' for rel in sorted(feat_regs[n])) + "</div>")
        site.page(feat_url(n), n, "".join(parts))
        search.append([4, n, " · ".join(x for x in [summary, ver_name(fv["optional"]) if fv.get("optional") else "",
                                                     f"{len(feat_insns.get(n, ()))} insns · {len(feat_regs.get(n, ()))} regs"] if x), feat_url(n)])

    # ---- index
    cats = defaultdict(list)
    for op, es in by_op.items():
        cats[category(es[0])].append(((P["instructions"].get(op) or {}).get("title") or mnemonic(es[0].syntax, op), op))
    v = meta.get("version", {})
    body = [f"<h1>AArch64 reference</h1><div class='sub'>{esc(release)} · {len(by_op)} instructions ({len(encs)} encodings), "
            f"{len(alias_pages)} alias pages, {len(regs)} registers, {len(features)} features. Press <span class='kbd'>/</span> to search, "
            f"or <a href='decode.html'>decode</a> a hex word.</div>"]
    body.append("<h2>Instructions</h2>")
    for c in ("Base", "SIMD/FP", "SVE", "SME"):
        items = sorted(cats.get(c, []), key=lambda x: (x[0].lower(), x[1]))
        body.append(f"<details open id='{safe(c.split('/')[0].lower())}'><summary><h3 style='display:inline'>{c} ({len(items)})</h3></summary><div class='cols'>" +
                    "".join(f'<a href="{op_url(op)}">{esc(mn)} <span class="op">{esc(op)}</span></a>' for mn, op in items) + "</div></details>")
    body.append("<h2>Registers</h2>")
    for st, label in (("AArch64", "AArch64"), ("AArch32", "AArch32"), ("ext", "External / memory-mapped")):
        items = sorted([(n, rel) for s, n, rel in reg_entries if s == st], key=lambda x: x[0])
        if items:
            body.append(f"<details {'open' if st == 'AArch64' else ''} id='{safe(st or 'ext').lower()}'><summary><h3 style='display:inline'>{label} ({len(items)})</h3></summary><div class='cols'>" +
                        "".join(f'<a href="{rel}">{esc(n)}</a>' for n, rel in items) + "</div></details>")
    body.append(f"<h2 id='features'>Features ({len(features)})</h2><div class='cols'>" + "".join(
        f'<a href="{feat_url(n)}">{esc(n)}</a>' for n in sorted(features)) + "</div>")
    site.page("index.html", "AArch64 reference", "".join(body))

    # ---- manuals
    if PDF["docs"]:
        groups = {}
        for d in PDF["docs"]:
            groups.setdefault(d.get("group") or "Other", []).append(d)
        rows = "".join(f"<tr><th colspan='2' style='padding-top:14px'>{esc(g)}</th></tr>" + "".join(
            f"<tr><td><a href='@@ROOT@@pdf/{_up.quote(d['file'])}' target='_blank' rel='noopener'>📄 {esc(d['file'][:-4])}</a> <span class='sub'>{esc(d['label'])}</span></td>"
            f"<td class='mono'>{max(1, round(d['size'] / 1e6))} MB</td></tr>" for d in ds) for g, ds in groups.items())
        site.page("manuals.html", "Manuals", f"""<h1>Manuals</h1><p class='sub'>Arm's official PDFs, opened in your browser's PDF viewer.
Instruction, register, field and feature pages link straight to the right page (📄 p.N).{(' ' + esc(os.environ['MANUALS_NOTE'])) if os.environ.get('MANUALS_NOTE') else ''}
© Arm Limited; private use only.</p><table class='tbl'>{rows}</table>""")

    # ---- decoder
    dec = []
    for e in encs:
        segs = segments(e.bits, e.names, e.sb, 31, 0)
        flds = [[n, h, l] for h, l, n in segs if n]
        dec.append([e.mask, e.value, e.name, op_url(e.op) + "#" + e.name, flds, popcount(e.mask), e.syntax])
    with open(os.path.join(tmp, "decode-data.js"), "w") as f:
        f.write("window.ARMREF_DECODE=" + json.dumps(dec, separators=(",", ":")) + ";")
    site.page("decode.html", "Decode", """<h1>Decode an A64 instruction</h1>
<div class="dec"><input id="hex" placeholder="e.g. 91000420" autofocus autocomplete="off" spellcheck="false"></div>
<p class="sub">Matches the fixed bits of every A64 encoding (should-be bits are ignored). Most specific match first.</p><div id="decout"></div>""",
              '<script src="decode-data.js"></script><script src="decode.js"></script>')

    # ---- assets + search index
    with open(os.path.join(tmp, "search-index.js"), "w") as f:
        f.write("window.ARMREF_INDEX=" + json.dumps({"k": KINDS, "e": search}, separators=(",", ":")) + ";")
    for name, content in (("style.css", CSS), ("search.js", SEARCH_JS), ("decode.js", DECODE_JS)):
        with open(os.path.join(tmp, name), "w") as f:
            f.write(content)
    with open(os.path.join(tmp, "favicon.svg"), "w") as f:
        f.write('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="6" fill="#2f5fd0"/>'
                '<text x="16" y="22" font-family="monospace" font-size="15" font-weight="700" fill="#fff" text-anchor="middle">A64</text></svg>')
    pdf_dir = os.path.abspath(os.environ.get("ARMREF_PDF_DIR") or os.path.join(ROOT, "pdfs"))
    if os.path.isdir(pdf_dir):                          # so pages' pdf/ links work with any static server
        os.symlink(pdf_dir, os.path.join(tmp, "pdf"))
    notice = os.path.join(D, "docs", "notice.html")
    if os.path.exists(notice):
        shutil.copy(notice, os.path.join(tmp, "notice.html"))
    # ---- arm.jonpalmisc.com-style URLs (Arm's XML/HTML file names): /latest_aarch64/<file>.html, /latest_sysreg/<file>.html
    jon = {"latest_aarch64/index.html": "index.html#base", "latest_aarch64/fpsimdindex.html": "index.html#simd",
           "latest_aarch64/sveindex.html": "index.html#sve", "latest_aarch64/mortlachindex.html": "index.html#sme",
           "latest_aarch64/encodingindex.html": "index.html", "latest_sysreg/AArch64-regindex.html": "index.html#aarch64",
           "latest_sysreg/AArch32-regindex.html": "index.html#aarch32", "latest_sysreg/ext-regindex.html": "index.html#ext",
           "latest_sysreg/index.html": "index.html#aarch64"}
    for op, X in P["instructions"].items():
        if X.get("file") and os.path.exists(os.path.join(tmp, op_url(op))):
            jon[f"latest_aarch64/{X['file'][:-4]}.html"] = op_url(op)
    for f, u in (file_url if P["registers"] else {}).items():
        jon[f"latest_sysreg/{f[:-4]}.html"] = u
    for path, target in jon.items():
        full = os.path.join(tmp, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        t = "../" + target
        open(full, "w").write(f'<!doctype html><meta charset="utf-8"><title>Redirecting…</title><meta http-equiv="refresh" content="0; url={esc(t)}">'
                              f'<script>location.replace({json.dumps(t)})</script><a href="{esc(t)}">{esc(target)}</a>')
    print(f"jon-style redirect pages: {len(jon)}")

    with open(os.path.join(tmp, "build-info.json"), "w") as f:
        json.dump({"release": release, "version": v, "built": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "counts": {"operations": len(by_op), "encodings": len(encs), "aliases": len(aliases), "alias_pages": len(alias_pages),
                              "registers": len(regs), "features": len(features), "search_entries": len(search)}}, f, indent=1)

    # swap in atomically-ish
    old = a.out + ".old"
    shutil.rmtree(old, ignore_errors=True)
    if os.path.exists(a.out):
        os.rename(a.out, old)
    os.rename(tmp, a.out)
    shutil.rmtree(old, ignore_errors=True)
    print(f"built {release}: {len(by_op)} insn pages ({len(encs)} encodings), {len(alias_pages)} alias pages, "
          f"{len(regs)} registers, {len(features)} features, {len(search)} search entries in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
