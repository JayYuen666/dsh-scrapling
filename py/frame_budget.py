"""最终 sidecar 响应帧的内容预算 gate。

``maxContentChars`` 的对外合同是「整个响应帧」：包含 ``id`` / ``ok`` / ``result``
外壳与所有标点。只有 bridge 在 handler 返回后才知道这一帧的真实长度，所以收缩放在
这里，而不是在各抽取函数里按「正文长度」估算。

收缩顺序是稳定的：
1. 先把 ``result`` 里最长的字符串叶子二分缩到能放下；
2. 再按「原始候选 → 过滤候选 → 主链接 → matches → rows」的顺序从尾部删数组项；
3. 仍放不下时清空数组并缩 notice；再不行就回一帧 ``RESULT_TOO_LARGE``。
"""

from __future__ import annotations

import json
from typing import Any

DEFAULT_MAX_CONTENT_CHARS = 200_000
MIN_CONTENT_CHARS = 128
MAX_CONTENT_CHARS = 8 * 1024 * 1024
MAX_FRAME_BYTES = 8 * 1024 * 1024
BUDGETED_METHODS = frozenset({"select", "locate", "links", "search.discover", "search.images"})
_ARRAY_KEYS = ("rawNextCandidates", "nextCandidates", "links", "matches", "rows", "sources", "hits")


def _dump(frame: dict[str, Any]) -> str:
    """与 bridge.emit 使用同一套紧凑序列化，预算量的就是实际写出的那串。"""
    return json.dumps(frame, ensure_ascii=False, separators=(",", ":"))


def _measure(frame: dict[str, Any]) -> int:
    """按 Host 的 JS 字符串长度（UTF-16 代码单元）计量。"""
    return len(_dump(frame).encode("utf-16-le", "surrogatepass")) // 2


def _fits(frame: dict[str, Any], budget: int) -> bool:
    """字符与 UTF-8 字节两条协议上限都要满足。"""
    line = _dump(frame)
    return (
        len(line.encode("utf-16-le", "surrogatepass")) // 2 <= budget
        and len(line.encode("utf-8", "surrogatepass")) <= MAX_FRAME_BYTES
    )


def _at_path(root: Any, path: tuple[Any, ...]) -> Any:
    current = root
    for key in path:
        current = current[key]
    return current


def _set_path(root: Any, path: tuple[Any, ...], value: Any) -> None:
    current = root
    for key in path[:-1]:
        current = current[key]
    current[path[-1]] = value


def _longest_string_path(value: Any, path: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
    """找嵌套结构里最长的一个字符串叶子；用根上的对象比较长度。"""
    if isinstance(value, str):
        return path
    if isinstance(value, dict):
        best: tuple[Any, ...] | None = None
        best_len = -1
        for key, item in value.items():
            found = _longest_string_path(item, (*path, key))
            if found is None:
                continue
            length = len(_at_path(value, found[len(path) :]))
            if length > best_len:
                best, best_len = found, length
        return best
    if isinstance(value, list):
        best = None
        best_len = -1
        for index, item in enumerate(value):
            found = _longest_string_path(item, (*path, index))
            if found is None:
                continue
            length = len(_at_path(value, found[len(path) :]))
            if length > best_len:
                best, best_len = found, length
        return best
    return None


def _shorten_string(frame: dict[str, Any], result: dict[str, Any], path: tuple[Any, ...], budget: int) -> bool:
    """把 result 中 path 指向的字符串二分缩到整帧不超过 budget。"""
    original = _at_path(result, path)
    if not original:
        return False
    low, high = 0, len(original)
    while low < high:
        middle = (low + high + 1) // 2
        _set_path(result, path, original[:middle])
        if _fits(frame, budget):
            low = middle
        else:
            high = middle - 1
    _set_path(result, path, original[:low])
    return low < len(original)


def _error(request_id: Any, code: str, message: str) -> dict[str, Any]:
    return {"id": request_id, "ok": False, "error": {"code": code, "message": message}}


def fit_response_frame(
    response: dict[str, Any],
    method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """在最终响应帧上执行 ``maxContentChars``；不适用于错误帧与其它方法。"""
    if not response.get("ok") or method not in BUDGETED_METHODS:
        return response
    raw_budget = params.get("maxContentChars", DEFAULT_MAX_CONTENT_CHARS)
    if not isinstance(raw_budget, int) or isinstance(raw_budget, bool):
        return _error(response.get("id"), "BAD_ARGS", "maxContentChars must be a positive integer")
    if not MIN_CONTENT_CHARS <= raw_budget <= MAX_CONTENT_CHARS:
        return _error(
            response.get("id"),
            "BAD_ARGS",
            f"maxContentChars must be an integer between {MIN_CONTENT_CHARS} and {MAX_CONTENT_CHARS}",
        )
    budget = raw_budget
    if _fits(response, budget):
        return response
    result = response.get("result")
    if not isinstance(result, dict):
        return response
    result["truncated"] = True
    while not _fits(response, budget):
        path = _longest_string_path(result)
        if path is None:
            break
        if not _shorten_string(response, result, path, budget):
            break
    for key in _ARRAY_KEYS:
        if _fits(response, budget):
            break
        items = result.get(key)
        if not isinstance(items, list) or not items:
            continue
        # 截断标记本身也占字符：先写标记再缩数组，否则 last pop 刚好达标、写标记后又越界。
        result["truncated"] = True
        if key == "nextCandidates":
            result["nextCandidatesTruncated"] = True
        elif key == "rawNextCandidates":
            result["rawNextCandidatesTruncated"] = True
        while items and not _fits(response, budget):
            items.pop()
    if not _fits(response, budget):
        return _error(
            response.get("id"),
            "RESULT_TOO_LARGE",
            f"result cannot fit maxContentChars={budget} after shrinking; raise the budget",
        )
    return response
