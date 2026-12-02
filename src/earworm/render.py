"""`earworm watch` / `earworm render` — the dumb, deterministic renderer.

For each new inbox/scripts/*.md: synthesize audio, tag it with metadata + show
notes from the script and report, record it in the episodes ledger, and move the
processed script to done/. No LLM. Idempotent on the script body's content hash.

Produces a tagged local mp3; if the feed is configured, also uploads to R2 and
registers the episode with the Worker.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import fcntl
import hashlib
import json
import os
import shutil
import time
import tempfile
from pathlib import Path
from typing import Callable, Optional

from . import db, feed, shownotes, transcript
from .config import paths, show_config, voice_config
from .frontmatter import parse
from .tts import TTSEngine, get_engine


def _synthesize(body: str, engine: TTSEngine, config: dict, title: str = "") -> tuple[bytes, list, dict]:
    """Keep canonical captions separate from the text a voice engine pronounces."""
    started = time.monotonic()
    if hasattr(engine, "render"):
        from .tts import bookends as bookend
        from .tts.base import NarrationRequest, reject_unknown
        from .tts.audio import encode_mp3, mastering_lead_seconds

        delivery = config.get("delivery", {})
        reject_unknown(delivery, {"direction", "seed"}, "delivery")
        bookends = config.get("bookends", {})
        spoken = body
        if bookends.get("announce_title") and title:
            spoken = f"{bookend.title_line(show_config().get('title', 'Earworm'), title)}\n\n---\n\n{body}"
        request = NarrationRequest(
            canonical_text=spoken,
            speech_aliases=config.get("speech_aliases", {}),
            direction=delivery.get("direction"),
            seed=delivery.get("seed"),
        )
        result = engine.render(request)
        pcm, cue_lead = bookend.wrap(result.pcm, result.sample_rate, bookends) if bookends else (result.pcm, 0.0)
        mp3 = encode_mp3(pcm, result.sample_rate,
                         config.get("audio", {}).get("bitrate", "128k"),
                         mastering=config.get("mastering"))
        lead = mastering_lead_seconds(config.get("mastering")) + cue_lead
        segments = [(text, start + lead, end + lead) for text, start, end in result.segments]
        provenance = {"canonical_captions": True, "engine": result.engine,
                      "details": result.provenance, "caption_offset_seconds": lead}
    elif hasattr(engine, "synthesize_with_segments"):
        mp3, segments = engine.synthesize_with_segments(body)
        provenance = {"canonical_captions": False, "engine": engine.name}
    else:
        mp3, segments = engine.synthesize(body), []
        provenance = {"canonical_captions": False, "engine": engine.name}
    provenance["render_seconds"] = round(time.monotonic() - started, 3)
    return mp3, segments, provenance


def render_preview(script_path: Path, output_dir: Path, engine: Optional[TTSEngine] = None) -> dict:
    """Export a complete private episode without moving inputs or registering it."""
    from mutagen.mp3 import MP3

    script_bytes = script_path.read_bytes()
    meta, body = parse(script_bytes.decode("utf-8"))
    if not body.strip():
        raise ValueError("Cannot render an empty script")
    config = voice_config()
    engine = engine or get_engine(config)
    output_dir.mkdir(parents=True, exist_ok=True)
    audio_path = output_dir / "episode.mp3"
    mp3, segments, provenance = _synthesize(body, engine, config, meta.get("title", ""))
    audio_path.write_bytes(mp3)
    duration = MP3(str(audio_path)).info.length
    summary, sources = shownotes.extract(
        Path(meta["report_path"]) if meta.get("report_path") else None,
        description=meta.get("description"),
    )
    _tag(audio_path, title=meta.get("title", script_path.stem), date=meta.get("date", ""),
         notes=shownotes.format_notes(summary, sources), duration_sec=duration)
    if segments:
        (output_dir / "episode.vtt").write_text(transcript.build_vtt(
            segments, canonical=provenance["canonical_captions"]))
    else:
        (output_dir / "episode.vtt").unlink(missing_ok=True)
    result = {
        "status": "preview", "title": meta.get("title", script_path.stem),
        "audio_path": str(audio_path), "script_path": str(script_path),
        "duration_sec": round(duration, 3), "body_words": len(body.split()),
        "script_sha256": hashlib.sha256(script_bytes).hexdigest(),
        "audio_sha256": hashlib.sha256(audio_path.read_bytes()).hexdigest(),
        "published": False, **provenance,
    }
    (output_dir / "render.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def content_hash(body: str) -> str:
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()[:16]


def _tag(mp3_path: Path, *, title: str, date: str, notes: str, duration_sec: float) -> None:
    # mutagen imported lazily so non-render commands (and the watch-policy tests)
    # don't pull the audio stack.
    from mutagen.id3 import COMM, TALB, TCON, TDRC, TIT2, TLEN, TPE1
    from mutagen.mp3 import MP3

    show = show_config()
    audio = MP3(str(mp3_path))
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    tags.setall("TIT2", [TIT2(encoding=3, text=title)])
    tags.setall("TPE1", [TPE1(encoding=3, text=show.get("author", "Earworm"))])
    tags.setall("TALB", [TALB(encoding=3, text=show.get("title", "Earworm"))])
    tags.setall("TCON", [TCON(encoding=3, text="Podcast")])
    if date:
        tags.setall("TDRC", [TDRC(encoding=3, text=date)])
    tags.setall("TLEN", [TLEN(encoding=3, text=str(int(duration_sec * 1000)))])
    if notes:
        tags.setall("COMM", [COMM(encoding=3, lang="eng", desc="", text=notes)])
    audio.save()


@contextmanager
def _publication_lock():
    # Serialize render and publication so retries cannot race a replacement.
    with (paths().episodes / ".publication.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _archive_render(script: Path, report_path: Optional[str], audio: Path) -> None:
    """Finish local publication before removing the watcher's recovery input."""
    p = paths()
    if audio.parent != p.episodes:
        # The ledger selects an immutable replacement. Keep documented local
        # filenames in sync without overwriting the previously selected bytes.
        with tempfile.TemporaryDirectory(dir=p.episodes) as tmp:
            for suffix in (".mp3", ".vtt", ".render.json"):
                source = audio.with_suffix(suffix)
                dest = p.episodes / source.name
                if source.is_file():
                    link = Path(tmp) / dest.name
                    link.symlink_to(os.path.relpath(source, p.episodes))
                    link.replace(dest)
                else:
                    dest.unlink(missing_ok=True)

    if report_path and Path(report_path).is_file():
        dest = p.done_reports / f"{script.stem}.report.md"
        if Path(report_path).resolve() != dest.resolve():
            shutil.copy2(report_path, dest)
    dest = p.done_scripts / script.name
    if script.resolve() != dest.resolve():
        shutil.move(str(script), str(dest))


def render_script_file(
    script_path: Path,
    engine: Optional[TTSEngine] = None,
    publish: bool = True,
    log=print,
    *,
    load_engine: Optional[Callable[[], TTSEngine]] = None,
    force: bool = False,
) -> dict:
    p = paths()
    private_dir = None
    if not publish and script_path.parent.resolve() == p.inbox_scripts.resolve():
        # Claim before waiting for a busy renderer. A crash while waiting must
        # leave this script outside the watcher's public glob.
        private_dir = Path(tempfile.mkdtemp(prefix=".private-", dir=p.inbox_scripts))
        claimed = private_dir / script_path.name
        script_path.rename(claimed)
        script_path = claimed
        log(f"[render] private input staged at {claimed}")
    p.ensure_dirs()
    with _publication_lock():
        if force and publish and script_path.parent.resolve() == p.done_scripts.resolve():
            # The batch starts from the archive. Leave a complete watcher input
            # until local media, report and script archival have all finished.
            inbox_script = p.inbox_scripts / script_path.name
            with tempfile.TemporaryDirectory(dir=p.inbox_scripts) as tmp:
                staged = Path(tmp) / script_path.name
                shutil.copy2(script_path, staged)
                os.link(staged, inbox_script)  # Never replace another queued revision.
            script_path = inbox_script
        result = _render_script_file(script_path, engine, publish, log, load_engine, force)
    if private_dir is not None:
        private_dir.rmdir()
    return result


def _render_script_file(
    script_path: Path, engine: Optional[TTSEngine], publish: bool,
    log: Callable[[str], None], load_engine: Optional[Callable[[], TTSEngine]], force: bool,
) -> dict:
    """Render one script file to a tagged mp3. Returns a result dict.

    Idempotent: a script whose body hash is already in the ledger is skipped and
    its file is moved to done/ without producing a duplicate episode. If `publish`
    is set and the feed is configured, the episode is uploaded + registered;
    publish failures are logged (not raised) and retryable via `earworm publish`.
    """
    p = paths()
    p.ensure_dirs()
    db.init()

    text = script_path.read_text()
    meta, body = parse(text)
    slug = script_path.stem
    title = meta.get("title") or slug
    date = meta.get("date", "")
    report_path = meta.get("report_path")
    feed_name = (meta.get("feed") or feed.DEFAULT_FEED).strip() or feed.DEFAULT_FEED
    chash = content_hash(body)
    audio_path = p.episodes / f"{slug}.mp3"

    # Idempotent on episode identity (the slug), not the body hash. An identical
    # re-drop on the same feed whose audio still exists is skipped. A *changed*
    # re-render — or the same body re-tagged to a different feed — falls through
    # and REPLACES the episode in place (reusing the stable guid -> same R2 key +
    # feed row), so it never produces a duplicate.
    existing = db.get_episode_by_slug(slug)
    if (
        not force and existing
        and existing["content_hash"] == chash
        and existing["feed"] == feed_name
        and existing["audio_path"] and Path(existing["audio_path"]).is_file()
    ):
        if not publish and existing["publish_pending"]:
            db.clear_publish_intent(slug)
        _archive_render(script_path, existing["report_path"], Path(existing["audio_path"]))
        return {"status": "skipped_duplicate", "slug": slug, "title": title, "feed": feed_name}

    config = voice_config()
    if engine is None:
        engine = load_engine() if load_engine else get_engine(config)

    mp3_bytes, segments, provenance = _synthesize(body, engine, config, title)
    if existing:
        # The ledger keeps naming the previous complete bundle until upsert
        # commits. Neither a failed tag nor a killed private replacement can
        # change the bytes a retry reads.
        versions = p.episodes / ".versions"
        versions.mkdir(exist_ok=True)
        audio_path = Path(tempfile.mkdtemp(dir=versions)) / f"{slug}.mp3"
    audio_path.write_bytes(mp3_bytes)

    transcript_path: Optional[Path] = None
    if segments:
        transcript_path = audio_path.with_suffix(".vtt")
        transcript_path.write_text(transcript.build_vtt(segments, canonical=provenance["canonical_captions"]))
    else:
        audio_path.with_suffix(".vtt").unlink(missing_ok=True)
    audio_path.with_suffix(".render.json").write_text(json.dumps(provenance, indent=2) + "\n")

    from mutagen.mp3 import MP3

    duration_sec = MP3(str(audio_path)).info.length
    summary, sources = shownotes.extract(
        Path(report_path) if report_path else None, description=meta.get("description"),
    )
    notes = shownotes.format_notes(summary, sources)
    _tag(audio_path, title=title, date=date, notes=notes, duration_sec=duration_sec)

    configured, reason = feed.is_configured() if publish else (False, "private render")
    guid = db.upsert_episode(
        slug=slug,
        title=title,
        content_hash=chash,
        audio_path=str(audio_path),
        report_path=report_path,
        duration_sec=duration_sec,
        description=notes,
        feed=feed_name,
        publish_pending=publish and (configured or bool(feed.feed_config().get("enabled"))),
    )

    _archive_render(script_path, report_path, audio_path)

    result = {
        "status": "rendered",
        "slug": slug,
        "title": title,
        "feed": feed_name,
        "audio_path": str(audio_path),
        "duration_sec": round(duration_sec, 1),
        "engine": engine.name,
    }

    if publish:
        if not configured:
            log(f"[publish] skipped: {reason}")
        else:
            try:
                ep = db.get_episode(guid)
                audio_url, transcript_url = feed.publish(
                    guid=guid,
                    slug=slug,
                    title=title,
                    description=notes,
                    audio_path=audio_path,
                    duration_sec=duration_sec,
                    transcript_path=transcript_path,
                    pub_date=ep["created_at"] if ep else None,
                    feed=feed_name,
                )
                db.mark_published(guid, audio_url, transcript_url, expected=(chash, feed_name))
                result["audio_url"] = audio_url
                if transcript_url:
                    result["transcript_url"] = transcript_url
                log(f"[publish] {audio_url}" + (f"  + transcript" if transcript_url else ""))
            except Exception as exc:  # noqa: BLE001 - rendered episode is safe; retry later
                log(f"[publish] FAILED (retry with `earworm publish`): {type(exc).__name__}: {exc}")

    return result


def publish_unpublished(log=print, *, pending_only: bool = False) -> int:
    """Backfill: upload + register every episode lacking a published_at. Returns count."""
    db.init()
    with _publication_lock():
        return _publish_unpublished(log, pending_only)


def _publish_unpublished(log, pending_only: bool) -> int:
    rows = db.list_unpublished(pending_only=pending_only)
    if not rows:
        return 0
    ok, reason = feed.is_configured()
    if not ok:
        raise RuntimeError(f"feed not configured: {reason}")
    published = 0
    for r in rows:
        audio_path = Path(r["audio_path"]) if r["audio_path"] else None
        if not audio_path or not audio_path.exists():
            log(f"[publish] skip {r['slug']}: audio file missing")
            continue
        vtt = audio_path.with_suffix(".vtt")
        try:
            guid = r["guid"] or r["content_hash"]
            db.get_episode(guid)  # Reject ambiguous legacy GUIDs before upload.
            audio_url, transcript_url = feed.publish(
                guid=guid,
                slug=r["slug"],
                title=r["title"] or r["slug"],
                description=r["description"] or "",
                audio_path=audio_path,
                duration_sec=r["duration_sec"] or 0.0,
                transcript_path=vtt if vtt.exists() else None,
                pub_date=r["created_at"],
                feed=r["feed"] or feed.DEFAULT_FEED,
            )
            db.mark_published(guid, audio_url, transcript_url, expected=(r["content_hash"], r["feed"]))
            published += 1
            log(f"[publish] {r['slug']} -> {audio_url}")
        except Exception as exc:  # noqa: BLE001
            log(f"[publish] FAILED {r['slug']}: {type(exc).__name__}: {exc}")
    return published


# A script that keeps throwing is retried with exponential backoff (not every
# poll), so one broken file can't pin the CPU re-running synthesis every 2s. The
# backoff resets the moment the file is edited (mtime changes), so fixing a script
# gets it picked up on the next poll instead of waiting out the delay.
_RETRY_BASE_SECONDS = 30.0
_RETRY_MAX_SECONDS = 3600.0

# A failure record: (mtime when it failed, consecutive failure count, monotonic
# time of the next allowed attempt).
_Failure = tuple[float, int, float]


def _retry_backoff(count: int) -> float:
    """Exponential backoff for the `count`-th consecutive failure, capped."""
    return min(_RETRY_BASE_SECONDS * 2 ** (count - 1), _RETRY_MAX_SECONDS)


def _is_due(prev: Optional[_Failure], mtime: float, now: float) -> bool:
    """Whether a script should be (re)attempted now: never failed, edited since it
    failed (mtime changed), or its backoff window has elapsed."""
    if prev is None:
        return True
    fail_mtime, _count, next_try = prev
    return mtime != fail_mtime or now >= next_try


def watch(poll_seconds: float = 2.0, log=print) -> None:
    """Poll inbox/scripts for *.md and render each. Loads the engine once (warm)."""
    p = paths()
    p.ensure_dirs()

    @lru_cache(maxsize=1)
    def load_engine() -> TTSEngine:
        return get_engine(voice_config())

    log(f"[watch] watching {p.inbox_scripts}")
    db.init()
    next_publish_check = 0.0
    failures: dict[str, _Failure] = {}
    while True:
        now = time.monotonic()
        if now >= next_publish_check:
            if db.list_unpublished(pending_only=True):
                try:
                    publish_unpublished(log=log, pending_only=True)
                except (OSError, RuntimeError) as exc:
                    log(f"[publish] Retry deferred: {exc}")
            next_publish_check = time.monotonic() + 15 * 60
        for script in sorted(p.inbox_scripts.glob("*.md")):
            key = script.name
            try:
                mtime = script.stat().st_mtime
            except OSError:
                continue  # vanished between glob and stat (moved/deleted); skip
            prev = failures.get(key)
            if not _is_due(prev, mtime, now):
                continue  # unchanged since it failed and still inside its backoff window
            try:
                result = render_script_file(script, log=log, load_engine=load_engine)
                log(f"[watch] {result['status']}: {result.get('title')} "
                    f"({result.get('duration_sec', '?')}s)")
                failures.pop(key, None)
            except Exception as exc:  # noqa: BLE001 - keep the watcher alive
                count = prev[1] + 1 if prev and prev[0] == mtime else 1
                backoff = _retry_backoff(count)
                failures[key] = (mtime, count, time.monotonic() + backoff)
                if count == 1:  # log once per failure streak, not every retry
                    log(f"[watch] ERROR rendering {script.name}: {type(exc).__name__}: {exc}"
                        f"  (retrying in {int(backoff)}s unless edited)")
        time.sleep(poll_seconds)
