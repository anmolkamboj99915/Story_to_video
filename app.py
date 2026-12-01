from __future__ import annotations
import json, os, re, sqlite3, uuid, shutil, subprocess, mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, quote
import httpx
import imageio_ffmpeg
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from pydantic import BaseModel, Field

APP_NAME = os.getenv("APP_NAME", "Story to Cinema")
DB_PATH = os.getenv("DATABASE_PATH", "story_to_cinema.db")
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188")
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", "media_assets")).resolve()
RENDER_ROOT = Path(os.getenv("RENDER_ROOT", "renders")).resolve()
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
BLOB_READ_WRITE_TOKEN = os.getenv("BLOB_READ_WRITE_TOKEN", "").strip()
BLOB_HOST_SUFFIX = ".blob.vercel-storage.com"

app = FastAPI(title=APP_NAME, version="0.2.0")

class PostgresConnection:
    """Small SQLite-compatible connection adapter for the existing project queries."""
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.connection.close()
        return False

    def execute(self, query, params=()):
        return self.connection.execute(query.replace("?", "%s"), params)

def db():
    if DATABASE_URL:
        parts = urlsplit(DATABASE_URL)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query.setdefault("sslmode", "require")
        dsn = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        return PostgresConnection(psycopg.connect(dsn, row_factory=dict_row, connect_timeout=10))
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    if not DATABASE_URL:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.execute("CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT NOT NULL)")

def save(project: dict):
    with db() as con:
        con.execute("INSERT INTO projects(id,data,updated_at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                    (project["id"], json.dumps(project, ensure_ascii=False), project["updated_at"]))

def get(project_id: str):
    with db() as con:
        row=con.execute("SELECT data FROM projects WHERE id=?", (project_id,)).fetchone()
    if not row:
        return None
    project = json.loads(row["data"])
    project.setdefault("characters", [])
    return project

def all_projects():
    with db() as con:
        rows=con.execute("SELECT data FROM projects ORDER BY updated_at DESC").fetchall()
    return [json.loads(r["data"]) for r in rows]

def now():
    return datetime.now(timezone.utc).isoformat()

def upload_blob(pathname: str, content: bytes, content_type: str) -> dict:
    if not BLOB_READ_WRITE_TOKEN:
        raise RuntimeError("Vercel Blob is not configured. Set BLOB_READ_WRITE_TOKEN in Render.")
    safe_path = pathname.lstrip("/")
    token_parts = BLOB_READ_WRITE_TOKEN.split("_")
    if len(token_parts) < 5 or token_parts[:3] != ["vercel", "blob", "rw"]:
        raise RuntimeError("BLOB_READ_WRITE_TOKEN format is invalid for a Vercel Blob read/write token.")
    store_id = token_parts[3]
    try:
        with httpx.Client(timeout=180) as client:
            response = client.put(
                "https://vercel.com/api/blob/",
                params={"pathname": safe_path},
                content=content,
                headers={
                    "Authorization": f"Bearer {BLOB_READ_WRITE_TOKEN}",
                    "x-api-version": "13",
                    "x-vercel-blob-store-id": store_id,
                    "x-vercel-blob-access": "public",
                    "x-api-blob-request-id": f"{store_id}:{uuid.uuid4().hex}",
                    "x-api-blob-request-attempt": "0",
                    "x-content-length": str(len(content)),
                    "x-content-type": content_type or "application/octet-stream",
                    "Content-Type": "application/octet-stream",
                },
            )
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"Vercel Blob upload failed ({exc.response.status_code}): {exc.response.text[:300]}") from exc
    except Exception as exc:
        raise RuntimeError(f"Vercel Blob upload failed: {str(exc)[:300]}") from exc
    if not result.get("url"):
        raise RuntimeError("Vercel Blob did not return a public URL")
    return result

def materialize_asset(asset_url: str, cache_dir: Path) -> Path:
    if asset_url.startswith("/media/"):
        filename = Path(asset_url.split("?", 1)[0]).name
        source = (MEDIA_ROOT / filename).resolve()
        if MEDIA_ROOT not in source.parents or not source.is_file():
            raise HTTPException(400, f"Timeline asset is missing: {asset_url}")
        return source
    parsed = urlsplit(asset_url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith(BLOB_HOST_SUFFIX):
        raise HTTPException(400, f"Unsupported timeline asset URL: {asset_url}")
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg"}:
        raise HTTPException(415, f"Unsupported timeline asset type: {suffix}")
    target = (cache_dir / f"{uuid.uuid4().hex}{suffix}").resolve()
    if cache_dir.resolve() not in target.parents:
        raise HTTPException(400, "Invalid media cache path")
    try:
        with httpx.Client(timeout=180, follow_redirects=True) as client:
            response = client.get(asset_url)
            response.raise_for_status()
        if not response.content:
            raise ValueError("Remote asset is empty")
        target.write_bytes(response.content)
    except Exception as exc:
        raise HTTPException(502, f"Could not download persistent media asset: {str(exc)[:300]}")
    return target

class ProjectInput(BaseModel):
    title: str = "Untitled Story"
    script: str
    language: str = "auto"
    visual_style: str = "cinematic realism"
    aspect_ratio: str = "16:9"

class ScenePatch(BaseModel):
    title: str | None = None
    location: str | None = None
    time_of_day: str | None = None
    characters: list[str] | None = None
    action: str | None = None
    emotion: str | None = None
    camera: str | None = None
    lighting: str | None = None
    visual_prompt: str | None = None
    dialogue: str | None = None
    duration_seconds: float | None = None
    continuity_notes: str | None = None

class CharacterInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: str = ""
    description: str = ""
    appearance: str = ""
    clothing: str = ""
    personality: str = ""
    voice: str = ""
    continuity_notes: str = ""

class CharacterPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    role: str | None = None
    description: str | None = None
    appearance: str | None = None
    clothing: str | None = None
    personality: str | None = None
    voice: str | None = None
    continuity_notes: str | None = None

class ComfyImageRequest(BaseModel):
    workflow: dict[str, Any]
    positive_prompt_node_id: str
    positive_prompt_input: str = "text"
    negative_prompt_node_id: str | None = None
    negative_prompt_input: str = "text"
    negative_prompt: str = "low quality, blurry, distorted anatomy, inconsistent character design"
    model_node_id: str | None = None
    model_input: str = "ckpt_name"
    model_name: str | None = None

class ComfyVideoRequest(BaseModel):
    workflow: dict[str, Any]
    image_node_id: str
    image_input: str = "image"
    positive_prompt_node_id: str
    positive_prompt_input: str = "text"
    duration_seconds: float = Field(default=4, ge=1, le=30)

class ComfyAudioRequest(BaseModel):
    workflow: dict[str, Any]
    prompt_node_id: str
    prompt_input: str = "text"
    text: str
    duration_seconds: float = Field(default=8, ge=1, le=180)
    output_kind: str = "audio"

class TimelineClip(BaseModel):
    id: str | None = None
    scene_id: str | None = None
    track: str = "video"
    media_kind: str
    asset_url: str
    start_seconds: float = Field(ge=0)
    duration_seconds: float = Field(gt=0, le=3600)
    volume: float = Field(default=1, ge=0, le=2)

class TimelineInput(BaseModel):
    clips: list[TimelineClip] = Field(default_factory=list)

class RenderInput(BaseModel):
    width: int = Field(default=1280, ge=320, le=1920)
    height: int = Field(default=720, ge=320, le=1920)
    fps: int = Field(default=24, ge=12, le=60)

def split_script(script: str) -> list[str]:
    pieces=[p.strip() for p in re.split(r"\n\s*\n|(?<=[.!?।])\s+(?=[A-Zअ-ह])", script) if p.strip()]
    return pieces or [script.strip()]

def character_scene_context(characters: list[dict]) -> str:
    profiles = []
    for character in characters:
        profiles.append({
            "name": character.get("name", ""),
            "role": character.get("role", ""),
            "appearance": character.get("appearance", ""),
            "clothing": character.get("clothing", ""),
            "personality": character.get("personality", ""),
            "continuity_rules": character.get("continuity_notes", ""),
            "description": character.get("description", "")
        })
    return json.dumps(profiles, ensure_ascii=False, indent=2)

def apply_character_continuity(scenes: list[dict], characters: list[dict]) -> list[dict]:
    usable = [c for c in characters if c.get("name", "").strip()]
    for scene in scenes:
        text = " ".join(str(scene.get(k, "")) for k in ("action", "dialogue", "visual_prompt", "title")).casefold()
        selected = []
        for character in usable:
            name = character["name"].strip()
            mentioned = any(str(value).casefold() == name.casefold() for value in (scene.get("characters") or []))
            if not mentioned:
                mentioned = name.casefold() in text
            if mentioned:
                selected.append(character)
        scene["characters"] = [c["name"].strip() for c in selected]
        visual_details = []
        continuity_details = []
        for character in selected:
            identity = character.get("appearance") or character.get("description")
            clothing = character.get("clothing")
            if identity or clothing:
                detail = f'{character["name"]}: ' + "; ".join(x for x in (identity, f"signature clothing: {clothing}" if clothing else None) if x)
                visual_details.append(detail)
            rules = character.get("continuity_notes")
            if rules:
                continuity_details.append(f'{character["name"]}: {rules}')
        if visual_details:
            scene["visual_prompt"] = (scene.get("visual_prompt", "").rstrip() +
                " Character identity lock — preserve these exact designs: " + " | ".join(visual_details))
        if continuity_details:
            scene["continuity_notes"] = (scene.get("continuity_notes", "").rstrip() +
                " Character continuity rules: " + " | ".join(continuity_details))
    return scenes

def fallback_scenes(script: str, characters: list[dict] | None = None) -> list[dict]:
    scenes=[]
    for n, text in enumerate(split_script(script), 1):
        scenes.append({
            "id":str(uuid.uuid4()),"number":n,"title":f"Scene {n}","location":"Unspecified",
            "time_of_day":"Unspecified","characters":[],"action":text,"emotion":"As implied by script",
            "camera":"Establishing wide shot, then natural coverage","lighting":"Motivated cinematic lighting",
            "visual_prompt":f"Cinematic film still, {text}, coherent composition, detailed environment, {APP_NAME}",
            "dialogue":text if len(text)<500 else "","duration_seconds":max(4,min(15,len(text.split())/2.5)),
            "continuity_notes":"Maintain established character identities, costumes and props across adjacent scenes."
        })
    return apply_character_continuity(scenes, characters or [])

async def make_scenes(script: str, characters: list[dict] | None = None):
    characters = characters or []
    character_context = character_scene_context(characters)
    prompt = (
        "Convert the screenplay into a JSON object with a scenes array. Each scene must contain "
        "title, location, time_of_day, characters (array of exact character names from the Character Bible), "
        "action, emotion, camera, lighting, visual_prompt, dialogue, duration_seconds, continuity_notes. "
        "Preserve the plot and screenplay language. Do not invent, rename, merge or redesign Character Bible entries. "
        "When a listed character appears, use their exact canonical name in characters. "
        "Every visual_prompt for a listed character must repeat their defining appearance and signature clothing. "
        "Keep face, hair, age range, body type, costume colors and distinguishing traits unchanged between scenes. "
        "Only change clothing when the screenplay explicitly requires a change, and explain it in continuity_notes. "
        "Respect each character's continuity_rules. Do not place a character in a scene unless the screenplay supports it. "
        "Return valid JSON only."
    )
    user_content = (
        "CHARACTER BIBLE (authoritative identity and continuity reference):\n"
        + character_context
        + "\n\nSCREENPLAY:\n"
        + script
    )
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response=await client.post(OLLAMA_URL.rstrip("/")+"/api/chat",json={
                "model":OLLAMA_MODEL,"messages":[{"role":"system","content":prompt},{"role":"user","content":user_content}],
                "stream":False,"format":"json"})
            response.raise_for_status()
            raw=response.json().get("message",{}).get("content","")
            values=json.loads(raw)
            if isinstance(values,dict): values=values.get("scenes",[])
            if not isinstance(values,list) or not values: raise ValueError("No scenes returned")
            result=[]
            for n,item in enumerate(values,1):
                if not isinstance(item, dict):
                    continue
                item={k:v for k,v in item.items() if k in {"title","location","time_of_day","characters","action","emotion","camera","lighting","visual_prompt","dialogue","duration_seconds","continuity_notes"}}
                item.setdefault("title",f"Scene {n}"); item.setdefault("visual_prompt",item.get("action","Cinematic scene"))
                result.append({"id":str(uuid.uuid4()),"number":n,"location":"Unspecified","time_of_day":"Unspecified","characters":[],"action":"","emotion":"","camera":"Wide cinematic shot","lighting":"Natural cinematic lighting","visual_prompt":"","dialogue":"","duration_seconds":5,"continuity_notes":"Maintain character identity and costume continuity.",**item})
            if not result:
                raise ValueError("No valid scenes returned")
            return apply_character_continuity(result, characters),"ollama"
    except Exception:
        return fallback_scenes(script, characters),"offline-fallback"

@app.on_event("startup")
def startup():
    init_db()

@app.get("/health")
@app.get("/api/health")
async def health():
    status={"status":"ok","database_connected":False,"database_engine":"postgresql" if DATABASE_URL else "sqlite","ollama_connected":False,"comfyui_connected":False,"generation":"local adapters"}
    try:
        with db() as con:
            con.execute("SELECT 1")
        status["database_connected"] = True
    except Exception as exc:
        status["database_error"] = str(exc)[:240]
        status["status"] = "degraded"
    async with httpx.AsyncClient(timeout=2) as client:
        try: status["ollama_connected"]=(await client.get(OLLAMA_URL.rstrip("/")+"/api/tags")).status_code==200
        except Exception: pass
        try: status["comfyui_connected"]=(await client.get(COMFYUI_URL.rstrip("/")+"/system_stats")).status_code==200
        except Exception: pass
    return status

@app.get("/api/database")
def database_status():
    try:
        with db() as con:
            con.execute("SELECT 1")
        return {"connected": True, "engine": "postgresql" if DATABASE_URL else "sqlite", "persistent": bool(DATABASE_URL)}
    except Exception as exc:
        raise HTTPException(503, f"Database connection failed: {str(exc)[:240]}")

@app.get("/api/config")
def config():
    return {"app_name":APP_NAME,"ollama_model":OLLAMA_MODEL,"ollama_url":OLLAMA_URL,"comfyui_url":COMFYUI_URL,"generation":"local-only"}

@app.get("/api/storage")
def storage_status():
    return {"provider": "vercel_blob" if BLOB_READ_WRITE_TOKEN else "local_filesystem", "connected": bool(BLOB_READ_WRITE_TOKEN), "persistent": bool(BLOB_READ_WRITE_TOKEN), "upload_limit_bytes": MAX_UPLOAD_BYTES}

@app.post("/api/projects")
def create_project(payload: ProjectInput):
    if not payload.script.strip(): raise HTTPException(400,"Story script cannot be empty")
    p={"id":str(uuid.uuid4()),"title":payload.title,"script":payload.script,"language":payload.language,"visual_style":payload.visual_style,"aspect_ratio":payload.aspect_ratio,"scenes":[],"characters":[],"created_at":now(),"updated_at":now()}
    save(p); return p

@app.get("/api/projects")
def projects(): return all_projects()

@app.get("/api/projects/{project_id}")
def project(project_id: str):
    p=get(project_id)
    if not p: raise HTTPException(404,"Project not found")
    return p

@app.post("/api/projects/{project_id}/breakdown")
async def breakdown(project_id: str):
    p=get(project_id)
    if not p: raise HTTPException(404,"Project not found")
    p["scenes"],engine=await make_scenes(p["script"], p.get("characters", [])); p["updated_at"]=now(); save(p)
    return {"project":p,"engine":engine}

@app.get("/api/projects/{project_id}/characters")
def list_characters(project_id: str):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    return p.get("characters", [])

@app.post("/api/projects/{project_id}/characters")
def create_character(project_id: str, payload: CharacterInput):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    name = payload.name.strip()
    if any(c.get("name", "").casefold() == name.casefold() for c in p.get("characters", [])):
        raise HTTPException(409, "A character with this name already exists")
    character = {"id": str(uuid.uuid4()), **payload.model_dump(), "name": name}
    p.setdefault("characters", []).append(character)
    p["updated_at"] = now()
    save(p)
    return character

@app.patch("/api/projects/{project_id}/characters/{character_id}")
def update_character(project_id: str, character_id: str, patch: CharacterPatch):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    character = next((c for c in p.get("characters", []) if c.get("id") == character_id), None)
    if not character:
        raise HTTPException(404, "Character not found")
    changes = patch.model_dump(exclude_unset=True)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise HTTPException(400, "Character name cannot be empty")
        if any(c.get("id") != character_id and c.get("name", "").casefold() == changes["name"].casefold() for c in p.get("characters", [])):
            raise HTTPException(409, "A character with this name already exists")
    character.update(changes)
    p["updated_at"] = now()
    save(p)
    return character

@app.delete("/api/projects/{project_id}/characters/{character_id}")
def delete_character(project_id: str, character_id: str):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    before = len(p.get("characters", []))
    p["characters"] = [c for c in p.get("characters", []) if c.get("id") != character_id]
    if len(p["characters"]) == before:
        raise HTTPException(404, "Character not found")
    p["updated_at"] = now()
    save(p)
    return {"deleted": True, "characters": p["characters"]}

@app.patch("/api/projects/{project_id}/scenes/{scene_id}")
def edit_scene(project_id: str, scene_id: str, patch: ScenePatch):
    p=get(project_id)
    if not p: raise HTTPException(404,"Project not found")
    scene=next((s for s in p["scenes"] if s["id"]==scene_id),None)
    if not scene: raise HTTPException(404,"Scene not found")
    scene.update(patch.model_dump(exclude_unset=True)); p["updated_at"]=now(); save(p); return scene

@app.delete("/api/projects/{project_id}/scenes/{scene_id}")
def remove_scene(project_id: str, scene_id: str):
    p=get(project_id)
    if not p: raise HTTPException(404,"Project not found")
    before=len(p["scenes"]); p["scenes"]=[s for s in p["scenes"] if s["id"]!=scene_id]
    if len(p["scenes"])==before: raise HTTPException(404,"Scene not found")
    for n,s in enumerate(p["scenes"],1): s["number"]=n
    p["updated_at"]=now(); save(p); return p["scenes"]

@app.post("/api/projects/{project_id}/scenes/reorder")
def reorder(project_id: str, ids: list[str]):
    p=get(project_id)
    if not p: raise HTTPException(404,"Project not found")
    by_id={s["id"]:s for s in p["scenes"]}
    if len(ids)!=len(by_id) or set(ids)!=set(by_id): raise HTTPException(400,"Supply every scene ID exactly once")
    p["scenes"]=[by_id[x] for x in ids]
    for n,s in enumerate(p["scenes"],1): s["number"]=n
    p["updated_at"]=now(); save(p); return p["scenes"]

@app.get("/api/projects/{project_id}/export")
def export_project(project_id: str):
    p=get(project_id)
    if not p: raise HTTPException(404,"Project not found")
    return JSONResponse(p,headers={"Content-Disposition":f'attachment; filename="{p["title"]}.json"'})

@app.post("/api/projects/{project_id}/scenes/{scene_id}/generate-image")
async def generate_scene_image(project_id: str, scene_id: str, payload: ComfyImageRequest):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    scene = next((s for s in p.get("scenes", []) if s["id"] == scene_id), None)
    if not scene:
        raise HTTPException(404, "Scene not found")
    workflow = json.loads(json.dumps(payload.workflow))
    positive_node = workflow.get(payload.positive_prompt_node_id)
    if not isinstance(positive_node, dict) or not isinstance(positive_node.get("inputs"), dict):
        raise HTTPException(400, "Positive prompt node ID is missing or has no inputs")
    if payload.positive_prompt_input not in positive_node["inputs"]:
        raise HTTPException(400, "Positive prompt input does not exist on the selected node")
    positive_node["inputs"][payload.positive_prompt_input] = scene.get("visual_prompt") or scene.get("action", "")
    if payload.model_name:
        if not payload.model_node_id:
            raise HTTPException(400, "Model node ID is required when selecting a model")
        model_node = workflow.get(payload.model_node_id)
        if not isinstance(model_node, dict) or not isinstance(model_node.get("inputs"), dict):
            raise HTTPException(400, "Model selection node ID is missing or has no inputs")
        if payload.model_input not in model_node["inputs"]:
            raise HTTPException(400, "Model input field does not exist on the selected node")
        model_node["inputs"][payload.model_input] = payload.model_name
    if payload.negative_prompt_node_id:
        negative_node = workflow.get(payload.negative_prompt_node_id)
        if not isinstance(negative_node, dict) or not isinstance(negative_node.get("inputs"), dict):
            raise HTTPException(400, "Negative prompt node ID is missing or has no inputs")
        if payload.negative_prompt_input not in negative_node["inputs"]:
            raise HTTPException(400, "Negative prompt input does not exist on the selected node")
        negative_node["inputs"][payload.negative_prompt_input] = payload.negative_prompt
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(COMFYUI_URL.rstrip("/") + "/prompt", json={
                "prompt": workflow,
                "client_id": str(uuid.uuid4())
            })
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"ComfyUI rejected the workflow: {exc.response.text[:500]}")
    except Exception as exc:
        raise HTTPException(503, f"ComfyUI is unavailable from this server: {str(exc)[:300]}")
    prompt_id = result.get("prompt_id")
    if not prompt_id:
        raise HTTPException(502, "ComfyUI did not return a prompt_id")
    scene.setdefault("image_generations", []).append({
        "prompt_id": prompt_id,
        "status": "queued",
        "created_at": now(),
        "workflow": "ComfyUI"
    })
    p["updated_at"] = now()
    save(p)
    return {"prompt_id": prompt_id, "status": "queued", "scene_id": scene_id}

@app.get("/api/projects/{project_id}/scenes/{scene_id}/images/{prompt_id}")
async def scene_image_status(project_id: str, scene_id: str, prompt_id: str):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    scene = next((s for s in p.get("scenes", []) if s["id"] == scene_id), None)
    if not scene:
        raise HTTPException(404, "Scene not found")
    job = next((j for j in scene.get("image_generations", []) if j.get("prompt_id") == prompt_id), None)
    if not job:
        raise HTTPException(404, "Image generation job not found")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(COMFYUI_URL.rstrip("/") + "/history/" + prompt_id)
            response.raise_for_status()
            history = response.json()
    except Exception as exc:
        raise HTTPException(503, f"Cannot read ComfyUI job status: {str(exc)[:300]}")
    entry = history.get(prompt_id, {})
    outputs = []
    for node_id, node_output in entry.get("outputs", {}).items():
        for image_item in node_output.get("images", []):
            outputs.append({
                "node_id": node_id,
                "filename": image_item.get("filename"),
                "subfolder": image_item.get("subfolder", ""),
                "type": image_item.get("type", "output"),
                "url": COMFYUI_URL.rstrip("/") + "/view?" + httpx.QueryParams(image_item).to_str()
            })
    status = "completed" if outputs else ("failed" if entry.get("status", {}).get("status_str") == "error" else "running")
    job.update({"status": status, "images": outputs})
    p["updated_at"] = now()
    save(p)
    return {"prompt_id": prompt_id, "status": status, "images": outputs}

@app.post("/api/projects/{project_id}/scenes/{scene_id}/generate-video")
async def generate_scene_video(project_id: str, scene_id: str, payload: ComfyVideoRequest):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    scene = next((s for s in p.get("scenes", []) if s["id"] == scene_id), None)
    if not scene:
        raise HTTPException(404, "Scene not found")
    generated_images = [
        image
        for job in scene.get("image_generations", [])
        if job.get("status") == "completed"
        for image in job.get("images", [])
    ]
    if not generated_images:
        raise HTTPException(400, "Generate a scene image with ComfyUI before creating an image-to-video clip")
    source_image = generated_images[-1]
    workflow = json.loads(json.dumps(payload.workflow))
    image_node = workflow.get(payload.image_node_id)
    prompt_node = workflow.get(payload.positive_prompt_node_id)
    if not isinstance(image_node, dict) or not isinstance(image_node.get("inputs"), dict):
        raise HTTPException(400, "Image input node ID is missing or has no inputs")
    if payload.image_input not in image_node["inputs"]:
        raise HTTPException(400, "Image input field does not exist on the selected node")
    if not isinstance(prompt_node, dict) or not isinstance(prompt_node.get("inputs"), dict):
        raise HTTPException(400, "Positive prompt node ID is missing or has no inputs")
    if payload.positive_prompt_input not in prompt_node["inputs"]:
        raise HTTPException(400, "Positive prompt input does not exist on the selected node")
    image_node["inputs"][payload.image_input] = source_image["filename"]
    motion_prompt = scene.get("action", "") + " " + scene.get("visual_prompt", "")
    prompt_node["inputs"][payload.positive_prompt_input] = (
        motion_prompt.strip() + f" Maintain the exact source character identity and costume. Target duration: {payload.duration_seconds:g} seconds."
    )
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(COMFYUI_URL.rstrip("/") + "/prompt", json={
                "prompt": workflow,
                "client_id": str(uuid.uuid4())
            })
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"ComfyUI rejected the video workflow: {exc.response.text[:500]}")
    except Exception as exc:
        raise HTTPException(503, f"ComfyUI is unavailable from this server: {str(exc)[:300]}")
    prompt_id = result.get("prompt_id")
    if not prompt_id:
        raise HTTPException(502, "ComfyUI did not return a prompt_id")
    scene.setdefault("video_generations", []).append({
        "prompt_id": prompt_id,
        "source_image": source_image,
        "duration_seconds": payload.duration_seconds,
        "status": "queued",
        "created_at": now(),
        "workflow": "ComfyUI image-to-video"
    })
    p["updated_at"] = now()
    save(p)
    return {"prompt_id": prompt_id, "status": "queued", "source_image": source_image, "duration_seconds": payload.duration_seconds}

@app.get("/api/projects/{project_id}/scenes/{scene_id}/videos/{prompt_id}")
async def scene_video_status(project_id: str, scene_id: str, prompt_id: str):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    scene = next((s for s in p.get("scenes", []) if s["id"] == scene_id), None)
    if not scene:
        raise HTTPException(404, "Scene not found")
    job = next((j for j in scene.get("video_generations", []) if j.get("prompt_id") == prompt_id), None)
    if not job:
        raise HTTPException(404, "Video generation job not found")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(COMFYUI_URL.rstrip("/") + "/history/" + prompt_id)
            response.raise_for_status()
            history = response.json()
    except Exception as exc:
        raise HTTPException(503, f"Cannot read ComfyUI video job status: {str(exc)[:300]}")
    entry = history.get(prompt_id, {})
    outputs = []
    for node_id, node_output in entry.get("outputs", {}).items():
        for media in node_output.get("videos", []) + node_output.get("gifs", []):
            outputs.append({
                "node_id": node_id,
                "filename": media.get("filename"),
                "subfolder": media.get("subfolder", ""),
                "type": media.get("type", "output"),
                "url": COMFYUI_URL.rstrip("/") + "/view?" + httpx.QueryParams(media).to_str()
            })
    status = "completed" if outputs else ("failed" if entry.get("status", {}).get("status_str") == "error" else "running")
    job.update({"status": status, "outputs": outputs})
    p["updated_at"] = now()
    save(p)
    return {"prompt_id": prompt_id, "status": status, "outputs": outputs}


@app.post("/api/projects/{project_id}/scenes/{scene_id}/generate-audio")
async def generate_scene_audio(project_id: str, scene_id: str, payload: ComfyAudioRequest):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    scene = next((s for s in p.get("scenes", []) if s["id"] == scene_id), None)
    if not scene:
        raise HTTPException(404, "Scene not found")
    workflow = json.loads(json.dumps(payload.workflow))
    prompt_node = workflow.get(payload.prompt_node_id)
    if not isinstance(prompt_node, dict) or not isinstance(prompt_node.get("inputs"), dict):
        raise HTTPException(400, "Audio prompt node ID is missing or has no inputs")
    if payload.prompt_input not in prompt_node["inputs"]:
        raise HTTPException(400, "Audio prompt input does not exist on the selected node")
    prompt_node["inputs"][payload.prompt_input] = payload.text
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(COMFYUI_URL.rstrip("/") + "/prompt", json={
                "prompt": workflow,
                "client_id": str(uuid.uuid4())
            })
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"ComfyUI rejected the audio workflow: {exc.response.text[:500]}")
    except Exception as exc:
        raise HTTPException(503, f"ComfyUI is unavailable from this server: {str(exc)[:300]}")
    prompt_id = result.get("prompt_id")
    if not prompt_id:
        raise HTTPException(502, "ComfyUI did not return a prompt_id")
    scene.setdefault("audio_generations", []).append({
        "prompt_id": prompt_id,
        "text": payload.text,
        "duration_seconds": payload.duration_seconds,
        "output_kind": payload.output_kind,
        "status": "queued",
        "created_at": now()
    })
    p["updated_at"] = now()
    save(p)
    return {"prompt_id": prompt_id, "status": "queued"}

@app.get("/api/projects/{project_id}/scenes/{scene_id}/audio/{prompt_id}")
async def scene_audio_status(project_id: str, scene_id: str, prompt_id: str):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    scene = next((s for s in p.get("scenes", []) if s["id"] == scene_id), None)
    if not scene:
        raise HTTPException(404, "Scene not found")
    job = next((j for j in scene.get("audio_generations", []) if j.get("prompt_id") == prompt_id), None)
    if not job:
        raise HTTPException(404, "Audio generation job not found")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(COMFYUI_URL.rstrip("/") + "/history/" + prompt_id)
            response.raise_for_status()
            history = response.json()
    except Exception as exc:
        raise HTTPException(503, f"Cannot read ComfyUI audio job status: {str(exc)[:300]}")
    entry = history.get(prompt_id, {})
    outputs = []
    for node_id, node_output in entry.get("outputs", {}).items():
        for media_key in ("audio", "files"):
            for media in node_output.get(media_key, []):
                if isinstance(media, dict) and media.get("filename"):
                    outputs.append({
                        "node_id": node_id,
                        "filename": media.get("filename"),
                        "subfolder": media.get("subfolder", ""),
                        "type": media.get("type", "output"),
                        "url": COMFYUI_URL.rstrip("/") + "/view?" + httpx.QueryParams(media).to_str()
                    })
    status = "completed" if outputs else ("failed" if entry.get("status", {}).get("status_str") == "error" else "running")
    job.update({"status": status, "outputs": outputs})
    p["updated_at"] = now()
    save(p)
    return {"prompt_id": prompt_id, "status": status, "outputs": outputs}

@app.put("/api/assets/{filename}")
async def upload_media(filename: str, request: Request):
    safe_name = Path(filename).name
    if safe_name != filename or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}", safe_name):
        raise HTTPException(400, "Invalid filename")
    suffix = Path(safe_name).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg"}:
        raise HTTPException(415, "Unsupported media type")
    body = await request.body()
    if not body or len(body) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File is empty or exceeds the 100 MB upload limit")
    content_type = request.headers.get("content-type") or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    if BLOB_READ_WRITE_TOKEN:
        blob_path = f"story-to-video/assets/{uuid.uuid4().hex}/{safe_name}"
        try:
            uploaded = upload_blob(blob_path, body, content_type)
        except RuntimeError as exc:
            raise HTTPException(502, str(exc))
        return {"filename": safe_name, "url": uploaded["url"], "pathname": uploaded.get("pathname", blob_path), "bytes": len(body), "storage": "vercel_blob"}
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    target = (MEDIA_ROOT / safe_name).resolve()
    if MEDIA_ROOT not in target.parents:
        raise HTTPException(400, "Invalid upload path")
    target.write_bytes(body)
    return {"filename": safe_name, "url": f"/media/{safe_name}", "bytes": len(body), "storage": "local_filesystem"}

@app.get("/media/{filename}")
def get_media(filename: str):
    safe_name = Path(filename).name
    target = (MEDIA_ROOT / safe_name).resolve()
    if MEDIA_ROOT not in target.parents or not target.is_file():
        raise HTTPException(404, "Media asset not found")
    return FileResponse(target)

@app.post("/api/projects/{project_id}/render")
def render_project(project_id: str, payload: RenderInput):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    clips = p.get("timeline", {}).get("clips", [])
    if not clips:
        raise HTTPException(400, "Add media clips to the timeline before rendering")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    RENDER_ROOT.mkdir(parents=True, exist_ok=True)
    project_dir = (RENDER_ROOT / project_id).resolve()
    if RENDER_ROOT not in project_dir.parents:
        raise HTTPException(400, "Invalid project render path")
    project_dir.mkdir(parents=True, exist_ok=True)
    output = project_dir / f"{uuid.uuid4().hex}.mp4"
    inputs = []
    filters = []
    video_labels = []
    audio_labels = []
    duration = max(float(c["start_seconds"]) + float(c["duration_seconds"]) for c in clips)
    command = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i",
        f"color=c=black:s={payload.width}x{payload.height}:r={payload.fps}:d={duration}"
    ]
    cache_dir = (MEDIA_ROOT / "render-cache" / project_id).resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    for clip in clips:
        url = str(clip.get("asset_url", ""))
        source = materialize_asset(url, cache_dir)
        media_kind = clip.get("media_kind")
        start = float(clip["start_seconds"])
        length = float(clip["duration_seconds"])
        if media_kind in {"image", "video"}:
            if media_kind == "image":
                command += ["-loop", "1", "-t", str(length), "-i", str(source)]
            else:
                command += ["-stream_loop", "-1", "-t", str(length), "-i", str(source)]
            inputs.append((media_kind, clip, len(inputs) + 1))
        elif media_kind in {"voice", "music", "sfx"}:
            command += ["-i", str(source)]
            inputs.append((media_kind, clip, len(inputs) + 1))
    if not inputs:
        raise HTTPException(400, "No renderable media clips found")
    filters.append("[0:v]setpts=PTS-STARTPTS[base0]")
    base = "base0"
    video_index = 0
    for media_kind, clip, input_index in inputs:
        start = float(clip["start_seconds"])
        length = float(clip["duration_seconds"])
        end = start + length
        if media_kind in {"image", "video"}:
            label = f"v{video_index}"
            filters.append(
                f"[{input_index}:v]scale={payload.width}:{payload.height}:force_original_aspect_ratio=decrease,"
                f"pad={payload.width}:{payload.height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                f"trim=duration={length},setpts=PTS-STARTPTS+{start}/TB[{label}]"
            )
            next_base = f"base{video_index+1}"
            filters.append(f"[{base}][{label}]overlay=0:0:enable='between(t,{start},{end})'[{next_base}]")
            base = next_base
            video_index += 1
        else:
            label = f"a{len(audio_labels)}"
            delay = int(start * 1000)
            volume = float(clip.get("volume", 1))
            filters.append(
                f"[{input_index}:a]atrim=duration={length},asetpts=PTS-STARTPTS,"
                f"volume={volume},adelay={delay}|{delay}[{label}]"
            )
            audio_labels.append(label)
    if audio_labels:
        joined = "".join(f"[{label}]" for label in audio_labels)
        filters.append(f"{joined}amix=inputs={len(audio_labels)}:duration=longest:dropout_transition=2[aout]")
        command += ["-filter_complex", ";".join(filters), "-map", f"[{base}]", "-map", "[aout]"]
    else:
        command += ["-filter_complex", ";".join(filters), "-map", f"[{base}]"]
    command += ["-t", str(duration), "-r", str(payload.fps), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    if audio_labels:
        command += ["-c:a", "aac", "-shortest"]
    command += [str(output)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=900, check=False)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Render exceeded the 15-minute execution limit")
    if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
        detail = (result.stderr or "FFmpeg did not produce an output file")[-1800:]
        raise HTTPException(500, f"FFmpeg render failed: {detail}")
    if BLOB_READ_WRITE_TOKEN:
        blob_path = f"story-to-video/renders/{project_id}/{output.name}"
        try:
            uploaded = upload_blob(blob_path, output.read_bytes(), "video/mp4")
        except RuntimeError as exc:
            raise HTTPException(502, str(exc))
        render_url = uploaded["url"]
        storage = "vercel_blob"
    else:
        render_url = f"/api/projects/{project_id}/renders/{output.name}"
        storage = "local_filesystem"
    return {
        "status": "completed",
        "filename": output.name,
        "url": render_url,
        "duration_seconds": duration,
        "bytes": output.stat().st_size,
        "storage": storage,
        "ffmpeg": "imageio-ffmpeg"
    }

@app.get("/api/projects/{project_id}/renders/{filename}")
def download_render(project_id: str, filename: str):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    safe_name = Path(filename).name
    target = (RENDER_ROOT / project_id / safe_name).resolve()
    project_dir = (RENDER_ROOT / project_id).resolve()
    if project_dir not in target.parents or not target.is_file() or target.suffix.lower() != ".mp4":
        raise HTTPException(404, "Rendered video not found")
    return FileResponse(target, media_type="video/mp4", filename=f"{p.get('title','story')}.mp4")

@app.get("/api/render-capabilities")
def render_capabilities():
    return {"ffmpeg_available": True, "binary": "imageio-ffmpeg", "supported_tracks": ["video", "image", "voice", "music", "sfx"], "upload_limit_bytes": MAX_UPLOAD_BYTES, "media_storage": "vercel_blob" if BLOB_READ_WRITE_TOKEN else "local_filesystem", "persistent_media": bool(BLOB_READ_WRITE_TOKEN)}

@app.get("/api/projects/{project_id}/timeline")
def get_timeline(project_id: str):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    return p.get("timeline", {"clips": []})

@app.put("/api/projects/{project_id}/timeline")
def save_timeline(project_id: str, payload: TimelineInput):
    p = get(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    valid_scene_ids = {scene["id"] for scene in p.get("scenes", [])}
    clips = []
    for clip in payload.clips:
        if clip.scene_id and clip.scene_id not in valid_scene_ids:
            raise HTTPException(400, f"Unknown scene_id: {clip.scene_id}")
        if clip.media_kind not in {"image", "video", "voice", "music", "sfx"}:
            raise HTTPException(400, f"Unsupported media_kind: {clip.media_kind}")
        item = clip.model_dump()
        item["id"] = item.get("id") or str(uuid.uuid4())
        clips.append(item)
    clips.sort(key=lambda item: (item["track"], item["start_seconds"]))
    p["timeline"] = {"clips": clips, "duration_seconds": max(
        (c["start_seconds"] + c["duration_seconds"] for c in clips), default=0
    )}
    p["updated_at"] = now()
    save(p)
    return p["timeline"]

@app.get("/api/dashboard")
def dashboard():
    items=all_projects()
    total_scenes=sum(len(p.get("scenes",[])) for p in items)
    return {
        "total_projects":len(items),
        "total_scenes":total_scenes,
        "projects_with_scenes":sum(1 for p in items if p.get("scenes")),
        "draft_projects":sum(1 for p in items if not p.get("scenes")),
        "recent_projects":items[:6],
        "capabilities":{"script_breakdown":True,"scene_editor":True,"character_bible":True,"comfyui_image_workflow_adapter":True,"comfyui_video_workflow_adapter":True,"comfyui_audio_workflow_adapter":True,"multi_track_timeline":True,"ffmpeg_mp4_rendering":True,"project_export":True}
    }

@app.get("/",response_class=HTMLResponse)
def home():
    return HTMLResponse("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Story to Cinema — Dashboard</title>
<style>
:root{color-scheme:dark;--bg:#0b0e13;--side:#10151d;--panel:#151c26;--panel2:#192331;--line:#283545;--text:#edf2f8;--muted:#8f9daf;--gold:#e4b77c;--green:#8bd5ad;--red:#e58c8c;--blue:#91b8ee}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px Inter,Segoe UI,system-ui,sans-serif}button,input,textarea,select{font:inherit}button{cursor:pointer;border:1px solid var(--line);background:#202b39;color:var(--text);padding:10px 13px;border-radius:7px}button:hover{border-color:var(--gold)}button:disabled{opacity:.5;cursor:not-allowed}.primary{background:var(--gold);color:#17130e;border-color:var(--gold);font-weight:750}.shell{display:grid;grid-template-columns:238px minmax(0,1fr);min-height:100vh}.sidebar{background:var(--side);border-right:1px solid var(--line);padding:24px 15px;display:flex;flex-direction:column}.logo{font-size:13px;font-weight:850;letter-spacing:1.8px;color:var(--gold);padding:4px 12px 30px}.logo span{display:block;color:var(--muted);font-weight:500;letter-spacing:1px;font-size:10px;margin-top:7px}.navlabel{font-size:10px;color:#637286;letter-spacing:1.5px;padding:12px}.nav{display:flex;align-items:center;gap:12px;width:100%;text-align:left;background:transparent;border-color:transparent;color:#aeb9c8;margin:3px 0}.nav.active,.nav:hover{background:#202a36;border-color:#344354;color:#fff}.nav .ico{width:20px;text-align:center;color:var(--gold)}.sidebottom{margin-top:auto;border-top:1px solid var(--line);padding:16px 10px 0;color:var(--muted);font-size:11px;line-height:1.7}.main{min-width:0;padding:28px 34px 50px;max-width:1600px;width:100%;margin:0 auto}.topbar{display:flex;justify-content:space-between;align-items:center;gap:20px;margin-bottom:32px}.crumb{font-size:11px;color:var(--muted);letter-spacing:1.5px}.topactions{display:flex;gap:9px;align-items:center}.avatar{width:34px;height:34px;border-radius:50%;background:#344153;color:var(--gold);display:grid;place-items:center;font-weight:800}.view{display:none}.view.active{display:block}h1{font-size:29px;letter-spacing:-.7px;margin:8px 0}.lead{color:var(--muted);margin:0 0 24px}.eyebrow{font-size:10px;color:var(--gold);letter-spacing:1.7px;font-weight:750}.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:24px 0}.card{background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:18px}.stathead{display:flex;justify-content:space-between;color:var(--muted);font-size:12px}.statnum{font-size:29px;font-weight:750;margin-top:14px}.statfoot{font-size:11px;color:var(--muted);margin-top:5px}.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--green);margin-right:6px}.dashgrid{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(270px,.85fr);gap:16px}.sectionhead{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}.sectionhead h2{font-size:15px;margin:0}.projectlist{display:flex;flex-direction:column;gap:9px}.projectrow{display:flex;align-items:center;gap:13px;padding:13px;background:#111821;border:1px solid #263343;border-radius:8px;cursor:pointer}.projectrow:hover{border-color:#a27d55}.fileicon{width:37px;height:37px;display:grid;place-items:center;background:#263344;border-radius:8px;color:var(--gold);font-size:17px}.projectmeta{flex:1;min-width:0}.projectname{font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.projectsub{font-size:11px;color:var(--muted);margin-top:5px}.pill{font-size:10px;border:1px solid #355342;color:var(--green);padding:4px 8px;border-radius:20px}.pill.draft{border-color:#62543d;color:var(--gold)}.quick{background:linear-gradient(145deg,#252c34,#171e27);border:1px solid #4b443a}.quick h2{font-size:18px;margin:10px 0}.quick p{color:var(--muted);line-height:1.6;font-size:12px}.quick button{width:100%;margin-top:12px}.service{display:flex;justify-content:space-between;padding:11px 0;border-bottom:1px solid #273342;color:var(--muted);font-size:12px}.service:last-child{border:0}.good{color:var(--green)}.bad{color:var(--red)}.roadmap{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:16px}.roaditem{background:#111821;border:1px solid var(--line);padding:13px;border-radius:8px}.roaditem strong{display:block;font-size:12px;margin-bottom:6px}.roaditem span{font-size:10px;color:var(--muted)}.workspace{display:grid;grid-template-columns:minmax(280px,.75fr) minmax(0,1.25fr);gap:16px}.field{display:block;font-size:10px;color:var(--muted);letter-spacing:1px;margin:14px 0}.field input,.field textarea,.field select{display:block;width:100%;margin-top:7px;background:#0c121a;color:var(--text);border:1px solid var(--line);padding:12px;border-radius:7px;outline:none}.field textarea{min-height:230px;resize:vertical;line-height:1.6}.field input:focus,.field textarea:focus{border-color:var(--gold)}.scene{background:#111821;border:1px solid var(--line);border-radius:9px;padding:15px;margin-bottom:12px}.scenehead{display:flex;justify-content:space-between;align-items:center;color:var(--gold);font-size:10px;letter-spacing:1.2px}.scene label{margin:10px 0}.scene textarea{min-height:75px}.two{display:grid;grid-template-columns:1fr 1fr;gap:10px}.empty{border:1px dashed #3b4a5d;border-radius:9px;padding:35px;text-align:center;color:var(--muted);line-height:1.7}.muted{color:var(--muted)}.toolsgrid{display:grid;grid-template-columns:repeat(2,1fr);gap:14px}.toolcard h3{font-size:14px;margin:0 0 8px}.toolcard p{font-size:12px;color:var(--muted);line-height:1.6}.tag{font-size:10px;color:var(--gold);border:1px solid #64513b;border-radius:20px;padding:4px 8px}.timeline-track{display:grid;grid-template-columns:90px minmax(0,1fr);gap:10px;align-items:center;padding:9px 0;border-bottom:1px solid var(--line)}.timeline-track-name{font-size:11px;color:var(--muted);text-transform:uppercase}.timeline-lane{position:relative;min-height:42px;background:#0d141d;border:1px solid #263343;border-radius:6px;overflow:hidden}.timeline-clip{position:absolute;top:5px;height:30px;min-width:34px;border:1px solid #9b784f;background:#4c3b2a;color:#fff1dd;border-radius:5px;padding:6px 8px;font-size:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.timeline-ruler{display:flex;justify-content:space-between;color:var(--muted);font-size:10px;padding:5px 0 8px 100px}.timeline-actions{display:flex;gap:6px;align-items:center}.timeline-actions button{padding:5px 8px;font-size:10px}
.toast{position:fixed;bottom:22px;right:22px;background:#263544;border:1px solid #53667b;border-radius:8px;padding:13px 18px;display:none;z-index:5;max-width:360px}.toolbar{display:flex;gap:8px;flex-wrap:wrap}.divider{border:0;border-top:1px solid var(--line);margin:18px 0}
@media(max-width:1050px){.stats{grid-template-columns:repeat(2,1fr)}.dashgrid{grid-template-columns:1fr}.workspace{grid-template-columns:1fr}}@media(max-width:720px){.shell{grid-template-columns:1fr}.sidebar{padding:12px;position:static}.logo{padding:5px 8px 12px}.sidebar nav{display:flex;flex-wrap:wrap}.navlabel,.sidebottom{display:none}.nav{width:auto;margin:0 3px;padding:8px}.main{padding:20px 14px}.topbar{margin-bottom:22px}.stats{gap:8px}.card{padding:13px}.statnum{font-size:23px}.roadmap,.toolsgrid{grid-template-columns:1fr}.projectrow{gap:8px}}
</style></head><body>
<div class="shell"><aside class="sidebar"><div class="logo">STORY TO CINEMA<span>CREATOR WORKSPACE</span></div><div class="navlabel">WORKSPACE</div><nav>
<button class="nav active" data-view="dashboard"><span class="ico">▦</span>Dashboard</button>
<button class="nav" data-view="studio"><span class="ico">✦</span>Story Studio</button>
<button class="nav" data-view="projects"><span class="ico">▤</span>My Projects</button>
<button class="nav" data-view="testing"><span class="ico">⌘</span>Test Center</button>
</nav><div class="navlabel">SYSTEM</div><nav><button class="nav" data-view="pipeline"><span class="ico">◈</span>Production Pipeline</button></nav><div class="sidebottom">LOCAL-FIRST AI WORKFLOW<br><span id="sideStatus">Checking service…</span><br>Build 0.3 · Dashboard Preview</div></aside>
<main class="main"><header class="topbar"><div><div class="crumb">STORY TO CINEMA / <span id="crumb">OVERVIEW</span></div></div><div class="topactions"><button onclick="refreshAll()">↻ Refresh</button><button class="primary" onclick="show('studio')">+ New project</button><div class="avatar">SC</div></div></header>
<section class="view active" id="dashboard"><div class="eyebrow">CREATOR OVERVIEW</div><h1>Your production dashboard</h1><p class="lead">Manage stories, inspect scene breakdowns and test the current build.</p>
<div class="stats"><div class="card"><div class="stathead">Total projects <span>▤</span></div><div class="statnum" id="statProjects">—</div><div class="statfoot">Saved in this deployment</div></div><div class="card"><div class="stathead">Scenes created <span>▦</span></div><div class="statnum" id="statScenes">—</div><div class="statfoot">Across all projects</div></div><div class="card"><div class="stathead">Projects with scenes <span>◈</span></div><div class="statnum" id="statReady">—</div><div class="statfoot">Scene breakdown complete</div></div><div class="card"><div class="stathead">App status <span>●</span></div><div class="statnum" style="font-size:21px;color:var(--green)" id="statStatus">ONLINE</div><div class="statfoot">Render web service</div></div></div>
<div class="dashgrid"><div class="card"><div class="sectionhead"><h2>Recent projects</h2><button onclick="show('projects')">View all →</button></div><div class="projectlist" id="recentProjects"><div class="empty">Loading projects…</div></div></div>
<div style="display:flex;flex-direction:column;gap:14px"><div class="card quick"><div class="eyebrow">START CREATING</div><h2>Have a story in mind?</h2><p>Start with a screenplay. The studio can break it into editable scenes and visual prompts.</p><button class="primary" onclick="show('studio')">Open Story Studio →</button></div><div class="card"><div class="sectionhead"><h2>Service connections</h2><span class="tag">LIVE CHECK</span></div><div class="service"><span>Web application</span><b class="good">Online</b></div><div class="service"><span>Ollama local AI</span><b id="ollamaStatus">Checking</b></div><div class="service"><span>ComfyUI images</span><b id="comfyStatus">Checking</b></div><div class="service"><span>Video renderer</span><b class="bad">Not configured</b></div></div></div></div>
<div class="card" style="margin-top:16px"><div class="sectionhead"><h2>Development roadmap</h2><button onclick="show('pipeline')">Open pipeline →</button></div><div class="roadmap"><div class="roaditem"><strong>01 · Script to scenes</strong><span class="good">Implemented</span></div><div class="roaditem"><strong>02 · Character consistency</strong><span class="good">Implemented · Character Bible</span></div><div class="roaditem"><strong>03 · Scene image generation</strong><span>ComfyUI adapter · endpoint required</span></div><div class="roaditem"><strong>04 · Video generation</strong><span>ComfyUI adapter · video workflow required</span></div><div class="roaditem"><strong>05 · Voice, music and SFX</strong><span>ComfyUI audio adapter · workflow required</span></div><div class="roaditem"><strong>06 · Timeline and MP4 export</strong><span class="good">Timeline and FFmpeg render implemented</span></div></div></div>
</section>
<section class="view" id="studio"><div class="eyebrow">CREATION WORKSPACE</div><h1>Story Studio</h1><p class="lead">Create a project, generate its scene breakdown, and edit every scene.</p><div class="workspace"><div class="card"><h2>New screenplay</h2><label class="field">PROJECT NAME<input id="title" value="Untitled Story"></label><label class="field">SCRIPT / STORY<textarea id="script" placeholder="Paste your story here. Hindi, Hinglish and English are supported."></textarea></label><div class="two"><label class="field">VISUAL STYLE<select id="style"><option>Cinematic realism</option><option>Photorealistic</option><option>Animation</option><option>Documentary</option></select></label><label class="field">ASPECT RATIO<select id="ratio"><option>16:9</option><option>9:16</option><option>1:1</option></select></label></div><button class="primary" id="make" style="width:100%" onclick="createProject()">＋ Create project</button><button id="breakdown" style="width:100%;margin-top:8px" onclick="generateBreakdown()" disabled>✦ Generate scene breakdown</button><p class="muted" style="font-size:11px;margin-top:12px">Project creation saves your screenplay first. Scene breakdown can be generated separately and retried without losing the project.</p></div><div class="card"><div class="sectionhead"><h2>Scene editor</h2><div class="toolbar"><button id="export" disabled onclick="exportProject()">Export JSON ↓</button><button onclick="show('projects')">Projects</button></div></div><div id="board" class="empty">Create a project or open one from My Projects. Your editable scene cards will appear here.</div></div></div>
<div class="card" style="margin-top:16px">
  <div class="sectionhead"><h2>Character Bible</h2><span class="tag">CONTINUITY PROFILES</span></div>
  <p class="muted" style="font-size:12px">Define recurring characters once. Keep appearance, costume and personality notes consistent across scenes.</p>
  <div class="two">
    <label class="field">CHARACTER NAME<input id="charName" placeholder="e.g. Aarav"></label>
    <label class="field">ROLE<input id="charRole" placeholder="e.g. Protagonist"></label>
  </div>
  <div class="two">
    <label class="field">APPEARANCE<input id="charAppearance" placeholder="Age range, face, hair, build, distinguishing traits"></label>
    <label class="field">CLOTHING<input id="charClothing" placeholder="Signature outfit, colors, accessories"></label>
  </div>
  <div class="two">
    <label class="field">PERSONALITY<input id="charPersonality" placeholder="Temperament and mannerisms"></label>
    <label class="field">VOICE<input id="charVoice" placeholder="Voice qualities and speaking style"></label>
  </div>
  <label class="field">CHARACTER DESCRIPTION<textarea id="charDescription" style="min-height:70px" placeholder="Background, motivations and defining details"></textarea></label>
  <label class="field">CONTINUITY RULES<textarea id="charContinuity" style="min-height:70px" placeholder="Details that must not change between scenes"></textarea></label>
  <div class="toolbar"><button class="primary" onclick="addCharacter()">+ Add character</button><span class="muted" id="charHint">Save a project first to create its character bible.</span></div>
  <div id="characterList" class="projectlist" style="margin-top:14px"><div class="empty">Open or create a project to manage character profiles.</div></div>
</div></section>
<section class="view" id="projects"></div>
<div class="card" style="margin-top:16px"><div class="sectionhead"><h2>Generation Workflow Settings</h2><span class="tag">COMFYUI API</span></div>
<p class="muted" style="font-size:12px">Paste ComfyUI API-format workflows. Model/checkpoint and sampler selection are configured in the workflow graph.</p>
<div class="two">
<label class="field">IMAGE WORKFLOW JSON<textarea id="imageWorkflow" style="min-height:120px"></textarea></label>
<label class="field">IMAGE NODE SETTINGS<input id="imagePromptNode" placeholder="Positive prompt node ID"><input id="imagePromptInput" value="text"><input id="imageNegativeNode" placeholder="Optional negative prompt node ID"><input id="imageModelNode" placeholder="Checkpoint/model node ID"><input id="imageModelInput" value="ckpt_name" placeholder="Model input name"><input id="imageModelName" placeholder="Model/checkpoint filename (optional)"></label>
<label class="field">IMAGE-TO-VIDEO WORKFLOW JSON<textarea id="videoWorkflow" style="min-height:120px"></textarea></label>
<label class="field">VIDEO NODE SETTINGS<input id="videoImageNode" placeholder="Image input node ID"><input id="videoImageInput" value="image"><input id="videoPromptNode" placeholder="Motion prompt node ID"><input id="videoPromptInput" value="text"></label>
<label class="field">AUDIO WORKFLOW JSON<textarea id="audioWorkflow" style="min-height:120px"></textarea></label>
<label class="field">AUDIO NODE SETTINGS<input id="audioPromptNode" placeholder="Audio text node ID"><input id="audioPromptInput" value="text"><select id="audioKind"><option value="audio">Audio</option><option value="voice">Voice / narration</option><option value="music">Music</option><option value="sfx">Sound effect</option></select></label>
</div><div class="toolbar"><button onclick="saveWorkflowSettings()">Validate workflow settings</button><button onclick="testComfyWorkflow()">Test ComfyUI</button><span id="workflowStatus" class="muted">Not configured</span></div></div>
<div class="card" style="margin-top:16px"><div class="sectionhead"><h2>Multi-track Timeline</h2><span class="tag">EDIT & EXPORT</span></div>
<div class="two"><label class="field">MEDIA FILE<input type="file" id="timelineFile"></label><label class="field">TRACK TYPE<select id="timelineKind"><option value="video">Video</option><option value="image">Image</option><option value="voice">Voice</option><option value="music">Music</option><option value="sfx">SFX</option></select></label>
<label class="field">START (SECONDS)<input type="number" id="timelineStart" min="0" step="0.1" value="0"></label><label class="field">DURATION (SECONDS)<input type="number" id="timelineDuration" min="0.1" step="0.1" value="5"></label><label class="field">VOLUME<input type="number" id="timelineVolume" min="0" max="2" step="0.1" value="1"></label></div>
<div class="toolbar"><button onclick="uploadTimelineAsset()">Upload and add clip</button><button onclick="loadTimeline()">Reload</button><button class="primary" onclick="renderTimeline()">Render MP4</button></div><div id="timelineBoard" class="projectlist" style="margin-top:14px"></div><div id="renderResult" style="margin-top:14px"></div></div>
</section>
<section class="view" id="projects"><div class="eyebrow">YOUR LIBRARY</div><h1>My Projects</h1><p class="lead">Open, inspect and continue saved screenplay projects.</p><div class="card"><div class="sectionhead"><h2>All saved projects</h2><button onclick="loadProjects()">↻ Reload</button></div><div class="projectlist" id="allProjects"><div class="empty">Loading…</div></div></div></section>
<section class="view" id="testing"><div class="eyebrow">BUILD VERIFICATION</div><h1>Test Center</h1><p class="lead">Check the deployed app and identify which generation components are available.</p><div class="toolsgrid"><div class="card toolcard"><h3>API health check</h3><p>Checks whether the FastAPI service is responding.</p><span class="tag" id="testApi">Not tested</span><hr class="divider"><button onclick="runTests()">Run health test</button></div><div class="card toolcard"><h3>Ollama connection</h3><p>Checks whether the configured Ollama endpoint is reachable from this deployment.</p><span class="tag" id="testOllama">Not tested</span><hr class="divider"><button onclick="runTests()">Test connection</button></div><div class="card toolcard"><h3>Project API</h3><p>Checks whether the project listing endpoint returns a valid response.</p><span class="tag" id="testProjects">Not tested</span><hr class="divider"><button onclick="runTests()">Test project API</button></div><div class="card toolcard"><h3>Video generation</h3><p>The current build has not yet integrated a video model or FFmpeg assembly pipeline.</p><span class="tag">Not implemented</span><hr class="divider"><button disabled>Unavailable in this build</button></div></div><div class="card" style="margin-top:16px"><h2>Test output</h2><pre id="testOutput" class="muted" style="white-space:pre-wrap;line-height:1.7">Run a test to see the response details here.</pre></div></section>
<section class="view" id="pipeline"><div class="eyebrow">PRODUCTION WORKFLOW</div><h1>Production Pipeline</h1><p class="lead">Current implementation status and the remaining steps to MP4 output.</p><div class="card"><div class="roadmap"><div class="roaditem"><strong>01 · Script ingestion</strong><span class="good">Working · project API</span></div><div class="roaditem"><strong>02 · Scene breakdown</strong><span class="good">Working · Ollama / fallback</span></div><div class="roaditem"><strong>03 · Scene editing</strong><span class="good">Working · edit / reorder / delete</span></div><div class="roaditem"><strong>04 · Character bible</strong><span class="good">Implemented · profile CRUD and scene prompt injection</span></div><div class="roaditem"><strong>05 · Image generation</strong><span>ComfyUI adapter implemented · needs reachable ComfyUI</span></div><div class="roaditem"><strong>06 · Video clips</strong><span>Image-to-video adapter implemented · workflow required</span></div><div class="roaditem"><strong>07 · Narration and sound</strong><span>Audio workflow adapter implemented · workflow required</span></div><div class="roaditem"><strong>08 · Final render</strong><span class="good">Multi-track FFmpeg render implemented</span></div><div class="roaditem"><strong>09 · Export MP4</strong><span class="good">MP4 preview and download implemented</span></div></div></div><div class="card" style="margin-top:16px"><h2>Deployment environment</h2><div class="service"><span>Hosting</span><b>Render · Singapore · Free</b></div><div class="service"><span>Backend</span><b>Python / FastAPI</b></div><div class="service"><span>Database</span><b>Neon PostgreSQL · persistent</b></div><div class="service"><span>Media storage</span><b>Vercel Blob · configure Render token</b></div><div class="service"><span>Source control</span><b>GitHub · main branch</b></div></div></section>
</main></div><div class="toast" id="toast"></div>
<script>
let current=null,projectsCache=[];const $=id=>document.getElementById(id);const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function api(url,opts={}){let r=await fetch(url,{headers:{'Content-Type':'application/json'},...opts});let raw=await r.text(),d={};try{d=raw?JSON.parse(raw):{}}catch{d={detail:raw||r.statusText}}if(!r.ok)throw Error(d.detail||r.statusText);return d}function toast(s){$('toast').textContent=s;$('toast').style.display='block';setTimeout(()=>$('toast').style.display='none',3500)}
function show(id){document.querySelectorAll('.view').forEach(v=>v.classList.toggle('active',v.id===id));document.querySelectorAll('.nav').forEach(v=>v.classList.toggle('active',v.dataset.view===id));$('crumb').textContent=id.toUpperCase();if(id==='projects')loadProjects();if(id==='dashboard')refreshAll()}
document.querySelectorAll('.nav').forEach(b=>b.addEventListener('click',()=>show(b.dataset.view)));
function projectRow(p){let count=(p.scenes||[]).length;return '<div class="projectrow" onclick="openProject(\''+p.id+'\')"><div class="fileicon">▤</div><div class="projectmeta"><div class="projectname">'+esc(p.title)+'</div><div class="projectsub">'+count+' scenes · Updated '+new Date(p.updated_at).toLocaleString()+'</div></div><span class="pill '+(count?'':'draft')+'">'+(count?'SCENES READY':'DRAFT')+'</span></div>'}
async function refreshAll(){try{let [d,h]=await Promise.all([api('/api/dashboard'),api('/health')]);projectsCache=d.recent_projects||[];$('statProjects').textContent=d.total_projects;$('statScenes').textContent=d.total_scenes;$('statReady').textContent=d.projects_with_scenes;$('statStatus').textContent='ONLINE';$('ollamaStatus').textContent=h.ollama_connected?'Connected':'Offline';$('ollamaStatus').className=h.ollama_connected?'good':'bad';$('comfyStatus').textContent=h.comfyui_connected?'Connected':'Offline';$('comfyStatus').className=h.comfyui_connected?'good':'bad';$('sideStatus').innerHTML='<span class="good">● Service online</span>';let html=projectsCache.length?projectsCache.map(projectRow).join(''):'<div class="empty">No projects yet.<br>Start your first story using the New project button.</div>';$('recentProjects').innerHTML=html}catch(e){$('statStatus').textContent='ERROR';$('sideStatus').textContent='API check failed';toast(e.message)}}
async function loadProjects(){try{projectsCache=await api('/api/projects');$('allProjects').innerHTML=projectsCache.length?projectsCache.map(projectRow).join(''):'<div class="empty">No projects yet. Create your first screenplay project.</div>'}catch(e){toast(e.message)}}
async function createProject(){let script=$('script').value.trim();if(!script)return toast('Paste a story first.');$('make').disabled=true;$('make').textContent='Creating project…';try{current=await api('/api/projects',{method:'POST',body:JSON.stringify({title:$('title').value.trim()||'Untitled Story',script,visual_style:$('style').value,aspect_ratio:$('ratio').value})});$('breakdown').disabled=false;renderScenes();await loadCharacters();await loadTimeline();$('export').disabled=false;show('studio');toast('Project saved. Generate its scene breakdown when ready.');refreshAll();loadProjects()}catch(e){toast('Project creation failed: '+e.message)}finally{$('make').disabled=false;$('make').textContent='＋ Create project'}}
async function generateBreakdown(){if(!current)return toast('Create or open a project first.');$('breakdown').disabled=true;$('breakdown').textContent='Generating scenes…';try{let result=await api('/api/projects/'+current.id+'/breakdown',{method:'POST'});current=result.project;renderScenes();toast('Scene breakdown ready · '+result.engine);refreshAll()}catch(e){toast('Project is saved. Scene breakdown failed: '+e.message)}finally{$('breakdown').disabled=false;$('breakdown').textContent='✦ Generate scene breakdown'}}
function renderScenes(){let a=current?.scenes||[];$('board').className='';$('board').innerHTML=a.length?a.map((s,i)=>'<article class="scene" data-id="'+s.id+'"><div class="scenehead"><span>SCENE '+String(i+1).padStart(2,'0')+'</span><div class="toolbar"><button onclick="moveScene(\''+s.id+'\',-1)">↑</button><button onclick="moveScene(\''+s.id+'\',1)">↓</button><button onclick="deleteScene(\''+s.id+'\')">Delete</button><button onclick="generateSceneImage(\''+s.id+'\')">Generate image</button><button onclick="generateSceneVideo(\''+s.id+'\')">Image → video</button><button onclick="generateSceneAudio(\''+s.id+'\')">Generate audio</button></div></div><label class="field">TITLE<input data-k="title" value="'+esc(s.title)+'"></label><div class="two"><label class="field">LOCATION<input data-k="location" value="'+esc(s.location)+'"></label><label class="field">TIME OF DAY<input data-k="time_of_day" value="'+esc(s.time_of_day)+'"></label></div><label class="field">CHARACTERS<input data-k="characters" value="'+esc((s.characters||[]).join(', '))+'"></label><label class="field">ACTION<textarea data-k="action">'+esc(s.action)+'</textarea></label><label class="field">VISUAL PROMPT<textarea data-k="visual_prompt">'+esc(s.visual_prompt)+'</textarea></label><div class="two"><label class="field">CAMERA<input data-k="camera" value="'+esc(s.camera)+'"></label><label class="field">DURATION (SEC)<input type="number" data-k="duration_seconds" value="'+s.duration_seconds+'"></label></div><label class="field">DIALOGUE<textarea data-k="dialogue">'+esc(s.dialogue)+'</textarea></label><label class="field">CONTINUITY NOTES<textarea data-k="continuity_notes">'+esc(s.continuity_notes)+'</textarea></label></article>').join(''):'<div class="empty">No scenes found for this project.</div>';document.querySelectorAll('.scene [data-k]').forEach(el=>el.addEventListener('change',saveScene))}
async function openProject(id){try{current=await api('/api/projects/'+id);$('title').value=current.title;$('script').value=current.script;$('breakdown').disabled=false;renderScenes();await loadCharacters();await loadTimeline();$('export').disabled=false;show('studio')}catch(e){toast(e.message)}}
async function saveScene(e){let card=e.target.closest('.scene'),body={};card.querySelectorAll('[data-k]').forEach(el=>body[el.dataset.k]=el.dataset.k==='characters'?el.value.split(',').map(x=>x.trim()).filter(Boolean):el.type==='number'?Number(el.value):el.value);try{await api('/api/projects/'+current.id+'/scenes/'+card.dataset.id,{method:'PATCH',body:JSON.stringify(body)});toast('Scene saved');refreshAll()}catch(x){toast(x.message)}}
async function moveScene(id,step){let a=current.scenes,idx=a.findIndex(s=>s.id===id),to=idx+step;if(to<0||to>=a.length)return;[a[idx],a[to]]=[a[to],a[idx]];try{current.scenes=await api('/api/projects/'+current.id+'/scenes/reorder',{method:'POST',body:JSON.stringify(a.map(s=>s.id))});renderScenes()}catch(e){toast(e.message)}}
async function deleteScene(id){if(!confirm('Delete this scene?'))return;try{current.scenes=await api('/api/projects/'+current.id+'/scenes/'+id,{method:'DELETE'});renderScenes();refreshAll()}catch(e){toast(e.message)}}
async function loadCharacters(){if(!current){$('characterList').innerHTML='<div class="empty">Create or open a project first.</div>';return}try{let chars=await api('/api/projects/'+current.id+'/characters');$('characterList').innerHTML=chars.length?chars.map(c=>'<div class="projectrow"><div class="fileicon">♙</div><div class="projectmeta"><div class="projectname">'+esc(c.name)+' · '+esc(c.role||'Character')+'</div><div class="projectsub">'+esc(c.appearance||c.description||'No appearance notes yet')+'</div><div class="projectsub">Costume: '+esc(c.clothing||'Not defined')+'</div></div><button onclick="editCharacter(\''+c.id+'\')">Edit</button><button onclick="removeCharacter(\''+c.id+'\')">Delete</button></div>').join(''):'<div class="empty">No character profiles yet. Add recurring characters above.</div>'}catch(e){toast(e.message)}}
async function addCharacter(){if(!current)return toast('Create or open a project first.');let body={name:$('charName').value.trim(),role:$('charRole').value,appearance:$('charAppearance').value,clothing:$('charClothing').value,personality:$('charPersonality').value,voice:$('charVoice').value,description:$('charDescription').value,continuity_notes:$('charContinuity').value};if(!body.name)return toast('Character name is required.');try{await api('/api/projects/'+current.id+'/characters',{method:'POST',body:JSON.stringify(body)});['charName','charRole','charAppearance','charClothing','charPersonality','charVoice','charDescription','charContinuity'].forEach(id=>$(id).value='');await loadCharacters();refreshAll();toast('Character profile saved')}catch(e){toast(e.message)}}
async function editCharacter(id){let chars=await api('/api/projects/'+current.id+'/characters'),c=chars.find(x=>x.id===id);if(!c)return;let name=prompt('Character name',c.name);if(name===null)return;let appearance=prompt('Appearance / identity traits',c.appearance||'');if(appearance===null)return;let clothing=prompt('Signature clothing',c.clothing||'');if(clothing===null)return;let continuity_notes=prompt('Continuity rules',c.continuity_notes||'');if(continuity_notes===null)return;try{await api('/api/projects/'+current.id+'/characters/'+id,{method:'PATCH',body:JSON.stringify({name,appearance,clothing,continuity_notes})});await loadCharacters();toast('Character profile updated')}catch(e){toast(e.message)}}
async function removeCharacter(id){if(!confirm('Delete this character profile? Scene text references will remain unchanged.'))return;try{await api('/api/projects/'+current.id+'/characters/'+id,{method:'DELETE'});await loadCharacters();toast('Character profile deleted')}catch(e){toast(e.message)}}
function exportProject(){if(current)location.href='/api/projects/'+current.id+'/export'}let workflowSettings={};
function saveWorkflowSettings(){workflowSettings={imageWorkflow:$('imageWorkflow').value,imagePromptNode:$('imagePromptNode').value,imagePromptInput:$('imagePromptInput').value,imageNegativeNode:$('imageNegativeNode').value,imageModelNode:$('imageModelNode').value,imageModelInput:$('imageModelInput').value,imageModelName:$('imageModelName').value,videoWorkflow:$('videoWorkflow').value,videoImageNode:$('videoImageNode').value,videoImageInput:$('videoImageInput').value,videoPromptNode:$('videoPromptNode').value,videoPromptInput:$('videoPromptInput').value,audioWorkflow:$('audioWorkflow').value,audioPromptNode:$('audioPromptNode').value,audioPromptInput:$('audioPromptInput').value,audioKind:$('audioKind').value};try{JSON.parse(workflowSettings.imageWorkflow||'{}');JSON.parse(workflowSettings.videoWorkflow||'{}');JSON.parse(workflowSettings.audioWorkflow||'{}')}catch(e){throw Error('Invalid workflow JSON: '+e.message)}$('workflowStatus').textContent='JSON validated for this browser session.'}
function workflowBody(k){if(!workflowSettings[k])saveWorkflowSettings();if(!workflowSettings[k])throw Error('Configure workflow JSON first.');return JSON.parse(workflowSettings[k])}
async function testComfyWorkflow(){try{let h=await api('/health');$('workflowStatus').textContent=h.comfyui_connected?'ComfyUI reachable':'ComfyUI unavailable from Render; configure a public HTTPS endpoint.'}catch(e){toast(e.message)}}
async function generateSceneImage(id){try{saveWorkflowSettings();let r=await api('/api/projects/'+current.id+'/scenes/'+id+'/generate-image',{method:'POST',body:JSON.stringify({workflow:workflowBody('imageWorkflow'),positive_prompt_node_id:workflowSettings.imagePromptNode,positive_prompt_input:workflowSettings.imagePromptInput,negative_prompt_node_id:workflowSettings.imageNegativeNode||null,model_node_id:workflowSettings.imageModelNode||null,model_input:workflowSettings.imageModelInput,model_name:workflowSettings.imageModelName||null})});toast('Image queued: '+r.prompt_id)}catch(e){toast(e.message)}}
async function generateSceneVideo(id){try{saveWorkflowSettings();let r=await api('/api/projects/'+current.id+'/scenes/'+id+'/generate-video',{method:'POST',body:JSON.stringify({workflow:workflowBody('videoWorkflow'),image_node_id:workflowSettings.videoImageNode,image_input:workflowSettings.videoImageInput,positive_prompt_node_id:workflowSettings.videoPromptNode,positive_prompt_input:workflowSettings.videoPromptInput,duration_seconds:5})});toast('Video queued: '+r.prompt_id)}catch(e){toast(e.message)}}
async function generateSceneAudio(id){try{saveWorkflowSettings();let scene=current.scenes.find(x=>x.id===id);let text=scene?.dialogue||scene?.action||'';if(!text)return toast('No scene text for audio.');let r=await api('/api/projects/'+current.id+'/scenes/'+id+'/generate-audio',{method:'POST',body:JSON.stringify({workflow:workflowBody('audioWorkflow'),prompt_node_id:workflowSettings.audioPromptNode,prompt_input:workflowSettings.audioPromptInput,text,duration_seconds:8,output_kind:workflowSettings.audioKind})});toast('Audio queued: '+r.prompt_id)}catch(e){toast(e.message)}}
async function loadTimeline(){if(!current)return;try{let t=await api('/api/projects/'+current.id+'/timeline');let clips=t.clips||[];let tracks=['video','image','voice','music','sfx'];let total=Math.max(10,...clips.map(c=>c.start_seconds+c.duration_seconds));let html='<div class="timeline-ruler"><span>0s</span><span>'+Math.round(total/4)+'s</span><span>'+Math.round(total/2)+'s</span><span>'+Math.round(total*3/4)+'s</span><span>'+Math.ceil(total)+'s</span></div>';html+=tracks.map(track=>{let items=clips.filter(c=>c.track===track);let bars=items.map(c=>{let left=(c.start_seconds/total)*100,width=Math.max(2,(c.duration_seconds/total)*100);return '<div class="timeline-clip" title="'+esc(c.asset_url)+' · '+c.duration_seconds+'s" style="left:'+left+'%;width:'+width+'%">'+esc(c.media_kind)+' · '+c.duration_seconds+'s</div>'}).join('');return '<div class="timeline-track"><div class="timeline-track-name">'+track+'</div><div class="timeline-lane">'+bars+'</div></div>'}).join('');html+='<div style="margin-top:12px">'+clips.map(c=>'<div class="projectrow"><div class="projectmeta"><b>'+esc(c.media_kind.toUpperCase())+'</b><div class="projectsub">'+esc(c.asset_url)+' · '+c.start_seconds+'s → '+(c.start_seconds+c.duration_seconds)+'s</div></div><div class="timeline-actions"><button onclick="removeTimelineClip(\''+c.id+'\')">Remove</button></div></div>').join('')+'</div>';$('timelineBoard').innerHTML=clips.length?html:'<div class="empty">Timeline is empty.</div>'}catch(e){toast(e.message)}}
async function uploadTimelineAsset(){if(!current)return toast('Open a project first.');let file=$('timelineFile').files[0];if(!file)return toast('Choose a media file.');try{let name=Date.now()+'-'+file.name.replace(/[^A-Za-z0-9._-]/g,'_');let u=await fetch('/api/assets/'+encodeURIComponent(name),{method:'PUT',headers:{'Content-Type':'application/octet-stream'},body:file});let d=await u.json();if(!u.ok)throw Error(d.detail||'Upload failed');let clips=(await api('/api/projects/'+current.id+'/timeline')).clips||[];clips.push({media_kind:$('timelineKind').value,track:$('timelineKind').value,asset_url:d.url,start_seconds:Number($('timelineStart').value),duration_seconds:Number($('timelineDuration').value),volume:Number($('timelineVolume').value)});await api('/api/projects/'+current.id+'/timeline',{method:'PUT',body:JSON.stringify({clips})});$('timelineFile').value='';await loadTimeline();toast('Clip added')}catch(e){toast(e.message)}}
async function removeTimelineClip(id){try{let t=await api('/api/projects/'+current.id+'/timeline');await api('/api/projects/'+current.id+'/timeline',{method:'PUT',body:JSON.stringify({clips:t.clips.filter(c=>c.id!==id)})});await loadTimeline()}catch(e){toast(e.message)}}
async function renderTimeline(){if(!current)return toast('Open a project first.');$('renderResult').textContent='Rendering MP4…';try{let r=await api('/api/projects/'+current.id+'/render',{method:'POST',body:JSON.stringify({width:1280,height:720,fps:24})});$('renderResult').innerHTML='<p class="good">Completed · '+r.duration_seconds+' seconds</p><video controls style="width:100%;max-height:480px" src="'+esc(r.url)+'"></video><p><a href="'+esc(r.url)+'" target="_blank">Open / download MP4</a></p>';toast('MP4 rendered')}catch(e){$('renderResult').textContent='Render failed: '+e.message;toast(e.message)}}

async function runTests(){let out=[];for(const [label,url] of [['API health','/health'],['Ollama status','/health'],['Project API','/api/projects']]){try{let r=await fetch(url),d=await r.json();out.push(label+': HTTP '+r.status+' · '+(url==='/api/projects'?(Array.isArray(d)?d.length+' projects':'Unexpected response'):JSON.stringify(d)));if(label==='API health')$('testApi').textContent=r.ok?'Passed':'Failed';if(label==='Ollama status')$('testOllama').textContent=d.ollama_connected?'Connected':'Offline';if(label==='Project API')$('testProjects').textContent=r.ok?'Passed':'Failed'}catch(e){out.push(label+': ERROR '+e.message)}}$('testOutput').textContent=out.join('\n');}
refreshAll();</script></body></html>""")
