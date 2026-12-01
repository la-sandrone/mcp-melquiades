"""严格参数层（C 语言式）：少一个、多一个都立刻报错，错误返回完整用法 + 兄弟工具。

为什么有这个模块（2026-12-01 定）
--------------------------------
两次实战事故的根因都不是"模型笨"，而是**错误的形状不一样**：

1. `compaction_grep({pattern: ...})` —— 未知键被 MCP SDK **静默丢弃**（SDK 的
   `ArgModelBase` 默认 `extra='ignore'`），函数拿着空 query 继续跑，回了一句
   "query 不能为空"。模型读到的是**业务错误**，不是"你参数名写错了"。
2. `search_docs({tags: [...]})` —— 类型错时报的是 pydantic 原文，能看懂，但**不含正确用法**。

所以这里做两件事：
· `harden_schema()` —— 把 SDK 的参数模型改成 `extra='forbid'`，让未知键在**生成 schema 时**
  就变成 `additionalProperties: false`，客户端在调用前直接拒绝（大声）。
· `card()` —— 参数缺失/业务前置不满足时，返回**完整用法 + 兄弟工具 + 一行示例**。

设计约束
--------
· **签名从 inspect 现场推导**，不手写：报错卡里的用法行永远等于真实签名，不会漂。
· 兄弟工具来自本模块的注册表（`register`），同 server 内自动列举。
· 本模块**不碰 MCP 协议**：只产出字符串，由各工具在 return 处使用。

作者约定：新增工具时
  1. `@mcp.tool(...)` 下面加 `@strict.register`；
  2. 描述**首行**写 `名字(参数签名) → 一句话`（目录只取首行，≤160 字符，见 tests/test_tool_descriptions.py）；
  3. 参数缺失时 `return strict.card(本函数, missing=[...], note="...")`。
"""
from __future__ import annotations

import inspect
from typing import Any, Callable, Dict, Iterable, Sequence, get_type_hints

#: 本 server 已注册的工具（名字 → 函数）
_TOOLS: Dict[str, Callable[..., Any]] = {}


def register(fn: Callable[..., Any]) -> Callable[..., Any]:
    """登记一个工具（供兄弟工具列举用）。返回原函数，便于叠在 @mcp.tool 之下。"""
    _TOOLS[fn.__name__] = fn
    return fn


def _type_name(annotation: Any) -> str:
    """把注解渲染成短名字（Optional[str] → str）。"""
    if annotation is inspect.Parameter.empty:
        return ""
    name = getattr(annotation, "__name__", None)
    if name:
        return name
    text = str(annotation)
    for prefix in ("typing.Optional[", "Optional["):
        if text.startswith(prefix) and text.endswith("]"):
            return _type_name(text[len(prefix):-1])
    return text.replace("typing.", "")


def signature(fn: Callable[..., Any], *, with_defaults: bool = True) -> str:
    """`name(a: int, b: str = '')` —— 从真实签名推导，永不漂。"""
    sig = inspect.signature(fn)
    parts = []
    for p in sig.parameters.values():
        if p.name in ("self", "cls"):
            continue
        t = _type_name(p.annotation)
        piece = f"{p.name}: {t}" if t else p.name
        if with_defaults and p.default is not inspect.Parameter.empty:
            piece += f" = {p.default!r}"
        parts.append(piece)
    return f"{fn.__name__}({', '.join(parts)})"


def _first_line(fn: Callable[..., Any]) -> str:
    doc = inspect.getdoc(fn) or ""
    return doc.strip().splitlines()[0] if doc.strip() else ""


def _siblings(fn: Callable[..., Any], limit: int = 6) -> list[str]:
    out = []
    for name, other in _TOOLS.items():
        if other is fn:
            continue
        out.append(f"  - {signature(other)}")
        if len(out) >= limit:
            break
    return out


def card(
    fn: Callable[..., Any],
    *,
    missing: Sequence[str] = (),
    note: str = "",
    hint: str = "",
    extra: Iterable[str] = (),
) -> str:
    """参数不对时的**用法卡**：错在哪 + 完整用法 + 参数表 + 兄弟工具 + 提示。

    Args:
        fn: 出错的工具函数（签名与名字自动取）。
        missing: 缺失/为空的参数名。
        note: 一句话说明这次为什么拒。
        hint: 额外提示（如"先用 list_tags 看有哪些标签"）。
        extra: 多余的参数名（schema 层通常已挡住，这里兜底）。
    """
    title = f"[E_ARGS] {fn.__name__}"
    if missing:
        title += "：缺少 " + ", ".join(missing)
    elif extra:
        title += "：多余 " + ", ".join(extra)
    lines = [title]
    if note:
        lines.append(note)
    lines.append("")
    lines.append(f"用法: {signature(fn)}")
    sig = inspect.signature(fn)
    params = [p for p in sig.parameters.values() if p.name not in ("self", "cls")]
    if params:
        lines.append("参数（给全再调；可选也给，别省略）:")
        for p in params:
            t = _type_name(p.annotation) or "any"
            default = "必填" if p.default is inspect.Parameter.empty else f"默认 {p.default!r}"
            lines.append(f"  {p.name}: {t}  （{default}）")
    siblings = _siblings(fn)
    if siblings:
        lines.append("本 server 的其他工具（参数写错时可能你要的是它们）:")
        lines.extend(siblings)
    if hint:
        lines.append("")
        lines.append(f"提示: {hint}")
    return "\n".join(lines)


def harden_schema() -> bool:
    """让未知参数在协议层就被拒绝（而不是被静默丢弃）。

    MCP SDK 的 `ArgModelBase` 默认 `extra='ignore'`：模型写错参数名时，那一项会被
    **悄悄丢掉**，工具照常执行 —— 2026-11-30 那次"查了 KB 说没有"就是这么来的。
    改成 `forbid` 之后，pydantic 生成的 inputSchema 带 `additionalProperties: false`，
    客户端在调用前就能拒绝，错误立刻可见。

    必须在**导入工具模块之前**调用（模型类在装饰器执行时生成）。
    返回是否打上了补丁；SDK 换版本找不到类时返回 False（不致命，只是少一层防线）。
    """
    try:
        from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
        from pydantic import ConfigDict
    except Exception:
        try:
            from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase  # mcp 1.x
            from pydantic import ConfigDict
        except Exception:
            return False
    ArgModelBase.model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")
    return True


__all__ = ["register", "signature", "card", "harden_schema", "_TOOLS"]
