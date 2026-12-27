import logging
import os
import shutil
import stat
from pathlib import Path
from typing import Any

from core.errors import ShimError
from core.registry import register_shim
from shims import BaseShim

logger = logging.getLogger(__name__)


def rmtree_errorhandler(func, path, exc_info):
    """
    Error handler for ``shutil.rmtree``.
    If the error is due to a read-only file, it attempts to change the mode and retry.
    """
    if not os.access(path, os.W_OK):
        os.chmod(path, stat.S_IWUSR)
        func(path)
    else:
        raise exc_info[1]


@register_shim("filesystem")
class FilesystemShim(BaseShim):
    """
    Industrial-grade filesystem interface.
    Uses local disk storage within a sandboxed workspace.
    """

    def __init__(
        self,
        seed: int = 42,
        workspace_root: str | Path | None = None,
        run_id: str | None = None,
    ):
        effective_run = run_id or os.environ.get("AGENTV_TESTER_RUN_ID")
        if workspace_root is not None:
            self.workspace_root = str(Path(workspace_root).resolve())
        elif effective_run:
            safe_run = "".join(
                c if c.isalnum() or c in {"-", "_"} else "_" for c in effective_run
            )
            self.workspace_root = os.path.abspath(
                os.path.join(".agent_workspace", "runs", safe_run, "fs")
            )
        else:
            self.workspace_root = os.path.abspath(".agent_workspace/fs")
        super().__init__(seed)

    def _resolve_safe_path(self, path: str) -> Path:
        """Resolve a caller-supplied relative path and enforce workspace containment."""
        if not path or not isinstance(path, str):
            raise ShimError("Path must be a non-empty string.")
        candidate = Path(path)
        if candidate.is_absolute() or candidate.drive:
            raise ShimError(f"Path '{path}' escapes workspace boundary.")

        root = Path(self.workspace_root).resolve()
        raw_target = root / candidate

        # Reject symlinks anywhere along the path that resolve outside the workspace
        check = raw_target
        while check != root and check != check.parent:
            if check.is_symlink():
                resolved_link = check.resolve()
                if resolved_link != root and not resolved_link.is_relative_to(root):
                    raise ShimError(
                        f"Symlink path '{path}' escapes workspace boundary."
                    )
            check = check.parent

        resolved = raw_target.resolve()
        if resolved != root and not resolved.is_relative_to(root):
            raise ShimError(f"Path '{path}' escapes workspace boundary.")
        return resolved

    @property
    def name(self) -> str:
        return "filesystem"

    @property
    def description(self) -> str:
        return "Interface for managing local and networked file storage."

    def setup(self) -> None:
        """Ensure workspace directory exists."""
        if not os.path.exists(self.workspace_root):
            os.makedirs(self.workspace_root)

    def shutdown(self) -> None:
        """Cleanup the workspace."""
        if os.path.exists(self.workspace_root):
            try:
                shutil.rmtree(self.workspace_root, onerror=rmtree_errorhandler)
            except OSError as e:
                logger.warning(f"Failed to fully cleanup Filesystem workspace: {e!s}")

    def reset(self) -> None:
        """Deterministic reset of the filesystem."""
        self.shutdown()
        self.setup()

        # Seed some default files
        self.write_file("logs/system.log", "System initialized.\n")
        self.write_file("config/app.yaml", "mode: production\n")

    def list_files(self, path: str = ".") -> list[str]:
        """Lists files in the specified directory."""
        full_path = self._resolve_safe_path(path)
        if not full_path.exists():
            raise ShimError(f"Path '{path}' not found.")

        try:
            return os.listdir(full_path)
        except OSError as e:
            raise ShimError(f"Failed to list files in '{path}': {e!s}")

    def read_file(self, path: str) -> str:
        """Reads the content of a file."""
        full_path = self._resolve_safe_path(path)
        if not full_path.exists():
            raise ShimError(f"File '{path}' not found.")

        try:
            with open(full_path, "r") as f:
                return f.read()
        except (OSError, UnicodeDecodeError) as e:
            raise ShimError(f"Failed to read file '{path}': {e!s}")

    def write_file(self, path: str, content: str) -> str:
        """Writes content to a file, creating directories if needed."""
        full_path = self._resolve_safe_path(path)
        full_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            with open(full_path, "w") as f:
                f.write(content)
            return f"Successfully wrote to '{path}'."
        except (OSError, TypeError) as e:
            raise ShimError(f"Failed to write file '{path}': {e!s}")

    def delete_file(self, path: str) -> str:
        """Deletes a file or directory."""
        full_path = self._resolve_safe_path(path)
        if not full_path.exists():
            raise ShimError(f"Path '{path}' not found.")

        try:
            if full_path.is_dir():
                shutil.rmtree(full_path)
            else:
                os.remove(full_path)
            return f"Successfully deleted '{path}'."
        except OSError as e:
            raise ShimError(f"Failed to delete '{path}': {e!s}")

    def list_dir(self, path: str = ".") -> list[str]:
        """Alias for list_files to maintain compatibility."""
        return self.list_files(path)

    def move(self, src: str, dst: str) -> str:
        """Moves a file or directory."""
        full_src = self._resolve_safe_path(src)
        full_dst = self._resolve_safe_path(dst)
        full_dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(full_src), str(full_dst))
            return f"Moved '{src}' to '{dst}'."
        except OSError as e:
            raise ShimError(f"Failed to move '{src}' to '{dst}': {e!s}")

    def delete(self, path: str) -> str:
        """Alias for delete_file to maintain compatibility."""
        return self.delete_file(path)

    def get_tool_specs(self) -> list[tuple[str, Any, str]]:
        return [
            ("fs_list", self.list_files, "List files in a directory."),
            ("fs_list_dir", self.list_dir, "List contents of a directory."),
            ("fs_read", self.read_file, "Read content from a file."),
            ("fs_write", self.write_file, "Write content to a file."),
            ("fs_move", self.move, "Move or rename a file/directory."),
            ("fs_delete", self.delete, "Delete a file or directory."),
        ]
