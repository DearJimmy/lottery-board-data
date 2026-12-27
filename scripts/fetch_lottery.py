#!/usr/bin/env python3
"""
fetch_lottery.py — 台灣彩券官方 API (TLCAPIWeB) 穩定抓取程式

特色：
- 串接三大主力端點：Lotto649Result（大樂透）、SuperLotto638Result（威力彩）、Daily539Result（今彩539）
  並同時相容抓取 3DResult（3星彩）、4DResult（4星彩）以維持既有五彩種看板完整。
- 跨月查詢防呆（當月查無資料時自動往回查上個月）。
- 指數退避重試（Exponential Backoff），防範 403 / 429 / 暫時性連線逾時。
- Atomic Guard（不覆寫原則）：抓取失敗時絕不覆寫既有有效號碼，僅標記
  meta.source_status = "stale_cache" 並記錄 meta.last_error。
- 原子寫入（同目錄 .tmp -> os.replace），並輸出 meta 區塊：
  schema_version, generated_at, source_status (ok/stale_cache/fallback),
  last_error, next_expected_update, local_synced_at。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
DEST_PATH = os.path.join(REPO_ROOT, "lottery.json")
RULES_PATH = os.path.join(REPO_ROOT, "rules.json")
STATUS_PATH = os.path.join(REPO_ROOT, "sync_status.json")

SCHEMA_VERSION = "1.1.0"
API_BASE = "https://api.taiwanlottery.com/TLCAPIWeB/Lottery/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.taiwanlottery.com/",
}

TZ_TW = timezone(timedelta(hours=8))

DEFAULT_GUARANTEE_FLOOR = {"power": 200_000_000, "lotto": 100_000_000}
DEFAULT_WARN_MIN = {"power": 50_000_000, "lotto": 30_000_000}


def load_rules() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "timezone_offset_hours": 8,
        "jackpot_warn_min": dict(DEFAULT_WARN_MIN),
        "jackpot_guarantee_floor": dict(DEFAULT_GUARANTEE_FLOOR),
    }
    if os.path.exists(RULES_PATH):
        try:
            with open(RULES_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                defaults.update(loaded)
        except Exception:
            pass
    return defaults


def atomic_write_json(path: str, data: dict[str, Any]) -> None:
    target_dir = os.path.dirname(os.path.abspath(path)) or BASE_DIR
    fd, tmp_path = tempfile.mkstemp(prefix=".lottery_", suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def load_existing(path: str = DEST_PATH) -> dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def has_valid_draws(data: dict[str, Any]) -> bool:
    draws = data.get("draws") if isinstance(data, dict) else None
    if not isinstance(draws, dict):
        return False
    for key in ("lotto", "power", "daily539"):
        rec = draws.get(key)
        if not isinstance(rec, dict):
            return False
        nums = rec.get("numbers")
        if not isinstance(nums, list) or not nums:
            return False
    return True


def month_candidates(now_dt: datetime) -> list[str]:
    cur = now_dt.strftime("%Y-%m")
    prev_dt = now_dt.replace(day=1) - timedelta(days=1)
    prev = prev_dt.strftime("%Y-%m")
    return [cur, prev]


def next_expected_update_iso(now_dt: datetime) -> str:
    """估算下一次開獎／例行更新時間（台北時間 22:05）。"""
    tw = now_dt.astimezone(TZ_TW)
    target = tw.replace(hour=22, minute=5, second=0, microsecond=0)
    if tw >= target:
        target = target + timedelta(days=1)
    # 週日（weekday==6）台彩休市，順延到週一 22:05
    if target.weekday() == 6:
        target = target + timedelta(days=1)
    return target.isoformat()


def fmt_date(iso_str: Any) -> str:
    return str(iso_str or "").replace("/", "-")[:10]


def fmt_ball(val: Any) -> str:
    s = str(val).strip()
    if s == "?":
        return "?"
    if s.isdigit():
        return f"{int(s):02d}"
    return s


def fmt_digit(val: Any) -> str:
    s = str(val).strip()
    if s == "?":
        return "?"
    if s.isdigit():
        return str(int(s))
    return s


def split_jackpot(amount: int) -> dict[str, str]:
    val = max(0, int(amount or 0))
    return {
        "billions": f"{val // 100_000_000:02d}"[-2:],
        "tail": f"{val % 100_000_000:08d}",
    }


def apply_guarantee_floor(rules: dict[str, Any], game_key: str, raw_amount: int) -> int:
    floor_map = rules.get("jackpot_guarantee_floor") or DEFAULT_GUARANTEE_FLOOR
    floor = max(0, int(floor_map.get(game_key, 0)))
    return max(max(0, int(raw_amount or 0)), floor)


def evaluate_jackpot(rules: dict[str, Any], game_key: str, amount: int) -> dict[str, Any]:
    val = max(0, int(amount or 0))
    warn_map = rules.get("jackpot_warn_min") or DEFAULT_WARN_MIN
    floor_map = rules.get("jackpot_guarantee_floor") or DEFAULT_GUARANTEE_FLOOR
    threshold = int(warn_map.get(game_key, 0))
    floor = max(0, int(floor_map.get(game_key, 0)))
    display_amount = apply_guarantee_floor(rules, game_key, val)
    floor_applied = floor > 0 and val < floor
    floor_note = (
        f"（前台已自動以保底 {floor:,} 元顯示，實際以台彩公告為準）" if floor_applied else ""
    )
    if val == 0:
        return {
            "status": "zero",
            "amount": 0,
            "display_amount": display_amount,
            "floor_amount": floor,
            "floor_applied": floor_applied,
            "message": f"官方當期頭獎金額為 0，可能剛派彩或尚未公布{floor_note}",
        }
    if val < threshold:
        return {
            "status": "low",
            "amount": val,
            "display_amount": display_amount,
            "floor_amount": floor,
            "floor_applied": floor_applied,
            "message": f"官方當期金額（{val:,} 元）低於警示門檻（{threshold:,} 元）{floor_note}",
        }
    return {
        "status": "ok",
        "amount": val,
        "display_amount": display_amount,
        "floor_amount": floor,
        "floor_applied": floor_applied,
        "message": f"官方當期金額（{val:,} 元）低於保底{floor_note}" if floor_applied else "",
    }


def fetch_json_with_backoff(
    session: requests.Session,
    url: str,
    max_retries: int = 4,
    base_delay: float = 2.0,
    timeout: int = 15,
) -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = session.get(url, headers=HEADERS, timeout=timeout)
            if resp.status_code in (403, 429, 500, 502, 503, 504):
                raise RuntimeError(f"HTTP {resp.status_code} for {url}")
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries - 1:
                sleep_sec = base_delay * (2 ** attempt)
                time.sleep(sleep_sec)
    raise RuntimeError(f"Failed after {max_retries} attempts: {last_exc}")


def fetch_latest_item(
    session: requests.Session,
    endpoint: str,
    list_key: str,
    now_dt: datetime,
) -> dict[str, Any]:
    last_err = ""
    for month_str in month_candidates(now_dt):
        url = (
            f"{API_BASE}{endpoint}"
            f"?period=&month={month_str}&endMonth={month_str}&pageNum=1&pageSize=1"
        )
        try:
            payload = fetch_json_with_backoff(session, url)
            arr = (payload.get("content") or {}).get(list_key) or []
            if arr:
                return arr[0]
        except Exception as exc:
            last_err = str(exc)
            raise RuntimeError(f"{endpoint} ({month_str}) 抓取失敗：{last_err}") from exc
    raise RuntimeError(f"No data returned for {endpoint} (months={month_candidates(now_dt)})")


def build_meta(
    source_status: str,
    now_dt: datetime,
    last_error: str = "",
) -> dict[str, Any]:
    now_iso = now_dt.astimezone(TZ_TW).isoformat()
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now_iso,
        "source_status": source_status,
        "last_error": last_error,
        "next_expected_update": next_expected_update_iso(now_dt),
        "local_synced_at": now_iso,
    }


def fetch_official_payload(now_dt: datetime | None = None) -> dict[str, Any]:
    rules = load_rules()
    tz = timezone(timedelta(hours=int(rules.get("timezone_offset_hours", 8))))
    now = (now_dt or datetime.now(tz)).astimezone(tz)

    with requests.Session() as session:
        # 三大主力端點（必要）
        lotto_raw = fetch_latest_item(session, "Lotto649Result", "lotto649Res", now)
        power_raw = fetch_latest_item(session, "SuperLotto638Result", "superLotto638Res", now)
        d539_raw = fetch_latest_item(session, "Daily539Result", "daily539Res", now)
        # 既有看板相容端點（3星彩、4星彩）
        star3_raw = fetch_latest_item(session, "3DResult", "lotto3DRes", now)
        star4_raw = fetch_latest_item(session, "4DResult", "lotto4DRes", now)

    p_nums_sort = [fmt_ball(n) for n in power_raw["drawNumberSize"][:6]]
    p_nums_draw = [
        fmt_ball(n)
        for n in (power_raw.get("drawNumberAppear") or power_raw["drawNumberSize"])[:6]
    ]
    l_nums_sort = [fmt_ball(n) for n in lotto_raw["drawNumberSize"][:6]]
    l_nums_draw = [
        fmt_ball(n)
        for n in (lotto_raw.get("drawNumberAppear") or lotto_raw["drawNumberSize"])[:6]
    ]
    d539_nums_sort = [fmt_ball(n) for n in d539_raw["drawNumberSize"][:5]]
    d539_nums_draw = [
        fmt_ball(n)
        for n in (d539_raw.get("drawNumberAppear") or d539_raw["drawNumberSize"])[:5]
    ]
    s3_nums = [fmt_digit(n) for n in star3_raw["drawNumberAppear"][:3]]
    s4_nums = [fmt_digit(n) for n in star4_raw["drawNumberAppear"][:4]]

    p_assign = power_raw.get("super638JackpotAssign") or {}
    l_assign = lotto_raw.get("jackpotAssign") or {}
    p_jp_total = int(p_assign.get("prize") or 0) + int(p_assign.get("lastPrize") or 0)
    l_jp_total = int(l_assign.get("prize") or 0) + int(l_assign.get("lastPrize") or 0)
    p_jp_display = apply_guarantee_floor(rules, "power", p_jp_total)
    l_jp_display = apply_guarantee_floor(rules, "lotto", l_jp_total)

    p_period = str(power_raw["period"])
    l_period = str(lotto_raw["period"])
    d539_period = str(d539_raw["period"])
    s3_period = str(star3_raw["period"])
    s4_period = str(star4_raw["period"])

    now_iso = now.isoformat()
    return {
        "meta": build_meta(source_status="ok", now_dt=now, last_error=""),
        "updated_at": now_iso,
        "source": "Taiwan Lottery Official API (TLCAPIWeB)",
        "jackpots": {
            "power": split_jackpot(p_jp_display),
            "lotto": split_jackpot(l_jp_display),
        },
        "jackpot_alerts": {
            "power": evaluate_jackpot(rules, "power", p_jp_total),
            "lotto": evaluate_jackpot(rules, "lotto", l_jp_total),
        },
        "draws": {
            "power": {
                "record_key": f"power:{p_period}",
                "period": p_period,
                "date": fmt_date(power_raw.get("lotteryDate")),
                "numbers": p_nums_sort,
                "numbers_sort": p_nums_sort,
                "numbers_draw": p_nums_draw,
                "special": fmt_ball(power_raw["drawNumberSize"][6]),
                "status": "official",
                "source": "official",
                "auto_check_paused": False,
                "conflict_rounds": 0,
                "conflict_payload": None,
            },
            "lotto": {
                "record_key": f"lotto:{l_period}",
                "period": l_period,
                "date": fmt_date(lotto_raw.get("lotteryDate")),
                "numbers": l_nums_sort,
                "numbers_sort": l_nums_sort,
                "numbers_draw": l_nums_draw,
                "special": fmt_ball(lotto_raw["drawNumberSize"][6]),
                "status": "official",
                "source": "official",
                "auto_check_paused": False,
                "conflict_rounds": 0,
                "conflict_payload": None,
            },
            "star3": {
                "record_key": f"star3:{s3_period}",
                "period": s3_period,
                "date": fmt_date(star3_raw.get("lotteryDate")),
                "numbers": s3_nums,
                "numbers_sort": list(s3_nums),
                "numbers_draw": list(s3_nums),
                "status": "official",
                "source": "official",
                "auto_check_paused": False,
                "conflict_rounds": 0,
                "conflict_payload": None,
            },
            "star4": {
                "record_key": f"star4:{s4_period}",
                "period": s4_period,
                "date": fmt_date(star4_raw.get("lotteryDate")),
                "numbers": s4_nums,
                "numbers_sort": list(s4_nums),
                "numbers_draw": list(s4_nums),
                "status": "official",
                "source": "official",
                "auto_check_paused": False,
                "conflict_rounds": 0,
                "conflict_payload": None,
            },
            "daily539": {
                "record_key": f"daily539:{d539_period}",
                "period": d539_period,
                "date": fmt_date(d539_raw.get("lotteryDate")),
                "numbers": d539_nums_sort,
                "numbers_sort": d539_nums_sort,
                "numbers_draw": d539_nums_draw,
                "status": "official",
                "source": "official",
                "auto_check_paused": False,
                "conflict_rounds": 0,
                "conflict_payload": None,
            },
        },
    }


def mark_stale_cache_atomic(err_msg: str, dest_path: str = DEST_PATH) -> dict[str, Any]:
    """
    Atomic Guard（不覆寫原則）：
    抓取失敗時絕不覆寫既有有效號碼，僅更新 meta.source_status 與 last_error。
    若本機完全無有效快取，才標記為 fallback。
    """
    now = datetime.now(TZ_TW)
    existing = load_existing(dest_path)
    if has_valid_draws(existing):
        meta = dict(existing.get("meta") or {})
        meta.update(
            {
                "schema_version": SCHEMA_VERSION,
                "generated_at": meta.get("generated_at") or existing.get("updated_at") or now.isoformat(),
                "source_status": "stale_cache",
                "last_error": str(err_msg),
                "next_expected_update": next_expected_update_iso(now),
                "local_synced_at": now.isoformat(),
            }
        )
        existing["meta"] = meta
        atomic_write_json(dest_path, existing)
        return existing

    # 完全沒有有效資料時，寫入 fallback 狀態供前端攔截顯示紅燈
    fallback_payload = {
        "meta": build_meta(source_status="fallback", now_dt=now, last_error=str(err_msg)),
        "updated_at": now.isoformat(),
        "source": "fallback (no valid cache available)",
        "jackpots": {},
        "jackpot_alerts": {},
        "draws": {},
    }
    atomic_write_json(dest_path, fallback_payload)
    return fallback_payload


def main() -> int:
    now = datetime.now(TZ_TW)
    try:
        payload = fetch_official_payload(now)
        atomic_write_json(DEST_PATH, payload)
        atomic_write_json(
            STATUS_PATH,
            {
                "ok": True,
                "stage": "official",
                "source_status": "ok",
                "checked_at": now.isoformat(),
                "last_success_at": payload["updated_at"],
                "message": "台彩官方 TLCAPIWeB 連線正常，已原子寫入最新開獎資料。",
                "raw_error": "",
                "has_cache": True,
            },
        )
        print(
            f"[OK] lottery.json updated | "
            f"lotto={payload['draws']['lotto']['period']} "
            f"power={payload['draws']['power']['period']} "
            f"daily539={payload['draws']['daily539']['period']}"
        )
        return 0
    except Exception as exc:
        err_msg = str(exc)
        guarded = mark_stale_cache_atomic(err_msg, DEST_PATH)
        status = (guarded.get("meta") or {}).get("source_status", "stale_cache")
        atomic_write_json(
            STATUS_PATH,
            {
                "ok": False,
                "stage": "official",
                "source_status": status,
                "checked_at": now.isoformat(),
                "last_success_at": guarded.get("updated_at", ""),
                "message": f"台彩 API 抓取失敗，已啟動 Atomic Guard（{status}）。",
                "raw_error": err_msg,
                "has_cache": status == "stale_cache",
            },
        )
        print(f"[ERR] {err_msg} (status={status})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
