"""配置管理模块：加载 DeepSeek 配置，支持本地私有覆盖与环境变量密钥。"""

import os
import yaml

SUPPORTED_PROVIDER = "deepseek"
API_KEY_ENV_NAME = "DEEPSEEK_API_KEY"
PLACEHOLDER_MARKERS = ("你的", "your-", "xxxx", "example")


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并两个配置字典，override 中的值优先。"""
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def _is_placeholder(key: str) -> bool:
    k = (key or "").lower()
    return any(marker in k for marker in PLACEHOLDER_MARKERS)


def _apply_env_api_key(config: dict) -> dict:
    """当配置中的密钥缺失或仍是占位符时，回退读取环境变量。"""
    ai = config.get("ai", {})
    provider_config = ai.get(SUPPORTED_PROVIDER)
    if not isinstance(provider_config, dict):
        return config

    key = provider_config.get("api_key", "")
    if not key or _is_placeholder(key):
        env_key = os.environ.get(API_KEY_ENV_NAME)
        if env_key:
            provider_config["api_key"] = env_key
    return config


def load_config(config_path: str = "config.yaml") -> dict:
    """加载配置文件。

    若同目录存在 `config.local.yaml`，会递归覆盖 base 配置（用于存放
    不应提交到版本库的本地密钥），随后用环境变量补齐缺失的 API 密钥。
    """
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"配置文件不存在: {config_path}")

    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    # 本地覆盖：config.local.yaml（可只写需要覆盖的字段）
    local_path = config_path.replace(".yaml", ".local.yaml")
    if os.path.exists(local_path):
        with open(local_path, "r", encoding="utf-8") as f:
            local_config = yaml.safe_load(f) or {}
        config = _deep_merge(config, local_config)

    config = _apply_env_api_key(config)
    validate_config(config)
    return config


def validate_config(config: dict):
    """校验配置合法性，不合法时抛出 ValueError。"""
    ai = config.get("ai", {})
    provider = ai.get("provider", SUPPORTED_PROVIDER)
    if provider != SUPPORTED_PROVIDER:
        raise ValueError(f"仅支持 DeepSeek，ai.provider 必须为 {SUPPORTED_PROVIDER}")

    provider_config = ai.get(provider, {})
    if not isinstance(provider_config, dict):
        raise ValueError("缺少 ai.deepseek 服务配置")

    api_key = provider_config.get("api_key", "")
    if not api_key or _is_placeholder(api_key):
        print(
            "⚠️  警告: DeepSeek API 密钥未配置。"
            "请在 config.local.yaml 或环境变量 DEEPSEEK_API_KEY 中设置"
        )

    timeout = ai.get("timeout", 120)
    retries = ai.get("retries", 3)
    if timeout <= 0:
        raise ValueError("ai.timeout 必须大于 0")
    if retries < 0:
        raise ValueError("ai.retries 不能为负数")

    novel = config.get("novel", {})
    min_words = novel.get("min_words_per_chapter", 0)
    max_words = novel.get("max_words_per_chapter", 0)
    if min_words <= 0:
        raise ValueError("min_words_per_chapter 必须大于 0")
    if max_words < min_words:
        raise ValueError("max_words_per_chapter 不能小于 min_words_per_chapter")

    output = config.get("output", {})
    if output.get("format") not in ("txt", "md", "docx"):
        raise ValueError("output.format 只支持 txt / md / docx")

    web = config.get("web", {})
    port = web.get("port", 8765)
    if not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError("web.port 必须是 1-65535 之间的整数")
