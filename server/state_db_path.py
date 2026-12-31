"""Resolve database paths inside the configured namespace storage."""

import os
from pathlib import Path


def resolve_state_db_path(base_path: Path, namespace: str) -> Path:
    if namespace == "default":
        return base_path.resolve()

    # Preserve the on-disk names used by existing namespaces.
    safe_ns = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_" for char in namespace
    )
    root = base_path.parent.resolve()
    namespace_dir = root / "namespaces" / safe_ns
    resolved = os.path.realpath(namespace_dir / base_path.name)
    root_prefix = str(root).rstrip(os.sep) + os.sep
    if not resolved.startswith(root_prefix):
        raise ValueError("Invalid namespace database path")

    path = Path(resolved)
    if path.parent != namespace_dir:
        raise ValueError("Invalid namespace database path")
    return path
