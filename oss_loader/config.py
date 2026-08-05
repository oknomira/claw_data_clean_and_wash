"""Loader configuration: endpoint/bucket/credentials + local paths.

Precedence for credentials: explicit value > env var (TOS_AK / TOS_SK /
TOS_ENDPOINT / TOS_BUCKET / TOS_REGION) > config file (~/.oss_loader/config,
created by the ``config`` command) > defaults.

The config file holds secrets; it is created with 0600 permissions and is
never written into the repository.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

CONFIG_FILE = Path.home() / ".oss_loader" / "config"
DEFAULT_ENDPOINT = "tos-cn-shanghai.volces.com"
DEFAULT_REGION = "cn-shanghai"
DEFAULT_BUCKET = "prod-chat-api-log"


class LoaderConfig(BaseModel):
    endpoint: str = DEFAULT_ENDPOINT
    region: str = DEFAULT_REGION
    bucket: str = DEFAULT_BUCKET
    ak: str = ""
    sk: str = ""
    # Local layout used by sync/archive (phase-august pipeline design).
    download_dir: Path = Field(default_factory=lambda: Path.cwd() / "download")
    merged_dir: Path = Field(default_factory=lambda: Path.cwd() / "merged")
    archive_dir: Path = Field(default_factory=lambda: Path.cwd() / "archive")
    samples_dir: Path = Field(default_factory=lambda: Path.cwd() / "samples")
    work_dir: Path = Field(default_factory=lambda: Path.cwd() / "work")

    def has_credentials(self) -> bool:
        return bool(self.ak and self.sk)

    def save(self, path: Path = CONFIG_FILE) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.model_dump(mode="json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.chmod(path, 0o600)

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> "LoaderConfig":
        data: dict[str, Any] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                data = {}
        return cls.from_data(data)

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> "LoaderConfig":
        """Merge config-file values with env overrides (env wins)."""
        merged = dict(data)
        env_map = {
            "endpoint": "TOS_ENDPOINT",
            "region": "TOS_REGION",
            "bucket": "TOS_BUCKET",
            "ak": "TOS_AK",
            "sk": "TOS_SK",
        }
        for field, env_name in env_map.items():
            value = os.getenv(env_name)
            if value:
                merged[field] = value
        return cls(**merged)
