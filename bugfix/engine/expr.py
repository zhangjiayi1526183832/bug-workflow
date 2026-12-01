"""安全的表达式求值器。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §6.2。

约束：**绝不**用 ``eval``/``exec`` 执行用户输入。只支持一个极小的白名单语法：

    表达式   := or_expr
    or_expr  := and_expr ("or" and_expr)*
    and_expr := not_expr ("and" not_expr)*
    not_expr := "not" not_expr | comparison
    comparison := pipe_expr (("=="|"!="|">"|">="|"<"|"<=") pipe_expr
                             | "in" pipe_expr
                             | "not" "in" pipe_expr)?
    pipe_expr := atom ("|" filter)*
    filter   := IDENT ("(" args ")")?
    atom     := literal | list | builtin_call | reference | "(" or_expr ")"
    list     := "[" (or_expr ("," or_expr)*)? "]"
    reference := ("nodes"|"inputs"|"loop"|"run"|"env"|"now"|"config") ("." IDENT)*
    literal  := NUMBER | STRING | "true" | "false" | "null"

另有一个独立的插值器 ``interpolate``，把 ``{{ ... }}`` 替换成值（用于命令、路径模板）。

过滤器
======

设计文档 §6.1 的门禁示例用到了 ``result.evidence | length > 0`` 和
``all(result.skipped_cases | map(.reason))`` 两种写法，§6.2 点名要支持
``default()``/``length``/``map``/``all``/``any``。这里两种形态都支持：

    管道式：  inputs.a | default('smoke')
              result.evidence | length
              result.skipped_cases | map(.reason) | all
    函数式：  default(inputs.a, 'smoke')
              length(result.evidence)
              all(result.skipped_cases | map(.reason))

``map(.field)`` 里的 ``.field`` 是**相对于列表元素**的路径（jq 风格），
不是 scope 里的根命名空间——它只在 ``map`` 的参数位置合法。

未知字段必须报错，不能兜底
==========================

``length``/``map``/``all``/``any`` 作用在 ``None``（字段拼错、上游没产出）时
**抛 ExprError**，而不是返回 ``0``/``False``/``True``。

理由：``all()`` 对空列表恒为真，若把「字段取不到」当成「空列表」，门禁会在
证据根本没采到的情况下判定通过——这正是 ``gates.evaluate_gate`` 反复强调的
「表达式算不出来不是条件为假，而是无法判定」的反面。抛 ExprError 后门禁走
undetermined 分支，处置动作是补证据，而不是去改代码。

``default`` 是唯一允许把 ``None`` 变成值的过滤器：它的语义就是「缺了就用这个」。
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "ExprError",
    "evaluate",
    "evaluate_value",
    "interpolate",
    "is_plain_path",
    "resolve_path",
]


class ExprError(Exception):
    """表达式语法或求值错误。"""


_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<number>-?\d+(?:\.\d+)?)
      | (?P<string>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
      | (?P<dotpath>\.[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)
      | (?P<op>==|!=|>=|<=|>|<|\(|\)|\[|\]|,|\|)
      | (?P<name>[A-Za-z_][A-Za-z0-9_.]*)
    )
    """,
    re.VERBOSE,
)

_KEYWORDS = {"and", "or", "not", "in", "true", "false", "null"}

#: 允许的根命名空间
_ROOTS = {"nodes", "inputs", "loop", "run", "env", "now", "config"}

#: 内置函数/过滤器名（两种调用形态共用一张实现表）
_BUILTINS = frozenset({"default", "length", "map", "all", "any"})

#: 「整串就是一个普通路径」的样子。这类模板走 ``resolve_path`` 原路，
#: 保留它对未知根命名空间的报错语义（见 ``test_expr_rejects_unknown_root``）。
_PLAIN_PATH_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*\Z")


class _Selector:
    """``map(.field)`` 的参数。只在 map 参数位置有意义，不当值参与运算。"""

    __slots__ = ("path",)

    def __init__(self, path: str) -> None:
        self.path = path

    def __repr__(self) -> str:  # pragma: no cover - 只在报错信息里出现
        return f"_Selector({self.path!r})"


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


def is_plain_path(text: str) -> bool:
    """``text`` 是不是一个不含运算符的普通路径（``inputs.a.b``）。"""
    return bool(_PLAIN_PATH_RE.match(text.strip()))


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]], scope: dict[str, Any]) -> None:
        self.toks = tokens
        self.i = 0
        self.scope = scope

    # ---------------------------------------------------------------- 基础

    def peek(self) -> tuple[str, str] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def next(self) -> tuple[str, str]:
        t = self.peek()
        if t is None:
            raise ExprError("表达式意外结束")
        self.i += 1
        return t

    def _peek_op(self, op: str) -> bool:
        t = self.peek()
        return bool(t and t[0] == "op" and t[1] == op)

    def _is_kw(self, kw: str) -> bool:
        t = self.peek()
        return bool(t and t[0] == "name" and t[1] == kw)

    def _peek2_is_kw(self, kw: str) -> bool:
        if self.i + 1 >= len(self.toks):
            return False
        t = self.toks[self.i + 1]
        return bool(t[0] == "name" and t[1] == kw)

    # ---------------------------------------------------------------- 语法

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
        if self._is_kw("not") and not self._peek2_is_kw("in"):
            self.next()
            return not _truthy(self.not_expr())
        return self.comparison()

    def comparison(self) -> Any:
        left = self.pipe_expr()
        t = self.peek()
        if t and t[0] == "op" and t[1] in ("==", "!=", ">", ">=", "<", "<="):
            op = self.next()[1]
            right = self.pipe_expr()
            return _compare(op, left, right)
        if self._is_kw("in"):
            self.next()
            return _contains(left, self.pipe_expr(), negate=False)
        # `x not in y`：not 后面跟 in 时是成员测试，不是逻辑非
        if self._is_kw("not") and self._peek2_is_kw("in"):
            self.next()
            self.next()
            return _contains(left, self.pipe_expr(), negate=True)
        return left

    def pipe_expr(self) -> Any:
        value = self.atom()
        while self._peek_op("|"):
            self.next()
            value = self._filter(value)
        return value

    def _filter(self, value: Any) -> Any:
        t = self.next()
        if t[0] != "name":
            raise ExprError(f"`|` 之后需要过滤器名，实际是 {t[1]!r}")
        name = t[1]
        if name not in _BUILTINS:
            raise ExprError(
                f"未知过滤器 {name!r}（支持: {sorted(_BUILTINS)}）"
            )
        args = self._arg_list() if self._peek_op("(") else []
        return _apply_builtin(name, value, args)

    def _arg_list(self) -> list[Any]:
        self.next()  # (
        args: list[Any] = []
        if not self._peek_op(")"):
            args.append(self.or_expr())
            while self._peek_op(","):
                self.next()
                args.append(self.or_expr())
        if not self._peek_op(")"):
            raise ExprError("缺少右括号")
        self.next()
        return args

    def atom(self) -> Any:
        t = self.next()
        kind, val = t
        if kind == "op" and val == "(":
            v = self.or_expr()
            nxt = self.next()
            if nxt != ("op", ")"):
                raise ExprError("缺少右括号")
            return v
        if kind == "op" and val == "[":
            return self._list_literal()
        if kind in ("number", "string"):
            return _parse_literal(kind, val)
        if kind == "dotpath":
            # 只有 map 的参数位置能消化它（见 _apply_builtin）
            return _Selector(val)
        if kind == "name":
            if val in _BUILTINS and self._peek_op("("):
                args = self._arg_list()
                return _apply_builtin(val, None, args, function_form=True)
            if val in _KEYWORDS:
                return _parse_literal("kw", val)
            return resolve_path(val, self.scope)
        raise ExprError(f"无法解析的 token: {t}")

    def _list_literal(self) -> list[Any]:
        out: list[Any] = []
        if self._peek_op("]"):
            self.next()
            return out
        out.append(self.or_expr())
        while self._peek_op(","):
            self.next()
            out.append(self.or_expr())
        if not self._peek_op("]"):
            raise ExprError("缺少右方括号")
        self.next()
        return out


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


def _contains(needle: Any, haystack: Any, *, negate: bool) -> bool:
    """``x in y`` / ``x not in y``。

    右侧取不到时抛 ExprError（不是「不在里面」）：`result.verdict in [...]`
    里的 result 拼错时，返回 False 会让人以为「判定值不对」，实际是路径写错了。
    """
    if haystack is None:
        raise ExprError("`in` 右侧为 null，无法判断成员关系（路径是否拼错？）")
    if isinstance(haystack, str):
        if not isinstance(needle, str):
            raise ExprError(f"`in` 右侧是字符串时左侧必须是字符串，实际 {type(needle).__name__}")
        found = needle in haystack
    elif isinstance(haystack, dict):
        found = needle in haystack
    elif isinstance(haystack, (list, tuple, set)):
        found = needle in haystack
    else:
        raise ExprError(f"`in` 右侧不支持 {type(haystack).__name__}，只支持 str/list/dict")
    return (not found) if negate else found


# --------------------------------------------------------------------------
# 内置过滤器
# --------------------------------------------------------------------------


def _require_iterable(name: str, value: Any) -> Any:
    """``length``/``map``/``all``/``any`` 的统一前置检查。"""
    if value is None:
        raise ExprError(
            f"{name} 的输入为 null（字段不存在或上游没有产出）；"
            f"按「无法判定」处理，请先确认路径是否拼错、证据是否已采集"
        )
    if isinstance(value, (str, list, tuple, set, dict)):
        return value
    raise ExprError(f"{name} 的输入必须是字符串/列表/字典，实际是 {type(value).__name__}")


def _select(selector: _Selector, item: Any) -> Any:
    """``map(.field)`` 对单个元素的取值。"""
    parts = [p for p in selector.path.lstrip(".").split(".") if p]
    cur = item
    for p in parts:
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


def _apply_builtin(
    name: str,
    subject: Any,
    args: list[Any],
    *,
    function_form: bool = False,
) -> Any:
    """执行一个内置函数/过滤器。

    ``function_form=True`` 时 ``subject`` 是 None，第一个实参就是被作用的值
    （``length(x)`` 形态）；管道形态下 ``subject`` 是 ``|`` 左边的值。
    """
    args = list(args)
    if function_form:
        if not args:
            raise ExprError(f"{name}() 缺少参数")
        subject = args.pop(0)

    if name == "default":
        if len(args) != 1:
            raise ExprError("default(...) 需要且只需要一个默认值参数")
        return args[0] if subject is None else subject

    if name == "length":
        if args:
            raise ExprError("length 不接受参数")
        return len(_require_iterable("length", subject))

    if name == "map":
        if len(args) != 1 or not isinstance(args[0], _Selector):
            raise ExprError("map 需要一个 .字段 形式的参数，例如 map(.reason)")
        seq = _require_iterable("map", subject)
        if isinstance(seq, dict):
            seq = list(seq.values())
        elif isinstance(seq, str):
            raise ExprError("map 不能作用于字符串，请传列表")
        return [_select(args[0], item) for item in seq]

    if name in ("all", "any"):
        if args:
            raise ExprError(f"{name} 不接受参数")
        seq = _require_iterable(name, subject)
        if isinstance(seq, dict):
            seq = list(seq.values())
        if isinstance(seq, str):
            raise ExprError(f"{name} 不能作用于字符串，请传列表")
        vals = [_truthy(x) for x in seq]
        return all(vals) if name == "all" else any(vals)

    raise ExprError(f"未知过滤器 {name!r}")  # pragma: no cover - 已由 _BUILTINS 拦截


def evaluate_value(expr: str, scope: dict[str, Any]) -> Any:
    """求值一个表达式并返回**值**（不只布尔）。空表达式返回 None。"""
    if expr is None or str(expr).strip() == "":
        return None
    tokens = _tokenize(str(expr))
    if not tokens:
        return None
    return _Parser(tokens, scope).parse()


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


def _resolve_text(text: str, scope: dict[str, Any]) -> Any:
    """把 ``{{ }}`` 里的那段文字解析成值。

    普通路径仍走 ``resolve_path``：它对**未知根命名空间**会报错，而
    ``test_expr_rejects_unknown_root`` 锁着这个语义（模板里出现
    ``__import__(...)`` 必须炸而不是静默变空）。其余情况交给完整表达式，
    这样 ``{{ inputs.a | default('smoke') }}`` 才有意义。
    """
    text = text.strip()
    if is_plain_path(text):
        return resolve_path(text, scope)
    return evaluate_value(text, scope)


def interpolate(template: Any, scope: dict[str, Any]) -> Any:
    """把模板中的 ``{{ path }}`` 或 ``{{ expr | filter }}`` 替换成实际值。

    规则：
      - 整个字符串就是单个 ``{{ ... }}`` 时，返回**原始类型**（dict/list/int 均可）；
      - 否则做字符串拼接，非字符串值用 ``str()``，``None`` 变空串；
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
        return _resolve_text(whole.group(1), scope)

    def repl(m: re.Match[str]) -> str:
        v = _resolve_text(m.group(1), scope)
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        return str(v)

    return _INTERP_RE.sub(repl, template)
