"""未加标签账单监测脚本的隔离测试（全部使用虚构账单）。

覆盖：时间窗口与账单类型过滤、标签判定、去重状态、补标签后消失、
dry-run 无副作用、推送失败不提交去重状态、非法参数报错。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_untagged.py"


def make_db(path: Path, rows: list[tuple]) -> None:
    """按真实缓存库的最小结构构造只读测试库。"""
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE bills ("
            "account_id INTEGER, id TEXT, bookid INTEGER, time INTEGER, type INTEGER, "
            "money REAL, cateid INTEGER, assetid INTEGER, remark TEXT, raw_json TEXT, "
            "PRIMARY KEY (account_id, id))"
        )
        conn.executemany(
            "INSERT INTO bills (account_id, id, time, type, money, remark, raw_json) "
            "VALUES (1, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def bill_row(bill_id: str, ts: int, bill_type: int, money: float, remark: str, tags: list[str]) -> tuple:
    """构造一笔账单及其 raw_json；tags 为空表示未加标签。"""
    raw = {"id": bill_id, "type": bill_type, "time": ts, "money": money, "remark": remark,
           "extra": {"tags": tags} if tags else {}}
    return (bill_id, ts, bill_type, money, remark, json.dumps(raw, ensure_ascii=False))


def fake_notify(path: Path, out_file: Path, rc: int = 0) -> None:
    """生成一个只记录调用参数的假推送网关，不触碰真实推送通道。"""
    path.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" | tr "\\n" " " >> "{out_file}"\n'
        f'printf "\\n" >> "{out_file}"\n'
        f"exit {rc}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


class CheckUntaggedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "qianji.db"
        self.log = self.dir / "check-untagged.log"
        self.state = self.dir / "state.json"
        self.notify = self.dir / "notify"
        self.notify_out = self.dir / "notify.out"
        fake_notify(self.notify, self.notify_out)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_script(self, *extra: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env.update({
            "QIANJI_DB_PATH": str(self.db),
            "QIANJI_CHECK_LOG": str(self.log),
            "QIANJI_CHECK_STATE": str(self.state),
            "QIANJI_NOTIFY_SCRIPT": str(self.notify),
        })
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(SCRIPT), *extra],
            capture_output=True, text=True, env=env, check=False,
        )

    def test_window_types_and_tags(self) -> None:
        now = int(time.time())
        rows = [
            bill_row("fresh-expense", now - 3600, 0, 12.5, "午餐", []),
            bill_row("fresh-income", now - 7200, 1, 100.0, "报销款", []),
            bill_row("tagged", now - 3600, 0, 30.0, "已标注", ["tag-1"]),
            bill_row("reimburse", now - 3600, 5, 50.0, "待报销", []),
            bill_row("old", now - 40 * 86400, 0, 88.0, "窗口外", []),
            bill_row("future", now + 2 * 86400, 0, 9.0, "未来时间", []),
        ]
        make_db(self.db, rows)
        proc = self.run_script("--days", "30", "--types", "0,1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(record["scanned_untagged"], 3)
        self.assertEqual({h["id"] for h in record["sample"]},
                         {"fresh-expense", "fresh-income", "future"})
        self.assertEqual(record["notify"], "ok")
        self.assertTrue(self.notify_out.exists())
        body = self.notify_out.read_text(encoding="utf-8")
        self.assertIn("近 30 天有 3 笔账单未加标签", body)
        self.assertIn("¥12.50", body)
        self.assertNotIn("窗口外", body)

    def test_dedupe_and_retag(self) -> None:
        now = int(time.time())
        rows = [bill_row("b1", now - 3600, 0, 22.0, "消费", []),
                bill_row("b2", now - 7200, 0, 33.0, "消费2", [])]
        make_db(self.db, rows)

        first = self.run_script()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(len(self.notify_out.read_text(encoding="utf-8").splitlines()), 1)

        second = self.run_script()
        self.assertEqual(second.returncode, 0, second.stderr)
        rec = json.loads(second.stdout.strip().splitlines()[-1])
        self.assertEqual(rec["scanned_untagged"], 2)
        self.assertEqual(rec["new_untagged"], 0)
        self.assertEqual(rec["notify"], "skipped:no-new-hits")
        self.assertEqual(len(self.notify_out.read_text(encoding="utf-8").splitlines()), 1)

        # 补标签后命中数归零；再删除标签则视为新遗漏，会重新提醒
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE bills SET raw_json = ? WHERE id = 'b1'",
                         (json.dumps({"extra": {"tags": ["tag-1"]}}),))
        third = self.run_script()
        rec3 = json.loads(third.stdout.strip().splitlines()[-1])
        self.assertEqual(rec3["scanned_untagged"], 1)
        self.assertEqual(rec3["new_untagged"], 0)

    def test_dry_run_has_no_side_effects(self) -> None:
        now = int(time.time())
        make_db(self.db, [bill_row("b1", now - 3600, 0, 10.0, "测试", [])])
        proc = self.run_script("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(rec["new_untagged"], 1)
        self.assertEqual(rec["notify"], "skipped:dry-run")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse(self.notify_out.exists())

    def test_notify_failure_keeps_state_unchanged(self) -> None:
        now = int(time.time())
        make_db(self.db, [bill_row("b1", now - 3600, 0, 10.0, "测试", [])])
        fake_notify(self.notify, self.notify_out, rc=1)
        failed = self.run_script()
        self.assertEqual(failed.returncode, 1)
        self.assertFalse(self.state.exists())

        fake_notify(self.notify, self.notify_out, rc=0)
        ok = self.run_script()
        self.assertEqual(ok.returncode, 0, ok.stderr)
        rec = json.loads(ok.stdout.strip().splitlines()[-1])
        self.assertEqual(rec["notify"], "ok")
        self.assertEqual(rec["new_untagged"], 1)
        self.assertTrue(self.state.exists())

    def test_invalid_args(self) -> None:
        make_db(self.db, [])
        self.assertNotEqual(self.run_script("--days", "0").returncode, 0)
        self.assertNotEqual(self.run_script("--types", "0,abc").returncode, 0)
        self.assertFalse(self.notify_out.exists())


if __name__ == "__main__":
    unittest.main()
