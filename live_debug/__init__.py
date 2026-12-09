"""live_debug - J-Link live variable debugger with waveforms and 3D pose view.

No firmware changes required: reads ELF symbol addresses and accesses target
memory over J-Link (or a Mock backend for offline development).

The ``vendor/`` directory ships pure-Python fallbacks for environments where
pyelftools / pylink are not installed (e.g. system Python without pip
packages). Both are redistributed under their own licenses (see
``vendor/LICENSE.pyelftools`` and ``vendor/LICENSE.pylink.md``).
"""

import os
import sys

__version__ = "0.2.2"

_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
