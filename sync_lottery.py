import argparse
import json
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from html import unescape

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RULES_PATH = os.path.join(BASE_DIR, "rules.json")
DEST_PATH = os.path.join(BASE_DIR, "lottery.json")
STATUS_PATH = os.path.join(BASE_DIR, "sync_status.json")
LOG_PATH = os.path.join(BASE_DIR, "sync.log")
AUDIT_PATH = os.path.join(BASE_DIR, "audit.log")

AUZO_URL = "https://www.auzo.tw/"
PILIO_URL = "https://pilio.idv.tw/"


def load_rules() -> dict:
    defaults = {
        "timezone_offset_hours": 8,
        "max_log_lines": 500,
        "keep_log_lines": 350,
        "max_audit_lines": 1000,
        "keep_audit_lines": 700,
        "jackpot_warn_min": {
            "power": 50_000_000,
            "lotto": 30_000_000,
        },
        "jackpot_guarantee_floor": {
            "power": 200_000_000,
            "lotto": 100_000_000,
        },
    }
    if not os.path.exists(RULES_PATH):
        return defaults
    try:
        with open(RULES_PATH, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            defaults.update(loaded)
    except Exception:
        pass
    return defaults


RULES = load_rules()
TZ_TW = timezone(timedelta(hours=int(RULES.get("timezone_offset_hours", 8))))
API_BASE = "https://api.taiwanlottery.com/TLCAPIWeB/Lottery/"
def build_ssl_context() -> ssl.SSLContext:
    ca_candidates = []
    env_ca = os.environ.get("SSL_CERT_FILE", "").strip()
    if env_ca:
        ca_candidates.append(env_ca)
    try:
        import certifi
        ca_candidates.append(certifi.where())
    except Exception:
        pass
    ca_candidates.extend([
        os.path.join(BASE_DIR, "runtime", "cacert.pem"),
        os.path.join(BASE_DIR, "cacert.pem"),
    ])
    for ca_path in ca_candidates:
        if ca_path and os.path.isfile(ca_path):
            try:
                return ssl.create_default_context(cafile=ca_path)
            except Exception:
                continue
    return ssl.create_default_context()


SSL_CONTEXT = build_ssl_context()


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

MAX_LOG_LINES = int(RULES.get("max_log_lines", 500))
KEEP_LOG_LINES = int(RULES.get("keep_log_lines", 350))
MAX_AUDIT_LINES = int(RULES.get("max_audit_lines", 1000))
KEEP_AUDIT_LINES = int(RULES.get("keep_audit_lines", 700))
JACKPOT_WARN_MIN = RULES.get("jackpot_warn_min", {"power": 50_000_000, "lotto": 30_000_000})
JACKPOT_GUARANTEE_FLOOR = RULES.get("jackpot_guarantee_floor", {"power": 200_000_000, "lotto": 100_000_000})

SCHEMA_VERSION = "1.1.0"

LOTTO_GAMES = ("power", "lotto", "daily539")
DIGIT_GAMES = ("star3", "star4")
ALL_GAMES = ("power", "lotto", "star3", "star4", "daily539")
GAME_MAIN_COUNTS = {"power": 6, "lotto": 6, "daily539": 5, "star3": 3, "star4": 4}
GAME_HAS_SPECIAL = {"power": True, "lotto": True, "daily539": False, "star3": False, "star4": False}


def _game_draw_weekdays(game_key: str) -> list:
    for g in RULES.get("games") or []:
        if g.get("key") == game_key and isinstance(g.get("draw_weekdays"), list):
            return [int(x) for x in g["draw_weekdays"]]
    defaults = {
        "power": [1, 4],
        "lotto": [2, 5],
        "star3": [1, 2, 3, 4, 5, 6],
        "star4": [1, 2, 3, 4, 5, 6],
        "daily539": [1, 2, 3, 4, 5, 6],
    }
    return defaults.get(game_key, [1, 2, 3, 4, 5, 6])


def scheduled_games_for_date(dt: datetime) -> list:
    # Python weekday(): Monday=0..Sunday=6 -> rules.json uses JS day: Sunday=0, Monday=1..Saturday=6
    js_day = (dt.weekday() + 1) % 7
    return [gk for gk in ALL_GAMES if js_day in _game_draw_weekdays(gk)]


def next_expected_update_iso(now_dt: datetime = None) -> str:
    dt = (now_dt or datetime.now(TZ_TW)).astimezone(TZ_TW)
    target = dt.replace(hour=22, minute=5, second=0, microsecond=0)
    if dt >= target:
        target = target + timedelta(days=1)
    if target.weekday() == 6:
        target = target + timedelta(days=1)
    return target.isoformat()


def build_meta(source_status: str, now_dt: datetime = None, last_error: str = "", generated_at: str = "") -> dict:
    dt = (now_dt or datetime.now(TZ_TW)).astimezone(TZ_TW)
    now_iso = dt.isoformat()
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at or now_iso,
        "source_status": source_status,
        "last_error": str(last_error or ""),
        "next_expected_update": next_expected_update_iso(dt),
        "local_synced_at": now_iso,
    }


def atomic_write_json(path: str, data: dict) -> None:
    fd, tmp_path = tempfile.mkstemp(prefix="tmp_", suffix=".tmp", dir=os.path.dirname(path) or BASE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def friendly_error_message(exc: Exception) -> str:
    raw = str(exc or "")
    low = raw.lower()
    if any(k in low for k in (
        "errno 8",
        "nodename nor servname",
        "name or service not known",
        "getaddrinfo failed",
        "temporary failure in name resolution",
    )):
        return "找不到台彩官方網站，請確認電腦已連上網路／Wi-Fi，或暫時關閉 VPN。"
    if "403" in low or "forbidden" in low:
        return "台彩官方網站暫時拒絕連線，請確認是否開啟 VPN，稍後將自動重試。"
    if "timed out" in low or "timeout" in low:
        return "連線逾時（網路較慢或暫時不穩），系統將自動重試。"
    if any(k in low for k in (
        "connection refused",
        "network is unreachable",
        "no route to host",
        "10051",
        "10060",
        "10061",
        "connection reset",
    )):
        return "目前無法連上網路，請檢查門市 Wi-Fi 或網路線是否已連線。"
    if "ssl" in low or "certificate" in low:
        return "安全連線憑證驗證失敗，請確認電腦日期時間是否正確。"
    if "no data returned" in low:
        return "台彩官方尚未回傳最新期別資料，系統暫時保留上一期號碼。"
    return "無法取得台彩官方資料，請確認網路連線狀態，稍後將自動重試。"


def _rotate_text_log(path: str, max_lines: int, keep_lines: int) -> None:
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        if len(lines) > max_lines:
            trimmed = lines[-keep_lines:]
            fd, tmp_path = tempfile.mkstemp(prefix="log_", suffix=".tmp", dir=os.path.dirname(path) or BASE_DIR)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("\n".join(trimmed) + "\n")
                os.replace(tmp_path, path)
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
    except Exception:
        pass


def rotate_log_if_needed() -> None:
    _rotate_text_log(LOG_PATH, MAX_LOG_LINES, KEEP_LOG_LINES)


def write_log(msg: str) -> None:
    ts = datetime.now(TZ_TW).strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"{ts} {msg}\n")
    rotate_log_if_needed()


def write_audit_event(action: str, detail: dict, audit_path: str = AUDIT_PATH) -> None:
    entry = {
        "timestamp": datetime.now(TZ_TW).isoformat(),
        "action": action,
        **detail,
    }
    with open(audit_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _rotate_text_log(audit_path, MAX_AUDIT_LINES, KEEP_AUDIT_LINES)


def load_existing(path: str = DEST_PATH) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def month_candidates() -> list:
    now = datetime.now(TZ_TW)
    cur = now.strftime("%Y-%m")
    prev_dt = now.replace(day=1) - timedelta(days=1)
    prev = prev_dt.strftime("%Y-%m")
    return [cur, prev]


def fetch_latest_item(endpoint: str, list_key: str) -> dict:
    for m in month_candidates():
        url = f"{API_BASE}{endpoint}?period=&month={m}&endMonth={m}&pageNum=1&pageSize=1"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15, context=SSL_CONTEXT) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        arr = (payload.get("content") or {}).get(list_key) or []
        if arr:
            return arr[0]
    raise RuntimeError(f"No data returned for {endpoint}")


def fmt_date(iso_str: str) -> str:
    return str(iso_str or "").replace("/", "-")[:10]


def normalize_period(raw) -> str:
    """Normalize a Taiwan Lottery period string to pure ROC digits (e.g. '115000309')."""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"[第期\s/\-]", "", s)
    if re.fullmatch(r"\d{9}", s):
        return s
    m = re.search(r"(\d{9})", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{7,10}", s):
        return s
    return ""


def infer_next_period(game_key: str, target_date_str: str, existing_rec: dict) -> str:
    """Conservatively infer the next 9-digit ROC period from the previous record.

    Counts scheduled draw days for ``game_key`` strictly after ``prev_date`` up to
    and including ``target_date_str``, handling ROC year rollover.
    Returns empty string if inputs are insufficient or out of order.
    """
    if not isinstance(existing_rec, dict) or not target_date_str:
        return ""
    prev_period = normalize_period(existing_rec.get("period", ""))
    prev_date_str = fmt_date(existing_rec.get("date", ""))
    if not prev_period or len(prev_period) != 9 or not prev_date_str:
        return ""
    try:
        prev_dt = datetime.strptime(prev_date_str, "%Y-%m-%d").date()
        target_dt = datetime.strptime(fmt_date(target_date_str), "%Y-%m-%d").date()
    except ValueError:
        return ""
    if target_dt == prev_dt:
        return prev_period
    if target_dt < prev_dt:
        return ""

    draw_days = set(_game_draw_weekdays(game_key))
    prev_roc = int(prev_period[:3])
    prev_seq = int(prev_period[3:])
    target_roc = target_dt.year - 1911

    if target_roc > prev_roc:
        # ROC year rollover: count scheduled draw days from Jan 1 of target year to target_dt
        seq = 0
        cur = target_dt.replace(month=1, day=1)
        while cur <= target_dt:
            js_day = (cur.weekday() + 1) % 7
            if js_day in draw_days:
                seq += 1
            cur += timedelta(days=1)
        if seq <= 0:
            seq = 1
        return f"{target_roc:03d}{seq:06d}"

    # Same ROC year: increment by scheduled draw days strictly after prev_dt up to target_dt
    draw_count = 0
    cur = prev_dt + timedelta(days=1)
    while cur <= target_dt:
        js_day = (cur.weekday() + 1) % 7
        if js_day in draw_days:
            draw_count += 1
        cur += timedelta(days=1)
    if draw_count <= 0:
        return ""
    return f"{prev_roc:03d}{prev_seq + draw_count:06d}"


def fmt_ball(val) -> str:
    s = str(val).strip()
    if s == "?":
        return "?"
    if s.isdigit():
        return f"{int(s):02d}"
    return s


def fmt_digit(val) -> str:
    s = str(val).strip()
    if s == "?":
        return "?"
    if s.isdigit():
        return str(int(s))
    return s


def format_token(game_key: str, val) -> str:
    return fmt_digit(val) if game_key in DIGIT_GAMES else fmt_ball(val)


def sort_lotto_tokens(tokens: list) -> list:
    def key_fn(x):
        s = str(x).strip()
        if s.isdigit():
            return (0, int(s), s)
        return (1, 0, s)
    return sorted([fmt_ball(t) for t in tokens], key=key_fn)


def has_unknown_token(rec: dict) -> bool:
    if not isinstance(rec, dict):
        return False
    for field in ("numbers", "numbers_sort", "numbers_draw"):
        arr = rec.get(field)
        if isinstance(arr, list) and any(str(x).strip() == "?" for x in arr):
            return True
    if str(rec.get("special", "")).strip() == "?":
        return True
    return False


def strip_html_to_text(html_text: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text or "", flags=re.S | re.I)
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def decode_html_bytes(raw: bytes, content_type: str = "") -> str:
    ct_low = (content_type or "").lower()
    declared_utf8 = "utf-8" in ct_low or "utf8" in ct_low
    if declared_utf8:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    # Try UTF-8 first, then fallback to cp950 / big5 for legacy Taiwanese sites
    for enc in ("utf-8", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_html(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": HEADERS["User-Agent"],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": HEADERS["Accept-Language"],
    })
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
        raw = resp.read()
        ct = resp.headers.get("Content-Type", "")
    return decode_html_bytes(raw, ct)


def parse_auzo_html(html_text: str) -> dict:
    """Parse primary provisional source (https://www.auzo.tw/)."""
    text = strip_html_to_text(html_text)
    result = {}

    # Lotto: 大樂透開獎號碼 第115000115期 2026-12-18(五) 開出號碼： 48 40 26 08 04 49 特別號： 01
    m_lotto = re.search(
        r"大樂透(?:開獎號碼)?\s*第(\d+)期\s*(\d{4}-\d{2}-\d{2})(?:\([^)]*\))?\s*開出號碼[：:]\s*"
        r"(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s*特別號[：:]\s*(\d{1,2})",
        text,
    )
    if m_lotto:
        nums_draw = [fmt_ball(m_lotto.group(i)) for i in range(3, 9)]
        result["lotto"] = {
            "period": normalize_period(m_lotto.group(1)),
            "date": m_lotto.group(2),
            "numbers_draw": nums_draw,
            "numbers_sort": sort_lotto_tokens(nums_draw),
            "special": fmt_ball(m_lotto.group(9)),
            "source": "auzo",
        }

    # Power: 威力彩開獎號碼 第115000101期 2026-12-17(四) 開出號碼： 22 02 08 05 29 14 二區號： 01
    m_power = re.search(
        r"威力彩(?:開獎號碼)?\s*第(\d+)期\s*(\d{4}-\d{2}-\d{2})(?:\([^)]*\))?\s*開出號碼[：:]\s*"
        r"(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s*(?:二區號|第二區)[：:]\s*(\d{1,2})",
        text,
    )
    if m_power:
        nums_draw = [fmt_ball(m_power.group(i)) for i in range(3, 9)]
        result["power"] = {
            "period": normalize_period(m_power.group(1)),
            "date": m_power.group(2),
            "numbers_draw": nums_draw,
            "numbers_sort": sort_lotto_tokens(nums_draw),
            "special": fmt_ball(m_power.group(9)),
            "source": "auzo",
        }

    # Daily539: 今彩539開獎號碼 第115000306期 2026-12-19(六) 開出號碼： 11 28 39 35 20
    m_539 = re.search(
        r"今彩539(?:開獎號碼)?\s*第(\d+)期\s*(\d{4}-\d{2}-\d{2})(?:\([^)]*\))?\s*開出號碼[：:]\s*"
        r"(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})",
        text,
    )
    if m_539:
        nums_draw = [fmt_ball(m_539.group(i)) for i in range(3, 8)]
        result["daily539"] = {
            "period": normalize_period(m_539.group(1)),
            "date": m_539.group(2),
            "numbers_draw": nums_draw,
            "numbers_sort": sort_lotto_tokens(nums_draw),
            "source": "auzo",
        }

    # Star3: 三星彩開獎號碼 第115000306期 2026-12-19(六) 開出號碼： 8 0 7
    m_s3 = re.search(
        r"(?:三星彩|3星彩)(?:開獎號碼)?\s*第(\d+)期\s*(\d{4}-\d{2}-\d{2})(?:\([^)]*\))?\s*開出號碼[：:]\s*"
        r"(\d)\s+(\d)\s+(\d)",
        text,
    )
    if m_s3:
        digits = [fmt_digit(m_s3.group(i)) for i in range(3, 6)]
        result["star3"] = {
            "period": normalize_period(m_s3.group(1)),
            "date": m_s3.group(2),
            "numbers_draw": digits,
            "numbers_sort": list(digits),
            "source": "auzo",
        }

    # Star4: 四星彩開獎號碼 第115000306期 2026-12-19(六) 開出號碼： 9 7 2 1
    m_s4 = re.search(
        r"(?:四星彩|4星彩)(?:開獎號碼)?\s*第(\d+)期\s*(\d{4}-\d{2}-\d{2})(?:\([^)]*\))?\s*開出號碼[：:]\s*"
        r"(\d)\s+(\d)\s+(\d)\s+(\d)",
        text,
    )
    if m_s4:
        digits = [fmt_digit(m_s4.group(i)) for i in range(3, 7)]
        result["star4"] = {
            "period": normalize_period(m_s4.group(1)),
            "date": m_s4.group(2),
            "numbers_draw": digits,
            "numbers_sort": list(digits),
            "source": "auzo",
        }

    return result


def _extract_optional_period(text: str, match_end: int) -> str:
    """Look shortly after a pilio match for an optional 第XXX期 marker."""
    tail = text[match_end:match_end + 48]
    m = re.search(r"第\s*(\d{7,10})\s*期", tail)
    return normalize_period(m.group(1)) if m else ""


def parse_pilio_html(html_text: str) -> dict:
    """Parse secondary provisional source (https://pilio.idv.tw/). Ignores 六合彩."""
    text = strip_html_to_text(html_text)
    result = {}

    # 今彩539開獎號碼 11,20,28,35,39 開獎日期: 2026/12/19(六)
    m_539 = re.search(
        r"今彩539開獎號碼\s*(\d{1,2}(?:,\s*\d{1,2}){4})\s*開獎日期[：:]\s*(\d{4}/\d{2}/\d{2})",
        text,
    )
    if m_539:
        nums = sort_lotto_tokens([x.strip() for x in m_539.group(1).split(",")])
        rec = {
            "date": fmt_date(m_539.group(2)),
            "numbers_sort": nums,
            "source": "pilio",
        }
        p = _extract_optional_period(text, m_539.end())
        if p:
            rec["period"] = p
        result["daily539"] = rec

    # 大樂透開獎號碼 04,08,26,40,48,49 特別號: 01 開獎日期: 2026/12/18(五)
    m_lotto = re.search(
        r"大樂透開獎號碼\s*(\d{1,2}(?:,\s*\d{1,2}){5})\s*特別號[：:]\s*(\d{1,2})\s*開獎日期[：:]\s*(\d{4}/\d{2}/\d{2})",
        text,
    )
    if m_lotto:
        nums = sort_lotto_tokens([x.strip() for x in m_lotto.group(1).split(",")])
        rec = {
            "date": fmt_date(m_lotto.group(3)),
            "numbers_sort": nums,
            "special": fmt_ball(m_lotto.group(2)),
            "source": "pilio",
        }
        p = _extract_optional_period(text, m_lotto.end())
        if p:
            rec["period"] = p
        result["lotto"] = rec

    # 威力彩開獎號碼 02,05,08,14,22,29 第二區: 01 開獎日期: 2026/12/17(四)
    m_power = re.search(
        r"威力彩開獎號碼\s*(\d{1,2}(?:,\s*\d{1,2}){5})\s*(?:第二區|二區號)[：:]\s*(\d{1,2})\s*開獎日期[：:]\s*(\d{4}/\d{2}/\d{2})",
        text,
    )
    if m_power:
        nums = sort_lotto_tokens([x.strip() for x in m_power.group(1).split(",")])
        rec = {
            "date": fmt_date(m_power.group(3)),
            "numbers_sort": nums,
            "special": fmt_ball(m_power.group(2)),
            "source": "pilio",
        }
        p = _extract_optional_period(text, m_power.end())
        if p:
            rec["period"] = p
        result["power"] = rec

    # 3星彩開獎號碼 807 開獎日期: 2026/12/19(六)
    m_s3 = re.search(
        r"(?:3星彩|三星彩)開獎號碼\s*(\d)\s*(\d)\s*(\d)\s*開獎日期[：:]\s*(\d{4}/\d{2}/\d{2})",
        text,
    )
    if m_s3:
        digits = [fmt_digit(m_s3.group(i)) for i in range(1, 4)]
        rec = {
            "date": fmt_date(m_s3.group(4)),
            "numbers_sort": digits,
            "source": "pilio",
        }
        p = _extract_optional_period(text, m_s3.end())
        if p:
            rec["period"] = p
        result["star3"] = rec

    # 4星彩開獎號碼 9721 開獎日期: 2026/12/19(六)
    m_s4 = re.search(
        r"(?:4星彩|四星彩)開獎號碼\s*(\d)\s*(\d)\s*(\d)\s*(\d)\s*開獎日期[：:]\s*(\d{4}/\d{2}/\d{2})",
        text,
    )
    if m_s4:
        digits = [fmt_digit(m_s4.group(i)) for i in range(1, 5)]
        rec = {
            "date": fmt_date(m_s4.group(5)),
            "numbers_sort": digits,
            "source": "pilio",
        }
        p = _extract_optional_period(text, m_s4.end())
        if p:
            rec["period"] = p
        result["star4"] = rec

    return result


def determine_schedule_stage(now_dt: datetime = None) -> dict:
    """Return dual-stage polling phase and recommended interval (Asia/Taipei)."""
    dt = (now_dt or datetime.now(TZ_TW)).astimezone(TZ_TW)
    hhmm = dt.hour * 60 + dt.minute
    # 20:35–20:55 fast provisional (45-60s -> 60s)
    if (20 * 60 + 35) <= hhmm < (20 * 60 + 55):
        return {
            "stage": "provisional_fast",
            "interval_sec": 60,
            "today": dt.strftime("%Y-%m-%d"),
            "scheduled_games": scheduled_games_for_date(dt),
        }
    # 20:55–22:00 slow provisional (3-5 min -> 180s)
    if (20 * 60 + 55) <= hhmm <= (22 * 60):
        return {
            "stage": "provisional_slow",
            "interval_sec": 180,
            "today": dt.strftime("%Y-%m-%d"),
            "scheduled_games": scheduled_games_for_date(dt),
        }
    # 22:01+ official monitor (1-2 min -> 60s)
    if hhmm >= (22 * 60 + 1):
        return {
            "stage": "official_monitor",
            "interval_sec": 60,
            "today": dt.strftime("%Y-%m-%d"),
            "scheduled_games": scheduled_games_for_date(dt),
        }
    return {
        "stage": "idle",
        "interval_sec": 3600,
        "today": dt.strftime("%Y-%m-%d"),
        "scheduled_games": scheduled_games_for_date(dt),
    }


def _majority_value(values: list) -> str:
    counts = {}
    for v in values:
        s = str(v)
        counts[s] = counts.get(s, 0) + 1
    for val, cnt in counts.items():
        if cnt >= 2:
            return val
    return "?"


def reconcile_provisional_game(
    game_key: str,
    today_str: str,
    auzo_rec: dict = None,
    pilio_rec: dict = None,
    existing_rec: dict = None,
    tiebreak_recs: list = None,
) -> dict:
    """Reconcile primary (auzo) and secondary (pilio) provisional draws for a game.

    Returns a normalized draw dict ready for lottery.json["draws"][game_key], or None
    if neither source has today's draw yet (or existing record is already official for today).
    """
    if existing_rec and existing_rec.get("status") == "official" and existing_rec.get("date") == today_str:
        return existing_rec

    auzo_today = isinstance(auzo_rec, dict) and auzo_rec.get("date") == today_str
    pilio_today = isinstance(pilio_rec, dict) and pilio_rec.get("date") == today_str

    if not auzo_today and not pilio_today:
        return None

    # Only auzo has today's draw (pilio still on previous draw date -> provisional_single)
    if auzo_today and not pilio_today:
        period = normalize_period(auzo_rec.get("period", ""))
        period_inferred = False
        if not period:
            if existing_rec and existing_rec.get("date") == today_str and normalize_period(existing_rec.get("period", "")):
                period = normalize_period(existing_rec.get("period", ""))
                period_inferred = bool(existing_rec.get("period_inferred"))
            else:
                inferred = infer_next_period(game_key, today_str, existing_rec)
                if inferred:
                    period = inferred
                    period_inferred = True
        raw_draw = [format_token(game_key, x) for x in auzo_rec.get("numbers_draw", [])]
        nums_sort = list(raw_draw) if game_key in DIGIT_GAMES else sort_lotto_tokens(raw_draw)
        rec = {
            "record_key": f"{game_key}:{period}" if period else f"{game_key}:{today_str}",
            "period": period,
            "period_inferred": period_inferred,
            "period_conflict": False,
            "date": today_str,
            "numbers": list(raw_draw) if game_key in DIGIT_GAMES else list(nums_sort),
            "numbers_draw": raw_draw,
            "numbers_sort": nums_sort,
            "status": "provisional_single",
            "source": "auzo",
            "auto_check_paused": False,
            "conflict_rounds": 0,
            "conflict_payload": None,
        }
        if GAME_HAS_SPECIAL.get(game_key):
            rec["special"] = format_token(game_key, auzo_rec.get("special", ""))
        return rec

    # If only pilio has today's draw (unusual edge case)
    if pilio_today and not auzo_today:
        nums_sort = [format_token(game_key, x) for x in pilio_rec.get("numbers_sort", [])]
        period = normalize_period(pilio_rec.get("period", ""))
        period_inferred = False
        if not period:
            if existing_rec and existing_rec.get("date") == today_str and normalize_period(existing_rec.get("period", "")):
                period = normalize_period(existing_rec.get("period", ""))
                period_inferred = bool(existing_rec.get("period_inferred"))
            else:
                inferred = infer_next_period(game_key, today_str, existing_rec)
                if inferred:
                    period = inferred
                    period_inferred = True
        rec = {
            "record_key": f"{game_key}:{period}" if period else f"{game_key}:{today_str}",
            "period": period,
            "period_inferred": period_inferred,
            "period_conflict": False,
            "date": today_str,
            "numbers": list(nums_sort),
            "numbers_draw": list(nums_sort) if game_key in DIGIT_GAMES else [],
            "numbers_sort": nums_sort,
            "status": "provisional_single",
            "source": "pilio",
            "auto_check_paused": False,
            "conflict_rounds": 0,
            "conflict_payload": None,
        }
        if GAME_HAS_SPECIAL.get(game_key):
            rec["special"] = format_token(game_key, pilio_rec.get("special", ""))
        return rec

    # Both sources have today's draw -> compare periods and numbers!
    a_period = normalize_period(auzo_rec.get("period", ""))
    p_period = normalize_period(pilio_rec.get("period", ""))
    period_conflict = False
    period_inferred = False
    if a_period and p_period:
        if a_period == p_period:
            period = a_period
        else:
            period = ""
            period_conflict = True
    elif a_period:
        period = a_period
    elif p_period:
        period = p_period
    else:
        if existing_rec and existing_rec.get("date") == today_str and normalize_period(existing_rec.get("period", "")):
            period = normalize_period(existing_rec.get("period", ""))
            period_inferred = bool(existing_rec.get("period_inferred"))
        else:
            inferred = infer_next_period(game_key, today_str, existing_rec)
            period = inferred
            period_inferred = bool(inferred)
    record_key = f"{game_key}:{period}" if period else f"{game_key}:{today_str}"
    auzo_draw = [format_token(game_key, x) for x in auzo_rec.get("numbers_draw", [])]
    if game_key in DIGIT_GAMES:
        a_cmp = list(auzo_draw)
        p_cmp = [format_token(game_key, x) for x in pilio_rec.get("numbers_sort", [])]
    else:
        a_cmp = sort_lotto_tokens(auzo_draw)
        p_cmp = sort_lotto_tokens(pilio_rec.get("numbers_sort", []))

    expected_len = GAME_MAIN_COUNTS[game_key]
    merged_sort = []
    has_conflict = period_conflict or len(a_cmp) != expected_len or len(p_cmp) != expected_len
    for i in range(max(len(a_cmp), len(p_cmp))):
        av = a_cmp[i] if i < len(a_cmp) else ""
        pv = p_cmp[i] if i < len(p_cmp) else ""
        if av and pv and av == pv:
            merged_sort.append(av)
        else:
            merged_sort.append("?")
            has_conflict = True

    merged_special = None
    if GAME_HAS_SPECIAL.get(game_key):
        a_sp = format_token(game_key, auzo_rec.get("special", ""))
        p_sp = format_token(game_key, pilio_rec.get("special", ""))
        if a_sp and p_sp and a_sp == p_sp:
            merged_special = a_sp
        else:
            merged_special = "?"
            has_conflict = True

    if not has_conflict:
        rec = {
            "record_key": record_key,
            "period": period,
            "period_inferred": period_inferred,
            "period_conflict": False,
            "date": today_str,
            "numbers": list(auzo_draw) if game_key in DIGIT_GAMES else list(merged_sort),
            "numbers_draw": auzo_draw,
            "numbers_sort": merged_sort,
            "status": "provisional",
            "source": "auzo+pilio",
            "auto_check_paused": False,
            "conflict_rounds": 0,
            "conflict_payload": None,
        }
        if GAME_HAS_SPECIAL.get(game_key):
            rec["special"] = merged_special
        return rec

    # Conflict detected
    prev_rounds = 0
    if isinstance(existing_rec, dict) and existing_rec.get("record_key") == record_key:
        prev_rounds = int(existing_rec.get("conflict_rounds", 0) or 0)
    conflict_rounds = prev_rounds + 1

    # Optional 2-of-3 tiebreak after 3 consecutive conflict rounds
    status = "conflict"
    source_tag = "auzo+pilio(conflict)"
    if conflict_rounds >= 3 and tiebreak_recs:
        tb_today = [r for r in tiebreak_recs if isinstance(r, dict) and r.get("date") == today_str]
        if tb_today:
            tb = tb_today[0]
            if game_key in DIGIT_GAMES:
                tb_cmp = [format_token(game_key, x) for x in tb.get("numbers_sort", tb.get("numbers_draw", []))]
            else:
                tb_cmp = sort_lotto_tokens(tb.get("numbers_sort", tb.get("numbers_draw", [])))
            tb_merged = []
            for i in range(max(len(a_cmp), len(p_cmp), len(tb_cmp))):
                vals = []
                if i < len(a_cmp):
                    vals.append(a_cmp[i])
                if i < len(p_cmp):
                    vals.append(p_cmp[i])
                if i < len(tb_cmp):
                    vals.append(tb_cmp[i])
                tb_merged.append(_majority_value(vals))
            merged_sort = tb_merged
            if GAME_HAS_SPECIAL.get(game_key):
                tb_sp = format_token(game_key, tb.get("special", ""))
                merged_special = _majority_value([a_sp, p_sp, tb_sp])
            if "?" not in merged_sort and merged_special != "?":
                status = "provisional_tiebreak"
                source_tag = f"tiebreak({tb.get('source', 'backup')})"

    rec = {
        "record_key": record_key,
        "period": period,
        "period_inferred": period_inferred,
        "period_conflict": period_conflict,
        "date": today_str,
        "numbers": list(merged_sort),
        "numbers_draw": auzo_draw,
        "numbers_sort": merged_sort,
        "status": status,
        "source": source_tag,
        "auto_check_paused": has_unknown_token({"numbers": merged_sort, "special": merged_special or ""}),
        "conflict_rounds": conflict_rounds,
        "conflict_payload": {
            "auzo": auzo_rec,
            "pilio": pilio_rec,
        },
    }
    if GAME_HAS_SPECIAL.get(game_key):
        rec["special"] = merged_special
    return rec


def merge_official_overwrite(
    existing_data: dict,
    official_data: dict,
    audit_path: str = AUDIT_PATH,
) -> list:
    """Apply official API overwrite with anti-regression guard & conflict audit.

    If an existing draw record is provisional/single/conflict with a newer date than
    the official API response (e.g. at 22:01 before official API publishes today's
    draw), preserve the newer provisional record instead of regressing to an older draw.

    Returns list of conflict resolution audit dicts written.
    """
    resolutions = []
    old_draws = (existing_data or {}).get("draws") or {}
    new_draws = (official_data or {}).get("draws") or {}

    for gk, new_rec in list(new_draws.items()):
        old_rec = old_draws.get(gk)
        if not isinstance(old_rec, dict) or not isinstance(new_rec, dict):
            continue

        old_date = str(old_rec.get("date") or "")
        new_date = str(new_rec.get("date") or "")
        old_status = str(old_rec.get("status") or "")

        # Anti-regression guard: do not let an older official draw overwrite a newer provisional draw
        if (
            old_status in ("provisional", "provisional_single", "provisional_tiebreak", "conflict")
            and old_date
            and new_date
            and old_date > new_date
        ):
            new_draws[gk] = old_rec
            continue

        same_record = (
            (old_rec.get("period") and old_rec.get("period") == new_rec.get("period"))
            or (old_date and old_date == new_date)
        )
        was_conflict = (
            old_status in ("conflict", "provisional_tiebreak")
            or has_unknown_token(old_rec)
        )
        if same_record and was_conflict:
            detail = {
                "game": gk,
                "record_key": new_rec.get("record_key") or f"{gk}:{new_rec.get('period', '')}",
                "source": old_rec.get("source", "provisional"),
                "provisional_value": {
                    "numbers": old_rec.get("numbers"),
                    "numbers_sort": old_rec.get("numbers_sort"),
                    "special": old_rec.get("special"),
                    "status": old_status,
                },
                "official_value": {
                    "numbers": new_rec.get("numbers"),
                    "numbers_sort": new_rec.get("numbers_sort"),
                    "special": new_rec.get("special"),
                    "status": "official",
                },
            }
            write_audit_event("official_overwrite_conflict", detail, audit_path=audit_path)
            resolutions.append(detail)
    return resolutions


def split_jackpot(amount: int) -> dict:
    val = max(0, int(amount or 0))
    billions = val // 100_000_000
    tail = val % 100_000_000
    return {
        "billions": f"{billions:02d}"[-2:],
        "tail": f"{tail:08d}",
    }


def apply_guarantee_floor(game_key: str, raw_amount: int) -> int:
    val = max(0, int(raw_amount or 0))
    floor = max(0, int(JACKPOT_GUARANTEE_FLOOR.get(game_key, 0)))
    return max(val, floor)


def evaluate_jackpot(game_key: str, amount: int) -> dict:
    val = max(0, int(amount or 0))
    threshold = int(JACKPOT_WARN_MIN.get(game_key, 0))
    floor = max(0, int(JACKPOT_GUARANTEE_FLOOR.get(game_key, 0)))
    display_amount = apply_guarantee_floor(game_key, val)
    floor_applied = floor > 0 and val < floor
    floor_note = f"（前台已自動以保底 {floor:,} 元顯示，實際以台彩公告為準）" if floor_applied else ""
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


def fetch_official_payload() -> dict:
    power_raw = fetch_latest_item("SuperLotto638Result", "superLotto638Res")
    lotto_raw = fetch_latest_item("Lotto649Result", "lotto649Res")
    star3_raw = fetch_latest_item("3DResult", "lotto3DRes")
    star4_raw = fetch_latest_item("4DResult", "lotto4DRes")
    d539_raw = fetch_latest_item("Daily539Result", "daily539Res")

    p_nums_sort = [fmt_ball(n) for n in power_raw["drawNumberSize"][:6]]
    p_nums_draw = [fmt_ball(n) for n in (power_raw.get("drawNumberAppear") or power_raw["drawNumberSize"])[:6]]
    l_nums_sort = [fmt_ball(n) for n in lotto_raw["drawNumberSize"][:6]]
    l_nums_draw = [fmt_ball(n) for n in (lotto_raw.get("drawNumberAppear") or lotto_raw["drawNumberSize"])[:6]]
    s3_nums = [fmt_digit(n) for n in star3_raw["drawNumberAppear"][:3]]
    s4_nums = [fmt_digit(n) for n in star4_raw["drawNumberAppear"][:4]]
    d539_nums_sort = [fmt_ball(n) for n in d539_raw["drawNumberSize"][:5]]
    d539_nums_draw = [fmt_ball(n) for n in (d539_raw.get("drawNumberAppear") or d539_raw["drawNumberSize"])[:5]]

    p_assign = power_raw.get("super638JackpotAssign") or {}
    l_assign = lotto_raw.get("jackpotAssign") or {}

    p_jp_total = int(p_assign.get("prize") or 0) + int(p_assign.get("lastPrize") or 0)
    l_jp_total = int(l_assign.get("prize") or 0) + int(l_assign.get("lastPrize") or 0)
    p_jp_display = apply_guarantee_floor("power", p_jp_total)
    l_jp_display = apply_guarantee_floor("lotto", l_jp_total)

    p_period = str(power_raw["period"])
    l_period = str(lotto_raw["period"])
    s3_period = str(star3_raw["period"])
    s4_period = str(star4_raw["period"])
    d539_period = str(d539_raw["period"])

    return {
        "meta": build_meta("ok", now_dt=datetime.now(TZ_TW), last_error=""),
        "updated_at": datetime.now(TZ_TW).isoformat(),
        "source": "Taiwan Lottery Official API (TLCAPIWeB)",
        "jackpots": {
            "power": split_jackpot(p_jp_display),
            "lotto": split_jackpot(l_jp_display),
        },
        "jackpot_alerts": {
            "power": evaluate_jackpot("power", p_jp_total),
            "lotto": evaluate_jackpot("lotto", l_jp_total),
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


def run_provisional_sync(now_dt: datetime = None) -> int:
    dt = (now_dt or datetime.now(TZ_TW)).astimezone(TZ_TW)
    today_str = dt.strftime("%Y-%m-%d")
    now_iso = dt.isoformat()
    sched_games = scheduled_games_for_date(dt)
    existing = load_existing()
    draws = dict(existing.get("draws") or {})

    auzo_data = {}
    pilio_data = {}
    errors = []
    try:
        auzo_data = parse_auzo_html(fetch_html(AUZO_URL))
    except Exception as exc:
        errors.append(f"auzo: {exc}")
    try:
        pilio_data = parse_pilio_html(fetch_html(PILIO_URL))
    except Exception as exc:
        errors.append(f"pilio: {exc}")

    if not auzo_data and not pilio_data:
        msg = "雙第三方過渡來源皆無法連線，暫時保留現有資料。"
        atomic_write_json(STATUS_PATH, {
            "ok": False,
            "stage": "provisional",
            "checked_at": now_iso,
            "last_success_at": existing.get("updated_at", ""),
            "message": msg,
            "raw_error": "; ".join(errors),
            "has_cache": bool(existing),
        })
        write_log(f"ERR provisional both failed | {'; '.join(errors)}")
        return 1

    updated_games = []
    conflict_games = []
    for gk in sched_games:
        rec = reconcile_provisional_game(
            gk,
            today_str,
            auzo_rec=auzo_data.get(gk),
            pilio_rec=pilio_data.get(gk),
            existing_rec=draws.get(gk),
        )
        if rec:
            draws[gk] = rec
            updated_games.append(f"{gk}:{rec['status']}")
            if rec.get("status") == "conflict":
                conflict_games.append(gk)

    if updated_games:
        out = dict(existing)
        out["updated_at"] = now_iso
        out["meta"] = build_meta("ok" if not errors else "stale_cache", now_dt=dt, last_error="; ".join(errors))
        if auzo_data and pilio_data and not errors:
            out["source"] = "Provisional dual-poll (auzo.tw + pilio.idv.tw)"
        elif pilio_data and not auzo_data:
            out["source"] = "Provisional single-source (pilio.idv.tw; auzo unavailable)"
        elif auzo_data and not pilio_data:
            out["source"] = "Provisional single-source (auzo.tw; pilio unavailable)"
        else:
            out["source"] = "Provisional poll (partial source error)"
        out["draws"] = draws
        atomic_write_json(DEST_PATH, out)

    status_msg = (
        f"過渡輪詢完成：{', '.join(updated_games)}"
        if updated_games
        else f"過渡輪詢完成：今日（{today_str}）尚未開出新號碼。"
    )
    if errors:
        status_msg += "（部分來源連線異常，已由可用來源暫代）"
    if conflict_games:
        status_msg += f"（⚠️ 衝突待確認：{', '.join(conflict_games)}，已標記 ? 並暫停自動對獎）"

    atomic_write_json(STATUS_PATH, {
        "ok": True,
        "partial_error": bool(errors),
        "stage": "provisional",
        "checked_at": now_iso,
        "last_success_at": now_iso if updated_games else existing.get("updated_at", ""),
        "message": status_msg,
        "raw_error": "; ".join(errors),
        "source_errors": errors,
        "has_cache": True,
        "conflict_games": conflict_games,
        "auto_check_paused": bool(conflict_games),
        "games": updated_games,
    })
    write_log(f"OK provisional | {' '.join(updated_games) or 'no_new_draw'}")
    return 0


def run_official_sync(now_dt: datetime = None) -> int:
    now_iso = (now_dt or datetime.now(TZ_TW)).astimezone(TZ_TW).isoformat()
    existing = load_existing()
    try:
        data = fetch_official_payload()
        resolutions = merge_official_overwrite(existing, data)
        atomic_write_json(DEST_PATH, data)

        msg = "台彩官方連線正常，已同步最新開獎資料。"
        if resolutions:
            names = ",".join(r["game"] for r in resolutions)
            msg += f"（已由官方覆寫先前衝突彩種：{names}）"

        atomic_write_json(
            STATUS_PATH,
            {
                "ok": True,
                "stage": "official",
                "checked_at": now_iso,
                "last_success_at": data["updated_at"],
                "message": msg,
                "raw_error": "",
                "has_cache": True,
                "conflict_games": [],
                "auto_check_paused": False,
                "overwritten_conflicts": len(resolutions),
            },
        )

        alerts = data.get("jackpot_alerts") or {}
        warn_tags = [
            f"{k}:{v['status']}"
            for k, v in alerts.items()
            if isinstance(v, dict) and v.get("status") not in ("ok", None)
        ]
        warn_suffix = f" | WARN={','.join(warn_tags)}" if warn_tags else ""
        conflict_suffix = f" | OVERWROTE_CONFLICTS={len(resolutions)}" if resolutions else ""
        write_log(
            f"OK official synced | power={data['draws']['power']['period']} "
            f"lotto={data['draws']['lotto']['period']} "
            f"daily539={data['draws']['daily539']['period']}{warn_suffix}{conflict_suffix}"
        )
        return 0
    except Exception as exc:
        has_cache = bool(existing and isinstance(existing.get("draws"), dict) and existing.get("draws"))
        tag = "已保留上一筆正確資料" if has_cache else "尚無可用快取資料"
        friendly = friendly_error_message(exc)
        # Atomic Guard：失敗時絕不覆寫有效號碼，僅更新 meta.source_status / last_error / local_synced_at
        if has_cache:
            guarded = dict(existing)
            prev_meta = dict(guarded.get("meta") or {})
            guarded["meta"] = build_meta(
                "stale_cache",
                now_dt=now_dt or datetime.now(TZ_TW),
                last_error=str(exc),
                generated_at=prev_meta.get("generated_at") or guarded.get("updated_at", ""),
            )
            atomic_write_json(DEST_PATH, guarded)
        atomic_write_json(
            STATUS_PATH,
            {
                "ok": False,
                "stage": "official",
                "source_status": "stale_cache" if has_cache else "fallback",
                "checked_at": now_iso,
                "last_success_at": existing.get("updated_at", ""),
                "message": friendly,
                "raw_error": str(exc),
                "has_cache": has_cache,
            },
        )
        write_log(f"ERR {friendly} ({tag}) | raw: {exc}")
        return 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="台彩開獎看板雙階段資料同步與比對程式")
    parser.add_argument(
        "--mode",
        choices=("auto", "official", "provisional", "status"),
        default="auto",
        help="執行模式：auto（依台北時間自動切換）、official、provisional、status",
    )
    parser.add_argument("--daemon", action="store_true", help="常駐迴圈模式，依排程間隔自動輪詢")
    args = parser.parse_args(argv)

    if args.mode == "status":
        print(json.dumps(determine_schedule_stage(), ensure_ascii=False, indent=2))
        return 0

    def run_once() -> int:
        now_dt = datetime.now(TZ_TW)
        if args.mode == "official":
            return run_official_sync(now_dt)
        if args.mode == "provisional":
            return run_provisional_sync(now_dt)
        stage_info = determine_schedule_stage(now_dt)
        if stage_info["stage"] in ("provisional_fast", "provisional_slow") and stage_info["scheduled_games"]:
            return run_provisional_sync(now_dt)
        return run_official_sync(now_dt)

    if not args.daemon:
        return run_once()

    write_log(f"INFO daemon started (mode={args.mode})")
    while True:
        run_once()
        stage_info = determine_schedule_stage()
        sleep_sec = max(30, int(stage_info["interval_sec"]))
        time.sleep(sleep_sec)


if __name__ == "__main__":
    sys.exit(main())
