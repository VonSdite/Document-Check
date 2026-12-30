"""前端构建资源与服务端组件的展示协议。"""

import json
import tomllib
from functools import cache
from pathlib import Path, PurePosixPath

from flask import current_app, url_for

from app.contracts.task_types import CONSISTENCY_TASK_TYPE, consistency_task_title


@cache
def application_version() -> str:
    """从应用源码所在目录读取项目版本，每个 Web 进程复用一次读取结果。"""
    with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as source:
        version = tomllib.load(source)["project"]["version"]
    return f"v{version}"


def frontend_assets() -> dict:
    path = Path(current_app.static_folder) / "frontend" / "manifest.json"
    try:
        stat = path.stat()
    except FileNotFoundError as error:
        raise RuntimeError(
            "前端资源未构建，请执行 npm --prefix frontend run build。"
        ) from error
    signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    cached = current_app.extensions.get("frontend_manifest")
    if cached is None or cached[0] != signature:
        entry_files = _entry_files(json.loads(path.read_text(encoding="utf-8")))
        current_app.extensions["frontend_manifest"] = (signature, entry_files)
    else:
        entry_files = cached[1]
    script, styles = entry_files

    def asset(filename):
        return url_for("static", filename=f"frontend/{filename}")

    return {"script": asset(script), "styles": [asset(css) for css in styles]}


def _entry_files(manifest: dict) -> tuple[str, tuple[str, ...]]:
    """缓存清单中的静态文件名，访问前缀由每次请求单独生成。"""
    entry = manifest["src/main.ts"]
    styles = []
    visited = set()

    def collect(chunk):
        for css in chunk.get("css", []):
            if css not in styles:
                styles.append(css)
        for name in chunk.get("imports", []):
            if name not in visited:
                visited.add(name)
                collect(manifest[name])

    collect(entry)
    for filename in (entry["file"], *styles):
        parts = PurePosixPath(filename)
        if (
            not parts.parts
            or parts.is_absolute()
            or ".." in parts.parts
            or "\\" in filename
        ):
            raise ValueError("前端资源路径必须位于构建目录。")
    return entry["file"], tuple(styles)


def task_display_title(task, full=False):
    if task["task_type"] == CONSISTENCY_TASK_TYPE:
        return consistency_task_title(task, full)
    return task["original_filename"]
