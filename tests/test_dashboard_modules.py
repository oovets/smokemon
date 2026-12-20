"""The dashboard's static files: what the shell loads, what the modules import, what the hub serves.

There is no build step, so a typo in an import path or a file the hub refuses to serve only
shows up as a blank page in a browser. These checks catch that from the source tree alone.
"""

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from smokemon import hubapi

STATIC = Path(hubapi.__file__).with_name("static")
MODULES = sorted(STATIC.rglob("*.mjs"))
IMPORT = re.compile(r'(?:\bimport|\bexport)\b[^"\';]*?\bfrom\s*["\']([^"\']+)["\']|\bimport\s*["\']([^"\']+)["\']')


def _served_name(path: Path) -> str:
    return path.relative_to(STATIC).as_posix()


def test_there_are_modules_to_check():
    assert {"js/app.mjs", "vendor/preact.mjs", "vendor/hooks.mjs", "vendor/htm.mjs"} <= {_served_name(p) for p in MODULES}


@pytest.mark.parametrize("module", MODULES, ids=_served_name)
def test_every_import_resolves_to_a_file_the_hub_serves(module):
    specs = [a or b for a, b in IMPORT.findall(module.read_text())]
    for spec in specs:
        # Bare specifiers ("preact") need an import map, which the page does not have.
        assert spec.startswith("./") or spec.startswith("../"), f"{module.name} imports {spec!r}"
        target = (module.parent / spec).resolve()
        assert target.is_file(), f"{module.name} imports missing {spec}"
        assert hubapi.static_asset(_served_name(target)) is not None, f"hub would not serve {spec}"


def test_the_shell_loads_only_served_assets_and_nothing_inline():
    html = (STATIC / "dashboard.html").read_text()
    refs = re.findall(r'(?:src|href)="/static/([^"]+)"', html)
    assert "js/app.mjs" in refs and "dashboard.css" in refs
    for ref in refs:
        assert hubapi.static_asset(ref) is not None, ref
    # DASHBOARD_CSP allows no inline script or style.
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "inline <script> would be blocked by the CSP"
    assert "<style" not in html and "style=" not in html, "inline styles would be blocked by the CSP"


@pytest.mark.parametrize("name", [
    "", "app.mjs/", "../hub.py", "js/../../hub.py", "js/%2e%2e/hub.py", "install-node.sh",
    "node.service", "dashboard.html", "vendor/VERSIONS", "vendor/LICENSE-htm", ".hidden.mjs",
    "fonts/FONTS", "fonts/LICENSE-plex", "fonts/archivo.ttf",
    "js/App.mjs", "js//app.mjs", "/js/app.mjs", "js\\app.mjs", "js/app.mjs?x=1",
])
def test_static_asset_refuses_anything_but_served_files_inside_static(name):
    assert hubapi.static_asset(name) is None


def test_static_asset_types():
    body, ctype = hubapi.static_asset("js/app.mjs")
    assert ctype == "text/javascript; charset=utf-8" and b"import" in body
    assert hubapi.static_asset("dashboard.css")[1] == "text/css; charset=utf-8"
    assert hubapi.static_asset("fonts/archivo.woff2")[1] == "font/woff2"
    assert hubapi.static_asset("js/not-there.mjs") is None


@pytest.mark.parametrize(("folder", "record", "expected"), [
    ("vendor", "VERSIONS", {"preact.mjs", "hooks.mjs", "htm.mjs"}),
    ("fonts", "FONTS", {"archivo.woff2", "plex-sans-400.woff2", "plex-sans-600.woff2",
                        "plex-mono-400.woff2", "plex-mono-600.woff2"}),
])
def test_vendored_files_match_the_recorded_checksums(folder, record, expected):
    """scripts/vendor-preact.sh and scripts/vendor-fonts.sh record sha256 sums; a hand edit to
    a vendored file shows up here."""
    sums = dict(reversed(line.split()) for line in (STATIC / folder / record).read_text().splitlines()
                if re.fullmatch(r"[0-9a-f]{64}  \S+", line))
    assert set(sums) == expected
    for name, digest in sums.items():
        assert hashlib.sha256((STATIC / folder / name).read_bytes()).hexdigest() == digest, name


def test_every_font_the_stylesheet_names_is_served():
    css = (STATIC / "dashboard.css").read_text()
    fonts = re.findall(r"url\(/static/([^)]+)\)", css)
    assert len(fonts) == 5
    for name in fonts:
        assert hubapi.static_asset(name) == ((STATIC / name).read_bytes(), "font/woff2"), name


def test_modules_parse():
    node = shutil.which("node")
    if not node:
        pytest.skip("Parsing the dashboard modules requires Node.js")
    for module in MODULES:
        subprocess.run([node, "--check", str(module)], check=True, capture_output=True, timeout=20)
