"""Logging configuration with rotating file output and a GUI queue sink."""

from __future__ import annotations

import logging
import logging.handlers
import queue
import sys
from pathlib import Path

FILE_FORMAT = "%(asctime)s [%(levelname)-8s] [%(threadName)s] %(name)s: %(message)s"
GUI_FORMAT = "%(asctime)s  %(levelname)-7s  %(message)s"


class GuiQueueHandler(logging.Handler):
    def __init__(self, target_queue: "queue.Queue[tuple]") -> None:
        super().__init__()
        self.target_queue = target_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.target_queue.put_nowait(("log", record.levelno, self.format(record)))
        except Exception:
            self.handleError(record)


def setup_logging(
    level: str,
    log_file: str,
    *,
    gui_queue: "queue.Queue[tuple] | None" = None,
    console: bool = False,
) -> logging.Logger:
    """(Re)configure the mc_relay logger.

    The file handler is opened before old handlers are removed, so a failure
    leaves the previous working logging configuration intact.
    """

    numeric_level = getattr(logging, str(level).upper(), None)
    if not isinstance(numeric_level, int):
        raise ValueError(f"无效日志级别：{level}")
    path = Path(log_file).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        path,
        maxBytes=2_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(logging.Formatter(FILE_FORMAT))
    new_handlers: list[logging.Handler] = [file_handler]
    if gui_queue is not None:
        queue_handler = GuiQueueHandler(gui_queue)
        queue_handler.setLevel(numeric_level)
        queue_handler.setFormatter(logging.Formatter(GUI_FORMAT, datefmt="%H:%M:%S"))
        new_handlers.append(queue_handler)
    if console and sys.stderr is not None:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(numeric_level)
        console_handler.setFormatter(logging.Formatter(FILE_FORMAT))
        new_handlers.append(console_handler)
    logger = logging.getLogger("mc_relay")
    logger.setLevel(numeric_level)
    logger.propagate = False
    old_handlers = list(logger.handlers)
    logger.handlers.clear()
    for handler in new_handlers:
        logger.addHandler(handler)
    for handler in old_handlers:
        try:
            handler.close()
        except Exception:
            pass
    return logger
