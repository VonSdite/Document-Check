"""清单解析、服务端输入约束及可公开的模型能力。"""

import math
import re
from dataclasses import asdict, dataclass, fields

import yaml

from app.models.payloads import REASONING_EFFORT_VALUES
from app.models.providers.contracts import (
    API_VERSION,
    ErrorCode,
    ModelInfo,
    ProviderError,
)

IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,63}")
ENTRYPOINT = re.compile(r"([a-zA-Z][a-zA-Z0-9_]*):([a-zA-Z][a-zA-Z0-9_]*)")
CAPABILITIES = (
    "verify_account",
    "fetch_models",
    "manual_models",
    "test_model",
    "reasoning_effort",
    "disable_thinking",
    "warmup_model",
)
FIELD_TYPES = {"text", "secret", "number", "select", "boolean"}
_FIELD_KEYS = {
    "name",
    "label",
    "type",
    "required",
    "description",
    "placeholder",
    "options",
    "default",
    "min",
    "max",
    "min_length",
    "max_length",
}
_MODEL_KEYS = {f.name for f in fields(ModelInfo)} - {"id"}


class ManifestError(ValueError):
    """适合展示给管理员的清单错误。"""


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        values = super().construct_mapping(node, deep)
        if len(values) != len(node.value):
            raise ManifestError("清单包含重复键")
        return values


def _text(value, limit=256):
    return (
        isinstance(value, str)
        and 0 < len(value.strip()) <= limit
        and len(value) <= limit
        and "\x00" not in value
    )


def _number(value):
    return (
        type(value) in (int, float)
        and -(2**53) < value < 2**53
        and math.isfinite(value)
    )


def _validate_value(spec: dict, value):
    kind = spec["type"]
    if kind == "boolean":
        return type(value) is bool
    if kind == "number":
        return _number(value) and spec.get("min", -(2**53)) <= value <= spec.get(
            "max", 2**53
        )
    if kind == "select":
        return isinstance(value, str) and value in spec["options"]
    return (
        isinstance(value, str)
        and "\x00" not in value
        and spec.get("min_length", 0) <= len(value) <= spec.get("max_length", 16384)
    )


def _check_field(spec):
    if not isinstance(spec, dict) or set(spec) - _FIELD_KEYS:
        raise ManifestError("字段声明无效")
    name, kind = spec.get("name"), spec.get("type")
    if (
        not isinstance(name, str)
        or not IDENTIFIER.fullmatch(name)
        or name in {"constructor", "prototype"}
    ):
        raise ManifestError("字段名无效")
    if (
        not _text(spec.get("label"))
        or kind not in FIELD_TYPES
        or type(spec.get("required", False)) is not bool
        or ("description" in spec and not _text(spec["description"], 1024))
    ):
        raise ManifestError("字段标签、类型或说明无效")
    if "placeholder" in spec and not _text(spec["placeholder"]):
        raise ManifestError("字段占位提示应为 1 到 256 个字符的非空文本")
    if kind == "secret" and "default" in spec:
        raise ManifestError("保密字段应由用户填写")
    if kind == "select":
        options = spec.get("options")
        if (
            not isinstance(options, list)
            or not 1 <= len(options) <= 256
            or not all(_text(item) for item in options)
            or len(set(options)) != len(options)
        ):
            raise ManifestError("下拉选项无效")
    elif "options" in spec:
        raise ManifestError("仅下拉字段可声明选项")
    if {"min", "max"} & spec.keys():
        lo, hi = spec.get("min", -(2**53) + 1), spec.get("max", 2**53 - 1)
        if kind != "number" or not _number(lo) or not _number(hi) or lo > hi:
            raise ManifestError("数值范围无效")
    if {"min_length", "max_length"} & spec.keys():
        lo, hi = spec.get("min_length", 0), spec.get("max_length", 16384)
        if (
            kind not in {"text", "secret"}
            or type(lo) is not int
            or type(hi) is not int
            or not 0 <= lo <= hi <= 16384
        ):
            raise ManifestError("文本长度范围无效")
    if "default" in spec and not _validate_value(spec, spec["default"]):
        raise ManifestError("字段默认值无效")
    return {**spec, "required": spec.get("required", False)}


@dataclass(frozen=True)
class Manifest:
    id: str
    name: str
    version: str
    config_version: int
    entrypoint: str
    capabilities: dict[str, bool]
    fields: list[dict]

    def public(self):
        return {
            key: getattr(self, key) for key in ("id", "name", "fields", "capabilities")
        }

    def validate(
        self, config: dict, secrets: dict, *, require_secrets=True
    ) -> tuple[dict, dict]:
        public, private = {}, {}
        if not isinstance(config, dict) or not isinstance(secrets, dict):
            raise ProviderError(ErrorCode.CONFIG, "配置和凭据需分别使用对象。")
        for spec in self.fields:
            name = spec["name"]
            sensitive = spec["type"] == "secret"
            source, target = (secrets, private) if sensitive else (config, public)
            value = source.get(name, spec.get("default"))
            if isinstance(value, str) and spec["type"] == "text":
                value = value.strip()
            if value is None or value == "":
                if spec["required"] and (not sensitive or require_secrets):
                    raise ProviderError(
                        ErrorCode.CONFIG, f"请填写{spec['label']}。", field=name
                    )
                continue
            if not _validate_value(spec, value):
                raise ProviderError(
                    ErrorCode.CONFIG, f"请检查{spec['label']}的类型和范围。", field=name
                )
            target[name] = value
        if set(config) - self.public_names or set(secrets) - self.secret_names:
            raise ProviderError(
                ErrorCode.CONFIG, "配置包含未声明字段或保密字段位置错误。"
            )
        return public, private

    @property
    def public_names(self):
        return {s["name"] for s in self.fields if s["type"] != "secret"}

    @property
    def secret_names(self):
        return {s["name"] for s in self.fields if s["type"] == "secret"}


def parse_manifest(raw: str, provider_type: str) -> Manifest:
    try:
        doc = yaml.load(raw, Loader=_Loader)
    except (yaml.YAMLError, RecursionError):
        raise ManifestError("清单 YAML 无效") from None
    if not isinstance(doc, dict) or doc.get("id") != provider_type:
        raise ManifestError("清单 ID 与目录不一致")
    if type(doc.get("api_version")) is not int or doc["api_version"] != API_VERSION:
        raise ManifestError("宿主接口版本不兼容")
    if (
        type(doc.get("config_version")) is not int
        or not 1 <= doc["config_version"] <= 2**31 - 1
    ):
        raise ManifestError("配置版本无效")
    version = doc.get("version")
    if (
        not _text(doc.get("name"))
        or not _text(version, 64)
        or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.+-]+)?", version)
    ):
        raise ManifestError("插件名称或发行版本无效")
    entry = doc.get("entrypoint")
    if not isinstance(entry, str) or not ENTRYPOINT.fullmatch(entry):
        raise ManifestError("入口应为模块名和类名")
    caps = doc.get("capabilities", {})
    if (
        not isinstance(caps, dict)
        or set(caps) - set(CAPABILITIES)
        or any(type(value) is not bool for value in caps.values())
    ):
        raise ManifestError("能力声明无效")
    schema = doc.get("fields", [])
    if not isinstance(schema, list) or len(schema) > 64:
        raise ManifestError("字段列表无效")
    schema = [_check_field(spec) for spec in schema]
    if len({s["name"] for s in schema}) != len(schema):
        raise ManifestError("清单字段名重复")
    return Manifest(
        provider_type,
        doc["name"],
        version,
        doc["config_version"],
        entry,
        {k: caps.get(k, False) for k in CAPABILITIES},
        schema,
    )


def model_details(model: ModelInfo) -> dict:
    if not isinstance(model, ModelInfo) or not valid_model_id(model.id):
        raise ProviderError(ErrorCode.PROTOCOL, "目录包含无效模型 ID。")
    data = asdict(model)
    data.pop("id")
    return {"id": model.id.strip(), **validate_capabilities(data)}


def valid_model_id(value) -> bool:
    return _text(value, 512) and not any(ord(c) < 32 for c in value)


def validate_capabilities(data: dict) -> dict:
    if not isinstance(data, dict) or set(data) - _MODEL_KEYS:
        raise ProviderError(ErrorCode.CONFIG, "模型能力格式无效。")
    result = {}
    for name, value in data.items():
        if value is None:
            continue
        if name == "display_name":
            valid = _text(value)
        elif name == "reasoning_efforts":
            valid = (
                isinstance(value, list)
                and all(item in REASONING_EFFORT_VALUES for item in value)
                and len(set(value)) == len(value)
            )
        elif name.endswith("_tokens"):
            valid = type(value) is int and 0 < value < 2**53
        else:
            valid = type(value) is bool
        if not valid:
            raise ProviderError(ErrorCode.CONFIG, "模型能力类型或范围无效。")
        result[name] = value
    return result
