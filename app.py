from __future__ import annotations
import json, os, re, sqlite3, uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

APP_NAME = os.getenv("APP_NAME", "Story to Cinema")
DB_PATH = os.getenv("DATABASE_PATH", "story_to_cinema.db")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188")

app = FastAPI(title=APP_NAME, version="0.2.0")

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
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
    return json.loads(row["data"]) if row else None

def all_projects():
    with db() as con:
        rows=con.execute("SELECT data FROM projects ORDER BY updated_at DESC").fetchall()
    return [json.loads(r["data"]) for r in rows]

def now():
    return datetime.now(timezone.utc).isoformat()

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

def split_script(script: str) -> list[str]:
    pieces=[p.strip() for p in re.split(r"\n\s*\n|(?<=[.!?।])\s+(?=[A-Zअ-ह])", script) if p.strip()]
    return pieces or [script.strip()]

def fallback_scenes(script: str) -> list[dict]:
    scenes=[]
    for n, text in enumerate(split_script(script), 1):
        scenes.append({
            "id":str(uuid.uuid4()),"number":n,"title":f"Scene {n}","location":"Unspecified",
            "time_of_day":"Unspecified","characters":[],"action":text,"emotion":"As implied by script",
            "camera":"Establishing wide shot, then natural coverage","lighting":"Motivated cinematic lighting",
            "visual_prompt":f"Cinematic film still, {text}, coherent composition, detailed environment, {APP_NAME}",
            "dialogue":text if len(text)<500 else "","duration_seconds":max(4,min(15,len(text.split())/2.5)),
            "continuity_notes":"Review character appearance, costumes and props against adjacent scenes."
        })
    return scenes

async def make_scenes(script: str):
    prompt=("Convert this screenplay into a JSON array of cinematic scenes. Each scene must have title, location, time_of_day, characters (array), action, emotion, camera, lighting, visual_prompt, dialogue, duration_seconds, continuity_notes. Preserve the plot. Return JSON only.")
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response=await client.post(OLLAMA_URL.rstrip("/")+"/api/chat",json={
                "model":OLLAMA_MODEL,"messages":[{"role":"system","content":prompt},{"role":"user","content":script}],
                "stream":False,"format":"json"})
            response.raise_for_status()
            raw=response.json().get("message",{}).get("content","")
            values=json.loads(raw)
            if isinstance(values,dict): values=values.get("scenes",[])
            if not isinstance(values,list) or not values: raise ValueError("No scenes returned")
            result=[]
            for n,item in enumerate(values,1):
                item={k:v for k,v in item.items() if k in {"title","location","time_of_day","characters","action","emotion","camera","lighting","visual_prompt","dialogue","duration_seconds","continuity_notes"}}
                item.setdefault("title",f"Scene {n}"); item.setdefault("visual_prompt",item.get("action","Cinematic scene"))
                result.append({"id":str(uuid.uuid4()),"number":n,"location":"Unspecified","time_of_day":"Unspecified","characters":[],"action":"","emotion":"","camera":"Wide cinematic shot","lighting":"Natural cinematic lighting","visual_prompt":"","dialogue":"","duration_seconds":5,"continuity_notes":"Check continuity.",**item})
            return result,"ollama"
    except Exception:
        return fallback_scenes(script),"offline-fallback"

@app.on_event("startup")
def startup():
    init_db()

@app.get("/health")
@app.get("/api/health")
async def health():
    status={"status":"ok","ollama_connected":False,"comfyui_connected":False,"generation":"local adapters"}
    async with httpx.AsyncClient(timeout=2) as client:
        try: status["ollama_connected"]=(await client.get(OLLAMA_URL.rstrip("/")+"/api/tags")).status_code==200
        except Exception: pass
        try: status["comfyui_connected"]=(await client.get(COMFYUI_URL.rstrip("/")+"/system_stats")).status_code==200
        except Exception: pass
    return status

@app.get("/api/config")
def config():
    return {"app_name":APP_NAME,"ollama_model":OLLAMA_MODEL,"ollama_url":OLLAMA_URL,"comfyui_url":COMFYUI_URL,"generation":"local-only"}

@app.post("/api/projects")
def create_project(payload: ProjectInput):
    if not payload.script.strip(): raise HTTPException(400,"Story script cannot be empty")
    p={"id":str(uuid.uuid4()),"title":payload.title,"script":payload.script,"language":payload.language,"visual_style":payload.visual_style,"aspect_ratio":payload.aspect_ratio,"scenes":[],"created_at":now(),"updated_at":now()}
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
    p["scenes"],engine=await make_scenes(p["script"]); p["updated_at"]=now(); save(p)
    return {"project":p,"engine":engine}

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

@app.post("/api/projects/{project_id}/scenes/{scene_id}/generate-video")
def video_not_configured(project_id: str, scene_id: str):
    p=get(project_id)
    if not p or not any(s["id"]==scene_id for s in p["scenes"]): raise HTTPException(404,"Scene not found")
    raise HTTPException(501,"Video generation is not configured yet. Add a local video model workflow and FFmpeg render pipeline.")

@app.get("/",response_class=HTMLResponse)
def home():
    return HTMLResponse("""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Story to Cinema</title><style>
:root{color-scheme:dark;--bg:#0c1016;--panel:#151c25;--line:#283443;--text:#edf2f8;--muted:#91a0b2;--gold:#e3b77d}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px Inter,system-ui,sans-serif}.wrap{max-width:1450px;margin:auto;padding:30px}.top{display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid var(--line);padding-bottom:20px}.brand{letter-spacing:2px;font-weight:800;color:var(--gold)}h1{font-size:32px;margin:18px 0 5px}.sub{color:var(--muted)}.layout{display:grid;grid-template-columns:390px 1fr;gap:18px;margin-top:24px}.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:20px}h2{font-size:17px;margin:0 0 18px}label{display:block;color:var(--muted);font-size:11px;letter-spacing:1px;margin:14px 0}input,textarea,select{width:100%;background:#0d131b;border:1px solid var(--line);color:var(--text);border-radius:6px;padding:12px;margin-top:7px;font:14px inherit}textarea{min-height:220px;resize:vertical;line-height:1.6}.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}button{cursor:pointer;border-radius:6px;padding:10px 13px;border:1px solid var(--line);background:#202b38;color:var(--text)}button.primary{background:var(--gold);border-color:var(--gold);color:#16120d;font-weight:800;width:100%;padding:13px;margin-top:12px}.scene{border:1px solid var(--line);border-radius:8px;padding:16px;margin-bottom:14px;background:#111821}.scenehead{display:flex;justify-content:space-between;align-items:center;color:var(--gold);font-size:11px;letter-spacing:1px}.scene label{margin:10px 0}.scene textarea{min-height:80px}.actions{display:flex;gap:7px}.empty{padding:55px 20px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:8px}.status{color:var(--muted);font-size:12px;margin-top:12px}#toast{position:fixed;bottom:20px;right:20px;background:#273444;padding:12px 18px;border-radius:8px;display:none}.tag{color:#a8d8b8}@media(max-width:900px){.layout{grid-template-columns:1fr}.wrap{padding:16px}.top{align-items:flex-start;gap:12px;flex-direction:column}}</style></head><body><div class="wrap"><div class="top"><div><div class="brand">STORY TO CINEMA / STUDIO</div><h1>Turn your story into cinema.</h1><div class="sub">Script breakdown · Editable scene board · Local AI adapters</div></div><button onclick="loadProjects()">Open saved projects</button></div><div class="layout"><section class="panel"><h2>01 / Your story</h2><label>PROJECT TITLE<input id="title" value="Untitled Story"></label><label>STORY / SCREENPLAY<textarea id="script" placeholder="Paste your story here. Hindi, Hinglish and English are supported."></textarea></label><div class="grid"><label>VISUAL STYLE<select id="style"><option>Cinematic realism</option><option>Photorealistic</option><option>Animation</option><option>Documentary</option></select></label><label>ASPECT RATIO<select id="ratio"><option>16:9</option><option>9:16</option><option>1:1</option></select></label></div><button class="primary" id="make" onclick="create()">✦ Break story into scenes</button><div class="status" id="status">Checking local model connections…</div></section><section class="panel"><div style="display:flex;justify-content:space-between;align-items:center"><h2>02 / Scene board</h2><button id="export" disabled onclick="location.href='/api/projects/'+current.id+'/export'">Export JSON ↓</button></div><div id="board" class="empty">Your film starts here. Add a script and generate its scene breakdown.</div></section></div></div><div id="toast"></div><script>
let current=null;const $=id=>document.getElementById(id);const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function api(url,opts={}){let r=await fetch(url,{headers:{'Content-Type':'application/json'},...opts});let d=await r.json();if(!r.ok)throw Error(d.detail||r.statusText);return d}function toast(s){$('toast').textContent=s;$('toast').style.display='block';setTimeout(()=>$('toast').style.display='none',3000)}
async function create(){let script=$('script').value.trim();if(!script)return toast('Paste a story first.');$('make').disabled=true;$('make').textContent='Breaking story into scenes…';try{current=await api('/api/projects',{method:'POST',body:JSON.stringify({title:$('title').value,script,visual_style:$('style').value,aspect_ratio:$('ratio').value})});let r=await api('/api/projects/'+current.id+'/breakdown',{method:'POST'});current=r.project;render();$('export').disabled=false;toast('Scenes created with '+r.engine)}catch(e){toast(e.message)}finally{$('make').disabled=false;$('make').textContent='✦ Break story into scenes'}}
function render(){let a=current?.scenes||[];$('board').className='';$('board').innerHTML=a.length?a.map((s,i)=>'<article class="scene" data-id="'+s.id+'"><div class="scenehead"><span>SCENE '+String(i+1).padStart(2,'0')+'</span><div class="actions"><button onclick="move(\''+s.id+'\',-1)">↑</button><button onclick="move(\''+s.id+'\',1)">↓</button><button onclick="removeScene(\''+s.id+'\')">Delete</button></div></div><label>SCENE TITLE<input data-k="title" value="'+esc(s.title)+'"></label><div class="grid"><label>LOCATION<input data-k="location" value="'+esc(s.location)+'"></label><label>TIME<input data-k="time_of_day" value="'+esc(s.time_of_day)+'"></label></div><label>CHARACTERS<input data-k="characters" value="'+esc((s.characters||[]).join(', '))+'"></label><label>ACTION<textarea data-k="action">'+esc(s.action)+'</textarea></label><label>VISUAL PROMPT<textarea data-k="visual_prompt">'+esc(s.visual_prompt)+'</textarea></label><div class="grid"><label>CAMERA<input data-k="camera" value="'+esc(s.camera)+'"></label><label>DURATION (SEC)<input type="number" data-k="duration_seconds" value="'+s.duration_seconds+'"></label></div><label>DIALOGUE<textarea data-k="dialogue">'+esc(s.dialogue)+'</textarea></label></article>').join(''):'<div class="empty">No scenes yet.</div>';document.querySelectorAll('.scene [data-k]').forEach(el=>el.addEventListener('change',saveScene))}
async function saveScene(e){let card=e.target.closest('.scene'),body={};card.querySelectorAll('[data-k]').forEach(el=>body[el.dataset.k]=el.dataset.k==='characters'?el.value.split(',').map(x=>x.trim()).filter(Boolean):el.type==='number'?Number(el.value):el.value);try{await api('/api/projects/'+current.id+'/scenes/'+card.dataset.id,{method:'PATCH',body:JSON.stringify(body)});toast('Scene saved')}catch(x){toast(x.message)}}
async function move(id,step){let a=current.scenes,idx=a.findIndex(s=>s.id===id),to=idx+step;if(to<0||to>=a.length)return;[a[idx],a[to]]=[a[to],a[idx]];await api('/api/projects/'+current.id+'/scenes/reorder',{method:'POST',body:JSON.stringify(a.map(s=>s.id))});render()}
async function removeScene(id){current.scenes=await api('/api/projects/'+current.id+'/scenes/'+id,{method:'DELETE'});render()}
async function loadProjects(){try{let a=await api('/api/projects');if(!a.length)return toast('No saved projects');let n=prompt(a.map((p,i)=>(i+1)+'. '+p.title).join('\n')+'\nEnter project number');let p=a[Number(n)-1];if(!p)return;current=await api('/api/projects/'+p.id);$('title').value=p.title;$('script').value=p.script;render();$('export').disabled=false}catch(e){toast(e.message)}}
api('/health').then(h=>$('status').innerHTML='App online · Ollama '+(h.ollama_connected?'<span class="tag">connected</span>':'offline — using fallback')+' · ComfyUI '+(h.comfyui_connected?'connected':'offline')).catch(()=>$('status').textContent='App online');</script></body></html>""")
