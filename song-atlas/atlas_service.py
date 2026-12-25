"""Local music analysis worker and Qdrant backed song atlas."""

import asyncio
import base64
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException
from mutagen import File as MutagenFile
from playwright.async_api import async_playwright
from qdrant_client import QdrantClient, models
from sentence_transformers import SentenceTransformer
from umap import UMAP

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("song-atlas")
MUSIC_ROOT = Path(os.getenv("MUSIC_ROOT", "/music"))
STATE = Path(os.getenv("ATLAS_STATE", "/state"))
STATE.mkdir(parents=True, exist_ok=True)
COLLECTION = "songs"
MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
client = QdrantClient(path=str(STATE / "qdrant"))
model = None
status = {"state": "starting", "message": "Loading local multilingual model", "analysed": 0, "pending": 0}
paused = False
gate = threading.Lock()
app = FastAPI(title="Yubal Song Atlas")


def get_model():
    global model
    if model is None:
        model = SentenceTransformer(MODEL_NAME, device="cpu")
    return model


def setup_collection():
    dim = get_model().get_sentence_embedding_dimension()
    if not client.collection_exists(COLLECTION):
        client.create_collection(COLLECTION, vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE))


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
            log.info("Skipping unreadable audio metadata: %s (%s)", path.name, type(exc).__name__)


def existing_ids():
    if not client.collection_exists(COLLECTION):
        return set()
    points, _ = client.scroll(COLLECTION, limit=100000, with_payload=["path"], with_vectors=False)
    return {p.payload.get("path") for p in points}


async def ask(prompt: str) -> str:
    """Ask Gemini in a fresh tab. Never signs in or attempts a challenge bypass."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=os.getenv("GEMINI_HEADLESS", "true").lower() == "true")
        page = await browser.new_page()
        try:
            await page.goto("https://gemini.google.com/app", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(2500)
            if await challenge_present(page):
                await save_challenge(page)
                raise RuntimeError("Gemini requires sign-in, a CAPTCHA, or has reached a usage limit. Worker paused for user action.")
            editors = page.locator("textarea, [contenteditable='true']")
            await editors.first.wait_for(timeout=30000)
            await editors.first.fill(prompt)
            await editors.first.press("Enter")
            await page.wait_for_timeout(1500)
            try:
                await page.wait_for_function("() => { const r = document.querySelector('model-response'); return r && r.innerText.trim().length > 40; }", timeout=120000)
            except Exception:
                await page.wait_for_timeout(2000)
            if await challenge_present(page):
                await save_challenge(page)
                raise RuntimeError("Gemini requires sign-in, a CAPTCHA, or has reached a usage limit. Worker paused for user action.")
            blocks = page.locator("model-response, [data-message-author-role='model'], .markdown")
            if await blocks.count():
                return (await blocks.last.inner_text()).strip()
            return (await page.locator("body").inner_text()).strip()[-12000:]
        finally:
            await browser.close()


async def save_challenge(page):
    try:
        await page.screenshot(path=str(STATE / "gemini-challenge.png"), full_page=True)
    except Exception:
        log.info("Could not capture Gemini challenge screenshot")


async def challenge_present(page):
    text = (await page.locator("body").inner_text()).lower()
    return any(s in text for s in ("sign in", "verify you are", "captcha", "too many requests", "you've reached your limit", "usage limit", "daily limit", "limit for today"))


def parse_answer(raw):
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
    data = json.loads(raw)
    required = {"genre", "mood", "language", "energy", "themes", "description"}
    if set(data) != required:
        raise ValueError("JSON keys do not match required schema")
    if not all(isinstance(data[k], str) and data[k].strip() for k in ("genre", "mood", "language", "description")):
        raise ValueError("Text fields must be nonempty strings")
    if not isinstance(data["energy"], int) or not 1 <= data["energy"] <= 10:
        raise ValueError("energy must be an integer from 1 to 10")
    if not isinstance(data["themes"], list) or not all(isinstance(x, str) for x in data["themes"]):
        raise ValueError("themes must be an array of strings")
    return data


async def analyse(path, title, artist):
    global paused
    info = None
    for attempt in range(3):
        prompt = ("Search the web for this song and return only strict JSON with exactly these keys: genre (string), mood (string), language (string), energy (integer 1-10), themes (array of strings), description (short string). "
                  "Do not include markdown. Song: " + json.dumps({"title": title, "artist": artist}, ensure_ascii=False))
        try:
            info = parse_answer(await ask(prompt))
            break
        except RuntimeError as exc:
            paused = True
            status.update(state="paused", message=str(exc))
            return
        except Exception as exc:
            if attempt == 2:
                log.info("Analysis failed schema validation for %s (%s)", path.name, type(exc).__name__)
                return
            log.info("Gemini response validation retry %s for %s", attempt + 1, path.name)
    if info is None:
        return
    text = f"Title: {title}. Artist: {artist}. Genre: {info['genre']}. Mood: {info['mood']}. Language: {info['language']}. Themes: {', '.join(info['themes'])}. Description: {info['description']}"
    vector = get_model().encode(text, normalize_embeddings=True).tolist()
    client.upsert(COLLECTION, [models.PointStruct(id=str(uuid.uuid5(uuid.NAMESPACE_URL, str(path))), vector=vector, payload={"title": title, "artist": artist, "path": str(path), **info})])


async def worker():
    try:
        setup_collection()
        while True:
            if paused:
                await asyncio.sleep(4)
                continue
            known = existing_ids()
            tracks = [(p, t, a) for p, t, a in read_tracks() if str(p) not in known]
            status.update(state="running" if tracks else "idle", message="Analysing songs" if tracks else "All current songs are analysed", pending=len(tracks))
            points, _ = client.scroll(COLLECTION, limit=100000, with_payload=False, with_vectors=False) if client.collection_exists(COLLECTION) else ([], None)
            status["analysed"] = len(points)
            if not tracks:
                await asyncio.sleep(60)
                continue
            path, title, artist = tracks[0]
            await analyse(path, title, artist)
            if status["state"] == "paused":
                continue
    except Exception as exc:
        log.exception("Atlas worker stopped: %s", type(exc).__name__)
        status.update(state="error", message="Worker could not start; inspect container health/logs")


@app.on_event("startup")
async def start_worker():
    asyncio.create_task(worker())


@app.get("/status")
def get_status():
    screenshot = STATE / "gemini-challenge.png"
    return {**status, "paused": paused, "challenge_image": base64.b64encode(screenshot.read_bytes()).decode() if paused and screenshot.exists() else None}


@app.post("/resume")
def resume():
    global paused
    with gate:
        paused = False
        (STATE / "gemini-challenge.png").unlink(missing_ok=True)
        status.update(state="running", message="Resumed; Gemini may still require browser interaction")
    return {"ok": True}


@app.get("/atlas")
def atlas():
    current_status = get_status()
    if not client.collection_exists(COLLECTION):
        return {"points": [], "status": current_status}
    records, _ = client.scroll(COLLECTION, limit=100000, with_payload=True, with_vectors=True)
    if len(records) < 4:
        return {"points": [{**p.payload, "id": str(p.id), "x": 0.0, "y": 0.0, "z": float(i)} for i, p in enumerate(records)], "status": current_status, "umap_ready": False}
    vectors = np.array([p.vector for p in records])
    coords = UMAP(n_components=3, n_neighbors=min(15, len(records) - 1), min_dist=0.15, metric="cosine", random_state=42).fit_transform(vectors)
    points = [{**p.payload, "id": str(p.id), "x": float(c[0]), "y": float(c[1]), "z": float(c[2])} for p, c in zip(records, coords)]
    return {"points": points, "status": current_status, "umap_ready": True}


@app.get("/nearest/{point_id}")
def nearest(point_id: str):
    try:
        found = client.retrieve(COLLECTION, [point_id], with_vectors=True)
        if not found:
            raise HTTPException(404, "Song not found")
        hits = client.query_points(COLLECTION, query=found[0].vector, limit=6, with_payload=True).points
        return [{**p.payload, "id": str(p.id), "score": p.score} for p in hits if str(p.id) != point_id]
    except ValueError as exc:
        raise HTTPException(404, "Song not found") from exc
