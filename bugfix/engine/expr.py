"""安全的表达式求值器。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §6.3。

约束：**绝不**用 ``eval``/``exec`` 执行用户输入。只支持一个极小的白名单语法：

    表达式 := or_expr
    or_expr := and_expr ("or" and_expr)*
    and_expr := not_expr ("and" not_expr)*
    not_expr := "not" not_expr | comparison
    comparison := atom (("=="|"!="|">"|">="|"<"|"<=") atom)?
    atom := literal | reference | "(" or_expr ")"
    reference := "nodes." IDENT ("." IDENT)*
               | "inputs." IDENT ("." IDENT)*
               | "loop." IDENT
    literal := NUMBER | STRING | "true" | "false" | "null"

另有一个独立的插值器 ``interpolate``，把 ``{{ ... }}`` 替换成值（用于命令、路径模板）。
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "ExprError",
    "evaluate",
    "interpolate",
    "resolve_path",
]


class ExprError(Exception):
    """表达式语法或求值错误。"""


_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<number>-?\d+(?:\.\d+)?)
      | (?P<string>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
      | (?P<op>==|!=|>=|<=|>|<|\(|\))
      | (?P<name>[A-Za-z_][A-Za-z0-9_.]*)
    )
    """,
    re.VERBOSE,
)

_KEYWORDS = {"and", "or", "not", "true", "false", "null"}

#: 允许的根命名空间
_ROOTS = {"nodes", "inputs", "loop", "run", "env", "now", "config"}


def _tokenize(s: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    while pos < len(s):
        if s[pos:].strip() == "":
            break
        m = _TOKEN_RE.match(s, pos)
        if not m:
            raise ExprError(f"无法识别的字符，位置 {pos}: {s[pos:pos + 20]!r}")
        pos = m.end()
        kind = m.lastgroup or ""
        val = m.group(kind)
        out.append((kind, val))
    return out


def _parse_literal(kind: str, val: str) -> Any:
    if kind == "number":
        return float(val) if "." in val else int(val)
    if kind == "string":
        body = val[1:-1]
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), body)
    if val == "true":
        return True
    if val == "false":
        return False
    if val == "null":
        return None
    raise ExprError(f"未知字面量: {val}")


def resolve_path(path: str, scope: dict[str, Any]) -> Any:
    """按点号路径在 scope 中取值，缺失返回 None（不抛异常，便于 ``is None`` 判断）。"""
    parts = path.split(".")
    if parts[0] not in _ROOTS:
        raise ExprError(f"不允许的根命名空间: {parts[0]!r}（允许: {sorted(_ROOTS)}）")
    cur: Any = scope.get(parts[0])
    for p in parts[1:]:
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(p)
        elif isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(p)]
            except (ValueError, IndexError):
                return None
        else:
            cur = getattr(cur, p, None)
    return cur


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]], scope: dict[str, Any]) -> None:
        self.toks = tokens
        self.i = 0
        self.scope = scope

    def peek(self) -> tuple[str, str] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def next(self) -> tuple[str, str]:
        t = self.peek()
        if t is None:
            raise ExprError("表达式意外结束")
        self.i += 1
        return t

    def parse(self) -> Any:
        v = self.or_expr()
        if self.peek() is not None:
            raise ExprError(f"多余的 token: {self.peek()}")
        return v

    def or_expr(self) -> Any:
        left = self.and_expr()
        while self._is_kw("or"):
            self.next()
            right = self.and_expr()
            left = _truthy(left) or _truthy(right)
        return left

    def and_expr(self) -> Any:
        left = self.not_expr()
        while self._is_kw("and"):
            self.next()
            right = self.not_expr()
            left = _truthy(left) and _truthy(right)
        return left

    def not_expr(self) -> Any:
        if self._is_kw("not"):
            self.next()
            return not _truthy(self.not_expr())
        return self.comparison()

    def comparison(self) -> Any:
        left = self.atom()
        t = self.peek()
        if t and t[0] == "op" and t[1] in ("==", "!=", ">", ">=", "<", "<="):
            op = self.next()[1]
            right = self.atom()
            return _compare(op, left, right)
        return left

    def atom(self) -> Any:
        t = self.next()
        kind, val = t
        if kind == "op" and val == "(":
            v = self.or_expr()
            nxt = self.next()
            if nxt != ("op", ")"):
                raise ExprError("缺少右括号")
            return v
        if kind in ("number", "string"):
            return _parse_literal(kind, val)
        if kind == "name":
            if val in _KEYWORDS:
                return _parse_literal("kw", val)
            return resolve_path(val, self.scope)
        raise ExprError(f"无法解析的 token: {t}")

    def _is_kw(self, kw: str) -> bool:
        t = self.peek()
        return bool(t and t[0] == "name" and t[1] == kw)


def _truthy(v: Any) -> bool:
    return bool(v)


def _compare(op: str, a: Any, b: Any) -> bool:
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    # 数值比较：任一侧不可比时返回 False，不抛异常
    try:
        if op == ">":
            return a > b  # type: ignore[operator]
        if op == ">=":
            return a >= b  # type: ignore[operator]
        if op == "<":
            return a < b  # type: ignore[operator]
        if op == "<=":
            return a <= b  # type: ignore[operator]
    except TypeError:
        return False
    raise ExprError(f"未知运算符: {op}")


def evaluate(expr: str, scope: dict[str, Any]) -> bool:
    """求值一个布尔表达式。空字符串视为 True。"""
    if expr is None or str(expr).strip() == "":
        return True
    tokens = _tokenize(str(expr))
    if not tokens:
        return True
    return _truthy(_Parser(tokens, scope).parse())


# --------------------------------------------------------------------------
# 插值：{{ nodes.analysis.output.confidence }}
# --------------------------------------------------------------------------

_INTERP_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def interpolate(template: Any, scope: dict[str, Any]) -> Any:
    """把模板中的 ``{{ path }}`` 替换成实际值。

    规则：
      - 整个字符串就是单个 ``{{ ... }}`` 时，返回**原始类型**（dict/list/int 均可）；
      - 否则做字符串拼接，非字符串值用 ``str()``；
      - dict/list 递归处理；其它类型原样返回。
    """
    if isinstance(template, dict):
        return {k: interpolate(v, scope) for k, v in template.items()}
    if isinstance(template, list):
        return [interpolate(v, scope) for v in template]
    if not isinstance(template, str):
        return template

    whole = _INTERP_RE.fullmatch(template.strip())
    if whole:
        return resolve_path(whole.group(1).strip(), scope)

    def repl(m: re.Match[str]) -> str:
        v = resolve_path(m.group(1).strip(), scope)
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        return str(v)

    return _INTERP_RE.sub(repl, template)
