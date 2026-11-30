"""Capability Mesh kernel: vendor-neutral capabilities for the main model.

Entry points: ``MeshKernel`` (kernel.py) and the tool/panel API (api.py).
"""

from .kernel import PLUGIN_NAME, VERSION, MeshKernel

__all__ = ["MeshKernel", "PLUGIN_NAME", "VERSION"]
