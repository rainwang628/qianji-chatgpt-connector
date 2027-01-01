#!/usr/bin/env python3
"""钱迹未加标签账单周期监测（只读，不修改账单与缓存库）。

阅读导览：从文件底部 ``if __name__ == "__main__"`` 的参数解析看起，流程为
``parse_types`` → ``load_state`` → ``query_untagged`` → ``build_message`` →
``call_notify`` → ``save_state`` → ``emit``。核心流程集中在 ``run_check``。

用途：在每日云端同步之外，按周/月检查最近一段窗口内是否出现未加标签的
普通收支账单；仅对「尚未提醒过」的账单推送一次提醒，避免每周重复打扰。

运行：.venv/bin/python scripts/check_untagged.py [--days 30] [--types 0,1] [--dry-run]
配置（均可通过命令行覆盖）：
  QIANJI_DB_PATH        只读缓存库路径，默认 <ROOT>/.private/qianji.db
  QIANJI_CHECK_DAYS     回看天数，默认 30
  QIANJI_CHECK_TYPES    监测的账单 type 列表，默认 0,1（普通支出、普通收入）
  QIANJI_CHECK_LOG      JSON 行日志路径，默认 <ROOT>/logs/check-untagged.log
  QIANJI_CHECK_STATE    去重状态文件路径，默认 <ROOT>/logs/check-untagged-state.json
  QIANJI_NOTIFY_SCRIPT  全机推送网关 notify 的绝对路径；未设置则只记日志不推送
  QIANJI_CHECK_GROUP    推送分组，默认 qianji
口径：标签取 bills.raw_json.extra.tags 非空即视为已加标签；时间取 bills.time
（Unix 秒，按 TZ=Asia/Shanghai 展示）。只设窗口下限、不设上限，避免钱迹中
个别未来时间的账单被漏检。失败语义：读库失败、推送失败均返回退出码 1，
推送失败时不提交去重状态，保证下一周期仍会提醒。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / ".private" / "qianji.db"
DEFAULT_LOG = ROOT / "logs" / "check-untagged.log"
DEFAULT_STATE = ROOT / "logs" / "check-untagged-state.json"
DEFAULT_DAYS = 30
DEFAULT_TYPES = "0,1"
DEFAULT_GROUP = "qianji"
MAX_STATE_IDS = 1000
PREVIEW_LIMIT = 5
REMARK_LIMIT = 30


def parse_types(raw: str) -> set[int]:
    """把逗号分隔的账单 type 字符串解析为整数集合；空值或非法值直接报错。"""
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    if not parts:
        raise ValueError("监测类型不能为空")
    try:
        return {int(p) for p in parts}
    except ValueError as exc:
        raise ValueError(f"监测类型必须为逗号分隔的整数：{raw!r}") from exc


def load_state(path: Path) -> dict:
    """读取去重状态；首次运行或文件损坏时返回空状态，不吞掉数据本身。"""
    if not path.exists():
        return {"notified_bill_ids": [], "last_run_at": None, "last_hit_count": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("状态文件根节点不是对象")
        ids = data.get("notified_bill_ids")
        return {
            "notified_bill_ids": [str(i) for i in ids] if isinstance(ids, list) else [],
            "last_run_at": data.get("last_run_at"),
            "last_hit_count": int(data.get("last_hit_count") or 0),
        }
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError(f"去重状态读取失败：{path}（{exc}）") from exc


def save_state(path: Path, state: dict) -> None:
    """原子写入去重状态，避免中断留下半截 JSON 导致下轮漏提醒。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def query_untagged(db: Path, days: int, types: set[int], now: datetime) -> list[dict]:
    """只读查询窗口内指定类型且 extra.tags 为空的账单，按时间倒序返回。

    只按账单发生时间过滤下限；上限不设，以兼容钱迹中个别未来时间的记录。
    """
    cutoff = int(now.timestamp()) - days * 86400
    placeholders = ",".join("?" for _ in types)
    sql = (
        "SELECT id, time, type, money, raw_json FROM bills "
        f"WHERE time >= ? AND type IN ({placeholders}) "
        "ORDER BY time DESC"
    )
    uri = f"file:{db}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=15) as conn:
        rows = conn.execute(sql, (cutoff, *sorted(types))).fetchall()

    hits = []
    for bill_id, ts, bill_type, money, raw_json in rows:
        try:
            raw = json.loads(raw_json or "{}")
        except (TypeError, ValueError):
            raw = {}
        extra = raw.get("extra") or {}
        tags = extra.get("tags") or []
        if tags:
            continue
        dt = datetime.fromtimestamp(int(ts)).astimezone()
        hits.append({
            "id": str(bill_id),
            "date": dt.strftime("%Y-%m-%d %H:%M"),
            "type": int(bill_type),
            "money": round(float(money or 0), 2),
            "remark": str(raw.get("remark") or ""),
        })
    return hits


def build_message(hits: list[dict], days: int) -> tuple[str, str]:
    """生成推送标题与正文；正文只列前若干笔并截断备注，减少外发隐私面积。"""
    total = round(sum(h["money"] for h in hits), 2)
    title = f"钱迹：近 {days} 天有 {len(hits)} 笔账单未加标签"
    lines = [f"共 {len(hits)} 笔，合计 ¥{total:.2f}，请到钱迹补标签："]
    for h in hits[:PREVIEW_LIMIT]:
        remark = h["remark"].replace("\n", " ").strip()
        if len(remark) > REMARK_LIMIT:
            remark = remark[:REMARK_LIMIT] + "…"
        lines.append(f"- {h['date']} ¥{h['money']:.2f} {remark}".rstrip())
    if len(hits) > PREVIEW_LIMIT:
        lines.append(f"… 其余 {len(hits) - PREVIEW_LIMIT} 笔见本机日志")
    return title, "\n".join(lines)


def call_notify(script: Path, title: str, body: str, group: str) -> tuple[bool, str]:
    """调用全机推送网关；返回 (是否成功, 结果摘要)，不输出凭据或原始异常栈。"""
    if not script:
        return False, "未设置 QIANJI_NOTIFY_SCRIPT，跳过推送"
    try:
        proc = subprocess.run(
            [str(script), "--title", title, "--body", body, "--group", group, "--kind", "todo"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or f"退出码 {proc.returncode}").strip()[:300]
    return True, "ok"


def emit(record: dict, log_path: Path, pretty: bool = False) -> None:
    """追加一行 JSON 日志并打印到标准输出。"""
    line = json.dumps(record, ensure_ascii=False)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    print(json.dumps(record, ensure_ascii=False, indent=2) if pretty else line, flush=True)


def run_check(args: argparse.Namespace) -> tuple[dict, int]:
    """执行一次监测；返回 (结果记录, 退出码)。dry-run 不写状态、日志与推送。"""
    now = datetime.now().astimezone()
    record = {
        "ts": now.isoformat(timespec="seconds"),
        "ok": False,
        "window_days": args.days,
        "types": sorted(args.types),
        "dry_run": args.dry_run,
    }

    try:
        state = load_state(args.state)
    except RuntimeError as exc:
        record["error"] = str(exc)
        return record, 1

    try:
        hits = query_untagged(args.db, args.days, args.types, now)
    except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
        return record, 1

    notified_before = set(state["notified_bill_ids"])
    new_hits = [h for h in hits if h["id"] not in notified_before]
    record.update({
        "scanned_untagged": len(hits),
        "new_untagged": len(new_hits),
        "sample": new_hits[:PREVIEW_LIMIT],
    })

    if args.dry_run:
        record["ok"] = True
        record["notify"] = "skipped:dry-run"
        print(json.dumps(record, ensure_ascii=False, indent=2) if args.pretty
              else json.dumps(record, ensure_ascii=False), flush=True)
        return record, 0

    if new_hits and not args.no_notify:
        title, body = build_message(new_hits, args.days)
        ok, detail = call_notify(args.notify, title, body, args.group)
        record["notify"] = "ok" if ok else "failed"
        record["notify_detail"] = detail if not ok else None
        if not ok:
            record["error"] = f"推送失败：{detail}"
            emit(record, args.log)
            return record, 1

    # 仅在检查成功且（无新命中 / 推送成功 / 显式关闭推送）时提交去重状态
    merged = list(notified_before | {h["id"] for h in new_hits})
    state["notified_bill_ids"] = merged[-MAX_STATE_IDS:]
    state["last_run_at"] = record["ts"]
    state["last_hit_count"] = len(hits)
    try:
        save_state(args.state, state)
    except OSError as exc:
        record["error"] = f"状态写入失败：{exc}"
        emit(record, args.log)
        return record, 1

    record["ok"] = True
    record["notify"] = record.get("notify") or ("skipped:no-new-hits" if not new_hits else "skipped:no-notify")
    emit(record, args.log, pretty=args.pretty)
    return record, 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="钱迹未加标签账单周期监测（只读）")
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("QIANJI_DB_PATH", str(DEFAULT_DB))))
    parser.add_argument("--days", type=int, default=int(os.environ.get("QIANJI_CHECK_DAYS", str(DEFAULT_DAYS))))
    parser.add_argument("--types", default=os.environ.get("QIANJI_CHECK_TYPES", DEFAULT_TYPES))
    parser.add_argument("--log", type=Path, default=Path(os.environ.get("QIANJI_CHECK_LOG", str(DEFAULT_LOG))))
    parser.add_argument("--state", type=Path, default=Path(os.environ.get("QIANJI_CHECK_STATE", str(DEFAULT_STATE))))
    parser.add_argument("--notify", type=Path, default=Path(os.environ["QIANJI_NOTIFY_SCRIPT"]) if os.environ.get("QIANJI_NOTIFY_SCRIPT") else None)
    parser.add_argument("--group", default=os.environ.get("QIANJI_CHECK_GROUP", DEFAULT_GROUP))
    parser.add_argument("--no-notify", action="store_true", help="只检查和记录状态，不调用推送网关")
    parser.add_argument("--dry-run", action="store_true", help="只输出检查结果，不推送、不写状态和日志")
    parser.add_argument("--pretty", action="store_true", help="以缩进 JSON 输出")
    opts = parser.parse_args()
    if opts.days <= 0:
        parser.error("--days 必须为正整数")
    try:
        opts.types = parse_types(opts.types)
    except ValueError as exc:
        parser.error(str(exc))

    lock_handle = None
    if not opts.dry_run:
        opts.log.parent.mkdir(parents=True, exist_ok=True)
        lock_handle = opts.log.with_name("check-untagged.lock").open("w")
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                              "ok": False, "skipped": "another check is still running"}, ensure_ascii=False), flush=True)
            raise SystemExit(0)

    result, rc = run_check(opts)
    if rc != 0:
        print(f"失败原因：{result.get('error', '未知')}", file=sys.stderr, flush=True)
    raise SystemExit(rc)
