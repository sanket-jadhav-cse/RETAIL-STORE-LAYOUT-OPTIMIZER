"""Identifier normalization shared by upload and mining without ML imports."""

import math
import re


def identifier(value):
    if value is None or type(value).__name__ in {"NAType", "NaTType"}:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    text = str(value).strip()
    return re.sub(r"^(\d+)\.0$", r"\1", text).upper()
