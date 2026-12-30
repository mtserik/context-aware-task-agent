import asyncio
import logging
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from dotenv import load_dotenv

load_dotenv()

from src.agent.engine import MaeveAgent
from src.api.deps import is_production_env
from src.services.registry import (
    get_database_service,
    get_telegram_service,
    set_maeve_agent,
    shutdown_all_services
)
from src.services.reminder_worker import reminder_worker
from src.services.heartbeat_worker import heartbeat_worker
from src.api.routes import health_router, chat_router, sync_router, books_router, desktop_ws_router

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("MaeveMain")

# Conjunto de tarefas em background para evitar coleta prematura pelo Garbage Collector
background_tasks = set()

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Gerencia o ciclo de vida da aplicação (bootstrap, workers e encerramento)."""
    db_service = get_database_service()
    telegram_bot = get_telegram_service()

    # 0. Descoberta dinâmica de ferramentas nativas do TickTick MCP
    try:
        from src.agent.tools.mcp_bridge import mcp_bridge
        await mcp_bridge.discover_tools()
        logger.info("✅ TickTick MCP Bridge sincronizado com ferramentas nativas.")
    except Exception as e:
        logger.warning(f"⚠️ TickTick MCP Bridge operando com catálogo de referência: {e}")

    # 1. Inicializa o motor da Maeve (com persistência Supabase ou memória)
    try:
        checkpointer = await db_service.get_checkpointer()
        maeve = MaeveAgent(checkpointer=checkpointer)
        set_maeve_agent(maeve)
        logger.info("✅ Maeve Agent inicializado com persistência no Supabase.")
    except Exception as e:
        logger.warning(f"⚠️ Erro ao conectar ao Supabase: {e}. Usando memória volátil (MemorySaver).")
        from langgraph.checkpoint.memory import MemorySaver
        maeve = MaeveAgent(checkpointer=MemorySaver())
        set_maeve_agent(maeve)

    disable_bg = os.getenv("MAEVE_DISABLE_BACKGROUND_WORKERS", "false").lower() == "true"

    if disable_bg:
        logger.info("ℹ️ MAEVE_DISABLE_BACKGROUND_WORKERS=true: workers de background/Telegram desativados para execução local.")
    else:
        # 2. Inicializa e inicia o Telegram Bot em background
        try:
            if telegram_bot.token:
                tg_task = asyncio.create_task(telegram_bot.start_bot())
                background_tasks.add(tg_task)
                tg_task.add_done_callback(background_tasks.discard)
                logger.info("🚀 Interface Telegram iniciada em background.")
            else:
                logger.warning("⚠️ TELEGRAM_BOT_TOKEN não configurado. Interface Telegram desativada.")
        except Exception as e:
            logger.error(f"❌ Erro ao iniciar Telegram: {e}")

        # 3. Inicia o Worker de Lembretes agendados e o Heartbeat Inteligente (Fase 3)
        rem_task = asyncio.create_task(reminder_worker(telegram_bot, db_service))
        background_tasks.add(rem_task)
        rem_task.add_done_callback(background_tasks.discard)

        hb_task = asyncio.create_task(heartbeat_worker(telegram_bot, db_service))
        background_tasks.add(hb_task)
        hb_task.add_done_callback(background_tasks.discard)

        # 3.1 Auto-recovery de Operatives pendentes/interrompidos (Fase 2 — OpenJarvis)
        from src.services.registry import get_operative_worker_service
        op_worker = get_operative_worker_service()
        op_rec_task = asyncio.create_task(op_worker.recover_pending_jobs())
        background_tasks.add(op_rec_task)
        op_rec_task.add_done_callback(background_tasks.discard)

    # 4. Inicia o MCP Session Manager para transporte HTTP Streamable
    from src.mcp.server import mcp
    async with mcp.session_manager.run():
        yield

    # Shutdown: Encerra conexões e pools de forma limpa
    logger.info("🛑 Encerrando todos os serviços ativos...")
    await shutdown_all_services()

# --- App Initialization (Composition Root) ---
_is_prod = is_production_env()
app = FastAPI(
    title="Maeve AI Agent",
    description="Context-Aware Task & Knowledge Orchestrator",
    version="0.4.0",
    lifespan=lifespan,
    docs_url=None if _is_prod else "/docs",
    redoc_url=None if _is_prod else "/redoc",
    openapi_url=None if _is_prod else "/openapi.json",
)

# Inbound Route Adapters
app.include_router(health_router)
app.include_router(chat_router)
app.include_router(sync_router)
app.include_router(books_router)
app.include_router(desktop_ws_router)

# Mount MCP Remote Server (Transporte SSE com autenticação para Antigravity remoto)
from src.mcp.server import get_mcp_asgi_app
app.mount("/mcp", get_mcp_asgi_app())
