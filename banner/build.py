#!/usr/bin/env python3
"""导出 banner：按 banner.html 实际用到的字，从 fontsource 包里挑出覆盖这些字的 woff2 分片，
再用 Chromium 以 4 倍像素密度截图，得到 4456×2560 的 PNG。

用法（仓库根目录）：
    cd /tmp && npm pack @fontsource/noto-serif-sc @fontsource/noto-sans-sc   # 只需一次
    PA_FONTSOURCE=/tmp .venv/bin/python banner/build.py

依赖：Playwright 的 Chromium（PA_CHROME 指向可执行文件）和 node 上的 playwright-core（PA_PLAYWRIGHT）。
"""

from __future__ import annotations

import html.parser
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONTS = HERE / "fonts"
OUT = HERE / "steward-banner.png"
SOURCE = Path(os.environ.get("PA_FONTSOURCE", "/tmp"))
CHROME = os.environ.get("PA_CHROME", "/root/.cache/ms-playwright/chromium-1255/chrome-linux64/chrome")
PLAYWRIGHT = os.environ.get(
    "PA_PLAYWRIGHT", "/root/.npm/_npx/cf99be9577e05ac3/node_modules/playwright-core/index.mjs"
)
WANT = {
    "noto-serif-sc": (600, 700, 900),
    "noto-sans-sc": (400, 500, 600),
}


class _Text(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.chars: set[str] = set()

    def handle_data(self, data: str) -> None:
        self.chars.update(data)


def used_chars() -> set[int]:
    parser = _Text()
    parser.feed((HERE / "banner.html").read_text(encoding="utf-8"))
    return {ord(c) for c in parser.chars if not c.isspace()} | {0x20, 0xA0}


def _ranges(spec: str) -> list[tuple[int, int]]:
    out = []
    for part in spec.split(","):
        part = part.strip().upper().removeprefix("U+")
        if "-" in part:
            a, b = part.split("-")
            out.append((int(a, 16), int(b, 16)))
        elif "?" in part:
            out.append((int(part.replace("?", "0"), 16), int(part.replace("?", "F"), 16)))
        elif part:
            out.append((int(part, 16), int(part, 16)))
    return out


def package_dir(name: str, tmp: Path) -> Path:
    tgz = sorted(SOURCE.glob(f"fontsource-{name}-*.tgz"))
    if not tgz:
        raise SystemExit(f"缺少 {SOURCE}/fontsource-{name}-*.tgz，先执行 npm pack @fontsource/{name}")
    with tarfile.open(tgz[-1]) as tar:
        tar.extractall(tmp / name, filter="data")
    return tmp / name / "package"


def build_fonts() -> None:
    chars = used_chars()
    shutil.rmtree(FONTS, ignore_errors=True)
    FONTS.mkdir()
    css: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        for name, weights in WANT.items():
            pkg = package_dir(name, Path(tmp))
            for weight in weights:
                text = (pkg / f"{weight}.css").read_text(encoding="utf-8")
                for block in re.findall(r"@font-face\s*{[^}]*}", text):
                    rng = re.search(r"unicode-range:\s*([^;]+);", block)
                    src = re.search(r"url\(\./files/([^)]+\.woff2)\)", block)
                    family = re.search(r"font-family:\s*'([^']+)'", block)
                    if not (rng and src and family):
                        continue
                    if not any(lo <= c <= hi for c in chars for lo, hi in _ranges(rng.group(1))):
                        continue
                    shutil.copy(pkg / "files" / src.group(1), FONTS / src.group(1))
                    css.append(
                        f"@font-face{{font-family:'{family.group(1)}';font-weight:{weight};"
                        f"font-style:normal;font-display:block;src:url({src.group(1)}) format('woff2');"
                        f"unicode-range:{rng.group(1).strip()}}}"
                    )
    (FONTS / "fonts.css").write_text("\n".join(css) + "\n", encoding="utf-8")
    size = sum(p.stat().st_size for p in FONTS.iterdir()) / 1e6
    print(f"fonts {len(css)} 个分片 {size:.1f} MB")


RENDER = """
import { chromium } from %(pw)s;
const b = await chromium.launch({ executablePath: %(chrome)s });
const p = await b.newPage({ viewport: { width: 1114, height: 640 }, deviceScaleFactor: 4 });
await p.goto(%(url)s, { waitUntil: 'networkidle' });
await p.evaluate(() => document.fonts.ready);
await p.waitForTimeout(300);
await p.screenshot({ path: %(out)s });
await b.close();
"""


def render() -> None:
    import json

    script = RENDER % {
        "pw": json.dumps(PLAYWRIGHT),
        "chrome": json.dumps(CHROME),
        "url": json.dumps((HERE / "banner.html").as_uri()),
        "out": json.dumps(str(OUT)),
    }
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
        fh.write(script)
    try:
        subprocess.run(["node", fh.name], check=True, timeout=120)
    finally:
        os.unlink(fh.name)
    print(f"banner {OUT}")


if __name__ == "__main__":
    build_fonts()
    render()
