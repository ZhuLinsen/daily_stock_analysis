# -*- coding: utf-8 -*-
"""SQLite 瞬时写错误重试回归测试。

背景：Windows 上外部文件扫描（如杀毒软件实时扫描）可能短暂独占数据库或
WAL 文件，使新连接报 SQLITE_CANTOPEN（"unable to open database file"）。
该错误与 "database is locked" 同属短退避可恢复的瞬时错误，写事务应按同一
重试路径处理，而不是立即失败（曾导致日线数据批量落库失败）。
"""

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from src.config import Config
from src.storage import DatabaseManager


class SqliteTransientWriteRetryTestCase(unittest.TestCase):
    """针对 _is_sqlite_transient_error 与 _run_write_transaction 的重试行为"""

    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._temp_dir.name, "test_transient_retry.db")
        os.environ["DATABASE_PATH"] = self._db_path

        # 重置配置与数据库单例，确保使用临时库
        Config._instance = None
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        self._temp_dir.cleanup()

    @staticmethod
    def _cantopen_exc() -> OperationalError:
        return OperationalError(
            "BEGIN IMMEDIATE",
            None,
            sqlite3.OperationalError("unable to open database file"),
        )

    def test_matcher_covers_cantopen_and_locked(self) -> None:
        """匹配 SQLITE_CANTOPEN 与锁冲突，但不匹配其他永久性错误"""
        self.assertTrue(self.db._is_sqlite_transient_error(self._cantopen_exc()))

        locked = OperationalError(
            "COMMIT", None, sqlite3.OperationalError("database is locked")
        )
        self.assertTrue(self.db._is_sqlite_transient_error(locked))

        io_error = OperationalError(
            "COMMIT", None, sqlite3.OperationalError("disk I/O error")
        )
        self.assertFalse(self.db._is_sqlite_transient_error(io_error))

    def test_run_write_transaction_retries_on_cantopen(self) -> None:
        """首连报 CANTOPEN 时按退避重试，第二次尝试成功"""
        first_session = self.db.get_session()
        second_session = self.db.get_session()

        with patch.object(
            self.db, "get_session", side_effect=[first_session, second_session]
        ):
            with patch.object(first_session, "connection", side_effect=self._cantopen_exc()):
                with patch("src.storage.time.sleep") as mock_sleep:
                    result = self.db._run_write_transaction(
                        "test[cantopen]",
                        lambda session: int(
                            session.execute(text("SELECT 41 + 1")).scalar()
                        ),
                    )

        self.assertEqual(result, 42)
        self.assertEqual(mock_sleep.call_count, 1)
        self.assertAlmostEqual(
            mock_sleep.call_args.args[0],
            self.db._sqlite_write_retry_base_delay,
            places=6,
        )

    def test_run_write_transaction_raises_after_retries_exhausted(self) -> None:
        """持续 CANTOPEN 时在耗尽重试后原样抛出，不吞错误"""
        max_retries = self.db._sqlite_write_retry_max
        failing_session = MagicMock()
        failing_session.connection.side_effect = self._cantopen_exc()

        with patch.object(self.db, "get_session", return_value=failing_session):
            with patch("src.storage.time.sleep") as mock_sleep:
                with self.assertRaises(OperationalError):
                    self.db._run_write_transaction(
                        "test[exhausted]", lambda session: 1
                    )

        self.assertEqual(mock_sleep.call_count, max_retries)

    def test_sqlite_connection_uses_memory_temp_store(self) -> None:
        """连接级 temp_store=MEMORY：大 upsert 的 statement journal 不再依赖系统临时目录"""
        session = self.db.get_session()
        try:
            value = session.connection().exec_driver_sql("PRAGMA temp_store").scalar()
        finally:
            session.close()
        self.assertEqual(int(value), 2)  # 2 = SQLITE_TEMP_STORE_MEMORY


if __name__ == "__main__":
    unittest.main()
