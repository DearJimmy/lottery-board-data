import base64
import hashlib
import hmac
import json
import os
import platform
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
RULES_PATH = os.path.join(BASE_DIR, "rules.json")
THEMES_PATH = os.path.join(BASE_DIR, "themes.json")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOTTERY_PATH = os.path.join(BASE_DIR, "lottery.json")
STATUS_PATH = os.path.join(BASE_DIR, "sync_status.json")
LOG_PATH = os.path.join(BASE_DIR, "sync.log")
AUDIT_PATH = os.path.join(BASE_DIR, "audit.log")
SYNC_SCRIPT = os.path.join(BASE_DIR, "sync_lottery.py")
try:
    import updater as _updater
except Exception:
    _updater = None

_UPDATE_STATE = {
    "last_check_at": "",
    "update_available": False,
    "backend_update_available": False,
    "remote_version": "",
    "min_backend_version": "",
    "changed_files": [],
    "changed_backend_files": [],
    "signature_verified": False,
    "signature_status": "",
    "last_error": "",
    "last_message": "",
}
_UPDATE_LOCK = threading.Lock()
_ALERT_LOCK = threading.Lock()
_ALERT_STATE = {"consecutive_failures": 0, "last_sent_at": "", "last_error": ""}


def _build_ssl_context(base_dir: str = BASE_DIR):
    ca_file = os.environ.get("SSL_CERT_FILE", "").strip()
    local_ca = os.path.join(base_dir, "runtime", "cacert.pem")
    eff_ca = ca_file if (ca_file and os.path.isfile(ca_file)) else (local_ca if os.path.isfile(local_ca) else "")
    if eff_ca:
        try:
            return ssl.create_default_context(cafile=eff_ca)
        except Exception:
            pass
    return None


def _mask_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "***")


_ALERT_EVENT_TITLES = {
    "test": "🧪 測試通知",
    "sync_failed": "⚠️ 系統同步異常",
    "sync_recovered": "✅ 系統已恢復正常",
    "draw_provisional_updated": "🎯 開獎快報更新（過渡來源）",
    "draw_provisional_conflict": "⚠️ 開獎過渡來源衝突（含 ?）",
    "draw_official_confirmed": "✅ 台彩官方正式開獎已確認",
    "draw_official_overwrite": "🔄 官方正式開獎已覆寫修正",
    "hot_update_ok": "🔄 看板已自動熱更新",
    "hot_update_fail": "⚠️ 自動熱更新失敗",
}

_GAME_LABELS = {
    "power": "威力彩",
    "lotto": "大樂透",
    "daily539": "今彩539",
    "star3": "三星彩",
    "star4": "四星彩",
}

_SOURCE_LABELS = {
    "official": "台彩官方 API (TLCAPIWeB)",
    "auzo+pilio": "auzo.tw + pilio.idv.tw 雙來源共識",
    "auzo": "auzo.tw（單源暫定）",
    "pilio": "pilio.idv.tw（單源暫定）",
    "auzo+pilio(conflict)": "auzo.tw + pilio.idv.tw（衝突含 ?）",
}


def _format_alert_timestamp(raw_ts: str) -> str:
    s = str(raw_ts or "").strip()
    if not s:
        return ""
    if "T" in s:
        date_part, rest = s.split("T", 1)
        time_part = rest.split(".", 1)[0].split("+", 1)[0].split("Z", 1)[0]
        return f"{date_part} {time_part}"
    return s


def _format_telegram_text(payload: dict) -> str:
    raw_event = str(payload.get("event") or "alert").strip()
    event_title = _ALERT_EVENT_TITLES.get(raw_event, raw_event)
    lines = [
        f"【台彩開獎看板】{event_title}",
    ]
    if payload.get("message"):
        lines.append(f"訊息：{payload.get('message')}")
    if payload.get("details"):
        lines.append(f"詳情：{payload.get('details')}")
    return "\n".join(lines)


def _post_webhook_json(url: str, payload: dict, timeout: int = 6) -> tuple:
    # Auto-adapt Telegram sendMessage URL if chat_id is supplied in query string
    send_url = url
    send_payload = payload
    lower = url.lower()
    if "api.telegram.org/bot" in lower and "/sendmessage" in lower and "chat_id=" in lower:
        parts = urllib.parse.urlsplit(url)
        qs = urllib.parse.parse_qs(parts.query)
        chat_ids = qs.pop("chat_id", [])
        if chat_ids:
            new_query = urllib.parse.urlencode(qs, doseq=True)
            send_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
            send_payload = {
                "chat_id": chat_ids[0],
                "text": _format_telegram_text(payload),
            }
    data = json.dumps(send_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        send_url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "LotteryBoard-Alert/1.0"},
    )
    ctx = _build_ssl_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")[:200]


def _send_telegram_message(bot_token: str, chat_id: str, payload: dict, timeout: int = 6) -> tuple:
    token = str(bot_token or "").strip()
    cid = str(chat_id or "").strip()
    if not token or not cid:
        raise ValueError("Telegram Bot Token 與 Chat ID 皆為必填")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    tg_payload = {"chat_id": cid, "text": _format_telegram_text(payload)}
    try:
        return _post_webhook_json(url, tg_payload, timeout=timeout)
    except Exception as exc:
        raise RuntimeError(_mask_secret(str(exc), token)) from None


def send_alert_webhook(event: str, message: str, details: str = "", base_dir: str = BASE_DIR, force: bool = False, async_send: bool = True) -> dict:
    """Send optional store alert via Telegram Bot and/or JSON webhook (Slack/Discord/Relay)."""
    cfg = read_json(os.path.join(base_dir, "config.json"), {})
    if not isinstance(cfg, dict):
        cfg = {}
    alerts = cfg.get("alerts") or {}
    enabled = bool(alerts.get("enabled", False))
    url = str(alerts.get("webhook_url") or "").strip()
    tg_token = str(alerts.get("telegram_bot_token") or "").strip()
    tg_chat_id = str(alerts.get("telegram_chat_id") or "").strip()
    has_tg = bool(tg_token and tg_chat_id)
    has_webhook = bool(url)
    if not force and (not enabled or (not has_webhook and not has_tg)):
        return {"ok": False, "skipped": True, "reason": "webhook disabled or empty"}
    if not has_webhook and not has_tg:
        return {"ok": False, "skipped": False, "error": "尚未設定通知 Webhook 網址或 Telegram Bot Token／Chat ID"}
    if has_webhook and not url.lower().startswith(("http://", "https://")):
        return {"ok": False, "skipped": False, "error": "Webhook 網址必須以 http:// 或 https:// 開頭"}
    rules = load_rules(base_dir)
    tz = get_tz(rules)
    store_code = str(cfg.get("store_code") or "store-01")
    store_name = str(cfg.get("store_name") or "")
    payload = {
        "event": event,
        "store_code": store_code,
        "store_name": store_name,
        "version": str(rules.get("version") or ""),
        "message": str(message or ""),
        "details": str(details or "")[:1000],
        "timestamp": datetime.now(tz).isoformat(),
    }

    def _do_send():
        errors = []
        statuses = {}
        if has_tg:
            try:
                code, _ = _send_telegram_message(tg_token, tg_chat_id, payload, timeout=6)
                statuses["telegram"] = code
                if not (200 <= code < 300):
                    errors.append(f"Telegram HTTP {code}")
            except Exception as exc:
                errors.append(f"Telegram：{exc}")
        if has_webhook:
            try:
                code, _ = _post_webhook_json(url, payload, timeout=6)
                statuses["webhook"] = code
                if not (200 <= code < 300):
                    errors.append(f"Webhook HTTP {code}")
            except Exception as exc:
                errors.append(f"Webhook：{exc}")
        ok = bool(statuses) and any(200 <= c < 300 for c in statuses.values()) and len(errors) < (int(has_tg) + int(has_webhook))
        err_msg = "；".join(errors)
        with _ALERT_LOCK:
            if ok:
                _ALERT_STATE["last_sent_at"] = payload["timestamp"]
            _ALERT_STATE["last_error"] = err_msg
        if ok:
            return {"ok": True, "statuses": statuses, "message": "異常通知已送出" + (f"（部分失敗：{err_msg}）" if err_msg else ""), "payload": payload}
        return {"ok": False, "error": err_msg or "通知發送失敗", "statuses": statuses, "payload": payload}

    if async_send:
        t = threading.Thread(target=_do_send, daemon=True)
        t.start()
        return {"ok": True, "queued": True, "payload": payload}
    return _do_send()


def record_sync_outcome_for_alert(ok: bool, message: str, raw_error: str = "", base_dir: str = BASE_DIR) -> dict:
    cfg = read_json(os.path.join(base_dir, "config.json"), {})
    alerts = (cfg.get("alerts") if isinstance(cfg, dict) else {}) or {}
    threshold = max(1, int(alerts.get("fail_threshold", 3) or 3))
    with _ALERT_LOCK:
        if ok:
            prev = _ALERT_STATE["consecutive_failures"]
            _ALERT_STATE["consecutive_failures"] = 0
            if prev >= threshold:
                return send_alert_webhook("sync_recovered", f"同步已恢復正常：{message}", base_dir=base_dir)
            return {"ok": True, "skipped": True}
        _ALERT_STATE["consecutive_failures"] += 1
        cnt = _ALERT_STATE["consecutive_failures"]
    if cnt == threshold or (cnt > threshold and cnt % threshold == 0):
        return send_alert_webhook(
            "sync_failed",
            f"連續 {cnt} 次同步失敗：{message}",
            details=raw_error,
            base_dir=base_dir,
        )
    return {"ok": True, "skipped": True, "consecutive_failures": cnt}


def snapshot_lottery_draws(lottery_data: dict) -> dict:
    """Capture minimal comparable snapshot of each game draw in lottery.json."""
    draws = (lottery_data or {}).get("draws") if isinstance(lottery_data, dict) else {}
    if not isinstance(draws, dict):
        return {}
    snap = {}
    for gk, rec in draws.items():
        if not isinstance(rec, dict):
            continue
        nums = rec.get("numbers_draw") if (gk in ("star3", "star4") and rec.get("numbers_draw")) else rec.get("numbers")
        if not isinstance(nums, list):
            nums = []
        snap[gk] = {
            "period": str(rec.get("period") or ""),
            "date": str(rec.get("date") or ""),
            "numbers": [str(x) for x in nums],
            "special": str(rec.get("special") or ""),
            "status": str(rec.get("status") or ""),
            "source": str(rec.get("source") or ""),
        }
    return snap


def detect_draw_changes(before_snap: dict, after_snap: dict) -> list:
    """Return list of meaningful draw updates to avoid spamming unchanged polling cycles."""
    changes = []
    if not isinstance(after_snap, dict):
        return changes
    before_snap = before_snap if isinstance(before_snap, dict) else {}
    for gk, after in after_snap.items():
        before = before_snap.get(gk)
        if before == after:
            continue
        if not after.get("numbers"):
            continue
        b_status = str(before.get("status") or "") if isinstance(before, dict) else ""
        a_status = str(after.get("status") or "")
        same_draw = isinstance(before, dict) and (
            (after.get("period") and before.get("period") == after.get("period"))
            or (after.get("date") and before.get("date") == after.get("date"))
        )
        nums_changed = (not isinstance(before, dict)) or (
            before.get("numbers") != after.get("numbers")
            or before.get("special") != after.get("special")
        )
        has_q = ("?" in after.get("numbers", [])) or (after.get("special") == "?")
        if a_status == "official":
            was_provisional = b_status in ("provisional", "provisional_single", "provisional_tiebreak", "conflict")
            if same_draw and was_provisional and (nums_changed or b_status == "conflict"):
                event_type = "draw_official_overwrite"
            else:
                event_type = "draw_official_confirmed"
        elif a_status == "conflict" or has_q:
            event_type = "draw_provisional_conflict"
        else:
            event_type = "draw_provisional_updated"
        changes.append({
            "game": gk,
            "event_type": event_type,
            "before": before,
            "after": after,
        })
    return changes


def _format_draw_numbers(rec: dict) -> str:
    nums = " ".join(rec.get("numbers") or [])
    sp = str(rec.get("special") or "").strip()
    return f"{nums}｜特別號 {sp}" if sp else nums


def format_draw_change_summary(changes: list) -> tuple:
    """Return (event_type, message, details) consolidating all changed games into one message."""
    priority = [
        "draw_official_overwrite",
        "draw_provisional_conflict",
        "draw_official_confirmed",
        "draw_provisional_updated",
    ]
    event_types = {c.get("event_type") for c in changes}
    top_event = next((e for e in priority if e in event_types), "draw_provisional_updated")
    game_names = [_GAME_LABELS.get(c["game"], c["game"]) for c in changes]
    if top_event == "draw_official_overwrite":
        msg = f"官方已覆寫修正：{'、'.join(game_names)}"
    elif top_event == "draw_provisional_conflict":
        msg = f"過渡來源資料衝突待確認：{'、'.join(game_names)}"
    elif top_event == "draw_official_confirmed":
        msg = f"官方正式開獎更新：{'、'.join(game_names)}"
    else:
        msg = f"開獎快報更新：{'、'.join(game_names)}"
    detail_lines = []
    for c in changes:
        gk = c["game"]
        label = _GAME_LABELS.get(gk, gk)
        after = c["after"]
        period_str = f"第 {after['period']} 期" if after.get("period") else after.get("date", "")
        src_raw = after.get("source") or ""
        if src_raw == "official":
            line = f"• {label}（{period_str}）：{_format_draw_numbers(after)}"
        else:
            src_label = _SOURCE_LABELS.get(src_raw, src_raw or "未知來源")
            line = f"• {label}（{period_str}）：{_format_draw_numbers(after)}［{src_label}］"
        if c["event_type"] == "draw_official_overwrite" and isinstance(c.get("before"), dict):
            line += f"（原暫定：{_format_draw_numbers(c['before'])}）"
        detail_lines.append(line)
    return top_event, msg, "\n".join(detail_lines)


def notify_draw_changes(before_lottery: dict, after_lottery: dict, base_dir: str = BASE_DIR, async_send: bool = True) -> dict:
    """Compare before/after lottery.json and send a single consolidated alert if draws changed."""
    changes = detect_draw_changes(snapshot_lottery_draws(before_lottery), snapshot_lottery_draws(after_lottery))
    if not changes:
        return {"ok": True, "skipped": True, "reason": "no draw changes"}
    event_type, msg, details = format_draw_change_summary(changes)
    return send_alert_webhook(event_type, msg, details=details, base_dir=base_dir, async_send=async_send)


def is_poster_scheduled_active(sched: dict, today_str: str, store_code: str) -> bool:
    if not isinstance(sched, dict):
        return True
    start = str(sched.get("start_date") or "").strip()
    end = str(sched.get("end_date") or "").strip()
    if start and today_str < start:
        return False
    if end and today_str > end:
        return False
    stores = sched.get("stores")
    if isinstance(stores, str):
        stores = [s.strip() for s in stores.split(",") if s.strip()]
    if isinstance(stores, list) and stores:
        clean = [str(s).strip() for s in stores if str(s).strip()]
        if clean and store_code and store_code not in clean:
            return False
    return True


PIN_SCHEME = "pbkdf2_sha256"
PIN_ITERATIONS = 100_000

DEFAULT_RULES = {
    "version": "2026.12.20-r01",
    "default_host": "127.0.0.1",
    "default_port": 8088,
    "timezone_offset_hours": 8,
    "max_marquee_chars": 26,
    "max_log_lines": 500,
    "keep_log_lines": 350,
    "max_audit_lines": 1000,
    "keep_audit_lines": 700,
    "max_pin_attempts": 5,
    "pin_lockout_seconds": 60,
}

SESSION_COOKIE_NAME = "lb_admin_session"
SESSION_TTL_SECONDS = 900  # 15 分鐘閒置失效

_AUTH_LOCK = threading.Lock()
_AUTH_FAILURES = {}  # key: (base_dir, client_id) -> list[float]
_SESSIONS = {}       # token -> float (expires_at epoch)


def create_admin_session(ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _AUTH_LOCK:
        # Prune expired sessions lazily
        expired = [k for k, exp in _SESSIONS.items() if exp <= now]
        for k in expired:
            _SESSIONS.pop(k, None)
        _SESSIONS[token] = now + max(60, int(ttl_seconds))
    return token


def validate_admin_session(token: str, touch: bool = True, ttl_seconds: int = SESSION_TTL_SECONDS) -> bool:
    tok = str(token or "").strip()
    if not tok:
        return False
    now = time.time()
    with _AUTH_LOCK:
        exp = _SESSIONS.get(tok)
        if not exp or exp <= now:
            _SESSIONS.pop(tok, None)
            return False
        if touch:
            _SESSIONS[tok] = now + max(60, int(ttl_seconds))
        return True


def destroy_admin_session(token: str) -> None:
    tok = str(token or "").strip()
    if not tok:
        return
    with _AUTH_LOCK:
        _SESSIONS.pop(tok, None)


def hash_pin(pin: str) -> str:
    salt = secrets.token_hex(8)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), PIN_ITERATIONS)
    return f"{PIN_SCHEME}${salt}${dk.hex()}"


def is_hashed_pin(stored: str) -> bool:
    parts = str(stored or "").split("$")
    return len(parts) == 3 and parts[0] == PIN_SCHEME and bool(parts[1]) and bool(parts[2])


def verify_pin_secret(provided: str, stored: str) -> bool:
    expected = str(stored or "").strip()
    if not expected:
        return True
    given = str(provided or "").strip()
    if not given:
        return False
    if is_hashed_pin(expected):
        _, salt, expected_hex = expected.split("$", 2)
        dk = hashlib.pbkdf2_hmac("sha256", given.encode("utf-8"), salt.encode("utf-8"), PIN_ITERATIONS)
        return hmac.compare_digest(dk.hex(), expected_hex)
    return hmac.compare_digest(given, expected)


def _prune_failures(key: tuple, window_sec: int, now: float) -> list:
    cutoff = now - window_sec
    hits = [t for t in _AUTH_FAILURES.get(key, []) if t >= cutoff]
    if hits:
        _AUTH_FAILURES[key] = hits
    else:
        _AUTH_FAILURES.pop(key, None)
    return hits


def is_auth_locked(base_dir: str, client_id: str, rules: dict) -> tuple:
    max_attempts = int(rules.get("max_pin_attempts", 5))
    window_sec = int(rules.get("pin_lockout_seconds", 60))
    now = time.time()
    key = (os.path.abspath(base_dir), str(client_id or "local"))
    with _AUTH_LOCK:
        hits = _prune_failures(key, window_sec, now)
        if len(hits) >= max_attempts:
            retry_after = max(1, int(hits[0] + window_sec - now))
            return True, retry_after
    return False, 0


def record_auth_failure(base_dir: str, client_id: str, rules: dict) -> int:
    window_sec = int(rules.get("pin_lockout_seconds", 60))
    now = time.time()
    key = (os.path.abspath(base_dir), str(client_id or "local"))
    with _AUTH_LOCK:
        hits = _prune_failures(key, window_sec, now)
        hits.append(now)
        _AUTH_FAILURES[key] = hits
        return len(hits)


def clear_auth_failures(base_dir: str, client_id: str) -> None:
    key = (os.path.abspath(base_dir), str(client_id or "local"))
    with _AUTH_LOCK:
        _AUTH_FAILURES.pop(key, None)


def reset_auth_state() -> None:
    with _AUTH_LOCK:
        _AUTH_FAILURES.clear()
        _SESSIONS.clear()


def load_rules(base_dir: str = BASE_DIR) -> dict:
    path = os.path.join(base_dir, "rules.json")
    rules = dict(DEFAULT_RULES)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            rules.update(loaded)
    return rules


def get_tz(rules: dict) -> timezone:
    return timezone(timedelta(hours=int(rules.get("timezone_offset_hours", 8))))


def read_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def load_config_strict(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        raise ValueError(f"config.json 格式毀損，已拒絕讀取以免靜默覆蓋：{exc}")
    if not isinstance(data, dict):
        raise ValueError("config.json 最外層必須是 JSON 物件（{}）")
    return data


def read_log_tail(path: str = LOG_PATH, max_lines: int = 12) -> list:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        return lines[-max_lines:]
    except Exception:
        return []


def atomic_write_json(path: str, data: dict) -> None:
    target_dir = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(prefix="cfg_", suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def append_audit(action: str, summary: str, base_dir: str = BASE_DIR, rules: dict = None) -> None:
    r = rules or load_rules(base_dir)
    tz = get_tz(r)
    audit_path = os.path.join(base_dir, "audit.log")
    ts = datetime.now(tz).isoformat()
    ver = r.get("version", "unknown")
    line = f"{ts} | {ver} | {action} | {summary}\n"
    try:
        with open(audit_path, "a", encoding="utf-8") as f:
            f.write(line)
        max_lines = int(r.get("max_audit_lines", 1000))
        keep_lines = int(r.get("keep_audit_lines", 700))
        with open(audit_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        if len(lines) > max_lines:
            fd, tmp_path = tempfile.mkstemp(prefix="aud_", suffix=".tmp", dir=base_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines[-keep_lines:]) + "\n")
                os.replace(tmp_path, audit_path)
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
    except Exception:
        pass


def validate_config_payload(new_cfg: dict, rules: dict) -> list:
    errors = []
    max_mq = int(rules.get("max_marquee_chars", 26))
    mq = new_cfg.get("marquee")
    if isinstance(mq, dict):
        urgent_text = str(mq.get("urgent_text") or "")
        if len(urgent_text) > max_mq:
            errors.append(f"緊急插播跑馬燈超過 {max_mq} 字上限（目前 {len(urgent_text)} 字）")
        items = mq.get("items")
        if isinstance(items, list):
            for idx, item in enumerate(items, start=1):
                if isinstance(item, dict):
                    txt = str(item.get("text") or "")
                    if len(txt) > max_mq:
                        errors.append(f"第 {idx} 則跑馬燈超過 {max_mq} 字上限（目前 {len(txt)} 字）")

    themes = new_cfg.get("themes")
    if isinstance(themes, dict):
        schedules = themes.get("schedules")
        if isinstance(schedules, list):
            for idx, sch in enumerate(schedules, start=1):
                if isinstance(sch, dict):
                    txt = str(sch.get("marquee_text") or "")
                    if len(txt) > max_mq:
                        errors.append(f"第 {idx} 組節日排程的跑馬燈標語超過 {max_mq} 字上限（目前 {len(txt)} 字）")
    return errors


def apply_config_update(body: dict, base_dir: str = BASE_DIR, client_id: str = "local", authenticated: bool = False) -> tuple:
    rules = load_rules(base_dir)
    tz = get_tz(rules)
    cfg_path = os.path.join(base_dir, "config.json")

    try:
        old_cfg = load_config_strict(cfg_path)
    except ValueError as exc:
        append_audit("config_corrupt", str(exc), base_dir=base_dir, rules=rules)
        return 500, {"ok": False, "error": str(exc)}

    expected_pin = str(old_cfg.get("admin_pin") or "").strip()
    if expected_pin and not authenticated:
        locked, retry_after = is_auth_locked(base_dir, client_id, rules)
        if locked:
            append_audit("auth_locked", f"client={client_id} retry_after={retry_after}s", base_dir=base_dir, rules=rules)
            return 429, {
                "ok": False,
                "error": f"PIN 碼錯誤次數過多，請於 {retry_after} 秒後再試。",
                "retry_after": retry_after,
            }
        provided_pin = str(body.get("pin") or "").strip()
        if not provided_pin:
            return 401, {
                "ok": False,
                "error": "請先輸入管理 PIN 碼解鎖後台",
                "auth_required": True,
            }
        if not verify_pin_secret(provided_pin, expected_pin):
            fails = record_auth_failure(base_dir, client_id, rules)
            max_attempts = int(rules.get("max_pin_attempts", 5))
            append_audit("config_denied", f"PIN 驗證失敗 ({fails}/{max_attempts})", base_dir=base_dir, rules=rules)
            if fails >= max_attempts:
                _, retry_after = is_auth_locked(base_dir, client_id, rules)
                return 429, {
                    "ok": False,
                    "error": f"PIN 碼錯誤次數過多，已暫時鎖定 {retry_after} 秒。",
                    "retry_after": retry_after,
                }
            return 403, {"ok": False, "error": f"管理 PIN 碼錯誤（已連續錯誤 {fails}/{max_attempts} 次）"}
        clear_auth_failures(base_dir, client_id)

    new_cfg = body.get("config")
    if not isinstance(new_cfg, dict):
        return 400, {"ok": False, "error": "config 格式不正確"}

    base_updated_at = body.get("base_updated_at")
    current_updated_at = str(old_cfg.get("_updated_at") or "")
    if base_updated_at is not None and str(base_updated_at) != current_updated_at:
        append_audit(
            "config_conflict",
            f"base={base_updated_at} current={current_updated_at}",
            base_dir=base_dir,
            rules=rules,
        )
        return 409, {
            "ok": False,
            "error": "設定剛被另一個分頁或裝置修改，請先重新整理後再儲存（避免覆蓋對方修改）。",
            "current_updated_at": current_updated_at,
        }

    validation_errors = validate_config_payload(new_cfg, rules)
    if validation_errors:
        msg = "；".join(validation_errors)
        append_audit("config_invalid", msg, base_dir=base_dir, rules=rules)
        return 400, {"ok": False, "error": msg}

    # 保留原始未知主題值，不靜默改成預設值；PIN 一律以 pbkdf2_sha256 雜湊儲存
    clear_pin = bool(body.get("clear_pin", False))
    new_pin = str(new_cfg.get("admin_pin") or "").strip()
    if clear_pin:
        new_cfg["admin_pin"] = ""
    elif new_pin:
        new_cfg["admin_pin"] = new_pin if is_hashed_pin(new_pin) else hash_pin(new_pin)
    elif expected_pin:
        new_cfg["admin_pin"] = expected_pin if is_hashed_pin(expected_pin) else hash_pin(expected_pin)
    else:
        new_cfg["admin_pin"] = ""

    new_cfg.pop("_has_pin", None)
    new_cfg["_updated_at"] = datetime.now(tz).isoformat()
    atomic_write_json(cfg_path, new_cfg)

    ov = new_cfg.get("overrides") or {}
    manual_jp = [k for k, v in (ov.get("jackpots") or {}).items() if isinstance(v, dict) and v.get("manual")]
    manual_dr = [k for k, v in (ov.get("draws") or {}).items() if isinstance(v, dict) and v.get("manual")]
    theme_mode = (new_cfg.get("themes") or {}).get("mode", "")
    manual_theme = (new_cfg.get("themes") or {}).get("manual_theme", "")
    append_audit(
        "config_save",
        f"theme_mode={theme_mode} manual_theme={manual_theme} manual_jp={manual_jp} manual_dr={manual_dr}",
        base_dir=base_dir,
        rules=rules,
    )
    return 200, {
        "ok": True,
        "message": "設定已儲存並套用至前台看板",
        "has_pin": bool(new_cfg["admin_pin"]),
        "updated_at": new_cfg["_updated_at"],
    }


def safe_schedule_stage() -> dict:
    if not os.path.exists(SYNC_SCRIPT):
        return {}
    try:
        import sync_lottery as _sl
        return _sl.determine_schedule_stage()
    except Exception:
        return {}


def read_sync_status() -> dict:
    lottery = read_json(LOTTERY_PATH, {})
    status = read_json(STATUS_PATH, {})
    if isinstance(status, dict) and status:
        return status
    updated = lottery.get("updated_at", "")
    return {
        "ok": bool(updated),
        "checked_at": updated,
        "last_success_at": updated,
        "message": "台彩官方連線正常。" if updated else "尚未執行同步，請按「立即抓取官方資料」。",
        "raw_error": "",
        "has_cache": bool(lottery),
    }


class BoardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        path_only = (self.path or "").split("?", 1)[0]
        if path_only.endswith((".json", ".html", "sw.js")) or path_only in ("/", ""):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        super().end_headers()

    def _client_id(self) -> str:
        return self.client_address[0] if self.client_address else "local"

    def _get_session_token(self) -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith(f"{SESSION_COOKIE_NAME}="):
                return part.split("=", 1)[1].strip()
        return ""

    def _has_valid_session(self) -> bool:
        return validate_admin_session(self._get_session_token(), touch=True)

    def _send_json(self, code: int, payload: dict, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for hk, hv in extra_headers:
                self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(body)

    def _read_body_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw)

    def _check_pin(self, provided_pin: str, rules: dict) -> tuple:
        try:
            cfg = load_config_strict(CONFIG_PATH)
        except ValueError as exc:
            return 500, {"ok": False, "error": str(exc)}
        expected = str(cfg.get("admin_pin") or "").strip()
        if not expected:
            return 200, {"ok": True}
        if self._has_valid_session():
            return 200, {"ok": True}
        cid = self._client_id()
        locked, retry_after = is_auth_locked(BASE_DIR, cid, rules)
        if locked:
            return 429, {
                "ok": False,
                "error": f"PIN 碼錯誤次數過多，請於 {retry_after} 秒後再試。",
                "retry_after": retry_after,
            }
        if not str(provided_pin or "").strip():
            return 401, {
                "ok": False,
                "error": "請先輸入管理 PIN 碼解鎖後台",
                "auth_required": True,
            }
        if not verify_pin_secret(provided_pin, expected):
            fails = record_auth_failure(BASE_DIR, cid, rules)
            max_attempts = int(rules.get("max_pin_attempts", 5))
            if fails >= max_attempts:
                _, retry_after = is_auth_locked(BASE_DIR, cid, rules)
                return 429, {
                    "ok": False,
                    "error": f"PIN 碼錯誤次數過多，已暫時鎖定 {retry_after} 秒。",
                    "retry_after": retry_after,
                }
            return 403, {"ok": False, "error": f"管理 PIN 碼錯誤（已連續錯誤 {fails}/{max_attempts} 次）"}
        clear_auth_failures(BASE_DIR, cid)
        return 200, {"ok": True}

    def do_GET(self):
        path_only = (self.path or "").split("?", 1)[0]
        if path_only == "/api/auth/status":
            rules = load_rules()
            try:
                cfg = load_config_strict(CONFIG_PATH)
            except ValueError as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
                return
            has_pin = bool(str(cfg.get("admin_pin") or "").strip())
            authenticated = (not has_pin) or self._has_valid_session()
            locked, retry_after = is_auth_locked(BASE_DIR, self._client_id(), rules) if has_pin else (False, 0)
            self._send_json(200, {
                "ok": True,
                "has_pin": has_pin,
                "authenticated": authenticated,
                "locked": locked,
                "retry_after": retry_after,
                "session_ttl_seconds": SESSION_TTL_SECONDS,
            })
            return
        if path_only == "/api/diagnostics":
            rules = load_rules()
            tz = get_tz(rules)
            cfg_diag = read_json(CONFIG_PATH, {})
            ca_file = os.environ.get("SSL_CERT_FILE", "").strip()
            local_ca = os.path.join(BASE_DIR, "runtime", "cacert.pem")
            eff_ca = ca_file if (ca_file and os.path.isfile(ca_file)) else (local_ca if os.path.isfile(local_ca) else "")
            self._send_json(
                200,
                {
                    "ok": True,
                    "store_code": str(cfg_diag.get("store_code") or "") if isinstance(cfg_diag, dict) else "",
                    "store_name": str(cfg_diag.get("store_name") or "") if isinstance(cfg_diag, dict) else "",
                    "version": rules.get("version", ""),
                    "server_time": datetime.now(tz).isoformat(),
                    "os": f"{platform.system()} {platform.release()}",
                    "arch": platform.machine(),
                    "python_version": platform.python_version(),
                    "python_executable": sys.executable,
                    "base_dir": BASE_DIR,
                    "ssl_ca_path": eff_ca,
                    "ssl_ca_exists": bool(eff_ca),
                    "sync_status": read_sync_status(),
                    "schedule_stage": safe_schedule_stage(),
                    "log_tail": read_log_tail(LOG_PATH, 15),
                    "audit_tail": read_log_tail(AUDIT_PATH, 10),
                },
            )
            return
        if path_only == "/api/health":
            rules = load_rules()
            tz = get_tz(rules)
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": rules.get("version"),
                    "server_time": datetime.now(tz).isoformat(),
                },
            )
            return
        if path_only == "/api/posters":
            posters_dir = os.path.join(BASE_DIR, "posters")
            exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
            disk_files = []
            if os.path.isdir(posters_dir):
                for name in sorted(os.listdir(posters_dir)):
                    if name.startswith("."):
                        continue
                    _, ext = os.path.splitext(name)
                    if ext.lower() in exts and os.path.isfile(os.path.join(posters_dir, name)):
                        disk_files.append(name)
            meta = read_json(os.path.join(posters_dir, "banners_meta.json"), {})
            meta_map = {}
            if isinstance(meta, dict):
                for mi in meta.get("items", []) or []:
                    if isinstance(mi, dict) and mi.get("file"):
                        meta_map[mi["file"]] = mi
            rules_p = load_rules()
            today_tw = datetime.now(get_tz(rules_p)).strftime("%Y-%m-%d")
            cfg_p = read_json(CONFIG_PATH, {})
            cur_store = str(cfg_p.get("store_code") or "") if isinstance(cfg_p, dict) else ""
            ui_cfg = read_json(os.path.join(posters_dir, "posters_ui.json"), {})
            order_list = list(ui_cfg.get("order") or []) if isinstance(ui_cfg, dict) else []
            disabled_set = set(ui_cfg.get("disabled") or []) if isinstance(ui_cfg, dict) else set()
            schedules_map = ui_cfg.get("schedules") if (isinstance(ui_cfg, dict) and isinstance(ui_cfg.get("schedules"), dict)) else {}
            ordered_files = [n for n in order_list if n in disk_files]
            for n in disk_files:
                if n not in ordered_files:
                    ordered_files.append(n)
            all_items = []
            enabled_urls = []
            for n in ordered_files:
                fp = os.path.join(posters_dir, n)
                enabled = n not in disabled_set
                sched = schedules_map.get(n) if isinstance(schedules_map.get(n), dict) else {}
                s_date = str(sched.get("start_date") or "").strip()
                e_date = str(sched.get("end_date") or "").strip()
                s_stores = sched.get("stores") or []
                if isinstance(s_stores, str):
                    s_stores = [x.strip() for x in s_stores.split(",") if x.strip()]
                sched_active = is_poster_scheduled_active({"start_date": s_date, "end_date": e_date, "stores": s_stores}, today_tw, cur_store)
                mi = meta_map.get(n) or {}
                url = f"/posters/{n}"
                if enabled and sched_active:
                    enabled_urls.append(url)
                all_items.append({
                    "file": n,
                    "url": url,
                    "source": "official" if n.startswith("official_") else "custom",
                    "title": str(mi.get("title") or n),
                    "enabled": enabled,
                    "scheduled_active": sched_active,
                    "start_date": s_date,
                    "end_date": e_date,
                    "stores": s_stores,
                    "bytes": os.path.getsize(fp),
                })
            self._send_json(200, {
                "ok": True,
                "posters": enabled_urls,
                "all_items": all_items,
                "count": len(enabled_urls),
                "total_count": len(all_items),
                "updated_at": meta.get("updated_at", "") if isinstance(meta, dict) else "",
                "meta_items": meta.get("items", []) if isinstance(meta, dict) else [],
            })
            return
        if path_only == "/api/update/status":
            rules = load_rules()
            cfg = read_json(CONFIG_PATH, {})
            upd_cfg = (cfg.get("auto_update") if isinstance(cfg, dict) else {}) or {}
            with _UPDATE_LOCK:
                st = dict(_UPDATE_STATE)
            st.update({
                "ok": True,
                "local_version": rules.get("version", ""),
                "enabled": bool(upd_cfg.get("enabled", False)),
                "auto_apply": bool(upd_cfg.get("auto_apply", False)),
                "channel": "canary" if str(upd_cfg.get("channel") or "").lower() == "canary" else "stable",
                "manifest_url": str(upd_cfg.get("manifest_url") or ""),
                "check_interval_sec": int(upd_cfg.get("check_interval_sec", 3600) or 3600),
                "can_rollback": _updater.can_rollback(BASE_DIR) if _updater else False,
            })
            self._send_json(200, st)
            return
        if path_only == "/api/config/export":
            try:
                cfg = load_config_strict(CONFIG_PATH)
            except ValueError as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
                return
            safe_cfg = dict(cfg)
            safe_cfg.pop("admin_pin", None)
            safe_cfg.pop("_has_pin", None)
            self._send_json(200, safe_cfg)
            return
        if path_only == "/api/state":
            rules = load_rules()
            tz = get_tz(rules)
            try:
                cfg = load_config_strict(CONFIG_PATH)
            except ValueError as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
                return
            safe_cfg = dict(cfg)
            has_pin = bool(str(cfg.get("admin_pin") or "").strip())
            safe_cfg["admin_pin"] = ""
            safe_cfg["_has_pin"] = has_pin
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": rules.get("version"),
                    "rules": {
                        "max_marquee_chars": rules.get("max_marquee_chars", 26),
                        "jackpot_warn_min": rules.get("jackpot_warn_min", {}),
                        "games": rules.get("games", []),
                    },
                    "server_time": datetime.now(tz).isoformat(),
                    "lottery": read_json(LOTTERY_PATH, {}),
                    "sync_status": read_sync_status(),
                    "schedule_stage": (
                        safe_schedule_stage()
                    ),
                    "config": safe_cfg,
                    "log_tail": read_log_tail(LOG_PATH, 12),
                    "audit_tail": read_log_tail(AUDIT_PATH, 10),
                },
            )
            return
        super().do_GET()

    def do_POST(self):
        path_only = (self.path or "").split("?", 1)[0]

        if path_only == "/api/auth/verify_pin":
            rules = load_rules()
            try:
                body = self._read_body_json()
                cfg = load_config_strict(CONFIG_PATH)
            except ValueError as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"請求格式錯誤：{exc}"})
                return
            expected = str(cfg.get("admin_pin") or "").strip()
            if not expected:
                self._send_json(200, {"ok": True, "has_pin": False, "authenticated": True})
                return
            cid = self._client_id()
            locked, retry_after = is_auth_locked(BASE_DIR, cid, rules)
            if locked:
                self._send_json(429, {
                    "ok": False,
                    "error": f"PIN 碼錯誤次數過多，請於 {retry_after} 秒後再試。",
                    "retry_after": retry_after,
                })
                return
            provided_pin = str(body.get("pin") or "").strip()
            if not verify_pin_secret(provided_pin, expected):
                fails = record_auth_failure(BASE_DIR, cid, rules)
                max_attempts = int(rules.get("max_pin_attempts", 5))
                append_audit("auth_verify_denied", f"client={cid} ({fails}/{max_attempts})", base_dir=BASE_DIR, rules=rules)
                if fails >= max_attempts:
                    _, retry_after = is_auth_locked(BASE_DIR, cid, rules)
                    self._send_json(429, {
                        "ok": False,
                        "error": f"PIN 碼錯誤次數過多，已暫時鎖定 {retry_after} 秒。",
                        "retry_after": retry_after,
                    })
                    return
                self._send_json(403, {
                    "ok": False,
                    "error": f"管理 PIN 碼錯誤（已連續錯誤 {fails}/{max_attempts} 次）",
                    "attempts_used": fails,
                    "max_attempts": max_attempts,
                })
                return
            clear_auth_failures(BASE_DIR, cid)
            tok = create_admin_session(SESSION_TTL_SECONDS)
            cookie = f"{SESSION_COOKIE_NAME}={tok}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_TTL_SECONDS}"
            append_audit("auth_verify_ok", f"client={cid}", base_dir=BASE_DIR, rules=rules)
            self._send_json(
                200,
                {"ok": True, "has_pin": True, "authenticated": True, "session_ttl_seconds": SESSION_TTL_SECONDS},
                extra_headers=[("Set-Cookie", cookie)],
            )
            return

        if path_only == "/api/auth/logout":
            tok = self._get_session_token()
            destroy_admin_session(tok)
            cookie = f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
            self._send_json(
                200,
                {"ok": True, "authenticated": False},
                extra_headers=[("Set-Cookie", cookie)],
            )
            return

        if path_only == "/api/posters/sync":
            rules = load_rules()
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                import sync_banners as _sb
                res = _sb.sync_official_banners()
                append_audit(
                    "banners_sync_ok" if res.get("ok") else "banners_sync_fail",
                    res.get("message", ""),
                    base_dir=BASE_DIR,
                    rules=rules,
                )
                self._send_json(200 if res.get("ok") else 500, res)
            except Exception as exc:
                self._send_json(500, {"ok": False, "message": "官網輪播圖同步發生異常。", "raw_error": str(exc)})
            return

        if path_only == "/api/posters/upload":
            rules = load_rules()
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                raw_name = os.path.basename(str(body.get("filename") or "poster.jpg"))
                stem, ext = os.path.splitext(raw_name)
                ext = ext.lower()
                if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                    self._send_json(400, {"ok": False, "error": "僅支援 PNG / JPG / WebP / GIF 圖檔"})
                    return
                b64 = str(body.get("data_base64") or "")
                if "," in b64 and b64.startswith("data:"):
                    b64 = b64.split(",", 1)[1]
                data = base64.b64decode(b64, validate=True)
                if not data or len(data) > 8 * 1024 * 1024:
                    self._send_json(400, {"ok": False, "error": "檔案大小不可超過 8 MB"})
                    return
                if not (
                    data.startswith(b"\x89PNG\r\n\x1a\n")
                    or data.startswith(b"\xff\xd8\xff")
                    or data.startswith(b"GIF8")
                    or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
                ):
                    self._send_json(400, {"ok": False, "error": "圖檔內容驗證失敗（非有效圖片）"})
                    return
                safe_stem = "".join(ch for ch in stem if ch.isalnum() or ch in "-_")[:32] or "poster"
                stamp = datetime.now(get_tz(rules)).strftime("%Y%m%d_%H%M%S")
                fname = f"custom_{stamp}_{safe_stem}{ext}"
                posters_dir = os.path.join(BASE_DIR, "posters")
                os.makedirs(posters_dir, exist_ok=True)
                dst = os.path.join(posters_dir, fname)
                with open(dst, "wb") as f:
                    f.write(data)
                append_audit("poster_upload", f"file={fname} bytes={len(data)}", base_dir=BASE_DIR, rules=rules)
                self._send_json(200, {"ok": True, "file": fname, "url": f"/posters/{fname}", "message": f"已上傳自訂海報：{fname}"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"上傳海報失敗：{exc}"})
            return

        if path_only == "/api/posters/delete":
            rules = load_rules()
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                fname = os.path.basename(str(body.get("file") or ""))
                if not fname or fname in (".", "..") or fname.endswith(".json"):
                    self._send_json(400, {"ok": False, "error": "無效的海報檔名"})
                    return
                posters_dir = os.path.join(BASE_DIR, "posters")
                fp = os.path.join(posters_dir, fname)
                if not os.path.isfile(fp):
                    self._send_json(404, {"ok": False, "error": "找不到該海報檔案"})
                    return
                os.remove(fp)
                ui_path = os.path.join(posters_dir, "posters_ui.json")
                ui_cfg = read_json(ui_path, {}) if os.path.exists(ui_path) else {}
                if isinstance(ui_cfg, dict):
                    ui_cfg["order"] = [x for x in (ui_cfg.get("order") or []) if x != fname]
                    ui_cfg["disabled"] = [x for x in (ui_cfg.get("disabled") or []) if x != fname]
                    if isinstance(ui_cfg.get("schedules"), dict):
                        ui_cfg["schedules"].pop(fname, None)
                    atomic_write_json(ui_path, ui_cfg)
                append_audit("poster_delete", f"file={fname}", base_dir=BASE_DIR, rules=rules)
                self._send_json(200, {"ok": True, "message": f"已刪除海報：{fname}"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"刪除海報失敗：{exc}"})
            return

        if path_only == "/api/posters/order":
            rules = load_rules()
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                order_list = [os.path.basename(str(x)) for x in (body.get("order") or []) if x]
                disabled_list = [os.path.basename(str(x)) for x in (body.get("disabled") or []) if x]
                posters_dir = os.path.join(BASE_DIR, "posters")
                os.makedirs(posters_dir, exist_ok=True)
                ui_path = os.path.join(posters_dir, "posters_ui.json")
                prev_ui = read_json(ui_path, {}) if os.path.exists(ui_path) else {}
                schedules = prev_ui.get("schedules") if isinstance(prev_ui, dict) and isinstance(prev_ui.get("schedules"), dict) else {}
                if isinstance(body.get("schedules"), dict):
                    clean_sched = {}
                    for k, v in body["schedules"].items():
                        if not isinstance(v, dict):
                            continue
                        stores_raw = v.get("stores") or []
                        if isinstance(stores_raw, str):
                            stores_list = [s.strip() for s in stores_raw.split(",") if s.strip()]
                        elif isinstance(stores_raw, list):
                            stores_list = [str(s).strip() for s in stores_raw if str(s).strip()]
                        else:
                            stores_list = []
                        clean_sched[os.path.basename(str(k))] = {
                            "start_date": str(v.get("start_date") or "").strip(),
                            "end_date": str(v.get("end_date") or "").strip(),
                            "stores": stores_list,
                        }
                    schedules = clean_sched
                atomic_write_json(ui_path, {"order": order_list, "disabled": disabled_list, "schedules": schedules})
                append_audit("poster_order", f"order={len(order_list)} disabled={len(disabled_list)}", base_dir=BASE_DIR, rules=rules)
                self._send_json(200, {"ok": True, "message": "已儲存海報順序與啟用狀態"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"儲存海報順序失敗：{exc}"})
            return

        if path_only == "/api/alerts/test":
            rules = load_rules()
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                override_url = str(body.get("webhook_url") or "").strip()
                override_tg_token = str(body.get("telegram_bot_token") or "").strip()
                override_tg_chat = str(body.get("telegram_chat_id") or "").strip()
                if override_url or (override_tg_token and override_tg_chat):
                    cfg_t = read_json(CONFIG_PATH, {})
                    if not isinstance(cfg_t, dict):
                        cfg_t = {}
                    payload = {
                        "event": "test",
                        "store_code": str(cfg_t.get("store_code") or "store-01"),
                        "store_name": str(cfg_t.get("store_name") or ""),
                        "version": str(rules.get("version") or ""),
                        "message": "這是一則來自台彩開獎看板管理後台的測試通知。",
                        "timestamp": datetime.now(get_tz(rules)).isoformat(),
                    }
                    errs = []
                    sent = []
                    if override_tg_token and override_tg_chat:
                        try:
                            code, _ = _send_telegram_message(override_tg_token, override_tg_chat, payload, timeout=6)
                            if 200 <= code < 300:
                                sent.append(f"Telegram HTTP {code}")
                            else:
                                errs.append(f"Telegram HTTP {code}")
                        except Exception as exc:
                            errs.append(f"Telegram：{_mask_secret(str(exc), override_tg_token)}")
                    if override_url:
                        try:
                            code, _ = _post_webhook_json(override_url, payload, timeout=6)
                            if 200 <= code < 300:
                                sent.append(f"Webhook HTTP {code}")
                            else:
                                errs.append(f"Webhook HTTP {code}")
                        except Exception as exc:
                            errs.append(f"Webhook：{exc}")
                    ok = bool(sent)
                    msg = ("測試通知已送出（" + "、".join(sent) + "）") if ok else ("；".join(errs) or "測試通知發送失敗")
                    if ok and errs:
                        msg += "，部分失敗：" + "；".join(errs)
                    self._send_json(200 if ok else 502, {"ok": ok, "message": msg, "error": "" if ok else msg})
                    return
                res = send_alert_webhook("test", "這是一則來自台彩開獎看板管理後台的測試通知。", force=True, async_send=False)
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"測試通知發送失敗：{exc}"})
            return

        if path_only == "/api/config/import":
            try:
                body = self._read_body_json()
                body_cfg = body.get("config")
                if not isinstance(body_cfg, dict):
                    self._send_json(400, {"ok": False, "error": "匯入內容必須是有效的 JSON 物件"})
                    return
                code, payload = apply_config_update(body, base_dir=BASE_DIR, client_id=self._client_id(), authenticated=self._has_valid_session())
                if code == 200:
                    append_audit("config_import", "server-side backup restore", base_dir=BASE_DIR, rules=load_rules())
                self._send_json(code, payload)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path_only == "/api/config":
            try:
                body = self._read_body_json()
                code, payload = apply_config_update(body, base_dir=BASE_DIR, client_id=self._client_id(), authenticated=self._has_valid_session())
                self._send_json(code, payload)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path_only == "/api/sync_provisional":
            rules = load_rules()
            tz = get_tz(rules)
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return

                res = subprocess.run(
                    [sys.executable, SYNC_SCRIPT, "--mode", "provisional"],
                    cwd=BASE_DIR,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=35,
                )
                ok = res.returncode == 0
                status = read_sync_status()
                append_audit(
                    "sync_provisional_ok" if ok else "sync_provisional_fail",
                    status.get("message", ""),
                    base_dir=BASE_DIR,
                    rules=rules,
                )
                self._send_json(
                    200 if ok else 500,
                    {
                        "ok": ok,
                        "message": status.get("message")
                        or ("過渡雙輪詢完成" if ok else "雙第三方過渡來源暫時無法連線"),
                        "lottery": read_json(LOTTERY_PATH, {}),
                        "sync_status": status,
                        "schedule_stage": safe_schedule_stage(),
                        "log_tail": read_log_tail(LOG_PATH, 12),
                    },
                )
            except subprocess.TimeoutExpired:
                append_audit("sync_provisional_timeout", "subprocess timeout", base_dir=BASE_DIR, rules=rules)
                self._send_json(
                    504,
                    {
                        "ok": False,
                        "message": "過渡來源連線逾時，請稍後再試。",
                        "sync_status": read_sync_status(),
                        "log_tail": read_log_tail(LOG_PATH, 12),
                    },
                )
            except Exception as exc:
                self._send_json(
                    500,
                    {
                        "ok": False,
                        "error": str(exc),
                        "message": "過渡輪詢程式發生異常。",
                        "sync_status": read_sync_status(),
                        "log_tail": read_log_tail(LOG_PATH, 12),
                    },
                )
            return

        if path_only == "/api/sync":
            rules = load_rules()
            tz = get_tz(rules)
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return

                res = subprocess.run(
                    [sys.executable, SYNC_SCRIPT],
                    cwd=BASE_DIR,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=35,
                )
                ok = res.returncode == 0
                status = read_sync_status()
                append_audit(
                    "sync_ok" if ok else "sync_fail",
                    status.get("message", ""),
                    base_dir=BASE_DIR,
                    rules=rules,
                )
                record_sync_outcome_for_alert(ok, status.get("message", ""), status.get("raw_error", ""), base_dir=BASE_DIR)
                self._send_json(
                    200 if ok else 500,
                    {
                        "ok": ok,
                        "message": status.get("message")
                        or ("官方開獎同步成功" if ok else "無法取得台彩官方資料，請確認網路連線狀態。"),
                        "lottery": read_json(LOTTERY_PATH, {}),
                        "sync_status": status,
                        "log_tail": read_log_tail(LOG_PATH, 12),
                    },
                )
            except subprocess.TimeoutExpired:
                status = {
                    "ok": False,
                    "checked_at": datetime.now(tz).isoformat(),
                    "last_success_at": read_json(LOTTERY_PATH, {}).get("updated_at", ""),
                    "message": "連線逾時（網路較慢或暫時不穩），系統將自動重試。",
                    "raw_error": "sync subprocess timeout",
                    "has_cache": bool(read_json(LOTTERY_PATH, {})),
                }
                append_audit("sync_timeout", "subprocess timeout", base_dir=BASE_DIR, rules=rules)
                self._send_json(
                    504,
                    {
                        "ok": False,
                        "message": status["message"],
                        "sync_status": status,
                        "log_tail": read_log_tail(LOG_PATH, 12),
                    },
                )
            except Exception as exc:
                self._send_json(
                    500,
                    {
                        "ok": False,
                        "error": str(exc),
                        "message": "同步程式發生異常，請確認檔案是否完整或稍後再試。",
                        "sync_status": read_sync_status(),
                        "log_tail": read_log_tail(LOG_PATH, 12),
                    },
                )
            return

        if path_only == "/api/update/check":
            if not _updater:
                self._send_json(500, {"ok": False, "error": "updater 模組未載入"})
                return
            rules = load_rules()
            tz = get_tz(rules)
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                cfg = read_json(CONFIG_PATH, {})
                upd_cfg = (cfg.get("auto_update") if isinstance(cfg, dict) else {}) or {}
                manifest_url = str(body.get("manifest_url") or upd_cfg.get("manifest_url") or "").strip()
                res = _updater.check_update(manifest_url, base_dir=BASE_DIR)
                n_front = len(res.get("changed_files") or [])
                n_back = len(res.get("changed_backend_files") or [])
                with _UPDATE_LOCK:
                    _UPDATE_STATE["last_check_at"] = datetime.now(tz).isoformat()
                    _UPDATE_STATE["update_available"] = bool(res.get("update_available"))
                    _UPDATE_STATE["backend_update_available"] = bool(res.get("backend_update_available"))
                    _UPDATE_STATE["remote_version"] = str(res.get("remote_version") or "")
                    _UPDATE_STATE["min_backend_version"] = str(res.get("min_backend_version") or "")
                    _UPDATE_STATE["changed_files"] = list(res.get("changed_files") or [])
                    _UPDATE_STATE["changed_backend_files"] = list(res.get("changed_backend_files") or [])
                    _UPDATE_STATE["signature_verified"] = bool(res.get("signature_verified"))
                    _UPDATE_STATE["signature_status"] = str(res.get("signature_status") or "")
                    _UPDATE_STATE["last_error"] = str(res.get("error") or "")
                    if res.get("ok") and res.get("update_available"):
                        msg_parts = []
                        if n_front:
                            msg_parts.append(f"前端 {n_front} 檔")
                        if n_back:
                            msg_parts.append(f"後端 {n_back} 檔")
                        _UPDATE_STATE["last_message"] = f"發現新版本 {res.get('remote_version')}（{'、'.join(msg_parts) or '版號異動'}）"
                    else:
                        _UPDATE_STATE["last_message"] = "目前已是最新版本" if res.get("ok") else str(res.get("error") or "")
                append_audit(
                    "hot_update_check",
                    f"ok={res.get('ok')} remote={res.get('remote_version')} front={n_front} back={n_back} sig={res.get('signature_status')}",
                    base_dir=BASE_DIR,
                    rules=rules,
                )
                res_out = dict(res)
                res_out.pop("remote_manifest", None)
                self._send_json(200 if res.get("ok") else 400, res_out)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path_only == "/api/update/apply":
            if not _updater:
                self._send_json(500, {"ok": False, "error": "updater 模組未載入"})
                return
            rules = load_rules()
            tz = get_tz(rules)
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                cfg = read_json(CONFIG_PATH, {})
                upd_cfg = (cfg.get("auto_update") if isinstance(cfg, dict) else {}) or {}
                manifest_url = str(body.get("manifest_url") or upd_cfg.get("manifest_url") or "").strip()
                include_backend = bool(body.get("include_backend", False))
                res = _updater.apply_update(
                    manifest_url,
                    base_dir=BASE_DIR,
                    include_backend=include_backend,
                )
                with _UPDATE_LOCK:
                    _UPDATE_STATE["last_check_at"] = datetime.now(tz).isoformat()
                    _UPDATE_STATE["last_error"] = str(res.get("error") or "")
                    _UPDATE_STATE["last_message"] = str(res.get("message") or res.get("error") or "")
                    if res.get("ok"):
                        _UPDATE_STATE["update_available"] = False
                        _UPDATE_STATE["changed_files"] = []
                        if include_backend or not res.get("updated_backend_files"):
                            _UPDATE_STATE["backend_update_available"] = False
                            _UPDATE_STATE["changed_backend_files"] = []
                append_audit(
                    "hot_update_ok" if res.get("ok") else "hot_update_fail",
                    f"include_backend={include_backend} sig={res.get('signature_verified')} msg={res.get('message') or res.get('error') or ''}",
                    base_dir=BASE_DIR,
                    rules=rules,
                )
                self._send_json(200 if res.get("ok") else 500, res)
                if res.get("ok") and res.get("restart_required"):
                    _schedule_safe_restart(delay_sec=1.2)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path_only == "/api/update/rollback":
            if not _updater:
                self._send_json(500, {"ok": False, "error": "updater 模組未載入"})
                return
            rules = load_rules()
            tz = get_tz(rules)
            try:
                body = self._read_body_json()
                auth_code, auth_payload = self._check_pin(body.get("pin", ""), rules)
                if auth_code != 200:
                    self._send_json(auth_code, auth_payload)
                    return
                res = _updater.rollback_last_update(base_dir=BASE_DIR)
                with _UPDATE_LOCK:
                    _UPDATE_STATE["last_check_at"] = datetime.now(tz).isoformat()
                    _UPDATE_STATE["last_error"] = str(res.get("error") or "")
                    _UPDATE_STATE["last_message"] = str(res.get("message") or res.get("error") or "")
                append_audit(
                    "hot_update_rollback" if res.get("ok") else "hot_update_rollback_fail",
                    str(res.get("message") or res.get("error") or ""),
                    base_dir=BASE_DIR,
                    rules=rules,
                )
                self._send_json(200 if res.get("ok") else 400, res)
                if res.get("ok") and res.get("restart_required"):
                    _schedule_safe_restart(delay_sec=1.2)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": "Unknown API endpoint"})

    def log_message(self, format, *args):
        pass


_SCHEDULER_LOCK = threading.Lock()


def _schedule_safe_restart(delay_sec: float = 1.2) -> None:
    """延遲數秒待 HTTP 回應寫完後，使用 os.execv 安全重啟 server.py。"""
    def _do_restart():
        time.sleep(max(0.5, float(delay_sec)))
        try:
            append_audit("server_restart", "executing os.execv after signed backend update/rollback", base_dir=BASE_DIR)
        except Exception:
            pass
        os.execv(sys.executable, [sys.executable] + sys.argv)

    t = threading.Thread(target=_do_restart, name="lottery-restart", daemon=True)
    t.start()


def _scheduler_loop():
    """Background dual-stage scheduler thread (20:35-20:55 fast, 20:55-22:00 slow, 22:01+ official)."""
    last_run_at = 0.0
    last_update_check_at = 0.0
    last_banner_sync_at = 0.0
    while True:
        try:
            now_ts = time.time()
            if os.path.exists(SYNC_SCRIPT):
                stage_info = safe_schedule_stage()
                stage = stage_info.get("stage", "idle")
                interval = max(30, int(stage_info.get("interval_sec", 3600)))
                if stage in ("provisional_fast", "provisional_slow", "official_monitor"):
                    if (now_ts - last_run_at) >= interval:
                        if _SCHEDULER_LOCK.acquire(blocking=False):
                            try:
                                last_run_at = now_ts
                                before_lottery = read_json(LOTTERY_PATH, {})
                                proc = subprocess.run(
                                    [sys.executable, SYNC_SCRIPT, "--mode", "auto"],
                                    cwd=BASE_DIR,
                                    capture_output=True,
                                    text=True,
                                    encoding="utf-8",
                                    errors="replace",
                                    timeout=45,
                                )
                                sync_ok = proc.returncode == 0
                                status_after = read_sync_status()
                                record_sync_outcome_for_alert(
                                    sync_ok,
                                    status_after.get("message", ""),
                                    status_after.get("raw_error", ""),
                                    base_dir=BASE_DIR,
                                )
                                if sync_ok:
                                    after_lottery = read_json(LOTTERY_PATH, {})
                                    notify_draw_changes(before_lottery, after_lottery, base_dir=BASE_DIR)
                            finally:
                                _SCHEDULER_LOCK.release()

            # 選用：雲端熱更新背景定期檢查（僅在 config.json -> auto_update.enabled=true 且有 manifest_url 時啟動）
            if _updater:
                cfg = read_json(CONFIG_PATH, {})
                upd_cfg = (cfg.get("auto_update") if isinstance(cfg, dict) else {}) or {}
                manifest_url = str(upd_cfg.get("manifest_url") or "").strip()
                if upd_cfg.get("enabled") and manifest_url:
                    chk_interval = max(300, int(upd_cfg.get("check_interval_sec", 3600) or 3600))
                    if (now_ts - last_update_check_at) >= chk_interval:
                        last_update_check_at = now_ts
                        rules = load_rules()
                        tz = get_tz(rules)
                        res = _updater.check_update(manifest_url, base_dir=BASE_DIR)
                        with _UPDATE_LOCK:
                            _UPDATE_STATE["last_check_at"] = datetime.now(tz).isoformat()
                            _UPDATE_STATE["update_available"] = bool(res.get("update_available"))
                            _UPDATE_STATE["remote_version"] = str(res.get("remote_version") or "")
                            _UPDATE_STATE["changed_files"] = list(res.get("changed_files") or [])
                            _UPDATE_STATE["last_error"] = str(res.get("error") or "")
                        if res.get("ok") and res.get("update_available") and upd_cfg.get("auto_apply"):
                            # 背景自動熱更新嚴格限制僅套用前端白名單檔案（include_backend=False）
                            apply_res = _updater.apply_update(manifest_url, base_dir=BASE_DIR, include_backend=False)
                            with _UPDATE_LOCK:
                                _UPDATE_STATE["last_message"] = str(apply_res.get("message") or apply_res.get("error") or "")
                                _UPDATE_STATE["last_error"] = str(apply_res.get("error") or "")
                                if apply_res.get("ok"):
                                    _UPDATE_STATE["update_available"] = False
                                    _UPDATE_STATE["changed_files"] = []
                            upd_msg = str(apply_res.get("message") or apply_res.get("error") or "")
                            append_audit(
                                "hot_update_auto_ok" if apply_res.get("ok") else "hot_update_auto_fail",
                                upd_msg,
                                base_dir=BASE_DIR,
                                rules=rules,
                            )
                            send_alert_webhook(
                                "hot_update_ok" if apply_res.get("ok") else "hot_update_fail",
                                upd_msg or ("已完成背景自動熱更新" if apply_res.get("ok") else "背景自動熱更新失敗"),
                                base_dir=BASE_DIR,
                            )
            # 每日自動同步台彩官網輪播圖（預設啟用，每 24 小時檢查一次）
            if (now_ts - last_banner_sync_at) >= 86400:
                cfg_b = read_json(CONFIG_PATH, {})
                sd_b = (((cfg_b.get("screen_protect") if isinstance(cfg_b, dict) else {}) or {}).get("second_desktop") or {})
                if sd_b.get("auto_sync_banners", True):
                    last_banner_sync_at = now_ts
                    try:
                        import sync_banners as _sb
                        b_res = _sb.sync_official_banners()
                        append_audit(
                            "banners_auto_sync_ok" if b_res.get("ok") else "banners_auto_sync_fail",
                            b_res.get("message", ""),
                            base_dir=BASE_DIR,
                            rules=load_rules(),
                        )
                    except Exception:
                        pass
        except Exception:
            pass
        time.sleep(15)


def start_scheduler():
    t = threading.Thread(target=_scheduler_loop, name="lottery-scheduler", daemon=True)
    t.start()
    return t


def main():
    rules = load_rules()
    host = str(rules.get("default_host", "127.0.0.1"))
    port = int(rules.get("default_port", 8088))
    ver = rules.get("version", "")
    server = ThreadingHTTPServer((host, port), BoardHandler)
    if _updater:
        try:
            _updater.clear_pending_restart_marker(BASE_DIR)
        except Exception:
            pass
    start_scheduler()
    cfg_boot = read_json(CONFIG_PATH, {})
    store_code = str(cfg_boot.get("store_code") or "store-01") if isinstance(cfg_boot, dict) else "store-01"
    ca_ok = os.path.isfile(os.path.join(BASE_DIR, "runtime", "cacert.pem"))
    print(f"[DIAG] store={store_code} ver={ver} os={platform.system()} arch={platform.machine()} py={platform.python_version()} ca={ca_ok}")
    print(f"LotteryBoard server v{ver} running at {host}:{port} (admin: /admin.html)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
