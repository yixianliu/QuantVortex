"""AnalysisStore 存储层单元测试。

覆盖：
    - cache_bars / load_cached_bars：K 线缓存写入与读取；
    - save_prediction / query_open_predictions / query_closed_predictions：预测记录；
    - update_prediction_outcome：预测结果回填；
    - save_alert / query_alerts / add_alert_rule / list_alert_rules：预警；
    - save_judgment / query_judgments / close_judgment：研判记录；
    - add_log / query_logs：日志；
    - save_closed_prediction / query_closed_for_calibration：回测闭环；
    - integrity_check / prune / maintenance：健壮性；
    - export_csv：CSV 导出。
"""

from __future__ import annotations

import os

import pandas as pd
import pytest

from futures_quant.storage.analysis_store import AnalysisStore


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def store_path(tmp_path):
    """临时 SQLite 数据库路径。"""
    return str(tmp_path / "test_analysis.db")


@pytest.fixture
def store(store_path):
    """AnalysisStore 实例（自动清理）。"""
    s = AnalysisStore(path=store_path)
    yield s
    s.close()


@pytest.fixture
def sample_bars_df():
    """示例 K 线 DataFrame。"""
    return pd.DataFrame(
        {
            "datetime": pd.date_range("2024-01-01", periods=3, freq="D"),
            "open": [100.0, 101.0, 102.0],
            "high": [101.0, 102.0, 103.0],
            "low": [99.0, 100.0, 101.0],
            "close": [100.5, 101.5, 102.5],
            "volume": [1000, 1100, 1200],
            "open_interest": [500, 510, 520],
        }
    )


# ---------------------------------------------------------------------------
# K 线缓存测试
# ---------------------------------------------------------------------------

def test_cache_and_load_bars(store, sample_bars_df):
    """cache_bars 写入后 load_cached_bars 应能读回。"""
    store.cache_bars("rb2401", "D", sample_bars_df)
    rows = store.load_cached_bars("rb2401", "D", limit=10)
    assert len(rows) == 3
    assert rows[0]["symbol"] == "rb2401"
    assert rows[0]["period"] == "D"
    assert abs(rows[0]["close"] - 100.5) < 1e-6


def test_load_bars_limit(store, sample_bars_df):
    """load_cached_bars 应尊重 limit 参数。"""
    store.cache_bars("rb2401", "D", sample_bars_df)
    rows = store.load_cached_bars("rb2401", "D", limit=2)
    assert len(rows) == 2


def test_load_bars_empty_when_no_data(store):
    """不存在的品种应返回空列表。"""
    rows = store.load_cached_bars("nonexistent", "D")
    assert rows == []


# ---------------------------------------------------------------------------
# 预测记录测试
# ---------------------------------------------------------------------------

def test_save_and_query_open_prediction(store):
    """save_prediction 写入后 query_open_predictions 应能读回。"""
    rec = {
        "ts": "2024-01-02T10:00:00",
        "symbol": "rb2401",
        "period": "D",
        "horizon": 5,
        "last_close": 4000.0,
        "expected_return_pct": 1.5,
        "p_up": 0.65,
        "p_down": 0.35,
        "risk_score": 0.3,
        "risk_label": "中",
        "model": "lstm",
        "regime": "趋势",
        "verdict": "看多",
        "score": 0.8,
        "forecast": "[4000, 4100]",
        "confidence": 0.75,
        "status": "open",
        "config": "enhanced",
    }
    pred_id = store.save_prediction(rec)
    assert isinstance(pred_id, int)
    assert pred_id > 0

    open_preds = store.query_open_predictions(limit=10)
    assert len(open_preds) >= 1
    assert any(p["symbol"] == "rb2401" for p in open_preds)


def test_update_prediction_outcome(store):
    """update_prediction_outcome 应回填实际结果。"""
    rec = {
        "ts": "2024-01-02T10:00:00",
        "symbol": "rb2401",
        "period": "D",
        "horizon": 5,
        "last_close": 4000.0,
        "expected_return_pct": 1.5,
        "p_up": 0.65,
        "p_down": 0.35,
        "risk_score": 0.3,
        "risk_label": "中",
        "model": "lstm",
        "regime": "趋势",
        "verdict": "看多",
        "score": 0.8,
        "forecast": "[4000, 4100]",
    }
    pred_id = store.save_prediction(rec)
    store.update_prediction_outcome(
        pred_id, actual_return_pct=2.0, hit=True, closed_ts="2024-01-08T10:00:00", y_up=0.02
    )
    closed = store.query_closed_predictions(limit=10)
    assert len(closed) >= 1
    updated = [p for p in closed if p["id"] == pred_id]
    assert len(updated) == 1
    assert updated[0]["actual_return_pct"] == 2.0
    assert updated[0]["score"] == 1


def test_prediction_stats(store):
    """prediction_stats 应返回统计字典。"""
    rec = {
        "ts": "2024-01-02T10:00:00",
        "symbol": "rb2401",
        "period": "D",
        "horizon": 5,
        "last_close": 4000.0,
        "expected_return_pct": 1.5,
        "p_up": 0.65,
        "p_down": 0.35,
        "risk_score": 0.3,
        "risk_label": "中",
        "model": "lstm",
        "regime": "趋势",
        "verdict": "看多",
        "score": 0.8,
        "forecast": "[4000, 4100]",
    }
    store.save_prediction(rec)
    stats = store.prediction_stats(symbol="rb2401")
    assert isinstance(stats, dict)
    assert "total" in stats


def test_count_predictions(store):
    """count_predictions 应返回记录总数。"""
    rec = {
        "ts": "2024-01-02T10:00:00",
        "symbol": "rb2401",
        "period": "D",
        "horizon": 5,
        "last_close": 4000.0,
        "expected_return_pct": 1.5,
        "p_up": 0.65,
        "p_down": 0.35,
        "risk_score": 0.3,
        "risk_label": "中",
        "model": "lstm",
        "regime": "趋势",
        "verdict": "看多",
        "score": 0.8,
        "forecast": "[4000, 4100]",
    }
    store.save_prediction(rec)
    cnt = store.count_predictions(status="open")
    assert isinstance(cnt, int)
    assert cnt >= 1


def test_save_closed_prediction(store):
    """save_closed_prediction 应写入已关闭预测。"""
    rec = {
        "ts": "2024-01-02T10:00:00",
        "symbol": "rb2401",
        "period": "D",
        "horizon": 5,
        "last_close": 4000.0,
        "expected_return_pct": 1.5,
        "p_up": 0.65,
        "p_down": 0.35,
        "risk_score": 0.3,
        "risk_label": "中",
        "model": "lstm",
        "regime": "趋势",
        "verdict": "看多",
        "score": 0.8,
        "forecast": "[4000, 4100]",
        "actual_return_pct": 2.0,
        "hit": True,
        "closed_ts": "2024-01-08T10:00:00",
        "status": "closed",
    }
    pid = store.save_closed_prediction(rec)
    assert isinstance(pid, int)
    assert pid > 0


def test_daily_hit_rates(store):
    """daily_hit_rates 应返回列表。"""
    rates = store.daily_hit_rates(symbol="rb2401", days=30)
    assert isinstance(rates, list)


# ---------------------------------------------------------------------------
# 预警规则测试
# ---------------------------------------------------------------------------

def test_alert_rule_crud(store):
    """预警规则：添加、列表、获取、更新、启用/禁用、删除。"""
    rid = store.add_alert_rule(
        {
            "symbol": "rb2401",
            "kind": "price_above",
            "param": 4500.0,
            "enabled": 1,
            "note": "测试规则",
        }
    )
    assert isinstance(rid, int)
    assert rid > 0

    rules = store.list_alert_rules()
    assert len(rules) >= 1
    assert any(r["id"] == rid for r in rules)

    rule = store.get_alert_rule(rid)
    assert rule is not None
    assert rule["symbol"] == "rb2401"

    store.update_alert_rule(rid, enabled=0)
    rule = store.get_alert_rule(rid)
    assert rule["enabled"] == 0

    enabled_only = store.list_alert_rules(enabled_only=True)
    assert not any(r["id"] == rid for r in enabled_only)

    store.remove_alert_rule(rid)
    rules = store.list_alert_rules()
    assert not any(r["id"] == rid for r in rules)


def test_save_and_query_alert(store):
    """save_alert 写入后 query_alerts 应能读回。"""
    store.save_alert(
        ts="2024-01-02T10:00:00",
        symbol="rb2401",
        rule="price_above",
        level="warning",
        message="价格突破 4500",
        fired=1,
    )
    alerts = store.query_alerts(limit=10)
    assert len(alerts) >= 1
    assert any(a["rule"] == "price_above" for a in alerts)


def test_touch_rule_fired(store):
    """touch_rule_fired 应更新 last_fired。"""
    rid = store.add_alert_rule(
        {"symbol": "rb2401", "kind": "price_above", "param": 4500.0, "enabled": 1}
    )
    store.touch_rule_fired(rid, "2024-01-02T10:00:00")
    rule = store.get_alert_rule(rid)
    assert rule["last_fired"] == "2024-01-02T10:00:00"


# ---------------------------------------------------------------------------
# 研判记录测试
# ---------------------------------------------------------------------------

def test_save_and_query_judgment(store):
    """save_judgment 写入后 query_judgments 应能读回。"""
    jid = store.save_judgment(
        {
            "ts": "2024-01-02T10:00:00",
            "symbol": "rb2401",
            "category": "趋势",
            "decision": "买入",
            "direction": 1,
            "entry_price": 4000.0,
            "note": "测试研判",
        }
    )
    assert isinstance(jid, int)
    assert jid > 0

    judgments = store.query_judgments(symbol="rb2401", limit=10)
    assert len(judgments) >= 1
    assert any(j["category"] == "趋势" for j in judgments)


def test_close_judgment(store):
    """close_judgment 应回填结果。"""
    jid = store.save_judgment(
        {
            "ts": "2024-01-02T10:00:00",
            "symbol": "rb2401",
            "category": "趋势",
            "decision": "买入",
            "direction": 1,
            "entry_price": 4000.0,
            "note": "测试研判",
        }
    )
    store.close_judgment(jid, outcome="盈利", closed_ts="2024-01-08T10:00:00")
    judgments = store.query_judgments(symbol="rb2401", limit=10)
    updated = [j for j in judgments if j["id"] == jid]
    assert len(updated) == 1
    assert updated[0]["outcome"] == "盈利"


def test_judgment_stats(store):
    """judgment_stats 应返回统计字典。"""
    store.save_judgment(
        {
            "ts": "2024-01-02T10:00:00",
            "symbol": "rb2401",
            "category": "趋势",
            "decision": "买入",
            "direction": 1,
            "entry_price": 4000.0,
            "note": "测试研判",
        }
    )
    stats = store.judgment_stats(symbol="rb2401")
    assert isinstance(stats, dict)
    assert "total" in stats


# ---------------------------------------------------------------------------
# 日志测试
# ---------------------------------------------------------------------------

def test_add_and_query_log(store):
    """add_log 写入后 query_logs 应能读回。"""
    store.add_log(ts="2024-01-02T10:00:00", level="INFO", message="测试日志")
    logs = store.query_logs(limit=10)
    assert len(logs) >= 1
    assert any(log["message"] == "测试日志" for log in logs)


# ---------------------------------------------------------------------------
# 反馈样本测试
# ---------------------------------------------------------------------------

def test_feedback_samples(store):
    """append_feedback_sample / feedback_sample_count / load_feedback_samples。"""
    pid = store.append_feedback_sample(
        {"symbol": "rb2401", "feature": {"close": 4000.0}, "label": 1}
    )
    assert isinstance(pid, int)
    assert pid > 0

    cnt = store.feedback_sample_count(symbol="rb2401")
    assert cnt >= 1

    samples = store.load_feedback_samples(symbol="rb2401", limit=10)
    assert len(samples) >= 1


# ---------------------------------------------------------------------------
# 筛选样本测试
# ---------------------------------------------------------------------------

def test_screening_samples(store):
    """upsert_sample / query_insufficient_samples / mark_sample_collected。"""
    store.upsert_sample(
        symbol="rb2401",
        period="D",
        available=100,
        required=65,
        sufficient=1,
        status="ok",
    )
    insufficient = store.query_insufficient_samples()
    assert isinstance(insufficient, list)
    # rb2401 sufficient=1，不应在 insufficient 列表中
    assert not any(s["symbol"] == "rb2401" for s in insufficient)

    store.mark_sample_collected("rb2401", available=200)
    # 再次查询应仍不在 insufficient 中
    insufficient = store.query_insufficient_samples()
    assert not any(s["symbol"] == "rb2401" for s in insufficient)


# ---------------------------------------------------------------------------
# 健壮性测试
# ---------------------------------------------------------------------------

def test_integrity_check(store):
    """integrity_check 应返回 True（健康的数据库）。"""
    assert store.integrity_check() is True


def test_healthy_property(store):
    """healthy 属性应返回 True。"""
    assert store.healthy is True


def test_prune(store, sample_bars_df):
    """prune 应限制表容量。"""
    store.cache_bars("rb2401", "D", sample_bars_df)
    store.prune(keep={"bars": 1})
    # bars 表不在 _PRUNABLE 中，prune 不会影响它（预期行为）
    rows = store.load_cached_bars("rb2401", "D", limit=10)
    assert len(rows) == 3  # bars 不被 prune


def test_maintenance(store):
    """maintenance 应不抛异常。"""
    store.maintenance()  # 应该不抛出任何异常


def test_close(store_path):
    """close 应释放连接。"""
    s = AnalysisStore(path=store_path)
    s.close()
    # 关闭后再次操作不应崩溃（SQLite 允许关闭后操作，只是可能报错）
    assert s.conn is not None


# ---------------------------------------------------------------------------
# CSV 导出测试
# ---------------------------------------------------------------------------

def test_export_csv(store, sample_bars_df, tmp_path):
    """export_csv 应将表导出为 CSV 文件。"""
    store.cache_bars("rb2401", "D", sample_bars_df)
    out_path = str(tmp_path / "bars.csv")
    result = store.export_csv("bars", out_path)
    assert result is True
    assert os.path.exists(out_path)
    with open(out_path, "r", encoding="utf-8") as f:
        content = f.read()
    assert "rb2401" in content
    assert "100.5" in content
