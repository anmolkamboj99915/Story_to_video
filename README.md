# Story to Cinema

The application source is bundled in `story-to-video-source.tar.gz`. Extract it to work with the normal source tree:

```bash
tar -xzf story-to-video-source.tar.gz
```

The archive contains the FastAPI application, browser UI, SQLite storage layer, Ollama scene analysis adapter, ComfyUI image workflow adapter, tests, Dockerfile, and full project documentation.

## Render

The root `render.yaml` extracts the application archive during the build, installs Python dependencies, and starts FastAPI. The hosted service provides the web UI/API only; local Ollama and ComfyUI services must run separately. Render's free filesystem is ephemeral, so database data is not durable across restarts/redeploys.

## Current capability boundary

The application converts scripts into editable scenes and can submit image workflows to a locally configured ComfyUI instance. Actual video generation, audio synthesis, and final FFmpeg assembly are not yet implemented. The API explicitly reports video generation as not configured instead of returning fake output.
