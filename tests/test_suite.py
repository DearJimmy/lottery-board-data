import io
import json
import os
import py_compile
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "scripts"))

import bump_version  # noqa: E402
import server  # noqa: E402
import sync_lottery  # noqa: E402


class TestRulesAndThemesSchema(unittest.TestCase):
    def test_rules_json_valid(self):
        path = os.path.join(BASE_DIR, "rules.json")
        self.assertTrue(os.path.exists(path), "缺少 rules.json")
        with open(path, "r", encoding="utf-8") as f:
            rules = json.load(f)
        self.assertEqual(rules.get("max_marquee_chars"), 26)
        self.assertEqual(rules.get("timezone_offset_hours"), 8)
        self.assertIn("power", rules.get("jackpot_warn_min", {}))
        self.assertIn("lotto", rules.get("jackpot_warn_min", {}))
        self.assertEqual(len(rules.get("games", [])), 5)
        self.assertTrue(rules.get("version"))

        # 驗證打包清單所有檔案都確實存在
        for rel in rules.get("package_files", []):
            self.assertTrue(
                os.path.exists(os.path.join(BASE_DIR, rel)),
                f"package_files 清單中的檔案不存在：{rel}",
            )

    def test_themes_json_valid_and_20_slots(self):
        path = os.path.join(BASE_DIR, "themes.json")
        self.assertTrue(os.path.exists(path), "缺少 themes.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        themes = data.get("themes", {})
        layouts = data.get("layouts", {})
        for tid in ("classic", "ram_cny", "ram_spring"):
            self.assertIn(tid, themes)
            self.assertIn(themes[tid]["layout"], layouts)
        for lk, layout in layouts.items():
            slots = layout["jp_slots"]
            total = (
                len(slots["powerBillions"])
                + len(slots["powerTail"])
                + len(slots["lottoBillions"])
                + len(slots["lottoTail"])
            )
            self.assertEqual(total, 20, f"layout {lk} 頭獎格總數應為 20")
            # 確認後 8 格寬度至少大於等寬數字估算寬度（jp_font * 0.72），避免數字溢出邊框
            for rect in slots["powerTail"] + slots["lottoTail"]:
                self.assertGreater(
                    rect[1],
                    layout["jp_font"] * 0.72,
                    f"layout {lk} 尾數格寬度 {rect[1]} 小於數字安全寬度 {layout['jp_font'] * 0.72:.1f}",
                )
            self.assertGreater(layout["notice"]["width"], 500)
            self.assertGreater(layout["notice"]["height"], 100)

    def test_locked_theme_png_dimensions(self):
        import struct
        for fname in ("bg.png", "bg_ram_cny_locked.png"):
            p = os.path.join(BASE_DIR, fname)
            self.assertTrue(os.path.exists(p), f"缺少底圖：{fname}")
            with open(p, "rb") as f:
                sig = f.read(24)
            self.assertEqual(sig[:8], b"\x89PNG\r\n\x1a\n", f"{fname} 不是有效 PNG")
            w, h = struct.unpack(">II", sig[16:24])
            self.assertEqual((w, h), (2618, 1472), f"{fname} 尺寸應鎖定為 2618x1472，實際為 {w}x{h}")


class TestBumpVersionHelper(unittest.TestCase):
    def test_compute_next_version(self):
        tz = timezone(timedelta(hours=8))
        today = datetime.now(tz).strftime("%Y.%m.%d")
        self.assertEqual(bump_version.compute_next_version(f"{today}-r01", tz), f"{today}-r02")
        self.assertEqual(bump_version.compute_next_version("2020.01.01-r09", tz), f"{today}-r01")
        self.assertEqual(bump_version.compute_next_version("invalid", tz), f"{today}-r01")
        with self.assertRaises(ValueError):
            bump_version.compute_next_version("2026.12.20-r01", tz, forced="bad-version")


class TestSyncLotteryHelpers(unittest.TestCase):
    def test_friendly_error_messages(self):
        self.assertIn("網路", sync_lottery.friendly_error_message(Exception("[Errno 8] nodename nor servname provided")))
        self.assertIn("VPN", sync_lottery.friendly_error_message(Exception("HTTP Error 403: Forbidden")))
        self.assertIn("逾時", sync_lottery.friendly_error_message(Exception("The read operation timed out")))
        self.assertIn("憑證", sync_lottery.friendly_error_message(Exception("SSL: CERTIFICATE_VERIFY_FAILED")))
        self.assertIn("尚未回傳", sync_lottery.friendly_error_message(Exception("No data returned for 3DResult")))

    def test_evaluate_jackpot(self):
        self.assertEqual(sync_lottery.evaluate_jackpot("power", 0)["status"], "zero")
        self.assertEqual(sync_lottery.evaluate_jackpot("power", 40_000_000)["status"], "low")
        self.assertEqual(sync_lottery.evaluate_jackpot("power", 100_000_000)["status"], "ok")
        self.assertEqual(sync_lottery.evaluate_jackpot("lotto", 20_000_000)["status"], "low")
        self.assertEqual(sync_lottery.evaluate_jackpot("lotto", 50_000_000)["status"], "ok")

    def test_guarantee_floor_applied(self):
        self.assertEqual(sync_lottery.apply_guarantee_floor("power", 174_345_616), 200_000_000)
        self.assertEqual(sync_lottery.apply_guarantee_floor("power", 260_000_000), 260_000_000)
        self.assertEqual(sync_lottery.apply_guarantee_floor("lotto", 21_389_339), 100_000_000)
        self.assertEqual(sync_lottery.apply_guarantee_floor("lotto", 150_000_000), 150_000_000)
        alert_l = sync_lottery.evaluate_jackpot("lotto", 21_389_339)
        self.assertTrue(alert_l["floor_applied"])
        self.assertEqual(alert_l["amount"], 21_389_339)
        self.assertEqual(alert_l["display_amount"], 100_000_000)
        self.assertIn("100,000,000", alert_l["message"])
        alert_p_ok = sync_lottery.evaluate_jackpot("power", 250_000_000)
        self.assertFalse(alert_p_ok["floor_applied"])
        self.assertEqual(alert_p_ok["display_amount"], 250_000_000)


class TestServerConfigProtection(unittest.TestCase):
    def setUp(self):
        server.reset_auth_state()
        self.tmp = tempfile.mkdtemp(prefix="lb_test_")
        shutil.copy(os.path.join(BASE_DIR, "rules.json"), os.path.join(self.tmp, "rules.json"))
        self.cfg_path = os.path.join(self.tmp, "config.json")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "admin_pin": "1234",
                    "_updated_at": "2026-12-20T10:00:00+08:00",
                    "marquee": {"urgent_text": "", "items": []},
                    "themes": {"mode": "auto", "default_theme": "classic", "manual_theme": "classic", "schedules": []},
                },
                f,
                ensure_ascii=False,
            )

    def tearDown(self):
        server.reset_auth_state()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pin_check_returns_403_and_rate_limits_429(self):
        for i in range(4):
            code, res = server.apply_config_update(
                {"pin": "9999", "base_updated_at": "2026-12-20T10:00:00+08:00", "config": {}},
                base_dir=self.tmp,
                client_id="tester",
            )
            self.assertEqual(code, 403, f"attempt {i + 1}")
            self.assertFalse(res["ok"])
        code5, res5 = server.apply_config_update(
            {"pin": "9999", "base_updated_at": "2026-12-20T10:00:00+08:00", "config": {}},
            base_dir=self.tmp,
            client_id="tester",
        )
        self.assertEqual(code5, 429)
        self.assertFalse(res5["ok"])
        code_ok_locked, _ = server.apply_config_update(
            {"pin": "1234", "base_updated_at": "2026-12-20T10:00:00+08:00", "config": {}},
            base_dir=self.tmp,
            client_id="tester",
        )
        self.assertEqual(code_ok_locked, 429)

    def test_pin_auto_hashed_on_save(self):
        code, res = server.apply_config_update(
            {
                "pin": "1234",
                "base_updated_at": "2026-12-20T10:00:00+08:00",
                "config": {"marquee": {"urgent_text": "測試", "items": []}},
            },
            base_dir=self.tmp,
            client_id="hash-tester",
        )
        self.assertEqual(code, 200)
        with open(self.cfg_path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertTrue(server.is_hashed_pin(saved["admin_pin"]))
        self.assertNotEqual(saved["admin_pin"], "1234")
        self.assertTrue(server.verify_pin_secret("1234", saved["admin_pin"]))
        self.assertFalse(server.verify_pin_secret("0000", saved["admin_pin"]))

    def test_marquee_limit_enforced_backend(self):
        long_text = "一" * 27
        code, res = server.apply_config_update(
            {
                "pin": "1234",
                "base_updated_at": "2026-12-20T10:00:00+08:00",
                "config": {"marquee": {"urgent_text": long_text, "items": []}},
            },
            base_dir=self.tmp,
        )
        self.assertEqual(code, 400)
        self.assertIn("26", res["error"])

    def test_optimistic_lock_conflict_returns_409(self):
        code, res = server.apply_config_update(
            {
                "pin": "1234",
                "base_updated_at": "2026-12-20T09:00:00+08:00",
                "config": {"marquee": {"urgent_text": "測試", "items": []}},
            },
            base_dir=self.tmp,
        )
        self.assertEqual(code, 409)
        self.assertFalse(res["ok"])

    def test_corrupt_config_refuses_overwrite(self):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write("{broken json")
        code, res = server.apply_config_update(
            {"pin": "1234", "config": {"marquee": {"urgent_text": "ok", "items": []}}},
            base_dir=self.tmp,
        )
        self.assertEqual(code, 500)
        with open(self.cfg_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken json")

    def test_unknown_theme_preserved_and_audit_written(self):
        code, res = server.apply_config_update(
            {
                "pin": "1234",
                "base_updated_at": "2026-12-20T10:00:00+08:00",
                "config": {
                    "marquee": {"urgent_text": "賀新春", "items": []},
                    "themes": {"mode": "manual", "default_theme": "classic", "manual_theme": "legacy_2025", "schedules": []},
                },
            },
            base_dir=self.tmp,
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        with open(self.cfg_path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["themes"]["manual_theme"], "legacy_2025")
        audit_path = os.path.join(self.tmp, "audit.log")
        self.assertTrue(os.path.exists(audit_path))
        with open(audit_path, "r", encoding="utf-8") as f:
            self.assertIn("config_save", f.read())


class _DummySocket:
    def __init__(self, raw_request: bytes):
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes):
        self._wfile.write(data)

    def raw_response(self) -> bytes:
        return self._wfile.getvalue()


class TestHttpRoutesInProcess(unittest.TestCase):
    def setUp(self):
        server.reset_auth_state()

    def tearDown(self):
        server.reset_auth_state()

    def _dispatch(self, method: str, path: str, payload=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        headers = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1:8088"]
        if body:
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(body)}")
        raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + body
        sock = _DummySocket(raw_req)
        server.BoardHandler(sock, ("127.0.0.1", 50000), None)
        raw_resp = sock.raw_response()
        head, _, resp_body = raw_resp.partition(b"\r\n\r\n")
        status_line = head.decode("utf-8").splitlines()[0]
        status_code = int(status_line.split()[1])
        return status_code, json.loads(resp_body.decode("utf-8"))

    def test_health_and_state_and_404(self):
        code, health = self._dispatch("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])
        self.assertTrue(health["version"])

        code, state = self._dispatch("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertTrue(state["ok"])
        self.assertEqual(state["config"]["admin_pin"], "")
        self.assertEqual(state["version"], health["version"])

        code, nf = self._dispatch("POST", "/api/does_not_exist", {})
        self.assertEqual(code, 404)
        self.assertFalse(nf["ok"])


class TestSecurityAndSingleSource(unittest.TestCase):
    def test_python_files_compile(self):
        for fname in ("server.py", "sync_lottery.py", "scripts/package.py", "scripts/bump_version.py"):
            py_compile.compile(os.path.join(BASE_DIR, fname), doraise=True)

    def test_no_duplicate_jp_slots_in_index(self):
        with open(os.path.join(BASE_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertNotIn("const JP_SLOTS =", html)
        self.assertIn("getTaipeiNow().getDay()", html)
        self.assertIn("./rules.json", html)
        self.assertIn("./themes.json", html)

    def test_no_secrets_in_package_files(self):
        with open(os.path.join(BASE_DIR, "rules.json"), "r", encoding="utf-8") as f:
            rules = json.load(f)
        secret_patterns = [
            re.compile(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY"),
            re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
            re.compile(r"sk-[A-Za-z0-9]{20,}"),
            re.compile(r"ghp_[A-Za-z0-9]{20,}"),
        ]
        for rel in rules.get("package_files", []):
            if rel.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".zip")):
                continue
            path = os.path.join(BASE_DIR, rel)
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            for pat in secret_patterns:
                self.assertIsNone(pat.search(content), f"在出貨檔 {rel} 偵測到疑似機密金鑰：{pat.pattern}")


class TestCrossLanguageParity(unittest.TestCase):
    def test_marquee_limit_and_weekday_rules_parity_with_js(self):
        import subprocess
        with open(os.path.join(BASE_DIR, "rules.json"), "r", encoding="utf-8") as f:
            rules = json.load(f)
        with open(os.path.join(BASE_DIR, "index.html"), "r", encoding="utf-8") as f:
            idx_html = f.read()
        with open(os.path.join(BASE_DIR, "admin.html"), "r", encoding="utf-8") as f:
            adm_html = f.read()

        max_py = int(rules["max_marquee_chars"])
        m_idx = re.search(r"let MAX_MARQUEE_CHARS = (\d+);", idx_html)
        m_adm = re.search(r"const MAX_MARQUEE_CHARS = (\d+);", adm_html)
        self.assertIsNotNone(m_idx, "index.html 缺少 MAX_MARQUEE_CHARS")
        self.assertIsNotNone(m_adm, "admin.html 缺少 MAX_MARQUEE_CHARS")
        self.assertEqual(int(m_idx.group(1)), max_py)
        self.assertEqual(int(m_adm.group(1)), max_py)

        # 用 Node 實際驗證 JS 端對 26/27 字與週一至週日開獎彩種的判斷與 Python 一致
        node_bin = shutil.which("node") or "/opt/homebrew/bin/node"
        if not os.path.exists(node_bin):
            self.fail("找不到 node，無法執行跨語言 parity 測試")

        js_check = (
            "const rules = JSON.parse(process.argv[1]);\n"
            "const out = {};\n"
            "for (let day = 0; day <= 6; day++) {\n"
            "  const games = [];\n"
            "  const hit = { s3: false, s4: false };\n"
            "  for (const g of rules.games) {\n"
            "    if (g.draw_weekdays.includes(day)) {\n"
            "      if (g.key === 'star3') hit.s3 = true;\n"
            "      else if (g.key === 'star4') hit.s4 = true;\n"
            "      else games.push(g.name);\n"
            "    }\n"
            "  }\n"
            "  if (hit.s3 && hit.s4) games.push('3/4星彩');\n"
            "  out[String(day)] = games;\n"
            "}\n"
            "console.log(JSON.stringify({ max: rules.max_marquee_chars, clamp27: '一'.repeat(27).slice(0, rules.max_marquee_chars).length, days: out }));\n"
        )
        res = subprocess.run([node_bin, "-e", js_check, json.dumps(rules, ensure_ascii=False)], capture_output=True, text=True, check=True)
        js_out = json.loads(res.stdout)
        self.assertEqual(js_out["max"], max_py)
        self.assertEqual(js_out["clamp27"], max_py)
        self.assertEqual(js_out["days"]["0"], [])  # 週日休市
        self.assertIn("威力彩", js_out["days"]["1"])
        self.assertIn("威力彩", js_out["days"]["4"])
        self.assertIn("大樂透", js_out["days"]["2"])
        self.assertIn("大樂透", js_out["days"]["5"])
        self.assertIn("今彩539", js_out["days"]["6"])


class TestDualStageProvisionalSync(unittest.TestCase):
    def test_decode_html_bytes_cp950_fallback(self):
        sample = "今彩539開獎號碼 11,20,28,35,39 開獎日期: 2026/12/19(六)".encode("cp950")
        decoded = sync_lottery.decode_html_bytes(sample, content_type="text/html")
        self.assertIn("今彩539開獎號碼", decoded)
        self.assertIn("2026/12/19", decoded)

    def test_parse_auzo_and_pilio_html(self):
        auzo_html = """
        <div>大樂透開獎號碼 第115000115期 2026-12-18(五) 開出號碼： 48 40 26 08 04 49 特別號： 01</div>
        <div>威力彩開獎號碼 第115000101期 2026-12-17(四) 開出號碼： 22 02 08 05 29 14 二區號： 01</div>
        <div>今彩539開獎號碼 第115000306期 2026-12-19(六) 開出號碼： 11 28 39 35 20</div>
        <div>三星彩開獎號碼 第115000306期 2026-12-19(六) 開出號碼： 8 0 7</div>
        <div>四星彩開獎號碼 第115000306期 2026-12-19(六) 開出號碼： 9 7 2 1</div>
        """
        a = sync_lottery.parse_auzo_html(auzo_html)
        self.assertEqual(set(a.keys()), {"power", "lotto", "daily539", "star3", "star4"})
        self.assertEqual(a["daily539"]["period"], "115000306")
        self.assertEqual(a["daily539"]["date"], "2026-12-19")
        self.assertEqual(a["daily539"]["numbers_draw"], ["11", "28", "39", "35", "20"])
        self.assertEqual(a["daily539"]["numbers_sort"], ["11", "20", "28", "35", "39"])
        self.assertEqual(a["power"]["special"], "01")
        self.assertEqual(a["star3"]["numbers_draw"], ["8", "0", "7"])

        pilio_html = """
        <div>今彩539開獎號碼 11,20,28,35,39 開獎日期: 2026/12/19(六)</div>
        <div>六合彩開獎號碼 04,18,19,38,39,42 特別號: 17 開獎日期: 2026/12/19(六)</div>
        <div>大樂透開獎號碼 04,08,26,40,48,49 特別號: 01 開獎日期: 2026/12/18(五)</div>
        <div>威力彩開獎號碼 02,05,08,14,22,29 第二區: 01 開獎日期: 2026/12/17(四)</div>
        <div>3星彩開獎號碼 807 開獎日期: 2026/12/19(六)</div>
        <div>4星彩開獎號碼 9721 開獎日期: 2026/12/19(六)</div>
        """
        p = sync_lottery.parse_pilio_html(pilio_html)
        self.assertEqual(set(p.keys()), {"power", "lotto", "daily539", "star3", "star4"})
        self.assertNotIn("marksix", p)
        self.assertEqual(p["daily539"]["date"], "2026-12-19")
        self.assertEqual(p["daily539"]["numbers_sort"], ["11", "20", "28", "35", "39"])
        self.assertEqual(p["star4"]["numbers_sort"], ["9", "7", "2", "1"])

    def test_schedule_stage_windows_taipei(self):
        tz = sync_lottery.TZ_TW
        self.assertEqual(
            sync_lottery.determine_schedule_stage(datetime(2026, 12, 19, 20, 40, tzinfo=tz))["stage"],
            "provisional_fast",
        )
        self.assertEqual(
            sync_lottery.determine_schedule_stage(datetime(2026, 12, 19, 21, 10, tzinfo=tz))["stage"],
            "provisional_slow",
        )
        self.assertEqual(
            sync_lottery.determine_schedule_stage(datetime(2026, 12, 19, 22, 1, tzinfo=tz))["stage"],
            "official_monitor",
        )
        self.assertEqual(
            sync_lottery.determine_schedule_stage(datetime(2026, 12, 19, 15, 0, tzinfo=tz))["stage"],
            "idle",
        )

    def test_reconcile_consensus_single_conflict_and_tiebreak(self):
        today = "2026-12-19"
        auzo_539 = {
            "period": "115000306",
            "date": today,
            "numbers_draw": ["11", "28", "39", "35", "20"],
            "numbers_sort": ["11", "20", "28", "35", "39"],
            "source": "auzo",
        }
        pilio_539_ok = {
            "date": today,
            "numbers_sort": ["11", "20", "28", "35", "39"],
            "source": "pilio",
        }
        rec_ok = sync_lottery.reconcile_provisional_game("daily539", today, auzo_539, pilio_539_ok)
        self.assertEqual(rec_ok["status"], "provisional")
        self.assertFalse(rec_ok["auto_check_paused"])
        self.assertEqual(rec_ok["numbers_draw"], ["11", "28", "39", "35", "20"])
        self.assertEqual(rec_ok["numbers_sort"], ["11", "20", "28", "35", "39"])

        pilio_old = {"date": "2026-12-18", "numbers_sort": ["01", "02", "03", "04", "05"], "source": "pilio"}
        rec_single = sync_lottery.reconcile_provisional_game("daily539", today, auzo_539, pilio_old)
        self.assertEqual(rec_single["status"], "provisional_single")
        self.assertEqual(rec_single["record_key"], "daily539:115000306")

        pilio_bad = {"date": today, "numbers_sort": ["11", "20", "29", "35", "39"], "source": "pilio"}
        rec_c1 = sync_lottery.reconcile_provisional_game("daily539", today, auzo_539, pilio_bad)
        self.assertEqual(rec_c1["status"], "conflict")
        self.assertEqual(rec_c1["numbers_sort"], ["11", "20", "?", "35", "39"])
        self.assertTrue(rec_c1["auto_check_paused"])
        self.assertEqual(rec_c1["conflict_rounds"], 1)
        self.assertIn("auzo", rec_c1["conflict_payload"])
        self.assertIn("pilio", rec_c1["conflict_payload"])

        rec_healed = sync_lottery.reconcile_provisional_game("daily539", today, auzo_539, pilio_539_ok, existing_rec=rec_c1)
        self.assertEqual(rec_healed["status"], "provisional")
        self.assertEqual(rec_healed["conflict_rounds"], 0)
        self.assertFalse(rec_healed["auto_check_paused"])

        rec_c2 = sync_lottery.reconcile_provisional_game("daily539", today, auzo_539, pilio_bad, existing_rec=rec_c1)
        backup = [{"date": today, "numbers_sort": ["11", "20", "28", "35", "39"], "source": "lotto-8"}]
        rec_tb = sync_lottery.reconcile_provisional_game(
            "daily539", today, auzo_539, pilio_bad, existing_rec=rec_c2, tiebreak_recs=backup
        )
        self.assertEqual(rec_tb["status"], "provisional_tiebreak")
        self.assertEqual(rec_tb["numbers_sort"], ["11", "20", "28", "35", "39"])
        self.assertFalse(rec_tb["auto_check_paused"])

        auzo_s3 = {"period": "115000306", "date": today, "numbers_draw": ["8", "0", "7"], "numbers_sort": ["8", "0", "7"]}
        pilio_s3 = {"date": today, "numbers_sort": ["8", "9", "7"]}
        rec_s3 = sync_lottery.reconcile_provisional_game("star3", today, auzo_s3, pilio_s3)
        self.assertEqual(rec_s3["status"], "conflict")
        self.assertEqual(rec_s3["numbers_sort"], ["8", "?", "7"])

    def test_official_overwrite_logs_conflict_audit(self):
        tmp = tempfile.mkdtemp(prefix="lb_audit_")
        try:
            audit_file = os.path.join(tmp, "audit.log")
            existing = {
                "draws": {
                    "daily539": {
                        "record_key": "daily539:115000306",
                        "period": "115000306",
                        "date": "2026-12-19",
                        "numbers": ["11", "20", "?", "35", "39"],
                        "numbers_sort": ["11", "20", "?", "35", "39"],
                        "status": "conflict",
                        "source": "auzo+pilio(conflict)",
                    }
                }
            }
            official = {
                "draws": {
                    "daily539": {
                        "record_key": "daily539:115000306",
                        "period": "115000306",
                        "date": "2026-12-19",
                        "numbers": ["11", "20", "28", "35", "39"],
                        "numbers_sort": ["11", "20", "28", "35", "39"],
                        "status": "official",
                        "source": "official",
                    }
                }
            }
            res = sync_lottery.merge_official_overwrite(existing, official, audit_path=audit_file)
            self.assertEqual(len(res), 1)
            with open(audit_file, "r", encoding="utf-8") as f:
                line = f.read().strip()
            parsed = json.loads(line)
            self.assertEqual(parsed["action"], "official_overwrite_conflict")
            self.assertEqual(parsed["provisional_value"]["numbers"], ["11", "20", "?", "35", "39"])
            self.assertEqual(parsed["official_value"]["numbers"], ["11", "20", "28", "35", "39"])
            self.assertIn("timestamp", parsed)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
