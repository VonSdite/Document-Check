"""每轮压测独占项目内的临时工作区，执行完成后释放本轮文件。"""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def benchmark_workspace(label: str):
    root = Path(__file__).resolve().parents[1] / "tmp"
    parent = Path(os.environ.get("DOCUMENTCHECK_TEST_DIR") or root).resolve()
    if not parent.is_relative_to(root.resolve()):
        raise ValueError("压测目录须位于项目根目录的 tmp 中。")
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=parent, prefix=f"documentcheck-{label}-"
    ) as folder:
        keys = ("TMPDIR", "TEMP", "TMP", "SQLITE_TMPDIR")
        previous = {name: os.environ.get(name) for name in keys}
        previous_tempdir = tempfile.tempdir
        try:
            for name in keys:
                os.environ[name] = folder
            tempfile.tempdir = folder
            yield folder
        finally:
            tempfile.tempdir = previous_tempdir
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
