"""
Testes de regressão para o hardening de segurança perimetral:
- Fail-closed em produção e Railway (RAILWAY_ENVIRONMENT) em deps.py e desktop_ws.py
- Fail-closed no TelegramService quando TELEGRAM_ALLOWED_USER_ID está ausente
- Sanitização contra path traversal em /api/v1/books/upload
"""
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.api.deps import get_api_key, is_production_env
from src.api.routes.books import router as books_router
from src.api.routes.desktop_ws import router as desktop_ws_router
from src.services.telegram_bot import TelegramService


class TestSecurityHardening(unittest.TestCase):
    def test_is_production_env_detects_railway_without_environment_var(self):
        base_clear = {
            "ENVIRONMENT": "development",
            "RAILWAY_ENVIRONMENT": "",
            "RAILWAY_ENVIRONMENT_NAME": "",
            "RAILWAY_PROJECT_ID": "",
            "RAILWAY_SERVICE_ID": "",
        }
        with patch.dict(os.environ, {**base_clear, "RAILWAY_ENVIRONMENT": "production"}, clear=False):
            self.assertTrue(is_production_env())

        with patch.dict(os.environ, {**base_clear, "RAILWAY_ENVIRONMENT_NAME": "production"}, clear=False):
            self.assertTrue(is_production_env())

        with patch.dict(os.environ, {**base_clear, "ENVIRONMENT": "production"}, clear=False):
            self.assertTrue(is_production_env())

        with patch.dict(os.environ, base_clear, clear=False):
            self.assertFalse(is_production_env())

    def test_http_api_key_fails_closed_on_railway_when_missing(self):
        app = FastAPI()

        @app.get("/protected", dependencies=[Depends(get_api_key)])
        async def protected():
            return {"ok": True}

        client = TestClient(app)
        with patch("src.api.deps.API_KEY", None), \
             patch.dict(os.environ, {"API_KEY": "", "ENVIRONMENT": "development", "RAILWAY_ENVIRONMENT": "production"}):
            resp = client.get("/protected")
            self.assertEqual(resp.status_code, 500)

        with patch("src.api.deps.API_KEY", None), \
             patch.dict(os.environ, {"API_KEY": "strong-key", "RAILWAY_ENVIRONMENT": "production"}):
            self.assertEqual(client.get("/protected").status_code, 403)
            self.assertEqual(client.get("/protected", headers={"X-API-Key": "wrong"}).status_code, 403)
            self.assertEqual(client.get("/protected", headers={"X-API-Key": "strong-key"}).status_code, 200)

    def test_desktop_ws_fails_closed_on_railway_when_api_key_missing(self):
        app = FastAPI()
        app.include_router(desktop_ws_router)
        client = TestClient(app)

        with patch.dict(os.environ, {"API_KEY": "", "ENVIRONMENT": "development", "RAILWAY_ENVIRONMENT": "production"}):
            with self.assertRaises(Exception):
                with client.websocket_connect("/ws/desktop"):
                    pass

    def test_telegram_auth_fails_closed_when_allowed_user_missing(self):
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USER_ID": "", "OPENAI_API_KEY": "test-key"}, clear=False):
            svc = TelegramService()
            svc.allowed_user_id = None
            self.assertFalse(svc._is_user_authorized("123456789"))

            svc.allowed_user_id = "987654321"
            self.assertFalse(svc._is_user_authorized("123456789"))
            self.assertTrue(svc._is_user_authorized("987654321"))

    def test_books_upload_blocks_path_traversal_filename(self):
        app = FastAPI()
        app.include_router(books_router)
        client = TestClient(app)

        mock_worker = MagicMock()
        mock_worker.submit_job.return_value = "job-safe-1"

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch("src.api.routes.books.STORAGE_DIR", tmpdir), \
             patch("src.api.routes.books.get_book_worker", return_value=mock_worker), \
             patch("src.api.deps.API_KEY", "test-key"):
            resp = client.post(
                "/api/v1/books/upload",
                headers={"X-API-Key": "test-key"},
                files={"file": ("../../evil_book.pdf", b"%PDF-1.4 fake", "application/pdf")},
            )
            self.assertEqual(resp.status_code, 202)
            data = resp.json()
            self.assertEqual(data["filename"], "evil_book.pdf")
            saved_path = mock_worker.submit_job.call_args.kwargs["file_path"]
            self.assertEqual(os.path.commonpath([os.path.realpath(tmpdir), saved_path]), os.path.realpath(tmpdir))
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "evil_book.pdf")))


if __name__ == "__main__":
    unittest.main()
