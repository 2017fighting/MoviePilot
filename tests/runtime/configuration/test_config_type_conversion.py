"""
验证配置值类型转换、保存后重载及敏感值日志保护。
"""

from typing import Any, Optional

import pytest

from app.runtime.config import Settings, settings


def test_update_float_setting_accepts_json_integer(monkeypatch) -> None:
    """
    浮点配置应接受 JSON 整数并按浮点值持久化。
    """
    persisted: dict[str, Any] = {}

    def persist_setting(
        field_name: str,
        original_value: Any,
        converted_value: Any,
    ) -> tuple[bool, str]:
        """
        记录待持久化配置，避免测试写入真实配置文件。
        """
        persisted.update(
            field_name=field_name,
            original_value=original_value,
            converted_value=converted_value,
        )
        return True, ""

    monkeypatch.setattr(settings, "LLM_TEMPERATURE", 0.3)
    monkeypatch.setattr(
        type(settings),
        "update_env_config",
        staticmethod(persist_setting),
    )

    success, message = settings.update_setting("LLM_TEMPERATURE", 1)

    assert success is True
    assert message == ""
    assert settings.LLM_TEMPERATURE == 1.0
    assert isinstance(settings.LLM_TEMPERATURE, float)
    assert persisted == {
        "field_name": "LLM_TEMPERATURE",
        "original_value": 1,
        "converted_value": 1.0,
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("   ", None), (0, 0.0), (1, 1.0), ("0.3", 0.3)],
)
def test_llm_temperature_survives_save_and_reload(tmp_path, monkeypatch, value, expected) -> None:
    """
    清空温度后重启仍不发送，显式零和整数则保持数值语义。
    """
    env_path = tmp_path / "app.env"
    env_path.write_text("LLM_TEMPERATURE='0.7'\n", encoding="utf-8")
    monkeypatch.delenv("LLM_TEMPERATURE", raising=False)
    monkeypatch.setattr("app.runtime.config.get_env_path", lambda: env_path)
    config = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")

    success, _message = config.update_setting("LLM_TEMPERATURE", value)

    assert success is True
    assert config.LLM_TEMPERATURE == expected
    reloaded = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")
    assert reloaded.LLM_TEMPERATURE == expected
    if expected is None:
        assert "LLM_TEMPERATURE=" not in env_path.read_text(encoding="utf-8")
    else:
        assert isinstance(config.LLM_TEMPERATURE, float)
        assert isinstance(reloaded.LLM_TEMPERATURE, float)


def test_short_api_token_update_does_not_log_token(monkeypatch) -> None:
    """
    短 API_TOKEN 自动替换时日志不得包含令牌原文。
    """
    config = Settings(API_TOKEN="0123456789abcdef")
    messages: list[str] = []
    monkeypatch.setattr(Settings, "update_env_config", lambda *_args: (True, ""))
    monkeypatch.setattr(
        "app.runtime.config.logger.warning",
        messages.append,
    )

    success, message = config.update_setting("API_TOKEN", "short-token")

    assert success is True
    assert message == ""
    assert config.API_TOKEN != "short-token"
    assert messages
    assert "short-token" not in messages[0]


def test_rust_accel_update_uses_field_policy(monkeypatch) -> None:
    """
    free-threaded 运行时的 Rust 加速约束由字段策略执行。
    """
    config = Settings(RUST_ACCEL=True)
    monkeypatch.setattr("app.runtime.config.is_free_threaded_runtime", lambda: True)

    success, message = config.update_setting("RUST_ACCEL", False)

    assert success is False
    assert message == "free-threaded 运行时必须启用 Rust 加速"
    assert config.RUST_ACCEL is True


@pytest.mark.parametrize(
    ("candidate", "rejected_fragment", "expected_url"),
    [
        ("http://cfsolve.local:8080?token=leaked", "query", "http://cfsolve.local:8080"),
        ("http://cfsolve.local:8080#token=leaked", "fragment", "http://cfsolve.local:8080"),
        ("http://cfsolve.local:9090", None, "http://cfsolve.local:9090"),
    ],
)
def test_cfsolve_url_update_rejects_query_and_fragment(
    monkeypatch, candidate: str, rejected_fragment: Optional[str], expected_url: str,
) -> None:
    """
    cfsolve 服务地址由字段策略拦下 query 与 fragment，避免令牌随地址进入设置快照；干净地址照常写入。

    :param monkeypatch: pytest 提供的可撤销替换工具
    :param candidate: 待写入的服务地址
    :param rejected_fragment: 应被拦下的地址组成部分；None 表示该地址合法
    :param expected_url: 写入后应生效的服务地址
    """
    config = Settings(CFSOLVE_URL="http://cfsolve.local:8080")
    persisted: list[tuple[Any, ...]] = []

    def persist_setting(*args: Any) -> tuple[bool, str]:
        """
        记录本应发生的持久化，避免测试写入真实配置文件。
        """
        persisted.append(args)
        return True, ""

    monkeypatch.setattr(
        type(config), "update_env_config", staticmethod(persist_setting)
    )

    success, message = config.update_setting("CFSOLVE_URL", candidate)

    if rejected_fragment is None:
        assert success is True
        assert persisted == [("CFSOLVE_URL", candidate, candidate)]
    else:
        assert success is False
        assert rejected_fragment in message
        assert persisted == []
    assert config.CFSOLVE_URL == expected_url
