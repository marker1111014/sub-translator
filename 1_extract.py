#!/usr/bin/env python3
"""步驟 1：使用 ffmpeg 串流裁切字幕區域（ROI），並用 NumPy 低記憶體去重產生時間軸。"""
from __future__ import annotations

import argparse
import io
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from common import get_work_dir, load_config, save_json


def require_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RuntimeError(
                f"找不到 {tool}，請先安裝：sudo apt update && sudo apt install -y ffmpeg"
            )


def probe_video(video_path: Path) -> tuple[int, int, float]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height:format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    import json

    info = json.loads(res.stdout)
    stream = info["streams"][0]
    width = int(stream["width"])
    height = int(stream["height"])
    duration = float(info.get("format", {}).get("duration", 0.0))
    return width, height, duration


def compute_roi_pixels(width: int, height: int, roi: dict[str, float]) -> tuple[int, int, int, int]:
    x = max(0, min(width - 2, int(round(width * roi["x"]))))
    y = max(0, min(height - 2, int(round(height * roi["y"]))))
    w = max(2, min(width - x, int(round(width * roi["w"]))))
    h = max(2, min(height - y, int(round(height * roi["h"]))))
    # 偶數對齊
    w -= w % 2
    h -= h % 2
    return x, y, w, h


def save_preview(video_path: Path, config: dict[str, Any], work_dir: Path) -> Path:
    require_ffmpeg()
    width, height, duration = probe_video(video_path)
    x, y, w, h = compute_roi_pixels(width, height, config["extract"]["roi"])
    seek_sec = min(10.0, duration * 0.25) if duration > 0 else 0.0

    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-ss",
        f"{seek_sec:.2f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-",
    ]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle([x, y, x + w, y + h], outline="red", width=max(3, width // 320))
    out_path = work_dir / "preview_roi.jpg"
    img.save(out_path, quality=90)
    print(f"[preview] 已儲存預覽圖：{out_path}")
    print(f"[preview] 影片解析度 {width}x{height}，時長 {duration:.1f}s，ROI=({x}, {y}, {w}, {h})")
    return out_path


def _signature(img: Image.Image) -> np.ndarray:
    """依裁切框比例產生低解析灰階指紋（支援橫式與直式字幕），節省 CPU 與 RAM。"""
    if img.height > img.width:
        size = (48, 144)
    else:
        size = (160, 40)
    small = img.convert("L").resize(size, Image.Resampling.BILINEAR)
    return np.asarray(small, dtype=np.int16)


def _iter_mjpeg_frames(proc: subprocess.Popen[bytes]):
    """從 ffmpeg stdout pipe 串流切出 JPEG 影格（不在記憶體累積整部影片）。"""
    assert proc.stdout is not None
    buf = bytearray()
    while True:
        chunk = proc.stdout.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            start = buf.find(b"\xff\xd8")
            if start == -1:
                buf.clear()
                break
            end = buf.find(b"\xff\xd9", start + 2)
            if end == -1:
                if start > 0:
                    del buf[:start]
                break
            jpeg_bytes = bytes(buf[start : end + 2])
            del buf[: end + 2]
            yield jpeg_bytes


def extract_segments(video_path: Path, config: dict[str, Any], work_dir: Path) -> Path:
    require_ffmpeg()
    ext_cfg = config["extract"]
    fps = float(ext_cfg["fps"])
    diff_threshold = float(ext_cfg["diff_threshold"])
    min_dur = float(ext_cfg["min_duration_sec"])
    max_dur = float(ext_cfg.get("max_segment_sec", 2.5))
    max_w = int(ext_cfg.get("max_frame_width", 1024))
    max_h = int(ext_cfg.get("max_frame_height", 960))
    jpeg_q = int(ext_cfg.get("jpeg_quality", 85))

    width, height, duration = probe_video(video_path)
    x, y, w, h = compute_roi_pixels(width, height, ext_cfg["roi"])
    scale = min(1.0, max_w / w, max_h / h)
    out_w = max(2, int(round(w * scale)) // 2 * 2)
    out_h = max(2, int(round(h * scale)) // 2 * 2)
    vf = f"fps={fps},crop={w}:{h}:{x}:{y},scale={out_w}:{out_h}"

    frames_dir = work_dir / "frames"
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/4] 開始抽幀去重：{video_path.name}")
    print(f"      解析度 {width}x{height} | 時長 {duration:.1f}s | fps={fps} | ROI=({x},{y},{w},{h})")

    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-an",
        "-vf",
        vf,
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "4",
        "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    raw_segments: list[dict[str, Any]] = []
    cur_start_idx = 0
    cur_sig: np.ndarray | None = None
    cur_frames: list[bytes] = []
    frame_idx = 0

    def flush_segment(end_idx: int) -> None:
        if not cur_frames:
            return
        start_sec = cur_start_idx / fps
        end_sec = end_idx / fps
        if end_sec - start_sec < min_dur:
            return
        # 取該段「正中間」的影格作為代表（避免開頭 0.0s 還沒出字幕或淡入中）
        rep_bytes = cur_frames[len(cur_frames) // 2]
        raw_segments.append(
            {
                "start": round(start_sec, 3),
                "end": round(end_sec, 3),
                "jpeg_bytes": rep_bytes,
            }
        )

    try:
        for jpeg_bytes in _iter_mjpeg_frames(proc):
            img = Image.open(io.BytesIO(jpeg_bytes))
            sig = _signature(img)
            if cur_sig is None:
                cur_start_idx = frame_idx
                cur_sig = sig
                cur_frames = [jpeg_bytes]
            else:
                diff = float(np.mean(np.abs(sig - cur_sig)))
                cur_dur = (frame_idx - cur_start_idx) / fps
                if diff > diff_threshold or cur_dur >= max_dur:
                    flush_segment(frame_idx)
                    cur_start_idx = frame_idx
                    cur_sig = sig
                    cur_frames = [jpeg_bytes]
                else:
                    cur_frames.append(jpeg_bytes)
            frame_idx += 1
            if frame_idx % 200 == 0:
                print(f"      已掃描 {frame_idx} 幀（約 {frame_idx / fps:.0f}s），暫存候選 {len(raw_segments)} 段")
        flush_segment(frame_idx)
    finally:
        if proc.stdout:
            proc.stdout.close()
        stderr = proc.stderr.read().decode("utf-8", errors="ignore") if proc.stderr else ""
        if proc.stderr:
            proc.stderr.close()
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg 執行失敗（code={ret}）：{stderr.strip()}")

    timeline: list[dict[str, Any]] = []
    for idx, seg in enumerate(raw_segments, start=1):
        img = Image.open(io.BytesIO(seg["jpeg_bytes"])).convert("RGB")
        fname = f"seg_{idx:04d}.jpg"
        img.save(frames_dir / fname, quality=jpeg_q)
        timeline.append(
            {
                "id": idx,
                "start": seg["start"],
                "end": seg["end"],
                "image": f"frames/{fname}",
            }
        )

    out_json = work_dir / "timeline.json"
    save_json(out_json, timeline)
    print(f"[1/4] 完成！共掃描 {frame_idx} 幀，輸出 {len(timeline)} 段字幕候選 → {out_json}")
    return out_json


def main() -> None:
    parser = argparse.ArgumentParser(description="步驟 1：擷取硬字幕影格並去重")
    parser.add_argument("video", help="影片檔案路徑")
    parser.add_argument("-c", "--config", default="config.yaml", help="設定檔路徑")
    parser.add_argument("--preview", action="store_true", help="只輸出一張 ROI 預覽圖")
    args = parser.parse_args()

    config = load_config(args.config)
    vp = Path(args.video)
    work_dir = get_work_dir(vp, config)
    if args.preview:
        save_preview(vp, config, work_dir)
    else:
        extract_segments(vp, config, work_dir)


if __name__ == "__main__":
    main()
