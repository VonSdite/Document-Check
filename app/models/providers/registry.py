"""按部署白名单加载独立 Python 包，注册表与应用实例同生命周期。"""

import importlib.util
import inspect
import logging
import stat
import sys
import types
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from flask import current_app

from app.models.providers.contracts import BaseProvider, ErrorCode, ProviderError
from app.models.providers.manifest import (
    IDENTIFIER,
    Manifest,
    ManifestError,
    parse_manifest,
)
from app.models.providers.openai import OPENAI, OpenAIProvider

logger = logging.getLogger(__name__)
_RESERVED = {
    "openai",
    "builtin",
    "default",
    "con",
    "prn",
    "aux",
    "nul",
    *(f"{port}{n}" for port in ("com", "lpt") for n in range(1, 10)),
}


@dataclass(frozen=True, eq=False)
class ProviderGuide:
    folder: Path
    body: str

    def image_path(self, name: str) -> Path | None:
        directory = self.folder / "images"
        path = directory / name
        try:
            _check_path(directory, self.folder)
            _check_path(path, directory)
            if path.is_file() and path.resolve() == path:
                return path
        except (OSError, ValueError, RuntimeError):
            pass
        return None


def _read_guide(folder: Path) -> ProviderGuide | None:
    path = folder / "guide.md"
    try:
        if not path.is_file():
            return None
        _check_path(path, folder)
        if path.stat().st_size > 256 * 1024:
            raise ValueError
        body = path.read_text(encoding="utf-8-sig").strip()
        if body and "\x00" not in body:
            return ProviderGuide(folder, body)
    except (OSError, ValueError, RuntimeError):
        logger.warning("模型扩展使用指南读取失败 id=%s", folder.name)
    return None


@dataclass(frozen=True)
class RegisteredProvider:
    manifest: Manifest
    implementation: BaseProvider
    guide: ProviderGuide | None = None

    def supports(self, capability: str) -> bool:
        return self.manifest.capabilities.get(capability, False)

    def require(self, capability: str):
        if not self.supports(capability):
            raise ProviderError(ErrorCode.UNSUPPORTED)


def _check_path(path: Path, root: Path):
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not path.resolve(strict=True).is_relative_to(root)
    ):
        raise ManifestError("包路径包含链接或超出扩展目录")


def _package_dir(root_dir: Path, provider_type: str) -> Path:
    root = root_dir.resolve()
    current = root
    for name in ("extensions", "model_providers", provider_type):
        current = current / name
        _check_path(current, root)
        if not current.is_dir() or current.resolve().name != name:
            raise ManifestError("包目录名不匹配")
    # 入口和相对导入均限于已校验的普通目录树。
    for folder, directories, files in current.walk(on_error=_walk_error):
        for item in directories + files:
            _check_path(folder / item, current)
    return current


def _walk_error(error):
    raise error


def _check_methods(impl, manifest):
    required = {"validate_config", "resolve_endpoint", "prepare_request"}
    for name in ("verify_account", "fetch_models", "warmup_model"):
        if manifest.capabilities[name]:
            required.add(name)
    for name in (*required, "classify_error", "refresh_auth"):
        method = getattr(impl, name, None)
        if method is None and name not in required:
            continue
        if (
            not callable(method)
            or inspect.iscoroutinefunction(method)
            or (
                name in required - {"validate_config"}
                and getattr(method, "__func__", None) is getattr(BaseProvider, name)
            )
        ):
            raise ManifestError("入口缺少已声明的方法")
        try:
            pair = name in {"prepare_request", "warmup_model", "classify_error"}
            inspect.signature(method).bind(*([None, None] if pair else [None]))
        except (TypeError, ValueError):
            raise ManifestError("提供商方法签名不兼容") from None


def _load(root_dir, provider_type):
    folder = _package_dir(root_dir, provider_type)
    path = folder / "plugin.yaml"
    if not path.is_file() or path.stat().st_size > 65536:
        raise ManifestError("清单缺失或超过 64 KiB")
    manifest = parse_manifest(path.read_text(encoding="utf-8"), provider_type)
    module, entry = manifest.entrypoint.split(":")
    source = folder / f"{module}.py"
    if not source.is_file() or source.resolve().name != source.name:
        raise ManifestError("找不到入口模块")
    namespace = f"_document_check_{provider_type}_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(f"{namespace}.{module}", source)
    if not spec or not spec.loader:
        raise ManifestError("入口模块无效")
    package = types.ModuleType(namespace)
    package.__path__ = [str(folder)]
    package.__package__ = namespace
    sys.modules[namespace] = package
    try:
        imported = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = imported
        try:
            spec.loader.exec_module(imported)
        except ManifestError:
            raise ManifestError("扩展导入失败") from None
        cls = getattr(imported, entry, None)
        if not inspect.isclass(cls):
            raise ManifestError("入口应为无参构造的类")
        try:
            impl = cls()
        except ManifestError:
            raise ManifestError("扩展初始化失败") from None
        _check_methods(impl, manifest)
        return RegisteredProvider(manifest, impl, _read_guide(folder))
    except BaseException:
        for name in list(sys.modules):
            if name == namespace or name.startswith(namespace + "."):
                sys.modules.pop(name, None)
        raise


class Registry:
    def __init__(self, root_dir: Path, enabled):
        self.providers = {"openai": RegisteredProvider(OPENAI, OpenAIProvider())}
        self.failures = {}
        if not isinstance(enabled, list):
            logger.warning("extensions.model_providers.enabled 应为 ID 列表")
            return
        counts = Counter(item for item in enabled if isinstance(item, str))
        if len(enabled) != sum(counts.values()):
            logger.warning("模型扩展仅接受字符串 ID，已跳过无效项")
        for name, count in counts.items():
            if not IDENTIFIER.fullmatch(name) or name in _RESERVED:
                logger.warning("跳过保留或无效的模型扩展 ID")
                continue
            try:
                if count > 1:
                    raise ManifestError("启用列表 ID 重复")
                self.providers[name] = _load(root_dir, name)
                continue
            except ManifestError as exc:
                reason = str(exc)
            except FileNotFoundError:
                reason = "找不到扩展包"
            except ImportError:
                reason = "模块或依赖导入失败"
            except (Exception, SystemExit):
                reason = "扩展初始化失败"
            self.failures[name] = reason
            logger.warning("模型扩展加载失败 id=%s 原因=%s", name, reason)

    def public(self):
        return [provider.manifest.public() for provider in self.providers.values()]

    def reason(self, provider_type: str, config_version: int | None = None) -> str:
        provider = self.providers.get(provider_type)
        if provider is None:
            return self.failures.get(provider_type, "扩展未启用")
        if (
            config_version is not None
            and config_version != provider.manifest.config_version
        ):
            return "配置版本不兼容"
        return ""

    def get(
        self, provider_type: str, config_version: int | None = None
    ) -> RegisteredProvider:
        reason = self.reason(provider_type, config_version)
        if reason:
            raise ProviderError(
                ErrorCode.VERSION
                if provider_type in self.providers
                else ErrorCode.UNAVAILABLE,
                f"{reason}。请恢复并启用兼容扩展，重启服务后重试。",
            )
        return self.providers[provider_type]


def registry_for(app=None) -> Registry:
    if app is None:
        app = current_app
    if "model_providers" not in app.extensions:
        app.extensions["model_providers"] = Registry(
            app.config.get("ROOT_DIR", Path.cwd()),
            app.config.get("MODEL_PROVIDERS_ENABLED", []),
        )
    return app.extensions["model_providers"]
