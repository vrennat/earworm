"""`earworm run` — drain one pending topic through the generation pipeline.

The pipeline shape lives in `pipeline.py` (research -> review -> script ->
script-review -> revise, each an API/local pass). This module is pure
orchestration: pick a topic, build the run context, drive the active stages
through the bounded backend, atomically expose the
finished script to the renderer, and record status in the queue db.
"""
from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
import uuid
from datetime import date
from pathlib import Path
from typing import Optional

from . import autogen, db, llm, pipeline
from .config import paths, pipeline_config


def slugify(text: str, maxlen: int = 60) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    text = re.sub(r"[\s_-]+", "-", text)
    return text[:maxlen].strip("-") or "topic"


def _carry_budget(source: Path, target: Path) -> None:
    """Carry prior commitments into the next ledger before dispatch."""
    target.parent.mkdir(parents=True, exist_ok=True)
    llm._ledger_append(target, {
        "type": "settle", "stage": "slot_carry", "attempt_id": uuid.uuid4().hex,
        "source_run": source.parent.name, "budget_charge_usd": llm._committed(llm._events(source)),
    })


def run_slot(*, lesson: bool, model: str | None, stage_for_render: bool) -> dict:
    """Run one scheduled topic, with at most one editorial replacement."""
    cfg = pipeline.PipelineConfig.from_toml(pipeline_config())
    db.init()
    topic_id = autogen.next_lesson_id(model=model) if lesson else None
    row = db.claim_next_pending(topic_id=topic_id)
    if row is None:
        raise RuntimeError("no pending topics")
    run_id = _run_id(row)
    try:
        return _run_claimed(row, run_id, cfg, model, stage_for_render)
    except pipeline.StageError as exc:
        if exc.stage != "review" or not isinstance(exc.cause, pipeline.EditorialRejection):
            raise
        print(f"Rejected topic #{row['id']}: {exc.cause}", flush=True)

    ledger = paths().runs / run_id / "usage.jsonl"
    replacement = db.claim_next_pending(prefer_lesson=lesson)
    if replacement is None:
        # Discovery itself must fit in what remains. Its ledger then includes
        # both charges, so carry only that ledger into the replacement.
        discovery = autogen.discovery_ledger()
        _carry_budget(ledger, discovery)
        if not autogen.generate(count=1, model=model, lesson=lesson, ledger_path=discovery):
            raise RuntimeError("no pending topics")
        ledger = discovery
        replacement = db.claim_next_pending(prefer_lesson=lesson)
        if replacement is None:
            raise RuntimeError("no pending topics")
    print(f"Replacement #{replacement['id']}: {replacement['topic']}", flush=True)
    return _run_claimed(replacement, _run_id(replacement), cfg, model, stage_for_render, carry_from=ledger)


def run_one(topic_id: Optional[int] = None, *, model: Optional[str] = None,
            stage_for_render: bool = True) -> dict:
    """Process one topic. If topic_id is None, take the oldest pending item.

    `model` is the CLI --model override: when set it forces the primary model for
    every stage (per-stage config still supplies fallbacks). When None, each stage
    uses its configured model or the pipeline default.
    """
    cfg = pipeline.PipelineConfig.from_toml(pipeline_config())
    db.init()
    if topic_id is not None:
        row = db.get_topic(topic_id)
        if row is None:
            raise RuntimeError(f"topic {topic_id} not found")
        if row["status"] not in ("pending", "failed"):
            raise RuntimeError(f"topic {row['id']} is '{row['status']}', not runnable")
    else:
        row = db.claim_next_pending()
        if row is None:
            raise RuntimeError("no pending topics")

    run_id = _run_id(row)
    if topic_id is not None and not db.claim_topic(topic_id):
        raise RuntimeError(f"topic {topic_id} was claimed by a concurrent run")
    return _run_claimed(row, run_id, cfg, model, stage_for_render)


def _run_id(row: sqlite3.Row) -> str:
    tid = int(row["id"])
    suffix = f"-{tid:04d}-{slugify(row['topic'])}"
    # A failed evening slot may be retried on another day. Keep its identity,
    # stage artifacts and usage ledger together, including previously spent budget.
    prior = row["run_id"] or ""
    valid_prior = re.fullmatch(r"\d{4}-\d{2}-\d{2}" + re.escape(suffix), prior)
    if row["status"] == "failed":
        if not valid_prior:
            raise RuntimeError(f"Cannot verify the previous run for failed topic {tid}; inspect its ledger before retrying.")
        if not (paths().runs / prior).is_dir():
            raise RuntimeError(f"Previous run directory missing for failed topic {tid}")
        return date.fromisoformat(prior[:10]).isoformat() + suffix
    # reset-stale requeues a crashed replacement as pending, even across days.
    if valid_prior:
        events = llm._events(paths().runs / prior / "usage.jsonl")
        if any(e.get("stage") == "slot_carry" for e in events):
            return prior
    return date.today().isoformat() + suffix


def _run_claimed(row: sqlite3.Row, run_id: str, cfg: pipeline.PipelineConfig,
                 model: str | None, stage_for_render: bool, *, carry_from: Path | None = None) -> dict:
    tid = int(row["id"])
    topic = row["topic"]
    p = paths()
    p.ensure_dirs()
    stages = pipeline.active_stages(cfg)
    ctx = pipeline.RunContext(
        root=p.root,
        prompts=p.prompts,
        runs=p.runs,
        inbox_scripts=p.inbox_scripts,
        run_id=run_id,
        topic=topic,
        date=run_id[:10],
        # The script prompt only folds in a review when the review pass is active.
        review_enabled=any(s.name == "review" for s in stages),
    )
    ctx.run_dir.mkdir(parents=True, exist_ok=True)

    try:
        if carry_from is not None:
            _carry_budget(carry_from, ctx.ledger_path)
        # Only expose a retryable run_id once the carry is durable.
        db.mark_running(tid, run_id)
        carry_from = None
        for stage in stages:
            # skip_if_exists stages resume from a prior partial run; script + revise
            # always re-run so a re-queued topic gets a fresh script.
            if not pipeline.can_resume(stage, ctx, cfg, model):
                pipeline.run_stage(stage, ctx, cfg, cli_model=model)
            if stage.name == "review":
                pipeline.screen_editorial_commission(ctx, cfg, model)

        # Atomically expose the finished (revised) script to the watcher. os.replace
        # is an atomic rename within the filesystem, so `earworm watch` never sees a
        # half-written or pre-revision file.
        pipeline.require_episode_approval(ctx)
        pipeline.validate_script(ctx.staged_script.read_text(), ctx)
        if stage_for_render:
            os.replace(ctx.staged_script, ctx.script_path)
    except Exception as exc:  # noqa: BLE001 - record failure, re-raise for CLI
        # A requeued row may still point to an older ledger without this carry.
        db.mark_failed(tid, f"{type(exc).__name__}: {exc}", clear_run_id=carry_from is not None)
        raise

    final_script = ctx.script_path if stage_for_render else ctx.staged_script
    db.mark_done(tid, str(ctx.report_path), str(final_script))
    return {
        "topic_id": tid,
        "topic": topic,
        "run_id": run_id,
        "report_path": str(ctx.report_path),
        "script_path": str(final_script),
        "usage_path": str(ctx.ledger_path),
        "staged_for_render": stage_for_render,
    }
