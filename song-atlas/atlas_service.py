"""Local music analysis worker and Qdrant-backed song atlas."""

import asyncio
import json
import logging
import os
import re
import threading
import uuid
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
status = {
    "state": "paused" if paused else "starting",
    "message": pause_message or "Starting song scan",
    "analysed": 0,
    "pending": 0,
}
try:
    failed_paths = set(json.loads(FAILED_PATHS_FILE.read_text())) if FAILED_PATHS_FILE.exists() else set()
except (OSError, ValueError):
    failed_paths = set()
gate = threading.Lock()
projection_lock = threading.Lock()
projection_key = None
projection_cache = []
app = FastAPI(title="Yubal Song Atlas")


class GeminiRequestPaused(Exception):
    """The gateway or Gemini requires human attention or has limited requests."""


def pause_worker(message):
    global paused
    paused = True
    status.update(state="paused", message=message)
    temporary = PAUSE_STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps({"message": message}))
    temporary.replace(PAUSE_STATE_FILE)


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


def read_tracks():
    supported = {".mp3", ".m4a", ".flac", ".opus", ".ogg", ".wav", ".aiff", ".wma"}
    for path in MUSIC_ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in supported:
            continue
        try:
            tags = MutagenFile(path, easy=True)
            title = str((tags.get("title") or [path.stem])[0]) if tags else path.stem
            artist = str((tags.get("artist") or tags.get("albumartist") or ["Unknown artist"])[0]) if tags else "Unknown artist"
            yield path, title, artist
        except Exception as exc:
            log.info("Skipping unreadable audio metadata (%s)", type(exc).__name__)


def existing_ids():
    if not client.collection_exists(COLLECTION):
        return set()
    points = scroll_all(with_payload=["path"], with_vectors=False)
    return {point.payload.get("path") for point in points}


async def ask(prompt: str) -> str:
    """Ask the local gemini-web2api-go service once and return its text answer."""
    if not GEMINI_API_KEY:
        raise GeminiRequestPaused("Local Gemini gateway key is missing; check the ignored .env file.")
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
    except httpx.HTTPError as exc:
        raise GeminiRequestPaused("The local Gemini gateway could not be reached; analysis is paused.") from exc

    if response.status_code == 429:
        raise GeminiRequestPaused("Gemini or its gateway returned a rate or usage limit; analysis is paused.")
    if response.status_code in {301, 302, 303, 307, 308}:
        raise GeminiRequestPaused("Gemini requested sign-in or human verification; analysis is paused.")
    if response.status_code >= 400:
        error_text = response.text[:4096].lower()
        if any(term in error_text for term in ("captcha", "verify you are", "accounts.google.com", "sorry/index", "sign in")):
            raise GeminiRequestPaused("Gemini requested sign-in or human verification; analysis is paused.")
        raise GeminiRequestPaused(f"The Gemini gateway returned HTTP {response.status_code}; analysis is paused.")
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
    global paused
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
            pause_worker(str(exc))
            return
        except (ValueError, json.JSONDecodeError) as exc:
            if attempt == 2:
                log.info("JSON validation failed after three answers for a track (%s)", type(exc).__name__)
                failed_paths.add(str(path))
                temporary = FAILED_PATHS_FILE.with_suffix(".tmp")
                temporary.write_text(json.dumps(sorted(failed_paths), ensure_ascii=False))
                temporary.replace(FAILED_PATHS_FILE)
                status.update(state="idle", message="A song failed JSON validation after two retries and was skipped.", failed=len(failed_paths))
                return
            log.info("Gemini JSON validation retry %s of 2", attempt + 1)
    if info is None:
        return
    embedding_text = (
        f"Title: {title}. Artist: {artist}. Genre: {info['genre']}. Mood: {info['mood']}. "
        f"Language: {info['language']}. Themes: {', '.join(info['themes'])}. Description: {info['description']}"
    )
    vector = next(get_model().embed([embedding_text])).tolist()
    client.upsert(
        COLLECTION,
        [
            models.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, str(path))),
                vector=vector,
                payload={"title": title, "artist": artist, "path": str(path), **info},
            )
        ],
    )


async def worker():
    try:
        setup_collection()
        while True:
            if paused:
                await asyncio.sleep(4)
                continue
            known = existing_ids()
            tracks = [
                (path, title, artist)
                for path, title, artist in read_tracks()
                if str(path) not in known and str(path) not in failed_paths
            ]
            points = scroll_all(with_payload=False, with_vectors=False)
            status.update(
                state="running" if tracks else "idle",
                message=("Analysing songs serially" if tracks else
                         f"No pending songs; {len(failed_paths)} failed JSON validation and were skipped." if failed_paths else
                         "All current songs are analysed"),
                analysed=len(points),
                pending=len(tracks),
                failed=len(failed_paths),
            )
            if not tracks:
                await asyncio.sleep(60)
                continue
            await analyse(*tracks[0])
    except Exception as exc:
        log.exception("Atlas worker stopped (%s)", type(exc).__name__)
        status.update(state="error", message="The atlas worker stopped; inspect container health and logs.")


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
        status.update(state="running", message="Resumed; the next request will be sent once.")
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
