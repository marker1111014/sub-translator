#!/usr/bin/env python3
"""步驟 2c：使用純 NumPy/Pillow 對字幕文字內填像素直接進行 HSV 色相取樣（零額外依賴）。"""
from __future__ import annotations

import argparse
import io
import re
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from common import get_work_dir, load_config, load_json, save_json

_TAG_PREFIX_RE = re.compile(r"^\s*\[(左|中|右)(?:/([^\]]+))?\]\s*")

# 區域水平比例（涵蓋字幕常出現的三個區塊）
_POS_RANGES = {
    "左": (0.00, 0.42),
    "中": (0.25, 0.75),
    "右": (0.58, 1.00),
}


def _rgb_to_hsv(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """向量化 RGB(0..255) -> H(0..360), S(0..1), V(0..1)。"""
    arr = rgb.astype(np.float32) / 255.0
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    delta = cmax - cmin

    h = np.zeros_like(cmax)
    mask = delta > 1e-5
    mr = mask & (cmax == r)
    mg = mask & (cmax == g)
    mb = mask & (cmax == b)
    h[mr] = (60.0 * (((g[mr] - b[mr]) / delta[mr]) % 6.0))
    h[mg] = (60.0 * (((b[mg] - r[mg]) / delta[mg]) + 2.0))
    h[mb] = (60.0 * (((r[mb] - g[mb]) / delta[mb]) + 4.0))

    s = np.zeros_like(cmax)
    s[cmax > 1e-5] = delta[cmax > 1e-5] / cmax[cmax > 1e-5]
    return h, s, cmax


def _dilate_bool(mask: np.ndarray, radius: int = 3) -> np.ndarray:
    """純 NumPy 十字/方形膨脹（無需 OpenCV/SciPy）。"""
    out = mask.copy()
    h, w = mask.shape
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dy == 0 and dx == 0:
                continue
            y0, y1 = max(0, dy), h + min(0, dy)
            x0, x1 = max(0, dx), w + min(0, dx)
            out[y0:y1, x0:x1] |= mask[y0 - dy : y1 - dy, x0 - dx : x1 - dx]
    return out


def classify_hue(h_deg: float) -> str:
    if 38.0 <= h_deg < 75.0:
        return "黃"
    if 170.0 <= h_deg < 260.0:
        return "藍"
    if 75.0 <= h_deg < 170.0:
        return "綠"
    if 260.0 <= h_deg < 310.0:
        return "紫"
    if 18.0 <= h_deg < 38.0:
        return "橙"
    return "粉"


def detect_region_color(img: Image.Image, pos: str = "中", allowed: set[str] | None = None) -> tuple[str, dict[str, Any]]:
    """從指定水平區域擷取「黑色描邊內側的亮色文字像素」並做 HSV 色相投票。"""
    w, h = img.size
    x0_r, x1_r = _POS_RANGES.get(pos, (0.0, 1.0))
    crop = img.crop((int(w * x0_r), int(h * 0.03), int(w * x1_r), int(h * 0.97)))
    # 適度縮小加快 CPU 計算同時保留描邊銳利度
    max_w = 420
    if crop.width > max_w:
        scale = max_w / crop.width
        crop = crop.resize((max_w, max(2, int(crop.height * scale))), Image.Resampling.BILINEAR)

    rgb = np.asarray(crop.convert("RGB"))
    hh, ss, vv = _rgb_to_hsv(rgb)

    # 1. 深色外框／陰影像素（字幕描邊幾乎都是深黑或極暗色）
    dark = vv < 0.28
    # 2. 緊鄰深色外框的亮色文字內填候選像素
    near_dark = _dilate_bool(dark, radius=3)
    bright_fill = near_dark & (~dark) & (vv > 0.65)
    total_px = int(np.sum(bright_fill))
    if total_px < 40:
        # 退一步：直接採所有高亮度像素
        bright_fill = vv > 0.72
        total_px = int(np.sum(bright_fill))
    if total_px < 20:
        return "白", {"total_px": total_px, "sat_ratio": 0.0, "votes": {}}

    s_vals = ss[bright_fill]
    h_vals = hh[bright_fill]
    # 飽和度 > 0.32 視為有色文字（白字飽和度通常 < 0.18）
    sat_mask = s_vals > 0.32
    sat_count = int(np.sum(sat_mask))
    sat_ratio = sat_count / max(1, total_px)

    votes: dict[str, int] = {}
    for hv, sv in zip(h_vals[sat_mask], s_vals[sat_mask]):
        cname = classify_hue(float(hv))
        # 粉/橙容易與角色膚色重疊，自動要求較高飽和度 (>0.58) 才算真正有色字幕
        if cname in ("粉", "橙") and float(sv) < 0.58:
            continue
        if allowed and cname not in allowed:
            continue
        votes[cname] = votes.get(cname, 0) + 1

    info = {"total_px": total_px, "sat_ratio": round(sat_ratio, 3), "votes": votes}
    if not votes or sat_ratio < 0.14:
        return "白", info

    best_color, best_cnt = max(votes.items(), key=lambda kv: kv[1])
    if best_cnt / max(1, total_px) < 0.08:
        return "白", info
    return best_color, info


def extract_frame_at(video_path: Path, ts_sec: float) -> Image.Image:
    cmd = [
        "ffmpeg", "-v", "error", "-ss", f"{max(0.0, ts_sec):.3f}",
        "-i", str(video_path), "-frames:v", "1",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-",
    ]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    return Image.open(io.BytesIO(raw)).convert("RGB")


def run_color_detect(video_path: Path, config: dict[str, Any], work_dir: Path) -> Path | None:
    raw_path = work_dir / "raw_jp.json"
    tl_path = work_dir / "timeline.json"
    if not raw_path.exists() or not tl_path.exists():
        return None

    allowed_str = str(config.get("ocr", {}).get("allowed_colors", "")).strip()
    allowed = {c.strip() for c in allowed_str.replace("、", ",").split(",") if c.strip()} if allowed_str else None
    if allowed:
        allowed.discard("白")

    tl = {int(r["id"]): r for r in load_json(tl_path)}
    rows = load_json(raw_path)
    out_path = work_dir / "colors.json"
    color_map: dict[str, list[str]] = {}

    print(f"[2c] 開始像素 HSV 字幕辨色（共 {len(rows)} 段，限定色={allowed_str or '自動'}）...")
    detected = 0
    for idx, r in enumerate(rows, start=1):
        txt = str(r.get("text", "")).strip()
        if not txt:
            continue
        rid = int(r["id"])
        t = tl.get(rid)
        if not t:
            continue
        frame_file = work_dir / str(t.get("image", ""))
        if frame_file.exists():
            img = Image.open(frame_file).convert("RGB")
        else:
            mid_ts = (float(t["start"]) + float(t["end"])) / 2.0
            img = extract_frame_at(video_path, mid_ts)

        line_colors: list[str] = []
        for ln in txt.splitlines():
            m = _TAG_PREFIX_RE.match(ln)
            pos = m.group(1) if m else "中"
            c, _ = detect_region_color(img, pos=pos, allowed=allowed)
            line_colors.append(c)
        color_map[str(rid)] = line_colors
        detected += 1
        if idx % 100 == 0:
            print(f"      已辨色 {idx}/{len(rows)} 段")

    save_json(out_path, color_map)
    print(f"[2c] 完成 HSV 像素辨色！共 {detected} 段 → {out_path}")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="步驟 2c：像素 HSV 字幕辨色")
    parser.add_argument("video", help="影片檔案路徑")
    parser.add_argument("-c", "--config", default="config.yaml", help="設定檔路徑")
    args = parser.parse_args()
    cfg = load_config(args.config)
    wd = get_work_dir(Path(args.video), cfg)
    run_color_detect(Path(args.video), cfg, wd)


if __name__ == "__main__":
    main()
