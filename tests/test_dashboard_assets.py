"""Content-versioned modules across the unpacked and zipapp dashboard."""

import re
import zipfile
from http.client import HTTPResponse
from importlib import resources
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urljoin

import pytest

from smokemon import hub, hubapi

STATIC = Path(hubapi.__file__).with_name("static")


def _version():
    page = hubapi.dashboard_html(versioned=True)
    paths = re.findall(r'(?:src|href)="/static/([^"]+)"', page)
    version = next(p.split("/")[0] for p in paths if p.endswith("js/app.mjs"))
    assert version.startswith("v-")
    assert paths.count(f"{version}/js/app.mjs") == 2  # modulepreload and script agree
    assert f"{version}/dashboard.css" in paths and f"{version}/hardware.css" in paths
    return version


def test_versioned_modules_resolve_relative_imports_and_legacy_urls():
    version = _version()
    for path in STATIC.rglob("*"):
        if path.suffix not in (".mjs", ".css"):
            continue
        name = path.relative_to(STATIC).as_posix()
        url = f"{version}/{name}"
        asset = hubapi.static_asset(name)
        assert hubapi.dashboard_asset(url) == (*asset, True)
        assert hubapi.dashboard_asset(name) == (*asset, False)
        for spec in re.findall(r"""\bfrom\s*["'](\.[^"']+\.mjs)["']""", path.read_text("utf-8")):
            target = urljoin(url, spec)
            assert target.startswith(version + "/") and hubapi.dashboard_asset(target)[2]
    assert hubapi.dashboard_asset("fonts/archivo.woff2")[2] is False


def test_versioned_urls_preserve_file_boundaries():
    version = _version()
    for path in ("../hub.py", "js/../dashboard.css", "js/%2e%2e/hub.py", "js//app.mjs", "install-node.sh",
                 "fonts/archivo.woff2", "dashboard.html", "vendor/VERSIONS", "js/absent.mjs"):
        assert hubapi.dashboard_asset(f"{version}/{path}") is None
    assert hubapi.dashboard_asset("v-stale/js/app.mjs") is None


def _get(path):
    """Run the HTTP handler against a single browser request in memory."""
    sock = Mock()
    sock.makefile.return_value = BytesIO(f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
    hub.Handler(sock, ("127.0.0.1", 1234), None)
    sock.makefile.return_value = BytesIO(b"".join(call.args[0] for call in sock.sendall.call_args_list))
    with HTTPResponse(sock) as response:
        response.begin()
        return response.status, response.headers, response.read()


def test_browser_can_reuse_versioned_code_but_always_refreshes_the_shell():
    status, headers, body = _get("/")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert "script-src 'self'" in headers["Content-Security-Policy"]
    version = _version()
    assert f'"/static/{version}/js/app.mjs"' in body.decode()
    for path in ("js/app.mjs", "vendor/preact.mjs", "dashboard.css"):
        status, headers, body = _get(f"/static/{version}/{path}")
        assert status == 200 and body == (STATIC / path).read_bytes()
        assert headers.get_all("Cache-Control") == ["public, max-age=31536000, immutable"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert _get(f"/static/{path}")[1]["Cache-Control"] == "no-store"
    assert _get("/static/fonts/archivo.woff2")[1]["Cache-Control"] == "public, max-age=86400"
    assert _get("/static/v-stale/js/app.mjs")[0] == 404


@pytest.mark.parametrize("changed", ["vendor/preact.mjs", "js/overview.mjs", "hardware.css"])
def test_version_covers_the_entire_code_snapshot_in_a_zipapp(tmp_path, monkeypatch, changed):
    original = _version()
    bundle = tmp_path / "test.pyz"
    with zipfile.ZipFile(bundle, "w") as archive:
        for path in STATIC.rglob("*"):
            if path.name == "dashboard.html" or path.suffix in (".mjs", ".css"):
                name = path.relative_to(STATIC).as_posix()
                archive.writestr("smokemon/static/" + name, path.read_bytes() + (b"\n" if name == changed else b""))
    try:
        with zipfile.ZipFile(bundle) as archive:
            monkeypatch.setattr(resources, "files", lambda _: zipfile.Path(archive) / "smokemon")
            hubapi._dashboard_bundle.cache_clear()  # a fresh hub process
            new = _version()
            assert new != original
            assert hubapi.dashboard_asset(f"{original}/js/app.mjs") is None
        # A request served under this version always returns the bytes that were hashed.
        assert hubapi.dashboard_asset(f"{new}/{changed}")[0] == (STATIC / changed).read_bytes() + b"\n"
    finally:
        hubapi._dashboard_bundle.cache_clear()
