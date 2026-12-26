from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import yaml
from openai import OpenAI


def load_config(config_path: str | Path) -> dict[str, Any]:
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def get_work_dir(video_path: str | Path, config: dict[str, Any]) -> Path:
    vp = Path(video_path).resolve()
    digest = hashlib.sha1(str(vp).encode("utf-8")).hexdigest()[:8]
    safe_stem = re.sub(r"[^\w\-.]+", "_", vp.stem).strip("_")[:40] or "video"
    base = Path(config.get("output", {}).get("work_dir", "./work"))
    work_dir = base / f"{safe_stem}_{digest}"
    work_dir.mkdir(parents=True, exist_ok=True)
    return work_dir


def make_openai_client(config: dict[str, Any], purpose: str = "default") -> OpenAI:
    api_cfg = config["api"]
    if purpose == "ocr" and api_cfg.get("ocr_base_url"):
        base_url = api_cfg["ocr_base_url"]
        env_name = api_cfg.get("ocr_api_key_env", api_cfg.get("api_key_env", "SUB_API_KEY"))
    else:
        base_url = api_cfg["base_url"]
        env_name = api_cfg.get("api_key_env", "SUB_API_KEY")

    api_key = os.environ.get(env_name, "").strip()
    if not api_key:
        raise RuntimeError(
            f"找不到環境變數 {env_name}，請先執行：export {env_name}=\"你的_API_KEY\""
        )
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "base_url": base_url,
        "timeout": api_cfg.get("timeout_sec", 120),
        "max_retries": api_cfg.get("max_retries", 3),
    }
    extra_headers = api_cfg.get("extra_headers") or {}
    if extra_headers and purpose != "ocr":
        kwargs["default_headers"] = extra_headers
    return OpenAI(**kwargs)


def extract_json_payload(text: str) -> Any:
    """從模型回覆中穩健解析 JSON（容許 ```json ... ``` 包裹、前後雜訊或尾端多餘文字）。"""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for target_ch in ("[", "{"):
        pos = cleaned.find(target_ch)
        while pos != -1:
            try:
                obj, _ = decoder.raw_decode(cleaned, pos)
                return obj
            except json.JSONDecodeError:
                pos = cleaned.find(target_ch, pos + 1)
    raise ValueError(f"無法從回覆解析 JSON：\n{text[:500]}")


def save_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def load_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def format_srt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    total_ms = int(round(seconds * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


class RateLimiter:
    """簡易請求節流器，確保不超過 API 免費版 RPM 限制（如 20 次/分鐘）。"""

    def __init__(self, min_interval_sec: float = 0.0) -> None:
        self.min_interval = max(0.0, float(min_interval_sec))
        self._last_ts = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        wait_s = self.min_interval - (now - self._last_ts)
        if wait_s > 0:
            time.sleep(wait_s)
        self._last_ts = time.monotonic()


def is_daily_quota_error(err: Exception | str) -> bool:
    s = str(err).lower()
    return (
        "used up today" in s
        or "1 request every 5 minutes" in s
        or "insufficient user quota" in s
        or "daily quota" in s
        or "free_plan_limit" in s
        or "week is used up" in s
        or "insufficient_quota" in s
        or "insufficient balance" in s
        or "quota exceeded" in s
        or "error code: 402" in s
        or "payment required" in s
    )

def _no_sub_path(config: dict[str, Any] | None = None) -> Path:
    base = Path(config.get("output", {}).get("work_dir", "./work")) if config else Path("./work")
    if not base.is_absolute():
        base = Path(__file__).resolve().parent / base
    return base / "no_sub.json"


def load_no_sub_set(config: dict[str, Any] | None = None) -> set[str]:
    p = _no_sub_path(config)
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data if x}
    except Exception:
        pass
    return set()


def save_no_sub_set(items: set[str], config: dict[str, Any] | None = None) -> None:
    p = _no_sub_path(config)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(sorted(items), ensure_ascii=False, indent=2), encoding="utf-8")


def add_no_sub(video_path: Path | str, config: dict[str, Any] | None = None) -> None:
    items = load_no_sub_set(config)
    key = str(video_path)
    if key not in items:
        items.add(key)
        save_no_sub_set(items, config)


def remove_no_sub(video_path: Path | str, config: dict[str, Any] | None = None) -> None:
    items = load_no_sub_set(config)
    key = str(video_path)
    if key in items:
        items.discard(key)
        save_no_sub_set(items, config)
