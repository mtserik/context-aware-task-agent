from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from src.domain.operatives import OperativeDomainService
    from src.services.database import DatabaseService
    from src.services.telegram_bot import TelegramService

from src.services.registry import (
    get_database_service,
    get_operative_domain_service,
    get_telegram_service,
)

logger = logging.getLogger("OperativeWorkerService")

VALID_JOB_TYPES = ("link_capture", "deep_research", "vault_synthesis")


class OperativeWorkerService:
    """
    Orquestrador assíncrono de Operatives em background (Fase 2 — OpenJarvis).
    - Persiste fila em `agent_jobs` (Supabase + fallback em memória).
    - Mantém referências fortes das `asyncio.Task` para evitar GC prematuro.
    - Controla concorrência via `asyncio.Semaphore` (default: 2).
    - Executa auto-recovery no boot do FastAPI e notifica conclusão/erro no Telegram.
    """

    def __init__(
        self,
        db_service: Optional[DatabaseService] = None,
        domain_service: Optional[OperativeDomainService] = None,
        telegram_service: Optional[TelegramService] = None,
        max_concurrency: Optional[int] = None,
    ):
        self._db = db_service
        self._domain = domain_service
        self._telegram = telegram_service
        self._max_concurrency = max_concurrency or int(os.getenv("MAEVE_OPERATIVE_CONCURRENCY", "2"))
        self._active_tasks: set[asyncio.Task] = set()
        self._semaphores: Dict[int, asyncio.Semaphore] = {}

    @property
    def db(self) -> DatabaseService:
        if self._db is None:
            self._db = get_database_service()
        return self._db

    @property
    def domain(self) -> OperativeDomainService:
        if self._domain is None:
            self._domain = get_operative_domain_service()
        return self._domain

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop_id = id(asyncio.get_running_loop())
        sem = self._semaphores.get(loop_id)
        if sem is None:
            sem = asyncio.Semaphore(self._max_concurrency)
            self._semaphores[loop_id] = sem
        return sem

    def _track_task(self, task: asyncio.Task) -> None:
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def submit_job(
        self,
        job_type: str,
        payload: Dict[str, Any],
        user_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        notify_telegram: bool = True,
    ) -> Dict[str, Any]:
        """Persiste o job como PENDING e agenda execução imediata em background."""
        clean_type = (job_type or "").strip().lower()
        if clean_type not in VALID_JOB_TYPES:
            raise ValueError(
                f"job_type inválido: '{job_type}'. Tipos válidos: {', '.join(VALID_JOB_TYPES)}."
            )

        allowed_tg = os.getenv("TELEGRAM_ALLOWED_USER_ID")
        effective_user = user_id or allowed_tg or "default"
        effective_chat = chat_id or allowed_tg or effective_user

        job_id = await self.db.create_agent_job(
            user_id=effective_user,
            chat_id=effective_chat,
            job_type=clean_type,
            payload=dict(payload or {}),
            notify_telegram=notify_telegram,
        )

        task = asyncio.create_task(
            self._execute_job(
                job_id=job_id,
                job_type=clean_type,
                payload=dict(payload or {}),
                chat_id=effective_chat,
                notify_telegram=notify_telegram,
            )
        )
        self._track_task(task)
        logger.info("🚀 [OperativeWorker]: Job %s (%s) enfileirado.", job_id[:8], clean_type)
        return {
            "job_id": job_id,
            "short_id": job_id[:8],
            "job_type": clean_type,
            "status": "PENDING",
        }

    async def _dispatch_domain(self, job_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        target = str(payload.get("target") or payload.get("url") or payload.get("topic") or payload.get("scope") or "").strip()
        instructions = str(payload.get("instructions") or "").strip()
        folder = payload.get("folder")

        if job_type == "link_capture":
            return await self.domain.run_link_capture(
                url=target,
                instructions=instructions,
                folder=folder or "Inbox",
            )
        if job_type == "deep_research":
            return await self.domain.run_deep_research(
                topic=target,
                instructions=instructions,
                folder=folder or "Projetos",
            )
        if job_type == "vault_synthesis":
            return await self.domain.run_vault_synthesis(
                scope=target or "semanal",
                instructions=instructions,
                folder=folder or "Diário/Reviews",
            )
        raise ValueError(f"Tipo de Operative não suportado: '{job_type}'.")

    async def _execute_job(
        self,
        job_id: str,
        job_type: str,
        payload: Dict[str, Any],
        chat_id: str,
        notify_telegram: bool = True,
    ) -> None:
        async with self._get_semaphore():
            try:
                attempts = await self.db.mark_agent_job_running(job_id)
                logger.info(
                    "⚙️ [OperativeWorker]: Executando job %s (%s, tentativa %d)...",
                    job_id[:8],
                    job_type,
                    attempts,
                )
                result = await self._dispatch_domain(job_type, payload)
                await self.db.mark_agent_job_completed(job_id, result)
                logger.info("✅ [OperativeWorker]: Job %s (%s) concluído.", job_id[:8], job_type)
                if notify_telegram:
                    await self._notify_telegram_completion(chat_id, job_id, result)
            except asyncio.CancelledError:
                logger.info("🛑 [OperativeWorker]: Job %s (%s) cancelado no shutdown.", job_id[:8], job_type)
                raise
            except Exception as e:
                logger.error("❌ [OperativeWorker]: Job %s (%s) falhou: %s", job_id[:8], job_type, e, exc_info=True)
                await self.db.mark_agent_job_failed(job_id, str(e))
                if notify_telegram:
                    await self._notify_telegram_error(chat_id, job_id, job_type, str(e))

    async def _send_telegram_text(self, chat_id: str, raw_text: str) -> None:
        if not chat_id or chat_id in ("default", "mcp_user", "unknown"):
            return
        try:
            tg = self._telegram or get_telegram_service()
            if not (tg and getattr(tg, "application", None) and getattr(tg.application, "bot", None)):
                return
            from src.services.telegram_bot import format_telegram_markdown

            formatted = format_telegram_markdown(raw_text)
            try:
                await tg.application.bot.send_message(
                    chat_id=chat_id,
                    text=formatted,
                    parse_mode="Markdown",
                )
            except Exception:
                await tg.application.bot.send_message(chat_id=chat_id, text=raw_text)
        except Exception as send_err:
            logger.warning("Aviso ao notificar Telegram sobre Operative: %s", send_err)

    async def _notify_telegram_completion(self, chat_id: str, job_id: str, result: Dict[str, Any]) -> None:
        short_id = job_id[:8]
        title = result.get("title") or result.get("job_type") or "Operative"
        path = result.get("path") or ""
        summary = result.get("summary") or ""
        connected = result.get("connected_notes") or []

        lines = [
            f"✅ *Operative concluído!* (`{short_id}`)",
            f"📌 *Nota:* {title}",
        ]
        if path:
            lines.append(f"📂 *Vault:* `{path}`")
        if connected:
            lines.append(f"🔗 *Conexões:* {', '.join(connected[:4])}")
        if summary:
            lines.append(f"\n{summary}")

        await self._send_telegram_text(chat_id, "\n".join(lines))

    async def _notify_telegram_error(self, chat_id: str, job_id: str, job_type: str, error: str) -> None:
        msg = (
            f"⚠️ *Operative falhou* (`{job_id[:8]}` — `{job_type}`)\n"
            f"Erro: `{error[:300]}`"
        )
        await self._send_telegram_text(chat_id, msg)

    async def recover_pending_jobs(self, max_attempts: int = 2) -> int:
        """Retoma jobs interrompidos por restart no Railway (com limite de tentativas)."""
        recovered = 0
        try:
            jobs = await self.db.get_recoverable_agent_jobs(max_attempts=max_attempts)
        except Exception as e:
            logger.warning("Falha ao buscar jobs recuperáveis no boot: %s", e)
            return 0

        for job in jobs or []:
            job_id = str(job.get("id") or "")
            if not job_id:
                continue
            attempts = int(job.get("attempts") or 0)
            if attempts >= max_attempts:
                await self.db.mark_agent_job_failed(
                    job_id,
                    "Job interrompido repetidamente por reinício do servidor.",
                )
                continue

            task = asyncio.create_task(
                self._execute_job(
                    job_id=job_id,
                    job_type=str(job.get("job_type") or ""),
                    payload=dict(job.get("payload") or {}),
                    chat_id=str(job.get("chat_id") or ""),
                    notify_telegram=bool(job.get("notify_telegram", True)),
                )
            )
            self._track_task(task)
            recovered += 1

        if recovered:
            logger.info("♻️ [OperativeWorker]: %d job(s) recuperado(s) no boot.", recovered)
        return recovered

    async def shutdown(self) -> None:
        """Cancela tasks ainda em andamento durante o encerramento gracioso."""
        pending = [t for t in list(self._active_tasks) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
