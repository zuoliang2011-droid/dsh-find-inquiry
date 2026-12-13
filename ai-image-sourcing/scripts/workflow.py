from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ozon_excel_import import _column_index, _read_sheet

SEGMENTS = {"first": ("link", "image", "text"), "followup": ("text",)}
HEX = re.compile(r"[a-f0-9]{64}")
LIMITS = {"image_search": 1, "title_search": 1, "candidate": 3, "page_recovery": 2, "vision": 4}
QUOTE_FIELDS = {"price", "product_size", "net_weight", "package_size", "package_weight", "moq", "order_note"}
BATCH_MODES = {"find_only", "packaging_inquiry"}
QUEUE_STATES = {"ready", "needs_image", "needs_review", "awaiting_approval", "waiting_reply", "followup", "writeback", "finished"}
REVISIT_DELAY = timedelta(minutes=30)
REVISIT_FIELDS = ("first_sent_at", "revisit_started_at", "revisit_checked_at", "revisit_decision")
REVISIT_LABELS = {
    "no_reply_after_revisit": "30分钟回看后仍未回复",
    "partial_after_revisit": "回看后仍有缺项",
    "manual_review": "商家回复口径待核对",
    "draft_followup": "只追问缺项",
    "complete": "商家已回复所需字段",
    "merchant_unavailable": "商家明确无法提供所需数据",
}
BATCH_SCHEMA = ("""CREATE TABLE IF NOT EXISTS batch (
    workbook_sha256 TEXT PRIMARY KEY, mode TEXT NOT NULL, pause_reason TEXT NOT NULL DEFAULT ''
)""", """CREATE TABLE IF NOT EXISTS batch_job (
    job TEXT PRIMARY KEY, workbook_sha256 TEXT NOT NULL, sheet_index INTEGER NOT NULL,
    source_row INTEGER NOT NULL, payload TEXT NOT NULL
)""", "CREATE INDEX IF NOT EXISTS batch_job_order ON batch_job(workbook_sha256, sheet_index, source_row)")
HANDOFF_SCHEMA = """
CREATE TABLE IF NOT EXISTS device_handoff (
    job TEXT, version INTEGER, prior_serial TEXT NOT NULL, serial TEXT NOT NULL,
    evidence TEXT NOT NULL, changed_at TEXT NOT NULL, PRIMARY KEY (job, version)
);
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS round (
    job TEXT, phase TEXT, digest TEXT NOT NULL, payload TEXT NOT NULL,
    approved_until TEXT, PRIMARY KEY (job, phase), UNIQUE (phase, digest)
);
CREATE TABLE IF NOT EXISTS receipt (
    job TEXT, phase TEXT, segment TEXT, evidence TEXT,
    PRIMARY KEY (job, phase, segment)
);
CREATE TABLE IF NOT EXISTS progress (
    job TEXT PRIMARY KEY, version INTEGER NOT NULL, paused INTEGER NOT NULL,
    payload TEXT NOT NULL
);
"""
BRANCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS budget (
    job TEXT, kind TEXT, used INTEGER NOT NULL, PRIMARY KEY (job, kind)
);
"""


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_object(path):
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    require(isinstance(value, dict), "参数 JSON 必须是对象")
    return value


def batch_layout(args):
    root = Path(args.output).resolve()
    process = root / "01-过程"
    result = root / "02-结果"
    images = process / "原图"
    evidence = process / "证据"
    for directory in (images, evidence, result):
        directory.mkdir(parents=True, exist_ok=True)
    return {"batch_dir": str(root), "manifest": str(process / "manifest.json"),
            "images_dir": str(images), "evidence_dir": str(evidence),
            "result_dir": str(result), "results_json": str(result / "results.json")}


def extract_image(args):
    rows = args.rows or [args.row]
    require(args.sheet > 0 and all(row > 0 for row in rows), "工作表序号和行号从 1 开始")
    require(len(rows) == len(set(rows)), "图片行号不能重复")
    index = None
    if args.column:
        require(re.fullmatch(r"[A-Za-z]{1,3}", args.column), "图片列必须是 Excel 列字母")
        index = _column_index(args.column.upper())
    with zipfile.ZipFile(args.workbook) as book:
        _, images = _read_sheet(book, args.sheet - 1)
    directory = Path(args.output).resolve()
    if not args.rows:
        return save_row_image(images, args.sheet, args.row, index, directory)
    results = []
    for row in rows:
        try:
            result = save_row_image(images, args.sheet, row, index, directory)
        except ValueError as error:
            result = {"error": str(error)}
        results.append({"row": row, **result})
    return {"sheet": args.sheet, "rows": results}


def save_row_image(images, sheet, row, index, directory):
    row_images = images.get(row, {})
    if index is not None:
        row_images = {index: row_images[index]} if index in row_images else {}
    require(len(row_images) == 1, "该行没有唯一原图，请指定准确图片列或补交原图")
    data, extension = next(iter(row_images.values()))
    require(extension != "ambiguous", "同一单元格关联多张不同图片，请补交原图")
    require(extension in {"png", "jpg", "gif", "bmp"}, "图片格式未识别")
    digest = hashlib.sha256(data).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"wb-s{sheet}-r{row}-{digest[:16]}.{extension}"
    if path.exists():
        require(path.read_bytes() == data, "已存在原图的字节与源文件不同")
    else:
        with path.open("xb") as output:
            output.write(data)
    return {"image": str(path), "sha256": digest, "bytes": len(data)}


def adb_executable(explicit):
    executable = "adb.exe" if os.name == "nt" else "adb"
    local_app_data = os.environ.get("LOCALAPPDATA")
    roots = [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT")]
    if local_app_data:
        roots.append(Path(local_app_data) / "Android" / "Sdk")
    standards = [Path(root) / "platform-tools" / executable for root in roots if root]
    candidates = (explicit,) if explicit else (*standards, shutil.which(executable))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise ValueError("未找到 ADB。请配置 ANDROID_HOME 或给出 --adb 的绝对路径")


def connector_setup(args):
    config_path = (Path(args.config).expanduser() if args.config else Path.home() / ".workbuddy" / "mcp.json").resolve()
    adb = Path(adb_executable(args.adb))
    require(adb.parent.name.lower() == "platform-tools", "请指定 Google Platform Tools 中的 adb")
    node = args.node or shutil.which("node.exe" if os.name == "nt" else "node")
    if not node:
        versions = config_path.parent / "binaries" / "node" / "versions"
        node = next((p for p in sorted(versions.glob("*/node.exe"), reverse=True) if p.is_file()), None)
    require(node and Path(node).is_file(), "未找到 Node.js，请安装 Node.js 20 以上或指定 --node")
    node = Path(node).resolve()
    npx = Path(args.npx).resolve() if args.npx else node.parent / "node_modules" / "npm" / "bin" / "npx-cli.js"
    require(npx.is_file(), "未找到 npx-cli.js，请指定实际路径 --npx")
    version = subprocess.check_output([str(node), "--version"], text=True, timeout=10).strip()
    require(re.match(r"v(\d+)\.", version) and int(version[1:].split(".")[0]) >= 20, "Node.js 版本至少为 20")
    subprocess.run([str(node), str(npx), "--version"], check=True, capture_output=True, timeout=15)
    template = Path(__file__).resolve().parent.parent / "assets" / "mobile-mcp.json"
    package_args = read_object(template)["mcpServers"]["mobile-mcp"]["args"]
    entry = {"command": str(node), "args": [str(npx), *package_args],
             "env": {"ANDROID_HOME": str(adb.parent.parent), "ANDROID_SDK_ROOT": str(adb.parent.parent)}}
    if args.apply:
        config = read_object(config_path) if config_path.exists() else {}
        servers = config.setdefault("mcpServers", {})
        require(isinstance(servers, dict), "mcpServers 格式无效，保留原配置")
        previous = servers.get("mobile-mcp", {})
        require(isinstance(previous, dict), "现有 mobile-mcp 配置格式无效")
        require(not previous or "@mobilenext/mobile-mcp" in json_text(previous.get("args", [])),
                "同名现有连接器不属于 Mobile MCP，请先核对配置")
        previous_env = previous.get("env", {})
        require(isinstance(previous_env, dict), "现有 mobile-mcp 环境变量无效")
        updated = previous | entry | {"env": previous_env | entry["env"]}
        if updated != previous:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            servers["mobile-mcp"] = updated
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=config_path.parent, delete=False) as output:
                temp = Path(output.name)
                try:
                    json.dump(config, output, ensure_ascii=False, indent=2)
                    output.write("\n")
                    output.close()
                    os.replace(temp, config_path)
                finally:
                    temp.unlink(missing_ok=True)
    return {"config": str(config_path), "adb": str(adb), "node_version": version,
            "applied": args.apply, "connector": "mobile-mcp"}


def adb_run(executable, *params):
    result = subprocess.run([executable, *params], capture_output=True, timeout=30)
    output = result.stdout.decode("utf-8", errors="replace").strip()
    error = result.stderr.decode("utf-8", errors="replace").strip()
    require(result.returncode == 0, error or output or "ADB 命令失败")
    return output


def check_devices(args):
    executable = adb_executable(args.adb)
    lines = adb_run(executable, "devices", "-l").splitlines()
    devices = [line.split() for line in lines[1:] if len(line.split()) >= 2]
    if not args.serial:
        return {"adb": executable, "devices": [{"serial": x[0], "state": x[1]} for x in devices]}
    require(re.fullmatch(r"[A-Za-z0-9_-]+", args.serial) and not args.serial.startswith("emulator-"),
            "请选择 USB 真机序列号")
    selected = next((x for x in devices if x[0] == args.serial and x[1] == "device"), None)
    require(selected, "登记真机离线或待授权")
    if not any(part.startswith("usb:") for part in selected[2:]):
        require(adb_run(executable, "-d", "get-serialno") == args.serial,
                "当前 USB 真机与登记序列号不符")
    package = adb_run(executable, "-s", args.serial, "shell", "pm", "path", "com.xunmeng.pinduoduo")
    require(package.startswith("package:"), "该真机未检测到拼多多")
    if args.action == "devices":
        return {"adb": executable, "serial": args.serial, "state": "device", "pinduoduo": True}
    path = Path(args.image).resolve(strict=True)
    require(path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".bmp"}, "不支持该手机图片扩展名")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    require(args.sha256 == digest, "原图摘要与登记值不一致")
    name = f"wb-sourcing-{digest[:24]}{path.suffix.lower()}"
    remote = f"/sdcard/Pictures/{name}"
    base = ("-s", args.serial)
    adb_run(executable, *base, "push", str(path), remote)
    remote_digest = adb_run(executable, *base, "shell", "sha256sum", remote).split()
    require(remote_digest and remote_digest[0] == digest, "手机端文件摘要未匹配")
    scan = adb_run(executable, *base, "shell", "content", "call", "--uri", "content://media/",
                   "--method", "scan_file", "--arg", remote)
    require("Exception" not in scan and "Permission Denial" not in scan, "原图已传输，但媒体索引请求失败")
    return {"remote": remote, "name": name, "sha256": digest, "scan_requested": True,
            "picker_verified": False}


def get_round(db, args):
    record = db.execute("SELECT * FROM round WHERE job=? AND phase=?", (args.job, args.phase)).fetchone()
    require(record is not None, "没有已冻结的发送包")
    return record


def receipt_state(db, job, phase):
    return {r[0]: r[1] for r in db.execute(
        "SELECT segment,evidence FROM receipt WHERE job=? AND phase=?", (job, phase))}


def import_batch(db, args):
    manifest = read_object(args.file)
    workbook = manifest.get("workbook_sha256")
    mode = manifest.get("mode")
    rows = manifest.get("rows")
    require(isinstance(workbook, str) and HEX.fullmatch(workbook), "批次需要源工作簿的 SHA-256")
    require(isinstance(mode, str) and mode in BATCH_MODES and isinstance(rows, list) and rows,
            "批次模式或任务行清单无效")
    digest = hashlib.sha256()
    with Path(args.workbook).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    require(digest.hexdigest() == workbook, "清单与源工作簿摘要不一致")
    existing = db.execute("SELECT mode FROM batch WHERE workbook_sha256=?", (workbook,)).fetchone()
    require(not existing or existing[0] == mode, "原批次运行模式不同，请先核对原批次")
    db.execute("INSERT OR IGNORE INTO batch(workbook_sha256,mode) VALUES (?,?)", (workbook, mode))
    added, seen = 0, set()
    for row in rows:
        names = ("sheet", "title", "source_url", "image_ref", "variant")
        require(isinstance(row, dict) and isinstance(row.get("sheet"), str) and row["sheet"].strip()
                and all(isinstance(row.get(name, ""), str) for name in names), "工作表名称或来源字段无效")
        sheet, number = row.get("sheet_index"), row.get("row")
        require(type(sheet) is int and sheet > 0 and type(number) is int and number > 0, "行号和表序号从 1 开始")
        job = f"{workbook}:{sheet}:{number}"
        require(job not in seen, f"清单出现重复行：{sheet}:{number}")
        seen.add(job)
        encoded = json_text(row)
        prior = db.execute("SELECT payload FROM batch_job WHERE job=?", (job,)).fetchone()
        require(not prior or prior[0] == encoded, f"原行来源已登记，请用检查点补充证据：{sheet}:{number}")
        if not prior:
            db.execute("INSERT INTO batch_job VALUES (?,?,?,?,?)", (job, workbook, sheet, number, encoded))
            added += 1
    return {"batch": workbook, "mode": mode, "added": added, "existing": len(seen) - added}


def batch_for_job(db, job):
    return db.execute("SELECT b.* FROM batch b JOIN batch_job j USING (workbook_sha256) WHERE j.job=?", (job,)).fetchone()


def aware_time(text):
    require(isinstance(text, str), "回访时间须为带时区的 ISO 8601 时间")
    value = datetime.fromisoformat(text)
    require(value.utcoffset() is not None, "回访时间必须包含时区")
    return value


def batch_queue(db, args):
    batch = db.execute("SELECT * FROM batch WHERE workbook_sha256=?", (args.batch,)).fetchone()
    require(batch, "请先登记原工作簿批次")
    if args.action != "queue":
        mode = args.mode if args.action == "batch-mode" else batch["mode"]
        reason = batch["pause_reason"]
        if args.action == "batch-pause":
            reason = args.reason.strip()
            require(reason, "请记录整批暂停原因")
        elif args.action == "batch-resume":
            reason = ""
        db.execute("UPDATE batch SET mode=?,pause_reason=? WHERE workbook_sha256=?", (mode, reason, args.batch))
        db.execute("UPDATE round SET approved_until=NULL WHERE job IN (SELECT job FROM batch_job WHERE workbook_sha256=?)",
                   (args.batch,))
        return {"batch": args.batch, "mode": mode, "pause_reason": reason}
    states, jobs, actions = {}, [], []
    now = datetime.now(timezone.utc)
    for row in db.execute("""SELECT j.job, j.payload AS source, p.payload, p.version, p.paused,
                             EXISTS(SELECT 1 FROM receipt r WHERE r.job=j.job AND r.evidence IS NULL) AS unknown
                             FROM batch_job j LEFT JOIN progress p USING (job)
                             WHERE workbook_sha256=? ORDER BY sheet_index, source_row""", (args.batch,)):
        checkpoint = json.loads(row["payload"] or "{}")
        state = checkpoint.get("queue_state", "ready")
        next_at = checkpoint.get("reply_at") if state == "waiting_reply" else None
        action = None
        if row["paused"]:
            state = "paused"
        elif row["unknown"]:
            state, action = "reconcile", "reconcile"
        elif state in {"ready", "writeback", "followup"}:
            action = state
        elif state == "waiting_reply":
            if checkpoint.get("revisit_started_at"):
                state = "revisit_in_progress"
                next_at = None
            elif not checkpoint.get("first_sent_at"):
                action = "revisit_arm"
                next_at = None
            elif aware_time(next_at) <= now:
                action = "revisit"
        states[state] = states.get(state, 0) + 1
        info = {"job": row["job"], "source": json.loads(row["source"]), "version": row["version"] or 0,
                "state": state, "action": None if batch["pause_reason"] else action, "reply_at": next_at,
                "reason": checkpoint.get("reason") or checkpoint.get("budget_stop")}
        jobs.append(info)
        if info["action"]:
            actions.append(info)
    priority = {"reconcile": 0, "writeback": 1, "followup": 2, "revisit": 3, "revisit_arm": 4, "ready": 5}
    actions.sort(key=lambda item: (priority[item["action"]], item["reply_at"] or ""))
    next_revisit_at = min((item["reply_at"] for item in jobs
                           if item["state"] == "waiting_reply" and item["reply_at"]), default=None)
    return {"batch": args.batch, "mode": batch["mode"], "pause_reason": batch["pause_reason"],
            "counts": states, "next": actions[0] if actions else None, "jobs": jobs,
            "next_revisit_at": None if batch["pause_reason"] else next_revisit_at}


def update_progress(db, args):
    old = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
    version = old["version"] if old else 0
    require(version == args.version, "进度版本已变化，请读取 status 后再操作")
    paused = bool(old["paused"]) if old else False
    payload = old["payload"] if old else "{}"
    if args.action == "checkpoint":
        updated = read_object(args.file)
        prior = json.loads(payload)
        for field in REVISIT_FIELDS:
            if field in prior:
                updated[field] = prior[field]
            else:
                updated.pop(field, None)
        if prior.get("first_sent_at"):
            updated["reply_at"] = prior["reply_at"]
            updated["reply_deadline"] = prior["reply_deadline"]
        if prior.get("revisit_started_at"):
            require(updated.get("queue_state", prior["queue_state"]) == "waiting_reply",
                    "请先保存回看结果或解除回看停点")
        if "queue_state" in prior:
            updated.setdefault("queue_state", prior["queue_state"])
        if "queue_state" in updated:
            require(updated["queue_state"] in QUEUE_STATES, "任务队列状态无效")
            if updated["queue_state"] == "waiting_reply":
                require(not prior.get("revisit_checked_at"), "单次回看已完成，不能再次排程")
                require(aware_time(updated.get("reply_at")) <= aware_time(updated.get("reply_deadline")),
                        "回访时间不能晚于截止时间")
            if updated["queue_state"] == "finished":
                require(isinstance(updated.get("writeback_evidence"), str) and updated["writeback_evidence"].strip(),
                        "结束前请登记 Excel 写回核验证据")
        if "quote_fields" in prior:
            updated.setdefault("quote_fields", prior["quote_fields"])
            if updated["quote_fields"] != prior["quote_fields"]:
                require(not receipt_state(db, args.job, "first"), "已尝试发送，原询价字段不能覆盖")
        if "reply_fields" in prior:
            updated.setdefault("reply_fields", prior["reply_fields"])
        if "reply_fields" in updated:
            original, scope = updated.get("quote_fields"), updated["reply_fields"]
            require(isinstance(original, dict) and isinstance(scope, dict) and scope and scope.keys() <= original.keys()
                    and all(isinstance(fields, list) and fields and isinstance(original[spec], list)
                            and all(isinstance(field, str) and field in original[spec] for field in fields)
                            for spec, fields in scope.items()), "回访范围只能缩小原询价清单")
        if "budget_stop" in prior:
            updated.setdefault("budget_stop", prior["budget_stop"])
        payload = json_text(updated)
    elif args.action == "reserve":
        require(not paused, "任务已暂停，请先核对停点")
        batch = batch_for_job(db, args.job)
        require(not batch or not batch["pause_reason"], "当前批次已暂停，请核对设备或账号后恢复")
        kind = args.kind
        row = db.execute("SELECT used FROM budget WHERE job=? AND kind=?", (args.job, kind)).fetchone()
        used = row[0] if row else 0
        limit = LIMITS[kind]
        if used < limit:
            db.execute("INSERT OR REPLACE INTO budget VALUES (?,?,?)", (args.job, kind, used + 1))
            db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?)",
                       (args.job, version + 1, paused, payload))
            return {"version": version + 1, "allowed": True, "kind": kind, "used": used + 1, "limit": limit}
        state = json.loads(payload)
        state["budget_stop"] = {"kind": kind, "used": used, "limit": limit}
        payload = json_text(state)
        paused = True
        db.execute("UPDATE round SET approved_until=NULL WHERE job=?", (args.job,))
    else:
        paused = args.action == "pause"
        if paused:
            db.execute("UPDATE round SET approved_until=NULL WHERE job=?", (args.job,))
    db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?)", (args.job, version + 1, paused, payload))
    result = {"version": version + 1, "paused": paused}
    if args.action == "reserve":
        result.update(allowed=False, kind=kind, used=used, limit=limit)
    return result


def reply_decision(db, job, observation, expired=False):
    first = receipt_state(db, job, "first")
    followup = receipt_state(db, job, "followup")
    if any(value is None for value in (*first.values(), *followup.values())):
        return {"next": "reconcile"}
    require(all(first.get(segment) for segment in SEGMENTS["first"]), "首包回执未齐，不能判定回复")
    status = observation.get("state")
    require(status in ("none", "anchored", "unverified"), "回复状态须为 none、anchored 或 unverified")
    if status == "unverified":
        return {"next": "manual_review", "reason": "回复无法绑定本轮会话锚点"}
    if status == "none":
        return {"next": "expired_no_reply" if expired else "wait"}
    evidence = observation.get("evidence")
    require(isinstance(evidence, str) and evidence.strip(), "已绑定回复必须记录证据")
    row = db.execute("SELECT payload FROM progress WHERE job=?", (job,)).fetchone()
    checkpoint = json.loads(row[0]) if row else {}
    requested = checkpoint.get("reply_fields", checkpoint.get("quote_fields"))
    require(isinstance(requested, dict) and requested, "请从原首包核对并登记各规格要求的 quote_fields")
    variants = observation.get("specs", {})
    require(isinstance(variants, dict) and variants.keys() <= requested.keys(), "回复规格不符合原询价清单")
    missing, conflicts, unavailable = {}, {}, {}
    for spec, required_fields in requested.items():
        require(spec.strip() and isinstance(required_fields, list) and required_fields
                and all(isinstance(name, str) and name in QUOTE_FIELDS for name in required_fields),
                "原询价清单的规格名或字段无效")
        fields = variants.get(spec, {})
        require(isinstance(fields, dict) and fields.keys() <= set(required_fields), "回复字段不符合原询价清单")
        require(all(value in ("confirmed", "missing", "conflict", "unavailable") for value in fields.values()),
                "字段状态须为 confirmed、missing、conflict 或 unavailable")
        for value, target in (("missing", missing), ("conflict", conflicts), ("unavailable", unavailable)):
            selected = sorted({name for name in required_fields if fields.get(name, "missing") == value})
            if selected:
                target[spec] = selected
    result = {"missing": missing, "conflicts": conflicts, "unavailable": unavailable, "evidence": evidence}
    if conflicts:
        return result | {"next": "manual_review"}
    if not missing:
        return result | {"next": "merchant_unavailable" if unavailable else "complete"}
    if expired:
        return result | {"next": "expired_partial"}
    if followup:
        return result | {"next": "wait_after_followup"}
    return result | {"next": "draft_followup"}


def arm_revisit(checkpoint, sent, now):
    require(sent <= now, "首包发送时间不能晚于当前时间")
    due = (sent + REVISIT_DELAY).astimezone(timezone.utc).isoformat()
    checkpoint.update(queue_state="waiting_reply", first_sent_at=sent.isoformat(),
                      reply_at=due, reply_deadline=due, reason="已询价，等待30分钟后回看")
    return due


def change_revisit(db, args):
    batch = batch_for_job(db, args.job)
    row = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
    require(batch and batch["mode"] == "packaging_inquiry" and not batch["pause_reason"],
            "仅处理已启用且未暂停的询价批次")
    require(row and not row["paused"] and row["version"] == args.version, "请使用未暂停任务的最新版本")
    checkpoint = json.loads(row["payload"])
    require(checkpoint.get("queue_state") == "waiting_reply" and not checkpoint.get("revisit_checked_at"),
            "任务无需再次回看")
    first = receipt_state(db, args.job, "first")
    followup = receipt_state(db, args.job, "followup")
    require(all(first.get(part) for part in SEGMENTS["first"]) and all(followup.values()),
            "先核对首包及未知发送回执")
    now = datetime.now(timezone.utc)
    if args.action == "revisit-arm":
        require(not checkpoint.get("first_sent_at"), "首包时间已经登记")
        arm_revisit(checkpoint, aware_time(args.sent_at), now)
    elif args.action == "revisit-start":
        require(checkpoint.get("first_sent_at") and aware_time(checkpoint["reply_at"]) <= now,
                "尚未到回看时间或首包时间未登记")
        claimed = db.execute("SELECT job FROM progress WHERE json_extract(payload, '$.revisit_started_at') IS NOT NULL").fetchone()
        require(not claimed, "账本已有回看停点，请先处理该停点")
        checkpoint["revisit_started_at"] = now.isoformat()
    else:
        require(checkpoint.get("revisit_started_at"), "先领取回看")
        if args.action == "revisit-finish":
            observation = read_object(args.file)
            evidence = observation.get("evidence")
            require(isinstance(evidence, str) and evidence.strip(), "请登记本次原会话核验证据")
            decision = reply_decision(db, args.job, observation)
            require(decision["next"] != "reconcile", "先核对未知发送回执")
            if decision["next"] == "wait":
                decision["next"] = "no_reply_after_revisit"
            elif decision["next"] == "wait_after_followup":
                decision["next"] = "partial_after_revisit"
            decision["evidence"] = evidence
            state = "followup" if decision["next"] == "draft_followup" else "writeback"
            if decision["next"] == "draft_followup" and args.read_only:
                decision["next"] = "partial_after_revisit"
                state = "writeback"
            checkpoint.update(queue_state=state, revisit_checked_at=now.isoformat(),
                              revisit_decision=decision | {"observation": observation},
                              reason=REVISIT_LABELS[decision["next"]])
            if state != "followup":
                db.execute("UPDATE round SET approved_until=NULL WHERE job=?", (args.job,))
        else:
            require(args.reason.strip(), "请记录本次未取得原会话证据的原因")
            checkpoint["reason"] = args.reason
        del checkpoint["revisit_started_at"]
    db.execute("UPDATE progress SET version=?,payload=? WHERE job=?",
               (args.version + 1, json_text(checkpoint), args.job))
    return {"version": args.version + 1, "checkpoint": checkpoint}


def latest_handoff(db, job):
    return db.execute("SELECT * FROM device_handoff WHERE job=? ORDER BY version DESC LIMIT 1", (job,)).fetchone()


def move_job(db, args):
    progress = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
    require(progress and progress["paused"] and progress["version"] == args.version,
            "先暂停任务，并使用最新进度版本交接")
    frozen = db.execute("SELECT payload FROM round WHERE job=? AND phase='first'", (args.job,)).fetchone()
    prior = json.loads(frozen[0]) if frozen else json.loads(progress["payload"])
    last = latest_handoff(db, args.job)
    current = last["serial"] if last else prior.get("serial")
    require(current == args.from_serial and args.serial != current, "原设备或目标设备有误")
    require(prior.get("buyer") and prior["buyer"] == args.buyer, "新手机必须登录原买家账号")
    if frozen:
        require(prior["conversation"] == args.conversation and prior["merchant"] == args.merchant
                and prior["goods_id"] == args.goods_id, "新手机无法核对原会话、商家和商品")
    require(bool(args.evidence.strip()), "缺少新设备的账号或原会话核验证据")
    version = args.version + 1
    db.execute("INSERT INTO device_handoff VALUES (?,?,?,?,?,?)",
               (args.job, version, current, args.serial, args.evidence, datetime.now(timezone.utc).isoformat()))
    db.execute("UPDATE progress SET version=? WHERE job=?", (version, args.job))
    db.execute("UPDATE round SET approved_until=NULL WHERE job=?", (args.job,))
    return {"serial": args.serial, "version": version, "paused": True}


def frozen_packet(db, args):
    packet = read_object(args.file)
    expected = {"serial", "buyer", "merchant", "conversation", "goods_id", "image_sha256", "link", "text"}
    if args.phase == "followup":
        expected -= {"image_sha256", "link"}
    require(set(packet) == expected and all(isinstance(v, str) and v.strip() for v in packet.values()),
            "发送包字段缺失或不符合约定")
    handoff = latest_handoff(db, args.job)
    require(not handoff or packet["serial"] == handoff["serial"], "发送包设备与交接设备不同")
    if args.phase == "first":
        require(HEX.fullmatch(packet["image_sha256"]) and packet["link"].startswith("https://"), "主图摘要或链接无效")
    else:
        initial = db.execute("SELECT payload FROM round WHERE job=? AND phase='first'", (args.job,)).fetchone()
        original = receipt_state(db, args.job, "first")
        require(initial and all(original.get(part) for part in SEGMENTS["first"]), "首包回执未齐，不能追问")
        prior = json.loads(initial[0])
        require(all(packet[key] == prior[key] for key in expected - {"text", "serial"})
                and (handoff or packet["serial"] == prior["serial"]), "追问目标与首包不一致")
    encoded = json_text(packet)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    old = db.execute("SELECT digest FROM round WHERE job=? AND phase=?", (args.job, args.phase)).fetchone()
    if old and old[0] == digest:
        return {"digest": digest, "changed": False}
    require(not receipt_state(db, args.job, args.phase), "已有发送尝试，发送包禁止替换")
    identity = {key: value for key, value in packet.items() if key != "serial"}
    for row in db.execute("SELECT payload FROM round WHERE phase=? AND job<>?", (args.phase, args.job)):
        other = json.loads(row[0])
        if all(other.get(key) == value for key, value in identity.items()):
            raise ValueError("相同发送包已在其他任务登记，请核对原任务")
    db.execute("INSERT OR REPLACE INTO round VALUES (?,?,?,?,NULL)", (args.job, args.phase, digest, encoded))
    return {"digest": digest, "changed": True}


def change_send_state(db, args):
    record = get_round(db, args)
    require(record["digest"] == args.digest, "发送包摘要已变化")
    receipts = receipt_state(db, args.job, args.phase)
    phase = args.phase
    handoff = latest_handoff(db, args.job)
    serial = handoff["serial"] if handoff else json.loads(record["payload"])["serial"]
    if args.action == "begin" or handoff:
        require(args.serial == serial, "当前设备与任务登记设备不同")
    if args.action in {"authorize", "begin"}:
        batch = batch_for_job(db, args.job)
        require(not batch or (batch["mode"] == "packaging_inquiry" and not batch["pause_reason"]),
                "当前批次仅找货或处于整批暂停，禁止发送")
    if args.action == "settle":
        require(args.segment in receipts and receipts[args.segment] is None, "此段无需对账或已确认")
        require(bool(args.evidence.strip()), "缺少本段新增回执证据")
        db.execute("UPDATE receipt SET evidence=? WHERE job=? AND phase=? AND segment=?",
                   (args.evidence, args.job, phase, args.segment))
        result = {"confirmed": args.segment}
        if args.segment != "text" or not batch_for_job(db, args.job):
            return result
        row = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
        checkpoint = json.loads(row["payload"]) if row else {}
        if phase == "first":
            now = datetime.now(timezone.utc)
            sent = aware_time(args.sent_at) if args.sent_at else now
            result["reply_at"] = arm_revisit(checkpoint, sent, now)
        elif checkpoint.get("queue_state") == "followup":
            checkpoint.update(queue_state="writeback", reason="缺项已追问一次，保留现有回复")
        else:
            return result
        version = (row["version"] if row else 0) + 1
        db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?)",
                   (args.job, version, row["paused"] if row else False, json_text(checkpoint)))
        return result | {"version": version}
    row = db.execute("SELECT paused,payload FROM progress WHERE job=?", (args.job,)).fetchone()
    require(not row or not row[0], "任务处于暂停状态")
    if row and phase == "followup":
        checkpoint = json.loads(row["payload"])
        if checkpoint.get("first_sent_at"):
            require(checkpoint.get("queue_state") in {"waiting_reply", "followup"}
                    and not checkpoint.get("revisit_started_at"), "当前状态不允许发送追问")
    require(all(value is not None for value in receipts.values()), "上一段结果未知，先核对原会话")
    remaining = [part for part in SEGMENTS[phase] if part not in receipts]
    require(remaining, "发送分段已齐全")
    now = datetime.now(timezone.utc)
    if args.action == "authorize":
        require(1 <= args.minutes <= 30, "授权期限必须为 1 至 30 分钟")
        deadline = (now + timedelta(minutes=args.minutes)).isoformat()
        db.execute("UPDATE round SET approved_until=? WHERE job=? AND phase=?", (deadline, args.job, phase))
        return {"approved_until": deadline}
    deadline = record["approved_until"]
    require(deadline and datetime.fromisoformat(deadline) > now, "发送包尚未确认或授权已过期")
    require(args.segment == remaining[0], "分段顺序不符或此段已发送")
    db.execute("INSERT INTO receipt VALUES (?,?,?,NULL)", (args.job, phase, args.segment))
    return {"segment": args.segment, "attempt_recorded": True}


def ledger(args):
    path = Path(args.db)
    if args.action == "init":
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA + HANDOFF_SCHEMA + BRANCH_SCHEMA)
        return {"ledger": str(path.resolve())}
    require(path.is_file(), "没有原任务账本。恢复任务时请迁移原账本")
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute(HANDOFF_SCHEMA)
        db.execute(BRANCH_SCHEMA)
        for statement in BATCH_SCHEMA:
            db.execute(statement)
        if args.action == "batch-import":
            return import_batch(db, args)
        if args.action in {"queue", "batch-pause", "batch-resume", "batch-mode"}:
            return batch_queue(db, args)
        if args.action == "handoff":
            return move_job(db, args)
        if args.action == "reply":
            observation = read_object(args.file)
            expired = datetime.now(timezone.utc) >= aware_time(observation["deadline"])
            return reply_decision(db, args.job, observation, expired)
        if args.action.startswith("revisit-"):
            return change_revisit(db, args)
        if args.action in {"checkpoint", "pause", "resume", "reserve"}:
            return update_progress(db, args)
        if args.action == "freeze":
            return frozen_packet(db, args)
        if args.action != "status":
            return change_send_state(db, args)
        row = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
        rounds = []
        for record in db.execute("SELECT * FROM round WHERE job=? ORDER BY phase", (args.job,)):
            rounds.append(dict(record) | {"payload": json.loads(record["payload"]),
                                          "receipts": receipt_state(db, args.job, record["phase"])})
        handoff = latest_handoff(db, args.job)
        budget = dict(db.execute("SELECT kind,used FROM budget WHERE job=?", (args.job,)))
        return {"version": row["version"] if row else 0, "paused": bool(row and row["paused"]),
                "checkpoint": json.loads(row["payload"]) if row else {}, "rounds": rounds,
                "handoff": dict(handoff) if handoff else None, "budget": budget}


def parse_args():
    parser = argparse.ArgumentParser(description="AI 找图 workflow helpers")
    actions = parser.add_subparsers(dest="action", required=True)
    layout = actions.add_parser("batch-layout")
    layout.add_argument("--output", required=True)
    image = actions.add_parser("image")
    image.add_argument("workbook")
    image.add_argument("--sheet", type=int, default=1)
    image_rows = image.add_mutually_exclusive_group(required=True)
    image_rows.add_argument("--row", type=int)
    image_rows.add_argument("--rows", type=int, nargs="+")
    image.add_argument("--column")
    image.add_argument("--output", required=True)
    for action in ("devices", "upload"):
        command = actions.add_parser(action)
        command.add_argument("--adb")
        command.add_argument("--serial", required=action == "upload")
        if action == "upload":
            command.add_argument("--image", required=True)
            command.add_argument("--sha256", required=True)
    setup = actions.add_parser("setup")
    for option in ("adb", "node", "npx", "config"):
        setup.add_argument(f"--{option}")
    setup.add_argument("--apply", action="store_true")
    for action in ("batch-import", "queue", "batch-pause", "batch-resume", "batch-mode"):
        command = actions.add_parser(action)
        command.add_argument("--db", required=True)
        if action == "batch-import":
            command.add_argument("--workbook", required=True)
            command.add_argument("--file", required=True)
        else:
            command.add_argument("--batch", required=True)
            if action == "batch-pause":
                command.add_argument("--reason", required=True)
            if action == "batch-mode":
                command.add_argument("--mode", choices=sorted(BATCH_MODES), required=True)
    for action in ("init", "status", "checkpoint", "pause", "resume", "reserve", "reply",
                   "revisit-arm", "revisit-start", "revisit-finish", "revisit-release",
                   "handoff", "freeze", "authorize", "begin", "settle"):
        command = actions.add_parser(action)
        command.add_argument("--db", required=True)
        if action != "init":
            command.add_argument("--job", required=True)
        if action in {"checkpoint", "pause", "resume", "reserve", "handoff"} or action.startswith("revisit-"):
            command.add_argument("--version", required=True, type=int)
        if action == "reserve":
            command.add_argument("--kind", required=True, choices=LIMITS)
        if action == "handoff":
            command.add_argument("--from-serial", required=True)
            command.add_argument("--buyer", required=True)
            command.add_argument("--merchant")
            command.add_argument("--conversation")
            command.add_argument("--goods-id")
        if action in {"checkpoint", "freeze", "reply", "revisit-finish"}:
            command.add_argument("--file", required=True)
        if action in {"settle", "revisit-arm"}:
            command.add_argument("--sent-at", required=action == "revisit-arm")
        if action == "revisit-release":
            command.add_argument("--reason", required=True)
        if action == "revisit-finish":
            command.add_argument("--read-only", action="store_true")
        if action in {"freeze", "authorize", "begin", "settle"}:
            command.add_argument("--phase", choices=SEGMENTS, default="first")
        if action in {"authorize", "begin", "settle"}:
            command.add_argument("--digest", required=True)
        if action == "authorize":
            command.add_argument("--minutes", type=int, default=15)
        if action in {"begin", "settle"}:
            command.add_argument("--segment", choices=SEGMENTS["first"], required=True)
        if action in {"authorize", "begin", "settle", "handoff"}:
            command.add_argument("--serial", required=action in {"begin", "handoff"})
        if action in {"settle", "handoff"}:
            command.add_argument("--evidence", required=True)
    return parser.parse_args()


def main():
    args = parse_args()
    try:
        if args.action == "batch-layout":
            result = batch_layout(args)
        elif args.action == "image":
            result = extract_image(args)
        elif args.action in {"devices", "upload"}:
            result = check_devices(args)
        elif args.action == "setup":
            result = connector_setup(args)
        else:
            result = ledger(args)
    except (OSError, ValueError, KeyError, ET.ParseError, sqlite3.Error,
            subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(json_text({"error": str(error)}))
        return 1
    print(json_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
