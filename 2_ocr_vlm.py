#!/usr/bin/env python3
"""步驟 2：將候選字幕截圖拼成 Contact Sheet，呼叫 OpenAI 相容 VLM 批次辨識日文原文。"""
from __future__ import annotations

import argparse
import base64
import io
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from common import (
    extract_json_payload,
    get_work_dir,
    load_config,
    load_json,
    RateLimiter,
    is_daily_quota_error,
    make_openai_client,
    save_json,
)

OCR_SYSTEM_PROMPT = """你是一個極其精準的日文字幕 OCR 轉錄助手。
畫面中**左側、中間、右側、上方、下方都可能同時出現不同角色的對話字幕**（尤其常見直排日文字幕分散在左右兩側）。

請務必**依序完整掃描整個畫面：左半邊 → 中間 → 右半邊**，把**每一個**看到的對話字幕或旁白全部轉錄出來，絕對不要只轉錄最顯眼的那一組！

規則：
1. 只轉錄實際看到的日文台詞原文；不要翻譯、不要腦補、不要改寫。
2. 日文直排（縱書）字幕請依「由上往下、由右往左」順序轉錄成一般橫排字串。
   **特別注意：絕對不要漏掉細小的英文字母（例如 AI 不要寫成 A）、數字、小假名（っ/ゃ/ゅ/ょ）、長音符（ー）與畫面邊緣的字幕。**
3. **請為每一組字幕加上畫面位置標籤**（同一位置通常是同一個角色，用來區分說話者）：
   - 偏左邊：`[左] 台詞`
   - 偏中間：`[中] 台詞`
   - 偏右邊：`[右] 台詞`
   - **辨識顏色請看文字本體的「內填顏色」**（不要看黑色描邊或背景反光）。統一使用：`白/紅/粉/橙/黃/綠/藍/紫`（青色／水藍請統一標 `藍`），例如 `[右/藍] 台詞`、`[左/黃] 台詞`、`[中/白] 台詞`。
4. 若同一張畫面有多組不同角色／位置的字幕，全部寫入 text，並用換行 `\n` 分隔（每組一行，各帶標籤）。
5. 如果畫面完全沒有任何字幕（純背景/黑屏/過場），text 請填 ""。
6. 如果文字被遮擋、模糊、或沒把握是否認錯，將 low_confidence 設為 true。
7. 嚴格只回傳 JSON 陣列，格式如下（不要加多餘說明文字）：
[
  {"id": 1, "text": "[右] 日文原文\n[左] 另一角色的日文原文", "low_confidence": false}
]"""


def _load_font(size: int = 24) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def build_contact_sheet(
    items: list[dict[str, Any]],
    work_dir: Path,
    label_width: int = 100,
    row_gap: int = 6,
    layout: str = "auto",
) -> Image.Image:
    imgs = [Image.open(work_dir / item["image"]).convert("RGB") for item in items]
    avg_w = sum(im.width for im in imgs) / len(imgs)
    avg_h = sum(im.height for im in imgs) / len(imgs)

    if layout == "auto":
        aspect = avg_w / max(1.0, avg_h)
        if avg_h > avg_w:
            # 直式高條狀截圖：左右並排
            effective_layout = "horizontal"
        elif aspect <= 2.4 and len(imgs) >= 4:
            # 全畫面／接近 16:9 截圖：2 欄格狀，讓每格保持高清晰度
            effective_layout = "grid"
        else:
            # 橫式寬條狀截圖：上下堆疊
            effective_layout = "vertical"
    else:
        effective_layout = layout

    font = _load_font(24)
    if effective_layout == "grid":
        cols = 2
        rows = (len(imgs) + cols - 1) // cols
        cell_w = max(im.width for im in imgs)
        cell_h = max(im.height for im in imgs)
        label_h = 38
        total_w = cols * cell_w + row_gap * (cols - 1)
        total_h = rows * (label_h + cell_h) + row_gap * (rows - 1)
        sheet = Image.new("RGB", (total_w, total_h), (24, 24, 24))
        draw = ImageDraw.Draw(sheet)

        for idx, (item, im) in enumerate(zip(items, imgs)):
            r, c = divmod(idx, cols)
            x0 = c * (cell_w + row_gap)
            y0 = r * (label_h + cell_h + row_gap)
            draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + label_h - 1], fill=(35, 35, 45))
            label = f"#{item['id']:04d}"
            draw.text((x0 + 10, y0 + 6), label, fill=(255, 220, 80), font=font)
            sheet.paste(im, (x0, y0 + label_h))
        return sheet

    if effective_layout == "horizontal":
        label_h = max(36, min(56, label_width // 2))
        max_h = max(im.height for im in imgs)
        total_w = sum(im.width for im in imgs) + row_gap * (len(imgs) - 1)
        sheet = Image.new("RGB", (total_w, label_h + max_h), (24, 24, 24))
        draw = ImageDraw.Draw(sheet)

        x_offset = 0
        for item, im in zip(items, imgs):
            draw.rectangle([x_offset, 0, x_offset + im.width - 1, label_h - 1], fill=(35, 35, 45))
            label = f"#{item['id']:04d}"
            draw.text((x_offset + 8, max(4, (label_h - 24) // 2)), label, fill=(255, 220, 80), font=font)
            sheet.paste(im, (x_offset, label_h))
            x_offset += im.width + row_gap
            if x_offset < total_w:
                draw.rectangle([x_offset - row_gap, 0, x_offset - 1, sheet.height], fill=(220, 60, 60))
        return sheet

    max_w = max(im.width for im in imgs)
    total_h = sum(im.height for im in imgs) + row_gap * (len(imgs) - 1)

    sheet = Image.new("RGB", (label_width + max_w, total_h), (24, 24, 24))
    draw = ImageDraw.Draw(sheet)

    y_offset = 0
    for item, im in zip(items, imgs):
        # 左側編號欄
        draw.rectangle([0, y_offset, label_width - 1, y_offset + im.height], fill=(35, 35, 45))
        label = f"#{item['id']:04d}"
        draw.text((10, y_offset + max(4, (im.height - 24) // 2)), label, fill=(255, 220, 80), font=font)
        # 右側截圖
        sheet.paste(im, (label_width, y_offset))
        y_offset += im.height + row_gap
        if y_offset < total_h:
            draw.rectangle([0, y_offset - row_gap, sheet.width, y_offset - 1], fill=(220, 60, 60))
    return sheet


def _image_to_data_url(img: Image.Image, max_side: int = 2048) -> str:
    if max(img.width, img.height) > max_side:
        scale = max_side / max(img.width, img.height)
        new_size = (max(2, int(round(img.width * scale))), max(2, int(round(img.height * scale))))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _ocr_single_batch(
    client: Any,
    model: str,
    api_cfg: dict[str, Any],
    batch: list[dict[str, Any]],
    work_dir: Path,
    label_w: int,
    row_gap: int,
    layout: str,
    sheet_path: Path | None = None,
    limiter: RateLimiter | None = None,
) -> list[dict[str, Any]]:
    if len(batch) == 1:
        # 單張模式直接送原圖（不加拼圖邊框，保留完整解析度）
        sheet = Image.open(work_dir / batch[0]["image"]).convert("RGB")
        max_side = 1920
    else:
        sheet = build_contact_sheet(
            batch, work_dir, label_width=label_w, row_gap=row_gap, layout=layout
        )
        max_side = 2048
        if sheet_path is not None:
            sheet.save(sheet_path, quality=85)

    expected_ids = [int(it["id"]) for it in batch]
    if len(batch) == 1:
        user_prompt = (
            f"請完整掃描這張畫面的左、中、右所有區域，轉錄全部日文字幕，編號為：{expected_ids}。"
            + (f" 本片字幕顏色僅限：{api_cfg.get('_allowed_colors')}，請務必依文字內填色歸類。" if api_cfg.get("_allowed_colors") else "")
            + " 只輸出 JSON 陣列。"
        )
    else:
        user_prompt = (
            f"請依序轉錄圖中的 {len(batch)} 格日文字幕，編號為：{expected_ids}。"
            "只輸出 JSON 陣列。"
        )
    data_url = _image_to_data_url(sheet, max_side=max_side)

    if limiter is not None:
        limiter.wait()
    resp = client.chat.completions.create(
        model=model,
        temperature=float(api_cfg.get("temperature", 0.1)),
        max_tokens=int(api_cfg.get("max_tokens", 4096)),
        messages=[
            {"role": "system", "content": OCR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ],
    )
    content = resp.choices[0].message.content or ""
    parsed = extract_json_payload(content)
    if not isinstance(parsed, list):
        raise ValueError(f"回傳不是 JSON 陣列：{content[:300]}")

    parsed_map: dict[int, dict[str, Any]] = {}
    for row in parsed:
        if isinstance(row, dict) and "id" in row:
            try:
                parsed_map[int(row["id"])] = row
            except (TypeError, ValueError):
                pass

    out: list[dict[str, Any]] = []
    for idx, eid in enumerate(expected_ids):
        row = parsed_map.get(eid)
        if row is None and len(parsed) == len(expected_ids) and isinstance(parsed[idx], dict):
            # 若模型忽略要求直接沿用範例 id（例如永遠回 id: 1），改依順序對應，避免丟掉正確辨識結果
            row = parsed[idx]
        if row is None:
            row = {"id": eid, "text": "", "low_confidence": True}
        out.append(
            {
                "id": eid,
                "text": str(row.get("text", "")).strip(),
                "low_confidence": bool(row.get("low_confidence", False)),
            }
        )
    return out


def run_ocr(video_path: Path, config: dict[str, Any], work_dir: Path) -> Path:
    timeline_path = work_dir / "timeline.json"
    if not timeline_path.exists():
        raise FileNotFoundError(f"找不到 {timeline_path}，請先執行 1_extract.py")

    timeline: list[dict[str, Any]] = load_json(timeline_path)
    out_path = work_dir / "raw_jp.json"
    sheets_dir = work_dir / "sheets"
    sheets_dir.mkdir(parents=True, exist_ok=True)

    # 斷點續跑：讀取已完成的 id（先前因 402/403 失敗的段落會自動納入重試）
    results_map: dict[int, dict[str, Any]] = {}
    if out_path.exists():
        for row in load_json(out_path):
            err_str = str(row.get("error", ""))
            if "402" in err_str or "403" in err_str or "429" in err_str:
                continue
            results_map[int(row["id"])] = row

    pending = [item for item in timeline if int(item["id"]) not in results_map]
    if not pending:
        print(f"[2/4] 全部 {len(timeline)} 段已完成 OCR，略過（如需重跑請刪除 {out_path}）")
        return out_path

    ocr_cfg = config["ocr"]
    api_cfg = config["api"]
    batch_size = int(ocr_cfg.get("batch_size", 10))
    label_w = int(ocr_cfg.get("label_width", 100))
    row_gap = int(ocr_cfg.get("row_gap", 6))
    layout = str(ocr_cfg.get("layout", "auto"))
    model = api_cfg["ocr_model"]

    client = make_openai_client(config, purpose="ocr")
    api_cfg = dict(api_cfg)
    api_cfg["_allowed_colors"] = str(ocr_cfg.get("allowed_colors", "")).strip()
    limiter = RateLimiter(api_cfg.get("min_request_interval_sec", 0.0))
    print(f"[2/4] 開始 VLM 批次 OCR：待處理 {len(pending)}/{len(timeline)} 段，模型={model}")

    total_batches = (len(pending) + batch_size - 1) // batch_size
    skipped_ids: list[int] = []
    for b_idx in range(total_batches):
        batch = pending[b_idx * batch_size : (b_idx + 1) * batch_size]
        expected_ids = [int(it["id"]) for it in batch]
        sheet_path = sheets_dir / f"sheet_{b_idx + 1:03d}.jpg"

        batch_rows = None
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                batch_rows = _ocr_single_batch(
                    client, model, api_cfg, batch, work_dir, label_w, row_gap, layout, sheet_path, limiter
                )
                break
            except Exception as err:
                last_err = err
                if is_daily_quota_error(err):
                    print(f"[額度耗盡] 偵測到每日免費額度已用完，自動暫停整個佇列：{err}")
                    raise SystemExit(75)
                if "429" in str(err) and attempt < 2:
                    wait_s = 20 * (attempt + 1)
                    print(f"      [節流] 批次 {b_idx + 1}/{total_batches} 遇到 429，等待 {wait_s}s 後重試（第 {attempt + 1}/2 次）...")
                    time.sleep(wait_s)
                    continue
                break

        if batch_rows is None:
            err = last_err or RuntimeError("未知錯誤")
            if "429" in str(err):
                print(f"      [警告] 批次 {b_idx + 1}/{total_batches}（ids {expected_ids[0]}~{expected_ids[-1]}）多次 429，略過保留待續跑")
                skipped_ids.extend(expected_ids)
                batch_rows = [
                    {"id": eid, "text": "", "low_confidence": True, "error": str(err)[:200]}
                    for eid in expected_ids
                ]
            else:
                print(f"      [警告] 批次 {b_idx + 1}/{total_batches}（ids {expected_ids[0]}~{expected_ids[-1]}）失敗：{err}")
                print("             改為逐張重試，跳過被拒/異常的單張...")
                batch_rows = []
                for item in batch:
                    eid = int(item["id"])
                    try:
                        single = _ocr_single_batch(
                            client, model, api_cfg, [item], work_dir, label_w, row_gap, layout, None, limiter
                        )
                        batch_rows.extend(single)
                    except Exception as single_err:
                        print(f"             [略過] #{eid:04d}：{single_err}")
                        skipped_ids.append(eid)
                        batch_rows.append(
                            {
                                "id": eid,
                                "text": "",
                                "low_confidence": True,
                                "error": str(single_err)[:200],
                            }
                        )

        for row in batch_rows:
            results_map[int(row["id"])] = row

        ordered = [results_map[k] for k in sorted(results_map)]
        save_json(out_path, ordered)
        print(f"      完成批次 {b_idx + 1}/{total_batches}（ids {expected_ids[0]}~{expected_ids[-1]}）")

    low_count = sum(1 for r in results_map.values() if r.get("low_confidence"))
    skip_msg = f"，略過 {len(skipped_ids)} 張" if skipped_ids else ""
    print(f"[2/4] 完成 OCR！共 {len(results_map)} 段（低信心標記 {low_count} 段{skip_msg}）→ {out_path}")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="步驟 2：VLM 拼圖批次 OCR")
    parser.add_argument("video", help="影片檔案路徑")
    parser.add_argument("-c", "--config", default="config.yaml", help="設定檔路徑")
    args = parser.parse_args()

    config = load_config(args.config)
    work_dir = get_work_dir(Path(args.video), config)
    run_ocr(Path(args.video), config, work_dir)


if __name__ == "__main__":
    main()
