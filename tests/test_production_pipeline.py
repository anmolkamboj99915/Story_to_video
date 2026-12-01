import base64
import os
import tempfile
import unittest
from unittest.mock import patch

TEST_ROOT = tempfile.mkdtemp(prefix="story-to-cinema-tests-")
os.environ["DATABASE_PATH"] = os.path.join(TEST_ROOT, "test.db")
os.environ["MEDIA_ROOT"] = os.path.join(TEST_ROOT, "media")
os.environ["RENDER_ROOT"] = os.path.join(TEST_ROOT, "renders")

from fastapi.testclient import TestClient
import app as story_app

class ProductionPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_context = TestClient(story_app.app)
        cls.client = cls.client_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)

    def test_project_creation_saves_draft_before_scene_breakdown(self):
        response = self.client.post("/api/projects", json={
            "title": "Saved draft test",
            "script": "A story that should be saved before breakdown."
        })
        self.assertEqual(response.status_code, 200, response.text)
        project = response.json()
        self.assertEqual(project["scenes"], [])
        stored = self.client.get(f"/api/projects/{project['id']}")
        self.assertEqual(stored.status_code, 200, stored.text)
        self.assertEqual(stored.json()["script"], "A story that should be saved before breakdown.")

    def test_storage_status_endpoint(self):
        response = self.client.get("/api/storage")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(response.json()["provider"], {"local_filesystem", "vercel_blob"})

    def test_blob_upload_uses_store_scoped_vercel_api(self):
        class FakeResponse:
            def raise_for_status(self):
                return None
            def json(self):
                return {"url": "https://storeid.public.blob.vercel-storage.com/test.png", "pathname": "test.png"}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.request = None
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def put(self, url, **kwargs):
                self.request = (url, kwargs)
                return FakeResponse()

        fake_client = FakeClient()
        with patch.object(story_app, "BLOB_READ_WRITE_TOKEN", "vercel_blob_rw_store123_secret"), \
             patch.object(story_app.httpx, "Client", return_value=fake_client):
            result = story_app.upload_blob("story-to-video/test.png", b"png-data", "image/png")
        self.assertTrue(result["url"].endswith("/test.png"))
        url, request = fake_client.request
        self.assertEqual(url, "https://vercel.com/api/blob/")
        self.assertEqual(request["params"]["pathname"], "story-to-video/test.png")
        self.assertEqual(request["headers"]["x-vercel-blob-store-id"], "store123")
        self.assertEqual(request["headers"]["x-api-version"], "13")

    def test_screenplay_character_timeline_to_mp4(self):
        project_response = self.client.post("/api/projects", json={
            "title": "Pipeline integration test",
            "script": "Aarav enters the room. He looks at the window.",
            "language": "en"
        })
        self.assertEqual(project_response.status_code, 200, project_response.text)
        project = project_response.json()
        project_id = project["id"]

        character_response = self.client.post(f"/api/projects/{project_id}/characters", json={
            "name": "Aarav",
            "role": "Protagonist",
            "appearance": "Short dark hair, blue jacket",
            "clothing": "Blue jacket and dark trousers",
            "continuity_notes": "Keep jacket blue in every scene."
        })
        self.assertEqual(character_response.status_code, 200, character_response.text)

        async def deterministic_breakdown(script, characters):
            return story_app.fallback_scenes(script, characters), "test"

        with patch.object(story_app, "make_scenes", side_effect=deterministic_breakdown):
            breakdown = self.client.post(f"/api/projects/{project_id}/breakdown")
        self.assertEqual(breakdown.status_code, 200, breakdown.text)
        scenes = breakdown.json()["project"]["scenes"]
        self.assertTrue(scenes)
        self.assertTrue(any("Aarav" in scene["visual_prompt"] for scene in scenes))

        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/"
            "2ioAAAAASUVORK5CYII="
        )
        upload = self.client.put(
            "/api/assets/pipeline-test.png",
            content=png,
            headers={"content-type": "application/octet-stream"}
        )
        self.assertEqual(upload.status_code, 200, upload.text)

        timeline = self.client.put(f"/api/projects/{project_id}/timeline", json={
            "clips": [{
                "media_kind": "image",
                "track": "video",
                "asset_url": "/media/pipeline-test.png",
                "start_seconds": 0,
                "duration_seconds": 1,
                "volume": 1
            }]
        })
        self.assertEqual(timeline.status_code, 200, timeline.text)

        render = self.client.post(f"/api/projects/{project_id}/render", json={
            "width": 320, "height": 320, "fps": 12
        })
        self.assertEqual(render.status_code, 200, render.text)
        self.assertEqual(render.json()["status"], "completed")
        download = self.client.get(render.json()["url"])
        self.assertEqual(download.status_code, 200)
        self.assertGreater(len(download.content), 100)

if __name__ == "__main__":
    unittest.main()
