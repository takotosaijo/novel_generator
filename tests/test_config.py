"""配置管理模块单元测试。"""

import pytest

from config_manager import load_config, validate_config


BASE_CONFIG = """
ai:
  provider: "deepseek"
  timeout: 60
  retries: 2
  deepseek:
    api_key: "sk-你的DeepSeek密钥"
    base_url: "https://api.deepseek.com"
    model: "deepseek-chat"
    max_tokens: 8000
    temperature: 0.8
novel:
  min_words_per_chapter: 2000
  max_words_per_chapter: 3000
output:
  format: "txt"
"""


def write_config(tmp_path, content, name="config.yaml"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_load_config_minimal(tmp_path):
    path = write_config(tmp_path, BASE_CONFIG)
    config = load_config(path)
    assert config["ai"]["provider"] == "deepseek"
    assert config["novel"]["min_words_per_chapter"] == 2000


def test_load_config_merges_local_override(tmp_path):
    path = write_config(tmp_path, BASE_CONFIG)
    write_config(
        tmp_path,
        """
ai:
  deepseek:
    api_key: "sk-本地测试密钥"
    temperature: 0.5
""",
        name="config.local.yaml",
    )
    config = load_config(path)
    assert config["ai"]["deepseek"]["api_key"] == "sk-本地测试密钥"
    assert config["ai"]["deepseek"]["temperature"] == 0.5
    # 未覆盖的字段保留
    assert config["ai"]["timeout"] == 60


def test_load_config_env_var_fallback(tmp_path, monkeypatch):
    path = write_config(tmp_path, BASE_CONFIG)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-来自环境变量")
    config = load_config(path)
    assert config["ai"]["deepseek"]["api_key"] == "sk-来自环境变量"


def test_missing_file_raises():
    with pytest.raises(FileNotFoundError):
        load_config("/不存在/config.yaml")


def test_unsupported_provider():
    config = {
        "ai": {
            "provider": "other",
            "deepseek": {"api_key": "sk-x", "model": "deepseek-chat"},
        },
        "novel": {"min_words_per_chapter": 2000, "max_words_per_chapter": 3000},
        "output": {"format": "txt"},
    }
    with pytest.raises(ValueError, match="仅支持 DeepSeek"):
        validate_config(config)


def test_invalid_word_range():
    config = {
        "ai": {
            "provider": "deepseek",
            "deepseek": {"api_key": "sk-x", "model": "deepseek-chat"},
        },
        "novel": {"min_words_per_chapter": 5000, "max_words_per_chapter": 2000},
        "output": {"format": "txt"},
    }
    with pytest.raises(ValueError, match="max_words_per_chapter"):
        validate_config(config)


def test_invalid_format():
    config = {
        "ai": {
            "provider": "deepseek",
            "deepseek": {"api_key": "sk-x", "model": "deepseek-chat"},
        },
        "novel": {"min_words_per_chapter": 2000, "max_words_per_chapter": 3000},
        "output": {"format": "pdf"},
    }
    with pytest.raises(ValueError, match="只支持"):
        validate_config(config)
