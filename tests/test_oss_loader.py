"""Unit tests for the oss_loader package (pure logic; no network)."""

import json
from pathlib import Path

import pytest

from oss_loader.client import TosClient, _human_size
from oss_loader.cli import _parse_url
from oss_loader.config import LoaderConfig


def _config(**overrides) -> LoaderConfig:
    defaults = {
        "endpoint": "tos-cn-shanghai.volces.com",
        "region": "cn-shanghai",
        "bucket": "prod-chat-api-log",
        "ak": "ak-test",
        "sk": "sk-test",
    }
    defaults.update(overrides)
    return LoaderConfig(**defaults)


# ── _human_size ──────────────────────────────────────────────────────


class TestHumanSize:
    @pytest.mark.parametrize(
        ("n", "expected"),
        [
            (0, "0B"),
            (512, "512B"),
            (1023, "1023B"),
            (1024, "1.0KB"),
            (585795, "572.1KB"),
            (1024 * 1024, "1.0MB"),
            (1024 * 1024 * 1024, "1.0GB"),
        ],
    )
    def test_format(self, n: int, expected: str):
        assert _human_size(n) == expected


# ── _parse_url ───────────────────────────────────────────────────────


class TestParseUrl:
    def test_empty_defaults_to_data_root(self):
        cfg = _config()
        assert _parse_url(cfg, "") == "maas-api-llm/chat-api-log/"

    def test_relative_path(self):
        cfg = _config()
        assert _parse_url(cfg, "20260804") == "maas-api-llm/chat-api-log/20260804/"
        assert _parse_url(cfg, "20260804/abc/") == "maas-api-llm/chat-api-log/20260804/abc/"

    def test_bucket_prefixed(self):
        cfg = _config()
        url = "prod-chat-api-log/maas-api-llm/chat-api-log/20260804/"
        assert _parse_url(cfg, url) == "maas-api-llm/chat-api-log/20260804/"

    def test_tos_url_scheme(self):
        cfg = _config()
        url = "tos://prod-chat-api-log/maas-api-llm/chat-api-log/20260804/"
        assert _parse_url(cfg, url) == "maas-api-llm/chat-api-log/20260804/"

    def test_object_key_no_trailing_slash(self):
        """cat 命令对单对象 key 需要去尾斜杠。"""
        cfg = _config()
        url = "20260804/abc/x.json"
        parsed = _parse_url(cfg, url)
        assert parsed.endswith("/")
        assert parsed.rstrip("/") == "maas-api-llm/chat-api-log/20260804/abc/x.json"


# ── config ───────────────────────────────────────────────────────────


class TestConfig:
    def test_save_load_roundtrip(self, tmp_path: Path):
        path = tmp_path / "config"
        cfg = _config(ak="ak1", sk="sk1")
        cfg.save(path)
        loaded = LoaderConfig.load(path)
        assert loaded.ak == "ak1"
        assert loaded.sk == "sk1"
        assert loaded.bucket == "prod-chat-api-log"
        assert (path.stat().st_mode & 0o777) == 0o600

    def test_env_overrides_config_file(self, tmp_path: Path, monkeypatch):
        path = tmp_path / "config"
        _config(ak="file-ak", sk="file-sk").save(path)
        monkeypatch.setenv("TOS_AK", "env-ak")
        monkeypatch.setenv("TOS_SK", "env-sk")
        loaded = LoaderConfig.load(path)
        assert loaded.ak == "env-ak"
        assert loaded.sk == "env-sk"

    def test_missing_file_uses_defaults(self, tmp_path: Path):
        loaded = LoaderConfig.load(tmp_path / "nope")
        assert loaded.endpoint == "tos-cn-shanghai.volces.com"
        assert not loaded.has_credentials()


# ── client listing (mocked SDK) ──────────────────────────────────────


class _FakeObject:
    def __init__(self, key: str, size: int = 10):
        self.key = key
        self.size = size
        self.last_modified = None


class _FakePrefix:
    def __init__(self, prefix: str):
        self.prefix = prefix


class _FakeListResp:
    def __init__(self, contents, prefixes, truncated, next_token=None):
        self.contents = contents
        self.common_prefixes = [_FakePrefix(p) for p in prefixes]
        self.is_truncated = truncated
        self.next_continuation_token = next_token


class TestTosClientList:
    def test_list_with_delimiter(self, monkeypatch):
        client = TosClient(_config())

        def fake_list_objects_type2(**params):
            assert params["bucket"] == "prod-chat-api-log"
            assert params["prefix"] == "maas-api-llm/chat-api-log/20260804/"
            assert params["delimiter"] == "/"
            return _FakeListResp(
                contents=[],
                prefixes=["maas-api-llm/chat-api-log/20260804/abc/"],
                truncated=False,
            )

        monkeypatch.setattr(client._client, "list_objects_type2", fake_list_objects_type2)
        objects, prefixes = client.list_objects(
            "maas-api-llm/chat-api-log/20260804/", delimiter="/"
        )
        assert objects == []
        assert prefixes == ["maas-api-llm/chat-api-log/20260804/abc/"]

    def test_list_paginates(self, monkeypatch):
        client = TosClient(_config())
        calls = {"n": 0}

        def fake_list_objects_type2(**params):
            calls["n"] += 1
            if calls["n"] == 1:
                return _FakeListResp(
                    contents=[_FakeObject(f"k{i}") for i in range(2)],
                    prefixes=[],
                    truncated=True,
                    next_token="tok2",
                )
            assert params.get("continuation_token") == "tok2"
            return _FakeListResp(contents=[_FakeObject("k2")], prefixes=[], truncated=False)

        monkeypatch.setattr(client._client, "list_objects_type2", fake_list_objects_type2)
        objects, _ = client.list_objects("prefix/")
        assert [o.key for o in objects] == ["k0", "k1", "k2"]
        assert calls["n"] == 2
