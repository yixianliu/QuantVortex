"""事件总线。

M3.5：替代 linkage_bus，实现 publish/subscribe 机制。

生产级加固（第 9 期）：
- 新增 ``unsubscribe``：UI 页面订阅全局单例总线后必须在析构前退订，
  否则 lambda 捕获 self 使总线长期持有已销毁页面 → use-after-free；
- ``publish`` 对单个 handler 异常做隔离并记日志：一个坏订阅者不得
  中断整条广播链，也不得把异常抛回业务发布方（实测曾导致
  预测页 push 时因回测页坏订阅整体报错）。
"""

from __future__ import annotations

import logging
from typing import Callable, Dict, List

logger = logging.getLogger(__name__)


class EventBus:
    def __init__(self):
        self._listeners: Dict[str, List[Callable]] = {}

    def subscribe(self, event: str, handler: Callable):
        self._listeners.setdefault(event, []).append(handler)

    def unsubscribe(self, event: str, handler: Callable) -> bool:
        """退订指定 handler；不存在时返回 False（幂等，不抛异常）。"""
        lst = self._listeners.get(event)
        if not lst:
            return False
        try:
            lst.remove(handler)
            return True
        except ValueError:
            return False

    def publish(self, event: str, payload: dict):
        for handler in list(self._listeners.get(event, [])):
            try:
                handler(payload)
            except Exception:  # noqa: BLE001
                # 单个订阅者失败不影响其余订阅者与发布方
                logger.exception("事件订阅者执行失败 event=%s handler=%r", event, handler)


bus = EventBus()
