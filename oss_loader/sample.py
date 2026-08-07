"""Per-model sampling for human review.

Full-day merged output is far too large to review manually (2.78GB /
34,683 sessions per day). This picks, per model, the N sessions whose
dialog-turn count is closest to that model's median — the most
representative format specimens — and stores them individually so a human
can eyeball the schema.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from pathlib import Path

from oss_loader.config import LoaderConfig

logger = logging.getLogger(__name__)


def sample_day(
    config: LoaderConfig,
    date_str: str,
    *,
    per_model: int = 2,
) -> dict[str, int]:
    """Write per-model samples from merged/<date>.jsonl into samples/<date>/.

    First pass records (line number, turn count) per model; the median
    turn count selects the representatives; a second pass fetches the
    chosen lines and writes one file per sample plus a manifest.
    """
    merged_path = config.merged_dir / f"{date_str}.jsonl"
    if not merged_path.exists():
        raise FileNotFoundError(f"no merged file: {merged_path}")

    # ── pass 1: per-model (line, turns) index ──
    # Chosen is now a dict {effort: answer key} (format v260807); group by
    # the bare model name (answer key "Model@effort") so each model is
    # sampled as one population.
    index: dict[str, list[tuple[int, int]]] = defaultdict(list)
    with open(merged_path, encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            record = json.loads(line)
            chosen = record.get("Chosen") or {}
            if isinstance(chosen, dict) and chosen:
                answer_key = next(iter(chosen.values()))
            else:
                answer_key = str(chosen)
            model_key = str(answer_key).split("@")[0] or "unknown"
            index[model_key].append(
                (line_number, len(record.get("dialog") or []))
            )

    # ── pick representatives: median-length + one longer sample ──
    # A pure median pick yields only single-turn requests for models whose
    # sessions are mostly short (kimi-k3 median = 1 turn), which hides any
    # real interaction structure. So the 2nd sample is drawn near p75.
    # The p75 percentile must be read from the turn-count-sorted list
    # (by_turns); indexing the distance-sorted list picked an arbitrary
    # near-median element instead (F8, review round-3).
    chosen: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for model, entries in index.items():
        by_turns = sorted(entries, key=lambda e: e[1])
        n = len(by_turns)
        median_turns = by_turns[n // 2][1]
        ordered = sorted(by_turns, key=lambda e: (abs(e[1] - median_turns), e[1]))
        for line_number, turns in ordered[: max(1, per_model - 1)]:
            chosen[model].append((line_number, turns, median_turns))
        if per_model > 1 and n > 1:
            p75 = by_turns[-1][1] if n < 4 else by_turns[min(n - 1, int(n * 0.75))][1]
            # avoid picking the same sample twice when n is tiny
            candidates = [e for e in entries if e not in {tuple(x[:2]) for x in chosen[model]}]
            if candidates:
                line_number, turns = min(candidates, key=lambda e: abs(e[1] - p75))
                chosen[model].append((line_number, turns, median_turns))

    # ── pass 2: fetch chosen lines and write samples ──
    samples_dir = config.samples_dir / date_str
    samples_dir.mkdir(parents=True, exist_ok=True)
    wanted = {line for model in chosen.values() for line, _, _ in model}
    records_by_line: dict[int, dict] = {}
    with open(merged_path, encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            if line_number in wanted:
                records_by_line[line_number] = json.loads(line)

    manifest: dict = {"date": date_str, "per_model": per_model, "samples": []}
    for model in sorted(chosen):
        for n, (line_number, turns, median) in enumerate(
            sorted(chosen[model]), start=1
        ):
            record = records_by_line[line_number]
            filename = f"{_safe_model_name(model)}-{n}.json"
            (samples_dir / filename).write_text(
                json.dumps(record, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            manifest["samples"].append(
                {
                    "model": model,
                    "file": filename,
                    "id": record.get("id"),
                    "turns": turns,
                    "median_turns": median,
                    "source_line": line_number,
                }
            )
    (samples_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # Stale samples: models whose sessions no longer exist in the current
    # merged output (e.g. failed-only chains now correctly skipped, review
    # 2026-08-07) would otherwise linger forever — sample_day only ever
    # wrote selected files, never cleaned up.
    manifest_files = {s["file"] for s in manifest["samples"]}
    for old in samples_dir.glob("*.json"):
        if old.name != "manifest.json" and old.name not in manifest_files:
            logger.info("sample_day: removing stale sample %s", old.name)
            old.unlink()
    logger.info("sample_day: wrote %s samples to %s", len(manifest["samples"]), samples_dir)
    return {"date": date_str, "models": len(chosen), "samples": len(manifest["samples"]), "dir": str(samples_dir)}


def _safe_model_name(model: str) -> str:
    return model.replace("/", "_").replace(" ", "_")
