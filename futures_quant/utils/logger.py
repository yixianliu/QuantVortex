"""分级日志系统。

记录：登录、行情接收、下单、撤单、报错、风控触发。
同时输出到控制台与本地文件，支持级别过滤。

安全：所有 handler 一律使用 RedactingFormatter + RedactingFilter，
任何写入日志的内容（含 traceback）都会先经过密钥脱敏。
调用方无需自行处理，写错也不会泄露。
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler

from .redact import RedactingFilter, RedactingFormatter


class QtDisconnectFilter(logging.Filter):
    """过滤 Qt 框架的 QObject::disconnect 警告。

    Trae IDE 及 Qt 应用在 UI 组件销毁时会大量输出：
        QObject::disconnect: wildcard call disconnects from destroyed signal of ...
    这类消息属于正常生命周期清理，不影响功能，但会刷屏日志。
    本过滤器将其拦截，仅保留真正的业务日志。
    """

    _QT_DISCONNECT_PATTERNS = (
        "QObject::disconnect",
        "wildcard call disconnects from destroyed signal",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        """若记录消息匹配 Qt disconnect 警告，则过滤掉（返回 False）。

        Args:
            record: logging.LogRecord

        Returns:
            bool: True 表示保留，False 表示丢弃。
        """
        msg = record.getMessage()
        for pat in self._QT_DISCONNECT_PATTERNS:
            if pat in msg:
                return False
        return True


def get_logger(
    name: str = "futures_quant",
    level: int = logging.INFO,
    log_dir: str | None = None,
    to_console: bool = True,
    filter_qt_disconnect: bool = True,
) -> logging.Logger:
    """构造一个分级 Logger。

    Args:
        name:               日志器名称。
        level:              最低记录级别（logging.INFO / DEBUG ...）。
        log_dir:            日志目录；为 None 时使用当前目录下的 logs/。
        to_console:         是否同时输出到控制台。
        filter_qt_disconnect: 是否过滤 Qt QObject::disconnect 警告，默认开启。
    """
    logger = logging.getLogger(name)
    if logger.handlers:  # 避免重复添加 handler
        return logger

    logger.setLevel(level)
    # 使用脱敏格式化器：format() 之后再抹一遍，可覆盖 exc_info 渲染的调用栈
    fmt = RedactingFormatter(
        "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # 过滤器在 record 进入 handler 前先脱敏 msg/args，双保险
    logger.addFilter(RedactingFilter())

    # Qt disconnect 警告过滤器：挂在每个 handler 上，避免刷屏
    if filter_qt_disconnect:
        qt_flt = QtDisconnectFilter()

    if log_dir is None:
        log_dir = os.path.join(os.getcwd(), "logs")
    os.makedirs(log_dir, exist_ok=True)
    file_handler = RotatingFileHandler(
        os.path.join(log_dir, f"{name}.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    if filter_qt_disconnect:
        file_handler.addFilter(qt_flt)
    logger.addHandler(file_handler)

    if to_console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(fmt)
        if filter_qt_disconnect:
            console_handler.addFilter(qt_flt)
        logger.addHandler(console_handler)

    return logger
