"""strain_audit —— SA02 应变班次离群读数审核库。

公开入口::

    from strain_audit import inspect, ShiftReport

    reports = inspect(chunks, emit, scratch)

* ``chunks``: 只能遍历一次的 bytes 分片（每片可空、至多 4096 字节）
* ``emit``: 逐项接收 ``(从 0 起的原点号, 原值)`` 二元组
* ``scratch``: 调用方提供的可写本地目录

有效班次返回 :class:`ShiftReport`（总点数与精确的下四分位、中位数、
上四分位）；拒收班次返回 ``None`` 且零交付。
"""

from .core import MAGIC, MAX_POINTS, ShiftReport, inspect

__all__ = ["inspect", "ShiftReport", "MAGIC", "MAX_POINTS"]

__version__ = "1.0.0"
