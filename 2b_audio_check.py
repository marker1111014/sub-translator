#!/usr/bin/env python3
"""選用步驟 2b：預設使用本機 ReazonSpeech ja-en Zipformer INT8（sherpa-onnx）轉錄女主配音逐字稿，供翻譯階段交叉校對 OCR。"""
from __future__ import annotations

import argparse
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from common import get_work_dir, load_config, save_json


def _run_local_reazonspeech(video_path: Path, aud_cfg: dict[str, Any], work_dir: Path, out_path: Path) -> Path | None:
    import sherpa_onnx
    import soundfile as sf

    model_dir = Path(str(aud_cfg.get("model_dir", "/app/models/reazonspeech-ja-en-int8")))
    enc = model_dir / "encoder-epoch-35-avg-1.int8.onnx"
    dec = model_dir / "decoder-epoch-35-avg-1.int8.onnx"
    joi = model_dir / "joiner-epoch-35-avg-1.int8.onnx"
    tok = model_dir / "tokens.txt"
    for p in (enc, dec, joi, tok):
        if not p.exists():
            print(f"[2b] [警告] 找不到本地語音模型檔：{p}，自動略過語音校對。")
            return None

    num_threads = int(aud_cfg.get("num_threads", 2))
    chunk_sec = int(aud_cfg.get("chunk_sec", 12))
    wav_path = work_dir / "audio_16k.wav"

    print(f"[2b] 抽取 16kHz 單聲道音軌：{video_path.name}")
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(video_path),
            "-vn", "-ac", "1", "-ar", "16000",
            str(wav_path),
        ],
        check=True,
    )

    t0 = time.monotonic()
    print(f"[2b] 開始本機 ReazonSpeech ja-en INT8 語音辨識（threads={num_threads}）...")
    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(enc),
        decoder=str(dec),
        joiner=str(joi),
        tokens=str(tok),
        num_threads=num_threads,
    )

    try:
        audio, sr = sf.read(str(wav_path), dtype="float32")
        chunk_len = chunk_sec * sr
        segs: list[dict[str, Any]] = []
        for i in range(0, len(audio), chunk_len):
            seg = audio[i : i + chunk_len]
            if len(seg) < sr // 2:
                continue
            s = recognizer.create_stream()
            s.accept_waveform(sr, seg)
            recognizer.decode_stream(s)
            txt = str(s.result.text or "").strip()
            if txt:
                segs.append(
                    {
                        "start": round(i / sr, 3),
                        "end": round((i + len(seg)) / sr, 3),
                        "text": txt,
                    }
                )
        save_json(out_path, segs)
        dt = time.monotonic() - t0
        print(f"[2b] 本地語音辨識完成！共 {len(segs)} 段，耗時 {dt:.1f}s → {out_path}")
        return out_path
    except Exception as err:
        print(f"[2b] [警告] 本地語音辨識失敗（自動略過，不影響翻譯）：{err}")
        return None
    finally:
        if wav_path.exists():
            wav_path.unlink()


def run_audio_asr(video_path: Path, config: dict[str, Any], work_dir: Path) -> Path | None:
    aud_cfg = config.get("audio", {})
    if not bool(aud_cfg.get("enabled", False)):
        return None

    out_path = work_dir / "audio_jp.json"
    if out_path.exists():
        print(f"[2b] 沿用既有語音逐字稿：{out_path}")
        return out_path

    provider = str(aud_cfg.get("provider", "local_reazonspeech")).lower()
    if provider == "local_reazonspeech":
        return _run_local_reazonspeech(video_path, aud_cfg, work_dir, out_path)

    # 保留 OpenAI 相容 API 模式作為備選
    from openai import OpenAI

    env_name = str(aud_cfg.get("api_key_env", "AUDIO_API_KEY"))
    api_key = os.environ.get(env_name, "").strip()
    if not api_key:
        print(f"[2b] 已啟用語音校對，但找不到環境變數 {env_name}，自動略過。")
        return None
    mp3_path = work_dir / "audio_16k.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(mp3_path)],
        check=True,
    )
    client = OpenAI(api_key=api_key, base_url=str(aud_cfg.get("base_url", "https://api.openai.com/v1")), timeout=180, max_retries=2)
    try:
        with open(mp3_path, "rb") as f:
            resp = client.audio.transcriptions.create(
                model=str(aud_cfg.get("model", "gpt-4o-mini-transcribe")),
                file=f,
                language=str(aud_cfg.get("language", "ja")),
                response_format="verbose_json",
            )
        segs = []
        for s in getattr(resp, "segments", None) or []:
            start = float(s.get("start", 0.0) if isinstance(s, dict) else getattr(s, "start", 0.0))
            end = float(s.get("end", 0.0) if isinstance(s, dict) else getattr(s, "end", 0.0))
            txt = str(s.get("text", "") if isinstance(s, dict) else getattr(s, "text", "")).strip()
            if txt:
                segs.append({"start": round(start, 3), "end": round(end, 3), "text": txt})
        save_json(out_path, segs)
        print(f"[2b] API 語音逐字稿完成！共 {len(segs)} 段 → {out_path}")
        return out_path
    except Exception as err:
        print(f"[2b] [警告] API 語音辨識失敗（自動略過）：{err}")
        return None
    finally:
        if mp3_path.exists():
            mp3_path.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description="選用步驟 2b：語音逐字稿交叉校對")
    parser.add_argument("video", help="影片檔案路徑")
    parser.add_argument("-c", "--config", default="config.yaml", help="設定檔路徑")
    args = parser.parse_args()
    cfg = load_config(args.config)
    wd = get_work_dir(Path(args.video), cfg)
    run_audio_asr(Path(args.video), cfg, wd)


if __name__ == "__main__":
    main()
