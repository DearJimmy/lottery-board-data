import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import requests

TZ_TW = timezone(timedelta(hours=8))
OUTPUT_PATH = "lottery.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; LotteryBoardSync/1.0)",
    "Accept": "application/json, application/rss+xml, application/xml, text/xml, */*",
}


def split_jackpot(amount: int | float | None) -> dict:
    val = max(0, int(amount or 0))
    billions = val // 100_000_000
    tail = val % 100_000_000
    return {"billions": f"{billions:02d}", "tail": f"{tail:08d}"}


def validate_payload(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    jackpots = data.get("jackpots") or {}
    draws = data.get("draws") or {}
    for k in ("power", "lotto"):
        j = jackpots.get(k) or {}
        if not isinstance(j.get("billions"), str) or not isinstance(j.get("tail"), str):
            return False
    expected_lens = {"power": 6, "lotto": 6, "star3": 3, "star4": 4, "daily539": 5}
    for k, expected_len in expected_lens.items():
        d = draws.get(k) or {}
        nums = d.get("numbers")
        if not d.get("period") or not isinstance(nums, list) or len(nums) != expected_len:
            return False
    return True


def normalize_from_json(raw: dict, source_label: str) -> dict | None:
    """將外部 JSON 欄位正規化為看板所需的 lottery.json 結構。"""
    if validate_payload(raw):
        raw["updated_at"] = datetime.now(TZ_TW).isoformat()
        raw["source"] = source_label
        return raw

    # 若來源是扁平或自訂結構，可在此擴充映射
    draws = raw.get("draws")
    if not isinstance(draws, dict):
        return None

    candidate = {
        "updated_at": datetime.now(TZ_TW).isoformat(),
        "source": source_label,
        "jackpots": raw.get("jackpots") or {
            "power": split_jackpot(0),
            "lotto": split_jackpot(0),
        },
        "draws": draws,
    }
    return candidate if validate_payload(candidate) else None


def fetch_json_feed(url: str) -> dict | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            return normalize_from_json(data, url)
    except Exception as exc:
        print(f"[WARN] JSON feed failed ({url}): {exc}")
    return None


def parse_rss_numbers(text: str, count: int, pad2: bool = True) -> list[str]:
    nums = re.findall(r"\b\d{1,2}\b", text)
    if len(nums) < count:
        return []
    picked = nums[:count]
    return [f"{int(n):02d}" for n in picked] if pad2 else [str(int(n)) for n in picked]


def fetch_rss_feed(url: str, existing: dict | None) -> dict | None:
    """嘗試從 RSS XML 解析各彩種標題/摘要，缺漏項目沿用既有合法資料。"""
    if not existing or not validate_payload(existing):
        return None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
    except Exception as exc:
        print(f"[WARN] RSS feed failed ({url}): {exc}")
        return None

    merged = json.loads(json.dumps(existing))
    keywords = {
        "power": ("威力彩", 6, True),
        "lotto": ("大樂透", 6, True),
        "star3": ("3星彩", 3, False),
        "star4": ("4星彩", 4, False),
        "daily539": ("今彩539", 5, True),
    }

    items = root.findall(".//item")
    matched_any = False
    for item in items:
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        blob = f"{title} {desc}"
        for key, (kw, cnt, pad2) in keywords.items():
            if kw in blob:
                nums = parse_rss_numbers(blob, cnt, pad2=pad2)
                if nums:
                    merged["draws"][key]["numbers"] = nums
                    period_match = re.search(r"(\d{9})", blob)
                    if period_match:
                        merged["draws"][key]["period"] = period_match.group(1)
                    matched_any = True

    if not matched_any:
        return None
    merged["updated_at"] = datetime.now(TZ_TW).isoformat()
    merged["source"] = f"RSS:{url}"
    return merged if validate_payload(merged) else None


def load_existing() -> dict | None:
    if not os.path.exists(OUTPUT_PATH):
        return None
    try:
        with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if validate_payload(data) else None
    except Exception:
        return None


def main() -> None:
    existing = load_existing()
    json_url = os.environ.get("LOTTERY_JSON_URL", "").strip()
    rss_url = os.environ.get("LOTTERY_RSS_URL", "").strip()

    payload = None
    if json_url:
        payload = fetch_json_feed(json_url)
    if payload is None and rss_url:
        payload = fetch_rss_feed(rss_url, existing)
    if payload is None and existing is not None:
        payload = existing
        payload["updated_at"] = datetime.now(TZ_TW).isoformat()
        print("[INFO] Kept previous valid lottery.json (no reachable feed configured).")

    if payload is None:
        raise RuntimeError("No valid lottery.json source available.")

    tmp_path = OUTPUT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, OUTPUT_PATH)
    print(f"[OK] Wrote {OUTPUT_PATH} (source={payload.get('source')})")


if __name__ == "__main__":
    main()
