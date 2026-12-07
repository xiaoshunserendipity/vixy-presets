"""vixy-presets 共享库：发布契约、发布状态与内容寻址存储。

脚本与测试都只依赖本包；不引入第三方运行时依赖（签名用 ``cryptography``）。
"""

from __future__ import annotations

__all__ = ["contract", "state", "storage"]
