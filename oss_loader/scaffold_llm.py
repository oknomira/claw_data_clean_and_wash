"""Automated scaffold discovery pipeline (LLM proposes, code applies).

Input: a probe report (work/reports/scaffold_probe_<date>.json) whose
unknown_templates are candidate template heads. The LLM reviews each
candidate and proposes new scaffold entries. Merging is STRICTLY
additive: proposals are validated and appended to the extra table
(work/scaffolds_extra.json); source SCAFFOLDS and existing entries are
never modified or removed — the LLM cannot edit the table directly, it
only proposes.

LLM access: OpenAI-compatible /chat/completions endpoint from the
DEDICATED scaffold-LLM config (scaffold_llm_baseurl / scaffold_llm_model
/ scaffold_llm_api_key; env SCAFFOLD_LLM_ENDPOINT / SCAFFOLD_LLM_MODEL_ID
/ SCAFFOLD_LLM_API_KEY) — deliberately separate from the main pipeline's
LLM (round-feedback etc.).
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import httpx

from oss_loader.config import LoaderConfig
from oss_loader.scaffold import EXTRA_SCAFFOLDS_FILE, SCAFFOLDS

logger = logging.getLogger(__name__)

REVIEW_PROMPT = """你是数据脚手架分类器。以下候选是 API 日志的 system prompt 模板头部（来自脚手架探查报告）。
判断每个候选是否属于 coding-agent 脚手架（如 OpenClaw / opencode / Claude Code / Trae / Hermes Agent 等 agent 框架的系统模板）：

- 属于脚手架 → 提议新增条目：name（简短品牌名）+ patterns（1-3 个锚定短语，必须能在模板头部命中；短词必须用完整句式锚定，如 "operating inside pi" 而非 "pi"）
- 不属于（业务 prompt、系统注入片段、hook 上下文、通用助手模板）→ 不提议

规则（必须遵守）：
1. 只增不删：不要提及或修改已有条目
2. 不确定的一律不提议——误判会把非 agent 数据标成 agent，污染下游训练
3. 输出严格 JSON（无其他文字）：{{"proposals": [{{"name": "...", "patterns": ["..."], "reason": "..."}}]}}

已知脚手架（不要重复提议）：{known}
候选模板头部：
{unknowns}
"""

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{1,40}$")
MIN_PATTERN_LEN = 8


def _parse_proposals(text: str) -> list[dict]:
    """Extract the proposals JSON from a model response (tolerant)."""
    text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # tolerate ```json ... ``` fences or trailing prose
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise ValueError("no JSON object in response")
        data = json.loads(match.group(0))
    proposals = data.get("proposals", []) if isinstance(data, dict) else []
    return [p for p in proposals if isinstance(p, dict)]


def review_candidates(config: LoaderConfig, unknowns: dict[str, int], timeout: float = 120.0) -> list[dict]:
    """Ask the LLM to classify unknown template heads; returns proposals.

    Uses the dedicated scaffold LLM config. Raises on transport/parse
    failure (the daemon logs and moves on — the probe report stays for
    the human/skill path).
    """
    if not (config.scaffold_llm_baseurl and config.scaffold_llm_model):
        raise ValueError("scaffold LLM not configured (SCAFFOLD_LLM_ENDPOINT/SCAFFOLD_LLM_MODEL_ID)")
    known_names = ", ".join(name for name, _ in SCAFFOLDS)
    unknowns_text = "\n".join(f"- ({count}×) {head}" for head, count in unknowns.items())
    messages = [
        {
            "role": "system",
            "content": "You are a precise data-classification assistant. Always answer with the requested JSON only.",
        },
        {"role": "user", "content": REVIEW_PROMPT.format(known=known_names, unknowns=unknowns_text)},
    ]
    payload = {
        "model": config.scaffold_llm_model,
        "messages": messages,
        "temperature": 0,
    }
    headers = {"Authorization": f"Bearer {config.scaffold_llm_api_key}"} if config.scaffold_llm_api_key else {}
    resp = httpx.post(
        f"{config.scaffold_llm_baseurl.rstrip('/')}/chat/completions",
        json=payload,
        headers=headers,
        timeout=timeout,
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    return _parse_proposals(content)


def _validate_proposal(proposal: dict) -> tuple[dict | None, str]:
    """Validate one proposal; returns (entry, error) — error means reject."""
    name = str(proposal.get("name") or "").strip()
    patterns = [str(p).strip() for p in proposal.get("patterns", []) if str(p).strip()]
    if not NAME_RE.match(name):
        return None, f"name {name!r} invalid"
    if not patterns:
        return None, f"{name}: no patterns"
    if any(len(p) < MIN_PATTERN_LEN for p in patterns):
        return None, f"{name}: pattern too short (<{MIN_PATTERN_LEN} chars)"
    return {"name": name, "patterns": patterns}, ""


def merge_proposals(config: LoaderConfig, proposals: list[dict]) -> dict:
    """Strictly additive merge into the extra table.

    Returns a report {added, skipped, rejected, existing}. Never touches
    source SCAFFOLDS or previously accepted entries.
    """
    extra_path = Path(config.work_dir) / EXTRA_SCAFFOLDS_FILE
    # The extra table holds ONLY LLM-added entries; source SCAFFOLDS names
    # participate in dedup but are never serialized here.
    extra_entries: dict[str, tuple[str, ...]] = {}
    if extra_path.exists():
        try:
            data = json.loads(extra_path.read_text(encoding="utf-8"))
            for item in data.get("scaffolds", []):
                extra_entries[str(item.get("name", ""))] = tuple(item.get("patterns", []))
        except (json.JSONDecodeError, OSError):
            logger.warning("merge: unreadable extra table %s, starting fresh", extra_path)
            extra_entries = {}
    source_names = {name for name, _ in SCAFFOLDS}

    added, skipped, rejected = [], [], []
    for proposal in proposals:
        entry, error = _validate_proposal(proposal)
        if entry is None:
            rejected.append({"name": str(proposal.get("name", "?")), "reason": error})
            continue
        name = entry["name"]
        if name in extra_entries or name in source_names:
            skipped.append({"name": name, "reason": "already in table"})
            continue
        extra_entries[name] = tuple(entry["patterns"])
        added.append(entry)

    if added:
        extra_path.parent.mkdir(parents=True, exist_ok=True)
        table = {"scaffolds": [{"name": n, "patterns": list(p)} for n, p in extra_entries.items()]}
        # write-then-rename: never leave a half-written table behind
        tmp = extra_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(table, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(extra_path)
        logger.info("merge: +%d added (%s), %d skipped, %d rejected → %s",
                    len(added), ", ".join(e["name"] for e in added), len(skipped), len(rejected), extra_path)
    return {"added": added, "skipped": skipped, "rejected": rejected}


def run_pipeline(config: LoaderConfig, report_path: Path) -> dict:
    """Full automated discovery: probe report → LLM review → additive merge.

    Returns the merge report (daemon logs it; the probe report remains
    the audit trail).
    """
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    unknowns = report.get("probe", {}).get("unknown_templates", {})
    if not unknowns:
        logger.info("pipeline: no unknown templates to review")
        return {"added": [], "skipped": [], "rejected": []}
    proposals = review_candidates(config, unknowns)
    logger.info("pipeline: LLM proposed %d scaffold candidates", len(proposals))
    return merge_proposals(config, proposals)
