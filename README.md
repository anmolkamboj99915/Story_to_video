# Story to Cinema

A FastAPI screenplay-to-cinema workspace with character continuity, ComfyUI workflow adapters, a multi-track media timeline and FFmpeg MP4 export.

## Implemented
- Screenplay breakdown using Ollama when reachable, with an offline fallback.
- Editable scenes, scene ordering and project JSON export.
- Project Character Bible with appearance, clothing, personality, voice and continuity rules.
- Character Bible context injected into AI scene breakdown and visual prompts.
- ComfyUI API workflow adapters for scene images, image-to-video and audio generation.
- Configurable workflow JSON, prompt-node mapping and image checkpoint/model-node override in Story Studio.
- Per-scene generation actions in the scene editor.
- Multi-track timeline for video, images, voice, music and SFX.
- Media upload endpoint with a 100 MB per-file limit.
- FFmpeg MP4 rendering using the bundled imageio-ffmpeg executable.
- MP4 preview and download endpoint.
- GitHub Actions checks for Python compilation, embedded JavaScript syntax and an end-to-end screenplay-to-MP4 integration test.

## Database configuration

Production persistence uses PostgreSQL through the `DATABASE_URL` environment variable (a Neon PostgreSQL connection string works). The app uses Psycopg 3 and creates its `projects` table automatically at startup. If `DATABASE_URL` is not set, the app falls back to local SQLite for development.

For the Render deployment, add `DATABASE_URL` under the service's Environment settings using the pooled PostgreSQL connection string from your Neon database. Keep the connection string secret; do not commit it to GitHub. After the variable is saved, Render restarts/redeploys the service and `/api/database` reports the active database engine and connection state.

## Run locally (Windows PowerShell)
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app:app --reload
```
Open http://127.0.0.1:8000.

## ComfyUI configuration
The ComfyUI adapter accepts workflows exported in **API format**. In Story Studio, paste the image, image-to-video and audio workflows and configure the relevant node IDs/input names. For image generation, the optional model node fields let you override a checkpoint input.

The server must be able to reach ComfyUI through `COMFYUI_URL`. A ComfyUI instance running at `127.0.0.1` on your own PC is **not** reachable from Render. For Render, configure a secured, publicly reachable HTTPS ComfyUI endpoint. Do not expose an unauthenticated ComfyUI instance to the public internet.

## Persistent media storage

Create a Vercel Blob store in the Singapore region and generate a Read/Write token for that store. Add the token to the Render web service as the secret environment variable `BLOB_READ_WRITE_TOKEN`. Never commit this token to GitHub or paste it into chat. After Render restarts, `GET /api/storage` should report `provider: vercel_blob`, `connected: true`, and `persistent: true`.

When configured, uploaded images, audio and video clips are stored in Vercel Blob and the project timeline saves their public Blob URLs in PostgreSQL. During MP4 rendering, the service downloads those assets into a temporary render cache, runs FFmpeg, then uploads the completed MP4 back to Blob. The API returns the persistent MP4 URL. Without the token, local filesystem mode remains available for development and tests but is not persistent on Render Free.

## Timeline and rendering
Upload media into the app, add it to a timeline track and set its start time/duration. The render endpoint composites image/video tracks over the selected canvas and mixes voice/music/SFX audio tracks into an MP4.

## Deployment limitations
- Render Free uses an ephemeral filesystem. Uploaded assets, rendered videos and SQLite project data can be lost when the service restarts or redeploys.
- Free hosting has limited CPU/RAM and is not suitable for long or high-resolution renders. Use short low-resolution tests first.
- ComfyUI generation requires the relevant ComfyUI custom nodes, checkpoints, video models and audio models to be installed on the ComfyUI host.
- Workflow adapters submit user-provided API workflows; they do not install or download model weights automatically.

## Verification
GitHub Actions runs:
1. Python syntax compilation.
2. Embedded browser JavaScript syntax validation.
3. An integration test that creates a project and character, performs deterministic scene breakdown, uploads a test image, stores a timeline clip, renders an MP4 with FFmpeg and downloads the output.
