#!/usr/bin/env python3
"""步驟 4：合併時間軸與譯文，預設匯出彩色分角色 .ass（或手動指定 .srt）。"""
from __future__ import annotations

import argparse
import difflib
import re
from pathlib import Path
from typing import Any

from common import format_srt_time, get_work_dir, load_config, load_json

_TAG_RE = re.compile(r"^\s*\[(左|中|右)(?:/([^\]]+))?\]\s*", re.MULTILINE)
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_PUNCT_RE = re.compile(r"[\s\-－—….,，。！!？?、：:；;\"'「」『』()（）♡♥♪・~～]+")

# ASS 顏色格式為 &H00BBGGRR（BGR 順序）
_COLOR_MAP = {
    "白": "&H00FFFFFF",
    "紅": "&H007070FF",
    "粉": "&H00B58FFF",
    "桃": "&H00B58FFF",
    "橙": "&H0055A8FF",
    "橘": "&H0055A8FF",
    "黃": "&H0066E5FF",
    "綠": "&H0080E580",
    "青": "&H00FFE080",
    "藍": "&H00FFE080",
    "水": "&H00FFE080",
    "紫": "&H00FFA0CC",
    "灰": "&H00CCCCCC",
    "黑": "&H00DDDDDD",
}

_POS_DEFAULT_COLOR = {
    "左": "&H00FFE080",  # 柔和青藍（未標記顏色時的預設）
    "中": "&H00FFFFFF",  # 純白
    "右": "&H00FFFFFF",  # 純白（新影片由 OCR 直接標記實際顏色：白/藍/黃/粉...）
}


def _format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    total_cs = int(round(seconds * 100))
    hours, rem = divmod(total_cs, 360_000)
    minutes, rem = divmod(rem, 6000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _pick_ass_color(pos: str, color_hint: str) -> str:
    # 只依據 OCR 明確辨識到的「原片字幕顏色」上色；無顏色標籤時一律純白，不依位置猜顏色
    if color_hint:
        for kw, val in _COLOR_MAP.items():
            if kw in color_hint:
                return val
    return "&H00FFFFFF"


def _extract_speaker_meta(raw_text: str) -> list[tuple[str, str]]:
    """從原文擷取 (位置, 顏色提示) 清單。"""
    out: list[tuple[str, str]] = []
    for m in _TAG_RE.finditer(raw_text):
        out.append((m.group(1) or "中", (m.group(2) or "").strip()))
    return out


_ANY_TAG_RE = re.compile(r"\s*\[(?:左|中|右)(?:/[^\]]+)?\]\s*")


def _strip_speaker_tags(text: str) -> str:
    cleaned = _ANY_TAG_RE.sub(" ", text).replace("[SKIP]", "")
    return "\n".join(line.strip() for line in cleaned.splitlines() if line.strip())


def _norm(text: str) -> str:
    return _PUNCT_RE.sub("", text).lower()


def _kana_count(text: str) -> int:
    return len(_KANA_RE.findall(text))


def _is_line_dup(a: str, b: str, sim_threshold: float) -> bool:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    short, long = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(short) >= 4 and short in long:
        return True
    if len(short) >= 2 and len(long) <= 12 and short in long:
        return True
    if difflib.SequenceMatcher(None, na, nb).ratio() >= sim_threshold:
        return True
    if len(short) >= 5:
        m = difflib.SequenceMatcher(None, na, nb).find_longest_match(0, len(na), 0, len(nb))
        if m.size >= 5 and (m.size / len(short)) >= 0.65:
            return True
    return False


def _pick_cleaner(a: str, b: str) -> str:
    ka, kb = _kana_count(a), _kana_count(b)
    if ka != kb:
        return a if ka < kb else b
    return a if len(a) >= len(b) else b


def _format_dialogue_lines(lines: list[str], add_dashes: bool = True) -> str:
    clean = [ln.strip() for ln in lines if ln.strip()]
    if not clean:
        return ""
    if add_dashes and len(clean) >= 2:
        return "\n".join(ln if ln.startswith(("-", "－", "—")) else f"- {ln}" for ln in clean)
    return "\n".join(clean)


def _collapse_progressive(cues: list[dict[str, Any]], sim_threshold: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for cue in cues:
        cur_txt = "\n".join(cue["lines"])
        cur_norm = _norm(cur_txt)
        if not cur_norm:
            continue
        while out and cue["start"] - out[-1]["end"] <= 1.2:
            prev_txt = "\n".join(out[-1]["lines"])
            prev_norm = _norm(prev_txt)
            if (
                len(prev_norm) >= 4
                and len(cur_norm) > len(prev_norm)
                and (
                    prev_norm in cur_norm
                    or difflib.SequenceMatcher(None, prev_norm, cur_norm).find_longest_match(
                        0, len(prev_norm), 0, len(cur_norm)
                    ).size / len(prev_norm) >= 0.72
                )
            ):
                cue["start"] = out[-1]["start"]
                cue["low_confidence"] = cue["low_confidence"] or out[-1]["low_confidence"]
                out.pop()
            else:
                break
        out.append(cue)
    return out


def _smart_merge_rows(
    rows: list[dict[str, Any]],
    keep_tags: bool,
    dedup_persistent: bool = True,
    sim_threshold: float = 0.62,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    prev_raw_lines: list[str] = []
    prev_raw_end: float = -999.0

    for row in rows:
        if row.get("skipped_filler"):
            continue
        raw_jp = str(row.get("jp", "")).strip()
        raw_zh = str(row.get("zh", "")).strip()
        meta = _extract_speaker_meta(raw_jp) or _extract_speaker_meta(raw_zh)
        jp = raw_jp if keep_tags else _strip_speaker_tags(raw_jp)
        zh = raw_zh if keep_tags else _strip_speaker_tags(raw_zh)
        if not jp and not zh:
            continue

        start = float(row["start"])
        end = float(row["end"])
        low_conf = bool(row.get("low_confidence", False))
        cur_lines = [ln.strip() for ln in (zh or jp).splitlines() if ln.strip()]
        raw_spks = [str(s).strip().lower() for s in (row.get("speakers") if isinstance(row.get("speakers"), list) else [])]
        cur_jp_lines = [ln.strip() for ln in jp.splitlines() if ln.strip()]
        cur_spks = [raw_spks[min(i, len(raw_spks) - 1)] for i in range(len(cur_lines))] if raw_spks else []
        # 結構續行規則：沒有新 [左]/[中]/[右] 標籤的行，強制繼承上一行的說話者
        raw_jp_lines = [ln.strip() for ln in raw_jp.splitlines() if ln.strip()]
        if cur_spks:
            last_s: str | None = None
            for li in range(len(cur_spks)):
                has_tag = li < len(raw_jp_lines) and bool(_TAG_RE.match(raw_jp_lines[li]))
                if li == 0 or has_tag:
                    last_s = cur_spks[li]
                elif last_s is not None:
                    cur_spks[li] = last_s
        gap = start - prev_raw_end

        if merged and dedup_persistent and gap <= 2.5 and prev_raw_lines:
            new_lines: list[str] = []
            new_spks: list[str] = []
            new_jp_lines: list[str] = []
            for li, ln in enumerate(cur_lines):
                ln_n = _norm(ln)
                is_expansion = any(
                    len(_norm(old_ln)) >= 4 and len(ln_n) > len(_norm(old_ln)) + 2 and _norm(old_ln) in ln_n
                    for old_ln in prev_raw_lines
                )
                if is_expansion or not any(_is_line_dup(ln, old_ln, sim_threshold) for old_ln in prev_raw_lines):
                    new_lines.append(ln)
                    if cur_spks:
                        new_spks.append(cur_spks[li])
                    if li < len(cur_jp_lines):
                        new_jp_lines.append(cur_jp_lines[li])

            if not new_lines:
                merged[-1]["end"] = max(merged[-1]["end"], end)
                merged[-1]["low_confidence"] = merged[-1]["low_confidence"] or low_conf
                prev_raw_lines = cur_lines
                prev_raw_end = max(prev_raw_end, end)
                continue

            if len(new_lines) == 1 and len(merged[-1]["lines"]) == 1:
                if _is_line_dup(new_lines[0], merged[-1]["lines"][0], sim_threshold):
                    merged[-1]["lines"] = [_pick_cleaner(merged[-1]["lines"][0], new_lines[0])]
                    merged[-1]["end"] = max(merged[-1]["end"], end)
                    merged[-1]["low_confidence"] = merged[-1]["low_confidence"] or low_conf
                    prev_raw_lines = cur_lines
                    prev_raw_end = max(prev_raw_end, end)
                    continue

            display_lines = new_lines
            display_spks = new_spks
            display_jp = "\n".join(new_jp_lines) if new_jp_lines else jp
        else:
            display_lines = cur_lines
            display_spks = cur_spks
            display_jp = jp

        if merged and start - merged[-1]["end"] <= 1.2:
            prev_joined = "\n".join(merged[-1]["lines"])
            cur_joined = "\n".join(display_lines)
            if _is_line_dup(prev_joined, cur_joined, max(sim_threshold, 0.70)):
                cleaner = _pick_cleaner(prev_joined, cur_joined)
                if cleaner == cur_joined:
                    merged[-1]["lines"] = display_lines
                    merged[-1]["speakers"] = display_spks
                    merged[-1]["jp"] = display_jp
                    merged[-1]["meta"] = meta
                    merged[-1]["multi_speaker"] = len(meta) >= 2
                    merged[-1]["voiced_match"] = bool(row.get("voiced_match", False))
                merged[-1]["end"] = max(merged[-1]["end"], end)
                merged[-1]["low_confidence"] = merged[-1]["low_confidence"] or low_conf
                prev_raw_lines = cur_lines
                prev_raw_end = max(prev_raw_end, end)
                continue

        merged.append(
            {
                "id": int(row.get("id", 0)),
                "start": start,
                "end": end,
                "lines": display_lines,
                "jp": display_jp,
                "zh": zh,
                "meta": meta,
                "speakers": display_spks,
                "voiced_match": bool(row.get("voiced_match", False)),
                "multi_speaker": len(meta) >= 2,
                "low_confidence": low_conf,
            }
        )
        prev_raw_lines = cur_lines
        prev_raw_end = end

    if dedup_persistent:
        merged = _collapse_progressive(merged, sim_threshold)
    return merged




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


def _matches_voiced_audio(jp_line: str, start_t: float, end_t: float, audio_segs: list[dict[str, Any]]) -> bool:
    """比對單行日文是否命中本地 ReazonSpeech 語音逐字稿（有配音女主 → 藍色，無配音男主 → 白色）。"""
    if not audio_segs:
        return False
    norm_jp = _norm(jp_line)
    if len(norm_jp) < 2:
        return False
    nearby = [
        _norm(a.get("text", ""))
        for a in audio_segs
        if float(a.get("end", 0.0)) >= start_t - 2.0 and float(a.get("start", 0.0)) <= end_t + 2.0
    ]
    aud_blob = "".join(nearby)
    if not aud_blob:
        return False
    if len(norm_jp) >= 3 and norm_jp in aud_blob:
        return True
    # 連續共同子字串（容忍 OCR/ASR 1~2 字差異）
    m = difflib.SequenceMatcher(None, norm_jp, aud_blob).find_longest_match(0, len(norm_jp), 0, len(aud_blob))
    if m.size >= 4:
        return True
    if len(norm_jp) >= 3 and (m.size / len(norm_jp)) >= 0.55:
        return True
    # bigram 重疊率（處理小錯字散落整句）
    if len(norm_jp) >= 4:
        bg_jp = {norm_jp[i : i + 2] for i in range(len(norm_jp) - 1)}
        bg_au = {aud_blob[i : i + 2] for i in range(len(aud_blob) - 1)}
        if bg_jp and (len(bg_jp & bg_au) / len(bg_jp)) >= 0.42:
            return True
    return False


def _build_ass_content(
    rows: list[dict[str, Any]],
    use_bilingual: bool,
    keep_tags: bool,
    audio_segs: list[dict[str, Any]] | None = None,
    color_map: dict[str, list[str]] | None = None,
    layout_mode: str = "position",
    colorize: bool = False,
) -> str:
    header = """[Script Info]
Title: Sub Translator Export
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans CJK TC,54,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,3,1.5,2,60,60,48,1
Style: Top,Noto Sans CJK TC,54,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,3,1.5,8,60,60,42,1
Style: Bottom,Noto Sans CJK TC,54,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,3,1.5,2,60,60,48,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    def _line_color(row: dict[str, Any], li: int, jp_lines_all: list[str]) -> str:
        hsv_cols = (color_map or {}).get(str(row.get("id", "")), [])
        meta = row.get("meta") or []
        if hsv_cols:
            cname = hsv_cols[min(li, len(hsv_cols) - 1)]
            if cname == "白" and audio_segs:
                ref_jp = jp_lines_all[li] if li < len(jp_lines_all) else str(row.get("jp", ""))
                if _matches_voiced_audio(ref_jp, row["start_t"], row["end_t"], audio_segs):
                    cname = "藍"
            return _COLOR_MAP.get(cname, "&H00FFFFFF")
        color_hint = meta[min(li, len(meta) - 1)][1] if meta else ""
        if "黃" in color_hint:
            return "&H0066E5FF"
        if audio_segs:
            ref_jp = jp_lines_all[li] if li < len(jp_lines_all) else str(row.get("jp", ""))
            return "&H00FFE080" if _matches_voiced_audio(ref_jp, row["start_t"], row["end_t"], audio_segs) else "&H00FFFFFF"
        return "&H00FFFFFF"

    events: list[str] = []
    use_pos = (layout_mode or "position").lower() == "position"
    for row in rows:
        s_str = _format_ass_time(row["start_t"])
        e_str = _format_ass_time(row["end_t"])
        jp_lines_all = [ln.strip() for ln in str(row.get("jp", "")).splitlines() if ln.strip()]
        row_spks = row.get("speakers") or []

        if use_pos:
            top_parts: list[str] = []
            bot_parts: list[str] = []
            prev_is_voiced: bool | None = None
            raw_jp_ctx = [ln.strip() for ln in str(row.get("jp", "")).splitlines() if ln.strip()]
            for li, ln in enumerate(row["lines"]):
                safe_ln = ln.replace("{", "（").replace("}", "）")
                if colorize:
                    safe_ln = f"{{\\c{_line_color(row, li, jp_lines_all)}&}}{safe_ln}"
                # 嚴格語音守門：有語音→Top；無語音且無明確女角特徵詞→Bottom
                ref_jp = jp_lines_all[li] if li < len(jp_lines_all) else str(row.get("jp", ""))
                v_hit = _matches_voiced_audio(ref_jp, row["start_t"], row["end_t"], audio_segs) if audio_segs else False
                if row_spks and row.get("multi_speaker"):
                    is_voiced = (row_spks[min(li, len(row_spks) - 1)] == "voiced")
                elif v_hit:
                    is_voiced = True
                elif row_spks:
                    spk = row_spks[min(li, len(row_spks) - 1)]
                    if spk == "voiced" and audio_segs and not row.get("voiced_match") and not _VOICED_FEMALE_CUE_RE.search(ref_jp + " " + ln):
                        is_voiced = False
                    else:
                        is_voiced = (spk == "voiced")
                else:
                    is_voiced = bool(row.get("voiced_match", False)) if not audio_segs else False
                has_new_tag = li < len(raw_jp_ctx) and bool(_TAG_RE.match(raw_jp_ctx[li]))
                if li > 0 and not has_new_tag and not row.get("multi_speaker") and prev_is_voiced is not None:
                    is_voiced = prev_is_voiced
                prev_is_voiced = is_voiced
                if is_voiced:
                    top_parts.append(safe_ln)
                else:
                    bot_parts.append(safe_ln)
            if use_bilingual and row["jp"]:
                jp_flat = row["jp"].replace("\n", " ").replace("{", "（").replace("}", "）")
                biling_tag = r"\N{\fs38\c&H00CCCCCC&}" + jp_flat
                if bot_parts:
                    bot_parts[-1] += biling_tag
                elif top_parts:
                    top_parts[-1] += biling_tag
            if top_parts:
                events.append(f"Dialogue: 0,{s_str},{e_str},Top,,0,0,0,,{r'\N'.join(top_parts)}")
            if bot_parts:
                events.append(f"Dialogue: 0,{s_str},{e_str},Bottom,,0,0,0,,{r'\N'.join(bot_parts)}")
        else:
            parts: list[str] = []
            for li, ln in enumerate(row["lines"]):
                safe_ln = ln.replace("{", "（").replace("}", "）")
                ass_col = _line_color(row, li, jp_lines_all)
                prefix = "- " if (not keep_tags and row.get("multi_speaker") and len(row["lines"]) >= 2) else ""
                parts.append(f"{{\\c{ass_col}&}}{prefix}{safe_ln}")
            text = r"\N".join(parts)
            if use_bilingual and row["jp"]:
                jp_flat = row["jp"].replace("\n", " ").replace("{", "（").replace("}", "）")
                text += r"\N{\fs38\c&H00CCCCCC&}" + jp_flat
            events.append(f"Dialogue: 0,{s_str},{e_str},Default,,0,0,0,,{text}")
    return header + "\n".join(events) + "\n"

def export_srt(
    video_path: Path,
    config: dict[str, Any],
    work_dir: Path,
    output_path: Path | None = None,
    bilingual: bool | None = None,
    fmt: str | None = None,
) -> Path:
    translated_path = work_dir / "translated.json"
    if not translated_path.exists():
        raise FileNotFoundError(f"找不到 {translated_path}，請先執行 3_translate.py")

    keep_tags = bool(config.get("translate", {}).get("keep_speaker_tags", False))
    out_cfg = config.get("output", {})
    dedup_persistent = bool(out_cfg.get("dedup_persistent_lines", True))
    sim_threshold = float(out_cfg.get("fuzzy_similarity", 0.62))
    min_disp = float(out_cfg.get("min_display_sec", 1.0))
    eff_fmt = (fmt or str(out_cfg.get("format", "ass"))).lower().strip(".")
    if eff_fmt not in ("ass", "srt"):
        eff_fmt = "ass"

    rows = _smart_merge_rows(
        load_json(translated_path),
        keep_tags=keep_tags,
        dedup_persistent=dedup_persistent,
        sim_threshold=sim_threshold,
    )
    for idx, row in enumerate(rows, start=1):
        start_t = float(row["start"])
        end_t = max(float(row["end"]), start_t + 0.3)
        if end_t - start_t < min_disp:
            cap = float(rows[idx]["start"]) - 0.05 if idx < len(rows) else start_t + min_disp
            end_t = max(end_t, min(start_t + min_disp, cap))
        row["start_t"] = start_t
        row["end_t"] = end_t

    use_bilingual = (
        bool(out_cfg.get("bilingual", False))
        if bilingual is None
        else bilingual
    )

    if output_path is None:
        base_suf = ".ja-zh" if use_bilingual else ".zh-TW"
        output_path = video_path.with_suffix(f"{base_suf}.{eff_fmt}")

    if not rows:
        print(f"[4/4] 無可匯出的有效字幕（0 句），略過寫出空檔案：{output_path.name}")
        return output_path

    if eff_fmt == "ass":
        aud_path = work_dir / "audio_jp.json"
        audio_segs = load_json(aud_path) if aud_path.exists() else []
        col_path = work_dir / "colors.json"
        color_map = load_json(col_path) if col_path.exists() else {}
        layout_mode = str(out_cfg.get("layout_mode", "position"))
        colorize = bool(out_cfg.get("colorize", False))
        output_path.write_text(
            _build_ass_content(
                rows,
                use_bilingual=use_bilingual,
                keep_tags=keep_tags,
                audio_segs=audio_segs,
                color_map=color_map,
                layout_mode=layout_mode,
                colorize=colorize,
            ),
            encoding="utf-8",
        )
    else:
        lines: list[str] = []
        for idx, row in enumerate(rows, start=1):
            start_str = format_srt_time(row["start_t"])
            end_str = format_srt_time(row["end_t"])
            use_dash = (not keep_tags) and bool(row.get("multi_speaker", False))
            zh_fmt = _format_dialogue_lines(row["lines"], add_dashes=use_dash)
            if use_bilingual:
                jp_lines = [ln.strip() for ln in row["jp"].splitlines() if ln.strip()]
                jp_fmt = _format_dialogue_lines(jp_lines, add_dashes=use_dash)
                text = f"{zh_fmt}\n{jp_fmt}".strip()
            else:
                text = zh_fmt
            lines.append(f"{idx}\n{start_str} --> {end_str}\n{text}\n")
        output_path.write_text("\n".join(lines), encoding="utf-8")

    low_count = sum(1 for r in rows if r["low_confidence"])
    print(f"[4/4] 已匯出字幕：{output_path}（格式={eff_fmt.upper()}，共 {len(rows)} 句，其中 {low_count} 句曾標記低信心）")
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(description="步驟 4：匯出彩色 .ass 或 .srt 外掛字幕")
    parser.add_argument("video", help="影片檔案路徑")
    parser.add_argument("-c", "--config", default="config.yaml", help="設定檔路徑")
    parser.add_argument("-o", "--output", default=None, help="輸出路徑（預設與影片同目錄）")
    parser.add_argument("--format", choices=["ass", "srt"], default=None, help="匯出格式（預設讀 config.yaml）")
    parser.add_argument("--bilingual", action="store_true", help="匯出中＋日雙語字幕")
    args = parser.parse_args()

    config = load_config(args.config)
    vp = Path(args.video)
    work_dir = get_work_dir(vp, config)
    out = Path(args.output) if args.output else None
    export_srt(vp, config, work_dir, output_path=out, bilingual=True if args.bilingual else None, fmt=args.format)


if __name__ == "__main__":
    main()
