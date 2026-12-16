"""
文件名: tests/test_db_fold.py
摘要: 连接失败「折叠」（connect_error_fold）的单元测试。
      **不连数据库**：桩替换 mariadb.connect，只测日志与折叠状态机。
依赖: pytest, melquiades.{config,dbcore}
"""

from __future__ import annotations

import dataclasses
import logging

import mariadb
import pytest

from melquiades import dbcore
from melquiades.config import Config, MariadbConfig
from melquiades.dbcore import MariaDB


def _cfg(**kw) -> MariadbConfig:
    """重试 1 次（= 2 次尝试）刚好让"首次失败"那条日志走到，又不用等太久。"""
    base = MariadbConfig(
        host="127.0.0.1", port=3306, database="x", user="u", password="p",
        connect_retries=1, connect_retry_backoff_sec=0.01,
        connect_retry_budget_sec=5.0,
    )
    return dataclasses.replace(base, **kw)


def _raiser(os_errno: int):
    """造一个和真实失败同型的异常：消息里带 (os_errno)，.errno 却是 2002。"""
    def _f(*_a, **_kw):
        exc = mariadb.OperationalError(
            f"Can't connect to server on '127.0.0.1' ({os_errno})")
        exc.errno = 2002
        raise exc
    return _f


def _attempt(cfg: MariadbConfig) -> None:
    with pytest.raises(Exception):
        MariaDB(cfg).query("SELECT 1", readonly=True)


def test_os_errno_comes_from_message_not_connector():
    """折叠必须按消息里的 (110) 算，不能按连接器的 2002。"""
    exc = mariadb.OperationalError("Can't connect to server on '127.0.0.1' (110)")
    exc.errno = 2002
    assert MariaDB._os_errno(exc) == 110


def test_fold_reports_once_then_silent(monkeypatch, caplog):
    dbcore.reset_folded_errors()
    monkeypatch.setattr(mariadb, "connect", _raiser(110))
    cfg = _cfg()  # 默认 connect_error_fold = frozenset({110})

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="melquiades.dbcore"):
        _attempt(cfg)
    first = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(first) == 1, [r.getMessage() for r in caplog.records]
    assert "折叠" in first[0].getMessage()
    assert "110" in first[0].getMessage()

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="melquiades.dbcore"):
        _attempt(cfg)
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []
    # 信息没丢：DEBUG 里仍能看到，只是默认级别不可见
    assert any(r.levelno == logging.DEBUG and "折叠" in r.getMessage()
               for r in caplog.records)


def test_non_folded_errno_keeps_reporting(monkeypatch, caplog):
    """不在折叠列表里的 errno（如 111 拒绝连接）应保持每次都说。"""
    dbcore.reset_folded_errors()
    monkeypatch.setattr(mariadb, "connect", _raiser(111))
    cfg = _cfg()

    for _ in range(2):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="melquiades.dbcore"):
            _attempt(cfg)
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_empty_fold_disables_folding(monkeypatch, caplog):
    dbcore.reset_folded_errors()
    monkeypatch.setattr(mariadb, "connect", _raiser(110))
    cfg = _cfg(connect_error_fold=frozenset())

    for _ in range(2):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="melquiades.dbcore"):
            _attempt(cfg)
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_config_normalizes_fold(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("mariadb:\n  connect_error_fold: [110, '111']\n", encoding="utf-8")
    cfg = Config.load(str(p))
    assert cfg.mariadb.connect_error_fold == frozenset({110, 111})


def test_config_rejects_bad_fold(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("mariadb:\n  connect_error_fold: [abc]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="connect_error_fold"):
        Config.load(str(p))