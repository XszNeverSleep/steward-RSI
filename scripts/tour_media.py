#!/usr/bin/env python3
"""把演示录屏转成网页能播的 mp4，并按章节表切封面、章节缩略图与导览配图。

源码通常是手机/电脑录屏（HEVC + AAC 的 mp4），Chromium 解不了 HEVC，所以先转成
H.264（yuv420p, faststart），再按 `site/index.html` 里 `<script id="tour-data">`
的章节起点各切一张缩略图。

用法
    PA_FFMPEG=/path/to/ffmpeg python3 scripts/tour_media.py 源片.mp4

产物
    site/assets/demo.mp4           H.264 High/AAC，保持源分辨率，CRF 18（PA_TOUR_CRF 可调）
    site/assets/poster.jpg         封面
    site/assets/chapters/dNN.jpg   每章一张 320x180 缩略图
    site/assets/steps/NN.png       导览正文的配图（已去掉浏览器边框）
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "site" / "assets"
INDEX = ROOT / "site" / "index.html"
FFMPEG = os.environ.get("PA_FFMPEG", "ffmpeg")

# 录屏里应用窗口在画面中的位置（以 1440x930 为基准的像素），用来裁掉标签页与地址栏；
# 实际裁剪时按帧尺寸等比换算。
CROP = (11, 88, 1426, 928)
CROP_BASE = (1440, 930)

# 录屏以文字为主，压得狠了字边会糊：保持源分辨率，CRF 18。
CRF = os.environ.get("PA_TOUR_CRF", "18")

# 源片经过微信二次压缩，字边发软；网页里又会缩到约 800px 显示，再软一层。
# 只对亮度做一次中等强度的 unsharp 补回字边，色度不动，避免彩边。
SHARPEN = os.environ.get("PA_TOUR_SHARPEN", "1.2")


def crop_box(im: Image.Image) -> tuple[int, int, int, int]:
    sx, sy = im.width / CROP_BASE[0], im.height / CROP_BASE[1]
    l, t, r, b = CROP
    return round(l * sx), round(t * sy), round(r * sx), round(b * sy)

# 章节缩略图的取帧时间（秒）：章节起点常在转场里，按内容挑一帧更稳。
THUMB_AT = {
    1: 4, 2: 43, 3: 50, 4: 60, 5: 98, 6: 110, 7: 120, 8: 126,
    9: 142, 10: 162, 11: 192, 12: 214, 13: 254, 14: 266, 15: 296, 16: 321,
}

# 导览正文的配图：输出名 -> 取帧时间（秒）
STEPS = {
    "01": 8,
    "02": 120,
    "03": 98,
    "04": 168,
    "05": 232,
    "06": 306,
}


def run(*args: str) -> None:
    proc = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", *args])
    if proc.returncode != 0:
        raise SystemExit(f"ffmpeg 失败：{' '.join(args)}")


def probe(path: Path) -> tuple[int, int]:
    out = subprocess.run(
        [FFMPEG, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
    ).stderr
    m = re.search(r"Video: .*?, (\d+)x(\d+)", out)
    if not m:
        raise SystemExit("读不出视频尺寸")
    return int(m.group(1)), int(m.group(2))


def grab(src: Path, seconds: float, dest: Path) -> Image.Image:
    dest.parent.mkdir(parents=True, exist_ok=True)
    run("-y", "-ss", f"{seconds}", "-i", str(src), "-frames:v", "1", str(dest))
    return Image.open(dest).convert("RGB")


def chapters() -> list[dict]:
    html = INDEX.read_text(encoding="utf-8")
    m = re.search(
        r'<script type="application/json" id="tour-data">(.*?)</script>', html, re.S
    )
    if not m:
        raise SystemExit("index.html 里找不到 tour-data")
    return json.loads(m.group(1)).get("chapters", [])


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("用法：tour_media.py 源片.mp4")
    src = Path(sys.argv[1]).resolve()
    if not src.exists():
        raise SystemExit(f"找不到 {src}")

    width, height = probe(src)
    target_w, target_h = width - width % 2, height - height % 2
    out = ASSETS / "demo.mp4"
    vf = f"scale={target_w}:{target_h}:flags=lanczos"
    if float(SHARPEN) > 0:
        vf += f",unsharp=5:5:{SHARPEN}:5:5:0"
    run(
        "-y", "-i", str(src),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "slow", "-crf", CRF, "-tune", "animation",
        "-pix_fmt", "yuv420p", "-profile:v", "high",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(out),
    )
    print(f"demo.mp4 {out.stat().st_size / 1e6:.1f} MB  {target_w}x{target_h}  crf {CRF}  sharpen {SHARPEN}")

    poster = grab(src, 18, ASSETS / "poster.jpg")
    poster.save(ASSETS / "poster.jpg", "JPEG", quality=90)

    tmp = Path("/tmp/tour-frame.png")
    for i, c in enumerate(chapters(), 1):
        at = THUMB_AT.get(i, c["start"] + 4)
        best = grab(src, at, tmp)
        best = best.crop(crop_box(best))
        w, h = best.size
        side = min(w, int(h * 16 / 9))
        best = best.crop(((w - side) // 2, 0, (w + side) // 2, int(side * 9 / 16)))
        best.resize((320, 180), Image.LANCZOS).save(
            ASSETS / "chapters" / f"d{i:02d}.jpg", "JPEG", quality=84
        )
    print(f"chapters {len(chapters())} 张")

    (ASSETS / "steps").mkdir(parents=True, exist_ok=True)
    for name, sec in STEPS.items():
        im = grab(src, sec, tmp)
        im = im.crop(crop_box(im))
        w = min(1600, im.width)
        im.resize((w, round(w * im.height / im.width)), Image.LANCZOS).save(
            ASSETS / "steps" / f"{name}.png", "PNG", optimize=True
        )
    print(f"steps {len(STEPS)} 张")


if __name__ == "__main__":
    main()
