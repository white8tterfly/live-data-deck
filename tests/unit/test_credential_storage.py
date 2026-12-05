"""凭证存储测试：旧明文兼容、敏感字段加密、解密失败降级与权限收紧。

测试只使用假凭证；Windows 上的 DPAPI 用例加密的是临时字符串，不读取真实配置。
"""
from __future__ import annotations

import json
import sys

import pytest

from recorder import config as config_mod


def _settings_path():
    return config_mod.SETTINGS_FILE


def test_plaintext_settings_migrate_on_next_save(isolated_paths):
    """旧版明文配置能读回；下一次保存后敏感字段加密，其他字段不丢。"""
    path = _settings_path()
    path.write_text(json.dumps({
        "sessdata": "OLD-SESS",
        "llm_api_key": "OLD-KEY",
        "record_gifts": True,
        "offline_poll_sec": 20,
    }), encoding="utf-8")

    store = config_mod.SettingsStore()
    assert store.settings.sessdata == "OLD-SESS"
    assert store.settings.llm_api_key == "OLD-KEY"
    store.save()

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["record_gifts"] is True
    assert raw["offline_poll_sec"] == 20
    if sys.platform == "win32":
        assert raw["sessdata"].startswith("dpapi:")
        assert raw["llm_api_key"].startswith("dpapi:")
        assert "OLD-SESS" not in path.read_text(encoding="utf-8")
        assert config_mod.SettingsStore().settings.sessdata == "OLD-SESS"
    else:
        assert raw["sessdata"] == "OLD-SESS"


def test_literal_prefix_is_encrypted_not_treated_as_ciphertext(isolated_paths):
    """用户输入恰好以 dpapi: 开头时，保存仍应加密并能原样读回。"""
    store = config_mod.SettingsStore()
    literal = "dpapi:v1:literal-user-key"
    store.update({"llm_api_key": literal})
    raw = json.loads(_settings_path().read_text(encoding="utf-8"))
    if sys.platform == "win32":
        assert raw["llm_api_key"].startswith("dpapi:v1:")
        assert raw["llm_api_key"] != literal
        assert config_mod.SettingsStore().settings.llm_api_key == literal
    else:
        assert raw["llm_api_key"] == literal


def test_corrupt_encrypted_secret_degrades_to_empty(isolated_paths, caplog):
    """损坏密文只让对应凭证变为未配置，不影响其他设置，也不把密文写进日志。"""
    path = _settings_path()
    bad = "dpapi:v1:not-valid-base64***"
    path.write_text(json.dumps({
        "sessdata": bad,
        "llm_api_key": "PLAIN-KEY",
        "record_sc": False,
    }), encoding="utf-8")

    store = config_mod.SettingsStore()
    assert store.settings.sessdata == ""
    assert store.settings.llm_api_key == "PLAIN-KEY"
    assert store.settings.record_sc is False
    assert bad not in caplog.text
    assert "无法解密" in caplog.text or sys.platform != "win32"


def test_environment_sessdata_not_copied_to_file(isolated_paths, monkeypatch):
    """环境变量只在运行时优先；保存其他设置不会把它固化到 settings.json。"""
    monkeypatch.setenv("SESSDATA", "ENV-SECRET")
    store = config_mod.SettingsStore()
    assert store.settings.effective_sessdata() == "ENV-SECRET"
    store.update({"record_gifts": True})

    raw = json.loads(_settings_path().read_text(encoding="utf-8"))
    assert raw.get("sessdata", "") != "ENV-SECRET"
    assert "ENV-SECRET" not in _settings_path().read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 权限位检查")
def test_settings_file_owner_only_on_posix(isolated_paths):
    """POSIX 保存后尽量只允许当前用户读写。"""
    store = config_mod.SettingsStore()
    store.update({"sessdata": "SECRET"})
    mode = _settings_path().stat().st_mode & 0o777
    assert mode == 0o600


def test_permission_failure_does_not_block_save(isolated_paths, monkeypatch, caplog):
    """权限收紧失败只记录警告，临时文件替换和配置内容仍然完成。"""
    def boom(path):
        raise OSError("permission denied")

    monkeypatch.setattr(config_mod, "_restrict_private_file", boom)
    store = config_mod.SettingsStore()
    store.update({"record_gifts": True})
    assert json.loads(_settings_path().read_text(encoding="utf-8"))["record_gifts"] is True
