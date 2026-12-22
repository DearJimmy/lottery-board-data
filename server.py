import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RULES_PATH = os.path.join(BASE_DIR, "rules.json")
THEMES_PATH = os.path.join(BASE_DIR, "themes.json")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOTTERY_PATH = os.path.join(BASE_DIR, "lottery.json")
STATUS_PATH = os.path.join(BASE_DIR, "sync_status.json")
LOG_PATH = os.path.join(BASE_DIR, "sync.log")
AUDIT_PATH = os.path.join(BASE_DIR, "audit.log")
SYNC_SCRIPT = os.path.join(BASE_DIR, "sync_lottery.py")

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
    "pin_lockout_seconds": 300,
}

_AUTH_LOCK = threading.Lock()
_AUTH_FAILURES = {}  # key: (base_dir, client_id) -> list[float]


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
    window_sec = int(rules.get("pin_lockout_seconds", 300))
    now = time.time()
    key = (os.path.abspath(base_dir), str(client_id or "local"))
    with _AUTH_LOCK:
        hits = _prune_failures(key, window_sec, now)
        if len(hits) >= max_attempts:
            retry_after = max(1, int(hits[0] + window_sec - now))
            return True, retry_after
    return False, 0


def record_auth_failure(base_dir: str, client_id: str, rules: dict) -> int:
    window_sec = int(rules.get("pin_lockout_seconds", 300))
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


def apply_config_update(body: dict, base_dir: str = BASE_DIR, client_id: str = "local") -> tuple:
    rules = load_rules(base_dir)
    tz = get_tz(rules)
    cfg_path = os.path.join(base_dir, "config.json")

    try:
        old_cfg = load_config_strict(cfg_path)
    except ValueError as exc:
        append_audit("config_corrupt", str(exc), base_dir=base_dir, rules=rules)
        return 500, {"ok": False, "error": str(exc)}

    expected_pin = str(old_cfg.get("admin_pin") or "").strip()
    if expected_pin:
        locked, retry_after = is_auth_locked(base_dir, client_id, rules)
        if locked:
            append_audit("auth_locked", f"client={client_id} retry_after={retry_after}s", base_dir=base_dir, rules=rules)
            return 429, {
                "ok": False,
                "error": f"PIN 碼錯誤次數過多，請於 {retry_after} 秒後再試。",
                "retry_after": retry_after,
            }
        provided_pin = str(body.get("pin") or "").strip()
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

    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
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
        cid = self._client_id()
        locked, retry_after = is_auth_locked(BASE_DIR, cid, rules)
        if locked:
            return 429, {
                "ok": False,
                "error": f"PIN 碼錯誤次數過多，請於 {retry_after} 秒後再試。",
                "retry_after": retry_after,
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
            items = []
            if os.path.isdir(posters_dir):
                for name in sorted(os.listdir(posters_dir)):
                    if name.startswith("."):
                        continue
                    _, ext = os.path.splitext(name)
                    if ext.lower() in exts and os.path.isfile(os.path.join(posters_dir, name)):
                        items.append(f"/posters/{name}")
            self._send_json(200, {"ok": True, "posters": items})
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
                        __import__("sync_lottery").determine_schedule_stage()
                        if os.path.exists(SYNC_SCRIPT)
                        else {}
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

        if path_only == "/api/config":
            try:
                body = self._read_body_json()
                code, payload = apply_config_update(body, base_dir=BASE_DIR, client_id=self._client_id())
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
                        "schedule_stage": __import__("sync_lottery").determine_schedule_stage(),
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

        self._send_json(404, {"ok": False, "error": "Unknown API endpoint"})

    def log_message(self, format, *args):
        pass


_SCHEDULER_LOCK = threading.Lock()


def _scheduler_loop():
    """Background dual-stage scheduler thread (20:35-20:55 fast, 20:55-22:00 slow, 22:01+ official)."""
    last_run_at = 0.0
    while True:
        try:
            if os.path.exists(SYNC_SCRIPT):
                stage_info = __import__("sync_lottery").determine_schedule_stage()
                stage = stage_info.get("stage", "idle")
                interval = max(30, int(stage_info.get("interval_sec", 3600)))
                now_ts = time.time()
                if stage in ("provisional_fast", "provisional_slow", "official_monitor"):
                    if (now_ts - last_run_at) >= interval:
                        if _SCHEDULER_LOCK.acquire(blocking=False):
                            try:
                                last_run_at = now_ts
                                subprocess.run(
                                    [sys.executable, SYNC_SCRIPT, "--mode", "auto"],
                                    cwd=BASE_DIR,
                                    capture_output=True,
                                    text=True,
                                    encoding="utf-8",
                                    errors="replace",
                                    timeout=45,
                                )
                            finally:
                                _SCHEDULER_LOCK.release()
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
    start_scheduler()
    server = ThreadingHTTPServer((host, port), BoardHandler)
    print(f"LotteryBoard server v{ver} running at {host}:{port} (admin: /admin.html)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
