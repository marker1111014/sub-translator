#!/usr/bin/env python3
"""一鍵執行：抽幀去重 → VLM 拼圖 OCR → 兩階段上下文翻譯 → 匯出 .srt。"""
from __future__ import annotations

import argparse
import importlib.util
import shutil
import sys
from pathlib import Path

from common import get_work_dir, load_config


def _load_step_module(filename: str):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"無法載入模組：{path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> None:
    parser = argparse.ArgumentParser(description="日文硬字幕全自動翻譯管線（OpenAI 相容 API）")
    parser.add_argument("video", help="影片檔案路徑")
    parser.add_argument("-c", "--config", default="config.yaml", help="設定檔路徑")
    parser.add_argument("-o", "--output", default=None, help="輸出 .srt 路徑（預設與影片同目錄）")
    parser.add_argument("--preview", action="store_true", help="只輸出 ROI 紅框預覽圖（不呼叫 API）")
    parser.add_argument(
        "--start-step",
        type=int,
        choices=[1, 2, 3, 4],
        default=1,
        help="從第幾步開始執行（預設 1）",
    )
    parser.add_argument("--bilingual", action="store_true", help="匯出中＋日雙語字幕")
    parser.add_argument("--format", choices=["ass", "srt"], default=None, help="輸出格式（預設 ass）")
    parser.add_argument("--clean", action="store_true", help="匯出後刪除暫存圖片 frames/ 與 sheets/")
    args = parser.parse_args()

    vp = Path(args.video)
    if not vp.exists():
        print(f"錯誤：找不到影片檔案 {vp}", file=sys.stderr)
        sys.exit(1)

    config_path = Path(args.config)
    if not config_path.exists():
        config_path = Path(__file__).resolve().parent / args.config
    config = load_config(config_path)
    work_dir = get_work_dir(vp, config)
    print(f"工作目錄：{work_dir}")

    step1 = _load_step_module("1_extract.py")
    if args.preview:
        step1.save_preview(vp, config, work_dir)
        return

    if args.start_step <= 1:
        step1.extract_segments(vp, config, work_dir)
    # 快速預檢：若從第 1 步開始且尚無 raw_jp.json，先均勻抽 15 幀快篩有無內嵌字幕（結果直接存進 raw_jp.json，不浪費任何 API）
    if args.start_step <= 1 and not (work_dir / "raw_jp.json").exists():
        from common import RateLimiter, is_daily_quota_error, load_json, make_openai_client, save_json

        tl_path = work_dir / "timeline.json"
        if tl_path.exists():
            tl_rows = load_json(tl_path)
            if len(tl_rows) >= 15:
                step = max(1, len(tl_rows) // 15)
                sample_items = [tl_rows[i] for i in range(0, len(tl_rows), step)][:15]
                print(f"[預檢] 均勻抽樣 {len(sample_items)} 張畫面快篩有無內嵌字幕...")
                step2_mod = _load_step_module("2_ocr_vlm.py")
                api_cfg = dict(config["api"])
                ocr_cfg = config["ocr"]
                api_cfg["_allowed_colors"] = str(ocr_cfg.get("allowed_colors", "")).strip()
                client = make_openai_client(config, purpose="ocr")
                limiter = RateLimiter(api_cfg.get("min_request_interval_sec", 0.0))
                sample_results = []
                hits = 0
                for it in sample_items:
                    try:
                        res_rows = step2_mod._ocr_single_batch(
                            client, api_cfg["ocr_model"], api_cfg, [it], work_dir,
                            int(ocr_cfg.get("label_width", 100)),
                            int(ocr_cfg.get("row_gap", 6)),
                            str(ocr_cfg.get("layout", "auto")),
                            None, limiter,
                        )
                        sample_results.extend(res_rows)
                        if any(str(rr.get("text", "")).strip() for rr in res_rows):
                            hits += 1
                    except Exception as pe:
                        if is_daily_quota_error(pe):
                            print(f"[額度耗盡] 預檢偵測到每日免費額度已用完，自動暫停整個佇列：{pe}")
                            raise SystemExit(75)
                        print(f"[預檢] 單張快篩失敗（視為不確定的保留）：{pe}")
                        hits += 1  # API 異常時絕不誤跳過影片
                if sample_results:
                    save_json(work_dir / "raw_jp.json", sorted(sample_results, key=lambda x: int(x["id"])))
                if hits == 0:
                    print("[預檢] 15 張抽樣皆未發現內嵌字幕，再確認有無語音...")
                    audio_hits = 0
                    if bool(config.get("audio", {}).get("enabled", False)):
                        step2b_mod = _load_step_module("2b_audio_check.py")
                        ap = step2b_mod.run_audio_asr(vp, config, work_dir)
                        if ap and ap.exists():
                            audio_hits = len(load_json(ap))
                    if audio_hits < 2:
                        from common import add_no_sub
                        add_no_sub(vp, config)
                        print(f"[略過] 此影片未偵測到內嵌字幕且語音段數過少（{audio_hits} 段），已自動標記「無字幕」並略過。")
                        for sub in ("frames", "sheets"):
                            sp = work_dir / sub
                            if sp.exists():
                                shutil.rmtree(sp)
                        return
                    print(f"[預檢] 雖無內嵌字幕，但偵測到 {audio_hits} 段語音，繼續處理。")
                else:
                    print(f"[預檢] 命中 {hits}/{len(sample_items)} 張有字幕，繼續執行完整 OCR（已快取這 15 張結果）！")

    if args.start_step <= 2:
        step2 = _load_step_module("2_ocr_vlm.py")
        step2.run_ocr(vp, config, work_dir)
        raw_p = work_dir / "raw_jp.json"
        if raw_p.exists():
            from common import add_no_sub, load_json as _lj
            if not any(str(x.get("text", "")).strip() for x in _lj(raw_p)):
                add_no_sub(vp, config)
                print("[標記] 完整 OCR 結果皆為空白，已自動標記「無字幕」。")
    if args.start_step <= 3 and bool(config.get("audio", {}).get("enabled", False)):
        step2b = _load_step_module("2b_audio_check.py")
        step2b.run_audio_asr(vp, config, work_dir)
    out_cfg = config.get("output", {})
    need_color_detect = (str(out_cfg.get("layout_mode", "position")).lower() != "position") or bool(out_cfg.get("colorize", False))
    if need_color_detect and (args.start_step <= 2 or (args.start_step <= 4 and not (work_dir / "colors.json").exists())):
        if (work_dir / "raw_jp.json").exists():
            step2c = _load_step_module("2c_color_detect.py")
            step2c.run_color_detect(vp, config, work_dir)
    if args.start_step <= 3:
        step3 = _load_step_module("3_translate.py")
        step3.run_translate(vp, config, work_dir)
    if args.start_step <= 4:
        step4 = _load_step_module("4_export_srt.py")
        out = Path(args.output) if args.output else None
        step4.export_srt(
            vp,
            config,
            work_dir,
            output_path=out,
            bilingual=True if args.bilingual else None,
            fmt=args.format,
        )

    should_clean = args.clean or bool(config.get("output", {}).get("clean_frames_after", False))
    if should_clean:
        for sub in ("frames", "sheets"):
            p = work_dir / sub
            if p.exists():
                shutil.rmtree(p)
        print("已清理暫存圖片 frames/ 與 sheets/。")


if __name__ == "__main__":
    main()
