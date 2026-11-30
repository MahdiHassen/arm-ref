#!/bin/bash
# Fetch the AARCHMRS mirror (Arm releases quarterly) and rebuild the site only when it changed.
#   ./update.sh            normal run (e.g. from a daily timer)
#   ./update.sh --force    rebuild even if the data didn't change
# Settings (environment, or a local.env file next to this script):
#   ARMREF_PDF_DIR=./pdfs     where Arm's PDF manuals are kept      ARMREF_FETCH_PDFS=0  don't download PDFs
#   ARMREF_FETCH_XML=0        don't download Arm's XML descriptions  POPPLER_IMAGE=...    docker image with poppler
#   MANUALS_NOTE="..."        extra sentence on the manuals page
set -euo pipefail
cd "$(dirname "$0")"
if [ -f local.env ]; then set -a; . ./local.env; set +a; fi
REPO=https://kernel.googlesource.com/pub/scm/linux/kernel/git/maz/AARCHMRS
LOG=update.log
log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }

if [ ! -d data/.git ]; then
  log "cloning $REPO"
  git clone --quiet --depth 1 "$REPO" data
  changed=1
else
  before=$(git -C data rev-parse HEAD)
  git -C data fetch --quiet --depth 1 origin
  after=$(git -C data rev-parse FETCH_HEAD)
  if [ "$before" != "$after" ]; then
    git -C data reset --quiet --hard FETCH_HEAD
    changed=1
  else
    changed=0
  fi
fi

release=$(git -C data log -1 --format=%s)

# Descriptive text: Arm's XML for the same release (Arm proprietary notice: for your own private build only).
ver=$(echo "$release" | grep -oE '[0-9]{4}-[0-9]{2}' | tail -1)
have=$(cat xml/RELEASE 2>/dev/null || echo none)
if [ "${ARMREF_FETCH_XML:-1}" != 0 ] && [ -n "$ver" ] && [ "$ver" != "$have" ]; then
  P=https://developer.arm.com/-/cdn-downloads/permalink
  tmp=$(mktemp -d)
  if curl -fsSL -o "$tmp/isa.tgz" "$P/Exploration-Tools-A64-ISA/ISA_A64/ISA_A64_xml_A_profile-$ver.tar.gz" &&
     curl -fsSL -o "$tmp/sysreg.tar" "$P/Exploration-Tools-Arm-Architecture-System-Registers/SysReg/SysReg_xml_A_profile-$ver.tar.gz"; then
    mkdir -p "$tmp/xml/isa" "$tmp/xml/sysreg"
    tar xzf "$tmp/isa.tgz" --wildcards --strip-components=1 -C "$tmp/xml/isa" "ISA_A64_xml_A_profile-$ver/*.xml" 2>/dev/null || tar xf "$tmp/isa.tgz" --wildcards --strip-components=1 -C "$tmp/xml/isa" "ISA_A64_xml_A_profile-$ver/*.xml"
    tar xf "$tmp/sysreg.tar" --wildcards --strip-components=1 -C "$tmp/xml/sysreg" "SysReg_xml_A_profile-$ver/*.xml" 2>/dev/null || tar xzf "$tmp/sysreg.tar" --wildcards --strip-components=1 -C "$tmp/xml/sysreg" "SysReg_xml_A_profile-$ver/*.xml"
    rm -rf "$tmp/xml/isa"/diff-from* "$tmp/xml/sysreg"/diff-from*
    if [ "$(ls "$tmp/xml/isa" | wc -l)" -gt 1000 ] && [ "$(ls "$tmp/xml/sysreg" | wc -l)" -gt 1000 ]; then
      echo "$ver" > "$tmp/xml/RELEASE"
      rm -rf xml.old; [ -d xml ] && mv xml xml.old; mv "$tmp/xml" xml; rm -rf xml.old
      log "descriptions: Arm XML $ver"
      changed=1
    else
      log "descriptions: Arm XML $ver looked incomplete; keeping $have"
    fi
  else
    log "descriptions: Arm XML $ver not downloadable yet; keeping $have"
  fi
  rm -rf "$tmp"
fi
built=$(python3 -c 'import json;print(json.load(open("site/build-info.json"))["release"])' 2>/dev/null || echo none)
# Arm's PDF manuals: fetch new issues, re-index page anchors + FEAT_ definitions (pdfs.py)
pdfout=$(python3 pdfs.py 2>&1); echo "$pdfout" | tee -a "$LOG" | tail -1
if echo "$pdfout" | grep -q "downloading"; then changed=1; fi

if [ "$changed" = 1 ] || [ "${1:-}" = "--force" ] || [ "$built" != "$release" ]; then
  log "building $release (site had: $built)"
  python3 build.py 2>&1 | tee -a "$LOG"
else
  log "up to date: $release"
fi
