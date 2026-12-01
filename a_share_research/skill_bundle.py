"""The installable Skill distributed by the web and identified by the MCP server."""
import hashlib
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

SKILL_DIR = Path(__file__).resolve().parents[1] / "skill" / "a-share"
# Where each host loads the Skill, relative to the owner's home; Codex and Pi share one directory.
DESTINATIONS = {
    "claude": ".claude/skills/a-share", "codex": ".agents/skills/a-share", "hermes": ".hermes/skills/a-share",
    "pi": ".agents/skills/a-share", "agy": ".gemini/config/skills/a-share"}
# Further copies a host loads that the client manifest does not install; the AGY CLI keeps its own.
SYNCED_COPIES = (".gemini/antigravity-cli/skills/a-share",)


def version() -> str:
    return hashlib.sha256((SKILL_DIR / "SKILL.md").read_bytes()).hexdigest()[:12]


def archive() -> bytes:
    package = BytesIO()
    with ZipFile(package, "w", compression=ZIP_DEFLATED) as bundle:
        for path in sorted(SKILL_DIR.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(SKILL_DIR.parent))
    return package.getvalue()


def stale_copies(home: Path) -> list[Path]:
    """Installed copies that differ from this checkout; hosts without a copy are not reported."""
    current = (SKILL_DIR / "SKILL.md").read_bytes()
    copies = (home / relative / "SKILL.md" for relative in sorted(set(DESTINATIONS.values()) | set(SYNCED_COPIES)))
    return [path for path in copies if path.is_file() and path.read_bytes() != current]
