"""The Skill version the MCP server announces to clients."""
import hashlib
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "skill" / "a-share"


def version() -> str:
    return hashlib.sha256((SKILL_DIR / "SKILL.md").read_bytes()).hexdigest()[:12]
