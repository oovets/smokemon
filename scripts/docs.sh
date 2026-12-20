#!/usr/bin/env bash
# Stage the repo-root markdown into docs/ for MkDocs, keeping the source of truth at
# the root. README.md becomes the site home (index.md). Run before `mkdocs build` or
# `mkdocs serve`; CI (.github/workflows/docs.yml) runs it too.
set -euo pipefail
cd "$(dirname "$0")/.."

mkdir -p docs
cp README.md docs/index.md
for f in INSTALL.md CONTRIBUTING.md SECURITY.md; do
    [ -f "$f" ] && cp "$f" "docs/$f"
done
# the package + probes deep-dives live next to the code (smokemon/); stage them as top-level
# pages so the site can link to them, same source-of-truth pattern as the root .md above.
[ -f smokemon/README.md ] && cp smokemon/README.md docs/package.md
[ -f smokemon/probes/README.md ] && cp smokemon/probes/README.md docs/probes.md

# Rewrite repo-relative links for the SITE BUILD ONLY (the root .md keep their GitHub-correct
# links). README.md is the site home, so it becomes index.md; files that are not staged into
# docs/ (LICENSE, pyproject.toml) point at the GitHub blob instead. Keeps `mkdocs build
# --strict` clean - any remaining "link not found" warning is then a real broken link.
# Restrict transformations to generated pages. Source files already in docs/
# must survive a local preview byte-for-byte, including on macOS.
python3 - <<'PY'
import re
from pathlib import Path

blob = "https://github.com/oovets/smokemon/blob/main"
links = {
    "README.md": "index.md",
    "smokemon/probes/README.md": "probes.md",
    "smokemon/README.md": "package.md",
    "../README.md": "index.md",
    "../INSTALL.md": "INSTALL.md",
    "probes/README.md": "probes.md",
    "pyproject.toml": f"{blob}/pyproject.toml",
    "LICENSE": f"{blob}/LICENSE",
}

SHELL = {"curl", "sudo", "git", "python", "python3", "pip", "brew", "cp", "sed", "awk", "for",
         "while", "ssh", "systemctl", "ss", "getcap", "mkdir", "tee", "alias",
         "export", "smoke", "smokeincidents", "journalctl", "scp", "bash",
         "sh", "cd", "ls", "cat", "echo", "sysctl", "setcap", "rm", "chmod", "chown", "apt"}
BOX = set("│┌┐└┘├┤┬┴┼─►▶▸→╴╶")
ALERT = {"NOTE": "note", "TIP": "tip", "IMPORTANT": "info", "WARNING": "warning", "CAUTION": "danger"}
alert_re = re.compile(r"^>\s*\[!(\w+)\]\s*$")


def choose(block):
    content = [l for l in block if l.strip()]
    if not content:
        return "text"
    first = content[0].lstrip()
    if first.startswith("$ "):
        return "console"
    joined = "\n".join(block)
    if "==" in joined or any(c in joined for c in BOX):
        return "text"                                  # ASCII reference panel / diagram
    gappy = sum(1 for l in content if re.search(r"\S {2,}\S", l))
    if gappy * 2 >= len(content):
        return "text"                                  # aligned label/description table
    return "bash" if re.split(r"\s+", first)[0] in SHELL else "text"


for name in ("index", "INSTALL", "CONTRIBUTING", "SECURITY", "package", "probes"):
    path = Path("docs", name + ".md")
    if not path.exists():
        continue
    text = path.read_text(encoding="utf-8")
    for old, new in links.items():
        text = text.replace(f"]({old})", f"]({new})")
    text = re.sub(r"\]\((?:\.\./)*docs/", "](", text)
    lines = text.split("\n")
    out, i, n = [], 0, len(lines)
    while i < n:
        line = lines[i]
        m = alert_re.match(line)
        if m and m.group(1).upper() in ALERT:
            i += 1
            body = []
            while i < n and lines[i].startswith(">"):
                body.append(re.sub(r"^>\s?", "", lines[i]))
                i += 1
            out.append(f"!!! {ALERT[m.group(1).upper()]}")
            out.append("")
            out.extend(("    " + b) if b.strip() else "" for b in body)
            out.append("")
            continue
        if line.lstrip().startswith("```"):
            opener = line.strip()
            block, j = [], i + 1
            while j < n and not lines[j].lstrip().startswith("```"):
                block.append(lines[j])
                j += 1
            out.append(opener if opener != "```" else "```" + choose(block))
            out.extend(block)
            if j < n:
                out.append(lines[j])
            i = j + 1
            continue
        out.append(line)
        i += 1
    path.write_text("\n".join(out), encoding="utf-8")
PY

# Stamp the latest commit date + short SHA onto the rendered home page so the site shows
# when it was last updated (site build only; README.md on GitHub stays clean).
stamp="last updated: $(git log -1 --format=%cd --date=short) (commit $(git rev-parse --short HEAD))"
printf '\n\n```\n%s\n```\n' "$stamp" >> docs/index.md

echo "staged docs/: $(cd docs && ls *.md | tr '\n' ' ')"
