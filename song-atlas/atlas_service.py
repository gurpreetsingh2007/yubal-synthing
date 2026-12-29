"""Local music analysis worker and Qdrant-backed song atlas."""

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
from fastapi import FastAPI, HTTPException
from mutagen import File as MutagenFile
from mutagen.oggopus import OggOpus
from qdrant_client import QdrantClient, models
from fastembed import TextEmbedding

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("song-atlas")
MUSIC_ROOT = Path(os.getenv("MUSIC_ROOT", "/music"))
STATE = Path(os.getenv("ATLAS_STATE", "/state"))
STATE.mkdir(parents=True, exist_ok=True)
COLLECTION = "songs"
MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
FAILED_PATHS_FILE = STATE / "failed-paths.json"
PAUSE_STATE_FILE = STATE / "paused.json"
RETRY_STATE_FILE = STATE / "retry-state.json"
GEMINI_API_BASE_URL = os.getenv("GEMINI_API_BASE_URL", "http://gemini-web2api:8083/v1").rstrip("/")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_ADMIN_TOKEN = os.getenv("GEMINI_ADMIN_TOKEN", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
try:
    WORKER_COUNT = min(4, max(1, int(os.getenv("ATLAS_WORKERS", "2"))))
except ValueError:
    WORKER_COUNT = 2
DISCOVERY_INTERVAL_SECONDS = 30
client = QdrantClient(path=str(STATE / "qdrant"))
categories_normalized = False
model = None
VECTOR_SIZE = 384
OPUS_TAG_VERSION = 1
try:
    pause_data = json.loads(PAUSE_STATE_FILE.read_text()) if PAUSE_STATE_FILE.exists() else {}
    pause_message = pause_data.get("message", "")
    resume_at = float(pause_data["resume_at"]) if pause_data.get("resume_at") else None
except (OSError, TypeError, ValueError, AttributeError):
    pause_message = ""
    resume_at = None
paused = bool(pause_message)
try:
    failed_paths = set(json.loads(FAILED_PATHS_FILE.read_text())) if FAILED_PATHS_FILE.exists() else set()
except (OSError, ValueError):
    failed_paths = set()
try:
    retry_state = json.loads(RETRY_STATE_FILE.read_text()) if RETRY_STATE_FILE.exists() else {}
    if not isinstance(retry_state, dict):
        retry_state = {}
    retry_state = {
        key: {"attempts": max(0, int(value.get("attempts", 0))), "retry_at": max(0.0, float(value.get("retry_at", 0)))}
        for key, value in retry_state.items()
        if isinstance(key, str) and isinstance(value, dict)
    }
except (OSError, TypeError, ValueError):
    retry_state = {}
status = {
    "state": "paused" if paused else "starting",
    "message": pause_message or "Starting song scan",
    "analysed": 0,
    "pending": 0,
    "total": 0,
    "failed": len(failed_paths),
    "current_song": "",
    "last_success_at": None,
    "last_error": "",
    "retrying": len(retry_state),
    "next_retry_at": None,
    "requests": 0,
    "request_errors": 0,
    "json_retries": 0,
    "worker_count": WORKER_COUNT,
    "gateway_concurrency": None,
    "in_progress": 0,
    "current_songs": [],
    "resume_at": resume_at,
    "opus_tagged": 0,
    "opus_tag_errors": 0,
}
gate = threading.Lock()
inflight_songs = {}
projection_lock = threading.Lock()
projection_key = None
projection_cache = []
gateway_ready = False
app = FastAPI(title="Yubal Song Atlas")


class GeminiRequestPaused(Exception):
    """The gateway or Gemini requires human attention or has limited requests."""


class GeminiRateLimited(GeminiRequestPaused):
    """A usage limit should cool down before the worker retries automatically."""


class GeminiTemporaryFailure(Exception):
    """A transient gateway or upstream failure that should be retried later."""


async def ensure_gateway_concurrency():
    global gateway_ready
    if gateway_ready:
        return
    if not GEMINI_ADMIN_TOKEN:
        raise GeminiRequestPaused("Gateway admin token is missing; check the ignored .env file.")
    try:
        async with httpx.AsyncClient(timeout=15) as session:
            headers = {"Authorization": f"Bearer {GEMINI_ADMIN_TOKEN}"}
            response = await session.get(f"{GEMINI_API_BASE_URL.removesuffix('/v1')}/admin/api/config", headers=headers)
            if response.status_code in {401, 403}:
                raise GeminiRequestPaused("Gateway admin credentials were rejected; check the ignored .env file.")
            response.raise_for_status()
            config = response.json()["config"]
            current = int(config.get("per_ip_concurrent", WORKER_COUNT))
            if current > 0 and current < WORKER_COUNT:
                config["per_ip_concurrent"] = WORKER_COUNT
                response = await session.put(
                    f"{GEMINI_API_BASE_URL.removesuffix('/v1')}/admin/api/config",
                    headers={**headers, "Content-Type": "application/json"},
                    json=config,
                )
                if response.status_code in {401, 403}:
                    raise GeminiRequestPaused("Gateway admin credentials were rejected; check the ignored .env file.")
                response.raise_for_status()
                config = response.json().get("config", config)
            status["gateway_concurrency"] = config.get("per_ip_concurrent")
            gateway_ready = True
    except GeminiRequestPaused:
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise GeminiTemporaryFailure("Could not read or update gateway concurrency settings.") from exc


def pause_worker(message, auto_resume_after=None):
    global paused, resume_at
    paused = True
    resume_at = time.time() + auto_resume_after if auto_resume_after else None
    status.update(
        state="paused",
        message=message,
        resume_at=datetime.fromtimestamp(resume_at, timezone.utc).isoformat() if resume_at else None,
    )
    temporary = PAUSE_STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps({"message": message, "resume_at": resume_at}))
    temporary.replace(PAUSE_STATE_FILE)


def save_retry_state():
    temporary = RETRY_STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(retry_state, ensure_ascii=False))
    temporary.replace(RETRY_STATE_FILE)


def defer_track(path, title, artist, exc):
    key = str(path)
    previous = retry_state.get(key, {})
    try:
        attempts = max(0, int(previous.get("attempts", 0))) + 1
    except (TypeError, ValueError):
        attempts = 1
    delay = min(3600, 60 * (2 ** min(attempts - 1, 6)))
    retry_at = time.time() + delay
    retry_state[key] = {"attempts": attempts, "retry_at": retry_at}
    save_retry_state()
    safe_reason = f"Temporary failure ({type(exc).__name__})"
    status.update(
        state="running" if inflight_songs else "retrying",
        message=f"{safe_reason}; retry scheduled in {delay}s",
        current_song="; ".join(inflight_songs.values()) or f"{title} — {artist}",
        current_songs=list(inflight_songs.values()),
        in_progress=len(inflight_songs),
        last_error=safe_reason,
        retrying=len(retry_state),
        next_retry_at=datetime.fromtimestamp(retry_at, timezone.utc).isoformat(),
    )
    log.warning("Deferring analysis for a song; retry in %ss (%s)", delay, type(exc).__name__)


def get_model():
    global model
    if model is None:
        model = TextEmbedding(
            model_name=MODEL_NAME,
            cache_dir=str(STATE / "fastembed"),
            threads=max(1, int(os.getenv("ATLAS_EMBEDDING_THREADS", "2"))),
        )
    return model


def setup_collection():
    global categories_normalized
    if not client.collection_exists(COLLECTION):
        client.create_collection(
            COLLECTION,
            vectors_config=models.VectorParams(size=VECTOR_SIZE, distance=models.Distance.COSINE),
        )
    if not categories_normalized:
        normalize_stored_categories()
        categories_normalized = True
    sync_pending_opus_tags()


def category_key(value):
    key = str(value).strip().casefold()
    key = re.sub(r"[\u2010-\u2015-]+", " ", key)
    key = re.sub(r"\s*/\s*", "/", key)
    return re.sub(r"\s+", " ", key)


CATEGORY_ALIASES = {
    "genre": {
        "lo fi hip hop": "Lo-fi Hip Hop",
        "lofi hip hop": "Lo-fi Hip Hop",
        "jazz pop": "Jazz Pop",
        "classical soundtrack": "Classical / Soundtrack",
        "classical/soundtrack": "Classical / Soundtrack",
        "neo classical": "Neo-classical",
        "indie folk": "Indie Folk",
        "hip hop/rap": "Hip Hop/Rap",
    },
    "language": {
        "english": "English",
        "french": "French",
        "instrumental": "Instrumental",
        "japanese": "Japanese",
        "korean": "Korean",
        "portuguese": "Portuguese",
    },
}


def normalize_category(value, field):
    cleaned = re.sub(r"\s+", " ", str(value)).strip()
    if not cleaned:
        return cleaned
    key = category_key(cleaned)
    aliases = CATEGORY_ALIASES.get(field, {})
    if key in aliases:
        return aliases[key]
    if field == "language":
        return cleaned.title()
    return re.sub(r"\s*/\s*", " / ", cleaned.title())


def normalize_song_info(info):
    normalized = dict(info)
    for field in ("genre", "mood", "language"):
        normalized[field] = normalize_category(normalized[field], field)
    return normalized


def normalize_stored_categories():
    if not client.collection_exists(COLLECTION):
        return
    for point in scroll_all(with_payload=True, with_vectors=False):
        payload = point.payload or {}
        updates = {
            field: normalize_category(payload[field], field)
            for field in ("genre", "mood", "language")
            if isinstance(payload.get(field), str) and payload[field] != normalize_category(payload[field], field)
        }
        if updates:
            client.set_payload(COLLECTION, payload=updates, points=[point.id])


def append_comment(tags, key, value):
    existing = tags.get(key, [])
    if isinstance(existing, str):
        existing = [existing]
    values = [str(item) for item in existing]
    if value.strip().casefold() not in {item.strip().casefold() for item in values}:
        values.append(value)
    tags[key] = values


def write_opus_tags(path, info):
    """Add atlas Vorbis comments in-place without changing the Opus audio stream."""
    if Path(path).suffix.lower() != ".opus":
        return False
    audio = OggOpus(str(path))
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    genre = str(info["genre"])
    mood = str(info["mood"])
    language = str(info["language"])
    description = str(info["description"])
    for key, value in (("GENRE", genre), ("MOOD", mood), ("LANGUAGE", language), ("DESCRIPTION", description), ("COMMENT", description)):
        append_comment(tags, key, value)
    for theme in info["themes"]:
        append_comment(tags, "THEME", str(theme))
    tags["ATLAS_GENRE"] = [genre]
    tags["ATLAS_MOOD"] = [mood]
    tags["ATLAS_LANGUAGE"] = [language]
    tags["ATLAS_ENERGY"] = [str(info["energy"])]
    tags["ATLAS_THEME"] = [str(theme) for theme in info["themes"]]
    tags["ATLAS_DESCRIPTION"] = [description]
    tags["ATLAS_TAG_VERSION"] = [str(OPUS_TAG_VERSION)]
    audio.save()
    return True


def sync_pending_opus_tags():
    """Backfill existing Qdrant analyses into Opus files, retrying failures next scan."""
    if not client.collection_exists(COLLECTION):
        return
    tagged = 0
    errors = 0
    for point in scroll_all(with_payload=True, with_vectors=False):
        payload = point.payload or {}
        path = payload.get("path")
        if not isinstance(path, str) or Path(path).suffix.lower() != ".opus":
            continue
        if str(payload.get("_atlas_opus_tags_version", "")) == str(OPUS_TAG_VERSION):
            tagged += 1
            continue
        try:
            info = {field: payload[field] for field in ("genre", "mood", "language", "energy", "themes", "description")}
            write_opus_tags(path, info)
            client.set_payload(
                COLLECTION,
                payload={"_atlas_opus_tags_version": OPUS_TAG_VERSION},
                points=[point.id],
            )
            tagged += 1
        except Exception as exc:
            errors += 1
            log.warning("Could not write atlas comments to an Opus file (%s)", type(exc).__name__)
    status["opus_tagged"] = tagged
    status["opus_tag_errors"] = errors


def scroll_all(*, with_payload, with_vectors):
    records = []
    offset = None
    while True:
        page, offset = client.scroll(
            COLLECTION,
            limit=1000,
            offset=offset,
            with_payload=with_payload,
            with_vectors=with_vectors,
        )
        records.extend(page)
        if offset is None:
            return records


def scan_audio_paths():
    supported = {".mp3", ".m4a", ".flac", ".opus", ".ogg", ".wav", ".aiff", ".wma"}
    if not MUSIC_ROOT.exists():
        return []
    return [path for path in MUSIC_ROOT.rglob("*") if path.is_file() and path.suffix.lower() in supported]


def read_tracks(paths):
    for path in paths:
        try:
            tags = MutagenFile(path, easy=True)
            title = str((tags.get("title") or [path.stem])[0]) if tags else path.stem
            artist = str((tags.get("artist") or tags.get("albumartist") or ["Unknown artist"])[0]) if tags else "Unknown artist"
            yield path, title, artist
        except Exception as exc:
            log.info("Skipping unreadable audio metadata (%s)", type(exc).__name__)
            yield path, path.stem, "Unknown artist"


def existing_ids():
    if not client.collection_exists(COLLECTION):
        return set()
    points = scroll_all(with_payload=["path"], with_vectors=False)
    return {point.payload.get("path") for point in points}


async def ask(prompt: str) -> str:
    """Ask the local gateway with bounded retries for transient failures."""
    if not GEMINI_API_KEY:
        raise GeminiRequestPaused("Local Gemini gateway key is missing; check the ignored .env file.")
    transient_statuses = {408, 425, 500, 502, 503, 504}
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=210, follow_redirects=False) as session:
                response = await session.post(
                    f"{GEMINI_API_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {GEMINI_API_KEY}"},
                    json={
                        "model": GEMINI_MODEL,
                        "messages": [{"role": "user", "content": prompt}],
                        "prompt_cache_key": str(uuid.uuid4()),
                        "stream": False,
                    },
                )
            status["requests"] += 1
        except httpx.HTTPError as exc:
            status["requests"] += 1
            status["request_errors"] += 1
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
                continue
            raise GeminiTemporaryFailure("The local Gemini gateway could not be reached.") from exc

        error_text = response.text[:4096].lower() if response.status_code >= 400 else ""
        if response.status_code == 429:
            status["request_errors"] += 1
            raise GeminiRateLimited("Gemini or its gateway returned a rate or usage limit; analysis will retry after a five-minute cooldown.")
        if response.status_code in {301, 302, 303, 307, 308} or any(
            term in error_text for term in ("captcha", "verify you are", "accounts.google.com", "sorry/index", "sign in")
        ):
            status["request_errors"] += 1
            raise GeminiRequestPaused("Gemini requested sign-in or human verification; analysis is paused.")
        if response.status_code in transient_statuses:
            status["request_errors"] += 1
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
                continue
            raise GeminiTemporaryFailure(f"The gateway returned HTTP {response.status_code}.")
        if response.status_code in {401, 403}:
            status["request_errors"] += 1
            raise GeminiRequestPaused("The local gateway rejected its service credentials; check the shared API key.")
        if response.status_code >= 400:
            status["request_errors"] += 1
            raise ValueError(f"Gemini gateway rejected the request with HTTP {response.status_code}")

        try:
            payload = response.json()
            answer = payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ValueError("Gemini gateway response did not contain a chat answer") from exc
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Gemini returned an empty answer")
        answer_lower = answer.lower()
        if any(term in answer_lower for term in ("usage limit", "daily limit", "too many requests")):
            raise GeminiRateLimited("Gemini reported a rate or usage limit; analysis will retry after a five-minute cooldown.")
        if any(term in answer_lower for term in ("sign in to continue", "verify you are", "captcha")):
            raise GeminiRequestPaused("Gemini requested sign-in or human verification; analysis is paused for attention.")
        return answer.strip()
    raise GeminiTemporaryFailure("The gateway request failed after transient retries.")


def parse_answer(raw):
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
    data = json.loads(raw)
    required = {"genre", "mood", "language", "energy", "themes", "description"}
    if set(data) != required:
        raise ValueError("JSON keys do not match the required schema")
    if not all(isinstance(data[key], str) and data[key].strip() for key in ("genre", "mood", "language", "description")):
        raise ValueError("Text fields must be nonempty strings")
    if not isinstance(data["energy"], int) or not 1 <= data["energy"] <= 10:
        raise ValueError("energy must be an integer from 1 to 10")
    if not isinstance(data["themes"], list) or not all(isinstance(item, str) for item in data["themes"]):
        raise ValueError("themes must be an array of strings")
    return data


async def analyse(path, title, artist):
    info = None
    prompt = (
        "Search the web for reliable information about this song. Return only one clean JSON object, "
        "with exactly these keys and types: genre (string), mood (string), language (string), "
        "energy (integer from 1 to 10), themes (array of strings), description (short string). "
        "Do not include markdown fences, citations outside the JSON, or extra keys. "
        f"Song: {json.dumps({'title': title, 'artist': artist}, ensure_ascii=False)}"
    )
    for attempt in range(3):
        try:
            info = normalize_song_info(parse_answer(await ask(prompt)))
            break
        except GeminiRequestPaused as exc:
            raise exc
        except (ValueError, json.JSONDecodeError) as exc:
            if attempt == 2:
                log.info("JSON validation failed after three answers for a track (%s)", type(exc).__name__)
                failed_paths.add(str(path))
                temporary = FAILED_PATHS_FILE.with_suffix(".tmp")
                temporary.write_text(json.dumps(sorted(failed_paths), ensure_ascii=False))
                temporary.replace(FAILED_PATHS_FILE)
                status.update(
                    state="running",
                    message="One song failed JSON validation after two retries; continuing with the next song.",
                    failed=len(failed_paths),
                    last_error="Invalid JSON after two retries",
                )
                return False
            status["json_retries"] += 1
            log.info("Gemini JSON validation retry %s of 2", attempt + 1)
    if info is None:
        return False
    is_opus = Path(path).suffix.lower() == ".opus"
    if is_opus:
        await asyncio.to_thread(write_opus_tags, path, info)
    embedding_text = (
        f"Title: {title}. Artist: {artist}. Genre: {info['genre']}. Mood: {info['mood']}. "
        f"Language: {info['language']}. Themes: {', '.join(info['themes'])}. Description: {info['description']}"
    )
    vector = await asyncio.to_thread(lambda: next(get_model().embed([embedding_text])).tolist())
    point = models.PointStruct(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, str(path))),
        vector=vector,
        payload={
            "title": title,
            "artist": artist,
            "path": str(path),
            **info,
            **({"_atlas_opus_tags_version": OPUS_TAG_VERSION} if is_opus else {}),
        },
    )
    await asyncio.to_thread(client.upsert, COLLECTION, [point])
    return True


async def process_song(track):
    path, title, artist = track
    key = str(path)
    try:
        succeeded = await analyse(path, title, artist)
        retry_state.pop(key, None)
        save_retry_state()
        if succeeded:
            status["last_success_at"] = datetime.now(timezone.utc).isoformat()
            if Path(path).suffix.lower() == ".opus":
                status["opus_tagged"] += 1
    except asyncio.CancelledError:
        raise
    except GeminiRateLimited as exc:
        pause_worker(str(exc), auto_resume_after=300)
    except GeminiRequestPaused as exc:
        pause_worker(str(exc))
    except Exception as exc:
        defer_track(path, title, artist, exc)
    finally:
        inflight_songs.pop(key, None)
        status.update(
            in_progress=len(inflight_songs),
            current_songs=list(inflight_songs.values()),
            current_song="; ".join(inflight_songs.values()),
            retrying=len(retry_state),
        )


async def worker():
    active = {}
    next_scan = 0.0
    while True:
        if paused:
            if resume_at is not None and time.time() >= resume_at:
                resume()
                status.update(message="Cooldown ended; retrying pending songs automatically")
                continue
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)
                active.clear()
            await asyncio.sleep(4)
            continue

        finished = [task for task in active if task.done()]
        for task in finished:
            active.pop(task, None)
            try:
                task.result()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.exception("Song worker ended unexpectedly (%s)", type(exc).__name__)

        now = time.time()
        if now >= next_scan or finished:
            try:
                await ensure_gateway_concurrency()
                setup_collection()
                status.update(state="scanning", message="Checking the music library")
                audio_paths = await asyncio.to_thread(scan_audio_paths)
                known = await asyncio.to_thread(existing_ids)
                points = await asyncio.to_thread(scroll_all, with_payload=False, with_vectors=False)
                path_keys = {str(path) for path in audio_paths}
                for key in list(retry_state):
                    if key in known or key not in path_keys or key in failed_paths:
                        retry_state.pop(key, None)
                save_retry_state()
                pending_paths = [
                    path for path in audio_paths
                    if str(path) not in known and str(path) not in failed_paths
                ]
                candidate_paths = [path for path in pending_paths if str(path) not in inflight_songs]
                pending_tracks = await asyncio.to_thread(lambda: list(read_tracks(candidate_paths)))
                now = time.time()
                status.update(
                    analysed=len(points),
                    pending=len(pending_paths),
                    total=len(audio_paths),
                    failed=len(failed_paths),
                    retrying=len(retry_state),
                    in_progress=len(inflight_songs),
                    current_songs=list(inflight_songs.values()),
                    current_song="; ".join(inflight_songs.values()),
                )

                available = max(0, WORKER_COUNT - len(active))
                eligible = [
                    track for track in pending_tracks
                    if float(retry_state.get(str(track[0]), {}).get("retry_at", 0)) <= now
                ]
                for track in eligible[:available]:
                    path, title, artist = track
                    inflight_songs[str(path)] = f"{title} — {artist}"
                    task = asyncio.create_task(process_song(track))
                    active[task] = str(path)

                if active:
                    status.update(
                        state="running",
                        message=f"Analysing {len(active)} song(s) with {WORKER_COUNT} worker(s)",
                        in_progress=len(inflight_songs),
                        current_songs=list(inflight_songs.values()),
                        current_song="; ".join(inflight_songs.values()),
                        next_retry_at=None,
                        last_error="",
                    )
                elif not pending_paths:
                    status.update(
                        state="idle",
                        message=("No supported audio files found under the music mount" if not audio_paths else
                                 f"All songs analysed; {len(failed_paths)} need review." if failed_paths else
                                 "All current songs are analysed"),
                        current_song="",
                        current_songs=[],
                        in_progress=0,
                        next_retry_at=None,
                    )
                else:
                    retry_times = [
                        float(retry_state[str(track[0])]["retry_at"])
                        for track in pending_tracks
                        if str(track[0]) in retry_state
                    ]
                    next_retry = min(retry_times) if retry_times else now + DISCOVERY_INTERVAL_SECONDS
                    wait = max(1, int(next_retry - now))
                    status.update(
                        state="retrying",
                        message=f"Waiting to retry {len(pending_paths)} song(s); checking again in {min(wait, DISCOVERY_INTERVAL_SECONDS)}s",
                        current_song="",
                        current_songs=[],
                        in_progress=0,
                        next_retry_at=datetime.fromtimestamp(next_retry, timezone.utc).isoformat() if retry_times else None,
                    )
                next_scan = now + DISCOVERY_INTERVAL_SECONDS
            except GeminiRequestPaused as exc:
                pause_worker(str(exc))
            except Exception as exc:
                safe_reason = f"Worker scan failed ({type(exc).__name__})"
                status.update(state="retrying", message=f"{safe_reason}; retrying in 30s", last_error=safe_reason)
                log.exception("Atlas scan failed (%s); retrying", type(exc).__name__)
                next_scan = time.time() + DISCOVERY_INTERVAL_SECONDS

        if active:
            await asyncio.wait(set(active), timeout=1, return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.sleep(max(1, min(DISCOVERY_INTERVAL_SECONDS, next_scan - time.time())))


@app.on_event("startup")
async def start_worker():
    asyncio.create_task(worker())


def get_status():
    return {**status, "paused": paused, "model": GEMINI_MODEL}


@app.get("/status")
def status_route():
    return get_status()


@app.post("/resume")
def resume():
    global paused, resume_at
    with gate:
        paused = False
        resume_at = None
        PAUSE_STATE_FILE.unlink(missing_ok=True)
        status.update(state="scanning", message="Resumed; scanning the music library", resume_at=None)
    return {"ok": True}


@app.post("/retry-failed")
def retry_failed():
    failed_paths.clear()
    FAILED_PATHS_FILE.unlink(missing_ok=True)
    status.update(state="scanning", message="Retrying songs that previously returned invalid JSON", failed=0)
    return {"ok": True}


@app.get("/atlas")
def atlas():
    global projection_key, projection_cache
    current_status = get_status()
    if not client.collection_exists(COLLECTION):
        return {"points": [], "status": current_status, "umap_ready": False}
    records = scroll_all(with_payload=True, with_vectors=True)
    key = tuple(str(record.id) for record in records)
    with projection_lock:
        if key == projection_key:
            return {"points": projection_cache, "status": current_status, "umap_ready": len(records) >= 4}
        if len(records) < 4:
            projection_cache = [
                {**record.payload, "id": str(record.id), "x": 0.0, "y": 0.0, "z": float(index)}
                for index, record in enumerate(records)
            ]
            projection_key = key
            return {"points": projection_cache, "status": current_status, "umap_ready": False}
        vectors = np.array([record.vector for record in records])
        from umap import UMAP

        coordinates = UMAP(
            n_components=3,
            n_neighbors=min(15, len(records) - 1),
            min_dist=0.15,
            metric="cosine",
            random_state=42,
        ).fit_transform(vectors)
        projection_cache = [
            {**record.payload, "id": str(record.id), "x": float(coord[0]), "y": float(coord[1]), "z": float(coord[2])}
            for record, coord in zip(records, coordinates)
        ]
        projection_key = key
        return {"points": projection_cache, "status": current_status, "umap_ready": True}


@app.get("/nearest/{point_id}")
def nearest(point_id: str):
    try:
        found = client.retrieve(COLLECTION, [point_id], with_vectors=True)
        if not found:
            raise HTTPException(404, "Song not found")
        hits = client.query_points(COLLECTION, query=found[0].vector, limit=6, with_payload=True).points
        return [{**point.payload, "id": str(point.id), "score": point.score} for point in hits if str(point.id) != point_id]
    except ValueError as exc:
        raise HTTPException(404, "Song not found") from exc
