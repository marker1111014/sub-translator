#!/usr/bin/env python3
"""極簡內網 Web 介面（純 Python 標準庫，待機記憶體低，適合 Docker / Dockge 部署）。"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import urllib.request
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

import yaml
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from common import add_no_sub, get_work_dir, load_config, load_no_sub_set, remove_no_sub
from editor_page import EDITOR_HTML

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.yaml"
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}
PORT = int(os.environ.get("WEB_PORT", "8890"))


KEYS_PATH = APP_DIR / "work" / "keys.json"


def load_saved_keys() -> dict[str, str]:
    if not KEYS_PATH.exists():
        return {}
    try:
        data = json.loads(KEYS_PATH.read_text(encoding="utf-8"))
        return {k: str(v).strip() for k, v in data.items() if isinstance(v, str)}
    except Exception:
        return {}


def save_api_keys(updates: dict[str, Any]) -> dict[str, str]:
    keys = load_saved_keys()
    for name in ("OCR_API_KEY", "SUB_API_KEY"):
        if name in updates and str(updates[name]).strip():
            keys[name] = str(updates[name]).strip()
    KEYS_PATH.parent.mkdir(parents=True, exist_ok=True)
    KEYS_PATH.write_text(json.dumps(keys, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(KEYS_PATH, 0o600)
    except OSError:
        pass
    return keys


def get_effective_key(env_name: str, override: str = "") -> str:
    if override.strip():
        return override.strip()
    saved = load_saved_keys()
    if saved.get(env_name):
        return saved[env_name]
    return os.environ.get(env_name, "").strip()


PROFILES_PATH = APP_DIR / "work" / "profiles.json"


def _mask_key(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••"
    return f"{s[:4]}…{s[-4:]}"


def load_profiles() -> dict[str, dict[str, str]]:
    if not PROFILES_PATH.exists():
        return {}
    try:
        raw = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                str(k): {
                    "base_url": str(v.get("base_url", "")).strip(),
                    "model": str(v.get("model", "")).strip(),
                    "api_key": str(v.get("api_key", "")).strip(),
                }
                for k, v in raw.items()
                if isinstance(v, dict)
            }
    except Exception:
        pass
    return {}


def save_profiles(data: dict[str, dict[str, str]]) -> None:
    PROFILES_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROFILES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(PROFILES_PATH, 0o600)
    except OSError:
        pass


def public_profiles() -> list[dict[str, Any]]:
    data = load_profiles()
    out: list[dict[str, Any]] = []
    for name in sorted(data.keys()):
        item = data[name]
        out.append(
            {
                "name": name,
                "base_url": item.get("base_url", ""),
                "model": item.get("model", ""),
                "has_key": bool(item.get("api_key", "")),
                "key_hint": _mask_key(item.get("api_key", "")),
            }
        )
    return out


def save_config_updates(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config(CONFIG_PATH)
    api = cfg.setdefault("api", {})
    tr = cfg.setdefault("translate", {})
    for key in ("ocr_base_url", "ocr_api_key_env", "ocr_model", "base_url", "api_key_env", "translate_model"):
        if key in updates and str(updates[key]).strip():
            api[key] = str(updates[key]).strip()
    if "min_request_interval_sec" in updates:
        try:
            api["min_request_interval_sec"] = max(0.0, float(updates["min_request_interval_sec"]))
        except (TypeError, ValueError):
            pass
    if "keep_speaker_tags" in updates:
        tr["keep_speaker_tags"] = bool(updates["keep_speaker_tags"])
    if "polish" in updates:
        tr["polish"] = bool(updates["polish"])
    if "telegram_enabled" in updates:
        cfg.setdefault("notify", {})["telegram_enabled"] = bool(updates["telegram_enabled"])
    if "auto_wait_quota_reset" in updates:
        api["auto_wait_quota_reset"] = bool(updates["auto_wait_quota_reset"])
    if "quota_wait_hours" in updates:
        try:
            api["quota_wait_hours"] = max(0.5, float(updates["quota_wait_hours"]))
        except (TypeError, ValueError):
            pass
    # Docker 單檔 bind mount 不允許 os.replace()（會 EBUSY），改為直接原地寫入
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    return cfg


# 支援的媒體根目錄（Docker 內外皆自動相容）
CANDIDATE_ROOTS = [
    ("Media", Path("/media")),
    ("NAS Share", Path("/nas_share")),
    ("本地資料夾", APP_DIR),
]


def get_browse_roots() -> list[dict[str, str]]:
    seen: set[Path] = set()
    roots: list[dict[str, str]] = []
    for label, p in CANDIDATE_ROOTS:
        try:
            rp = p.resolve()
        except OSError:
            continue
        if p.exists() and p.is_dir() and rp not in seen:
            seen.add(rp)
            roots.append({"label": label, "path": str(rp)})
    return roots


def is_under_allowed_roots(target: Path) -> bool:
    try:
        rp = target.resolve()
    except OSError:
        return False
    for r in get_browse_roots():
        root_p = Path(r["path"]).resolve()
        if rp == root_p or root_p in rp.parents:
            return True
    return False


_ASS_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")
_SRT_TIME_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})[,.](\d{3})$")
_TAG_STRIP_RE = re.compile(r"^\s*\[(?:左|中|右)(?:/[^\]]+)?\]\s*", re.MULTILINE)
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]*\}")


def _parse_ass_ts(s: str) -> float:
    m = _ASS_TIME_RE.match(s.strip())
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 100.0


def _parse_srt_ts(s: str) -> float:
    m = _SRT_TIME_RE.match(s.strip())
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 1000.0


def _fmt_ass_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    cs = int(round(sec * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _find_sub_for_video(vp: Path) -> Path | None:
    for sx in (".zh-TW.ass", ".ja-zh.ass", ".zh-TW.srt", ".ja-zh.srt"):
        cand = vp.with_suffix(sx)
        if cand.exists() and cand.is_file():
            return cand
    return None


def _load_jp_refs(vp: Path) -> list[dict[str, Any]]:
    try:
        cfg = load_config(CONFIG_PATH)
        tr_p = get_work_dir(vp, cfg) / "translated.json"
        if tr_p.exists():
            data = json.loads(tr_p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def _parse_sub_events(sub_p: Path, jp_refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    text = sub_p.read_text(encoding="utf-8", errors="replace")
    events: list[dict[str, Any]] = []
    if sub_p.suffix.lower() == ".ass":
        for line in text.splitlines():
            if not line.startswith("Dialogue:"):
                continue
            parts = line.split(",", 9)
            if len(parts) < 10:
                continue
            st = _parse_ass_ts(parts[1])
            et = _parse_ass_ts(parts[2])
            style_raw = parts[3].strip()
            body = parts[9]
            is_top = style_raw.lower() == "top" or "\\an8" in body or "\an8" in body
            clean = _ASS_OVERRIDE_RE.sub("", body).replace("\\N", "\n").replace("\\n", "\n").strip()
            events.append({"start": round(st, 2), "end": round(et, 2), "style": "Top" if is_top else "Bottom", "text": clean, "jp": ""})
    else:
        for block in re.split(r"\r?\n\r?\n+", text.strip()):
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            if len(lines) < 2:
                continue
            ts_idx = 1 if "-->" in lines[1] else (0 if "-->" in lines[0] else -1)
            if ts_idx == -1:
                continue
            a, b = [x.strip() for x in lines[ts_idx].split("-->", 1)]
            st, et = _parse_srt_ts(a), _parse_srt_ts(b)
            clean = "\n".join(lines[ts_idx + 1 :]).strip()
            events.append({"start": round(st, 2), "end": round(et, 2), "style": "Bottom", "text": clean, "jp": ""})

    if jp_refs:
        for ev in events:
            best = []
            for r in jp_refs:
                rs, re_ = float(r.get("start", 0.0)), float(r.get("end", 0.0))
                if re_ >= ev["start"] - 0.5 and rs <= ev["end"] + 0.5:
                    jp_t = _TAG_STRIP_RE.sub("", str(r.get("jp", ""))).strip()
                    if jp_t and jp_t not in best:
                        best.append(jp_t)
            if best:
                ev["jp"] = best[-1] if len(best) == 1 else " / ".join(best[:2])
    return events


def _build_ass_from_events(events: list[dict[str, Any]]) -> str:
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
    ordered = sorted(events, key=lambda x: (float(x.get("start", 0.0)), 0 if x.get("style") == "Top" else 1))
    lines: list[str] = []
    for ev in ordered:
        txt = str(ev.get("text", "")).strip()
        if not txt:
            continue
        st = max(0.0, float(ev.get("start", 0.0)))
        et = max(st + 0.1, float(ev.get("end", st + 1.0)))
        style = "Top" if str(ev.get("style", "")).lower() == "top" else "Bottom"
        safe_txt = txt.replace("{", "（").replace("}", "）").replace("\r\n", "\n").replace("\n", "\\N")
        lines.append(f"Dialogue: 0,{_fmt_ass_ts(st)},{_fmt_ass_ts(et)},{style},,0,0,0,,{safe_txt}")
    return header + "\n".join(lines) + "\n"


class JobState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.running = False
        self.video = ""
        self.status = "idle"  # idle / running / done / error
        self.exit_code: int | None = None
        self.logs: list[str] = []
        self.output_srt = ""
        self.started_at = 0.0
        self.finished_at = 0.0
        self.proc: subprocess.Popen[str] | None = None
        self.queue: list[dict[str, Any]] = []
        self.queue_done = 0
        self.queue_total = 0
        self.wait_until = 0.0
        self.wait_cancel = threading.Event()
        self.wait_resume_now = threading.Event()

    def append_log(self, line: str) -> None:
        with self.lock:
            self.logs.append(line.rstrip("\n"))
            if len(self.logs) > 600:
                self.logs = self.logs[-600:]

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            elapsed = 0.0
            if self.started_at:
                end = self.finished_at if self.finished_at else time.time()
                elapsed = max(0.0, end - self.started_at)
            return {
                "running": self.running,
                "status": self.status,
                "video": self.video,
                "exit_code": self.exit_code,
                "output_srt": self.output_srt,
                "elapsed_sec": round(elapsed, 1),
                "progress": parse_progress(self.logs, elapsed, self.status),
                "queue": [
                    {"idx": i, "video": q["video"], "name": Path(q["video"]).name, "start_step": q.get("start_step", 1)}
                    for i, q in enumerate(self.queue)
                ],
                "queue_done": self.queue_done,
                "queue_total": self.queue_total,
                "wait_remaining_sec": max(0, int(round(self.wait_until - time.time()))) if self.status == "waiting" and self.wait_until else 0,
                "logs": list(self.logs),
            }




def send_telegram_message(message: str) -> tuple[bool, str]:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False, "尚未設定 TG_BOT_TOKEN 或 TG_CHAT_ID 環境變數"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": message}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("ok"):
            return True, "已發送"
        return False, str(data.get("description", "Telegram 回傳失敗"))
    except Exception as err:
        return False, str(err)


def fmt_duration(sec: float) -> str:
    sec = max(0, int(round(sec)))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h {m}m {s}s"
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"


_RE_OCR = re.compile(r"完成批次\s+(\d+)/(\d+)")
_RE_TR = re.compile(r"已翻譯\s+(\d+)/(\d+)\s*句")
_RE_POL = re.compile(r"已潤飾\s+(\d+)/(\d+)\s*句")
_RE_SCAN = re.compile(r"已掃描\s+(\d+)\s*幀")


def _compute_quota_wait_seconds(logs: list[str], default_hours: float) -> tuple[float, str]:
    """依 API 429 錯誤訊息動態計算等待秒數（忽略 Agnes AI 5 分鐘節流提示，改對齊 UTC 午夜重置）。"""
    import datetime as _dt
    blob = "\n".join(logs[-12:])
    low = blob.lower()
    # 1. Agnes AI 每日免費額度耗盡：訊息中的 Try again after 只是 5 分鐘節流，實際每日額度於 UTC 00:00 重置（台灣時間 08:00）
    if "used up today's text quota" in low or "every 5 minutes" in low:
        now_utc = _dt.datetime.now(_dt.timezone.utc)
        next_midnight = (now_utc + _dt.timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
        wait_s = max(900.0, (next_midnight - now_utc).total_seconds())
        return wait_s, "偵測到每日額度重置點（UTC 00:01 / 台灣 08:01）"
    # 2. 明確的 "Try again after HH:MM:SS"（當間隔 > 10 分鐘時視為真實重置時間）
    m_after = re.search(r"try again after\s+(\d{1,2}):(\d{2}):(\d{2})", low)
    if m_after:
        hh, mm, ss = int(m_after.group(1)), int(m_after.group(2)), int(m_after.group(3))
        now_utc = _dt.datetime.now(_dt.timezone.utc)
        target_utc = now_utc.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if target_utc <= now_utc:
            target_utc += _dt.timedelta(days=1)
        diff = (target_utc - now_utc).total_seconds()
        if diff >= 600:
            return diff + 15.0, "依 API 回傳重置時間"
    # 3. 退回使用者設定的預設等待時數
    return max(0.5, float(default_hours)) * 3600.0, f"依預設 {default_hours:g} 小時"


def parse_progress(logs: list[str], elapsed_sec: float, status: str) -> dict[str, Any]:
    if status == "done":
        return {"pct": 100.0, "phase": "已完成", "eta_sec": None}
    if status == "idle":
        return {"pct": 0.0, "phase": "待機中", "eta_sec": None}
    if status == "waiting":
        return {"pct": 0.0, "phase": "等待每日額度重置", "eta_sec": None}

    ocr_cur = ocr_tot = 0
    tr_cur = tr_tot = 0
    pol_cur = pol_tot = 0
    scanned = 0
    for line in logs:
        m = _RE_OCR.search(line)
        if m:
            ocr_cur, ocr_tot = int(m.group(1)), int(m.group(2))
        m = _RE_TR.search(line)
        if m:
            tr_cur, tr_tot = int(m.group(1)), int(m.group(2))
        m = _RE_POL.search(line)
        if m:
            pol_cur, pol_tot = int(m.group(1)), int(m.group(2))
        m = _RE_SCAN.search(line)
        if m:
            scanned = int(m.group(1))

    # 依各階段典型耗時權重估算整體百分比
    if pol_tot > 0:
        frac = pol_cur / max(1, pol_tot)
        pct = 90.0 + frac * 9.0
        phase = f"階段三：潤飾 {pol_cur}/{pol_tot} 句"
    elif tr_tot > 0:
        frac = tr_cur / max(1, tr_tot)
        pct = 78.0 + frac * 12.0
        phase = f"第 3 步：翻譯 {tr_cur}/{tr_tot} 句"
    elif ocr_tot > 0:
        frac = ocr_cur / max(1, ocr_tot)
        pct = 6.0 + frac * 72.0
        phase = f"第 2 步：OCR {ocr_cur}/{ocr_tot} 批"
    elif scanned > 0:
        pct = min(5.5, 1.0 + scanned / 400.0)
        phase = f"第 1 步：抽幀已掃描 {scanned} 幀"
    else:
        pct = 1.0
        phase = "準備中..."

    eta_sec = None
    if status == "running" and pct >= 8.0 and elapsed_sec >= 5.0:
        total_est = elapsed_sec / (pct / 100.0)
        eta_sec = max(0.0, total_est - elapsed_sec)
    return {"pct": round(min(99.5, pct), 1), "phase": phase, "eta_sec": round(eta_sec, 0) if eta_sec is not None else None}


JOB = JobState()


def enqueue_translation_job(params: dict[str, Any], from_queue: bool = False) -> tuple[bool, str]:
    video_str = str(params.get("video", "")).strip()
    if not video_str:
        return False, "請先選擇影片檔案"
    vp = Path(video_str)
    if not vp.exists() or not vp.is_file() or not is_under_allowed_roots(vp):
        return False, "找不到影片或路徑不在允許的資料夾內"
    ok_k = str(params.get("ocr_api_key", "")).strip()
    sk_k = str(params.get("sub_api_key", "")).strip()
    if ok_k or sk_k:
        save_api_keys({"OCR_API_KEY": ok_k, "SUB_API_KEY": sk_k})
    with JOB.lock:
        if JOB.running:
            JOB.queue.append(dict(params))
            JOB.queue_total += 1
            return True, f"已加入佇列（目前排第 {len(JOB.queue)} 位）：{vp.name}"
        if not from_queue:
            JOB.queue_total = max(JOB.queue_total, 1)
    return start_translation_job(params)


def start_translation_job(params: dict[str, Any]) -> tuple[bool, str]:
    video_str = str(params.get("video", "")).strip()
    if not video_str:
        return False, "請先選擇影片檔案"
    vp = Path(video_str)
    if not vp.exists() or not vp.is_file() or not is_under_allowed_roots(vp):
        return False, "找不到影片或路徑不在允許的資料夾內"

    start_step = int(params.get("start_step", 1))
    bilingual = bool(params.get("bilingual", False))
    export_fmt = str(params.get("format", "ass")).lower()
    clean = bool(params.get("clean", True))
    reset_cache = bool(params.get("reset_cache", False))
    ocr_key = str(params.get("ocr_api_key", "")).strip()
    sub_key = str(params.get("sub_api_key", "")).strip()
    if ocr_key or sub_key:
        save_api_keys({"OCR_API_KEY": ocr_key, "SUB_API_KEY": sub_key})

    with JOB.lock:
        if JOB.running:
            return False, "目前已有任務正在執行中，請等它完成"
        JOB.running = True
        JOB.status = "running"
        JOB.video = str(vp)
        JOB.exit_code = None
        JOB.output_srt = ""
        JOB.logs = []
        JOB.started_at = time.time()
        JOB.finished_at = 0.0

    def worker() -> None:
        try:
            config = load_config(CONFIG_PATH)
            if reset_cache:
                wd = get_work_dir(vp, config)
                if start_step <= 2:
                    to_del = ("raw_jp.json", "translated.json", "glossary.json")
                    msg = "已清除舊的 OCR 與翻譯快取，準備從 OCR 重新執行。"
                elif start_step == 3:
                    to_del = ("translated.json", "glossary.json")
                    msg = "已清除舊的翻譯快取（保留 OCR raw_jp.json），準備重新翻譯。"
                else:
                    to_del = ()
                    msg = "僅重新匯出字幕，不清除快取。"
                for fn in to_del:
                    fp = wd / fn
                    if fp.exists():
                        fp.unlink()
                JOB.append_log(msg)

            cmd = [sys.executable, "-u", str(APP_DIR / "run.py"), str(vp), "-c", str(CONFIG_PATH)]
            cmd += ["--start-step", str(start_step)]
            if bilingual:
                cmd.append("--bilingual")
            if export_fmt in ("ass", "srt"):
                cmd += ["--format", export_fmt]
            if clean:
                cmd.append("--clean")

            env = os.environ.copy()
            eff_ocr = get_effective_key("OCR_API_KEY", ocr_key)
            eff_sub = get_effective_key("SUB_API_KEY", sub_key)
            if eff_ocr:
                env["OCR_API_KEY"] = eff_ocr
            if eff_sub:
                env["SUB_API_KEY"] = eff_sub

            JOB.append_log(f"開始執行：{' '.join(cmd)}")
            proc = subprocess.Popen(
                cmd,
                cwd=str(APP_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            with JOB.lock:
                JOB.proc = proc

            assert proc.stdout is not None
            for line in proc.stdout:
                JOB.append_log(line)

            ret = proc.wait()
            base_suf = ".ja-zh" if bilingual else ".zh-TW"
            suffix = f"{base_suf}.{export_fmt if export_fmt in ('ass', 'srt') else 'ass'}"
            expected_srt = vp.with_suffix(suffix)
            with JOB.lock:
                JOB.exit_code = ret
                JOB.running = False
                JOB.finished_at = time.time()
                JOB.proc = None
                if ret == 0:
                    JOB.status = "done"
                    if expected_srt.exists():
                        JOB.output_srt = str(expected_srt)
                elif ret == 75:
                    auto_wait = bool(config.get("api", {}).get("auto_wait_quota_reset", True))
                    wait_hours = max(0.5, float(config.get("api", {}).get("quota_wait_hours", 24)))
                    resume_item = dict(params)
                    resume_item["start_step"] = min(start_step, 2) if (get_work_dir(vp, config) / "timeline.json").exists() else 1
                    resume_item["reset_cache"] = False
                    JOB.queue.insert(0, resume_item)
                    if auto_wait:
                        wait_secs, wait_reason = _compute_quota_wait_seconds(JOB.logs, wait_hours)
                        JOB.status = "waiting"
                        JOB.wait_until = time.time() + wait_secs
                        JOB._wait_reason = wait_reason
                        JOB.wait_cancel.clear()
                        JOB.wait_resume_now.clear()
                    else:
                        JOB.status = "paused"
                        JOB.wait_until = 0.0
                else:
                    JOB.status = "error"
            if bool(config.get("notify", {}).get("telegram_enabled", True)):
                snap = JOB.snapshot()
                dur_str = fmt_duration(snap["elapsed_sec"])
                if ret == 0:
                    msg = f"✅ 硬字幕翻譯完成\n影片：{vp.name}\n步驟：第 {start_step}→4 步\n耗時：{dur_str}\n輸出：{snap['output_srt'] or '(無輸出)'}"
                elif ret == 75:
                    if JOB.status == "waiting":
                        rem_h = max(0.1, (JOB.wait_until - time.time()) / 3600.0)
                        reason = getattr(JOB, "_wait_reason", "")
                        resume_ts = time.strftime("%m/%d %H:%M", time.localtime(JOB.wait_until))
                        msg = f"⏳ 每日額度已用完，將自動等待約 {rem_h:.1f} 小時後續跑\n影片：{vp.name}\n預計恢復：{resume_ts}（{reason}）\n佇列剩餘：{len(JOB.queue)} 部"
                    else:
                        msg = f"⏸ 佇列已暫停（每日額度已用完）\n影片：{vp.name}\n已放回佇列第 1 位，剩餘 {len(JOB.queue)} 部。"
                else:
                    last_line = snap["logs"][-1] if snap["logs"] else ""
                    msg = f"❌ 硬字幕翻譯失敗\n影片：{vp.name}\n步驟：第 {start_step}→4 步\n耗時：{dur_str}\n錯誤：{last_line[:180]}"
                ok_tg, tg_info = send_telegram_message(msg)
                if ok_tg:
                    JOB.append_log("已發送 Telegram 通知。")
                elif "尚未設定" not in tg_info:
                    JOB.append_log(f"[警告] Telegram 通知發送失敗：{tg_info}")
            next_job = None
            if ret == 75 and JOB.status == "waiting":
                rem_h = max(0.1, (JOB.wait_until - time.time()) / 3600.0)
                reason = getattr(JOB, "_wait_reason", "")
                resume_ts = time.strftime("%m/%d %H:%M", time.localtime(JOB.wait_until))
                JOB.append_log(f"[等待額度重置] 將於約 {rem_h:.1f} 小時後（{resume_ts}，{reason}）自動續跑：{vp.name}")
                def wait_and_resume() -> None:
                    while True:
                        if JOB.wait_cancel.is_set():
                            with JOB.lock:
                                JOB.status = "paused"
                                JOB.wait_until = 0.0
                            JOB.append_log("已取消自動等待，佇列保持暫停。")
                            return
                        if JOB.wait_resume_now.is_set() or time.time() >= JOB.wait_until:
                            break
                        time.sleep(2)
                    item = None
                    with JOB.lock:
                        JOB.wait_until = 0.0
                        if JOB.queue:
                            item = JOB.queue.pop(0)
                        else:
                            JOB.status = "idle"
                    if item:
                        JOB.append_log(f"額度等待結束，自動續跑：{Path(item['video']).name}")
                        start_translation_job(item)
                threading.Thread(target=wait_and_resume, daemon=True).start()
            elif ret != 75:
                with JOB.lock:
                    JOB.queue_done += 1
                    if JOB.queue:
                        next_job = JOB.queue.pop(0)
            if next_job:
                JOB.append_log(f"自動接續下一部：{Path(next_job['video']).name}")
                start_translation_job(next_job)
        except Exception as err:
            JOB.append_log(f"[系統錯誤] {err}")
            with JOB.lock:
                JOB.running = False
                JOB.status = "error"
                JOB.exit_code = -1
                JOB.finished_at = time.time()
                JOB.proc = None

    threading.Thread(target=worker, daemon=True).start()
    return True, "已啟動任務"


HTML_PAGE = r"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>硬字幕 AI 翻譯工具</title>
<style>
  :root {
    --bg: #0f1117; --card: #181b24; --border: #2a2f3d;
    --text: #e6e9f2; --muted: #98a2b3; --accent: #4f8cff;
    --ok: #2ecc71; --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, "Noto Sans TC", sans-serif; background: var(--bg); color: var(--text); }
  .wrap { max-width: 1080px; margin: 0 auto; padding: 20px; }
  header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }
  h1 { font-size: 20px; margin: 0; }
  .badge { font-size: 12px; padding: 3px 8px; border-radius: 99px; background: #232838; color: var(--muted); }
  .grid { display: grid; grid-template-columns: 1.15fr 1fr; gap: 16px; }
  .grid > *, .grid-eq > *, .prof-grid > * { min-width: 0; }
  .grid-eq { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .prof-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px; }
  @media (max-width: 820px) { .grid, .grid-eq, .prof-grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; min-width: 0; overflow-x: hidden; }
  .prof-box { background: #12151e; border: 1px solid var(--border); border-radius: 8px; padding: 12px; margin-bottom: 14px; min-width: 0; }
  .prof-row { display: flex; gap: 6px; align-items: center; min-width: 0; }
  .prof-row select { flex: 1; min-width: 0; width: 0; max-width: 100%; overflow: hidden; text-overflow: ellipsis; }
  .field { min-width: 0; }
  input[type=text], input[type=password], select { max-width: 100%; min-width: 0; }
  .roots { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
  button, select, input[type=text], input[type=password] {
    font-size: 14px; border-radius: 8px; border: 1px solid var(--border);
    background: #12151e; color: var(--text); padding: 7px 11px;
  }
  button { cursor: pointer; background: #222738; }
  button:hover { background: #2d344a; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }
  button.primary:hover { filter: brightness(1.08); }
  button.primary:disabled { opacity: 0.5; cursor: not-allowed; }
  button.danger { background: #3b1d24; border-color: #6b2431; color: #ff99a8; }
  .pathbar { font-size: 12px; color: var(--muted); word-break: break-all; margin: 6px 0 10px; display: flex; gap: 8px; align-items: center; }
  .list { max-height: 440px; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px; background: #12151e; }
  .row { display: flex; align-items: center; justify-content: space-between; padding: 8px 10px; border-bottom: 1px solid #1d2130; cursor: pointer; gap: 8px; }
  .row:last-child { border-bottom: 0; }
  .row:hover { background: #1c2233; }
  .row.selected { background: #1e2d4f; border-left: 3px solid var(--accent); }
  .name { font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tag-ok { font-size: 11px; color: var(--ok); background: #142f22; padding: 2px 6px; border-radius: 6px; flex-shrink: 0; }
  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .checks { display: flex; flex-direction: column; gap: 6px; font-size: 13px; margin-bottom: 12px; }
  .checks label { display: flex; align-items: center; gap: 8px; cursor: pointer; }
  .logbox {
    margin-top: 16px; background: #0b0d12; border: 1px solid var(--border); border-radius: 8px;
    padding: 12px; font-family: ui-monospace, SFMono-Regular, monospace; font-size: 12px;
    height: 260px; overflow-y: auto; white-space: pre-wrap; color: #c7d2e5;
  }
  .status-line { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 12px; font-size: 13px; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; }
  .fav-wrap { display: flex; gap: 6px; flex-wrap: wrap; margin: 6px 0 8px; align-items: center; }
  .fav-chip { display: inline-flex; align-items: center; gap: 4px; background: #262136; border: 1px solid #4a3f6b; border-radius: 99px; padding: 3px 10px; font-size: 12px; color: #e2d9ff; cursor: pointer; }
  .fav-chip:hover { background: #342c4c; }
  .fav-x { color: #b7a9df; cursor: pointer; padding: 0 2px; font-weight: bold; }
  .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,0.72); display: none; align-items: center; justify-content: center; z-index: 9999; padding: 16px; }
  .modal-box { background: #181b24; border: 2px solid #4f8cff; border-radius: 14px; max-width: 520px; width: 100%; padding: 22px; box-shadow: 0 20px 60px rgba(0,0,0,0.6); }
  .modal-title { font-size: 20px; font-weight: 700; margin: 0 0 12px; }
  .modal-warn { background: #3b2a10; border: 1px solid #d97706; color: #fde68a; border-radius: 8px; padding: 10px 12px; margin: 10px 0; font-size: 14px; font-weight: 600; }
  .prog-wrap { width: 100%; height: 10px; background: #12151e; border: 1px solid var(--border); border-radius: 99px; overflow: hidden; margin: 10px 0 6px; }
  .prog-bar { height: 100%; width: 0%; background: linear-gradient(90deg, #4f8cff, #2ecc71); transition: width 0.4s ease; }
  .modal-info { background: #12151e; border: 1px solid #2a2f3d; border-radius: 8px; padding: 12px; font-size: 14px; line-height: 1.7; }
  .ico { width: 15px; height: 15px; stroke: currentColor; fill: none; stroke-width: 1.9; stroke-linecap: round; stroke-linejoin: round; flex-shrink: 0; vertical-align: -2px; }
  .ico-lg { width: 20px; height: 20px; stroke: #4f8cff; }
  .ico-ok { stroke: #2ecc71; }
  .ico-warn { stroke: #f5b041; }
  .ico-err { stroke: #ff6b81; }
  button, summary, .fav-chip > span:first-child, .row .name, header h1, .modal-title { display: inline-flex; align-items: center; gap: 6px; }
  .row .name { display: flex; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tag-nosub { font-size: 11px; padding: 2px 7px; border-radius: 6px; background: #2c2416; border: 1px solid #6b5122; color: #f5b041; flex-shrink: 0; cursor: pointer; }
  .btn-nosub { font-size: 11px; padding: 2px 7px; border-radius: 6px; background: transparent; border: 1px solid var(--border); color: var(--muted); flex-shrink: 0; cursor: pointer; margin-left: 4px; }
  .btn-nosub:hover { border-color: #6b5122; color: #f5b041; }
  .file-chk { width: 15px; height: 15px; margin: 0 8px 0 0; accent-color: #4f8cff; cursor: pointer; flex-shrink: 0; }
  .batchbar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 8px; padding: 6px 8px; background: #12151e; border: 1px solid var(--border); border-radius: 8px; font-size: 12px; }
  .batchbar button { padding: 4px 9px; font-size: 12px; }
  .batch-count { color: var(--muted); margin-left: auto; margin-right: 4px; }
  button.primary:disabled { opacity: 0.45; cursor: not-allowed; }
  .eng-card { background: #12151e; border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; min-width: 0; }
  .eng-title { font-size: 12px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 8px; }
  .eng-meta { font-size: 12px; color: #7e889b; margin-top: 7px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .sec-divider { border: 0; border-top: 1px solid var(--border); margin: 16px 0; }
  .sec-title { font-size: 12px; font-weight: 600; color: var(--muted); margin-bottom: 10px; letter-spacing: 0.03em; }
  .checks-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px 16px; margin-bottom: 14px; }
  @media (max-width: 720px) { .checks-grid { grid-template-columns: 1fr; } }
  .checks-grid label { display: flex; align-items: center; gap: 8px; font-size: 13px; color: var(--text); cursor: pointer; }
  .adv-details { background: #12151e; border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; margin-top: 14px; }
  .adv-details > summary { font-size: 13px; font-weight: 600; color: var(--muted); cursor: pointer; user-select: none; }
  .adv-details[open] > summary { color: var(--text); margin-bottom: 12px; }
  .adv-bar { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; padding-top: 12px; margin-top: 12px; border-top: 1px solid var(--border); }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1><svg class="ico ico-lg" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="M7 4v16M17 4v16M2 9h5M2 15h5M17 9h5M17 15h5"/></svg><span>日文硬字幕 AI 翻譯工具</span></h1>
    <span class="badge" id="modelBadge">載入設定中...</span>
  </header>

  <div class="grid">
    <section class="card">
      <div style="font-weight:600;margin-bottom:8px;">1. 選擇影片</div>
      <div class="roots" id="roots"></div>
      <div class="fav-wrap" id="favBar"></div>
      <div class="pathbar">
        <button id="upBtn" type="button"><svg class="ico" viewBox="0 0 24 24"><path d="M12 19V5M5 12l7-7 7 7"/></svg><span>上一層</span></button>
        <button id="pinBtn" type="button" title="將目前資料夾加入常用"><svg class="ico" viewBox="0 0 24 24"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg><span>釘選資料夾</span></button>
        <button id="queueFolderBtn" type="button" title="將此資料夾內尚未有字幕的影片全部加入排程"><svg class="ico" viewBox="0 0 24 24"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg><span>未翻譯全排隊</span></button>
        <span id="curPath"></span>
      </div>
      <div class="batchbar">
        <button type="button" id="selTodoBtn">全選未翻譯</button>
        <button type="button" id="selAllBtn">全選本頁</button>
        <button type="button" id="selClearBtn">清除</button>
        <span class="batch-count" id="selCountText">已勾選 0 部</span>
        <button type="button" class="primary" id="queueSelectedBtn" disabled><svg class="ico" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg><span>加入已選（0）</span></button>
      </div>
      <div class="list" id="fileList"></div>
    </section>

    <section class="card">
      <div style="font-weight:600;margin-bottom:10px;">2. 翻譯設定</div>
      <div class="field">
        <label>已選影片</label>
        <input type="text" id="selectedVideo" style="width:100%" readonly placeholder="請從左側點選影片">
      </div>
      <div class="field">
        <label>執行起始步驟</label>
        <select id="startStep" style="width:100%">
          <option value="1">完整執行（1→4：抽幀 → OCR → 翻譯 → 匯出）</option>
          <option value="2">從第 2 步接續（重跑 OCR → 翻譯 → 匯出）</option>
          <option value="3">從第 3 步接續（只重翻 → 匯出）</option>
          <option value="4">只重匯出字幕（.ass / .srt）</option>
        </select>
      </div>
      <div class="checks">
        <label><input type="checkbox" id="exportSrt"> 匯出 .srt（預設為 .ass）</label>
        <label><input type="checkbox" id="bilingual"> 匯出中＋日雙語字幕</label>
        <label><input type="checkbox" id="clean" checked> 完成後自動清理暫存圖片</label>
        <label><input type="checkbox" id="resetCache"> 強制重跑所選步驟</label>
      </div>
      <div class="field">
        <label>OCR API Key <span id="ocrKeyStatus" style="color:var(--ok);"></span></label>
        <input type="password" id="ocrKey" style="width:100%" placeholder="輸入新 Key">
      </div>
      <div class="field">
        <label>翻譯 API Key <span id="subKeyStatus" style="color:var(--ok);"></span></label>
        <input type="password" id="subKey" style="width:100%" placeholder="輸入新 Key">
      </div>
      <div class="actions">
        <button class="primary" id="startBtn" type="button"><svg class="ico" viewBox="0 0 24 24"><polygon points="6 4 20 12 6 20 6 4"/></svg><span>開始翻譯</span></button>
        <button id="enqueueBtn" type="button"><svg class="ico" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg><span>加入佇列</span></button>
        <button class="danger" id="stopBtn" type="button" style="display:none;"><svg class="ico" viewBox="0 0 24 24"><rect x="5" y="5" width="14" height="14" rx="2"/></svg><span>中止</span></button>
        <button class="primary" id="resumeBtn" type="button" style="display:none;"><svg class="ico" viewBox="0 0 24 24"><polygon points="6 4 20 12 6 20 6 4"/></svg><span>立即繼續</span></button>
        <a id="downloadBtn" style="display:none;text-decoration:none;" target="_blank">
          <button type="button"><svg class="ico" viewBox="0 0 24 24"><path d="M12 5v14M5 12l7 7 7-7"/></svg><span>下載字幕檔</span></button>
        </a>
        <a id="editSubBtn" style="display:none;text-decoration:none;">
          <button type="button"><svg class="ico" viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg><span>編輯字幕</span></button>
        </a>
      </div>
    </section>
  </div>

  <details class="card" style="margin-top:16px;" id="settingsPanel">
    <summary style="font-weight:600;cursor:pointer;user-select:none;"><svg class="ico" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg><span>模型與翻譯設定</span></summary>
    <div style="margin-top:14px;">
      <!-- 區塊 1：日常一鍵切換 -->
      <div class="sec-title">快速切換供應商</div>
      <div class="prof-grid">
        <div class="eng-card">
          <div class="eng-title">OCR 引擎（辨識圖片字幕）</div>
          <div class="prof-row">
            <select id="profOcrSel"></select>
            <button type="button" class="primary" id="profApplyOcrBtn" style="white-space:nowrap;padding:6px 12px;flex-shrink:0;">套用</button>
            <button type="button" id="testOcrApiBtn" style="white-space:nowrap;padding:6px 10px;flex-shrink:0;">測試</button>
          </div>
          <div class="eng-meta" id="ocrMetaText">目前：載入中...</div>
        </div>
        <div class="eng-card">
          <div class="eng-title">翻譯引擎（日譯繁中）</div>
          <div class="prof-row">
            <select id="profTrSel"></select>
            <button type="button" class="primary" id="profApplyTrBtn" style="white-space:nowrap;padding:6px 12px;flex-shrink:0;">套用</button>
            <button type="button" id="testTrApiBtn" style="white-space:nowrap;padding:6px 10px;flex-shrink:0;">測試</button>
          </div>
          <div class="eng-meta" id="trMetaText">目前：載入中...</div>
        </div>
      </div>

      <hr class="sec-divider">

      <!-- 區塊 2：執行偏好 -->
      <div class="sec-title">執行偏好</div>
      <div style="display:flex;flex-wrap:wrap;gap:14px;margin-bottom:12px;">
        <div class="field" style="width:170px;margin-bottom:0;">
          <label>請求間隔（秒）</label>
          <input type="text" id="cfgInterval" style="width:100%">
        </div>
        <div class="field" style="width:170px;margin-bottom:0;">
          <label>額度等待（小時）</label>
          <input type="text" id="cfgQuotaHours" style="width:100%">
        </div>
      </div>
      <div class="checks-grid">
        <label><input type="checkbox" id="cfgAutoWait"> 額度耗盡時自動等待重置後續跑</label>
        <label><input type="checkbox" id="cfgPolish"> 啟用翻譯通順度潤飾</label>
        <label><input type="checkbox" id="cfgKeepTags"> 保留 [左]/[中]/[右] 標籤</label>
        <label><input type="checkbox" id="cfgTgNotify"> Telegram 完成通知</label>
      </div>

      <!-- 區塊 3：預設收合的進階端點與設定檔管理 -->
      <details class="adv-details">
        <summary>進階：手動編輯端點、模型與管理設定檔</summary>
        <div class="grid-eq">
          <div>
            <div class="field"><label>OCR Base URL</label><input type="text" id="cfgOcrUrl" style="width:100%"></div>
            <div class="field">
              <label>OCR 模型</label>
              <div style="display:flex;gap:6px;">
                <input type="text" id="cfgOcrModel" style="flex:1;min-width:0;width:0;">
                <button type="button" id="fetchOcrModelsBtn" style="white-space:nowrap;padding:6px 10px;">拉取清單</button>
              </div>
              <select id="cfgOcrModelSel" style="width:100%;margin-top:6px;display:none;"></select>
            </div>
            <div class="field" style="margin-bottom:0;"><label>OCR 金鑰變數</label><input type="text" id="cfgOcrEnv" style="width:100%"></div>
          </div>
          <div>
            <div class="field"><label>翻譯 Base URL</label><input type="text" id="cfgTrUrl" style="width:100%"></div>
            <div class="field">
              <label>翻譯模型</label>
              <div style="display:flex;gap:6px;">
                <input type="text" id="cfgTrModel" style="flex:1;min-width:0;width:0;">
                <button type="button" id="fetchTrModelsBtn" style="white-space:nowrap;padding:6px 10px;">拉取清單</button>
              </div>
              <select id="cfgTrModelSel" style="width:100%;margin-top:6px;display:none;"></select>
            </div>
            <div class="field" style="margin-bottom:0;"><label>翻譯金鑰變數</label><input type="text" id="cfgTrEnv" style="width:100%"></div>
          </div>
        </div>
        <div class="adv-bar">
          <input type="text" id="profNameInput" placeholder="新設定檔名稱（例：Provider-A）" style="width:190px;max-width:100%;">
          <button type="button" id="profSaveOcrBtn" style="padding:6px 10px;">存目前 OCR</button>
          <button type="button" id="profSaveTrBtn" style="padding:6px 10px;">存目前翻譯</button>
          <button type="button" id="profDelBtn" style="padding:6px 10px;color:#ff99a8;">刪除所選翻譯檔</button>
          <button type="button" id="presetAgnes" style="margin-left:auto;padding:6px 10px;">重設為範例</button>
        </div>
      </details>

      <!-- 統一底部動作列 -->
      <div class="actions" style="align-items:center;margin-top:14px;">
        <button class="primary" type="button" id="saveCfgBtn"><svg class="ico" viewBox="0 0 24 24"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/></svg><span>儲存設定</span></button>
        <button type="button" id="testTgBtn"><svg class="ico" viewBox="0 0 24 24"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg><span>測試通知</span></button>
        <span id="cfgSaveMsg" style="font-size:13px;color:var(--ok);"></span>
      </div>
    </div>
  </details>

  <section class="card" style="margin-top:16px;">
    <div class="status-line">
      <span id="statusText">狀態：待機中</span>
      <span id="elapsedText" style="color:var(--muted);"></span>
    </div>
    <div class="prog-wrap"><div class="prog-bar" id="progBar"></div></div>
    <div id="phaseText" style="font-size:12px;color:var(--muted);margin-bottom:4px;">待機中（0%）</div>
    <div id="queueBox" style="display:none;margin:6px 0 8px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:#12151e;font-size:12px;"></div>
    <div class="logbox" id="logBox">尚未開始任務。</div>
  </section>
</div>

<div class="modal-bg" id="confirmModal">
  <div class="modal-box">
    <div class="modal-title"><svg class="ico ico-warn" viewBox="0 0 24 24"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg><span>確認執行設定</span></div>
    <div class="modal-info" id="confirmInfo"></div>
    <div class="modal-warn" id="confirmWarn" style="display:none;"></div>
    <div class="actions" style="justify-content:flex-end;margin-top:16px;">
      <button type="button" id="cancelRunBtn">取消，回去檢查</button>
      <button type="button" class="primary" id="confirmRunBtn"><svg class="ico" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"/></svg><span>確認開始執行</span></button>
    </div>
  </div>
</div>

<script>
let curDir = "";
let parentDir = "";
let selectedVideo = "";
let curEntries = [];
const checkedVideos = new Set();
const ICONS = {
  star: '<svg class="ico" style="width:13px;height:13px;stroke:#f5b041;" viewBox="0 0 24 24"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>',
  folder: '<svg class="ico" style="stroke:#f5b041;" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>',
  video: '<svg class="ico" style="stroke:#7fb0ff;" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><polygon points="10 9 15 12 10 15 10 9"/></svg>',
  list: '<svg class="ico" viewBox="0 0 24 24"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>',
  check: '<svg class="ico ico-ok" style="width:13px;height:13px;" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"/></svg>',
  pause: '<svg class="ico ico-warn" style="width:13px;height:13px;" viewBox="0 0 24 24"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>',
  err: '<svg class="ico ico-err" style="width:13px;height:13px;" viewBox="0 0 24 24"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
  plus: '<svg class="ico" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
};

function updateBatchBar() {
  const n = checkedVideos.size;
  document.getElementById("selCountText").textContent = `已勾選 ${n} 部`;
  const btn = document.getElementById("queueSelectedBtn");
  btn.disabled = (n === 0);
  btn.innerHTML = `${ICONS.plus}<span>加入已選（${n}）</span>`;
}

async function loadMeta() {
  const res = await fetch("/api/meta");
  const data = await res.json();
  document.getElementById("modelBadge").textContent = `OCR: ${data.ocr_model} ｜ 翻譯: ${data.translate_model}`;
  const rootsEl = document.getElementById("roots");
  rootsEl.innerHTML = "";
  data.roots.forEach((r, idx) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = r.label;
    b.onclick = () => browse(r.path);
    rootsEl.appendChild(b);
  });
  renderFavs();
  const lastDir = localStorage.getItem("sub_last_dir");
  if (lastDir) {
    browse(lastDir).catch(() => { if (data.roots.length) browse(data.roots[0].path); });
  } else if (data.roots.length) {
    browse(data.roots[0].path);
  }
}

function getFavs() {
  try { return JSON.parse(localStorage.getItem("sub_fav_dirs") || "[]"); }
  catch { return []; }
}

function saveFavs(list) {
  localStorage.setItem("sub_fav_dirs", JSON.stringify(list));
  renderFavs();
}

function renderFavs() {
  const bar = document.getElementById("favBar");
  const favs = getFavs();
  bar.innerHTML = "";
  if (!favs.length) return;
  const label = document.createElement("span");
  label.style.cssText = "font-size:12px;color:var(--muted);";
  label.textContent = "常用：";
  bar.appendChild(label);
  favs.forEach(fp => {
    const chip = document.createElement("span");
    chip.className = "fav-chip";
    const name = fp.split("/").filter(Boolean).pop() || fp;
    const t = document.createElement("span");
    t.innerHTML = ICONS.star + "<span>" + name + "</span>";
    t.title = fp;
    t.onclick = () => browse(fp);
    const x = document.createElement("span");
    x.className = "fav-x";
    x.textContent = "×";
    x.title = "移除常用";
    x.onclick = (ev) => {
      ev.stopPropagation();
      saveFavs(getFavs().filter(item => item !== fp));
    };
    chip.appendChild(t);
    chip.appendChild(x);
    bar.appendChild(chip);
  });
}

document.getElementById("pinBtn").onclick = () => {
  if (!curDir) return;
  const favs = getFavs();
  if (!favs.includes(curDir)) {
    favs.push(curDir);
    saveFavs(favs);
  }
};

async function browse(path) {
  const res = await fetch("/api/browse?path=" + encodeURIComponent(path));
  const data = await res.json();
  if (data.error) { alert(data.error); return; }
  curDir = data.path;
  localStorage.setItem("sub_last_dir", curDir);
  parentDir = data.parent || "";
  document.getElementById("curPath").textContent = curDir;
  document.getElementById("upBtn").disabled = !parentDir;
  const list = document.getElementById("fileList");
  list.innerHTML = "";
  curEntries = data.entries || [];
  curEntries.forEach(e => {
    const row = document.createElement("div");
    row.className = "row" + (e.path === selectedVideo ? " selected" : "");
    if (!e.is_dir) {
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.className = "file-chk";
      chk.checked = checkedVideos.has(e.path);
      chk.onclick = (ev) => {
        ev.stopPropagation();
        if (chk.checked) checkedVideos.add(e.path);
        else checkedVideos.delete(e.path);
        updateBatchBar();
      };
      row.appendChild(chk);
    }
    const name = document.createElement("span");
    name.className = "name";
    const icoSpan = document.createElement("span");
    icoSpan.style.cssText = "display:inline-flex;align-items:center;";
    icoSpan.innerHTML = e.is_dir ? ICONS.folder : ICONS.video;
    const textSpan = document.createElement("span");
    textSpan.style.cssText = "overflow:hidden;text-overflow:ellipsis;white-space:nowrap;";
    textSpan.textContent = e.name;
    name.appendChild(icoSpan);
    name.appendChild(textSpan);
    row.appendChild(name);
    if (!e.is_dir && e.has_srt) {
      const tag = document.createElement("span");
      tag.className = "tag-ok";
      tag.textContent = "已有字幕";
      row.appendChild(tag);
      const edLink = document.createElement("a");
      edLink.href = "/editor?video=" + encodeURIComponent(e.path);
      edLink.textContent = "編輯";
      edLink.style.cssText = "font-size:11px;padding:2px 7px;border:1px solid #36527f;border-radius:6px;color:#8bb8ff;text-decoration:none;margin-left:4px;flex-shrink:0;";
      edLink.onclick = (ev) => { ev.stopPropagation(); };
      row.appendChild(edLink);
    } else if (!e.is_dir && e.no_sub) {
      const nsTag = document.createElement("span");
      nsTag.className = "tag-nosub";
      nsTag.textContent = "無字幕";
      nsTag.title = "點擊移除「無字幕」標記";
      nsTag.onclick = async (ev) => {
        ev.stopPropagation();
        await fetch("/api/no-sub/toggle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: e.path, no_sub: false }),
        });
        browse(curDir);
      };
      row.appendChild(nsTag);
    } else if (!e.is_dir) {
      const nsBtn = document.createElement("button");
      nsBtn.type = "button";
      nsBtn.className = "btn-nosub";
      nsBtn.textContent = "標無字幕";
      nsBtn.title = "標記為無字幕，全選排隊時自動略過";
      nsBtn.onclick = async (ev) => {
        ev.stopPropagation();
        await fetch("/api/no-sub/toggle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: e.path, no_sub: true }),
        });
        checkedVideos.delete(e.path);
        browse(curDir);
      };
      row.appendChild(nsBtn);
    }
    row.onclick = () => {
      if (e.is_dir) {
        browse(e.path);
      } else {
        selectedVideo = e.path;
        document.getElementById("selectedVideo").value = e.path;
        document.querySelectorAll(".row").forEach(el => el.classList.remove("selected"));
        row.classList.add("selected");
      }
    };
    list.appendChild(row);
  });
  updateBatchBar();
  if (data.entries.length === 0) {
    list.innerHTML = '<div style="padding:14px;color:var(--muted);font-size:13px;">這個資料夾沒有子目錄或影片檔案。</div>';
  }
}

document.getElementById("upBtn").onclick = () => { if (parentDir) browse(parentDir); };

let pendingPayload = null;

document.getElementById("startBtn").onclick = () => {
  if (!selectedVideo) { alert("請先從左側點選一部影片！"); return; }
  const stepEl = document.getElementById("startStep");
  const stepVal = Number(stepEl.value);
  const stepLabel = stepEl.options[stepEl.selectedIndex].text;
  const bilingual = document.getElementById("bilingual").checked;
  const clean = document.getElementById("clean").checked;
  const resetCache = document.getElementById("resetCache").checked;

  pendingPayload = {
    video: selectedVideo,
    start_step: stepVal,
    bilingual,
    clean,
    reset_cache: resetCache,
    ocr_api_key: document.getElementById("ocrKey").value.trim(),
    sub_api_key: document.getElementById("subKey").value.trim(),
  };

  const fname = selectedVideo.split("/").pop();
  document.getElementById("confirmInfo").innerHTML =
    `<b>影片：</b>${fname}<br>` +
    `<b>執行步驟：</b><span style="color:#7cb2ff;font-weight:700;">${stepLabel}</span><br>` +
    `<b>雙語字幕：</b>${bilingual ? "是（.ja-zh.srt）" : "否（.zh-TW.srt）"}<br>` +
    `<b>自動清暫存：</b>${clean ? "是" : "否"}<br>` +
    `<b>強制重跑清快取：</b>${resetCache ? "是" : "否"}<br>` +
    `<b>預估耗時：</b>${stepVal === 4 ? "約 1 秒" : stepVal === 3 ? "約 1～2 分鐘" : "約 10～14 分鐘（依片長與 20 RPM 節流）"}`;

  const warn = document.getElementById("confirmWarn");
  if (stepVal <= 2 && resetCache) {
    warn.style.display = "block";
    warn.textContent = "注意：這會清除舊的 OCR 與翻譯快取，並從頭重新呼叫 OCR API（耗時較長）！";
  } else if (stepVal === 1) {
    warn.style.display = "block";
    warn.textContent = "提醒：目前選的是「完整執行（1→4）」。如果你只是想重翻，請先按取消並改選第 3 步！";
  } else if (stepVal === 3 && resetCache) {
    warn.style.display = "block";
    warn.textContent = "提醒：只會清除翻譯快取，會保留原本辛苦跑好的 OCR 結果。";
  } else {
    warn.style.display = "none";
  }
  document.getElementById("confirmModal").style.display = "flex";
};

document.getElementById("cancelRunBtn").onclick = () => {
  pendingPayload = null;
  document.getElementById("confirmModal").style.display = "none";
};

document.getElementById("confirmRunBtn").onclick = async () => {
  const payload = pendingPayload;
  pendingPayload = null;
  document.getElementById("confirmModal").style.display = "none";
  if (!payload) return;
  const res = await fetch("/api/start", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) alert(data.error || "啟動失敗");
  pollStatus();
};

document.getElementById("stopBtn").onclick = async () => {
  await fetch("/api/stop", { method: "POST" });
  pollStatus();
};
document.getElementById("resumeBtn").onclick = async () => {
  await fetch("/api/resume", { method: "POST" });
  pollStatus();
};

async function pollStatus() {
  const res = await fetch("/api/status");
  const s = await res.json();
  const statusMap = { idle: "待機中", running: "執行中...", done: "完成", paused: "已暫停", waiting: "等待額度重置", error: "發生錯誤" };
  document.getElementById("statusText").textContent = `狀態：${statusMap[s.status] || s.status}` + (s.video ? `（${s.video.split("/").pop()}）` : "");
  function fmtDur(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    const m = Math.floor(sec / 60), r = sec % 60;
    return m > 0 ? `${m}m ${r}s` : `${r}s`;
  }
  const pr = s.progress || { pct: 0, phase: "待機中", eta_sec: null };
  document.getElementById("progBar").style.width = `${pr.pct}%`;
  document.getElementById("phaseText").textContent = `${pr.phase}（${pr.pct}%）`;
  let timeStr = s.elapsed_sec ? `耗時 ${fmtDur(s.elapsed_sec)}` : "";
  if (s.running && pr.eta_sec !== null) {
    timeStr += ` ｜ 預計剩餘 ~${fmtDur(pr.eta_sec)}`;
  }
  document.getElementById("elapsedText").textContent = timeStr;
  document.getElementById("startBtn").disabled = s.running;
  document.getElementById("stopBtn").style.display = (s.running || s.status === "waiting") ? "inline-flex" : "none";
  document.getElementById("resumeBtn").style.display = (s.status === "waiting") ? "inline-flex" : "none";
  const dl = document.getElementById("downloadBtn");
  const edBtn = document.getElementById("editSubBtn");
  if (s.output_srt && !s.running) {
    dl.href = "/api/download?path=" + encodeURIComponent(s.output_srt);
    dl.style.display = "inline-block";
    if (s.video && edBtn) {
      edBtn.href = "/editor?video=" + encodeURIComponent(s.video);
      edBtn.style.display = "inline-block";
    }
  } else {
    dl.style.display = "none";
    if (edBtn) edBtn.style.display = "none";
  }
  const box = document.getElementById("logBox");
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
  box.textContent = s.logs.length ? s.logs.join("\n") : "尚未開始任務。";
  if (atBottom) box.scrollTop = box.scrollHeight;

  const qBox = document.getElementById("queueBox");
  const qList = s.queue || [];
  if (qList.length > 0) {
    qBox.style.display = "block";
    qBox.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;"><b style="display:inline-flex;align-items:center;gap:6px;">${ICONS.list}<span>待處理佇列（${qList.length} 部）</span></b><button type="button" onclick="clearQueue()" style="padding:2px 8px;font-size:11px;">清空佇列</button></div>` +
      qList.map(q => `<div style="display:flex;justify-content:space-between;align-items:center;padding:3px 0;border-top:1px solid #1d2130;"><span>${q.idx + 1}. ${q.name}（第 ${q.start_step}→4 步）</span><span style="cursor:pointer;color:#ff99a8;padding:0 6px;" onclick="removeQueue(${q.idx})">×</span></div>`).join("");
  } else {
    qBox.style.display = "none";
  }
}

async function loadCfg() {
  const res = await fetch("/api/config");
  const c = await res.json();
  document.getElementById("cfgOcrUrl").value = c.ocr_base_url || "";
  document.getElementById("cfgOcrModel").value = c.ocr_model || "";
  document.getElementById("cfgOcrEnv").value = c.ocr_api_key_env || "OCR_API_KEY";
  document.getElementById("cfgTrUrl").value = c.base_url || "";
  document.getElementById("cfgTrModel").value = c.translate_model || "";
  document.getElementById("cfgTrEnv").value = c.api_key_env || "SUB_API_KEY";
  document.getElementById("cfgInterval").value = String(c.min_request_interval_sec ?? 3.1);
  document.getElementById("cfgQuotaHours").value = String(c.quota_wait_hours ?? 24);
  document.getElementById("cfgAutoWait").checked = c.auto_wait_quota_reset !== false;
  document.getElementById("cfgKeepTags").checked = !!c.keep_speaker_tags;
  document.getElementById("cfgPolish").checked = !!c.polish;
  document.getElementById("cfgTgNotify").checked = c.telegram_enabled !== false;
  document.getElementById("ocrKeyStatus").textContent = c.has_ocr_key ? "（已保存）" : "（未設定）";
  document.getElementById("subKeyStatus").textContent = c.has_sub_key ? "（已保存）" : "（未設定）";
  const om = document.getElementById("ocrMetaText");
  if (om) { om.style.color = "#7e889b"; om.textContent = `目前：${c.ocr_model || "-"} · ${c.ocr_base_url || "-"}`; }
  const tm = document.getElementById("trMetaText");
  if (tm) { tm.style.color = "#7e889b"; tm.textContent = `目前：${c.translate_model || "-"} · ${c.base_url || "-"}`; }
}

document.getElementById("presetAgnes").onclick = () => {
  document.getElementById("cfgOcrUrl").value = "https://api.example.com/v1";
  document.getElementById("cfgOcrModel").value = "your-vision-model";
  document.getElementById("cfgOcrEnv").value = "OCR_API_KEY";
  document.getElementById("cfgTrUrl").value = "https://api.example.com/v1";
  document.getElementById("cfgTrModel").value = "your-vision-model";
  document.getElementById("cfgTrEnv").value = "OCR_API_KEY";
  document.getElementById("cfgInterval").value = "3.1";
  document.getElementById("cfgSaveMsg").textContent = "已填入預設，請按「儲存設定」生效";
};

document.getElementById("saveCfgBtn").onclick = async () => {
  const payload = {
    ocr_base_url: document.getElementById("cfgOcrUrl").value.trim(),
    ocr_model: document.getElementById("cfgOcrModel").value.trim(),
    ocr_api_key_env: document.getElementById("cfgOcrEnv").value.trim(),
    base_url: document.getElementById("cfgTrUrl").value.trim(),
    translate_model: document.getElementById("cfgTrModel").value.trim(),
    api_key_env: document.getElementById("cfgTrEnv").value.trim(),
    min_request_interval_sec: Number(document.getElementById("cfgInterval").value),
    quota_wait_hours: Number(document.getElementById("cfgQuotaHours").value),
    auto_wait_quota_reset: document.getElementById("cfgAutoWait").checked,
    keep_speaker_tags: document.getElementById("cfgKeepTags").checked,
    polish: document.getElementById("cfgPolish").checked,
    telegram_enabled: document.getElementById("cfgTgNotify").checked,
    ocr_api_key: document.getElementById("ocrKey").value.trim(),
    sub_api_key: document.getElementById("subKey").value.trim(),
  };
  const res = await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (res.ok) {
    document.getElementById("cfgSaveMsg").textContent = "已儲存！下次執行立即生效";
    document.getElementById("ocrKey").value = "";
    document.getElementById("subKey").value = "";
    loadCfg();
    document.getElementById("modelBadge").textContent = `OCR: ${data.ocr_model} ｜ 翻譯: ${data.translate_model}`;
  } else {
    document.getElementById("cfgSaveMsg").textContent = "儲存失敗：" + (data.error || "");
  }
};

async function removeQueue(idx) {
  await fetch("/api/queue/remove", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ idx }) });
  pollStatus();
}
async function clearQueue() {
  await fetch("/api/queue/clear", { method: "POST" });
  pollStatus();
}
document.getElementById("enqueueBtn").onclick = async () => {
  if (!selectedVideo) { alert("請先從左側點選一部影片！"); return; }
  const payload = {
    video: selectedVideo,
    start_step: Number(document.getElementById("startStep").value),
    bilingual: document.getElementById("bilingual").checked,
    clean: document.getElementById("clean").checked,
    reset_cache: document.getElementById("resetCache").checked,
    ocr_api_key: document.getElementById("ocrKey").value.trim(),
    sub_api_key: document.getElementById("subKey").value.trim(),
  };
  const res = await fetch("/api/queue/add", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  const data = await res.json();
  if (!res.ok) alert(data.error || "加入失敗");
  else document.getElementById("cfgSaveMsg").textContent = data.msg || "已加入佇列";
  pollStatus();
};
document.getElementById("selTodoBtn").onclick = () => {
  curEntries.filter(e => !e.is_dir && !e.has_srt && !e.no_sub).forEach(e => checkedVideos.add(e.path));
  document.querySelectorAll("#fileList .row").forEach((row, idx) => {
    const chk = row.querySelector(".file-chk");
    const entry = curEntries[idx];
    if (chk && entry) chk.checked = checkedVideos.has(entry.path);
  });
  updateBatchBar();
};
document.getElementById("selAllBtn").onclick = () => {
  curEntries.filter(e => !e.is_dir).forEach(e => checkedVideos.add(e.path));
  document.querySelectorAll("#fileList .file-chk").forEach(chk => { chk.checked = true; });
  updateBatchBar();
};
document.getElementById("selClearBtn").onclick = () => {
  checkedVideos.clear();
  document.querySelectorAll("#fileList .file-chk").forEach(chk => { chk.checked = false; });
  updateBatchBar();
};
document.getElementById("queueSelectedBtn").onclick = async () => {
  const list = Array.from(checkedVideos);
  if (!list.length) return;
  const stepVal = Number(document.getElementById("startStep").value);
  const bilingual = document.getElementById("bilingual").checked;
  const clean = document.getElementById("clean").checked;
  const resetCache = document.getElementById("resetCache").checked;
  const ok_k = document.getElementById("ocrKey").value.trim();
  const sk_k = document.getElementById("subKey").value.trim();
  const noSubMap = new Set(curEntries.filter(e => e.no_sub).map(e => e.path));
  let added = 0;
  let skippedNs = 0;
  for (const vp of list) {
    if (noSubMap.has(vp)) { skippedNs++; continue; }
    const r = await fetch("/api/queue/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ video: vp, start_step: stepVal, bilingual, clean, reset_cache: resetCache, ocr_api_key: ok_k, sub_api_key: sk_k }),
    });
    if (r.ok) added++;
  }
  checkedVideos.clear();
  document.querySelectorAll("#fileList .file-chk").forEach(chk => { chk.checked = false; });
  updateBatchBar();
  document.getElementById("cfgSaveMsg").textContent = `已加入 ${added} 部` + (skippedNs ? `（自動略過 ${skippedNs} 部無字幕）` : "");
  pollStatus();
};
document.getElementById("queueFolderBtn").onclick = async () => {
  if (!curDir) return;
  const resB = await fetch("/api/browse?path=" + encodeURIComponent(curDir));
  const dataB = await resB.json();
  const todo = (dataB.entries || []).filter(e => !e.is_dir && !e.has_srt && !e.no_sub);
  if (!todo.length) { alert("這個資料夾沒有待翻譯（未有字幕）的影片！"); return; }
  if (!confirm(`確定要將這個資料夾內尚未翻譯的 ${todo.length} 部影片全部加入佇列嗎？`)) return;
  const stepVal = Number(document.getElementById("startStep").value);
  const bilingual = document.getElementById("bilingual").checked;
  const clean = document.getElementById("clean").checked;
  const ok_k = document.getElementById("ocrKey").value.trim();
  const sk_k = document.getElementById("subKey").value.trim();
  for (const e of todo) {
    await fetch("/api/queue/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ video: e.path, start_step: stepVal, bilingual, clean, reset_cache: false, ocr_api_key: ok_k, sub_api_key: sk_k }),
    });
  }
  pollStatus();
};

document.getElementById("testTgBtn").onclick = async () => {
  const msg = document.getElementById("cfgSaveMsg");
  msg.textContent = "發送測試通知中...";
  const res = await fetch("/api/test-telegram", { method: "POST" });
  const data = await res.json();
  msg.textContent = res.ok ? "測試通知已發送，請檢查 Telegram。" : "發送失敗：" + (data.error || "");
};

async function loadProfiles() {
  const res = await fetch("/api/profiles");
  const data = await res.json();
  const list = data.profiles || [];
  const fill = (id) => {
    const sel = document.getElementById(id);
    const prev = sel.value;
    sel.innerHTML = "";
    if (!list.length) {
      const o = document.createElement("option");
      o.value = "";
      o.textContent = "（尚無設定檔）";
      sel.appendChild(o);
      return;
    }
    list.forEach(p => {
      const o = document.createElement("option");
      o.value = p.name;
      o.textContent = `${p.name}（${p.model}）`;
      o.title = `${p.base_url} | ${p.has_key ? "Key: " + p.key_hint : "無 Key"}`;
      sel.appendChild(o);
    });
    if (prev && list.some(p => p.name === prev)) sel.value = prev;
  };
  fill("profOcrSel");
  fill("profTrSel");
}

async function applyProfile(role, name) {
  const msg = document.getElementById("cfgSaveMsg");
  if (!name) return;
  const res = await fetch("/api/profiles/apply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ role, name }),
  });
  const data = await res.json();
  if (res.ok) {
    await loadCfg();
    document.getElementById("modelBadge").textContent = `OCR: ${data.ocr_model} ｜ 翻譯: ${data.translate_model}`;
    msg.textContent = `已將「${name}」套用至 ${role === "ocr" ? "OCR" : "翻譯"}`;
  } else {
    msg.textContent = "套用失敗：" + (data.error || "");
  }
}

async function saveCurrentProfile(role) {
  const msg = document.getElementById("cfgSaveMsg");
  const name = document.getElementById("profNameInput").value.trim();
  if (!name) { alert("請先輸入設定檔名稱！"); return; }
  const payload = role === "ocr"
    ? {
        name,
        base_url: document.getElementById("cfgOcrUrl").value.trim(),
        model: document.getElementById("cfgOcrModel").value.trim(),
        api_key: document.getElementById("ocrKey").value.trim(),
        from_env: "OCR_API_KEY",
      }
    : {
        name,
        base_url: document.getElementById("cfgTrUrl").value.trim(),
        model: document.getElementById("cfgTrModel").value.trim(),
        api_key: document.getElementById("subKey").value.trim(),
        from_env: "SUB_API_KEY",
      };
  const res = await fetch("/api/profiles/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (res.ok) {
    document.getElementById("profNameInput").value = "";
    await loadProfiles();
    msg.textContent = `已儲存設定檔「${name}」`;
  } else {
    msg.textContent = "儲存失敗：" + (data.error || "");
  }
}

document.getElementById("profApplyOcrBtn").onclick = () => applyProfile("ocr", document.getElementById("profOcrSel").value);
document.getElementById("profApplyTrBtn").onclick = () => applyProfile("translate", document.getElementById("profTrSel").value);
document.getElementById("profSaveOcrBtn").onclick = () => saveCurrentProfile("ocr");
document.getElementById("profSaveTrBtn").onclick = () => saveCurrentProfile("translate");
document.getElementById("profDelBtn").onclick = async () => {
  const name = document.getElementById("profTrSel").value;
  if (!name) return;
  if (!confirm(`確定要刪除設定檔「${name}」嗎？`)) return;
  const res = await fetch("/api/profiles/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  if (res.ok) {
    await loadProfiles();
    document.getElementById("cfgSaveMsg").textContent = `已刪除「${name}」`;
  }
};

async function fetchModelsFor(role) {
  const isOcr = role === "ocr";
  const urlEl = document.getElementById(isOcr ? "cfgOcrUrl" : "cfgTrUrl");
  const modelEl = document.getElementById(isOcr ? "cfgOcrModel" : "cfgTrModel");
  const selEl = document.getElementById(isOcr ? "cfgOcrModelSel" : "cfgTrModelSel");
  const keyEl = document.getElementById(isOcr ? "ocrKey" : "subKey");
  const btn = document.getElementById(isOcr ? "fetchOcrModelsBtn" : "fetchTrModelsBtn");
  const msg = document.getElementById("cfgSaveMsg");
  const base_url = urlEl.value.trim();
  if (!base_url) { msg.textContent = "請先填入 Base URL"; return; }
  btn.disabled = true;
  btn.textContent = "拉取中...";
  try {
    const res = await fetch("/api/models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        base_url,
        api_key: keyEl.value.trim(),
        from_env: isOcr ? "OCR_API_KEY" : "SUB_API_KEY",
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      msg.textContent = "拉取失敗：" + (data.error || "");
      return;
    }
    const models = data.models || [];
    selEl.innerHTML = "";
    const ph = document.createElement("option");
    ph.value = "";
    ph.textContent = `— 請選擇模型（共 ${models.length} 個）—`;
    selEl.appendChild(ph);
    models.forEach(m => {
      const o = document.createElement("option");
      o.value = m;
      o.textContent = m;
      selEl.appendChild(o);
    });
    if (models.includes(modelEl.value.trim())) selEl.value = modelEl.value.trim();
    selEl.style.display = "block";
    msg.textContent = `已拉取 ${models.length} 個模型，請從下拉選單挑選`;
  } catch (e) {
    msg.textContent = "拉取失敗：" + e;
  } finally {
    btn.disabled = false;
    btn.textContent = "拉取清單";
  }
}

async function testApi(role) {
  const isOcr = role === "ocr";
  const btn = document.getElementById(isOcr ? "testOcrApiBtn" : "testTrApiBtn");
  const metaEl = document.getElementById(isOcr ? "ocrMetaText" : "trMetaText");
  btn.disabled = true;
  btn.textContent = "測試中";
  metaEl.style.color = "#7e889b";
  metaEl.textContent = "正在測試 API 連線...";
  try {
    const res = await fetch("/api/test-api", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role }),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      metaEl.style.color = "#2ecc71";
      metaEl.textContent = `可用（${data.latency_sec}s）· ${data.model}`;
    } else if (data.quota_limited) {
      metaEl.style.color = "#f5b041";
      metaEl.textContent = `限流/額度（${data.status || 429}）：${data.error}`;
    } else {
      metaEl.style.color = "#ff6b81";
      metaEl.textContent = `失敗（${data.status || "ERR"}）：${data.error}`;
    }
  } catch (e) {
    metaEl.style.color = "#ff6b81";
    metaEl.textContent = "測試失敗：" + e;
  } finally {
    btn.disabled = false;
    btn.textContent = "測試";
  }
}

document.getElementById("testOcrApiBtn").onclick = () => testApi("ocr");
document.getElementById("testTrApiBtn").onclick = () => testApi("translate");
document.getElementById("fetchOcrModelsBtn").onclick = () => fetchModelsFor("ocr");
document.getElementById("fetchTrModelsBtn").onclick = () => fetchModelsFor("translate");
document.getElementById("cfgOcrModelSel").onchange = (ev) => {
  if (ev.target.value) document.getElementById("cfgOcrModel").value = ev.target.value;
};
document.getElementById("cfgTrModelSel").onchange = (ev) => {
  if (ev.target.value) document.getElementById("cfgTrModel").value = ev.target.value;
};

loadMeta();
loadCfg();
loadProfiles();
pollStatus();
setInterval(pollStatus, 2000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return  # 安靜模式，避免洗版 docker logs

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/editor":
            body = EDITOR_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/video":
            raw = qs.get("path", [""])[0]
            p = Path(raw)
            if not p.exists() or not p.is_file() or p.suffix.lower() not in VIDEO_EXTS or not is_under_allowed_roots(p):
                self._send_json({"error": "找不到影片檔案"}, 404)
                return
            file_size = p.stat().st_size
            ctype = mimetypes.guess_type(str(p))[0] or "video/mp4"
            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes="):
                rng = range_hdr[6:].split(",")[0].strip()
                s_str, _, e_str = rng.partition("-")
                start = int(s_str) if s_str else 0
                end = int(e_str) if e_str else file_size - 1
                start = max(0, min(start, file_size - 1))
                end = max(start, min(end, file_size - 1))
                length = end - start + 1
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with open(p, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(65536, rem))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
                        rem -= len(chunk)
            else:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(file_size))
                self.end_headers()
                with open(p, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
            return

        if parsed.path == "/api/subtitles":
            raw = qs.get("video", [""])[0]
            vp = Path(raw)
            if not vp.exists() or not is_under_allowed_roots(vp):
                self._send_json({"ok": False, "error": "找不到影片檔案"}, 404)
                return
            sub_p = _find_sub_for_video(vp)
            if not sub_p:
                self._send_json({"ok": False, "error": "此影片尚未產生字幕檔（.ass / .srt）"}, 404)
                return
            jp_refs = _load_jp_refs(vp)
            events = _parse_sub_events(sub_p, jp_refs)
            self._send_json({"ok": True, "video": str(vp), "sub_path": str(sub_p), "format": sub_p.suffix.lstrip("."), "events": events})
            return

        if parsed.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/config":
            cfg = load_config(CONFIG_PATH)
            api = cfg.get("api", {})
            tr = cfg.get("translate", {})
            self._send_json(
                {
                    "ocr_base_url": api.get("ocr_base_url", api.get("base_url", "")),
                    "ocr_model": api.get("ocr_model", ""),
                    "ocr_api_key_env": api.get("ocr_api_key_env", api.get("api_key_env", "OCR_API_KEY")),
                    "base_url": api.get("base_url", ""),
                    "translate_model": api.get("translate_model", ""),
                    "api_key_env": api.get("api_key_env", "SUB_API_KEY"),
                    "min_request_interval_sec": api.get("min_request_interval_sec", 0.0),
                    "auto_wait_quota_reset": bool(api.get("auto_wait_quota_reset", True)),
                    "quota_wait_hours": float(api.get("quota_wait_hours", 24)),
                    "keep_speaker_tags": bool(tr.get("keep_speaker_tags", False)),
                    "polish": bool(tr.get("polish", True)),
                    "telegram_enabled": bool(cfg.get("notify", {}).get("telegram_enabled", True)),
                    "has_ocr_key": bool(get_effective_key("OCR_API_KEY")),
                    "has_sub_key": bool(get_effective_key("SUB_API_KEY")),
                }
            )
            return

        if parsed.path == "/api/profiles":
            self._send_json({"profiles": public_profiles()})
            return

        if parsed.path == "/api/meta":
            cfg = load_config(CONFIG_PATH)
            self._send_json(
                {
                    "roots": get_browse_roots(),
                    "ocr_model": cfg["api"].get("ocr_model", ""),
                    "translate_model": cfg["api"].get("translate_model", ""),
                }
            )
            return

        if parsed.path == "/api/browse":
            raw = qs.get("path", [""])[0]
            if not raw:
                roots = get_browse_roots()
                if not roots:
                    self._send_json({"error": "找不到可用的媒體目錄"}, 404)
                    return
                target = Path(roots[0]["path"])
            else:
                target = Path(raw)
            if not target.exists() or not target.is_dir() or not is_under_allowed_roots(target):
                self._send_json({"error": "無權限或找不到目錄"}, 403)
                return

            entries: list[dict[str, Any]] = []
            no_sub_set = load_no_sub_set(load_config(CONFIG_PATH))
            try:
                for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    if p.name.startswith("."):
                        continue
                    if p.is_dir():
                        entries.append({"name": p.name, "path": str(p), "is_dir": True})
                    elif p.suffix.lower() in VIDEO_EXTS:
                        has_srt = any(p.with_suffix(sx).exists() for sx in (".zh-TW.ass", ".ja-zh.ass", ".zh-TW.srt", ".ja-zh.srt"))
                        entries.append(
                            {"name": p.name, "path": str(p), "is_dir": False, "has_srt": has_srt, "no_sub": str(p) in no_sub_set}
                        )
            except PermissionError:
                self._send_json({"error": "沒有讀取權限"}, 403)
                return

            parent_str = ""
            if is_under_allowed_roots(target.parent) and target.parent != target:
                parent_str = str(target.parent)
            self._send_json({"path": str(target), "parent": parent_str, "entries": entries})
            return

        if parsed.path == "/api/status":
            self._send_json(JOB.snapshot())
            return

        if parsed.path == "/api/download":
            raw = qs.get("path", [""])[0]
            p = Path(raw)
            if not p.exists() or not p.is_file() or p.suffix.lower() not in (".srt", ".ass") or not is_under_allowed_roots(p):
                self._send_json({"error": "找不到字幕檔"}, 404)
                return
            data = p.read_bytes()
            ctype = mimetypes.guess_type(str(p))[0] or "text/plain"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename*=UTF-8\'\'{urllib.parse.quote(p.name)}')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/config":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                updates = json.loads(raw.decode("utf-8"))
                cfg = save_config_updates(updates)
                if updates.get("ocr_api_key") or updates.get("sub_api_key"):
                    save_api_keys({
                        "OCR_API_KEY": updates.get("ocr_api_key", ""),
                        "SUB_API_KEY": updates.get("sub_api_key", ""),
                    })
                api = cfg.get("api", {})
                self._send_json(
                    {
                        "ok": True,
                        "ocr_model": api.get("ocr_model", ""),
                        "translate_model": api.get("translate_model", ""),
                    }
                )
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/subtitles/save":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                sub_p = Path(str(body.get("sub_path", "")).strip())
                events = body.get("events", [])
                if not sub_p or sub_p.suffix.lower() not in (".ass", ".srt") or not is_under_allowed_roots(sub_p):
                    self._send_json({"ok": False, "error": "無效的字幕檔路徑"}, 400)
                    return
                if sub_p.exists():
                    bak_p = sub_p.with_name(sub_p.name + ".bak")
                    try:
                        shutil.copy2(sub_p, bak_p)
                    except OSError:
                        pass
                # 統一儲存為 .ass（確保 Top/Bottom 上下分層完整保留）
                target_p = sub_p if sub_p.suffix.lower() == ".ass" else sub_p.with_suffix(".ass")
                content = _build_ass_from_events(events)
                target_p.write_text(content, encoding="utf-8")
                cnt = sum(1 for e in events if str(e.get("text", "")).strip())
                self._send_json({"ok": True, "sub_path": str(target_p), "count": cnt})
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/test-api":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                role = str(json.loads(raw.decode("utf-8")).get("role", "translate")).strip().lower()
                cfg = load_config(CONFIG_PATH)
                api = cfg.get("api", {})
                if role == "ocr":
                    base_url = str(api.get("ocr_base_url", api.get("base_url", ""))).strip().rstrip("/")
                    model = str(api.get("ocr_model", "")).strip()
                    env_name = str(api.get("ocr_api_key_env", "OCR_API_KEY")).strip()
                else:
                    base_url = str(api.get("base_url", "")).strip().rstrip("/")
                    model = str(api.get("translate_model", "")).strip()
                    env_name = str(api.get("api_key_env", "SUB_API_KEY")).strip()
                api_key = get_effective_key(env_name)
                if not base_url or not model:
                    self._send_json({"ok": False, "error": "缺少 Base URL 或模型名稱"}, 400)
                    return
                if not api_key:
                    self._send_json({"ok": False, "status": 401, "error": f"尚未設定 {env_name}"}, 400)
                    return
                req_url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
                body_bytes = json.dumps({
                    "model": model,
                    "temperature": 0.0,
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode("utf-8")
                req = urllib.request.Request(
                    req_url,
                    data=body_bytes,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "sub-translator/1.0",
                    },
                )
                t0 = time.time()
                try:
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        _ = resp.read()
                    dt = round(time.time() - t0, 2)
                    self._send_json({"ok": True, "latency_sec": dt, "model": model})
                except urllib.error.HTTPError as he:
                    msg = he.read().decode("utf-8", errors="replace")[:160].replace("\n", " ")
                    self._send_json({
                        "ok": False,
                        "status": he.code,
                        "quota_limited": (he.code == 429),
                        "error": msg or f"HTTP {he.code}",
                    }, 200)
                except Exception as ex:
                    self._send_json({"ok": False, "status": "ERR", "error": str(ex)[:160]}, 200)
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/models":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                base_url = str(body.get("base_url", "")).strip().rstrip("/")
                api_key = str(body.get("api_key", "")).strip()
                from_env = str(body.get("from_env", "")).strip()
                if not base_url:
                    self._send_json({"ok": False, "error": "缺少 base_url"}, 400)
                    return
                if not api_key and from_env:
                    api_key = get_effective_key(from_env)
                if not api_key:
                    for prof in load_profiles().values():
                        if prof.get("base_url", "").rstrip("/") == base_url and prof.get("api_key"):
                            api_key = prof["api_key"]
                            break
                req_url = base_url if base_url.endswith("/models") else f"{base_url}/models"
                headers = {"User-Agent": "sub-translator/1.0"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                req = urllib.request.Request(req_url, headers=headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                items = payload.get("data", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
                models = sorted({
                    str(m.get("id", m)).strip()
                    for m in items
                    if (m.get("id") if isinstance(m, dict) else m)
                })
                self._send_json({"ok": True, "models": models})
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/profiles/save":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                name = str(body.get("name", "")).strip()
                base_url = str(body.get("base_url", "")).strip()
                model = str(body.get("model", "")).strip()
                api_key = str(body.get("api_key", "")).strip()
                from_env = str(body.get("from_env", "")).strip()
                if not name or not base_url or not model:
                    self._send_json({"ok": False, "error": "名稱、Base URL、模型皆為必填"}, 400)
                    return
                profs = load_profiles()
                if not api_key and from_env:
                    api_key = get_effective_key(from_env)
                if not api_key and name in profs:
                    api_key = profs[name].get("api_key", "")
                profs[name] = {"base_url": base_url, "model": model, "api_key": api_key}
                save_profiles(profs)
                self._send_json({"ok": True, "profiles": public_profiles()})
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/profiles/delete":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                name = str(json.loads(raw.decode("utf-8")).get("name", "")).strip()
                profs = load_profiles()
                if name in profs:
                    del profs[name]
                    save_profiles(profs)
                self._send_json({"ok": True, "profiles": public_profiles()})
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/profiles/apply":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                role = str(body.get("role", "")).strip().lower()
                name = str(body.get("name", "")).strip()
                profs = load_profiles()
                prof = profs.get(name)
                if not prof:
                    self._send_json({"ok": False, "error": "找不到指定設定檔"}, 404)
                    return
                if role == "ocr":
                    cfg = save_config_updates({
                        "ocr_base_url": prof["base_url"],
                        "ocr_model": prof["model"],
                        "ocr_api_key_env": "OCR_API_KEY",
                    })
                    if prof.get("api_key"):
                        save_api_keys({"OCR_API_KEY": prof["api_key"]})
                elif role == "translate":
                    cfg = save_config_updates({
                        "base_url": prof["base_url"],
                        "translate_model": prof["model"],
                        "api_key_env": "SUB_API_KEY",
                    })
                    if prof.get("api_key"):
                        save_api_keys({"SUB_API_KEY": prof["api_key"]})
                else:
                    self._send_json({"ok": False, "error": "無效的 role"}, 400)
                    return
                api = cfg.get("api", {})
                self._send_json({
                    "ok": True,
                    "ocr_model": api.get("ocr_model", ""),
                    "translate_model": api.get("translate_model", ""),
                })
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/start":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                params = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                self._send_json({"error": "無效的 JSON"}, 400)
                return
            ok, msg = start_translation_job(params)
            self._send_json({"ok": ok, "error": "" if ok else msg}, 200 if ok else 409)
            return

        if parsed.path == "/api/test-telegram":
            ok, info = send_telegram_message("📨 sub-translator 測試通知：Telegram Bot 連線正常！")
            self._send_json({"ok": ok, "error": "" if ok else info}, 200 if ok else 400)
            return

        if parsed.path == "/api/no-sub/toggle":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                vp = Path(str(body.get("path", "")).strip())
                if not vp.exists() or not is_under_allowed_roots(vp):
                    self._send_json({"ok": False, "error": "找不到影片檔案"}, 404)
                    return
                cfg = load_config(CONFIG_PATH)
                cur = load_no_sub_set(cfg)
                want = body.get("no_sub")
                if want is None:
                    new_state = str(vp) not in cur
                else:
                    new_state = bool(want)
                if new_state:
                    add_no_sub(vp, cfg)
                else:
                    remove_no_sub(vp, cfg)
                self._send_json({"ok": True, "no_sub": new_state})
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/queue/add":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                params = json.loads(raw.decode("utf-8"))
                ok, msg = enqueue_translation_job(params)
                self._send_json({"ok": ok, "msg": msg, "error": "" if ok else msg}, 200 if ok else 400)
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/queue/remove":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                idx = int(json.loads(raw.decode("utf-8")).get("idx", -1))
                with JOB.lock:
                    if 0 <= idx < len(JOB.queue):
                        JOB.queue.pop(idx)
                self._send_json({"ok": True})
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if parsed.path == "/api/queue/clear":
            with JOB.lock:
                JOB.queue.clear()
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/stop":
            stopped = False
            cancelled_wait = False
            with JOB.lock:
                if JOB.proc and JOB.running:
                    JOB.proc.terminate()
                    stopped = True
                elif JOB.status == "waiting":
                    JOB.wait_cancel.set()
                    cancelled_wait = True
            if stopped:
                JOB.append_log("已送出中止訊號...")
            elif cancelled_wait:
                JOB.append_log("已取消等待倒數...")
            self._send_json({"ok": True, "stopped": stopped or cancelled_wait})
            return

        if parsed.path == "/api/resume":
            resumed = False
            with JOB.lock:
                if JOB.status == "waiting":
                    JOB.wait_resume_now.set()
                    resumed = True
            self._send_json({"ok": True, "resumed": resumed})
            return

        self._send_json({"error": "Not found"}, 404)


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"sub_translator Web UI 已啟動：http://0.0.0.0:{PORT}")
    print(f"可瀏覽目錄：{get_browse_roots()}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
