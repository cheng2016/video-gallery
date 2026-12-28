# -*- coding: utf-8 -*-
"""Ensure path sandbox is active before any test module imports app code."""
from __future__ import annotations

from tests._path_sandbox import apply as _apply_path_sandbox

_apply_path_sandbox()
