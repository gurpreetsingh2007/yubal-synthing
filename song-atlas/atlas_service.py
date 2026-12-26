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
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
client = QdrantClient(path=str(STATE / "qdrant"))
model = None
VECTOR_SIZE = 384
try:
    pause_message = json.loads(PAUSE_STATE_FILE.read_text()).get("message", "") if PAUSE_STATE_FILE.exists() else ""
except (OSError, ValueError, AttributeError):
    pause_message = ""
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
}
gate = threading.Lock()
projection_lock = threading.Lock()
projection_key = None
projection_cache = []
app = FastAPI(title="Yubal Song Atlas")


class GeminiRequestPaused(Exception):
    """The gateway or Gemini requires human attention or has limited requests."""


class GeminiTemporaryFailure(Exception):
    """A transient gateway or upstream failure that should be retried later."""


def pause_worker(message):
    global paused
    paused = True
    status.update(state="paused", message=message)
    temporary = PAUSE_STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps({"message": message}))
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
        state="retrying",
        message=f"{safe_reason}; retry scheduled in {delay}s",
        current_song=f"{title} — {artist}",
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
    if not client.collection_exists(COLLECTION):
        client.create_collection(
            COLLECTION,
            vectors_config=models.VectorParams(size=VECTOR_SIZE, distance=models.Distance.COSINE),
        )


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
            raise GeminiRequestPaused("Gemini or its gateway returned a rate or usage limit; analysis is paused.")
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
        if any(term in answer.lower() for term in ("sign in to continue", "verify you are", "captcha", "usage limit", "daily limit", "too many requests")):
            raise GeminiRequestPaused("Gemini asked for sign-in or verification, or reported a usage limit; analysis is paused.")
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
            info = parse_answer(await ask(prompt))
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
    embedding_text = (
        f"Title: {title}. Artist: {artist}. Genre: {info['genre']}. Mood: {info['mood']}. "
        f"Language: {info['language']}. Themes: {', '.join(info['themes'])}. Description: {info['description']}"
    )
    vector = await asyncio.to_thread(lambda: next(get_model().embed([embedding_text])).tolist())
    point = models.PointStruct(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, str(path))),
        vector=vector,
        payload={"title": title, "artist": artist, "path": str(path), **info},
    )
    await asyncio.to_thread(client.upsert, COLLECTION, [point])
    return True


async def worker():
    while True:
        if paused:
            await asyncio.sleep(4)
            continue
        try:
            setup_collection()
            status.update(state="scanning", message="Scanning the read-only music library", current_song="")
            audio_paths = await asyncio.to_thread(scan_audio_paths)
            known = await asyncio.to_thread(existing_ids)
            points = await asyncio.to_thread(scroll_all, with_payload=False, with_vectors=False)
            candidate_paths = [path for path in audio_paths if str(path) not in known and str(path) not in failed_paths]
            pending_tracks = await asyncio.to_thread(lambda: list(read_tracks(candidate_paths)))
            status.update(
                analysed=len(points),
                pending=len(pending_tracks),
                total=len(audio_paths),
                failed=len(failed_paths),
                retrying=len(retry_state),
            )
            if not pending_tracks:
                status.update(
                    state="idle",
                    message=("No supported audio files found under the music mount" if not audio_paths else
                             f"All songs analysed; {len(failed_paths)} need review." if failed_paths else
                             "All current songs are analysed"),
                    current_song="",
                    next_retry_at=None,
                )
                await asyncio.sleep(60)
                continue

            now = time.time()
            eligible = [
                track for track in pending_tracks
                if float(retry_state.get(str(track[0]), {}).get("retry_at", 0)) <= now
            ]
            if not eligible:
                next_retry = min(float(retry_state[str(track[0])]["retry_at"]) for track in pending_tracks)
                wait = max(1, int(next_retry - now))
                status.update(
                    state="retrying",
                    message=f"Waiting to retry {len(pending_tracks)} song(s); next attempt in {wait}s",
                    current_song="",
                    next_retry_at=datetime.fromtimestamp(next_retry, timezone.utc).isoformat(),
                )
                await asyncio.sleep(min(wait, 30))
                continue

            path, title, artist = eligible[0]
            status.update(
                state="running",
                message=f"Analysing {title}",
                current_song=f"{title} — {artist}",
                next_retry_at=None,
                last_error="",
            )
            try:
                succeeded = await analyse(path, title, artist)
                retry_state.pop(str(path), None)
                save_retry_state()
                status.update(
                    current_song="",
                    retrying=len(retry_state),
                    last_success_at=datetime.now(timezone.utc).isoformat() if succeeded else status.get("last_success_at"),
                )
            except GeminiRequestPaused as exc:
                pause_worker(str(exc))
            except Exception as exc:
                defer_track(path, title, artist, exc)
        except Exception as exc:
            safe_reason = f"Worker operation failed ({type(exc).__name__})"
            status.update(state="retrying", message=f"{safe_reason}; retrying in 30s", last_error=safe_reason)
            log.exception("Atlas worker operation failed (%s); retrying", type(exc).__name__)
            await asyncio.sleep(30)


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
    global paused
    with gate:
        paused = False
        PAUSE_STATE_FILE.unlink(missing_ok=True)
        status.update(state="scanning", message="Resumed; scanning the music library")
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
