# 自进化闭环能力增强方案

## 1. 核心目标
实现回测中心的自我进化能力，包括：
- 回测策略迭代机制
- 结果反馈闭环
- 参数自动调优逻辑
- 历史效果沉淀复用

## 2. 主要模块增强

### 2.1 `auto_evolve.py` 新增函数

#### `trigger_evolution_from_backtest()`
根据回测结果触发自进化的主函数，工作流程：
1. 提取回测结果关键指标（夏普、回撤、胜率等）
2. 基于指标调整进化参数（种群大小、变异率、交叉概率）
3. 从盈利策略库加载历史最优种子，偏向沿同一特征方向搜索
4. 运行 EvolutionEngine 进化若干代
5. 将最优结果写入盈利策略库，供 `latest_signal_for` 读取

关键特性：
- IS/OOS 独立验证（避免过拟合）
- 种子基因注入（使用历史最优策略作为种群起点）
- 实验元数据记录（包含parent_sharpe, parent_total_return 等）
- 断点续跑支持（通过 restore_state 恢复 RNG 状态）

#### `feed_best_strategies_to_prediction()`
将盈利策略库中适应度最高的 N 条策略喂给预测系统，实现闭环：
- 支持自动检测行情状态（regime）
- 返回每条策略的详细信息（签名、适应度、夏普、胜率等）
- 模式：`closed_loop_evolution_feed`

#### `auto_tune_parameters_from_history()`
基于历史盈利策略库自动调优参数：
- 分析该品种历史上保存的盈利策略
- 找出成功的参数模式
- 返回建议的参数调整方向
- 包含 MA交叉、RSI、止盈止损、仓位 等维度的分析

### 2.2 现有功能增强

#### `load_profitable()` 新增参数
- `limit`: 最大返回数量，默认 1000，防止加载过多历史记录影响性能
- `sort_by`: 排序字段，“fitness” (默认，高->低) 或 “found_at” (按时间倒序)
- 新增 merge_mode 参数支持 "replace" 或 "merge" 模式

#### `save_profitable()` 新增参数
- `merge_mode`: "replace" (用新条目完全覆盖) 或 "merge" (保留现有 + 只在 fitness 更好的情况下添加新条目)
- 支持每品种最多保留 PER_SYMBOL_KEEP 条策略

## 3. GUI 界面集成

### 3.1 回测页面新增控制

#### 进化策略
- 勾选后：基于当前回测结果触发自进化
- 从盈利策略库加载历史种子，进行进化
- 将最优结果写入盈利策略库
- 将最优策略喂给预测系统（latest_signal_for）
- 界面提示：进化完成适应度、是否成功喂入预测系统

#### 参数自动调优
- 勾选后：分析历史盈利策略，返回关键参数建议
- 显示 MA交叉均线间距、RSI周期/阈值、止盈止损倍数、默认仓位等
- 趋势评估：近期适应度 vs 总体适应度对比

### 3.2 详情折叠面板
- `DetailCollapsiblePanel` 类：将非核心表格置于可折叠面板中，默认折叠
- 仅默认展示核心 KPI（总收益、年化、夏普、最大回撤）
- 点击“▶ 显示详细信息”可展开：成交明细、绩效指标、策略对比、参数敏感度、参数优化
- 点击“▼ 收起”可折叠回核心概览

## 4. 使用流程

### 4.1 进化闭闭环
1. 运行回测 → 查看 KPI 卡片
2. 勾选“进化策略” → 系统自动触发进化引擎
3. 查看信息栏：进化完成适应度、新策略数量
4. 系统将最优策略喂给预测页，实时生成信号
5. 使用 `latest_signal_for(symbol, df)` 读取进化后的信号

### 4.2 参数调优
1. 勾选“参数自动调优”
2. 系统分析该品种历史盈利策略
3. 信息栏显示分析结果和参数调整建议
4. 根据建议微调策略参数，重新回测验证

### 4.3 查看历史最优策略
1. 点击“▶ 显示详细信息”展开详情区域
2. 查看成交明细、绩效指标、策略对比表
3. 在参数优化标签页查看已保存的最优参数组合
4. 使用 `load_profitable(limit=200, sort_by="fitness")` API 编程方式读取

## 5. 防未来函数与风控

### 5.1 IS/OOS 严格分离
- 适应度计算仅使用样本内（IS）区间
- OOS（样本外）验证由 `validate_strategy` 单独检验
- 进化引擎中明确注释：第三轮 A：适应度只用 IS 区间，OOS 段留给 validate_strategy 单独检验

### 5.2 结果标记
- 所有进化结果标注："历史表现不代表未来，不构成任何投资建议，期货交易有杠杆风险"
- 盈利库条目包含 `is_synthetic` 元数据标记
- GUI 须在展示进化结果时显示免责声明

## 6. 示例代码

```python
from ..strategy.auto_evolve import (
    trigger_evolution_from_backtest,
    feed_best_strategies_to_prediction,
    auto_tune_parameters_from_history,
)

# 触发进化
result = trigger_evolution_from_backtest(
    backtest_result={"metrics": {"sharpe": 1.5, "total_return": 0.2}},
    universe=[("rb", "螺纹钢", "D", "SHFE", 10, 0.1)],
    capital=1_000_000.0,
    seed=42,
)

# 把最优策略喂给预测系统
feed_result = feed_best_strategies_to_prediction(top_n=3)

# 参数自动调优
tune_result = auto_tune_parameters_from_history(symbol="rb", lookback=20)
```

## 7. 已修改文件
- `futures_quant/strategy/auto_evolve.py` - 新增 3 个核心函数 + load/save_profitable Enhancement
- `futures_quant/ui/backtest_page.py` - 新增进化/调优控件 + DetailCollapsiblePanel 类
- `docs/diagnosis/phase1_architecture_analysis.md` - 项目架构分析文档
- `docs/diagnosis/phase2_evolution_enhancement.md` - 本增强方案文档