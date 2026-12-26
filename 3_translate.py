#!/usr/bin/env python3
"""步驟 3：兩階段上下文翻譯（先建 Glossary，再帶前後文批次翻譯）。"""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any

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

GLOSSARY_SYSTEM_PROMPT = """你是專業的日譯繁中字幕本地化總監。
請閱讀以下完整日文字幕台詞，建立一份簡潔的翻譯對照表與語氣指引，確保整部影片譯名、稱謂與語氣一致。
嚴格只回傳 JSON 物件，格式如下：
{
  "terms": {"日文原詞": "繁體中文統一譯名"},
  "tone_notes": "簡述角色關係、口吻與翻譯注意事項"
}"""


def _build_translate_system_prompt(
    target_lang: str,
    style_note: str,
    glossary: dict[str, Any],
    keep_speaker_tags: bool = False,
) -> str:
    glossary_text = json.dumps(glossary, ensure_ascii=False, indent=2) if glossary else "{}"
    tag_rule = (
        "5. 請在譯文中保留原本的說話者位置標籤（如 `[左]`、`[右]`、`[中]`），方便辨識角色。"
        if keep_speaker_tags
        else "5. **請利用 `[左]`、`[右]`、`[中]` 標籤區分不同角色並維持各自語氣與人稱一致**，但輸出的 `zh` 譯文中請**去掉**這些 `[...]` 標籤（同一句有多個角色時保留換行分隔）。"
    )
    return f"""你是專業的日文字幕翻譯師，請將日文台詞翻譯成「{target_lang}」。

風格指引：
{style_note}

專有名詞與語氣對照表（請嚴格遵守）：
{glossary_text}

規則：
1. 你會收到 `context_before`、`target`（需要翻譯的句子）、`context_after`。
2. 只翻譯 `target` 中的每一句，不要翻譯或重複輸出 context。
3. 若某句明顯是 OCR 誤判的無意義雜訊，請盡力依上下文還原；真的無法辨識則保留原文或空字串。
4. 嚴格只回傳 JSON 陣列，格式如下（數量與 id 必須與 target 完全一致）：
[
  {{"id": 1, "zh": "繁體中文譯文", "speaker": "voiced"}}
]
6. **若原文有換行（代表同時有多組不同角色字幕），譯文必須維持相同行數並逐行對應**，不要把兩個角色的台詞合併成一行。
7. **若輸入包含 `audio_hint`（語音辨識結果），請注意通常只有配音角色（如女主角）會有語音**；無配音角色（男主／旁白）不會出現在 `audio_hint` 裡，**絕對不要因為沒有語音就刪掉 OCR 抓到的字幕**，只需用它來修正同時間 OCR 的漏字/錯字（如英文字母或小假名）。
8. **小心日文否定／倒裝句**：遇到 `Xじゃなくて（！）`、`Xではなくて` 時，意思是「**不是 X**」，絕對不可翻反成「是 X，不是別的」。
9. **語意過濾擬聲詞／音效字**：若某句**整句**只是純喘息、嬌喘、擬聲詞或音效字（對劇情毫無意義，如 `ぐちゅ♡`、`ちゅる`、`みる♡`、`ぷるっ`、`うぅー`、`びっ` 等），請直接回傳 `"zh": "[SKIP]"`；但有意義的稱謂或短句（如 `主人`、`大叔`、`繼續`、`停下`、`不要`）必須保留翻譯。
10. 由於每 2.5 秒可能切到同一段畫面或半句重疊，請參考 `context_before` 保持譯文前後連貫自然，不要生硬重複半句或突然跳換人稱/稱謂。
11. **說話者判斷（`speaker` 欄位，用來決定上下字幕位置）**：請綜合以下線索判斷這句是「有配音（通常是女主／放螢幕上方）」還是「無配音（通常是男主／放螢幕下方）」：
    - `voiced_hint`（`true` / `false`，來自本地語音辨識，**最強線索**：`true` 幾乎確定是 `"voiced"`）
    - 日文上下文、第一人稱（`俺`/`僕` vs `私`/`あたし`/自稱）、稱呼對象（叫「主人/大叔」通常是女主）與問答接龍（吐槽、驚訝反應通常是男主 `"unvoiced"`）
    - **續行原則**：若某行開頭沒有新的 `[左]`/`[中]`/`[右]` 標籤，它只是上一行的換行續行，必須與上一行同一個說話者。
    - 值只能填 `"voiced"` 或 `"unvoiced"`；若同一 `id` 有多行不同角色台詞，請用 `|` 分隔並與行數一致（例如 `"unvoiced|voiced"`）。
{tag_rule}"""


def _rescue_zh_objects(text: str) -> dict[int, dict[str, str]]:
    """當模型回傳的 JSON 陣列在尾端被截斷時，救回前面所有完整的 {"id": N, "zh": "..."}。"""
    rescued: dict[int, str] = {}
    pattern = re.compile(r'\{\s*"id"\s*:\s*(\d+)\s*,\s*"zh"\s*:\s*"((?:\\.|[^"\\])*)"\s*\}')
    for m in pattern.finditer(text):
        rid = int(m.group(1))
        try:
            zh_str = json.loads(f'"{m.group(2)}"').strip()
        except json.JSONDecodeError:
            zh_str = m.group(2).replace("\\n", "\n").strip()
        rescued[rid] = zh_str
    return rescued



_TAG_LINE_RE = re.compile(r"^(\s*\[[^\]]+\]\s*)?(.*)$")
_FILLER_PUNCT_RE = re.compile(r"[\s、。,.，．!！?？…‥・~～〜ー―\-－—♡♥♪☆★()（）「」『』]+")
_HAS_KANJI_OR_ALNUM_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_PURE_FILLER_RE = re.compile(
    r"^(?:[あいうえおんっぁぃぅぇぉはひふへほゃゅょゎわをくぐすずぬふむる]+|"
    r"(?:あっ|あん|ああ|んっ|んあ|ふぅ|ふー|はぁ|はっ|うーん|うー|えっ|えー|おっ|おお|くぅ|ひっ|きゃ|きゃっ|ぱん|ちゅ|ちゅっ|ぴゅ|びゅ|どき|ぎゅ|むぐ|んむ|はむ|れろ)+)$"
)


def _filter_filler_text(text: str) -> str:
    kept: list[str] = []
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        m = _TAG_LINE_RE.match(ln)
        body = (m.group(2) if m else ln).strip()
        core = _FILLER_PUNCT_RE.sub("", body)
        if not core:
            continue
        # 有漢字或英數的句子一律保留；只有純假名＋純語氣/擬聲詞時才過濾
        if not _HAS_KANJI_OR_ALNUM_RE.search(core):
            if len(core) <= 3 and _PURE_FILLER_RE.match(core):
                continue
            if _PURE_FILLER_RE.match(core) and len(core) <= 8:
                continue
        kept.append(ln)
    return "\n".join(kept)


def _merge_consecutive_duplicates(raw_rows: list[dict[str, Any]], timeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """過濾空字幕，並在翻譯前先合併相鄰相同的日文台詞，大幅省 Token 與避免截斷。"""
    time_map = {int(t["id"]): t for t in timeline}
    merged: list[dict[str, Any]] = []
    for row in raw_rows:
        txt = str(row.get("text", "")).strip()
        if not txt:
            continue
        rid = int(row["id"])
        t = time_map.get(rid, {})
        start = float(t.get("start", 0.0))
        end = float(t.get("end", 0.0))
        low_conf = bool(row.get("low_confidence", False))
        if merged and merged[-1]["jp"] == txt and start - merged[-1]["end"] <= 1.2:
            merged[-1]["end"] = max(merged[-1]["end"], end)
            merged[-1]["low_confidence"] = merged[-1]["low_confidence"] or low_conf
        else:
            merged.append(
                {
                    "id": rid,
                    "start": start,
                    "end": end,
                    "jp": txt,
                    "low_confidence": low_conf,
                }
            )
    return merged





_SPK_PUNCT_RE = re.compile(r"[\s\-－—….,，。！!？?、：:；;\"'「」『』()（）♡♥♪・~～]+")


def _norm_jp_match(text: str) -> str:
    return _SPK_PUNCT_RE.sub("", text).lower()


def _matches_voiced_audio_jp(jp_line: str, start_t: float, end_t: float, audio_segs: list[dict[str, Any]]) -> bool:
    import difflib
    if not audio_segs:
        return False
    norm_jp = _norm_jp_match(jp_line)
    if len(norm_jp) < 2:
        return False
    nearby = [
        _norm_jp_match(str(a.get("text", "")))
        for a in audio_segs
        if float(a.get("end", 0.0)) >= start_t - 2.0 and float(a.get("start", 0.0)) <= end_t + 2.0
    ]
    aud_blob = "".join(nearby)
    if not aud_blob:
        return False
    if len(norm_jp) >= 3 and norm_jp in aud_blob:
        return True
    m = difflib.SequenceMatcher(None, norm_jp, aud_blob).find_longest_match(0, len(norm_jp), 0, len(aud_blob))
    if m.size >= 4 or (len(norm_jp) >= 3 and (m.size / len(norm_jp)) >= 0.55):
        return True
    if len(norm_jp) >= 4:
        bg_jp = {norm_jp[i : i + 2] for i in range(len(norm_jp) - 1)}
        bg_au = {aud_blob[i : i + 2] for i in range(len(aud_blob) - 1)}
        if bg_jp and (len(bg_jp & bg_au) / len(bg_jp)) >= 0.42:
            return True
    return False


def _normalize_speakers(raw_spk: str, line_count: int, fallback_flags: list[bool]) -> list[str]:
    tokens = [t.strip().lower() for t in str(raw_spk or "").replace("｜", "|").replace(",", "|").split("|") if t.strip()]
    parsed: list[str] = []
    for tok in tokens:
        if any(k in tok for k in ("unvoiced", "male", "boy", "bottom", "無", "男", "下")):
            parsed.append("unvoiced")
        elif any(k in tok for k in ("voiced", "female", "girl", "top", "有", "女", "上")):
            parsed.append("voiced")
    out: list[str] = []
    for idx in range(max(1, line_count)):
        if idx < len(parsed):
            out.append(parsed[idx])
        elif len(parsed) == 1:
            out.append(parsed[0])
        elif idx < len(fallback_flags):
            out.append("voiced" if fallback_flags[idx] else "unvoiced")
        else:
            out.append("voiced" if (fallback_flags and fallback_flags[-1]) else "unvoiced")
    return out


_SPK_TAG_LINE_RE = re.compile(r"^\s*\[(?:左|中|右)(?:/[^\]]+)?\]")


_VOICED_FEMALE_CUE_RE = re.compile(
    r"(ご主人様|ご主人さま|おじさん|お兄さん|わたし|あたし|わたくし|いたします|ください|くださいませ|ません|ました|でしょう|ですよ|ですね|でした|でございます|主人|大叔|請問|請您)"
)


def _apply_voiced_guard(jp_text: str, zh_text: str, spk_list: list[str], vflags: list[bool]) -> list[str]:
    """嚴格語音守門：有語音命中→voiced；無語音命中時除非有明確女角詞，否則強制 unvoiced；最後續行繼承。"""
    jp_lines = [ln.strip() for ln in str(jp_text or "").splitlines() if ln.strip()]
    zh_lines = [ln.strip() for ln in str(zh_text or "").splitlines() if ln.strip()]
    out = list(spk_list)
    tag_re = re.compile(r"^\s*\[(?:左|中|右)(?:/[^\]]+)?\]")
    last_s = None
    for i in range(len(out)):
        has_tag = i < len(jp_lines) and bool(tag_re.match(jp_lines[i]))
        if i == 0 or has_tag:
            if i < len(vflags) and vflags[i]:
                out[i] = "voiced"
            else:
                j_ln = jp_lines[i] if i < len(jp_lines) else ""
                z_ln = zh_lines[i] if i < len(zh_lines) else ""
                if out[i] == "voiced" and not _VOICED_FEMALE_CUE_RE.search(j_ln + " " + z_ln):
                    out[i] = "unvoiced"
            last_s = out[i]
        else:
            out[i] = last_s if last_s is not None else out[i]
    return out


def _inherit_untagged_speakers(jp_text: str, spk_list: list[str], vflags: list[bool]) -> list[str]:
    """無 [左]/[中]/[右] 標籤的續行，強制繼承上一行說話者。"""
    if not spk_list:
        return spk_list
    jp_lines = [ln.strip() for ln in str(jp_text or "").splitlines() if ln.strip()]
    out = list(spk_list)
    last_spk: str | None = None
    for i in range(len(out)):
        has_tag = i < len(jp_lines) and bool(_SPK_TAG_LINE_RE.match(jp_lines[i]))
        if i == 0 or has_tag:
            if i < len(vflags) and vflags[i]:
                out[i] = "voiced"
            last_spk = out[i]
        else:
            out[i] = last_spk if last_spk is not None else out[i]
    return out


POLISH_SYSTEM_PROMPT = """你是資深繁體中文字幕潤飾校對師。
你會收到一批已經初翻完成的字幕（每筆含 `id`、`jp` 日文原文、`zh` 初翻中文）。
請針對每一筆的中文譯文進行**通順度潤飾**，讓讀起來像自然流暢的台灣繁中字幕：

規則：
1. 修正生硬的機翻腔、奇怪斷句、錯字或不通順語序。
2. 維持與 `jp` 一致的行數（多角色換行不要合併）與原本語氣/親疏差異。
3. 不要憑空腦補原文沒有的意思，也不要漏掉任何 id。
4. 嚴格只回傳 JSON 陣列（不要加多餘說明文字）：
[
  {"id": 1, "zh": "潤飾後的繁體中文"}
]"""


def _call_translate_chunk(
    client: Any,
    model: str,
    api_cfg: dict[str, Any],
    limiter: RateLimiter,
    sys_prompt: str,
    before: list[dict[str, Any]],
    target: list[dict[str, Any]],
    after: list[dict[str, Any]],
    depth: int = 0,
) -> dict[int, str]:
    user_payload = json.dumps(
        {"context_before": before, "target": target, "context_after": after},
        ensure_ascii=False,
        indent=2,
    )
    content = ""
    zh_map: dict[int, dict[str, str]] = {}
    try:
        resp = None
        for attempt in range(3):
            try:
                limiter.wait()
                resp = client.chat.completions.create(
                    model=model,
                    temperature=float(api_cfg.get("temperature", 0.2)),
                    max_tokens=int(api_cfg.get("max_tokens", 4096)),
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_payload},
                    ],
                )
                break
            except Exception as tr_err:
                if is_daily_quota_error(tr_err):
                    print(f"[額度耗盡] 偵測到每日免費額度已用完，自動暫停整個佇列：{tr_err}")
                    raise SystemExit(75)
                if "429" in str(tr_err) and attempt < 2:
                    wait_s = 20 * (attempt + 1)
                    print(f"      [節流] 翻譯遇到 429，等待 {wait_s}s 後重試（第 {attempt + 1}/2 次）...")
                    time.sleep(wait_s)
                    continue
                raise
        content = resp.choices[0].message.content or "[]"
        parsed = extract_json_payload(content)
        if not isinstance(parsed, list):
            raise ValueError("回傳不是 JSON 陣列")
        zh_map = {
            int(r["id"]): {
                "zh": str(r.get("zh", "")).strip(),
                "speaker": str(r.get("speaker", "")).strip(),
            }
            for r in parsed
            if isinstance(r, dict) and "id" in r and str(r.get("zh", "")).strip()
        }
    except Exception as err:
        rescued = _rescue_zh_objects(content) if content else {}
        if rescued:
            print(f"      [警告] 本批 JSON 不完整（已救回 {len(rescued)}/{len(target)} 句）：{err}")
            zh_map = {k: {"zh": v, "speaker": ""} for k, v in rescued.items()}
        else:
            print(f"      [警告] 本批翻譯失敗（{len(target)} 句）：{err}")

    missing = [t for t in target if not (zh_map.get(int(t["id"])) or {}).get("zh", "").strip()]
    if missing and len(target) > 4 and depth < 2:
        # 偵測靜默漏翻／空回傳：自動只對缺漏的句子拆半重試！
        print(f"      [自動補翻] 偵測到 {len(missing)}/{len(target)} 句漏翻，拆成小批重試...")
        mid = max(1, len(missing) // 2)
        for sub in (missing[:mid], missing[mid:]):
            if sub:
                zh_map.update(
                    _call_translate_chunk(
                        client, model, api_cfg, limiter, sys_prompt, before, sub, after, depth + 1
                    )
                )
    return zh_map


def _polish_translations(
    client: Any,
    model: str,
    api_cfg: dict[str, Any],
    limiter: RateLimiter,
    ordered_rows: list[dict[str, Any]],
    chunk_size: int = 35,
) -> list[dict[str, Any]]:
    print(f"[3/4] 階段三：通順度潤飾（共 {len(ordered_rows)} 句，模型={model}）")
    by_id = {int(r["id"]): r for r in ordered_rows}
    valid = [r for r in ordered_rows if str(r.get("zh", "")).strip()]
    for pos in range(0, len(valid), chunk_size):
        chunk = valid[pos : pos + chunk_size]
        payload = json.dumps(
            [{"id": r["id"], "jp": r["jp"], "zh": r["zh"]} for r in chunk],
            ensure_ascii=False,
            indent=2,
        )
        content = ""
        try:
            resp = None
            for attempt in range(3):
                try:
                    limiter.wait()
                    resp = client.chat.completions.create(
                        model=model,
                        temperature=0.25,
                        max_tokens=int(api_cfg.get("max_tokens", 2048)),
                        messages=[
                            {"role": "system", "content": POLISH_SYSTEM_PROMPT},
                            {"role": "user", "content": payload},
                        ],
                    )
                    break
                except Exception as p_err:
                    if "429" in str(p_err) and attempt < 2:
                        wait_s = 20 * (attempt + 1)
                        print(f"      [節流] 潤飾遇到 429，等待 {wait_s}s 後重試...")
                        time.sleep(wait_s)
                        continue
                    raise
            content = resp.choices[0].message.content or "[]"
            parsed = extract_json_payload(content)
            if isinstance(parsed, list):
                zh_map = {int(x["id"]): str(x.get("zh", "")).strip() for x in parsed if isinstance(x, dict) and "id" in x}
            else:
                zh_map = _rescue_zh_objects(content)
        except Exception as err:
            zh_map = _rescue_zh_objects(content) if content else {}
            if not zh_map:
                print(f"      [警告] 本批潤飾失敗（保留初翻）：{err}")
                continue
        updated = 0
        for r in chunk:
            new_zh = zh_map.get(int(r["id"]), "")
            if new_zh:
                by_id[int(r["id"])]["zh"] = new_zh
                updated += 1
        print(f"      已潤飾 {min(pos + chunk_size, len(valid))}/{len(valid)} 句（套用 {updated} 句）")
    return [by_id[k] for k in sorted(by_id)]


def run_translate(video_path: Path, config: dict[str, Any], work_dir: Path) -> Path:
    timeline_path = work_dir / "timeline.json"
    raw_jp_path = work_dir / "raw_jp.json"
    if not raw_jp_path.exists():
        raise FileNotFoundError(f"找不到 {raw_jp_path}，請先執行 2_ocr_vlm.py")

    timeline = load_json(timeline_path)
    raw_rows = load_json(raw_jp_path)
    api_cfg = config["api"]
    tr_cfg = config["translate"]
    if bool(tr_cfg.get("filter_filler_lines", True)):
        filtered_rows = []
        dropped_cnt = 0
        for r in raw_rows:
            orig = str(r.get("text", "")).strip()
            if not orig:
                filtered_rows.append(r)
                continue
            cleaned = _filter_filler_text(orig)
            if not cleaned:
                dropped_cnt += 1
                continue
            nr = dict(r)
            nr["text"] = cleaned
            filtered_rows.append(nr)
        if dropped_cnt:
            print(f"[3/4] 已在翻譯前自動過濾 {dropped_cnt} 段純語氣詞／擬聲詞。")
        raw_rows = filtered_rows
    items = _merge_consecutive_duplicates(raw_rows, timeline)
    audio_path = work_dir / "audio_jp.json"
    audio_segs = load_json(audio_path) if audio_path.exists() else []
    if audio_segs:
        print(f"[3/4] 已載入語音逐字稿（{len(audio_segs)} 段），將輔助修正有配音角色的 OCR 漏字與判斷說話者。")

    out_path = work_dir / "translated.json"
    glossary_path = work_dir / "glossary.json"

    if not items:
        save_json(out_path, [])
        print("[3/4] 沒有非空的日文字幕需要翻譯，已輸出空結果。")
        return out_path

    model = api_cfg["translate_model"]
    target_lang = tr_cfg.get("target_language", "繁體中文（台灣常用語）")
    style_note = tr_cfg.get("style_note", "忠實自然、口語流暢。")
    chunk_size = int(tr_cfg.get("chunk_size", 30))
    ctx_win = int(tr_cfg.get("context_window", 5))
    build_glossary = bool(tr_cfg.get("build_glossary", True))
    keep_speaker_tags = bool(tr_cfg.get("keep_speaker_tags", False))

    client = make_openai_client(config)
    limiter = RateLimiter(api_cfg.get("min_request_interval_sec", 0.0))

    # 階段 1：建立或讀取 Glossary（手動修改 glossary.json 後重跑可沿用）
    glossary: dict[str, Any] = {}
    if glossary_path.exists():
        glossary = load_json(glossary_path)
        print(f"[3/4] 沿用既有名詞表：{glossary_path}")
    elif build_glossary:
        print(f"[3/4] 階段一：建立名詞對照表（共 {len(items)} 句，模型={model}）")
        script_preview = "\n".join(f"[{it['id']}] {it['jp']}" for it in items)
        try:
            resp = client.chat.completions.create(
                model=model,
                temperature=float(api_cfg.get("temperature", 0.1)),
                max_tokens=int(api_cfg.get("max_tokens", 4096)),
                messages=[
                    {"role": "system", "content": GLOSSARY_SYSTEM_PROMPT},
                    {"role": "user", "content": script_preview},
                ],
            )
            content = resp.choices[0].message.content or "{}"
            parsed = extract_json_payload(content)
            if isinstance(parsed, dict):
                glossary = parsed
                save_json(glossary_path, glossary)
                print(f"      已儲存名詞表 → {glossary_path}（{len(glossary.get('terms', {}))} 詞）")
        except Exception as err:
            print(f"      [警告] 建立名詞表失敗（將跳過名詞表直接進入翻譯）：{err}")
            glossary = {}

    # 階段 2：分段帶上下文翻譯（支援斷點續跑，且自動重試先前 zh 為空的句子）
    translated_map: dict[int, dict[str, Any]] = {}
    if out_path.exists():
        for row in load_json(out_path):
            if not str(row.get("zh", "")).strip() and not row.get("skipped_filler"):
                continue
            translated_map[int(row["id"])] = row

    pending_indices = [i for i, it in enumerate(items) if it["id"] not in translated_map]
    if not pending_indices:
        print(f"[3/4] 全部 {len(items)} 句已完成翻譯，略過（如需重跑請刪除 {out_path}）")
        return out_path

    sys_prompt = _build_translate_system_prompt(
        target_lang, style_note, glossary, keep_speaker_tags=keep_speaker_tags
    )
    print(f"[3/4] 階段二：開始上下文翻譯（待翻 {len(pending_indices)}/{len(items)} 句，模型={model}）")

    for start_pos in range(0, len(pending_indices), chunk_size):
        chunk_idx = pending_indices[start_pos : start_pos + chunk_size]
        first_i, last_i = chunk_idx[0], chunk_idx[-1]
        before = [
            {"id": it["id"], "jp": it["jp"]}
            for it in items[max(0, first_i - ctx_win) : first_i]
        ]
        target = []
        voiced_flags_by_id: dict[int, list[bool]] = {}
        for i in chunk_idx:
            it = items[i]
            rid = int(it["id"])
            entry: dict[str, Any] = {"id": rid, "jp": it["jp"]}
            jp_lines = [ln.strip() for ln in str(it["jp"]).splitlines() if ln.strip()] or [str(it["jp"])]
            if audio_segs:
                hits = [
                    a["text"]
                    for a in audio_segs
                    if a["end"] >= it["start"] - 0.5 and a["start"] <= it["end"] + 0.5
                ]
                if hits:
                    entry["audio_hint"] = " / ".join(hits)
                vflags = [_matches_voiced_audio_jp(ln, float(it["start"]), float(it["end"]), audio_segs) for ln in jp_lines]
                entry["voiced_hint"] = vflags[0] if len(vflags) == 1 else vflags
            else:
                vflags = [False] * len(jp_lines)
            voiced_flags_by_id[rid] = vflags
            target.append(entry)
        after = [
            {"id": it["id"], "jp": it["jp"]}
            for it in items[last_i + 1 : min(len(items), last_i + 1 + ctx_win)]
        ]

        user_payload = json.dumps(
            {"context_before": before, "target": target, "context_after": after},
            ensure_ascii=False,
            indent=2,
        )
        zh_map = _call_translate_chunk(
            client, model, api_cfg, limiter, sys_prompt, before, target, after
        )

        for i in chunk_idx:
            it = items[i]
            rid = it["id"]
            entry_res = zh_map.get(rid) or {}
            raw_zh = str(entry_res.get("zh", ""))
            raw_spk = str(entry_res.get("speaker", ""))
            is_skipped = raw_zh.strip().upper() == "[SKIP]"
            zh_val = "" if is_skipped else raw_zh
            out_lines = [ln.strip() for ln in zh_val.splitlines() if ln.strip()]
            vflags = voiced_flags_by_id.get(rid, [False])
            spk_list = _normalize_speakers(raw_spk, len(out_lines) or 1, vflags)
            if audio_segs:
                spk_list = _apply_voiced_guard(str(it["jp"]), zh_val, spk_list, vflags)
            else:
                spk_list = _inherit_untagged_speakers(str(it["jp"]), spk_list, vflags)
            translated_map[rid] = {
                "id": rid,
                "start": it["start"],
                "end": it["end"],
                "jp": it["jp"],
                "zh": zh_val,
                "speakers": spk_list,
                "voiced_match": any(vflags),
                "skipped_filler": is_skipped,
                "low_confidence": False if is_skipped else (it["low_confidence"] or (not zh_val)),
            }

        ordered = [translated_map[k] for k in sorted(translated_map)]
        save_json(out_path, ordered)
        print(f"      已翻譯 {len(translated_map)}/{len(items)} 句")

    final_rows = [translated_map[k] for k in sorted(translated_map)]
    if bool(tr_cfg.get("polish", True)) and final_rows:
        final_rows = _polish_translations(client, model, api_cfg, limiter, final_rows)
        save_json(out_path, final_rows)

    print(f"[3/4] 完成翻譯！→ {out_path}")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="步驟 3：兩階段上下文翻譯")
    parser.add_argument("video", help="影片檔案路徑")
    parser.add_argument("-c", "--config", default="config.yaml", help="設定檔路徑")
    args = parser.parse_args()

    config = load_config(args.config)
    work_dir = get_work_dir(Path(args.video), config)
    run_translate(Path(args.video), config, work_dir)


if __name__ == "__main__":
    main()
