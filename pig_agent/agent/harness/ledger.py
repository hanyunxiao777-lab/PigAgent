"""Optional persistent daily quota shared by requests in one account workspace."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3
from pathlib import Path

from pig_agent.config import setting


class DailyLedger:
    def __init__(self, root, config):
        self.path = Path(root) / "model-quota.sqlite"
        raw = setting(config, "harness", "max_daily_model_tokens", "0").strip()
        if not raw.isascii() or not raw.isdecimal() or int(raw) > 10**12:
            raise ValueError("max_daily_model_tokens 无效")
        self.maximum = int(raw)

    def reserve(self, amount):
        if not self.maximum:
            return None
        day = datetime.now(timezone.utc).date().isoformat()
        with closing(sqlite3.connect(self.path, timeout=5)) as database, database:
            database.execute("CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, tokens INTEGER NOT NULL)")
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT tokens FROM usage WHERE day=?", (day,)).fetchone()
            used = row[0] if row else 0
            if used + amount > self.maximum:
                raise RuntimeError("账号的每日模型 Token 预算不足")
            database.execute("INSERT INTO usage VALUES(?,?) ON CONFLICT(day) DO UPDATE SET tokens=excluded.tokens",
                             (day, used + amount))
        return day

    def settle(self, day, reserved, used):
        if day is None:
            return
        with closing(sqlite3.connect(self.path, timeout=5)) as database, database:
            database.execute("UPDATE usage SET tokens=tokens+? WHERE day=?", (used-reserved, day))
