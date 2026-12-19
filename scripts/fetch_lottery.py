import json
import os
from datetime import datetime, timedelta, timezone
import requests

TZ_TW = timezone(timedelta(hours=8))
OUTPUT_PATH = "lottery.json"


def default_payload() -> dict:
    now_iso = datetime.now(TZ_TW).isoformat()
    return {
        "updated_at": now_iso,
        "source": "Fallback Initial Payload",
        "jackpots": {
            "power": {"billions": "00", "tail": "00000000"},
            "lotto": {"billions": "00", "tail": "00000000"},
        },
        "draws": {
            "power": {
                "period": "115000001",
                "date": "2026-12-19",
                "numbers": ["01", "02", "03", "04", "05", "06"],
                "special": "01",
            },
            "lotto": {
                "period": "115000001",
                "date": "2026-12-19",
                "numbers": ["01", "02", "03", "04", "05", "06"],
                "special": "01",
            },
            "star3": {
                "period": "115000001",
                "date": "2026-12-19",
                "numbers": ["0", "0", "0"],
            },
            "star4": {
                "period": "115000001",
                "date": "2026-12-19",
                "numbers": ["0", "0", "0", "0"],
            },
            "daily539": {
                "period": "115000001",
                "date": "2026-12-19",
                "numbers": ["01", "02", "03", "04", "05"],
            },
        },
    }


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


def fetch_from_api(api_url: str) -> dict | None:
    try:
        resp = requests.get(api_url, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and validate_payload(data):
            data.setdefault("updated_at", datetime.now(TZ_TW).isoformat())
            data.setdefault("source", api_url)
            return data
    except Exception as exc:
        print(f"[WARN] API fetch failed: {exc}")
    return None


def main() -> None:
    api_url = os.environ.get("LOTTERY_API_URL", "").strip()
    payload = fetch_from_api(api_url) if api_url else None

    if payload is None:
        if os.path.exists(OUTPUT_PATH):
            try:
                with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if validate_payload(existing):
                    existing["updated_at"] = datetime.now(TZ_TW).isoformat()
                    payload = existing
            except Exception:
                payload = None

    if payload is None:
        payload = default_payload()

    tmp_path = OUTPUT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, OUTPUT_PATH)
    print(f"[OK] Wrote {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
