import asyncio
import logging
import time

from src.services.database import DatabaseService
from src.services.registry import get_heartbeat_service
from src.services.telegram_bot import TelegramService

logger = logging.getLogger("HeartbeatWorker")


async def heartbeat_worker(
    telegram_bot: TelegramService,
    db_service: DatabaseService,
    poll_seconds: int = 60,
):
    """
    Loop autônomo do Heartbeat Inteligente (Fase 3):
    - Checagem silenciosa de sessões ociosas para Mem0 a cada 5 min.
    - Task Radar do TickTick a cada 15 min (0 tokens LLM quando NO_OP).
    - Sensores diários/semanais avaliados respeitando Quiet Hours e conversa ativa.
    """
    logger.info("💓 Heartbeat Worker iniciado (Fuso: America/Sao_Paulo).")
    await asyncio.sleep(10)

    last_mem0_check = 0.0
    last_radar_check = 0.0

    while True:
        try:
            now_mono = time.monotonic()
            run_mem0 = (now_mono - last_mem0_check) >= 300
            run_radar = (now_mono - last_radar_check) >= 900

            if run_mem0:
                last_mem0_check = now_mono
            if run_radar:
                last_radar_check = now_mono

            hb = get_heartbeat_service()
            await hb.run_pulse(run_mem0_check=run_mem0, run_task_radar=run_radar)
        except asyncio.CancelledError:
            logger.info("💓 Heartbeat Worker encerrado graciosamente.")
            raise
        except Exception as e:
            logger.error(f"Erro no loop do HeartbeatWorker: {e}", exc_info=True)

        await asyncio.sleep(poll_seconds)
