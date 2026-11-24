# 项目架构分析与文档

## 1. 整体技术栈

- **框架**: PyQt6 (GUI), Python 3.x (核心逻辑)
- **数据处理**: pandas, numpy
- **技术指标**: 自定义纯Python实现 (futures_quant/core/indicators.py)，不依赖TA-Lib
- **回测引擎**: 事件驱动 (futures_quant/backtest/backtester.py) / 向量化混合模式
- **策略系统**: 多策略插件架构 (futures_quant/strategy/) - 趋势、突破、网格、马丁、均值回归等
- **AI/预测**: 时序预测模型 (LSTM, TCN, Transformer), GARCH, XGBoost/LightGBM (futures_quant/ai/)
- **参数进化**: 遗传算法 (futures_quant/strategy/auto_evolve.py)
- **配置**: FuturesProject Config 类 (futures_quant/config/settings.py)

## 2. 五层解耦架构

按项目规范实现的五层解耦：

### 第一层：数据层
- **位置**: `futures_quant/data/`
- **职责**: 多数据源接入 (AKShare, TqSdk, CSV, Sina)
- **关键组件**:
  - `akshare_feed.py` - AKShare 数据源（凭据-free）
  - `tqsdk_feed.py` - TqSdk 连接
  - `synthetic.py` - 合成行情（方法验证用）
  - `dominant_chain.py` - 主力连续合约生成
  - `contract_specs.py` - 合约规格（乘数、保证金、手续费）
- **输出**: Bar 数据流，统一到 bar schema

### 第二层：计算核心层
- **位置**: `futures_quant/core/indicators.py`, `futures_quant/strategy/`
- **职责**: 全纯函数化指标计算，无状态设计
- **关键组件**:
  - `atr_last()`, `sma_last()`, `rsi_last()`, `bollinger_last()`, `donchian_last()` - 核心技术指标
  - 所有指标支持日线/分钟线/Tick多周期
  - O(HISTORY_LEN) 复杂度，避免 O(n²) 越界
- **防未来函数**: All indicators use only historical data up to current bar

### 第三层：回测层
- **位置**: `futures_quant/backtest/`, `futures_quant/strategy/auto_evolve.py`
- **职责**: 事件驱动引擎，精准撮合，手续费/保证金/滑点模拟
- **关键组件**:
  - `Backtester` - 主回测引擎，逐根 bar 驱动
  - `TradingEngine` - 交易引擎，信号→风控→撮合→记账
  - `BacktestConfig` - 回测配置快照
  - `GeneStrategy` - 将基因参数解释为具体策略信号
  - `evolver.py` - 遗传算法核心（种群初始化、适应度评估、精英保留、交叉变异）
- **交易规则模拟**:
  - 手续费: 开仓/平昨/平今三种差异化费率
  - 保证金: 按品种动态实时计算
  - 涨跌停板: 扩板规则模拟
  - 逐日盯市结算

### 第四层：AI模型层
- **位置**: `futures_quant/ai/`
- **职责**: 特征工程、时序模型训练、滚动验证、预测推理
- **关键组件**:
  - `evaluation.py` - 统一评估口径（命中率、基准率、Wilson区间、显著性检验）
  - `feedback.py` - 预测结算闭环（把预测结果与真实行情比对，写回样本库）
  - `predictor.py` - FuturesPredictor 基类，特征工程入口
  - `garch.py`, `tcn.py`, `ts_transformer.py` - 不同类型模型
  - `validation.py` - Walk-Forward 滚动时间序列交叉验证
- **防未来函数**:
  - 特征工程采用滚动窗口z-score归一化
  - 样本采用滑动窗口法生成时序样本
  - Walk-Forward 滚动验证，严禁随机划分

### 第五层：界面表现层
- **位置**: `futures_quant/ui/`
- **职责**: 交互输入、K线可视化、信号标注、绩效仪表盘
- **关键组件**:
  - `backtest_page.py` - 策略回测页面（主要UI）
  - `predict_ops_page.py` - 预测操作页面
  - `chart_widget.py` - K线图与多副图
  - `design_system.py` - 主题设计系统（深色主题 #1e1e2e）
  - `states.py` - 统一表格能力（排序/右键菜单/列显隐）
  - `perf_chart.py` - 绩效图表组件

## 3. 数据流转流程

```
用户输入 (合约、策略、周期、日期、资金)
    ↓
UI -> Config (快照)
    ↓
Data Feed -> MarketDataManager.feed (历史行情)
    ↓
Backtester.run() -> TradingEngine (逐根 bar 处理)
    │                                       ↓
    └─> Process bar:
          1. 策略 on_bar(bar) -> 信号产生
          2. 风控校验 (max_single_loss, max_daily_loss等)
          3. BacktestBroker 撮合 (next_open 或 即时)
          4. Portfolio 记账 (权益、保证金、PNL)
          5. 记录到 equity_curve / trades_log
    ↓
Metrics计算 (compute_metrics) -> KPI卡片 / HTML报告 / CSV导出
    ↓
结果展示 (KPI概览、资金曲线图、成交明细表、策略对比)
```

## 4. 当前核心瓶颈

### 4.1 回测中心无法自我进化
**根因**: 虽然 `auto_evolve.py` 存在遗传算法框架，但缺乏与UI的紧密集成和闭环反馈机制：
- 进化结果（最优基因/策略）未持久化到可交易状态
- 无法根据历史运行数据自动选取最优策略参数
- UI中无法直接查看进化历史和适应度趋势
- 缺乏参数自动调优基于过往回测结果的闭环

### 4.2 GUI 信息负荷过重
**根因**: `backtest_page.py` 直接展示所有信息而无层次区分：
- 成交明细、绩效指标、参数优化、敏感度矩阵全部展开显示
- 用户需在冗长的列表中筛选关键信息
- 无折叠/展开机制，视觉压力大

### 4.3 缺乏结果复用
**根因**: 每次回测独立进行，无历史效果沉淀复用机制：
- 优秀策略参数未被记录和复用
- 无法基于过去回测结果指导下一次参数选择
- 缺乏跨回测的适应度积累

## 5. 模块依赖图

```
ui/backtest_page.py
  ↑ depends on
core/engine.py, core/indicators.py
  ↑ depends on
backtest/backtester.py, backtest/runner.py
  ↑ depends on
strategy/*.py (TrendFollowing, Breakout, Grid, etc.)
  ↑ depends on
ai/evaluation.py, ai/feedback.py
  ↑ depends on
data/*.py (akshare_feed, tqsdk_feed, etc.)
  ↑ depends on
config/settings.py

strategy/auto_evolve.py
  ↑ depends on
core/indicators.py, core/types.py
  ↑ depends on
strategy/base.py, strategy/validate.py
  ↑ depends on
ai/feedback.py (record_trade_feedback, trigger_retrain)
  ↑ depends on
data/contract_specs.py

ai/evaluation.py
  ↑ depends on
numpy, pandas
```

## 6. 结论与建议

1. **系统已具备进化基础**: `auto_evolve.py` 提供了完整的遗传算法框架，只需增强闭-loop 集成
2. **GUI需要重构**: 需要引入折叠区域，按“核心信息/详细信息”层级组织
3. **数据流已成熟**: 五层解耦基本完成，关键是要在上层形成闭环
4. **下一步**: 
   - 完善 auto_evolve.py 的闭环（结果持久化、策略选择反馈）
   - 重构 backtest_page.py 使其采用 collapsible 设计
   - 将进化结果反馈到UI和策略选择