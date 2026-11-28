import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory


def write_text_atomically(path: Path, content: str, *, staging: Path | None = None,
                          final_mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = staging if staging is not None else path.parent
    staging.mkdir(parents=True, exist_ok=True)
    set_mode = os.name == "posix" and final_mode is not None
    # Keep the prepared inode private even after applying its public mode.
    directory = TemporaryDirectory(dir=staging) if set_mode else nullcontext(staging)
    with directory as working_directory:
        temporary_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=working_directory, suffix=".tmp", delete=False
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_file.write(content)
            if set_mode:
                temporary_path.chmod(final_mode)
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
