"""Read the shared context budget used by Fleet's coding-agent adapters."""

import json
from pathlib import Path


_POLICY = json.loads(Path(__file__).with_suffix(".json").read_text())
COMPACT_AT_TOKENS = _POLICY["compact_at_tokens"]


def set_opencode_compaction_default(config: dict, *, major: str) -> None:
    """OpenCode's portable setting reserves model-relative headroom.

    V2 has a percentage buffer. V1 keeps its native reserve, since its
    fixed-token reserve cannot safely represent one cap across model switches.
    """
    compaction = config.setdefault("compaction", {})
    if not isinstance(compaction, dict):
        raise ValueError("OpenCode compaction settings are not an object")
    compaction.setdefault("auto", True)
    if major == "2" and compaction["auto"] is True:
        compaction.setdefault("buffer", f"{_POLICY['opencode_reserve_percent']}%")
