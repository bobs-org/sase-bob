"""sase-bob: the SASE side of the Bob -> SASE agent loop.

This package is also the ``sase_macros``, ``sase_config``, and
``sase_plugin_manifest`` resource module, so importing it must stay cheap and
side-effect free: no sase import, no subprocess, no file reads.

Ownership boundary: sase-bob calls ``bob`` verbs and never writes vault files.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("sase-bob")
except PackageNotFoundError:  # pragma: no cover - only when run from a bare tree
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
