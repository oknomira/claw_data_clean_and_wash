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
    # TOS download bandwidth budget (KB/s), by Beijing time of day —
    # mirrors the rsync bwlimit scheme; 0 = unlimited. Defaults to a
    # generous 100 MB/s ceiling (effectively unlimited on current links);
    # deployments tune down per environment via config or env overrides
    # OSS_DOWNLOAD_BWLIMIT_DAY / OSS_DOWNLOAD_BWLIMIT_NIGHT.
    download_bwlimit_day_kbps: int = 102400   # ≈ 100 MB/s ceiling
    download_bwlimit_night_kbps: int = 102400  # ≈ 100 MB/s ceiling
    # LLM access for automated pipelines. The scaffold-discovery LLM is
    # SEPARATE from the main pipeline's LLM (round-feedback etc. use
    # LLM_ENDPOINT/LLM_MODEL_ID/LLM_API_KEY per CLAUDE.md): scaffold
    # classification has its own endpoint/model/key so the two never
    # share a model.
    scaffold_llm_baseurl: str = ""
    scaffold_llm_model: str = ""
    scaffold_llm_api_key: str = ""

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
            "scaffold_llm_baseurl": "SCAFFOLD_LLM_ENDPOINT",
            "scaffold_llm_model": "SCAFFOLD_LLM_MODEL_ID",
            "scaffold_llm_api_key": "SCAFFOLD_LLM_API_KEY",
            "download_bwlimit_day_kbps": "OSS_DOWNLOAD_BWLIMIT_DAY",
            "download_bwlimit_night_kbps": "OSS_DOWNLOAD_BWLIMIT_NIGHT",
        }
        for field, env_name in env_map.items():
            value = os.getenv(env_name)
            if value:
                merged[field] = value
        return cls(**merged)
