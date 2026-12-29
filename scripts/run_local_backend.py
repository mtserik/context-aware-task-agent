"""
Runner local do backend FastAPI para Windows.

Aplica `WindowsSelectorEventLoopPolicy` antes de subir o Uvicorn para que o
`psycopg` (Supabase) funcione em modo assíncrono sem timeout de 10s, e mantém
`MAEVE_DISABLE_BACKGROUND_WORKERS=true` para não conflitar com o bot do Telegram
em produção no Railway.
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

os.environ.setdefault("MAEVE_DISABLE_BACKGROUND_WORKERS", "true")


async def _serve() -> None:
    import uvicorn

    config = uvicorn.Config(
        "src.main:app",
        host="127.0.0.1",
        port=int(os.getenv("PORT", "8000")),
        loop="none",
        log_level="info",
    )
    server = uvicorn.Server(config)
    await server.serve()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_serve())
