"""Descriptive text for arm-ref from Arm's official XML releases (ISA_A64_xml / SysReg_xml).

The open AARCHMRS JSON has the structure but no prose; Arm's XML packages have the prose.
Those packages are under Arm's proprietary notice (not BSD): this is for a private, non-public
build only. load(xml_dir) returns plain dicts; build.py merges them into its pages.
"""
import glob, html, os, re
import xml.etree.ElementTree as ET

esc = lambda s: html.escape("" if s is None else str(s), quote=True)
RESET_CODE = {"AU": "an architecturally UNKNOWN value", "U": "an UNKNOWN value", "ID": "an IMPLEMENTATION DEFINED value"}


class Html:
    """XML prose -> HTML. link_reg(state, xmlfile, text) / link_feat(name) return hrefs or None."""

    def __init__(self, link_reg=None, link_feat=None):
        self.link_reg, self.link_feat = link_reg, link_feat

    def inner(self, e):
        out = [esc(e.text)] if e.text else []
        for c in e:
            out.append(self.node(c))
            if c.tail:
                out.append(esc(c.tail))
        return "".join(out)

    def node(self, e):
        t = e.tag
        if t == "para":
            return f"<p>{self.inner(e)}</p>"
        if t == "list":
            tag = "ol" if e.get("type") == "ordered" else "ul"
            return f"<{tag}>{''.join(self.node(c) for c in e)}</{tag}>"
        if t == "listitem":
            return f"<li>{self.inner(e)}</li>"
        if t in ("content", "text", "intro", "after", "before", "account", "definition", "purpose_text", "attributes_text",
                 "configuration_text", "access_permission_text", "text_before_fields", "text_after_fields", "field_description",
                 "field_value_description", "authored", "brief", "operationalnote_content", "alias_list_intro", "alias_list_outro"):
            return self.inner(e)
        if t == "arm-defined-word":
            return f'<span class="adw">{self.inner(e)}</span>'
        if t in ("instruction", "binarynumber", "hexnumber", "value", "function", "syntax", "field_value"):
            return f"<code>{self.inner(e)}</code>"
        if t == "register_link":
            txt = "".join(e.itertext())
            h = self.link_reg(e.get("state"), e.get("id"), txt) if self.link_reg else None
            return f'<a href="{h}">{esc(txt)}</a>' if h else f"<code>{esc(txt)}</code>"
        if t == "xref":
            txt = "".join(e.itertext())
            target = (e.get("linkend") or "").lstrip("#")
            h = self.link_feat(target) if (self.link_feat and target.startswith("FEAT_")) else None
            return f'<a href="{h}">{esc(txt)}</a>' if h else esc(txt)
        if t == "note":
            return f'<div class="note">{self.inner(e)}</div>'
        if t == "table":
            return f'<table class="tbl xt">{"".join(self.node(c) for c in e)}</table>'
        if t in ("tgroup", "tbody", "thead"):
            return "".join(self.node(c) for c in e)
        if t == "row":
            return "<tr>" + "".join(self.node(c) for c in e) + "</tr>"
        if t == "entry":
            return f"<td>{self.inner(e)}</td>"
        if t in ("sup", "sub", "b", "i", "em"):
            tag = {"b": "b", "i": "i", "em": "em"}.get(t, t)
            return f"<{tag}>{self.inner(e)}</{tag}>"
        if t == "a":
            return esc("".join(e.itertext()))
        return self.inner(e)

    def block(self, e):
        return self.inner(e).strip() if e is not None else ""


def pstext(e):
    return "".join(e.itertext()) if e is not None else ""


def load_registers(sysreg_dir, H):
    """(state, NAME) -> dict with long_name, purpose, configuration, attributes, access_text, fieldsets."""
    regs = {}
    for path in glob.glob(os.path.join(sysreg_dir, "*.xml")):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        for reg in root.iter("register"):
            name = (reg.findtext("reg_short_name") or "").strip()
            if not name:
                continue
            state = reg.get("execution_state") or "ext"
            cond = reg.find("reg_condition")
            config = []
            if cond is not None and "".join(cond.itertext()).strip():
                c = H.inner(cond).strip()
                other = cond.get("otherwise")
                config.append(f"<p>This register is present only {c}." + (f" Otherwise, direct accesses to {esc(name)} are <span class='adw'>{esc(other)}</span>.</p>" if other else "</p>"))
            for ct in reg.iter("configuration_text"):
                config.append(H.block(ct))
            fieldsets = []
            for fs in reg.iter("fields"):
                fields = {}
                for f in fs.findall("field"):
                    try:
                        msb, lsb = int(f.findtext("field_msb")), int(f.findtext("field_lsb"))
                    except (TypeError, ValueError):
                        continue
                    desc = "".join(H.block(d) for d in f.findall("field_description"))
                    vals = []
                    for vi in f.iter("field_value_instance"):
                        v = vi.find("field_value")
                        vd = vi.find("field_value_description")
                        vc = vi.find("field_value_condition")
                        vals.append(("".join(v.itertext()) if v is not None else "", H.block(vd), H.block(vc) if vc is not None else ""))
                    resets = []
                    for r in f.iter("field_reset"):
                        kind = r.get("reset_type") or ""
                        std = (r.findtext("field_reset_standard_text") or "").strip()
                        num = (r.findtext("field_reset_number") or "").strip()
                        rc = r.find("field_reset_condition")
                        what = RESET_CODE.get(std, num or std)
                        pre = (H.block(rc).rstrip(".") + ", o") if rc is not None and "".join(rc.itertext()).strip() else "O"
                        if what:
                            resets.append(f"{pre}n a {esc(kind)} reset, this field resets to {what if std in RESET_CODE else '<code>' + esc(what) + '</code>'}.")
                    fields[(msb, lsb)] = {"name": (f.findtext("field_name") or "").strip(), "desc": desc, "values": vals, "resets": resets}
                fieldsets.append({"condition": H.block(fs.find("fields_condition")), "fields": fields,
                                  "before": H.block(fs.find("text_before_fields")), "after": H.block(fs.find("text_after_fields"))})
            regs[(state, name)] = {
                "long_name": (reg.findtext("reg_long_name") or "").strip(),
                "purpose": "".join(H.block(p) for p in reg.iter("purpose_text")),
                "configuration": "".join(config),
                "attributes": "".join(H.block(a) for a in reg.iter("attributes_text")),
                "access_text": "".join(H.block(a) for a in reg.iter("access_permission_text")),
                "fieldsets": fieldsets,
                "file": os.path.basename(path),
            }
    return regs


def load_instructions(isa_dir, H):
    """operation id (instructionsection id) -> dict with title, brief, desc, notes, classes, symbols, decode, execute."""
    out = {}
    for path in glob.glob(os.path.join(isa_dir, "*.xml")):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        if root.tag != "instructionsection" or not root.get("id"):
            continue
        d = root.find("desc")
        enc_class, decode = {}, {}
        for ic in root.iter("iclass"):
            for enc in ic.findall("encoding"):
                enc_class[enc.get("name")] = ic.get("name")
            for ps in ic.iter("ps"):
                txt = "\n".join(pstext(p) for p in ps.findall("pstext"))
                if txt.strip():
                    decode[ps.get("name", "").split(".")[-1]] = txt
        symbols = []
        for ex in root.iter("explanation"):
            sym = "".join(ex.find("symbol").itertext()) if ex.find("symbol") is not None else ""
            acc = ex.find("account")
            dfn = ex.find("definition")
            body = H.block(acc) if acc is not None else H.block(dfn)
            enc_in = (acc.get("encodedin") if acc is not None else (dfn.get("encodedin") if dfn is not None else "")) or ""
            symbols.append({"symbol": sym, "encodings": (ex.get("enclist") or "").split(", "), "html": body, "encodedin": enc_in})
        execute = []
        for sec in root.findall("ps_section"):
            for ps in sec.iter("ps"):
                if ps.get("secttype") in ("Operation", "noheading") and ps.get("secttype") == "Operation":
                    execute.append("\n".join(pstext(p) for p in ps.findall("pstext")))
        notes = "".join(H.block(n) for n in root.iter("operationalnote_content"))
        out[root.get("id")] = {
            "title": (root.findtext("heading") or root.get("title") or "").strip(),
            "brief": H.block(d.find("brief")) if d is not None else "",
            "desc": H.block(d.find("authored")) if d is not None else "",
            "notes": notes, "classes": enc_class, "symbols": symbols, "decode": decode,
            "execute": "\n\n".join(x for x in execute if x.strip()), "type": root.get("type"),
            "file": os.path.basename(path),
        }
    return out


def load(xml_dir, link_reg=None, link_feat=None):
    H = Html(link_reg, link_feat)
    isa, sysreg = os.path.join(xml_dir, "isa"), os.path.join(xml_dir, "sysreg")
    regs = load_registers(sysreg, H) if os.path.isdir(sysreg) else {}
    insns = load_instructions(isa, H) if os.path.isdir(isa) else {}
    release = ""
    for p in (os.path.join(sysreg, "notice.xml"), os.path.join(isa, "notice.xml")):
        if os.path.exists(p):
            release = open(os.path.join(xml_dir, "RELEASE")).read().strip() if os.path.exists(os.path.join(xml_dir, "RELEASE")) else ""
            break
    return {"registers": regs, "instructions": insns, "release": release}
