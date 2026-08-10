"""Scaffold detection from system prompts + probe tooling.

Scaffold = the coding-agent framework that produced a session (OpenClaw,
opencode, pi, Trae, Claude Code, ...). The raw snapshots have NO structured
scaffold field (probe 2026-08-06, docs/phase_august/data_probe.md); the
name must be detected from the system prompt's template head.

The scaffold table is data, not code: `oss-loader probe` scans raw
snapshots for known scaffolds and surfaces unknown template heads, so a
human or an LLM-assisted agent (see .claude/skills/scaffold-probe) can
extend SCAFFOLDS and re-verify.
"""
from __future__ import annotations

import json
import logging
import random
from collections import Counter
from pathlib import Path

logger = logging.getLogger(__name__)

# System prompt characters scanned for a scaffold match. Scaffold names
# sit at the top of the template ("You are ... inside OpenClaw"); matching
# the whole prompt would invite false positives from tool descriptions.
HEAD_CHARS = 600

# (scaffold name, head patterns) — first match wins, table order matters:
# anchored template phrases before bare brand names. Short generic words
# (e.g. "pi") must be anchored to their full phrase, never matched alone.
# Variants of a template that drift from the brand name (e.g. Claude Code
# skill/agent-list injections) belong to the same scaffold's patterns.
SCAFFOLDS: list[tuple[str, tuple[str, ...]]] = [
    ("OpenClaw", ("You are a personal assistant running inside OpenClaw",)),
    ("opencode", ("You are opencode",)),
    ("pi", ("operating inside pi",)),
    ("Trae", ("in the Trae IDE",)),
    ("Hermes Agent", ("You are Hermes Agent", "# Hermes Agent Persona")),
    (
        "Claude Code",
        (
            "Claude Code",
            "Available agent types for the Agent tool",
            "The following skills are available for use with the Skill tool",
        ),
    ),
    # Brand names are anchored to their observed template phrases (N4,
    # review round-3): a bare "Codex"/"Copilot" inside the prompt head must
    # not claim the session. Cursor has no observed template yet (0/3000
    # sampled) — add an anchored phrase via the scaffold-probe skill when
    # one shows up.
    ("Codex", ("You are Codex", "running in the Codex CLI")),
    ("Copilot", ("You are the GitHub Copilot CLI",)),
]

# How many distinct unknown template heads `probe` reports (the rest are
# lumped into an "(other templates)" bucket).
UNKNOWN_REPORT = 15

# Extra scaffold entries merged by the automated LLM pipeline (scaffold_llm).
# The LLM proposes, code applies — STRICTLY additive: this file is appended
# to only, never edited in place by the pipeline; source SCAFFOLDS is never
# modified. Path relative to work_dir.
EXTRA_SCAFFOLDS_FILE = "scaffolds_extra.json"

# (mtime, entries) cache: detect_scaffold runs per session (~36k/full
# rebuild); re-reading+parsing the extra table every call is wasteful.
# Invalidated by file mtime (the LLM merge rewrites the file).
_extra_cache: tuple[float, list[tuple[str, tuple[str, ...]]]] | None = None


def load_extra_scaffolds(work_dir: Path) -> list[tuple[str, tuple[str, ...]]]:
    """Read the additive extra-scaffold table (empty when absent), cached
    by file mtime."""
    global _extra_cache
    path = Path(work_dir) / EXTRA_SCAFFOLDS_FILE
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    if _extra_cache is not None and _extra_cache[0] == mtime:
        return _extra_cache[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        _extra_cache = (mtime, [])
        return []
    entries = []
    for item in data.get("scaffolds", []):
        name = item.get("name", "")
        patterns = tuple(p for p in item.get("patterns", []) if isinstance(p, str) and p)
        if name and patterns:
            entries.append((name, patterns))
    _extra_cache = (mtime, entries)
    return entries


def _all_scaffolds(work_dir: Path | None) -> list[tuple[str, tuple[str, ...]]]:
    """Source table + additive extra table (extra wins on name conflict)."""
    table = list(SCAFFOLDS)
    if work_dir is not None:
        table.extend(load_extra_scaffolds(work_dir))
    return table


def detect_scaffold(system_prompt: str, work_dir: Path | None = None) -> str:
    """Match the system prompt's template head to a known scaffold name.

    Returns "" when the prompt is empty or no scaffold is recognized
    (domain falls back to GeneralAgent-if-tools / single-multi turn;
    see to_unisound_record). When work_dir is given, the additive extra
    table (LLM pipeline output) is consulted too.
    """
    if not system_prompt:
        return ""
    head = system_prompt[:HEAD_CHARS]
    for name, patterns in _all_scaffolds(work_dir):
        for pattern in patterns:
            if pattern in head:
                return name
    return ""


# Anthropic requests may prefix request_param.system with an HTTP-header
# injection block that is NOT prompt content (verified 2026-08-06):
#   {"type": "text", "text": "x-anthropic-billing-header: cc_version=...; cc_entrypoint=...;"}
# It must not leak into system_prompt.
BILLING_HEADER_PREFIX = "x-anthropic-billing-header:"


def extract_system_prompt(request_param: dict) -> str:
    """System prompt from messages (system/developer), falling back to
    request_param.system.

    ~15% of snapshots carry the system prompt only in request_param.system
    (review round-3 N6): messages has no system/developer message, so the
    old parse_snapshot left system_prompt empty (~1/3 of merged records).
    request_param.system is either a plain string or an Anthropic
    text-block list; billing-header injection blocks are skipped.
    """
    for msg in request_param.get("messages") or []:
        if msg.get("role") in ("system", "developer"):
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            return ""
    sys_field = request_param.get("system")
    if isinstance(sys_field, str):
        return sys_field
    if isinstance(sys_field, list):
        parts = []
        for part in sys_field:
            if not isinstance(part, dict) or part.get("type") != "text":
                continue
            text = part.get("text") or ""
            if text.startswith(BILLING_HEADER_PREFIX):
                continue
            parts.append(text)
        return "".join(parts)
    return ""


def probe_scaffolds(raw_dir: Path, *, sample_size: int = 500, seed: int = 42) -> dict:
    """Scan raw snapshots: known scaffold distribution + unknown templates.

    Returns:
      sampled          — snapshots examined
      known            — {scaffold name: count}
      unknown_templates — {first line of template head: count} (top N,
                          then an "(other templates)" bucket)
      system_gap        — snapshots whose system prompt lives only in
                          request_param.system, not in messages (probe:
                          parse_snapshot does not read that field yet)

    Unknown template heads are the candidates a human/LLM classifies as
    new scaffolds (extend SCAFFOLDS, then re-run this probe).
    """
    files = sorted(raw_dir.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"no snapshots in {raw_dir}")
    rng = random.Random(seed)
    selected = rng.sample(files, min(sample_size, len(files)))

    known: Counter = Counter()
    unknown: Counter = Counter()
    system_gap = 0
    for path in selected:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        rp = payload.get("request_param") or {}
        messages = rp.get("messages") or []
        has_msg_system = any(
            m.get("role") in ("system", "developer") for m in messages
        )
        if not has_msg_system and rp.get("system"):
            system_gap += 1
        sys_text = extract_system_prompt(rp)
        if not sys_text:
            unknown["(no system prompt)"] += 1
            continue
        scaffold = detect_scaffold(sys_text)
        if scaffold:
            known[scaffold] += 1
        else:
            head_line = sys_text.splitlines()[0][:80] or sys_text[:80]
            unknown[head_line] += 1

    return _summarize_probe(selected, known, unknown, system_gap)


def _summarize_probe(
    selected: list, known: Counter, unknown: Counter, system_gap: int
) -> dict:
    unknown_items = unknown.most_common(UNKNOWN_REPORT)
    other_count = len(unknown) - len(unknown_items)
    if other_count > 0:
        unknown_items.append((f"(other {other_count} templates)", other_count))
    return {
        "sampled": len(selected),
        "known": dict(known.most_common()),
        "unknown_templates": dict(unknown_items),
        "system_gap": system_gap,
    }


def probe_merged(merged_path: Path, *, sample_size: int = 500, seed: int = 42) -> dict:
    """Probe scaffold templates from a merged JSONL's system_prompt field.

    The full merge archives the raw snapshots away, so probing
    download/<date>/ afterwards samples an incomplete day (review finding
    F2). The merged file holds the same system prompts and is complete —
    this is the daemon's probe source.
    """
    if not merged_path.exists():
        raise FileNotFoundError(f"no merged file: {merged_path}")
    with open(merged_path, encoding="utf-8") as f:
        lines = f.readlines()
    rng = random.Random(seed)
    selected = rng.sample(lines, min(sample_size, len(lines)))

    known: Counter = Counter()
    unknown: Counter = Counter()
    for line in selected:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        sys_text = record.get("system_prompt") or ""
        if not sys_text:
            unknown["(no system prompt)"] += 1
            continue
        scaffold = detect_scaffold(sys_text)
        if scaffold:
            known[scaffold] += 1
        else:
            head_line = sys_text.splitlines()[0][:80] or sys_text[:80]
            unknown[head_line] += 1
    return _summarize_probe(selected, known, unknown, 0)
