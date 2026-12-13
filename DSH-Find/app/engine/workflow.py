from __future__ import annotations

import argparse
import checks
import time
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
QUEUE_STATES = {"ready", "needs_image", "needs_review", "no_match", "awaiting_approval", "waiting_reply", "followup", "writeback", "finished"}
REVISIT_DELAY = timedelta(minutes=30)
COLLECT_INTERVAL = timedelta(minutes=10)
COLLECT_GROUP = 10
REVISIT_FIELDS = ('first_sent_at','revisit_started_at','revisit_checked_at','revisit_decision','collect_status','collect_visits','collected_at')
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
)""", "CREATE INDEX IF NOT EXISTS batch_job_order ON batch_job(workbook_sha256, sheet_index, source_row)",
"""CREATE TABLE IF NOT EXISTS question_route (
    job TEXT PRIMARY KEY, digest TEXT NOT NULL, chosen_at TEXT NOT NULL
)""", """CREATE TABLE IF NOT EXISTS send_attempt_time (
    job TEXT, phase TEXT, segment TEXT, started_ns INTEGER NOT NULL,
    PRIMARY KEY (job, phase, segment)
)""", "CREATE TABLE IF NOT EXISTS export_version (batch TEXT PRIMARY KEY,generation TEXT NOT NULL)")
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


INDEX_NAME = "00-索引.md"
SOURCE_DIR = "源表"


def file_digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def make_layout(root):
    root = Path(root).resolve()
    process = root / "01-过程"
    result = root / "02-结果"
    images = process / "原图"
    evidence = process / "证据"
    source = process / SOURCE_DIR
    for directory in (images, evidence, source, result):
        directory.mkdir(parents=True, exist_ok=True)
    return {"batch_dir": str(root), "manifest": str(process / "manifest.json"),
            "images_dir": str(images), "evidence_dir": str(evidence),
            "source_dir": str(source), "result_dir": str(result),
            "results_json": str(result / "results.json")}


def write_index(layout):
    root = Path(layout["batch_dir"])
    counts = {name: len([p for p in (root / name).rglob("*") if p.is_file()])
              for name in ("01-过程", "02-结果")}
    deliverables = sorted(str(p.relative_to(layout['result_dir'])) for p in Path(layout['result_dir']).rglob('*') if p.is_file())
    manifest = Path(layout["manifest"])
    sources = [p for p in Path(layout["source_dir"]).iterdir() if p.is_file()]
    lines = [f"# 批次索引：{root.name}", "",
             "优先打开 `02-结果/图文明细/商品图价与询价证据.xlsx`。原表副本供核对，写回不代表商家已回复。外发前检查截图隐私。", "",
             "| 位置 | 用途 | 状态 |", "| --- | --- | --- |",
             f"| `01-过程/manifest.json` | 任务清单：工作表与原始行 | {'已登记' if manifest.is_file() else '待生成'} |",
             f"| `01-过程/{SOURCE_DIR}` | 原始工作簿副本 | {'、'.join(p.name for p in sources) if sources else '未留存'} |",
             f"| `01-过程/原图` | 从源表提取的原图 | {len(list(Path(layout['images_dir']).iterdir()))} 个文件 |",
             f"| `01-过程/证据` | 图搜、规格、发送及回看证据 | {len(list(Path(layout['evidence_dir']).iterdir()))} 个文件 |",
             f"| `02-结果` | 图文明细、原表回填副本及核验记录 | {counts['02-结果']} 个文件 |", "",
             "## 交付内容", ""]
    lines += [f"- `{name}`" for name in deliverables] or ["- 尚未生成，处理完成后在此列出"]
    lines += ["", "## 规则", "",
              "- 新证据写入 `01-过程/证据`，结果只更新 `02-结果` 内同一文件。",
              "- 换电脑或换手机时整批复制两个目录，另附账号账本。",
              "- 重复上传同一工作簿时沿用本目录，已登记的行不覆盖。"]
    path = root / INDEX_NAME
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def batch_layout(args):
    layout = make_layout(args.output)
    layout["index"] = write_index(layout)
    return layout


def batch_new(args):
    workbook = Path(args.workbook).resolve(strict=True)
    require(workbook.suffix.lower() == ".xlsx", "请提交 .xlsx 源表")
    digest = file_digest(workbook)
    root = Path(args.root).resolve() if args.root else Path.cwd() / "批次"
    folder = root / f"{workbook.stem}-{digest[:8]}"
    layout = make_layout(folder)
    copied = Path(layout["source_dir"]) / workbook.name
    if copied.exists():
        require(file_digest(copied) == digest, "已存在的源表副本与本文件不同")
    else:
        shutil.copy2(workbook, copied)
        require(file_digest(copied) == digest, "源表副本校验失败")
    layout.update(index=write_index(layout), workbook_sha256=digest, source_copy=str(copied))
    return layout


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


def receipt_clock(db,job,cp):
    # RC1 sometimes received a model-supplied date from the previous year.
    # Correct only in the projection, without rewriting old receipts or their evidence.
    if not cp.get('first_sent_at') or cp.get('revisit_checked_at'):
        return cp
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='send_attempt_time'").fetchone():
        return cp
    row=db.execute("SELECT t.started_ns FROM send_attempt_time t JOIN receipt r USING(job,phase,segment) WHERE t.job=? AND t.phase='first' AND t.segment='text' AND r.evidence IS NOT NULL",(job,)).fetchone()
    if not row:
        return cp
    actual=datetime.fromtimestamp(row[0]/1e9,timezone.utc)
    try:
        delta=abs((actual-aware_time(cp['first_sent_at'])).total_seconds())
    except (ValueError,TypeError):
        delta=float('inf')
    if delta>86400:
        due=(actual+REVISIT_DELAY).isoformat()
        cp=dict(cp,first_sent_at=actual.isoformat(),reply_at=due,reply_deadline=due)
    return cp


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
    metrics={'asked':0,'complete_specs':0,'history':0,'missing_weight':0,'unconfirmed':0}
    attempts={}
    if batch['mode']=='packaging_inquiry':
        for receipt in db.execute("SELECT r.job,r.segment,r.evidence FROM receipt r JOIN batch_job j USING(job) WHERE j.workbook_sha256=? AND r.phase='first'",(args.batch,)):
            attempts.setdefault(receipt['job'],{})[receipt['segment']]=bool(receipt['evidence'])
    now = datetime.now(timezone.utc)
    for row in db.execute("""SELECT j.job, j.payload AS source, p.payload, p.version, p.paused,
                             EXISTS(SELECT 1 FROM receipt r WHERE r.job=j.job AND r.evidence IS NULL) AS unknown
                             FROM batch_job j LEFT JOIN progress p USING (job)
                             WHERE workbook_sha256=? ORDER BY sheet_index, source_row""", (args.batch,)):
        checkpoint = receipt_clock(db,row['job'],json.loads(row["payload"] or "{}"))
        state = checkpoint.get("queue_state", "ready")
        if state=='ready' and batch['mode']=='packaging_inquiry' and checkpoint.get('results') and not attempts.get(row['job'],{}).get('text'):
            state='needs_review'
            checkpoint['reason']='已保留旧记录，未确认本轮正文，请核实来源及估计值，勿重发'
        if row['paused'] and not checkpoint.get('reason'):
            checkpoint['reason']='已暂停，未记录原因。请在原行核对候选、规格和发送状态'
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
            elif checkpoint.get('collect_status')=='buffered':
                next_at=None
            elif aware_time(next_at) <= now:
                action = "revisit"
        states[state] = states.get(state, 0) + 1
        info = {"job": row["job"], "source": json.loads(row["source"]), "version": row["version"] or 0,
                "state": state, "action": None if batch["pause_reason"] else action, "reply_at": next_at,
                "reason": checkpoint.get("reason") or checkpoint.get("budget_stop")}
        if batch['mode']=='packaging_inquiry':
            receipts=attempts.get(row['job'],{})
            result=checkpoint.get('results') or {}
            specs=set(checkpoint.get('quote_fields') or result) | set(result)
            if set(checkpoint.get('quote_fields') or {})=={'可选规格'} and result:
                specs=set(result)-{'可选规格'}
            def has_value(spec,field):
                values=result.get(spec) or {}
                return checks.same_specs([spec],values.get('variant') or spec) and bool(checks.confirmed_measure(values,field))
            weight=bool(specs) and all(has_value(k,'package_weight') for k in specs)
            dimensions=bool(specs) and all(has_value(k,'package_size') for k in specs)
            complete=weight and dimensions
            asked=bool(receipts.get('text'))
            history=not asked and bool(result) and any(item.get('reply_photo') for item in result.values())
            attempt=next((v.get('reply') for v in result.values() if v.get('reply')),None)
            if not weight and attempt and checks.ambiguous_weight(attempt):
                info['weight_note']='未说明是否含包装'
            elif not weight and attempt and re.search(r'约|左右|大概|估计|差不多',attempt):
                info['weight_note']='仅有估重'
            metrics['asked']+=int(asked)
            metrics['complete_specs']+=int(complete)
            metrics['missing_weight']+=int(not weight and state!='no_match')
            metrics['history']+=int(history)
            metrics['unconfirmed']+=int(not asked)
            contact=('消息待核实，禁止重发' if False in receipts.values() else '本轮正文已确认' if asked else '历史回复，本轮未发问' if history else '仅部分消息已确认，正文未确认' if receipts else '本轮正文未确认')
            if not asked and receipts.get('card') and False not in receipts.values():
                contact='商品卡已确认，询价正文未确认'
            if state=='no_match':
                contact='未找到合适的商品，未询价'
            info.update(contact=contact,has_weight=weight,complete_specs=complete,asked=asked)
            if checkpoint.get('collect_status'):
                info.update(collect_status=checkpoint['collect_status'],collect_visits=checkpoint.get('collect_visits',0))
            if state in ('finished','writeback'):
                gaps=[]
                if not asked:
                    gaps.append(contact)
                if not dimensions:
                    gaps.append('未核准外箱长宽高')
                if not weight:
                    gaps.append('未核准含包装毛重'+('（'+info['weight_note']+'）' if info.get('weight_note') else ''))
                if gaps:
                    info['review_reason']='，'.join(gaps)
            if state=='paused' and row['unknown']:
                info['review_reason']='消息是否发出尚未确认，请先核对原会话，勿重发'
        jobs.append(info)
        if info["action"]:
            actions.append(info)
    priority = {"reconcile": 0, "writeback": 1, "followup": 2, "revisit": 3, "revisit_arm": 4, "ready": 5}
    # The portable first pass prefers fresh rows. CLI keeps its writeback-first policy.
    if getattr(args,'first_pass',False) and batch['mode']=='packaging_inquiry':
        priority.update(ready=1,writeback=5)
        if any(item.get('collect_status')=='active' and not item.get('collect_visits') and item['action']=='revisit' for item in actions):
            priority.update(revisit=1,ready=2,followup=3)
    actions.sort(key=lambda item: (priority[item["action"]], item["reply_at"] or ""))
    next_revisit_at = min((item["reply_at"] for item in jobs
                           if item["state"] == "waiting_reply" and item["reply_at"]), default=None)
    return {"batch": args.batch, "mode": batch["mode"], "pause_reason": batch["pause_reason"],
            "counts": states, "next": actions[0] if actions else None, "jobs": jobs,
            "inquiry_summary":metrics if batch['mode']=='packaging_inquiry' else None,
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
        for field in (*REVISIT_FIELDS, "verify"):
            if field in prior:
                updated[field] = prior[field]
            else:
                updated.pop(field, None)
        if prior.get("first_sent_at"):
            updated["reply_at"] = prior["reply_at"]
            updated["reply_deadline"] = prior["reply_deadline"]
        if prior.get('collect_status'):
            require(updated.get('queue_state') not in ('ready','followup'),'本组为只读回看，勿重新询价或追问')
            if prior['collect_status'] in ('buffered','active'):
                require(updated.get('queue_state')!='finished','本组正在回看，勿提前结案')
        if prior.get("revisit_started_at"):
            require(updated.get("queue_state", prior["queue_state"]) == "waiting_reply",
                    "请先保存回看结果或解除回看停点")
        if "queue_state" in prior:
            updated.setdefault("queue_state", prior["queue_state"])
        if "queue_state" in updated:
            require(updated["queue_state"] in QUEUE_STATES, "任务队列状态无效")
            if prior.get('queue_state')=='no_match':
                require(updated==prior,'该行已按未找到结束，仅明确补查时可重开')
            if updated['queue_state']=='no_match':
                require(not paused and not any(prior.get(k) or updated.get(k) for k in ('results','first_sent_at','revisit_decision','writeback_evidence')),
                        '有历史回复或已发记录，不能按未找到结束')
                require(not db.execute('SELECT 1 FROM round WHERE job=? UNION SELECT 1 FROM receipt WHERE job=?',(args.job,args.job)).fetchone(),'已有发送包或回执，不能改成未找到')
                require(updated.get('reason','').strip() and updated.get('evidence') and updated.get('match_result') in ('no_similar','spec_mismatch','empty_results'),'需要本行图搜证据和无合适商品的具体原因')
            if updated["queue_state"] == "waiting_reply":
                require(not prior.get("revisit_checked_at"), "单次回看已完成，不能再次排程")
                require(aware_time(updated.get("reply_at")) <= aware_time(updated.get("reply_deadline")),
                        "回访时间不能晚于截止时间")
            if updated["queue_state"] == "finished":
                evidence = updated.get("writeback_evidence")
                if not (isinstance(evidence, str) and evidence.strip()):
                    verified = updated.get("verify") or prior.get("verify")
                    require(isinstance(verified, dict) and verified.get("ok") is True
                            and verified.get("version") == version,
                            "结束前先运行 verify 回读核验，或登记写回证据")
                    updated["writeback_evidence"] = verified["detail"]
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
            cp=json.loads(payload)
            cp['reason']=getattr(args,'reason','') or cp.get('reason') or '本行暂停，请先核实候选与原会话，尚未核实的消息勿重发'
            payload=json_text(cp)
            db.execute("UPDATE round SET approved_until=NULL WHERE job=?", (args.job,))
        else:
            db.execute("DELETE FROM budget WHERE job=? AND kind IN ('navigation','observations','candidate_moves','search_start','uploaded','source_selected','album_match','result_seen','route_started','album_ready','product_seen')",(args.job,))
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
    require(all(first.get(segment) for segment in send_parts(db,job,'first')), "首包回执未齐，不能判定回复")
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
    if set(requested)=={'可选规格'} and isinstance(variants,dict) and '可选规格' in variants:
        require(not any(v=='confirmed' for v in variants['可选规格'].values()),'商家尚未说明对应款式，不可把不同规格标为已确认')
    if set(requested)=={'可选规格'} and isinstance(variants,dict) and variants and '可选规格' not in variants:
        verified={k for k,v in (checkpoint.get('results') or {}).items() if v.get('reply_photo') and checks.mentions(v.get('reply'),k)}
        require(verified and set(variants)<=verified,'未指定规格时请先按商家原话和截图逐款登记，再核对回复')
        requested={k:requested['可选规格'] for k in verified}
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


def open_collection(db,batch,now,*,tail=False):
    """Seal a wave in the ledger. No device actions or scheduler writes."""
    meta=db.execute('SELECT mode,pause_reason FROM batch WHERE workbook_sha256=?',(batch,)).fetchone()
    if not meta or meta['mode']!='packaging_inquiry' or meta['pause_reason']:
        return []
    pending=[]
    for r in db.execute('SELECT j.job,p.paused,p.payload FROM batch_job j LEFT JOIN progress p USING(job) WHERE j.workbook_sha256=? ORDER BY j.sheet_index,j.source_row',(batch,)):
        cp=json.loads(r['payload'] or '{}')
        if r['paused']:
            continue
        if cp.get('queue_state','ready')=='ready' and not cp.get('results') and tail:
            return []
        if cp.get('collect_status')!='buffered' or cp.get('queue_state')!='waiting_reply':
            continue
        first=receipt_state(db,r['job'],'first')
        if all(first.get(k) for k in send_parts(db,r['job'],'first')) and all(receipt_state(db,r['job'],'followup').values()):
            pending.append((r['job'],cp))
    if not tail and len(pending)<COLLECT_GROUP:
        return []
    sealed=[]
    for job,cp in pending[:COLLECT_GROUP]:
        cp.update(collect_status='active',reply_at=now.isoformat(),reply_deadline=(now+REVISIT_DELAY).isoformat(),reason='本组询价已发，等手机空闲后只读核对回复')
        db.execute('UPDATE progress SET version=version+1,payload=? WHERE job=?',(json_text(cp),job))
        sealed.append(job)
    return sealed


def revisit_text(cp,observation,spec):
    texts=observation.get('reply_by_spec') or {}
    raw=texts.get(spec) if isinstance(texts,dict) else None
    if not raw and list(cp.get('quote_fields') or {})==[spec]:
        raw=observation.get('reply')
    return raw.strip()[:320] if isinstance(raw,str) else ''


def persist_revisit(cp,observation,evidence):
    # Save the reply, its screenshot and the measurement assessment atomically.
    specs=observation.get('specs') or {}
    if not specs and len(cp.get('quote_fields',{}))==1:
        specs={next(iter(cp['quote_fields'])):{}}
    for spec,fields in specs.items():
        values=cp.setdefault('results',{}).setdefault(spec,{})
        if values.get('reply_photo') and values['reply_photo']!=evidence:
            values.setdefault('first_reply_photo',values['reply_photo'])
        values['reply_photo']=evidence
        raw=revisit_text(cp,observation,spec)
        if raw:
            values['reply']=raw
        # A disproved or qualified number must never be exported later as exact.
        for key in ('package_size','package_weight'):
            if values.get(key) and not checks.confirmed_measure(values,key):
                values[key]=''
        missing=[]
        for field,label in [('package_size','外箱尺寸'),('package_weight','含包装毛重')]:
            if fields.get(field)=='confirmed' and not checks.confirmed_measure(values,field):
                fields[field]='missing'
                missing.append(label)
            if fields.get(field)=='conflict':
                values[field]=''
        if missing:
            # Keep diagnostic text separate from the merchant's evidence. A later
            # verified measurement must not inherit a synthetic uncertainty marker.
            observation.setdefault('incomplete_values',{})[spec]=missing


def change_revisit(db, args):
    batch = batch_for_job(db, args.job)
    row = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
    require(batch and batch["mode"] == "packaging_inquiry" and not batch["pause_reason"],
            "仅处理已启用且未暂停的询价批次")
    require(row and not row["paused"] and row["version"] == args.version, "请使用未暂停任务的最新版本")
    checkpoint = receipt_clock(db,args.job,json.loads(row["payload"]))
    require(checkpoint.get('collect_status')!='buffered','本组未满十条，批尾先统一导出后再回看')
    require(checkpoint.get("queue_state") == "waiting_reply" and not checkpoint.get("revisit_checked_at"),
            "任务无需再次回看")
    first = receipt_state(db, args.job, "first")
    followup = receipt_state(db, args.job, "followup")
    require(all(first.get(part) for part in send_parts(db,args.job,'first')) and all(followup.values()),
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
            if observation.get('state')=='anchored' and getattr(args,'first_pass',False) and evidence.lower().endswith('.png'):
                persist_revisit(checkpoint,observation,evidence)
                decision=reply_decision(db,args.job,observation)
            grouped=checkpoint.get('collect_status')=='active'
            if grouped:
                require(args.read_only,'集中回看仅允许只读核实，不能自动发送')
                if decision['next']=='draft_followup' and decision.get('unavailable'):
                    decision['next']='merchant_unavailable'
                require(evidence not in (checkpoint.get('revisit_decision') or {}).get('evidence_list',[]) and evidence not in (*first.values(),*followup.values()),'回看必须使用本次新截图，不能沿用发送证据')
                decision['evidence_list']=[*(checkpoint.get('revisit_decision') or {}).get('evidence_list',[]),evidence]
                checkpoint['collect_visits']=checkpoint.get('collect_visits',0)+1
                checkpoint['collected_at']=now.isoformat()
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
            if grouped:
                deadline=aware_time(checkpoint['reply_deadline'])
                again=decision['next'] in ('no_reply_after_revisit','partial_after_revisit')
                if again and now<deadline and checkpoint['collect_visits']<4:
                    checkpoint.pop('revisit_checked_at',None)
                    checkpoint.update(queue_state='waiting_reply',reply_at=min(now+COLLECT_INTERVAL,deadline).isoformat(),reason='暂无完整回复，已保留本次证据，等待下一轮只读回看')
                else:
                    checkpoint['collect_status']='closed'
                    if decision['next']=='manual_review':
                        checkpoint.update(queue_state='needs_review',reason='商家回复与原规格或证据不一致，需人工核实')
            if state != "followup":
                db.execute("UPDATE round SET approved_until=NULL WHERE job=?", (args.job,))
        else:
            require(args.reason.strip(), "请记录本次未取得原会话证据的原因")
            checkpoint["reason"] = args.reason
            if checkpoint.get('collect_status')=='active':
                deadline=aware_time(checkpoint['reply_deadline'])
                if now>=deadline:
                    checkpoint.update(collect_status='closed',queue_state='needs_review',reason='无法核对原会话，保留人工复核。'+args.reason)
                else:
                    checkpoint['reply_at']=min(deadline,now+COLLECT_INTERVAL).isoformat()
        del checkpoint["revisit_started_at"]
    db.execute("UPDATE progress SET version=?,payload=? WHERE job=?",
               (args.version + 1, json_text(checkpoint), args.job))
    return {"version": args.version + 1, "checkpoint": checkpoint}


def find_evidence(batch_dir, name):
    for base in ("01-过程/证据", "01-过程", ""):
        candidate = Path(batch_dir) / base / name
        if candidate.is_file():
            return candidate
    return None


def verified_files(result,data=None):
    if data is None:
        data=read_object(result/'results.json')
    books=[p for p in result.iterdir() if p.suffix.lower()=='.xlsx' and p.is_file() and p.stat().st_size>0]
    if data.get('excel_sha256'):
        require(len(books)==1 and file_digest(books[0])==data['excel_sha256'],'原表副本已变化，请先另存您的修改')
    require(books,'02-结果 缺少已保存的 Excel 副本')
    if data.get('visual_sha256'):
        visual=result/'图文明细'/'商品图价与询价证据.xlsx'
        require(visual.is_file() and file_digest(visual)==data['visual_sha256'],'图文结果已变化，请先另存您的修改')
    return data,books


def verify_writeback(db, args, checked_files=None):
    batch_dir = Path(args.batch_dir).resolve()
    process, result = batch_dir / "01-过程", getattr(args,'staged',batch_dir / "02-结果")
    require(process.is_dir() and result.is_dir(), "批次目录缺少 01-过程 或 02-结果，先运行 batch-layout")
    stray = sorted(p.name for p in batch_dir.iterdir() if p.is_file() and p.name != INDEX_NAME)
    require(not stray, f"批次根目录只允许索引文件，请把交付放入 02-结果：{'、'.join(stray)}")
    summary = result / "results.json"
    require(summary.is_file(), "02-结果 缺少 results.json")
    data = checked_files[0] if checked_files else json.loads(summary.read_text(encoding="utf-8-sig"))
    require(isinstance(data.get("jobs"), list), "results.json 结构无效")
    number = int(args.job.rsplit(":", 1)[1])
    matched = [item for item in data["jobs"] if item.get("row") == number and item.get("job", args.job) == args.job]
    require(matched, f"results.json 中没有第 {number} 行")
    names = sorted({value for item in matched for key, value in item.items()
                    if key.endswith("_image") and isinstance(value, str) and value.strip()})
    missing = [name for name in names if not find_evidence(batch_dir, name)]
    require(not missing, f"结果引用的证据不存在：{'、'.join(missing)}")
    _,books=checked_files or verified_files(result,data)
    readback = args.readback.strip()
    require(readback, "请记录本次表格回读结果，例如表名、单元格区域和图片锚点")
    row = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
    require((row["version"] if row else 0) == args.version and not (row and row["paused"]),
            "请使用未暂停任务的最新版本")
    detail = (f"{books[0].name} / 第{number}行 results.json 与 {len(names)} 项证据已核实 / "
              f"交付目录 {result.name} / 回读：{readback}")
    checkpoint = json.loads(row["payload"]) if row else {}
    checkpoint["verify"] = {"ok": True, "detail": detail, "checked_at": datetime.now(timezone.utc).isoformat(),
                            "version": args.version + 1, "excel": books[0].name, "evidence": names}
    db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?)",
               (args.job, args.version + 1, bool(row and row["paused"]), json_text(checkpoint)))
    return {"version": args.version + 1, "ok": True, "detail": detail}


def schedule_plan(db, args):
    batch = db.execute("SELECT * FROM batch WHERE workbook_sha256=?", (args.batch,)).fetchone()
    require(batch, "请先登记原工作簿批次")
    require(not batch["pause_reason"], "批次已暂停，恢复后再安排回看")
    waiting = []
    for row in db.execute("""SELECT j.job, j.source_row, p.payload FROM batch_job j
                             LEFT JOIN progress p USING (job) WHERE j.workbook_sha256=? AND COALESCE(p.paused,0)=0
                             AND NOT EXISTS (SELECT 1 FROM receipt r WHERE r.job=j.job AND r.evidence IS NULL)""", (args.batch,)):
        checkpoint = receipt_clock(db,row['job'],json.loads(row["payload"] or "{}"))
        if (checkpoint.get('collect_status')!='buffered' and checkpoint.get("queue_state") == "waiting_reply" and checkpoint.get("reply_at")
                and not checkpoint.get("revisit_started_at") and not checkpoint.get("revisit_checked_at")):
            waiting.append((aware_time(checkpoint["reply_at"]), row["job"], row["source_row"]))
    require(waiting, "没有等待回看的行")
    waiting.sort()
    due, job, number = waiting[0]
    pending = [item[2] for item in waiting]
    name = Path(args.batch_dir).name if args.batch_dir else args.batch[:8]
    return {"due_at": due.isoformat(), "scheduled_at": due.astimezone().isoformat(timespec="minutes"),
            "job": job, "row": number, "waiting_rows": pending, "waiting_count": len(waiting),
            "name": f"AI 找图 · {name} 单次回看", "db": str(Path(args.db).resolve()),
            "batch": args.batch, "batch_dir": str(Path(args.batch_dir).resolve()) if args.batch_dir else "",
            "command": f"python -X utf8 scripts/workflow.py revisit-start --db <账本> --job {job} --version <最新版本>"}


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
    state=db.execute('SELECT payload FROM progress WHERE job=?',(args.job,)).fetchone()
    require(not state or json.loads(state[0]).get('queue_state')!='no_match','未找到合适的商品，不允许创建发送包')
    packet = read_object(args.file)
    expected = {"serial", "buyer", "merchant", "conversation", "goods_id", "image_sha256", "link", "text"}
    if args.phase == "followup":
        expected -= {"image_sha256", "link"}
    elif 'route' in packet:
        expected=(expected-{'link'})|{'route','title','target'}
        require(packet['route'] in ('card','query'),'未知商品咨询路径')
        cp=json.loads(state[0]) if state else {}
        require(cp.get('quote_fields') and list(cp['quote_fields'])==[packet.get('target')] and cp.get('candidate',{}).get('title')==packet.get('title'),'首包必须绑定本行商品和询问规格')
        require('包装' in packet.get('text','') and '毛重' in packet['text'] and re.search('长×宽×高|长宽高|尺寸',packet['text']) and not re.search('https?://|www\\.',packet['text'],re.I),'只能发送单件外箱尺寸和毛重问题')
    require(set(packet) == expected and all(isinstance(v, str) and v.strip() for v in packet.values()),
            "发送包字段缺失或不符合约定")
    handoff = latest_handoff(db, args.job)
    require(not handoff or packet["serial"] == handoff["serial"], "发送包设备与交接设备不同")
    if args.phase == "first":
        require(HEX.fullmatch(packet['image_sha256']) and ('route' in packet or packet['link'].startswith('https://')), '主图摘要或链接无效')
    else:
        initial = db.execute("SELECT payload FROM round WHERE job=? AND phase='first'", (args.job,)).fetchone()
        original = receipt_state(db, args.job, "first")
        require(initial and all(original.get(part) for part in send_parts(db,args.job,'first')), "首包回执未齐，不能追问")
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
        if args.phase=='first' and packet.get('route') and other.get('route'):
            # Changing wording or question order must not let the same inquiry through twice.
            same=all(other.get(k)==packet[k] for k in ('buyer','merchant','image_sha256'))
            if same and (other.get('goods_id')==packet['goods_id'] or other.get('title')==packet['title']) and checks.same_specs([packet['target']],other.get('target')):
                raise ValueError('相同发送包已在其他任务登记，请核对原任务')
        if all(other.get(key) == value for key, value in identity.items()):
            raise ValueError("相同发送包已在其他任务登记，请核对原任务")
    db.execute("INSERT OR REPLACE INTO round VALUES (?,?,?,?,NULL)", (args.job, args.phase, digest, encoded))
    return {"digest": digest, "changed": True}


def send_parts(db, job, phase):
    if phase=='first':
        row=db.execute("SELECT payload FROM round WHERE job=? AND phase='first'",(job,)).fetchone()
        route=json.loads(row[0]).get('route') if row else None
        if route=='card':return ('card','text')
        if route=='query':return ('text',)
    # RC6 and earlier: retain historical segment identities for reconciliation only.
    if phase=='first' and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='question_route'").fetchone():
        route=db.execute("SELECT 1 FROM question_route q JOIN round r ON r.job=q.job AND r.digest=q.digest WHERE q.job=? AND r.phase='first'",(job,)).fetchone()
        if route:
            return ('link','text')
    return SEGMENTS[phase]


def choose_question(db,args):
    record=get_round(db,args)
    packet=json.loads(record['payload'])
    require(args.phase=='first' and record['digest']==args.digest,'请核对本行原始询价内容')
    require('route' not in packet,'商品卡或规格咨询不能切换到旧链接路径')
    batch=batch_for_job(db,args.job)
    require(batch and batch['mode']=='packaging_inquiry' and not batch['pause_reason'],'批次未启用或已暂停')
    row=db.execute('SELECT paused,payload FROM progress WHERE job=?',(args.job,)).fetchone()
    require(row and not row['paused'],'请先核对并恢复当前行')
    fields=json.loads(row['payload']).get('quote_fields') or {}
    require(fields and all(k.strip() and checks.mentions(packet['text'],k) for k in fields),'询价正文必须包含全部已登记规格')
    require('毛重' in packet['text'] and '包装' in packet['text'] and re.search('长宽高|尺寸',packet['text']),'正文须明确询问含包装毛重和长宽高')
    receipts=receipt_state(db,args.job,'first')
    require(not receipts or set(receipts)=={'link'} and receipts['link'],'已有后续尝试或未知回执，禁止更改路径')
    db.execute('INSERT OR REPLACE INTO question_route VALUES (?,?,?)',(args.job,args.digest,datetime.now(timezone.utc).isoformat()))
    db.execute("UPDATE round SET approved_until=NULL WHERE job=? AND phase='first'",(args.job,))
    return segment_status('first',receipts,('link','text'))


def segment_status(phase, receipts,parts=None):
    labels={'card':'已核对的商品卡','link':'历史商品链接','image':'参考图','text':'询价正文'}
    for part in parts or SEGMENTS[phase]:
        if part not in receipts:
            return {'next_segment':part,'hint':'下一段为'+labels[part]}
        if not receipts[part]:
            return {'next_segment':None,'hint':labels[part]+'回执待核对，禁止重发'}
    return {'next_segment':None,'hint':'该轮回执已齐，禁止重发'}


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
        if args.evidence.lower().endswith(('.png','.jpg','.jpeg')):
            require(not db.execute('SELECT 1 FROM receipt WHERE job=? AND evidence=?',(args.job,args.evidence)).fetchone(),'同一截图不能确认不同消息，请重新核实新增消息')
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
            if getattr(args,'collect',False):
                checkpoint.update(collect_status='buffered',collect_visits=0,reason='正文已确认，满十条或批尾集中收取反馈')
                result.update(reply_at=None,collect_status='buffered')
        elif checkpoint.get("queue_state") == "followup":
            checkpoint.update(queue_state="writeback", reason="缺项已追问一次，保留现有回复")
        else:
            return result
        version = (row["version"] if row else 0) + 1
        db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?)",
                   (args.job, version, row["paused"] if row else False, json_text(checkpoint)))
        if phase=='first' and checkpoint.get('collect_status')=='buffered':
            sealed=open_collection(db,args.batch,now)
            if args.job in sealed:
                version+=1
                result.update(collect_status='active',collection_due=True,reply_at=now.isoformat())
        return result | {"version": version}
    row = db.execute("SELECT paused,payload FROM progress WHERE job=?", (args.job,)).fetchone()
    require(not row or not row[0], "任务处于暂停状态")
    if row and phase == "followup":
        checkpoint = json.loads(row["payload"])
        if checkpoint.get("first_sent_at"):
            require(checkpoint.get("queue_state") in {"waiting_reply", "followup"}
                    and not checkpoint.get("revisit_started_at"), "当前状态不允许发送追问")
    require(all(value is not None for value in receipts.values()), "上一段结果未知，先核对原会话")
    remaining = [part for part in send_parts(db,args.job,phase) if part not in receipts]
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
    started_ns=time.time_ns()
    db.execute("INSERT INTO receipt VALUES (?,?,?,NULL)", (args.job, phase, args.segment))
    db.execute('INSERT INTO send_attempt_time VALUES (?,?,?,?)',(args.job,phase,args.segment,started_ns))
    if hasattr(args,'prior_bubbles'):
        db.execute('INSERT OR REPLACE INTO budget VALUES (?,?,?)',(args.job,'before_'+phase+'_'+args.segment,args.prior_bubbles))
    return {"segment": args.segment, "attempt_recorded": True,'started_ns':started_ns}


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
        if args.action == 'collect-flush':
            return open_collection(db,args.batch,datetime.now(timezone.utc),tail=True)
        if args.action == "schedule-plan":
            return schedule_plan(db, args)
        if args.action == "verify":
            return verify_writeback(db, args)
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
        if args.action == 'question-route':
            return choose_question(db,args)
        if args.action == "freeze":
            return frozen_packet(db, args)
        if args.action != "status":
            return change_send_state(db, args)
        row = db.execute("SELECT * FROM progress WHERE job=?", (args.job,)).fetchone()
        rounds = []
        for record in db.execute("SELECT * FROM round WHERE job=? ORDER BY phase", (args.job,)):
            rounds.append(dict(record) | {"payload": json.loads(record["payload"]),"parts":send_parts(db,args.job,record['phase']),
                                          'attempt_ns':dict(db.execute('SELECT segment,started_ns FROM send_attempt_time WHERE job=? AND phase=?',(args.job,record['phase']))),
                                          "receipts": receipt_state(db, args.job, record["phase"])})
        handoff = latest_handoff(db, args.job)
        budget = dict(db.execute("SELECT kind,used FROM budget WHERE job=?", (args.job,)))
        return {"version": row["version"] if row else 0, "paused": bool(row and row["paused"]),
                "checkpoint": receipt_clock(db,args.job,json.loads(row["payload"])) if row else {}, "rounds": rounds,
                "handoff": dict(handoff) if handoff else None, "budget": budget}


def parse_args():
    parser = argparse.ArgumentParser(description="AI 找图 workflow helpers")
    actions = parser.add_subparsers(dest="action", required=True)
    layout = actions.add_parser("batch-layout")
    layout.add_argument("--output", required=True)
    new = actions.add_parser("batch-new")
    new.add_argument("--workbook", required=True)
    new.add_argument("--root")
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
    for action in ("batch-import", "queue", "batch-pause", "batch-resume", "batch-mode", "schedule-plan"):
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
            if action == "schedule-plan":
                command.add_argument("--batch-dir")
    for action in ("init", "status", "checkpoint", "pause", "resume", "reserve", "reply",
                   "revisit-arm", "revisit-start", "revisit-finish", "revisit-release", "verify",
                   "handoff", "freeze", "authorize", "begin", "settle"):
        command = actions.add_parser(action)
        command.add_argument("--db", required=True)
        if action != "init":
            command.add_argument("--job", required=True)
        if action in {"checkpoint", "pause", "resume", "reserve", "handoff", "verify"} or action.startswith("revisit-"):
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
        if action == "verify":
            command.add_argument("--batch-dir", required=True)
            command.add_argument("--readback", required=True)
        if action in {"freeze", "authorize", "begin", "settle"}:
            command.add_argument("--phase", choices=SEGMENTS, default="first")
        if action in {"authorize", "begin", "settle"}:
            command.add_argument("--digest", required=True)
        if action == "authorize":
            command.add_argument("--minutes", type=int, default=15)
        if action in {"begin", "settle"}:
            command.add_argument("--segment", choices=(*SEGMENTS['first'],'card'), required=True)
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
        elif args.action == "batch-new":
            result = batch_new(args)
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
