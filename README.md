# YOAR

**Y**our **O**wn (self-hosted) **A**rm **R**eference.

Build your own **private, offline AArch64 reference**: a static website with every A64 instruction, encoding and
alias, every system register and field, every architecture feature, an instruction decoder and instant search.
It's built from Arm's machine-readable specification, in the spirit of arm.jonpalmisc.com.

It runs on your own machine and makes no network requests while browsing. Light and dark themes follow your system.

## Quick start

```bash
git clone <this repo> arm-ref && cd arm-ref
./update.sh                 # clone data, fetch descriptions + PDFs, build site/
cd site && python3 -m http.server 8000      # then open http://localhost:8000
```

Needs `git`, `curl` and `python3` (3.8+, standard library only). Optional: `poppler-utils` (`pdfinfo`, `pdftotext`)
for "📄 p.N" links into the PDF manuals and the feature definitions. A build takes a few seconds; the first run
downloads ~400 MB (data, XML, PDFs).

## What you get

- **Instructions** (`insn/<operation_id>.html`): every encoding with its 32-bit diagram (fixed bits, fields,
  should-be bits), mask/match, assembly syntax, gating features, aliases, decode and operation pseudocode, and operand
  descriptions.
- **Registers** (`reg/…`, AArch64, AArch32 and memory-mapped): accessors (MRS/MSR/TLBI… with op0/op1/CRn/CRm/op2, or
  component/offset), field diagrams per fieldset, field descriptions, values and resets.
- **Features** (`feat/FEAT_*.html`): official name and definition, the architecture version where each is optional or
  mandatory, the ID-register field that detects it, and what it gates.
- **Decoder** (`decode.html`): paste a hex word, get every matching encoding with its field values.
- **Search** on every page: press `/`. About 16k entries (mnemonics, operation ids, registers, `REG.FIELD`,
  `FEAT_*`), 1–3 ms per keystroke. It also works from `file://`.
- **Manuals** (`manuals.html`): Arm's PDFs (Arm ARM, registers, ISA, GIC, SMMU, MPAM, RME, AMBA AXI/CHI/APB/AHB,
  PSCI, SMCCC, BSA/SBSA, ADIv6, CoreSight, ETMv4), grouped by topic. Pages deep-link to the exact PDF page.

- **arm.jonpalmisc.com-style URLs**: `/latest_aarch64/<file>.html` (instructions and the `index`, `fpsimdindex`,
  `sveindex`, `mortlachindex` pages) and `/latest_sysreg/<file>.html` (registers, `AArch64-regindex`…) redirect to the
  matching page. Old links keep working if you swap the domain. These need Arm's XML (that's where the file names come
  from). For the extensionless form (`/latest_sysreg/ext-mpamf_err_msi_mpam`), have your server try `{path}.html`
  (Caddy: `try_files {path} {path}.html`).

## Sources

| Source | What | Licence |
|---|---|---|
| AARCHMRS (Arm's Machine Readable Specification), via the [kernel.org mirror](https://kernel.googlesource.com/pub/scm/linux/kernel/git/maz/AARCHMRS) | structure: encodings, fields, features | BSD 3-clause, © Arm Limited (notice shipped in `site/notice.html`) |
| Arm's ISA_A64 and SysReg XML releases (developer.arm.com) | descriptions | **Arm proprietary notice** |
| Arm's PDF manuals (documentation-service.arm.com) | manuals, page links, feature definitions | **Arm proprietary notice** |

**Important:** the descriptions and PDFs are Arm's copyrighted material under a proprietary notice. This repository
contains **no Arm material**, only scripts that download it to your machine for your own use. **Don't publish or
host a site you've built for anyone else.** Keep it on localhost or your private network. Arm had a public site built
like this taken down. To build from the BSD-licensed data only, set `ARMREF_FETCH_XML=0` and `ARMREF_FETCH_PDFS=0`.
You get the full structure without the descriptions and manuals.

## Files

| Path | What |
|---|---|
| `update.sh` | Fetch everything, rebuild only when something changed (`--force` to always rebuild) |
| `build.py` | AARCHMRS JSON (+ XML and PDF index if present) → `site/` (built in `site.tmp/`, then swapped in) |
| `prose.py` | Reads Arm's XML descriptions for `build.py` |
| `pdfs.py` | Downloads the latest PDF manuals, indexes their page anchors and feature definitions → `pdf/index.json` |
| `data/`, `xml/`, `pdf/`, `pdfs/`, `site/` | Downloaded or generated (git-ignored) |

## Settings

Set these in the environment or in a `local.env` file next to `update.sh` (git-ignored):

| Variable | Default | |
|---|---|---|
| `ARMREF_PDF_DIR` | `./pdfs` | where the PDF manuals are kept (`site/pdf` links to it) |
| `ARMREF_FETCH_PDFS` | `1` | `0` = don't download PDFs |
| `ARMREF_FETCH_XML` | `1` | `0` = don't download Arm's XML descriptions |
| `POPPLER_IMAGE` | | docker image with `pdfinfo`/`pdftotext`, used if poppler isn't installed |
| `MANUALS_NOTE` | | an extra sentence for the manuals page |

## Keeping it current

Arm publishes quarterly; the PDFs change in between. Run `./update.sh` daily. It only rebuilds when something
changed and logs to `update.log`. For example, with systemd:

```ini
# /etc/systemd/system/arm-ref-update.service
[Service]
Type=oneshot
User=you
ExecStart=/path/to/arm-ref/update.sh

# /etc/systemd/system/arm-ref-update.timer
[Timer]
OnCalendar=daily
Persistent=true
[Install]
WantedBy=timers.target
```

## Serving

`site/` is plain static files. Any web server works (`python3 -m http.server`, Caddy `file_server`, nginx); the PDFs
are reached through the `site/pdf` symlink, so let the server follow symlinks or map `/pdf/` to `ARMREF_PDF_DIR`.
Keep it private (see above).

## Licence

The scripts are MIT-licensed (see `LICENSE`). The data they download keeps its own licence, listed in the Sources
table above.
