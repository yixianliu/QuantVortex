# -*- coding: utf-8 -*-
"""DataPage GUI 离屏自测：页面构建、控件齐全、导出联动。"""
import os
import sys
import tempfile

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from PyQt6.QtWidgets import QApplication

from futures_quant.storage.analysis_store import AnalysisStore
from futures_quant.ui.data_page import DataPage
from futures_quant.ui import main_window  # 确认主窗口模块（含 NAV 注册）可导入

app = QApplication([])

tmp = tempfile.mkdtemp(prefix="qv_ui_")
store = AnalysisStore(os.path.join(tmp, "ui_test.db"))
store.add_log("2026-07-25", "INFO", "ui test")


class FakeMDM:
    source_label = "测试"
    status = "已连接"


page = DataPage(FakeMDM(), store, None, None)
page.resize(1200, 800)
page.show()

# 控件存在性
for name in ("btn_export", "btn_export_zip", "btn_backup_file",
             "btn_restore_file", "btn_my_test", "btn_my_backup",
             "btn_my_restore", "fmt_combo", "my_host", "my_port",
             "log_view"):
    assert hasattr(page, name), f"缺少控件 {name}"
print("[OK] all widgets present")

# NAV 注册检查
keys = [k for _, _, _, k in main_window.NAV]
assert "data" in keys, keys
titles = [t for t, *_ in main_window.NAV]
assert "数据管理" in titles
print("[OK] NAV registered:", titles)

# 表勾选与格式
assert len(page._sel_tables()) == 8
page.fmt_combo.setCurrentIndex(1)
assert page._fmt() == "json"
print("[OK] table checks & format combo")

# 进度信号 → 日志区
page.progress.emit("测试进度消息")
app.processEvents()
assert "测试进度消息" in page.log_view.toPlainText()
print("[OK] progress signal -> log view")

# 主题切换不崩
page.set_theme("light")
page.set_theme("dark")
print("[OK] theme switch")

# db 图标已注册
from futures_quant.ui.icons import _ICONS
assert "db" in _ICONS
print("[OK] db icon registered")

store.close()
print("\nALL GUI TESTS PASSED")


# ----------------------------------------------------------------------
# M4-10 懒连接边界测试：store 为 None 时页面不应崩溃
# ----------------------------------------------------------------------
def test_datapage_store_none_init():
    """store=None 时 DataPage 仍可正常构建，_store_path 返回有效字符串。

    注意：BasePage.store 属性会 lazy 解析 store，若环境中已注册 AnalysisStore，
    则返回真实路径；否则返回兜底字符串。两种情况均不应抛异常。
    """
    page_none = DataPage(FakeMDM(), None, None, None)
    path = page_none._store_path()
    assert isinstance(path, str) and len(path) > 0, f"_store_path 返回异常: {path!r}"
    # 若 lazy 解析到真实 store，_require_store 应 True；否则 False。两种均可接受。
    assert isinstance(page_none._require_store(), bool)
    print("[OK] DataPage(store=None) init safe")


def test_datapage_store_none_force_fallback(monkeypatch):
    """强制 _resolve_store 返回 None 时，_store_path 返回兜底字符串。"""
    page_none = DataPage(FakeMDM(), None, None, None)

    def _fake_resolve(self):
        return None

    monkeypatch.setattr(type(page_none), "_resolve_store", _fake_resolve)
    # 重置缓存，强制重新解析
    page_none._store = None

    path = page_none._store_path()
    assert "未知" in path or "初始化" in path, f"期望兜底字符串，实际: {path!r}"
    assert page_none._require_store() is False
    print("[OK] _store_path fallback 正确")


# ----------------------------------------------------------------------
# M4-10 懒连接：核心操作路径集成测试（导出 / 备份 / 恢复 / MySQL）
# 所有耗时 I/O 均 mock，仅验证入参传递与 _require_store 守护。
# ----------------------------------------------------------------------
def test_require_store_blocks_when_store_none(monkeypatch):
    """store 为 None 时，_require_store 返回 False 且不抛异常。"""
    page_none = DataPage(FakeMDM(), None, None, None)

    def _fake_resolve(self):
        return None

    monkeypatch.setattr(type(page_none), "_resolve_store", _fake_resolve)
    page_none._store = None

    assert page_none._require_store() is False
    print("[OK] _require_store blocks when store is None")


def test_do_export_calls_dtf(monkeypatch, tmp_path):
    """_do_export：正常流程，dtf.export_tables 被调用并传入正确入参。"""
    import futures_quant.storage.data_transfer as dtf
    from PyQt6.QtWidgets import QFileDialog

    captured = {}

    def fake_export(conn, out, tables, fmt, progress=None):
        captured["out"] = out
        captured["tables"] = list(tables)
        captured["fmt"] = fmt
        return {"count": len(tables)}

    monkeypatch.setattr(dtf, "export_tables", fake_export)
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory",
        staticmethod(lambda *a, **k: str(tmp_path)),
    )

    page._busy = False
    page._do_export()
    app.processEvents()

    assert captured["out"] == str(tmp_path)
    assert captured["fmt"] == "json"
    assert len(captured["tables"]) == 8
    assert "导出" in page.log_view.toPlainText()
    print("[OK] _do_export calls dtf.export_tables with correct args")


def test_do_export_zip_calls_dtf(monkeypatch, tmp_path):
    """_do_export_zip：正常流程，dtf.export_all_zip 被调用。"""
    import futures_quant.storage.data_transfer as dtf
    from PyQt6.QtWidgets import QFileDialog

    captured = {}

    def fake_export_zip(conn, out, fmt, progress=None):
        captured["out"] = out
        captured["fmt"] = fmt
        return {"files": 3}

    monkeypatch.setattr(dtf, "export_all_zip", fake_export_zip)
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory",
        staticmethod(lambda *a, **k: str(tmp_path)),
    )

    page._busy = False
    page._do_export_zip()
    app.processEvents()

    assert captured["out"] == str(tmp_path)
    assert captured["fmt"] == "json"
    print("[OK] _do_export_zip calls dtf.export_all_zip")


def test_do_backup_file_calls_dtf(monkeypatch, tmp_path):
    """_do_backup_file：正常流程，dtf.backup_to_file 被调用并传入 conn 与目标路径。"""
    import futures_quant.storage.data_transfer as dtf
    from PyQt6.QtWidgets import QFileDialog

    backup_path = tmp_path / "backup.db"

    captured = {}

    def fake_backup(conn, out_path, progress=None):
        captured["out_path"] = str(out_path)
        return {"bytes": 1024}

    monkeypatch.setattr(dtf, "backup_to_file", fake_backup)
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName",
        staticmethod(lambda *a, **k: (str(backup_path), "SQLite 数据库 (*.db)")),
    )

    page._busy = False
    page._do_backup_file()
    app.processEvents()

    assert captured["out_path"] == str(backup_path)
    assert "备份" in page.log_view.toPlainText()
    print("[OK] _do_backup_file calls dtf.backup_to_file")


def test_do_restore_file_calls_dtf(monkeypatch, tmp_path):
    """_do_restore_file：正常流程，dtf.restore_from_file 被调用并传入 store.path。"""
    import futures_quant.storage.data_transfer as dtf
    from PyQt6.QtWidgets import QFileDialog, QMessageBox

    backup_path = tmp_path / "backup.db"
    backup_path.write_bytes(b"fake sqlite")

    captured = {}

    def fake_restore(conn, from_path, db_path, progress=None):
        captured["from_path"] = str(from_path)
        captured["db_path"] = str(db_path)
        return {"restored": 8}

    monkeypatch.setattr(dtf, "restore_from_file", fake_restore)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName",
        staticmethod(lambda *a, **k: (str(backup_path), "SQLite 数据库 (*.db)")),
    )
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )

    page._busy = False
    page._do_restore_file()
    app.processEvents()

    assert captured["from_path"] == str(backup_path)
    assert captured["db_path"] == str(page.store.path)
    assert "恢复" in page.log_view.toPlainText()
    print("[OK] _do_restore_file calls dtf.restore_from_file with store.path")


def test_do_mysql_backup_calls_dtf(monkeypatch):
    """_do_mysql_backup：正常流程，dtf.backup_to_mysql 被调用。"""
    import futures_quant.storage.data_transfer as dtf
    from PyQt6.QtWidgets import QMessageBox

    captured = {}

    def fake_backup_mysql(conn, host, port, db, user, pwd, progress=None):
        captured.update(host=host, port=port, db=db, user=user)
        return {"rows": 100}

    monkeypatch.setattr(dtf, "backup_to_mysql", fake_backup_mysql)
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )

    page.my_host.setText("127.0.0.1")
    page.my_port.setValue(3306)
    page.my_db.setText("quant")
    page.my_user.setText("qv")
    page.my_pwd.setText("secret")

    page._busy = False
    page._do_mysql_backup()
    app.processEvents()

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 3306
    assert captured["db"] == "quant"
    assert captured["user"] == "qv"
    assert "MySQL" in page.log_view.toPlainText()
    print("[OK] _do_mysql_backup calls dtf.backup_to_mysql")


def test_do_mysql_restore_calls_dtf(monkeypatch):
    """_do_mysql_restore：正常流程，dtf.restore_from_mysql 被调用并传入 store.path。"""
    import futures_quant.storage.data_transfer as dtf
    from PyQt6.QtWidgets import QMessageBox

    captured = {}

    def fake_restore_mysql(conn, host, port, db, user, pwd, db_path, progress=None):
        captured.update(host=host, port=port, db=db, user=user)
        captured["db_path"] = str(db_path)
        return {"rows": 100}

    monkeypatch.setattr(dtf, "restore_from_mysql", fake_restore_mysql)
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )

    page.my_host.setText("127.0.0.1")
    page.my_port.setValue(3306)
    page.my_db.setText("quant")
    page.my_user.setText("qv")
    page.my_pwd.setText("secret")

    page._busy = False
    page._do_mysql_restore()
    app.processEvents()

    assert captured["host"] == "127.0.0.1"
    assert captured["db_path"] == str(page.store.path)
    assert "迁移" in page.log_view.toPlainText() or "恢复" in page.log_view.toPlainText()
    print("[OK] _do_mysql_restore calls dtf.restore_from_mysql with store.path")
