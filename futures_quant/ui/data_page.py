"""数据管理页：数据导出 / 本地备份恢复 / 远程 MySQL 备份恢复与迁移。

三个功能区：
    1. 数据导出   —— 勾选核心业务表，导出 CSV（Excel 可开）/ JSON，或整库打包 ZIP；
    2. 本地备份   —— 一键把整个 SQLite 库备份为 .db 文件；从备份文件覆盖恢复；
    3. 远程 MySQL —— 备份本地库到远程 MySQL；从 MySQL 恢复/迁移历史数据到本地。

所有耗时操作走后台线程（Worker），进度通过信号回显到页面日志区；
恢复类操作（覆盖本地数据）一律先弹窗确认 + 自动生成安全备份。
"""

from __future__ import annotations

import datetime as dt

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .pages import BasePage
from .widgets import PageHeader, SectionHeader
from .states import toast
from .design_system import status_color, token
from ..storage import data_transfer as dtf


#: 数据管理页可选数据源（key 与 Config.data.source 一致）。
_SOURCE_OPTIONS = [
    ("sina", "新浪日线（真实 · 默认）"),
    ("akshare", "AKShare 日线（真实）"),
    ("tqsdk", "TqSdk / SimNow（真实 · 需账号）"),
    ("ctp", "CTP / SimNow 柜台（真实 · 需账号）"),
    ("csv", "本地 CSV 回放"),
    ("synthetic", "合成行情（仅演示）"),
]


class DataPage(BasePage):
    """数据管理（导出 / 备份 / 恢复 / MySQL 迁移）。"""

    # 后台线程 → UI 的进度消息（跨线程安全）
    progress = pyqtSignal(str)

    def __init__(self, mdm, store, config=None, session=None) -> None:
        """初始化相关对象。

        参数:
            mdm
            store
            config
            session"""
        super().__init__(mdm, store, config, session)
        self._busy = False
        self._build()
        self.progress.connect(self._append_log)

    # ------------------------------------------------------------------
    # AnalysisStore 安全访问（M4-10 懒连接）
    # ------------------------------------------------------------------
    def _store_path(self) -> str:
        """安全返回 AnalysisStore 的数据库路径。

        M4-10：主窗口按 UX-67 将 AnalysisStore 放后台线程初始化，页面可能在
        store 就绪前就被构造。本方法通过 BasePage.store 属性（已含 lazy 兜底）
        获取路径；若 store 仍为 None，返回兜底字符串，避免 __init__ 阶段
        抛 AttributeError 导致页面构建失败。
        """
        try:
            store = self.store
            if store is not None and hasattr(store, "path"):
                return str(store.path)
        except Exception:  # noqa: BLE001 - 路径读取失败不应阻断页面
            pass
        return "未知（初始化中…）"

    # ------------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------------
    def _build(self) -> None:
        """构建相关对象。"""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 14, 18, 14)
        outer.setSpacing(10)

        outer.addWidget(
            PageHeader(
                "数据管理",
                "数据导出 · 本地备份恢复 · 远程 MySQL 备份 / 迁移　（本地库："
                + self._store_path()
                + "）",
            )
        )

        # 主体滚动区（小屏防挤压）
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 6, 0)
        lay.setSpacing(12)

        lay.addWidget(self._build_source_card())
        lay.addWidget(self._build_export_card())
        lay.addWidget(self._build_local_backup_card())
        lay.addWidget(self._build_mysql_card())

        # 操作日志
        log_card, log_lay = self._card("操作日志", accent=status_color("success", self._theme))
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFixedHeight(140)
        log_lay.addWidget(self.log_view)
        lay.addWidget(log_card)

        lay.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

    def _card(self, title: str, accent: str = "") -> tuple[QFrame, QVBoxLayout]:
        """处理card。

        参数:
            title: str
            accent: str（为空时用信息色，调用方应优先传状态 token）

        返回:
            tuple[QFrame, QVBoxLayout]"""
        accent = accent or status_color("info", self._theme)
        card = QFrame()
        card.setObjectName("toolbar")
        v = QVBoxLayout(card)
        v.setContentsMargins(16, 12, 16, 14)
        v.setSpacing(10)
        v.addWidget(SectionHeader(title, accent=accent))
        return card, v

    # ---- ⓪ 行情数据源（阶段 5：TqSdk / SimNow 接入） ----
    def _build_source_card(self) -> QFrame:
        """构建「行情数据源」选择卡（默认仍为现状源，切换后重启生效）。"""
        card, v = self._card("行情数据源", accent=token(self._theme, "chart_series_5"))
        tip = QLabel(
            "切换后需重启程序生效；默认仍为新浪日线，不影响既有使用。"
            "TqSdk / CTP 为真实账号源，凭据只从环境变量或本地未跟踪文件读取。"
        )
        tip.setObjectName("sub")
        tip.setWordWrap(True)
        v.addWidget(tip)

        row = QHBoxLayout()
        row.addWidget(QLabel("数据源："))
        self.src_combo = QComboBox()
        self.src_combo.setFixedWidth(300)
        cur = self.config.get("data.source", "sina") if self.config else "sina"
        for i, (key, label) in enumerate(_SOURCE_OPTIONS):
            self.src_combo.addItem(label, key)
            if key == cur:
                self.src_combo.setCurrentIndex(i)
        self.src_combo.currentIndexChanged.connect(self._refresh_source_hint)
        row.addWidget(self.src_combo)
        self.btn_save_source = QPushButton("保存数据源")
        self.btn_save_source.clicked.connect(self._do_save_source)
        row.addWidget(self.btn_save_source)
        row.addStretch(1)
        v.addLayout(row)

        self.src_hint = QLabel()
        self.src_hint.setObjectName("sub")
        self.src_hint.setWordWrap(True)
        v.addWidget(self.src_hint)
        self._refresh_source_hint()
        return card

    def _refresh_source_hint(self, *_args) -> None:
        """刷新数据源说明 + TqSdk 环境/凭据诊断（只读，不联网、不索取密码）。"""
        selected = self.src_combo.currentData() if hasattr(self, "src_combo") else None
        cur = self.config.get("data.source", "sina") if self.config else "sina"
        cur_label = dict(_SOURCE_OPTIONS).get(cur, str(cur))
        lines = [f"当前生效：{cur_label}（修改后需重启程序）。"]
        if selected == "tqsdk" or cur == "tqsdk":
            try:
                from ..data.tqsdk_feed import tqsdk_diagnose

                diag = tqsdk_diagnose()
            except Exception:  # noqa: BLE001 - 诊断失败不应影响页面
                diag = {}
            if diag.get("installed"):
                lines.append(f"TqSdk 已安装（{diag.get('version') or '版本未知'}）。")
            else:
                lines.append("TqSdk 未安装：请在命令行执行 pip install tqsdk 后重启程序。")
            if diag.get("creds_complete"):
                lines.append(f"账号凭据：已检测到（{diag.get('creds_origin')}）。")
            else:
                lines.append(
                    "账号凭据：未检测到。设置环境变量 TQ_USER / TQ_PASSWORD；"
                    "或新建 config/tqsdk_settings.json（内容 "
                    '{"user": "账号", "password": "密码"}，该文件已被 .gitignore 忽略）。'
                )
        self.src_hint.setText("\n".join(lines))

    def _do_save_source(self) -> None:
        """保存 data.source（仅写用户配置，不触发联网）。"""
        if self.config is None:
            toast(self, "配置未加载，无法保存数据源。", level="warning")
            return
        key = self.src_combo.currentData()
        old = self.config.get("data.source", "sina")
        self.config.set("data.source", key)
        self.config.save()
        self._refresh_source_hint()
        if key == old:
            toast(self, "数据源未变化。", level="info", duration=2500)
            return
        label = dict(_SOURCE_OPTIONS).get(key, key)
        self._append_log(f"数据源：{old} → {key}（重启程序后生效）")
        toast(self, f"已切换到 {label}，重启程序后生效。", level="info", duration=4000)

    # ---- ① 数据导出 ----
    def _build_export_card(self) -> QFrame:
        """构建exportcard。

        返回:
            QFrame"""
        card, v = self._card("① 数据导出", accent=status_color("info", self._theme))
        tip = QLabel("导出数据库中的核心业务数据；CSV 可直接用 Excel 打开。")
        tip.setObjectName("sub")
        v.addWidget(tip)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        self._tbl_checks: dict[str, QCheckBox] = {}
        for i, t in enumerate(dtf.CORE_TABLES):
            cb = QCheckBox(f"{dtf.TABLE_LABELS.get(t, t)} ({t})")
            cb.setChecked(True)
            self._tbl_checks[t] = cb
            grid.addWidget(cb, i // 4, i % 4)
        v.addLayout(grid)

        row = QHBoxLayout()
        row.addWidget(QLabel("格式："))
        self.fmt_combo = QComboBox()
        self.fmt_combo.addItems(["CSV（Excel 可打开）", "JSON"])
        self.fmt_combo.setFixedWidth(180)
        row.addWidget(self.fmt_combo)
        row.addStretch(1)
        self.btn_export = QPushButton("导出到文件夹…")
        self.btn_export.clicked.connect(self._do_export)
        self.btn_export_zip = QPushButton("打包导出 ZIP…")
        self.btn_export_zip.setObjectName("secondary")
        self.btn_export_zip.clicked.connect(self._do_export_zip)
        row.addWidget(self.btn_export)
        row.addWidget(self.btn_export_zip)
        v.addLayout(row)
        return card

    # ---- ② 本地备份 ----
    def _build_local_backup_card(self) -> QFrame:
        """构建localbackupcard。

        返回:
            QFrame"""
        card, v = self._card("② 本地备份 / 恢复", accent=status_color("warning", self._theme))
        tip = QLabel("将整个数据库备份为单个 .db 文件；恢复时自动先生成安全备份，可回退。")
        tip.setObjectName("sub")
        v.addWidget(tip)

        row = QHBoxLayout()
        self.btn_backup_file = QPushButton("备份数据库到文件…")
        self.btn_backup_file.clicked.connect(self._do_backup_file)
        self.btn_restore_file = QPushButton("从备份文件恢复…")
        self.btn_restore_file.setObjectName("danger")
        self.btn_restore_file.clicked.connect(self._do_restore_file)
        row.addWidget(self.btn_backup_file)
        row.addWidget(self.btn_restore_file)
        row.addStretch(1)
        v.addLayout(row)
        return card

    # ---- ③ 远程 MySQL ----
    def _build_mysql_card(self) -> QFrame:
        """构建mysqlcard。

        返回:
            QFrame"""
        card, v = self._card("③ 远程 MySQL 备份 / 迁移", accent=status_color("info", self._theme))
        tip = QLabel(
            "可选功能：将本地数据备份到远程 MySQL 服务器；或把旧版 MySQL "
            "中的历史数据迁移 / 恢复到本地（覆盖前自动安全备份）。需已安装 pymysql。"
        )
        tip.setObjectName("sub")
        tip.setWordWrap(True)
        v.addWidget(tip)

        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        cfg = (
            (lambda k, d: self.config.get(f"backup.mysql.{k}", d))
            if self.config
            else (lambda _k, d: d)
        )

        self.my_host = QLineEdit(str(cfg("host", "127.0.0.1")))
        self.my_port = QSpinBox()
        self.my_port.setRange(1, 65535)
        self.my_port.setValue(int(cfg("port", 3306)))
        self.my_db = QLineEdit(str(cfg("db", "quantvortex")))
        self.my_user = QLineEdit(str(cfg("user", "root")))
        self.my_pwd = QLineEdit(str(cfg("password", "")))
        self.my_pwd.setEchoMode(QLineEdit.EchoMode.Password)

        for i, (lab, w) in enumerate(
            (
                ("主机", self.my_host),
                ("端口", self.my_port),
                ("数据库", self.my_db),
                ("用户名", self.my_user),
                ("密码", self.my_pwd),
            )
        ):
            g.addWidget(QLabel(lab), 0, i * 2)
            g.addWidget(w, 0, i * 2 + 1)
        g.setColumnStretch(1, 2)
        g.setColumnStretch(5, 1)
        g.setColumnStretch(7, 1)
        g.setColumnStretch(9, 1)
        v.addLayout(g)

        row = QHBoxLayout()
        self.btn_my_test = QPushButton("测试连接")
        self.btn_my_test.setObjectName("secondary")
        self.btn_my_test.clicked.connect(self._do_mysql_test)
        self.btn_my_backup = QPushButton("备份到 MySQL")
        self.btn_my_backup.clicked.connect(self._do_mysql_backup)
        self.btn_my_restore = QPushButton("从 MySQL 迁移 / 恢复到本地")
        self.btn_my_restore.setObjectName("danger")
        self.btn_my_restore.clicked.connect(self._do_mysql_restore)
        row.addWidget(self.btn_my_test)
        row.addWidget(self.btn_my_backup)
        row.addWidget(self.btn_my_restore)
        row.addStretch(1)
        v.addLayout(row)
        return card

    # ------------------------------------------------------------------
    # 通用
    # ------------------------------------------------------------------
    def _append_log(self, msg: str) -> None:
        """处理appendlog。

        参数:
            msg: str"""
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log_view.append(f"[{ts}] {msg}")

    def _set_busy(self, busy: bool) -> None:
        """设置busy。

        参数:
            busy: bool"""
        self._busy = busy
        for b in (
            self.btn_export,
            self.btn_export_zip,
            self.btn_backup_file,
            self.btn_restore_file,
            self.btn_my_test,
            self.btn_my_backup,
            self.btn_my_restore,
        ):
            b.setEnabled(not busy)

    def _guard(self) -> bool:
        """处理guard。

        返回:
            bool"""
        if self._busy:
            toast(self, "上一个数据操作尚未完成，请稍候。", level="warning", duration=3000)
            return False
        return True

    def _mysql_params(self) -> tuple:
        """处理mysql参数。

        返回:
            tuple"""
        p = (
            self.my_host.text().strip(),
            int(self.my_port.value()),
            self.my_db.text().strip(),
            self.my_user.text().strip(),
            self.my_pwd.text(),
        )
        # 记住连接参数（含密码，仅存本机用户配置）
        if self.config:
            for k, val in zip(("host", "port", "db", "user", "password"), p):
                self.config.set(f"backup.mysql.{k}", val)
            self.config.save()
        return p

    def _run(self, fn, done_msg: str, refresh_hint: bool = False) -> None:
        """后台执行 fn()，完成/失败回显日志与弹窗。"""
        self._set_busy(True)

        def on_done(result):
            """处理ondone。

            参数:
                result"""
            self._set_busy(False)
            self._append_log(done_msg)
            detail = self._format_report(result)
            hint = (
                "\n\n注意：本地数据已被覆盖，建议重启程序以刷新各页面显示。" if refresh_hint else ""
            )
            # 非阻塞 toast（不干扰用户操作）
            self._toast(f"✅ {done_msg}" + (f"\n{detail}" if detail else "") + hint)
            try:
                self.store.add_log(str(dt.datetime.now()), "INFO", done_msg)
            except Exception:
                pass

        def on_err(err: str):
            """处理onerr。

            参数:
                err: str"""
            self._set_busy(False)
            self._append_log(f"失败：{err}")
            self._toast(f"❌ 操作失败：{err}", level="error")

        self._run_worker(fn, on_done, on_err)

    @staticmethod
    def _format_report(result) -> str:
        """格式化report。

        参数:
            result

        返回:
            str"""
        if isinstance(result, dict):
            lines = []
            for t, v in result.items():
                label = dtf.TABLE_LABELS.get(t, t)
                if isinstance(v, dict):
                    n = v.get("rows", 0)
                    ok = "✓" if v.get("verified") else "✗"
                    lines.append(f"{label}：{n} 行 {ok}")
                else:
                    lines.append(f"{label}：{v} 行")
            return "\n".join(lines)
        if isinstance(result, str):
            return result
        return ""

    # ------------------------------------------------------------------
    # ① 导出
    # ------------------------------------------------------------------
    def _sel_tables(self) -> list[str]:
        """处理seltables。

        返回:
            list[str]"""
        return [t for t, cb in self._tbl_checks.items() if cb.isChecked()]

    def _fmt(self) -> str:
        """处理fmt。

        返回:
            str"""
        return "json" if self.fmt_combo.currentIndex() == 1 else "csv"

    def _do_export(self) -> None:
        """处理doexport。"""
        if not self._guard():
            return
        if not self._require_store():
            return
        tables = self._sel_tables()
        if not tables:
            toast(self, "请至少勾选一个要导出的数据表。", level="warning", duration=3000)
            return
        out = QFileDialog.getExistingDirectory(self, "选择导出目录")
        if not out:
            return
        fmt = self._fmt()
        self._append_log(f"开始导出 {len(tables)} 张表 → {out}")
        self._run(
            lambda: dtf.export_tables(
                self.store.conn, out, tables, fmt, progress=self.progress.emit
            ),
            f"数据导出完成（{out}）",
        )

    def _do_export_zip(self) -> None:
        """处理doexportzip。"""
        if not self._guard():
            return
        if not self._require_store():
            return
        out = QFileDialog.getExistingDirectory(self, "选择 ZIP 保存目录")
        if not out:
            return
        fmt = self._fmt()
        self._append_log(f"开始打包导出全部核心数据 → {out}")
        self._run(
            lambda: dtf.export_all_zip(self.store.conn, out, fmt, progress=self.progress.emit),
            "打包导出完成",
        )

    # ------------------------------------------------------------------
    # ② 本地备份 / 恢复
    # ------------------------------------------------------------------
    def _do_backup_file(self) -> None:
        """处理dobackup文件。"""
        if not self._guard():
            return
        if not self._require_store():
            return
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        path, _ = QFileDialog.getSaveFileName(
            self, "备份数据库到文件", f"quantvortex_backup_{stamp}.db", "SQLite 数据库 (*.db)"
        )
        if not path:
            return
        self._append_log(f"开始备份数据库 → {path}")
        self._run(
            lambda: dtf.backup_to_file(self.store.conn, path, progress=self.progress.emit),
            f"数据库备份完成（{path}）",
        )

    def _do_restore_file(self) -> None:
        """处理dorestore文件。"""
        if not self._guard():
            return
        if not self._require_store():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择备份文件", "", "SQLite 数据库 (*.db);;所有文件 (*)"
        )
        if not path:
            return
        if (
            QMessageBox.question(
                self,
                "确认恢复",
                "恢复将用备份文件【整库覆盖】当前数据！\n\n"
                "当前数据会先自动备份为 *.pre_restore.db，可回退。\n是否继续？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._append_log(f"开始从备份恢复 ← {path}")
        self._run(
            lambda: dtf.restore_from_file(
                self.store.conn, path, self.store.path, progress=self.progress.emit
            ),
            "数据恢复完成",
            refresh_hint=True,
        )

    # ------------------------------------------------------------------
    # ③ 远程 MySQL
    # ------------------------------------------------------------------
    def _do_mysql_test(self) -> None:
        """处理domysqltest。"""
        if not self._guard():
            return
        host, port, db, user, pwd = self._mysql_params()

        def _test():
            """测试相关对象。"""
            conn = dtf._mysql_connect(host, port, db, user, pwd, create_db=True)
            conn.close()
            return f"连接成功：{host}:{port}/{db}"

        self._append_log(f"测试 MySQL 连接 {host}:{port}/{db} …")
        self._run(_test, "MySQL 连接测试通过")

    def _do_mysql_backup(self) -> None:
        """处理domysqlbackup。"""
        if not self._guard():
            return
        if not self._require_store():
            return
        host, port, db, user, pwd = self._mysql_params()
        if (
            QMessageBox.question(
                self,
                "确认备份",
                f"将把本地全部核心数据【全量覆盖】上传到\n"
                f"MySQL {host}:{port}/{db}（远端同名表会被重建）。\n是否继续？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._append_log(f"开始备份到 MySQL {host}:{port}/{db} …")
        self._run(
            lambda: dtf.backup_to_mysql(
                self.store.conn, host, port, db, user, pwd, progress=self.progress.emit
            ),
            "备份到 MySQL 完成",
        )

    def _do_mysql_restore(self) -> None:
        """处理domysqlrestore。"""
        if not self._guard():
            return
        if not self._require_store():
            return
        host, port, db, user, pwd = self._mysql_params()
        if (
            QMessageBox.question(
                self,
                "确认迁移 / 恢复",
                f"将从 MySQL {host}:{port}/{db} 拉取全部表数据，\n"
                "并【整库覆盖】本地数据（旧版 MySQL 用户迁移历史数据也用此功能）。\n\n"
                "当前本地数据会先自动备份为 *.pre_restore.db。\n是否继续？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._append_log(f"开始从 MySQL {host}:{port}/{db} 迁移 / 恢复 …")
        self._run(
            lambda: dtf.restore_from_mysql(
                self.store.conn,
                host,
                port,
                db,
                user,
                pwd,
                self.store.path,
                progress=self.progress.emit,
            ),
            "从 MySQL 迁移 / 恢复完成",
            refresh_hint=True,
        )
