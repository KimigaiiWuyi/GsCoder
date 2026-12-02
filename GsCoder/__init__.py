"""GsCoder 插件入口。"""

from __future__ import annotations

from gsuid_core.sv import Plugins

Plugins(
    name="GsCoder",
    force_prefix=["coder", "gscoder"],
    allow_empty_prefix=False,
    alias=["代码工程", "工程代理"],
    pm=0,
)
