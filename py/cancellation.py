"""逐请求取消 token；只在调用方明确设置的安全阶段边界生效。"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock
from typing import Callable, Iterator


class RequestCancelled(RuntimeError):
    """当前请求已被取消；bridge 负责把它映射成协议错误码。"""


class CancellationToken:
    """可跨线程设置的请求级取消事件。"""

    def __init__(self) -> None:
        self._event = Event()
        self._lock = Lock()
        self._callbacks: list[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        """是否已经收到取消。"""
        return self._event.is_set()

    def cancel(self) -> None:
        """设置取消事件；重复调用没有副作用。"""
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            callbacks = tuple(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            self._run_cleanup(callback)

    def on_cancel(self, callback: Callable[[], None]) -> None:
        """登记一个取消回调；如果 token 已经取消，立刻执行。

        回调是清理路径，不是业务路径：它们必须自己保证幂等，并且不能依赖
        调用线程的 contextvars —— ``cancel()`` 通常来自 bridge 的读线程，而不是
        执行请求的 worker 线程。单个回调抛错只记 stderr，不阻断其余清理。
        """
        with self._lock:
            if self._event.is_set():
                run_now = True
            else:
                self._callbacks.append(callback)
                run_now = False
        if run_now:
            self._run_cleanup(callback)

    @staticmethod
    def _run_cleanup(callback: Callable[[], None]) -> None:
        """执行一个清理回调，并把失败留在 stderr 而不是拆掉取消路径。"""
        try:
            callback()
        except Exception as error:  # noqa: BLE001 —— 清理失败不能反过来拆掉 sidecar
            print(
                f"[cancellation] cleanup failed: {type(error).__name__}: {error}",
                file=sys.stderr,
            )


_CURRENT_TOKEN: ContextVar[CancellationToken | None] = ContextVar(
    "dsh_scrapling_cancellation",
    default=None,
)


def current_token() -> CancellationToken | None:
    """返回当前请求绑定的 token；没有请求上下文时为 None。"""
    return _CURRENT_TOKEN.get()


@contextmanager
def bind(token: CancellationToken) -> Iterator[None]:
    """把 token 绑定到当前线程与异步上下文，并在退出时恢复上一层。"""
    previous = _CURRENT_TOKEN.set(token)
    try:
        yield
    finally:
        _CURRENT_TOKEN.reset(previous)


def raise_if_cancelled() -> None:
    """在安全阶段边界检查取消；不试图中断阻塞中的第三方调用。"""
    token = current_token()
    if token is not None and token.cancelled:
        raise RequestCancelled("request was cancelled")
