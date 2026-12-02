# -*- coding: utf-8 -*-
from comfy_api.latest import ComfyExtension

from .nodes_v3 import NODES
from . import updream_core as core


class UpdreamExtension(ComfyExtension):
    async def get_node_list(self):
        if core.get_config().get("override_builtin", True):
            try:
                from .overrides import register_overrides
                register_overrides()
            except Exception as e:
                core._log(f"[Updream] 内置节点接管层加载失败（不影响自有节点）: {e}")
        return list(NODES)


async def comfy_entrypoint():
    return UpdreamExtension()
