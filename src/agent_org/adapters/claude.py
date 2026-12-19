"""claude CLI adapter entry point."""

from pathlib import Path

from agent_org.adapters._manifest import ManifestAdapter


def create_adapter(manifest_dir: Path | None = None) -> ManifestAdapter:
    return ManifestAdapter("claude", manifest_dir)
