# Story to Cinema

A local-first Python/FastAPI studio for converting a screenplay into an editable cinematic scene board.

## Features
- Paste a story or screenplay in Hindi, Hinglish, or English.
- Break it into scenes using an optional local Ollama model, with an offline fallback.
- Edit scene titles, locations, action, characters, dialogue, camera, duration, and visual prompts.
- Reorder and delete scenes.
- Save projects in SQLite and export project data as JSON.
- Health endpoint at `/health`.

## Run locally
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app:app --reload
```
Open http://127.0.0.1:8000.

## Optional local AI
Set `OLLAMA_URL` and `OLLAMA_MODEL` to use Ollama. Without it the deterministic offline scene splitter works.
ComfyUI and local image generation are not wired into this minimal deployment yet.

## Honest capability boundary
The current build implements screenplay breakdown, editable scenes, project storage, reordering, and JSON export. A real video render pipeline (video model orchestration, audio/TTS, and FFmpeg assembly) is not implemented yet; the video endpoint returns HTTP 501 instead of pretending to generate a video.

## Render
The repository includes `render.yaml` for a free Singapore-region web service. Render's free filesystem is ephemeral: SQLite project data may be lost on restart/redeploy. Local Ollama is not hosted on Render by this service.
