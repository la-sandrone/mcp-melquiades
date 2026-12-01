"""工具面契约：首行带签名、错误是用法卡、内部辅助不暴露。

由来（2026-12-01）
------------------
原来这些断言是围着 FastMCP 的 pydantic 参数模型写的（`additionalProperties: false`）。
改用 `strict_server.StrictServer` 后语义变了，**故意**反过来：

  · schema 里 `additionalProperties: True` —— 未知键必须能到达 call_tool，
    我们才好回"多余 bogus + 完整用法"的用法卡（关掉的话客户端先拒，模型又只剩一句
    `Extra inputs are not permitted`）。
  · 必填由 `_REQUIRED` 语义表声明，不写进 schema.required（同理）。
"""
from __future__ import annotations

import asyncio

import pytest


@pytest.fixture(scope="module")
def server_module():
    import melquiades.server as server  # noqa: PLC0415  —— 导入即注册工具
    return server


def _tools(server_module):
    return sorted(asyncio.run(server_module.mcp.list_tools()), key=lambda t: t.name)


def _schema(tool):
    return getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}


def _call(server_module, name, args):
    out = asyncio.run(server_module.mcp.call_tool(name, args))
    return out[0].text


def test_first_line_has_signature_and_fits_catalog(server_module):
    for tool in _tools(server_module):
        first = (tool.description or "").split("\n")[0].strip()
        assert first.startswith(tool.name + "("), f"{tool.name} 首行没带签名: {first[:60]}"
        assert "→" in first, f"{tool.name} 首行缺 →"
        assert len(first) <= 160, f"{tool.name} 首行 {len(first)} 字符，超目录上限"


def test_unknown_argument_returns_usage_card(server_module):
    """写错参数名必须得到"多余 xxx + 完整用法"，而不是 pydantic 原文。"""
    out = _call(server_module, "compaction_grep", {"query": "x", "bogus": 1})
    assert "[E_ARGS]" in out, out[:200]
    assert "bogus" in out, "用法卡要点名那个多余的键"
    assert "用法:" in out, "用法卡要带完整用法"


def test_blank_required_returns_usage_card(server_module):
    """`query=""` 属于"写了但没填"，以前会一路跑到 SQL 层返回"未命中"。"""
    out = _call(server_module, "compaction_grep", {})
    assert "[E_ARGS]" in out and "缺少 query" in out, out[:200]


def test_schema_stays_open_on_purpose(server_module):
    for tool in _tools(server_module):
        assert _schema(tool).get("additionalProperties") is True, (
            f"{tool.name} 的 schema 关了 —— 未知键就到不了 call_tool，用法卡也就没了"
        )


def test_no_internal_helper_exposed(server_module):
    names = {t.name for t in _tools(server_module)}
    assert "_message_neighbors_text" not in names
    for tool in _tools(server_module):
        assert "db" not in (_schema(tool).get("properties") or {}), (
            f"{tool.name} 暴露了 db 参数 —— 模型给不出来"
        )


def test_unknown_tool_lists_available(server_module):
    out = _call(server_module, "no_such_tool", {})
    assert "[E_TOOL]" in out and "compaction_grep" in out, out[:200]
