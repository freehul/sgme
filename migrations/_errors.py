"""migrations/_errors.py：迁移中止异常（迁移前置条件失败 / 搬运对账失败）。

放在独立模块的原因：`MigrationAbort` 同时被 0001 迁移脚本（前置备份失败）与
`_move_data`（逐表对账失败，T-462）使用；模块名以数字开头的迁移文件无法用
普通 import 语句引用，故共享异常下沉到本模块，避免循环导入。
"""

from __future__ import annotations


class MigrationAbort(RuntimeError):
    """迁移中止（前置条件失败 / 搬运对账失败）——不得登记 applied。"""
