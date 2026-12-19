import json
import os
from datetime import datetime, timedelta, timezone
import requests

TZ_TW = timezone(timedelta(hours=8))
OUTPUT_PATH = "lottery.json"
API_BASE = "https://api.taiwanlottery.com/TLCAPIWeB/Lottery"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json",
}


def split_jackpot(amount: int | float | None) -> dict:
    """將總金額（元）拆成億位數（2碼）與尾數（8碼）供翻牌機顯示。"""
    val = int(amount or 0)
    billions = val // 100_000_000
    tail = val % 100_000_000
    return {
        "billions": f"{billions:02d}",
        "tail": f"{tail:08d}",
    }


def fmt_date(iso_str: str | None) -> str:
    if not iso_str:
        return datetime.now(TZ_TW).strftime("%Y-%m-%d")
    return str(iso_str)[:10]


def fetch_json(endpoint: str, params: dict | None = None) -> dict | None:
    url = f"{API_BASE}/{endpoint}"
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"[WARN] Failed {endpoint}: {exc}")
        return None


def parse_taiwan_lottery() -> dict | None:
    now_tw = datetime.now(TZ_TW)
    # 抓取當月與上個月（避免月初還沒開獎時抓不到上一期）
    months = [
        now_tw.strftime("%Y-%m"),
        (now_tw.replace(day=1) - timedelta(days=1)).strftime("%Y-%m"),
    ]

    def get_latest(endpoint: str, list_key: str) -> dict | None:
        for m in months:
            data = fetch_json(endpoint, {"period": "", "month": m, "pageNum": 1, "pageSize": 5})
            if not data or data.get("rtCode") != 0:
                continue
            items = (data.get("content") or {}).get(list_key) or []
            if items:
                return items[0]
        return None

    # 1. 威力彩 (SuperLotto638)
    power_item = get_latest("SuperLotto638Result", "superLotto638Res")
    # 2. 大樂透 (Lotto649)
    lotto_item = get_latest("Lotto649Result", "lotto649Res")
    # 3. 3星彩 (3D)
    star3_item = get_latest("3DResult", "lotto3DRes")
    # 4. 4星彩 (4D)
    star4_item = get_latest("4DResult", "lotto4DRes")
    # 5. 今彩539 (Daily539)
    daily_item = get_latest("Daily539Result", "daily539Res")

    if not all([power_item, lotto_item, star3_item, star4_item, daily_item]):
        print("[WARN] Missing one or more game results from official API.")
        return None

    # 頭獎金額（優先使用官方總金額/累積金額欄位，若無則帶入 0）
    power_jackpot = power_item.get("jackpotAssign") or power_item.get("super638JackpotAssign", {}).get("prize") or 0
    lotto_jackpot = lotto_item.get("jackpotAssign") or lotto_item.get("lotto649JackpotAssign", {}).get("prize") or 0

    def pad2(nums: list) -> list[str]:
        return [f"{int(n):02d}" for n in nums]

    def pad1(nums: list) -> list[str]:
        return [str(int(n)) for n in nums]

    p_nums = power_item.get("drawNumberAppear") or power_item.get("drawNumberSize") or []
    l_nums = lotto_item.get("drawNumberAppear") or lotto_item.get("drawNumberSize") or []
    s3_nums = star3_item.get("drawNumberAppear") or []
    s4_nums = star4_item.get("drawNumberAppear") or []
    d539_nums = daily_item.get("drawNumberAppear") or daily_item.get("drawNumberSize") or []

    if len(p_nums) < 7 or len(l_nums) < 7 or len(s3_nums) < 3 or len(s4_nums) < 4 or len(d539_nums) < 5:
        print("[WARN] Unexpected number array lengths from official API.")
        return None

    return {
        "updated_at": now_tw.isoformat(),
        "source": "Taiwan Lottery Official API",
        "jackpots": {
            "power": split_jackpot(power_jackpot if isinstance(power_jackpot, (int, float)) else 0),
            "lotto": split_jackpot(lotto_jackpot if isinstance(lotto_jackpot, (int, float)) else 0),
        },
        "draws": {
            "power": {
                "period": str(power_item.get("period", "")),
                "date": fmt_date(power_item.get("lotteryDate")),
                "numbers": pad2(p_nums[:6]),
                "special": f"{int(p_nums[6]):02d}",
            },
            "lotto": {
                "period": str(lotto_item.get("period", "")),
                "date": fmt_date(lotto_item.get("lotteryDate")),
                "numbers": pad2(l_nums[:6]),
                "special": f"{int(l_nums[6]):02d}",
            },
            "star3": {
                "period": str(star3_item.get("period", "")),
                "date": fmt_date(star3_item.get("lotteryDate")),
                "numbers": pad1(s3_nums[:3]),
            },
            "star4": {
                "period": str(star4_item.get("period", "")),
                "date": fmt_date(star4_item.get("lotteryDate")),
                "numbers": pad1(s4_nums[:4]),
            },
            "daily539": {
                "period": str(daily_item.get("period", "")),
                "date": fmt_date(daily_item.get("lotteryDate")),
                "numbers": pad2(d539_nums[:5]),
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


def main() -> None:
    payload = parse_taiwan_lottery()

    if payload is None and os.path.exists(OUTPUT_PATH):
        try:
            with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if validate_payload(existing):
                existing["updated_at"] = datetime.now(TZ_TW).isoformat()
                payload = existing
                print("[INFO] Reused previous valid lottery.json")
        except Exception as exc:
            print(f"[WARN] Could not read existing file: {exc}")

    if payload is None:
        raise RuntimeError("Failed to fetch valid data from Taiwan Lottery API and no valid backup exists.")

    tmp_path = OUTPUT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, OUTPUT_PATH)
    print(f"[OK] Wrote {OUTPUT_PATH} from {payload.get('source')}")


if __name__ == "__main__":
    main()
