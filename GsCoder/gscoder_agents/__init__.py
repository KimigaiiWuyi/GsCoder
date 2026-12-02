"""GsCoder 能力节点与钩子注册入口。"""

from __future__ import annotations

from . import hooks as hooks
from .agent import register_coder_agents

register_coder_agents()
