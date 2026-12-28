# -*- coding: utf-8 -*-
"""pytest entry: reuse the same path sandbox as unittest."""
from __future__ import annotations

from tests._path_sandbox import apply as _apply_path_sandbox

_apply_path_sandbox()
