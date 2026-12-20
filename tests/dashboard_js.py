"""Run the dashboard's ES modules under Node, for tests that check render output.

The dashboard has no build step: smokemon/static/js/*.mjs is exactly what the browser loads.
Pure render functions there return Preact elements, and tests/js/render.mjs turns those into
HTML so tests can assert on escaping and wording without a browser. Skips when Node.js is
not installed, like the other render regressions.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "smokemon" / "static"


def run_module(code: str, data) -> object:
    """Run `code` as an ES module with `input` bound to `data`; return what it prints as JSON.

    `code` may import dashboard modules as "@/js/<name>.mjs" and the serializer as
    "@render"; both are rewritten to file URLs."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Rendering the dashboard modules requires Node.js")
    code = (code.replace('"@/', '"' + STATIC.as_uri() + "/")
                .replace('"@render"', '"' + (ROOT / "tests" / "js" / "render.mjs").as_uri() + '"'))
    prelude = 'const input = JSON.parse(require("fs").readFileSync(0, "utf8"));\n'
    # `require` is not defined in ES modules; createRequire restores it for reading stdin.
    prelude = 'import { createRequire } from "node:module"; const require = createRequire(import.meta.url);\n' + prelude
    out = subprocess.check_output([node, "--input-type=module", "-e", prelude + code],
                                  input=json.dumps(data), text=True, timeout=20)
    return json.loads(out)
