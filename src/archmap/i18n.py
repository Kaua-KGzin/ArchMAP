"""Language of the CLI's narrative text (summaries, insights): English or Portuguese.

The report always stores English, so caches and JSON don't depend on who reads
them; ``--lang pt`` or ``ARCHMAP_LANG=pt`` re-renders the narrative at print time.
"""

from __future__ import annotations

import os

SUPPORTED = ("en", "pt")


def normalize_lang(value: str | None) -> str:
    """``"pt-BR"``/``"pt_BR"``/``"PT"`` -> ``"pt"``; anything unknown -> ``"en"``."""
    code = (value or "").strip().lower().replace("_", "-").split("-")[0]
    return code if code in SUPPORTED else "en"


def current_lang(explicit: str | None = None) -> str:
    """``explicit`` (a ``--lang`` value) wins, then ``ARCHMAP_LANG``, then English."""
    return normalize_lang(explicit or os.environ.get("ARCHMAP_LANG"))
