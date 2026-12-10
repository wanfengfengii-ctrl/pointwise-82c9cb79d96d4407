"""``python3 -B -m unittest discover -s tests`` 的回归入口。

测试实现集中在 ``strain_audit.verify``（也可直接
``python3 -B -m strain_audit.verify`` 运行），这里只做转发以保留
标准 unittest discover 入口。
"""

from strain_audit.verify import (
    FuzzTests,
    ProtocolTests,
    QuantileTests,
    ResourceBudgetTests,
)

__all__ = ["QuantileTests", "ProtocolTests", "FuzzTests",
           "ResourceBudgetTests"]
