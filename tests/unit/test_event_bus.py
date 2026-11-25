# -*- coding: utf-8 -*-
"""core.events.EventBus 单元测试（第 9 期生产级加固）。

覆盖：
1. subscribe/publish 基本广播；
2. unsubscribe 退订（含幂等：重复/不存在退订不抛异常）；
3. publish 对单个 handler 异常隔离——坏订阅者不得中断广播链、
   不得把异常抛回发布方（e2e test_eventbus_wiring 稳定失败的根因防线）。
"""
from __future__ import annotations

from futures_quant.core.events import EventBus


def test_subscribe_publish_basic():
    bus = EventBus()
    got = []
    h = lambda p: got.append(p)  # noqa: E731
    bus.subscribe("e", h)
    bus.publish("e", {"v": 1})
    assert got == [{"v": 1}]


def test_unsubscribe_removes_handler_and_is_idempotent():
    bus = EventBus()
    got = []
    h = lambda p: got.append(p)  # noqa: E731
    bus.subscribe("e", h)
    assert bus.unsubscribe("e", h) is True
    bus.publish("e", {"v": 1})
    assert got == [], "退订后不应再收到事件"
    # 幂等：重复退订 / 退订不存在的 handler / 不存在的事件均返回 False 不抛
    assert bus.unsubscribe("e", h) is False
    assert bus.unsubscribe("e", lambda p: None) is False
    assert bus.unsubscribe("missing", h) is False


def test_publish_isolates_handler_errors():
    """单个 handler 抛异常时：其余 handler 正常收到，发布方不被波及。

    回归背景：BacktestPage 曾订阅引用不存在方法的 lambda，publish 无异常
    隔离导致 LINKAGE_BUS.push_prediction 整体抛 AttributeError。
    """
    bus = EventBus()
    got = []

    def bad(p):
        raise AttributeError("'X' object has no attribute '_sync'")

    good = lambda p: got.append(p)  # noqa: E731
    bus.subscribe("e", bad)
    bus.subscribe("e", good)
    bus.publish("e", {"v": 2})  # 不应抛出
    assert got == [{"v": 2}], "坏订阅者后面的正常订阅者必须仍收到广播"
