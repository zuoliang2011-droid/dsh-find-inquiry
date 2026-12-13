import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).parent / "ai-image-sourcing" / "scripts" / "workflow.py"


class ConnectorSetupTest(unittest.TestCase):
    def test_generate_for_another_computer_and_keep_other_connectors(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "新电脑 数据"
            platform = root / "Android SDK" / "platform-tools"
            platform.mkdir(parents=True)
            adb = platform / ("adb.exe" if sys.platform == "win32" else "adb")
            adb.touch()
            config = root / "mcp.json"
            original = {"mcpServers": {"other": {"command": "existing"}}}
            config.write_text(json.dumps(original), encoding="utf-8")
            args = [sys.executable, "-B", "-X", "utf8", str(SCRIPT), "setup",
                    "--adb", str(adb), "--config", str(config)]
            subprocess.run(args, check=True, capture_output=True, timeout=30)
            self.assertEqual(json.loads(config.read_text(encoding="utf-8")), original)
            subprocess.run([*args, "--apply"], check=True, capture_output=True, timeout=30)
            saved = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(saved["mcpServers"]["other"], original["mcpServers"]["other"])
            entry = saved["mcpServers"]["mobile-mcp"]
            self.assertEqual(entry["env"]["ANDROID_HOME"], str(platform.parent.resolve()))
            self.assertTrue(Path(entry["command"]).is_file())
            self.assertTrue(Path(entry["args"][0]).is_file())
            self.assertEqual(entry["args"][-1], "@mobilenext/mobile-mcp@1.0.21")


class BatchLayoutTest(unittest.TestCase):
    def test_creates_distinct_process_and_delivery_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            batch = Path(temp) / "商品批次"
            command = [sys.executable, "-B", "-X", "utf8", str(SCRIPT), "batch-layout", "--output", str(batch)]
            def paths():
                return json.loads(subprocess.check_output(command, encoding="utf-8", timeout=10))

            layout = paths()
            self.assertEqual(layout["manifest"], str(batch / "01-过程" / "manifest.json"))
            self.assertEqual(layout["results_json"], str(batch / "02-结果" / "results.json"))
            self.assertTrue(Path(layout["images_dir"]).is_dir())
            self.assertTrue(Path(layout["evidence_dir"]).is_dir())
            result = Path(layout["results_json"])
            result.write_text("{}", encoding="utf-8")
            self.assertEqual(paths(), layout)
            self.assertEqual(result.read_text(encoding="utf-8"), "{}")


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.db = self.directory / "inquiry.sqlite3"
        self.packet = self.directory / "首包.json"
        self.data = {"serial": "example-usb", "buyer": "test-buyer", "merchant": "test-shop",
                     "conversation": "chat-1", "goods_id": "1001", "image_sha256": "a" * 64,
                     "link": "https://example.invalid/item/1001", "text": "请问单件价格和包装尺寸？"}
        self.write_packet(self.data)
        self.cli("init")

    def write_packet(self, value):
        self.packet.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def cli(self, action, *args, ok=True, job="sample-row", db=None):
        command = [sys.executable, "-B", "-X", "utf8", str(SCRIPT), action, "--db", str(db or self.db)]
        if action not in {"init", "batch-import", "queue", "batch-pause", "batch-resume", "batch-mode"}:
            command += ["--job", job]
        completed = subprocess.run([*command, *map(str, args)], capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(completed.returncode, 0 if ok else 1, completed.stdout + completed.stderr)
        return json.loads(completed.stdout)

    def test_send_order_and_reconcile_after_process_restart(self):
        digest = self.cli("freeze", "--file", self.packet)["digest"]
        signed = ("--digest", digest)
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "link", ok=False)
        self.cli("authorize", *signed)
        self.cli("begin", *signed, "--serial", "another-usb", "--segment", "link", ok=False)
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "text", ok=False)
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "link")
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "link", ok=False)
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "image", ok=False)
        self.assertEqual(self.cli("status")["rounds"][0]["receipts"], {"link": None})
        self.cli("settle", *signed, "--segment", "link", "--evidence", "new message #1")
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "link", ok=False)
        for segment in ("image", "text"):
            self.cli("begin", *signed, "--serial", "example-usb", "--segment", segment)
            self.cli("settle", *signed, "--segment", segment, "--evidence", f"new message {segment}")
        followup = {key: value for key, value in self.data.items() if key not in {"link", "image_sha256"}}
        self.write_packet(followup | {"conversation": "chat-wrong"})
        self.cli("freeze", "--phase", "followup", "--file", self.packet, ok=False)
        self.write_packet(followup | {"text": "请补充包装后的单件重量。"})
        self.cli("freeze", "--phase", "followup", "--file", self.packet)

    def test_phone_handoff_preserves_unknown_and_rejects_other_account(self):
        digest = self.cli("freeze", "--file", self.packet)["digest"]
        signed = ("--digest", digest)
        self.cli("authorize", *signed)
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "link")
        self.cli("pause", "--version", 0)
        target = ("--version", 1, "--from-serial", "example-usb", "--serial", "new-usb",
                  "--merchant", "test-shop", "--conversation", "chat-1", "--goods-id", "1001",
                  "--evidence", "original chat on new phone")
        self.cli("handoff", *target, "--buyer", "different-account", ok=False)
        self.cli("handoff", *target, "--buyer", "test-buyer", "--conversation", "other-chat", ok=False)
        self.cli("handoff", *target, "--buyer", "test-buyer")
        self.cli("handoff", *target, "--buyer", "test-buyer", ok=False)
        moved = self.directory / "new-computer.sqlite3"
        shutil.copy2(self.db, moved)
        self.cli("resume", "--version", 2, db=moved)
        status = self.cli("status", db=moved)
        self.assertEqual(status["handoff"]["serial"], "new-usb")
        self.assertEqual(status["rounds"][0]["receipts"], {"link": None})
        self.assertEqual(status["rounds"][0]["digest"], digest)
        self.cli("authorize", *signed, "--serial", "new-usb", db=moved, ok=False)
        receipt = (*signed, "--segment", "link", "--evidence", "original outgoing message #1")
        self.cli("settle", *receipt, "--serial", "example-usb", db=moved, ok=False)
        self.cli("settle", *receipt, "--serial", "new-usb", db=moved)
        self.cli("authorize", *signed, "--serial", "new-usb", db=moved)
        self.cli("begin", *signed, "--serial", "new-usb", "--segment", "link", db=moved, ok=False)
        self.cli("begin", *signed, "--serial", "example-usb", "--segment", "image", db=moved, ok=False)
        self.cli("begin", *signed, "--serial", "new-usb", "--segment", "image", db=moved)
        self.write_packet(self.data | {"serial": "new-usb"})
        self.cli("freeze", "--file", self.packet, job="duplicate", db=moved, ok=False)

    def test_budget_pauses_only_current_row_and_survives_restart(self):
        for version in range(2):
            result = self.cli("reserve", "--kind", "page_recovery", "--version", version)
            self.assertTrue(result["allowed"])
        self.cli("reserve", "--kind", "page_recovery", "--version", 0, ok=False)
        stop = self.cli("reserve", "--kind", "page_recovery", "--version", 2)
        self.assertFalse(stop["allowed"])
        self.assertTrue(stop["paused"])
        state = self.cli("status")
        self.assertEqual(state["budget"], {"page_recovery": 2})
        self.assertEqual(state["checkpoint"]["budget_stop"]["kind"], "page_recovery")
        self.assertTrue(self.cli("reserve", "--kind", "image_search", "--version", 0, job="next-row")["allowed"])

    def test_reply_checks_per_spec_and_does_not_repeat_followup(self):
        digest = self.cli("freeze", "--file", self.packet)["digest"]
        signed = ("--digest", digest)
        self.cli("authorize", *signed)
        for segment in ("link", "image", "text"):
            self.cli("begin", *signed, "--serial", "example-usb", "--segment", segment)
            self.cli("settle", *signed, "--segment", segment, "--evidence", f"message {segment}")
        reply = self.directory / "回复.json"
        fields = {"小号": {"price": "confirmed", "net_weight": "missing"},
                  "大号": {"price": "confirmed", "package_size": "confirmed"}}
        self.write_packet({"quote_fields": {spec: list(values) for spec, values in fields.items()}})
        self.cli("checkpoint", "--version", 0, "--file", self.packet)

        def decide(state="anchored", deadline="2099-01-01T00:00:00+08:00", specs=None):
            observation = {"state": state, "deadline": deadline, "evidence": "reply.png", "specs": specs or fields}
            reply.write_text(json.dumps(observation, ensure_ascii=False), encoding="utf-8")
            return self.cli("reply", "--file", reply)

        self.assertEqual(decide(state="none")["next"], "wait")
        self.assertEqual(decide(state="none", deadline="2000-01-01T00:00:00+08:00")["next"], "expired_no_reply")
        self.assertEqual(decide(state="unverified")["next"], "manual_review")
        self.assertEqual(decide(specs={"大号": {"package_size": "conflict"}})["next"], "manual_review")
        self.assertEqual(decide(specs={"小号": {"price": "confirmed"}})["missing"],
                         {"小号": ["net_weight"], "大号": ["package_size", "price"]})
        decision = decide()
        self.assertEqual(decision["next"], "draft_followup")
        self.assertEqual(decision["missing"], {"小号": ["net_weight"]})
        followup = {key: value for key, value in self.data.items() if key not in {"link", "image_sha256"}}
        self.write_packet(followup | {"text": "请问小号净重是多少？"})
        new_digest = self.cli("freeze", "--phase", "followup", "--file", self.packet)["digest"]
        followup_args = ("--phase", "followup", "--digest", new_digest)
        self.cli("authorize", *followup_args)
        self.cli("begin", *followup_args, "--serial", "example-usb", "--segment", "text")
        self.assertEqual(decide()["next"], "reconcile")
        self.cli("settle", *followup_args, "--segment", "text", "--evidence", "followup message")
        self.assertEqual(decide()["next"], "wait_after_followup")
        self.assertEqual(decide(deadline="2000-01-01T00:00:00+08:00")["next"], "expired_partial")
        self.assertEqual(decide(specs=fields | {"小号": {"price": "confirmed", "net_weight": "confirmed"}})["next"],
                         "complete")
        self.assertEqual(decide(specs=fields | {"小号": {"price": "confirmed", "net_weight": "unavailable"}})["next"],
                         "merchant_unavailable")
        self.write_packet({"reply_fields": {"大号": ["package_weight"]}})
        self.cli("checkpoint", "--version", 1, "--file", self.packet, ok=False)
        self.write_packet({"reply_fields": {"大号": ["package_size"]}})
        self.cli("checkpoint", "--version", 1, "--file", self.packet)
        self.assertEqual(decide(specs={"大号": {"package_size": "confirmed"}})["next"], "complete")

    def test_batch_routing_preserves_original_rows_and_skips_blocked_ones(self):
        workbook = self.directory / "批次.xlsx"
        workbook.write_bytes(b"source workbook identity fixture")
        batch = hashlib.sha256(workbook.read_bytes()).hexdigest()
        batch_args = ("--batch", batch)
        manifest = self.directory / "manifest.json"
        rows = [{"sheet": "选品", "sheet_index": 1, "row": n, "image_ref": f"E{n}"}
                for n in range(2, 9)]
        manifest.write_text(json.dumps({"workbook_sha256": batch, "mode": "find_only", "rows": rows}), encoding="utf-8")
        import_args = ("--file", manifest, "--workbook", workbook)
        self.assertEqual(self.cli("batch-import", *import_args)["added"], 7)
        self.assertEqual(self.cli("batch-import", *import_args)["added"], 0)

        def job(row):
            return f"{batch}:1:{row}"

        def checked(row, state, version=0, ok=True, **fields):
            self.write_packet({"queue_state": state, **fields})
            return self.cli("checkpoint", "--version", version, "--file", self.packet, job=job(row), ok=ok)

        checked(2, "needs_image", reason="E2 图片错误")
        checked(3, "waiting_reply", reply_at="2099-01-01T00:00:00+08:00", reply_deadline="2099-01-02T00:00:00+08:00")
        checked(4, "waiting_reply", reply_at="2001-01-01T00:00:00+08:00", reply_deadline="2001-01-02T00:00:00+08:00")
        checked(5, "writeback")
        checked(6, "finished", ok=False)
        checked(6, "finished", writeback_evidence="Sheet1!U6 回读成功")
        checked(7, "awaiting_approval")
        self.assertEqual(self.cli("batch-import", *import_args)["existing"], 7)
        queue = self.cli("queue", *batch_args)
        self.assertEqual(queue["next"]["action"], "writeback")
        self.assertEqual(queue["counts"]["waiting_reply"], 2)
        self.assertEqual(queue["jobs"][0]["reason"], "E2 图片错误")
        checked(5, "finished", version=1, writeback_evidence="Sheet1!U5 回读成功")
        legacy = self.cli("queue", *batch_args)["next"]
        self.assertEqual(legacy["action"], "revisit_arm")
        checked(3, "needs_review", version=1)
        checked(4, "needs_review", version=1)
        self.assertEqual(self.cli("queue", *batch_args)["next"]["job"], job(8))
        self.write_packet(self.data)
        digest = self.cli("freeze", "--file", self.packet, job=job(8))["digest"]
        self.cli("authorize", "--digest", digest, job=job(8), ok=False)
        self.cli("batch-mode", *batch_args, "--mode", "packaging_inquiry")
        self.cli("authorize", "--digest", digest, job=job(8))
        self.cli("batch-pause", *batch_args, "--reason", "USB 已断开")
        self.assertIsNone(self.cli("queue", *batch_args)["next"])
        self.cli("reserve", "--kind", "image_search", "--version", 0, job=job(8), ok=False)
        self.cli("batch-resume", *batch_args)
        segment = ("--digest", digest, "--serial", "example-usb", "--segment", "link")
        self.cli("begin", *segment, job=job(8), ok=False)
        self.cli("authorize", "--digest", digest, job=job(8))
        self.cli("begin", *segment, job=job(8))
        self.assertEqual(self.cli("queue", *batch_args)["next"]["action"], "reconcile")
        self.cli("begin", *segment, job=job(8), ok=False)

    def test_single_revisit_resumes_after_migration_and_does_not_reschedule(self):
        workbook = self.directory / "source.xlsx"
        workbook.write_bytes(b"source workbook identity")
        batch = hashlib.sha256(workbook.read_bytes()).hexdigest()
        job, later = (f"{batch}:1:{row}" for row in (2, 3))
        queue_args = ("--batch", batch)
        self.write_packet({"workbook_sha256": batch, "mode": "packaging_inquiry", "rows": [
            {"sheet": "Sheet1", "sheet_index": 1, "row": row} for row in (2, 3)]})
        self.cli("batch-import", "--file", self.packet, "--workbook", workbook)
        now = datetime.now(timezone.utc)
        for task, sent, goods in ((job, now - timedelta(minutes=31), "1001"), (later, now, "1002")):
            self.write_packet(self.data | {"goods_id": goods})
            signed = ("--digest", self.cli("freeze", "--file", self.packet, job=task)["digest"])
            self.cli("authorize", *signed, job=task)
            for segment in ("link", "image", "text"):
                self.cli("begin", *signed, "--serial", "example-usb", "--segment", segment, job=task)
                settled = self.cli("settle", *signed, "--segment", segment, "--evidence", "verified",
                                   "--sent-at", sent.isoformat(), job=task)
            self.assertEqual(settled["reply_at"], (sent + timedelta(minutes=30)).isoformat())
        self.cli("revisit-start", "--version", 1, job=later, ok=False)
        self.assertEqual(self.cli("queue", *queue_args)["next"]["job"], job)
        self.cli("revisit-start", "--version", 1, job=job)
        self.cli("revisit-start", "--version", 2, job=job, ok=False)
        self.cli("revisit-release", "--version", 2, "--reason", "USB unavailable before reading", job=job)
        self.cli("revisit-start", "--version", 3, job=job)
        self.cli("pause", "--version", 4, job=job)
        moved = self.directory / "新电脑 账本.sqlite3"
        shutil.copy2(self.db, moved)
        self.cli("resume", "--version", 5, job=job, db=moved)
        self.write_packet({"state": "none"})
        self.cli("revisit-finish", "--version", 6, "--file", self.packet, job=job, db=moved, ok=False)
        self.write_packet({"state": "none", "evidence": "01-过程/证据/revisit.png"})
        done = self.cli("revisit-finish", "--version", 6, "--file", self.packet, job=job, db=moved)
        self.assertEqual(done["checkpoint"]["revisit_decision"]["next"], "no_reply_after_revisit")
        self.cli("revisit-start", "--version", 7, job=job, db=moved, ok=False)
        self.write_packet({"queue_state": "waiting_reply"})
        self.cli("checkpoint", "--version", 7, "--file", self.packet, job=job, db=moved, ok=False)
        queue = self.cli("queue", *queue_args, db=moved)
        self.assertEqual(queue["next"]["action"], "writeback")
        self.assertEqual(queue["next_revisit_at"], (now + timedelta(minutes=30)).isoformat())

    def test_pause_and_transfer_require_fresh_approval(self):
        digest = self.cli("freeze", "--file", self.packet)["digest"]
        self.cli("authorize", "--digest", digest)
        checkpoint = self.directory / "状态.json"
        checkpoint.write_text('{"stage":"waiting","row":2}', encoding="utf-8")
        self.cli("checkpoint", "--version", 0, "--file", checkpoint)
        self.cli("pause", "--version", 0, ok=False)
        self.cli("pause", "--version", 1)
        moved = self.directory / "另一台电脑.sqlite3"
        shutil.copy2(self.db, moved)
        self.assertEqual(self.cli("status", db=moved)["checkpoint"]["row"], 2)
        self.cli("resume", "--version", 2, db=moved)
        self.cli("begin", "--digest", digest, "--serial", "example-usb", "--segment", "link", db=moved, ok=False)
        self.cli("freeze", "--file", self.packet, job="duplicate", db=moved, ok=False)


if __name__ == "__main__":
    unittest.main()
