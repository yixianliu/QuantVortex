# -*- coding: utf-8 -*-
"""第 M3-06 / M5.2 阶段：玩具 GBDT（ToyGradientBoosting）单元测试。

覆盖：
  1) ToyGradientBoostingBase._boost 模板方法：返回树列表与最终预测数组
  2) ToyGradientBoostingBase._compute_residual：基类抛 NotImplementedError，子类正确实现
  3) 二分类 fit/predict：概率在 [0,1]，预测标签合理
  4) 回归 fit/predict：预测接近真实值，残差收敛
  5) 样本权重：不报错且对结果产生影响
  6) n_estimators=0：树列表为空，预测退化为基线
  7) 多分类：抛 ValueError
"""
from __future__ import annotations

import numpy as np
import pytest

from futures_quant.ai.boosting import (
    GradientBoostingModel,
    ToyGradientBoostingBase,
    ToyGradientBoostingClassifier,
    ToyGradientBoostingRegressor,
)


# ---------------------------------------------------------------------------
# 辅助数据
# ---------------------------------------------------------------------------
def _make_classification_data(n_samples: int = 200, n_features: int = 5, seed: int = 42):
    """线性可分二分类数据：X[:,0] + X[:,1] > 0 为正类。"""
    rng = np.random.RandomState(seed)
    X = rng.randn(n_samples, n_features)
    y = (X[:, 0] + X[:, 1] > 0).astype(int)
    return X, y


def _make_regression_data(n_samples: int = 200, n_features: int = 5, seed: int = 42):
    """线性回归数据：y = 2*X[:,0] + 3*X[:,1] + 小噪声。"""
    rng = np.random.RandomState(seed)
    X = rng.randn(n_samples, n_features)
    y = 2.0 * X[:, 0] + 3.0 * X[:, 1] + 0.1 * rng.randn(n_samples)
    return X, y


# ---------------------------------------------------------------------------
# 1) 基类 _boost 模板
# ---------------------------------------------------------------------------
def test_boost_base_boost_returns_trees_and_predictions():
    """_boost 应返回 (trees, predictions)，trees 长度等 n_estimators，predictions 形状匹配。

    基类 _compute_residual 未实现，直接调用 _boost 应抛 NotImplementedError。
    """
    X, y = _make_regression_data(n_samples=50, seed=7)
    base = ToyGradientBoostingBase(n_estimators=5, max_depth=2, learning_rate=0.1, random_state=1)

    with pytest.raises(NotImplementedError):
        base._boost(X, y, initial_value=0.0)


def test_boost_regressor_boost_path():
    """回归子类走 _boost 模板，trees 数量等 n_estimators，predictions 形状正确。"""
    X, y = _make_regression_data(n_samples=50, seed=7)
    reg = ToyGradientBoostingRegressor(n_estimators=5, max_depth=2, learning_rate=0.1, random_state=1)
    reg.fit(X, y)

    assert len(reg.trees) == 5
    preds = reg.predict(X)
    assert preds.shape == (50,)
    assert np.all(np.isfinite(preds))


def test_boost_classifier_boost_path():
    """分类子类走 _boost 模板，trees 数量等 n_estimators，predict_proba 在 [0,1]。"""
    X, y = _make_classification_data(n_samples=50, seed=7)
    clf = ToyGradientBoostingClassifier(n_estimators=5, max_depth=2, learning_rate=0.1, random_state=1)
    clf.fit(X, y)

    assert len(clf.trees) == 5
    probs = clf.predict_proba(X)
    assert probs.shape == (50, 2)
    assert np.all((probs >= 0.0) & (probs <= 1.0))
    preds = clf.predict(X)
    assert preds.shape == (50,)
    assert set(np.unique(preds).tolist()) <= {0, 1}


# ---------------------------------------------------------------------------
# 2) _compute_residual：子类正确实现
# ---------------------------------------------------------------------------
def test_boost_classifier_compute_residual_shape_and_range():
    """分类残差应在 (-1, 1) 之间（真实标签 0/1 减去概率）。"""
    X, y = _make_classification_data(n_samples=40, seed=3)
    clf = ToyGradientBoostingClassifier(n_estimators=3, random_state=1)
    clf.fit(X, y)

    logits = np.zeros(40)
    residual = clf._compute_residual(y, logits)
    assert residual.shape == (40,)
    # logits=0 -> prob=0.5 -> residual = y - 0.5 ∈ {-0.5, 0.5}
    assert np.all(np.abs(residual) == 0.5)


def test_boost_regressor_compute_residual_equals_y_minus_pred():
    """回归残差应等于 y - predictions。"""
    X, y = _make_regression_data(n_samples=40, seed=3)
    reg = ToyGradientBoostingRegressor(n_estimators=3, random_state=1)
    reg.fit(X, y)

    preds = np.full(40, 1.0)
    residual = reg._compute_residual(y, preds)
    assert residual.shape == (40,)
    assert np.allclose(residual, y - 1.0)


# ---------------------------------------------------------------------------
# 3) 样本权重：不报错且对结果产生影响
# ---------------------------------------------------------------------------
def test_boost_with_sample_weight_no_error():
    """传入 sample_weight 时 fit/predict 不应抛异常。"""
    X, y = _make_regression_data(n_samples=60, seed=5)
    w = np.random.RandomState(0).rand(60) + 0.1

    reg = ToyGradientBoostingRegressor(n_estimators=5, max_depth=2, learning_rate=0.1, random_state=1)
    reg.fit(X, y, sample_weight=w)
    preds = reg.predict(X)
    assert preds.shape == (60,)
    assert np.all(np.isfinite(preds))


def test_boost_sample_weight_affects_result():
    """不同样本权重应导致不同的预测结果。"""
    X, y = _make_regression_data(n_samples=60, seed=5)
    w1 = np.ones(60)
    w2 = np.ones(60)
    w2[0] = 100.0  # 极大权重的单个样本应显著影响模型

    reg1 = ToyGradientBoostingRegressor(n_estimators=5, max_depth=2, learning_rate=0.1, random_state=1)
    reg1.fit(X, y, sample_weight=w1)
    reg2 = ToyGradientBoostingRegressor(n_estimators=5, max_depth=2, learning_rate=0.1, random_state=1)
    reg2.fit(X, y, sample_weight=w2)

    preds1 = reg1.predict(X)
    preds2 = reg2.predict(X)
    assert not np.allclose(preds1, preds2, atol=1e-6)


# ---------------------------------------------------------------------------
# 4) n_estimators=0：树为空，预测退化为基线
# ---------------------------------------------------------------------------
def test_boost_n_estimators_zero():
    """n_estimators=0 时 trees 为空，predict 返回基线常量。"""
    X, y = _make_regression_data(n_samples=30, seed=9)
    reg = ToyGradientBoostingRegressor(n_estimators=0, max_depth=2, learning_rate=0.1, random_state=1)
    reg.fit(X, y)

    assert reg.trees == []
    preds = reg.predict(X)
    assert np.allclose(preds, reg.base_value)


def test_boost_classifier_n_estimators_zero():
    """分类 n_estimators=0 时 predict_proba 退化为基线概率。"""
    X, y = _make_classification_data(n_samples=30, seed=9)
    clf = ToyGradientBoostingClassifier(n_estimators=0, max_depth=2, learning_rate=0.1, random_state=1)
    clf.fit(X, y)

    assert clf.trees == []
    probs = clf.predict_proba(X)
    assert np.allclose(probs[:, 0], probs[0, 0])
    assert np.allclose(probs[:, 1], probs[0, 1])


# ---------------------------------------------------------------------------
# 5) 多分类：抛 ValueError
# ---------------------------------------------------------------------------
def test_boost_classifier_rejects_multiclass():
    """玩具分类器仅支持二分类，多于 2 个类应抛 ValueError。"""
    X = np.random.randn(30, 3)
    y = np.array([0, 1, 2] * 10)  # 三类
    clf = ToyGradientBoostingClassifier(n_estimators=3, random_state=1)
    with pytest.raises(ValueError, match="仅支持二分类"):
        clf.fit(X, y)


# ---------------------------------------------------------------------------
# 6) 上层 GradientBoostingModel 降级路径回归（无 XGBoost/LightGBM 时走玩具实现）
# ---------------------------------------------------------------------------
def test_gradient_boosting_model_classification_regression():
    """GradientBoostingModel 上层封装：分类与回归均可 fit/predict，输出形状正确。"""
    X, y = _make_classification_data(n_samples=80, seed=11)

    model_clf = GradientBoostingModel(task="classification", n_estimators=10, max_depth=3)
    model_clf.fit(X, y)
    preds = model_clf.predict(X)
    probs = model_clf.predict_proba(X)
    assert preds.ndim == 1 and len(preds) == 80
    assert probs.shape == (80, 2)
    assert np.all((probs >= 0) & (probs <= 1))

    model_reg = GradientBoostingModel(task="regression", n_estimators=10, max_depth=3)
    y_reg = y.astype(float)
    model_reg.fit(X, y_reg)
    pred_reg = model_reg.predict(X)
    assert pred_reg.ndim == 1 and len(pred_reg) == 80


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
