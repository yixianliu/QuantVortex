"""回测中心持久化存储层（SQLite，WAL 模式，线程安全）。

职责：
    - evolve_state   ：进化引擎断点状态 / 最新快照（KV，JSON 序列化）——
                       程序重启后无缝恢复到上次退出时的进度；
    - evolve_history ：历次回测（每一代进化）的完整结果——时间戳、品种、
                       代数、最优策略参数与全部指标，供历史查看与对比；
    - evolve_log     ：学习日志，重启后回放。

阶段8（可追溯与库治理）：
    - evolve_history 新增 run_id / data_fingerprint / seed / params_json /
      data_source / created_at / is_synthetic / as_of 列，用于回答
      「这条结果是用什么数据、什么参数、什么种子跑出来的」；
    - 迁移前写入的老行没有指纹，读取端显式标注 `trace_status="legacy_missing"`，
      对应字段返回 None，**绝不伪造**；
    - 空行（无 symbol/指标/成交/曲线）迁移时先归档进 evolve_history_archive 再删除，
      可回滚；prune() 后按空闲页占比自动 VACUUM，实测体积可见下降。

设计要点（高效可靠、不阻塞 GUI）：
    - WAL + synchronous=NORMAL：崩溃可恢复，写入亚毫秒级；
    - check_same_thread=False + threading.Lock：允许 Worker 后台线程直接
      落库（重量级写入全部发生在回测线程内，GUI 线程仅偶发小写入）；
    - 自动限容（history 1000 / log 500），防止无限膨胀拖慢读写。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sqlite3
import threading
from typing import Any, Optional

from ..runtime import normalize_data_path

logger = logging.getLogger(__name__)

# evolve_history 阶段8 新增列（列名, SQLite 类型）；老库迁移时幂等补齐
_TRACE_COLUMNS = (
    ("run_id", "TEXT"),
    ("data_fingerprint", "TEXT"),
    ("seed", "INTEGER"),
    ("params_json", "TEXT"),
    ("data_source", "TEXT"),
    ("created_at", "TEXT"),
    ("is_synthetic", "INTEGER"),
    ("as_of", "TEXT"),
)

# 「空行」判定：无指标、无成交、无曲线、无最优签名（历史脏数据，任何页面都用不到）
_EMPTY_ROW_WHERE = (
    "COALESCE(metrics_json, '') IN ('', '{}') "
    "AND COALESCE(trades_json, '') = '' "
    "AND COALESCE(equity_curve_json, '') = '' "
    "AND COALESCE(best_signature, '') = ''"
)

# 第 3 期：独立回测运行表（不复用 evolve_history，避免「进化代理」与「单次回测」
# 两种语义混在一张表里，出现误读）。只存 KPI + 参数快照 + 指纹 + 摘要哈希，
# 完整成交/曲线按需重跑或由 export 落盘。
_RUN_TABLE = "backtest_runs"
_RUN_COLUMNS = (
    ("run_id", "TEXT"),
    ("created_at", "TEXT"),
    ("symbol", "TEXT"),
    ("start", "TEXT"),
    ("end", "TEXT"),
    ("period", "TEXT"),
    ("strategy_name", "TEXT"),
    ("seed", "INTEGER"),
    ("params_hash", "TEXT"),
    ("params_json", "TEXT"),
    ("data_fingerprint", "TEXT"),
    ("data_rows", "INTEGER"),
    ("data_first", "TEXT"),
    ("data_last", "TEXT"),
    ("data_source", "TEXT"),
    ("is_synthetic", "INTEGER"),
    ("is_stale", "INTEGER"),
    ("as_of", "TEXT"),
    ("code_version", "TEXT"),
    ("metrics_json", "TEXT"),
    ("trades_digest", "TEXT"),
    ("equity_digest", "TEXT"),
    ("result_hash", "TEXT"),
    ("duration_ms", "REAL"),
    ("attempts", "INTEGER DEFAULT 1"),
    ("note", "TEXT"),
)


class BacktestStore:
    """回测中心专用持久化库（data/quant_backtest.db）。"""

    _PRUNE = {"evolve_history": 1000, "evolve_log": 500}
    # VACUUM 触发门槛：空闲页 ≥ max(200 页≈0.8MB, 全库页数的 10%)。
    # 门槛存在的原因是 VACUUM 会整库重写：本机实测 205MB 库耗时约 6.6s，
    # 若每代进化启动都无条件压缩会明显卡住 UI；只有释放空间达到全库 10%
    # （约 16MB / 120 条历史）时才压缩一次。
    _VACUUM_MIN_FREE_PAGES = 200
    _VACUUM_MIN_FREE_RATIO = 0.10

    def __init__(self, path: str = "data/quant_backtest.db") -> None:
        """初始化相关对象。

        参数:
            path: str"""
        self.path = normalize_data_path(path, "quant_backtest.db")
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        # 记录「连接前是否已存在非空库」，用于判断新表迁移是否需要先备份
        self._pre_existing = os.path.exists(self.path) and os.path.getsize(self.path) > 0
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()
        self._migrate_schema()
        self._ensure_run_table()

    def _init_schema(self) -> None:
        """初始化表结构。"""
        with self._lock:
            self.conn.executescript(
                """
            CREATE TABLE IF NOT EXISTS evolve_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_ts TEXT);

            CREATE TABLE IF NOT EXISTS evolve_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                symbol TEXT, symbol_name TEXT, period TEXT,
                generation INTEGER, gen_in_symbol INTEGER,
                pop_size INTEGER,
                best_desc TEXT, best_signature TEXT,
                total_return REAL, annual_return REAL, sharpe REAL,
                max_drawdown REAL, win_rate REAL, trades INTEGER,
                fitness REAL,
                new_profitable INTEGER,
                profitable_total INTEGER,
                gene_json TEXT, metrics_json TEXT,
                trades_json TEXT, equity_curve_json TEXT);
            CREATE INDEX IF NOT EXISTS ix_hist_sym
                ON evolve_history(symbol, generation);

            CREATE TABLE IF NOT EXISTS evolve_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, text TEXT);

            -- 阶段8：空行/脏行归档表（迁移只做「归档 + 删除」，可随时原样回填）
            CREATE TABLE IF NOT EXISTS evolve_history_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                src_id INTEGER,
                archived_ts TEXT,
                reason TEXT,
                payload_json TEXT);
            """
            )
            self.conn.commit()

    def _migrate_schema(self) -> None:
        """增量迁移（幂等）：补齐历史表列 + 归档清理空行 + 记录 schema_version。

        CREATE TABLE IF NOT EXISTS 不会修改既有表，老用户升级后数据目录里的
        quant_backtest.db 仍是旧 schema，会导致 add_history 抛
        'no column named trades_json/run_id'。此处幂等补齐，避免升级后落库静默失败。

        回滚方式：迁移只新增列与归档表，不修改既有非空行内容；如需回滚，
        把 evolve_history_archive 里 reason='empty_row' 的 payload_json 重新
        INSERT 回 evolve_history，然后恢复 data/backups/ 下的备份文件即可。
        """
        with self._lock:
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(evolve_history)").fetchall()}
            # R6 列（保持原有迁移行为）
            for col, ddl in (("trades_json", "TEXT"), ("equity_curve_json", "TEXT")):
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE evolve_history ADD COLUMN {col} {ddl}")
            # 阶段8 可追溯列
            for col, ddl in _TRACE_COLUMNS:
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE evolve_history ADD COLUMN {col} {ddl}")
            self.conn.commit()
        # 空行归档清理（独立事务，失败不影响新列可用性）
        purged = self.purge_empty_history()
        if purged.get("deleted"):
            logger.warning(
                "历史库清理空行：归档 %s 行、删除 %s 行",
                purged.get("archived"),
                purged.get("deleted"),
            )
        try:
            self.save_state("schema_version", {"version": 8})
        except Exception as e:  # noqa: BLE001
            logger.debug("记录 schema_version 失败：%s", e)

    # ------------------------------------------------------------------
    # 第 3 期：独立回测运行表（幂等迁移 + 迁移前备份）
    # ------------------------------------------------------------------
    def _ensure_run_table(self) -> None:
        """创建/补齐 `backtest_runs`（幂等）。

        若连接前库已存在且还没有该表，说明是「老库升级」：先用 sqlite3
        backup API 写一份带时间戳的完整备份到同目录 backups/，再建表。
        新建库（不存在或 0 字节）不备份，避免测试/临时库产生垃圾文件。
        """
        with self._lock:
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({_RUN_TABLE})").fetchall()}
            if not cols:
                if self._pre_existing:
                    self._backup_before_migration()
                self.conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {_RUN_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT UNIQUE NOT NULL,
                        created_at TEXT,
                        symbol TEXT, start TEXT, end TEXT, period TEXT,
                        strategy_name TEXT,
                        seed INTEGER,
                        params_hash TEXT,
                        params_json TEXT,
                        data_fingerprint TEXT,
                        data_rows INTEGER,
                        data_first TEXT, data_last TEXT,
                        data_source TEXT,
                        is_synthetic INTEGER, is_stale INTEGER,
                        as_of TEXT,
                        code_version TEXT,
                        metrics_json TEXT,
                        trades_digest TEXT, equity_digest TEXT, result_hash TEXT,
                        duration_ms REAL,
                        attempts INTEGER DEFAULT 1,
                        note TEXT)"""
                )
            else:
                for col, ddl in _RUN_COLUMNS:
                    if col not in cols:
                        self.conn.execute(f"ALTER TABLE {_RUN_TABLE} ADD COLUMN {col} {ddl}")
            self.conn.execute(
                f"CREATE INDEX IF NOT EXISTS ix_runs_sym " f"ON {_RUN_TABLE}(symbol, created_at)"
            )
            self.conn.commit()

    def _backup_before_migration(self) -> Optional[str]:
        """迁移前整库备份（带时间戳，不覆盖已有文件）。

        使用 sqlite3 的 backup API 而非 shutil.copy：WAL 模式下直接拷贝主库
        文件可能拿到不一致的页，backup API 会按事务一致性复制。
        备份目录与原库同级的 backups/（生产库即 data/backups/）。
        """
        try:
            db_dir = os.path.dirname(self.path) or "."
            backup_dir = os.path.join(db_dir, "backups")
            os.makedirs(backup_dir, exist_ok=True)
            stem = os.path.splitext(os.path.basename(self.path))[0]
            ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = os.path.join(backup_dir, f"{stem}_phase9_{ts}.db")
            i = 1
            while os.path.exists(dest):  # 同一秒多次迁移时不覆盖旧备份
                dest = os.path.join(backup_dir, f"{stem}_phase9_{ts}_{i}.db")
                i += 1
            with sqlite3.connect(dest) as dst:
                self.conn.backup(dst)
            logger.info("backtest_runs 迁移前备份完成：%s", dest)
            return dest
        except Exception as e:  # noqa: BLE001
            # 备份失败必须中止建表，避免「无备份就改生产库」
            raise RuntimeError(f"回测库迁移前备份失败，已中止建表：{e}") from e

    def save_run(self, record: dict) -> Optional[int]:
        """写入一条回测运行记录（按 run_id 幂等 upsert）。

        同一 run_id 重复写入（复跑校验/重复导出）时 attempts +1，便于识别
        「同参数同数据被重复执行过几次」，而不是插入重复行。
        """
        run_id = record.get("run_id")
        if not run_id:
            logger.warning("拒绝写入无 run_id 的回测记录")
            return None
        metrics_json = json.dumps(record.get("metrics") or {}, ensure_ascii=False, default=str)
        values = {
            "run_id": run_id,
            "created_at": record.get("created_at")
            or dt.datetime.now().isoformat(timespec="seconds"),
            "symbol": record.get("symbol"),
            "start": record.get("start"),
            "end": record.get("end"),
            "period": record.get("period"),
            "strategy_name": record.get("strategy_name"),
            "seed": record.get("seed"),
            "params_hash": record.get("params_hash"),
            "params_json": record.get("params_json"),
            "data_fingerprint": record.get("data_fingerprint"),
            "data_rows": record.get("data_rows"),
            "data_first": record.get("data_first"),
            "data_last": record.get("data_last"),
            "data_source": record.get("data_source"),
            "is_synthetic": (
                int(bool(record.get("is_synthetic")))
                if record.get("is_synthetic") is not None
                else None
            ),
            "is_stale": (
                int(bool(record.get("is_stale"))) if record.get("is_stale") is not None else None
            ),
            "as_of": record.get("as_of"),
            "code_version": record.get("code_version"),
            "metrics_json": metrics_json,
            "trades_digest": record.get("trades_digest"),
            "equity_digest": record.get("equity_digest"),
            "result_hash": record.get("result_hash"),
            "duration_ms": record.get("duration_ms"),
            "note": record.get("note"),
        }
        cols = ", ".join(values.keys())
        marks = ", ".join("?" for _ in values)
        updates = ", ".join(f"{k}=excluded.{k}" for k in values if k != "run_id")
        with self._lock:
            try:
                self.conn.execute(
                    f"INSERT INTO {_RUN_TABLE}({cols}) VALUES({marks}) "
                    f"ON CONFLICT(run_id) DO UPDATE SET {updates}, "
                    f"attempts=COALESCE(attempts, 1)+1",
                    tuple(values.values()),
                )
                self.conn.commit()
                row = self.conn.execute(
                    f"SELECT id FROM {_RUN_TABLE} WHERE run_id=?", (run_id, )
                ).fetchone()
                return int(row[0]) if row else None
            except Exception as e:  # noqa: BLE001
                logger.warning("写入回测运行记录失败：%s", e)
                try:
                    self.conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                return None

    def get_run(self, run_id: str) -> Optional[dict]:
        """按 run_id 读取一条运行记录（解析参数快照与 KPI）。"""
        try:
            with self._lock:
                row = self.conn.execute(
                    f"SELECT * FROM {_RUN_TABLE} WHERE run_id=?", (run_id, )
                ).fetchone()
            if row is None:
                return None
            rec = dict(row)
            for key, alias in (("params_json", "params"), ("metrics_json", "metrics")):
                if rec.get(key):
                    try:
                        rec[alias] = json.loads(rec[key])
                    except Exception:  # noqa: BLE001
                        rec[alias] = None
                else:
                    rec[alias] = None
            rec["trace_status"] = "ok" if rec.get("data_fingerprint") else "legacy_missing"
            return rec
        except Exception as e:  # noqa: BLE001
            logger.warning("读取回测运行记录失败：%s", e)
            return None

    def recent_runs(self, limit: int = 200, symbol: Optional[str] = None) -> list:
        """最近的运行记录（可按品种过滤），按写入时间倒序。"""
        try:
            with self._lock:
                if symbol:
                    rows = self.conn.execute(
                        f"SELECT * FROM {_RUN_TABLE} WHERE symbol=? " f"ORDER BY id DESC LIMIT ?",
                        (symbol, limit),
                    ).fetchall()
                else:
                    rows = self.conn.execute(
                        f"SELECT * FROM {_RUN_TABLE} ORDER BY id DESC LIMIT ?", (limit, )
                    ).fetchall()
            return [dict(r) for r in rows]
        except Exception:  # noqa: BLE001
            return []

    def count_runs(self) -> int:
        try:
            with self._lock:
                return int(self.conn.execute(f"SELECT COUNT(*) FROM {_RUN_TABLE}").fetchone()[0])
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------------
    # 阶段8：空行归档清理 / 成本实测
    # ------------------------------------------------------------------
    def purge_empty_history(self) -> dict:
        """归档并删除「全空」历史行（幂等）。

        空行定义见 `_EMPTY_ROW_WHERE`：无指标、无成交、无曲线、无最优签名。
        这类行由早期落库缺陷产生，任何页面都展示不出内容。删除前先写归档表，
        保留原始整行 JSON，便于回填复核，绝不直接销毁数据。
        """
        result = {"archived": 0, "deleted": 0}
        with self._lock:
            try:
                rows = self.conn.execute(
                    f"SELECT * FROM evolve_history WHERE {_EMPTY_ROW_WHERE}"
                ).fetchall()
                for row in rows:
                    self.conn.execute(
                        "INSERT INTO evolve_history_archive"
                        "(src_id, archived_ts, reason, payload_json) VALUES(?, ?, ?, ?)",
                        (
                            row["id"],
                            dt.datetime.now().isoformat(timespec="seconds"),
                            "empty_row",
                            json.dumps(dict(row), ensure_ascii=False, default=str),
                        ),
                    )
                result["archived"] = len(rows)
                if rows:
                    cur = self.conn.execute(f"DELETE FROM evolve_history WHERE {_EMPTY_ROW_WHERE}")
                    result["deleted"] = cur.rowcount or len(rows)
                self.conn.commit()
            except Exception as e:  # noqa: BLE001
                logger.warning("清理空行失败（已回滚本次事务）：%s", e)
                try:
                    self.conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
        return result

    def db_stats(self) -> dict:
        """返回库体积与页面统计（用于治理前后对照，不修改任何数据）。"""
        main_size = os.path.getsize(self.path) if os.path.exists(self.path) else 0
        wal_size = 0
        for suffix in ("-wal", "-shm"):
            p = self.path + suffix
            if os.path.exists(p):
                wal_size += os.path.getsize(p)
        with self._lock:
            page_count = self.conn.execute("PRAGMA page_count").fetchone()[0]
            freelist = self.conn.execute("PRAGMA freelist_count").fetchone()[0]
            page_size = self.conn.execute("PRAGMA page_size").fetchone()[0]
            rows = self.conn.execute("SELECT COUNT(*) FROM evolve_history").fetchone()[0]
            archived = self.conn.execute("SELECT COUNT(*) FROM evolve_history_archive").fetchone()[
                0
            ]
            run_rows = self.conn.execute(f"SELECT COUNT(*) FROM {_RUN_TABLE}").fetchone()[0]
        return {
            "size_bytes": main_size,
            "sidecar_bytes": wal_size,
            "total_bytes": main_size + wal_size,
            "page_count": page_count,
            "freelist_pages": freelist,
            "page_size": page_size,
            "history_rows": rows,
            "archived_rows": archived,
            "run_rows": run_rows,
        }

    def vacuum(self) -> dict:
        """执行 VACUUM 压缩库文件，返回压缩前后体积。

        注意：VACUUM 会整库重写，禁止在事务内执行；WAL 模式先 checkpoint 再压缩，
        结束后再 checkpoint 一次，保证主库文件体积真实反映压缩结果。
        """
        before = self.db_stats()
        ok = False
        with self._lock:
            try:
                self.conn.commit()
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.execute("VACUUM")
                self.conn.commit()
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.commit()
                ok = True
            except Exception as e:  # noqa: BLE001
                logger.warning("VACUUM 失败（不影响数据，跳过）：%s", e)
        after = self.db_stats()
        return {
            "vacuumed": ok,
            "size_before": before["total_bytes"],
            "size_after": after["total_bytes"],
            "reclaimed_bytes": max(0, before["total_bytes"] - after["total_bytes"]),
        }

    # ------------------------------------------------------------------
    # KV 状态（引擎断点 / 最新快照）
    # ------------------------------------------------------------------
    def save_state(self, key: str, obj: Any) -> None:
        """保存状态。

        参数:
            key: str
            obj: Any"""
        try:
            payload = json.dumps(obj, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return
        with self._lock:
            self.conn.execute(
                "INSERT INTO evolve_state(key, value, updated_ts) "
                "VALUES(?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value, updated_ts=excluded.updated_ts",
                (key, payload, dt.datetime.now().isoformat(timespec="seconds")),
            )
            self.conn.commit()

    def load_state(self, key: str) -> Optional[Any]:
        """加载状态。

        参数:
            key: str

        返回:
            Optional[Any]"""
        try:
            with self._lock:
                row = self.conn.execute(
                    "SELECT value FROM evolve_state WHERE key=?", (key, )
                ).fetchone()
            return json.loads(row["value"]) if row else None
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------
    # 历史回测记录（每代一条）
    # ------------------------------------------------------------------
    def add_history(self, snap: dict) -> Optional[int]:
        """把一份进化快照落历史表（单品种单代 1 行）。

        参数:
            snap: 进化快照 dict（带 generation / symbol / ranked / metrics 等）

        返回:
            新写入行的自增 id，拒绝写入时返回 None。

        空行防护（P1 缺陷修复）：
            - 2026 年 11 月前实现用 `not symbol and not ranked` 作为拒绝条件，
              逻辑反了——symbol="rb.SHFE" 但 ranked=[] 的终止分支精简快照
              会绕过拒绝直接走到 `ranked[0]` → IndexError；
            - 现已改为 `or`：**任一关键字段缺失即拒绝**，保证历史库每行都有
              「品种 + 至少 1 个评估结果」两个必要要素，不会出现带品种名
              但没有实质性计算结果的垃圾行。
        """
        ranked = snap.get("ranked") or []
        symbol = snap.get("symbol")
        if not symbol or not ranked:
            logger.warning("拒绝写入空历史行（symbol=%r, ranked=%d）", symbol, len(ranked))
            return None
        best = ranked[0]
        m = best.get("metrics") or {}
        # R6：归因对话框需要分笔成交与资金曲线（轻量 JSON，单条历史 ~10~30KB）
        trades = snap.get("gen_best_trades") or []
        curve = snap.get("gen_best_curve") or []

        def _ser_trades(items) -> Optional[str]:
            """处理ser交易记录。

            参数:
                items

            返回:
                Optional[str]"""
            if not items:
                return None
            try:
                rows = [
                    {
                        "datetime": str(t.datetime) if t.datetime else "",
                        "symbol": getattr(t, "symbol", ""),
                        "direction": t.direction.value if hasattr(t, "direction") else "",
                        "offset": t.offset.value if hasattr(t, "offset") else "",
                        "quantity": int(getattr(t, "quantity", 0)),
                        "price": float(getattr(t, "price", 0.0)),
                        "commission": float(getattr(t, "commission", 0.0)),
                        "pnl": float(getattr(t, "pnl", 0.0)),
                        "multiplier": float(getattr(t, "multiplier", 1.0)),
                    }
                    for t in items
                ]
                return json.dumps(rows, ensure_ascii=False, default=str)
            except Exception:  # noqa: BLE001
                return None

        def _ser_curve(points) -> Optional[str]:
            """处理sercurve。

            参数:
                points

            返回:
                Optional[str]"""
            if not points:
                return None
            try:
                return json.dumps(
                    [(str(d), float(e), float(a)) for d, e, a in points],
                    ensure_ascii=False,
                    default=str,
                )
            except Exception:  # noqa: BLE001
                return None

        # 阶段8：可追溯字段。老调用方（如手动回测页）不传这些键时保持 None，
        # 读取端会标记 legacy_missing —— 宁可为空，绝不编造种子/指纹/来源。
        exp = snap.get("experiment") or {}
        trace_seed = snap.get("seed", exp.get("seed"))
        try:
            seed_value = int(trace_seed) if trace_seed is not None else None
        except (TypeError, ValueError):
            seed_value = None  # 非整数种子无法落 INTEGER 列，保持 NULL（不编造）
        trace_params = snap.get("params_snapshot", exp.get("params"))
        trace_fp = snap.get("data_fingerprint")
        trace_source = snap.get("data_source")
        trace_run = snap.get("run_id")
        trace_created = snap.get("created_at")
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO evolve_history(ts, symbol, symbol_name, period, "
                "generation, gen_in_symbol, pop_size, best_desc, "
                "best_signature, total_return, annual_return, sharpe, "
                "max_drawdown, win_rate, trades, fitness, new_profitable, "
                "profitable_total, gene_json, metrics_json, "
                "trades_json, equity_curve_json, "
                "run_id, data_fingerprint, seed, params_json, data_source, "
                "created_at, is_synthetic, as_of) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    dt.datetime.now().isoformat(timespec="seconds"),
                    snap.get("symbol"),
                    snap.get("symbol_name"),
                    snap.get("period"),
                    snap.get("generation"),
                    snap.get("gen_in_symbol"),
                    len(ranked),
                    best.get("desc"),
                    best.get("signature"),
                    m.get("total_return"),
                    m.get("annual_return"),
                    m.get("sharpe"),
                    m.get("max_drawdown"),
                    m.get("win_rate"),
                    m.get("num_closing_trades"),
                    best.get("fitness"),
                    len(snap.get("new_profitable") or []),
                    snap.get("profitable_total"),
                    (
                        json.dumps(best.get("gene") or {}, ensure_ascii=False)
                        if best.get("gene")
                        else None
                    ),
                    json.dumps(m, ensure_ascii=False, default=str),
                    _ser_trades(trades),
                    _ser_curve(curve),
                    trace_run,
                    trace_fp,
                    seed_value,
                    (
                        json.dumps(trace_params, ensure_ascii=False, default=str)
                        if trace_params
                        else None
                    ),
                    trace_source,
                    trace_created or dt.datetime.now().isoformat(timespec="seconds"),
                    (
                        int(bool(snap.get("is_synthetic")))
                        if snap.get("is_synthetic") is not None
                        else None
                    ),
                    (str(snap.get("as_of"))[:19] if snap.get("as_of") is not None else None),
                ),
            )
            self.conn.commit()
            return cur.lastrowid

    def recent_history(self, limit: int = 300) -> list:
        """处理recenthistory。

        参数:
            limit: int

        返回:
            list"""
        try:
            with self._lock:
                rows = self.conn.execute(
                    "SELECT * FROM evolve_history ORDER BY id DESC LIMIT ?", (limit, )
                ).fetchall()
            return [self._annotate_trace(dict(r)) for r in rows]
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def _annotate_trace(rec: dict) -> dict:
        """阶段8：读取端为每行标注可追溯状态。

        迁移前的历史行没有 data_fingerprint，对应字段保持 None（SQL 查询原值），
        并显式打上 `trace_status="legacy_missing"` + 中文说明；
        **不使用任何默认值或从其它字段推断**，避免把「未知」伪装成「已知」。
        """
        if rec.get("data_fingerprint"):
            rec["trace_status"] = "ok"
            rec["trace_note"] = None
        else:
            rec["trace_status"] = "legacy_missing"
            rec["trace_note"] = "老记录无指纹（阶段8 迁移前写入，无法追溯数据来源/种子）"
        return rec

    # ------------------------------------------------------------------
    # R6：归因详情（按 id 取回单条历史的成交 + 资金曲线）
    # ------------------------------------------------------------------
    def get_history_detail(self, history_id: int) -> Optional[dict]:
        """取回一条历史的完整细节：基础指标 + 分笔成交 + 资金曲线。"""
        try:
            with self._lock:
                row = self.conn.execute(
                    "SELECT * FROM evolve_history WHERE id=?", (history_id, )
                ).fetchone()
            if row is None:
                return None
            rec = dict(row)
            # 解析 trades_json / equity_curve_json（缺失则为空）
            for key in ("trades_json", "equity_curve_json"):
                if rec.get(key):
                    try:
                        rec[key.replace("_json", "")] = json.loads(rec[key])
                    except Exception:  # noqa: BLE001
                        rec[key.replace("_json", "")] = []
                else:
                    rec[key.replace("_json", "")] = []
            # gene_json / metrics_json 也顺手解析，便于 UI 重渲染
            for key, alias in (("gene_json", "gene"), ("metrics_json", "metrics")):
                if rec.get(key):
                    try:
                        rec[alias] = json.loads(rec[key])
                    except Exception:  # noqa: BLE001
                        rec[alias] = None
            # 阶段8：参数快照解析（老行 params_json 为空 → params=None）
            if rec.get("params_json"):
                try:
                    rec["params"] = json.loads(rec["params_json"])
                except Exception:  # noqa: BLE001
                    rec["params"] = None
            else:
                rec["params"] = None
            return self._annotate_trace(rec)
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------
    # 学习日志
    # ------------------------------------------------------------------
    def add_log(self, text: str) -> None:
        """添加log。

        参数:
            text: str"""
        try:
            with self._lock:
                self.conn.execute(
                    "INSERT INTO evolve_log(ts, text) VALUES(?, ?)",
                    (dt.datetime.now().isoformat(timespec="seconds"), text),
                )
                self.conn.commit()
        except Exception:  # noqa: BLE001
            pass

    def recent_logs(self, limit: int = 200) -> list:
        """处理recentlogs。

        参数:
            limit: int

        返回:
            list"""
        try:
            with self._lock:
                rows = self.conn.execute(
                    "SELECT ts, text FROM evolve_log " "ORDER BY id DESC LIMIT ?", (limit, )
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------------
    # 维护
    # ------------------------------------------------------------------
    def prune(self, vacuum: Optional[bool] = None) -> dict:
        """按限容规则删除旧记录，并在释放空间明显时执行 VACUUM。

            参数:
                vacuum: True 强制压缩；False 跳过；None（默认）按空闲页占比自动判定。

            返回:
                删除行数与压缩前后体积（新增返回信息，兼容原「无返回值」调用）

        背景：原实现只 DELETE 不 VACUUM，删掉的页进入 freelist 但文件体积不降，
        库长期停在 205MB。这里删除后检查 freelist，占用超过门槛才整库压缩，
        既保证「prune 之后体积可见下降」，又避免每次进化启动都重写 200MB 库。
        """
        deleted = 0
        with self._lock:
            for table, n in self._PRUNE.items():
                try:
                    cur = self.conn.execute(
                        f"DELETE FROM {table} WHERE id IN ("
                        f"SELECT id FROM {table} "
                        f"ORDER BY id DESC LIMIT -1 OFFSET ?)",
                        (n, ),
                    )
                    deleted += cur.rowcount or 0
                except Exception:  # noqa: BLE001
                    pass
            self.conn.commit()
        stats = self.db_stats()
        need_vacuum = stats["freelist_pages"] >= max(
            self._VACUUM_MIN_FREE_PAGES, int(stats["page_count"] * self._VACUUM_MIN_FREE_RATIO)
        )
        do_vacuum = need_vacuum if vacuum is None else bool(vacuum)
        result: dict = {
            "deleted": deleted,
            "freelist_pages": stats["freelist_pages"],
            "vacuumed": False,
            "size_before": stats["total_bytes"],
            "size_after": stats["total_bytes"],
            "reclaimed_bytes": 0,
        }
        if do_vacuum:
            result.update(self.vacuum())
        return result

    def checkpoint(self) -> None:
        """处理checkpoint。"""
        try:
            with self._lock:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.commit()
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        """关闭相关对象。"""
        try:
            self.checkpoint()
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass


# 模块级单例：整个进程共享一条连接，避免多页面重复打开
_STORE: Optional[BacktestStore] = None
_STORE_LOCK = threading.Lock()


def get_backtest_store() -> BacktestStore:
    """获取回测store。

    返回:
        BacktestStore"""
    global _STORE
    with _STORE_LOCK:
        if _STORE is None:
            _STORE = BacktestStore()
        return _STORE
