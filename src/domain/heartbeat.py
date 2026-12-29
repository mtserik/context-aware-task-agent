from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
    from src.domain.knowledge import KnowledgeDomainService
    from src.domain.memory_evolution import MemoryEvolutionService
    from src.domain.tasks import TaskDomainService
    from src.services.database import DatabaseService
    from src.services.obsidian import ObsidianService
    from src.services.operative_worker import OperativeWorkerService
    from src.services.profile import UserProfileService
    from src.services.telegram_bot import TelegramService
    from src.services.vector_db import VectorDBService

from src.domain.temporal import format_sp_task_date, get_local_now, utc_to_sp_datetime
from src.services.registry import (
    get_database_service,
    get_memory_evolution_service,
    get_obsidian_service,
    get_operative_worker_service,
    get_profile_service,
    get_telegram_service,
    get_vector_db_service,
)

logger = logging.getLogger("HeartbeatDomainService")

PREF_MORNING_DATE = "last_morning_briefing_date"
PREF_NIGHT_DATE = "last_nightly_debriefing_date"
PREF_WEEKLY_DATE = "last_weekly_review_date"
PREF_RESURFACING_DATE = "last_resurfacing_date"
PREF_RESURFACED_HISTORY = "heartbeat_resurfaced_history"
PREF_NOTIFIED_DUE_TASKS = "heartbeat_notified_due_tasks"
PREF_LAST_BACKLOG_NUDGE = "heartbeat_last_backlog_nudge_at"
PREF_LAST_PULSE_SUMMARY = "heartbeat_last_pulse"

WEEKDAYS_PT = {
    0: "Segunda-feira",
    1: "Terça-feira",
    2: "Quarta-feira",
    3: "Quinta-feira",
    4: "Sexta-feira",
    5: "Sábado",
    6: "Domingo",
}

STUDY_KEYWORDS = (
    "pm00",
    "álgebra",
    "algebra",
    "análise",
    "analise",
    "teorema",
    "definição",
    "definicao",
    "matriz",
    "vetor",
    "transformação linear",
    "transformacao linear",
    "mestrado",
    "imecc",
    "espaço vetorial",
    "espaco vetorial",
)


def is_quiet_hours(now_sp: datetime) -> bool:
    """Quiet Hours estritas: 23h30 até 07h29 (horário de Brasília)."""
    hour = now_sp.hour
    minute = now_sp.minute
    if hour == 23 and minute >= 30:
        return True
    if hour < 7:
        return True
    if hour == 7 and minute < 30:
        return True
    return False


def is_all_day_ticktick_task(task: Dict[str, Any], dt_sp: datetime) -> bool:
    """Identifica se uma tarefa do TickTick é de dia inteiro (00:00:00 em SP)."""
    if bool(task.get("isAllDay")):
        return True
    return dt_sp.hour == 0 and dt_sp.minute == 0 and dt_sp.second == 0


def classify_tasks_for_radar(
    tasks: List[Dict[str, Any]],
    now_sp: datetime,
    already_notified_ids: List[str],
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Classifica tarefas pendentes para o Task Radar evitando falsos positivos em tarefas all-day:
    - `due_soon`: horário explícito vencendo em 0..2h (não notificada hoje).
    - `overdue`: de dia civil anterior (all-day ou com horário) OU horário explícito vencido há >= 30 min.
    """
    notified_set = {str(tid) for tid in (already_notified_ids or [])}
    due_soon: List[Dict[str, Any]] = []
    overdue: List[Dict[str, Any]] = []

    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        if int(task.get("status", 0) or 0) != 0:
            continue
        due_raw = task.get("dueDate")
        if not due_raw:
            continue
        dt_sp = utc_to_sp_datetime(due_raw)
        if not dt_sp:
            continue

        task_id = str(task.get("id") or "")
        all_day = is_all_day_ticktick_task(task, dt_sp)

        if not all_day:
            delta_sec = (dt_sp - now_sp).total_seconds()
            if 0 <= delta_sec <= 7200:
                if task_id and task_id not in notified_set:
                    due_soon.append(task)
                continue
            if delta_sec <= -1800:
                overdue.append(task)
                continue

        if dt_sp.date() < now_sp.date():
            overdue.append(task)

    return {"due_soon": due_soon, "overdue": overdue}


def is_eligible_resurfacing_note(path: str) -> bool:
    """Filtra notas elegíveis para resurfacing/flashcard socrático no Segundo Cérebro."""
    norm = str(path or "").replace("\\", "/").strip()
    if not norm or not norm.endswith(".md"):
        return False
    if norm.startswith(("memory://", "Diário/Reviews/", "Diário/", ".maeve/", ".obsidian/")):
        return False
    if norm.endswith(("Perfil Pessoal e Padrões - Erik.md", ".gitkeep")):
        return False
    return True


def _is_study_note(path: str, content: str) -> bool:
    haystack = f"{path} {content[:1000]}".lower()
    return any(kw in haystack for kw in STUDY_KEYWORDS)


def _extract_llm_text(raw: Any) -> str:
    if raw is None:
        return ""
    content = getattr(raw, "content", raw)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts).strip()
    return str(content).strip()


class HeartbeatDomainService:
    """
    Maestro Autônomo da Maeve (Fase 3 — Heartbeat Inteligente).
    Coordena 6 sensores determinísticos (custo 0 LLM quando NO_OP), Quiet Hours,
    supressão durante conversa ativa e persistência de cooldowns no Supabase.
    """

    def __init__(
        self,
        db_service: Optional[DatabaseService] = None,
        tasks_service: Optional[TaskDomainService] = None,
        profile_service: Optional[UserProfileService] = None,
        obsidian_service: Optional[ObsidianService] = None,
        knowledge_service: Optional[KnowledgeDomainService] = None,
        vector_db_service: Optional[VectorDBService] = None,
        memory_evolution_service: Optional[MemoryEvolutionService] = None,
        operative_worker_service: Optional[OperativeWorkerService] = None,
        telegram_service: Optional[TelegramService] = None,
        fast_llm: Optional[BaseChatModel] = None,
    ):
        self._db = db_service
        self._tasks = tasks_service
        self._profile = profile_service
        self._obsidian = obsidian_service
        self._knowledge = knowledge_service
        self._vector_db = vector_db_service
        self._memory_evolution = memory_evolution_service
        self._operative_worker = operative_worker_service
        self._telegram = telegram_service
        self._fast_llm = fast_llm

    @property
    def db(self) -> DatabaseService:
        if self._db is None:
            self._db = get_database_service()
        return self._db

    @property
    def tasks(self) -> TaskDomainService:
        if self._tasks is None:
            from src.domain.tasks import TaskDomainService

            self._tasks = TaskDomainService()
        return self._tasks

    @property
    def profile(self) -> UserProfileService:
        if self._profile is None:
            self._profile = get_profile_service()
        return self._profile

    @property
    def obsidian(self) -> ObsidianService:
        if self._obsidian is None:
            self._obsidian = get_obsidian_service()
        return self._obsidian

    @property
    def knowledge(self) -> KnowledgeDomainService:
        if self._knowledge is None:
            from src.domain.knowledge import KnowledgeDomainService

            self._knowledge = KnowledgeDomainService()
        return self._knowledge

    @property
    def vector_db(self) -> VectorDBService:
        if self._vector_db is None:
            self._vector_db = get_vector_db_service()
        return self._vector_db

    @property
    def memory_evolution(self) -> MemoryEvolutionService:
        if self._memory_evolution is None:
            self._memory_evolution = get_memory_evolution_service()
        return self._memory_evolution

    @property
    def operative_worker(self) -> OperativeWorkerService:
        if self._operative_worker is None:
            self._operative_worker = get_operative_worker_service()
        return self._operative_worker

    @property
    def telegram(self) -> TelegramService:
        if self._telegram is None:
            self._telegram = get_telegram_service()
        return self._telegram

    @property
    def fast_llm(self) -> BaseChatModel:
        if self._fast_llm is None:
            from src.agent.engine import create_chat_model

            fast_model = os.getenv("MAEVE_FAST_MODEL", "gpt-5.6-luna")
            self._fast_llm = create_chat_model(fast_model, temperature=0.3, max_tokens=512)
        return self._fast_llm

    def _is_telegram_ready(self, chat_id: Optional[str]) -> bool:
        if not chat_id or chat_id in ("default", "mcp_user", "unknown"):
            return False
        tg = self.telegram
        return bool(tg and getattr(tg, "application", None) and getattr(tg.application, "bot", None))

    async def _send_telegram(self, chat_id: str, raw_markdown: str) -> bool:
        if not self._is_telegram_ready(chat_id):
            return False
        from src.services.telegram_bot import format_telegram_markdown

        formatted = format_telegram_markdown(raw_markdown)
        try:
            try:
                await self.telegram.application.bot.send_message(
                    chat_id=chat_id,
                    text=formatted,
                    parse_mode="Markdown",
                )
            except Exception:
                await self.telegram.application.bot.send_message(
                    chat_id=chat_id,
                    text=raw_markdown,
                )
            return True
        except Exception as e:
            logger.warning("Aviso ao enviar mensagem do Heartbeat no Telegram: %s", e)
            return False

    async def is_user_actively_chatting(
        self,
        user_id: str,
        chat_id: str,
        now_sp: datetime,
        window_seconds: int = 1200,
    ) -> bool:
        """Retorna True se houve interação nos últimos `window_seconds` (padrão: 20 min)."""
        try:
            info = await self.db.get_session_info(user_id, chat_id)
            if not info or not info.get("last_interaction_at"):
                return False
            raw_ts = str(info["last_interaction_at"]).replace("Z", "+00:00")
            last_dt = datetime.fromisoformat(raw_ts)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            elapsed = (now_sp.astimezone(timezone.utc) - last_dt.astimezone(timezone.utc)).total_seconds()
            return 0 <= elapsed < window_seconds
        except Exception:
            return False

    # --- Sensor 1: Mem0 Idle Sync (silencioso, roda 24/7) ---
    async def check_mem0_idle_sessions(self) -> int:
        try:
            idle_sessions = await self.db.get_idle_unextracted_sessions(idle_seconds=7200)
            if not idle_sessions:
                return 0
            for sess in idle_sessions:
                await self.memory_evolution.process_closed_session(
                    sess["user_id"],
                    sess["chat_id"],
                    sess["session_count"],
                )
            return len(idle_sessions)
        except Exception as e:
            logger.warning("Aviso no sensor mem0_idle_sync: %s", e)
            return 0

    # --- Sensor 2: Briefing Matinal ---
    async def maybe_send_morning_briefing(self, user_id: str, chat_id: str, now_sp: datetime) -> bool:
        if not ((now_sp.hour == 7 and now_sp.minute >= 30) or now_sp.hour in (8, 9)):
            return False
        today_str = now_sp.strftime("%Y-%m-%d")
        last_morning = await self.db.get_user_preference(user_id, PREF_MORNING_DATE, "")
        if last_morning == today_str:
            return False
        from src.services.circadian_worker import _send_morning_briefing

        weekday_name = WEEKDAYS_PT.get(now_sp.weekday(), "Hoje")
        await _send_morning_briefing(self.telegram, chat_id, today_str, weekday_name)
        await self.db.update_user_preference(user_id, PREF_MORNING_DATE, today_str)
        return True

    # --- Sensor 3: Task Radar (prazos iminentes & acúmulo de atrasadas) ---
    async def maybe_run_task_radar(
        self,
        user_id: str,
        chat_id: str,
        now_sp: datetime,
        actively_chatting: bool,
    ) -> Dict[str, Any]:
        if now_sp.hour < 8 or (now_sp.hour == 8 and now_sp.minute < 30) or now_sp.hour > 20:
            return {"due_soon_alerted": 0, "overdue_nudged": False}

        today_str = now_sp.strftime("%Y-%m-%d")
        notified_state = await self.db.get_user_preference(user_id, PREF_NOTIFIED_DUE_TASKS, {})
        if not isinstance(notified_state, dict) or notified_state.get("date") != today_str:
            notified_state = {"date": today_str, "ids": []}
        notified_ids = list(notified_state.get("ids") or [])

        tasks_res = await self.tasks.get_tasks(date_filter=today_str)
        if not tasks_res.success or not tasks_res.data:
            return {"due_soon_alerted": 0, "overdue_nudged": False}

        classified = classify_tasks_for_radar(tasks_res.data, now_sp, notified_ids)
        due_soon = classified["due_soon"]
        overdue = classified["overdue"]

        if due_soon:
            lines = ["⏰ *Radar de Prazo (próximas 2h)*\n"]
            for t in due_soon[:5]:
                lines.append(f"• {t.get('title', 'Tarefa')} — {format_sp_task_date(t.get('dueDate'))}")
            lines.append("\nSe quiser reagendar alguma, só me avisar.")
            sent = await self._send_telegram(chat_id, "\n".join(lines))
            if sent:
                new_ids = list(notified_ids)
                for t in due_soon:
                    tid = str(t.get("id") or "")
                    if tid and tid not in new_ids:
                        new_ids.append(tid)
                await self.db.update_user_preference(
                    user_id,
                    PREF_NOTIFIED_DUE_TASKS,
                    {"date": today_str, "ids": new_ids},
                )
                return {"due_soon_alerted": len(due_soon), "overdue_nudged": False}

        if len(overdue) >= 4 and not actively_chatting:
            last_nudge_raw = await self.db.get_user_preference(user_id, PREF_LAST_BACKLOG_NUDGE, "")
            allow_nudge = True
            if last_nudge_raw:
                try:
                    last_dt = datetime.fromisoformat(str(last_nudge_raw).replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    allow_nudge = (now_sp.astimezone(timezone.utc) - last_dt.astimezone(timezone.utc)).total_seconds() >= 86400
                except Exception:
                    allow_nudge = True

            if allow_nudge:
                lines = [f"🧹 *Check de Backlog ({len(overdue)} atrasadas)*\n"]
                for t in overdue[:4]:
                    lines.append(f"• {t.get('title', 'Tarefa')} ({format_sp_task_date(t.get('dueDate'))})")
                lines.append("\nQuer tirar 2 minutos pra concluirmos ou reagendarmos em lote?")
                sent = await self._send_telegram(chat_id, "\n".join(lines))
                if sent:
                    await self.db.update_user_preference(user_id, PREF_LAST_BACKLOG_NUDGE, now_sp.isoformat())
                    return {"due_soon_alerted": 0, "overdue_nudged": True}

        return {"due_soon_alerted": 0, "overdue_nudged": False}

    # --- Sensor 4: Second Brain Resurfacing / Tutor Oral Socrático ---
    async def trigger_resurfacing(
        self,
        user_id: str,
        chat_id: str,
        now_sp: Optional[datetime] = None,
        force: bool = False,
        send_telegram: bool = True,
    ) -> Dict[str, Any]:
        now_sp = now_sp or get_local_now()
        today_str = now_sp.strftime("%Y-%m-%d")

        if not force:
            if not (14 <= now_sp.hour <= 17 and (now_sp.hour < 17 or now_sp.minute <= 30)):
                return {"triggered": False, "reason": "outside_window"}
            last_resurf = await self.db.get_user_preference(user_id, PREF_RESURFACING_DATE, "")
            if last_resurf == today_str:
                return {"triggered": False, "reason": "already_sent_today"}

        history_raw = await self.db.get_user_preference(user_id, PREF_RESURFACED_HISTORY, [])
        history = [str(p) for p in history_raw] if isinstance(history_raw, list) else []

        try:
            focus_items = await self.profile.get_current_focus_items(limit=3)
        except Exception:
            focus_items = []

        chosen_path: Optional[str] = None
        fallback_snippet = ""

        # 1. Busca semântica alinhada aos focos ativos
        try:
            query_text = " ".join(focus_items) if focus_items else "estudos projetos arquitetura"
            hits = await self.vector_db.search_context(query_text, limit=12, score_threshold=0.45)
            for h in hits or []:
                p = str((h.get("metadata") or {}).get("path") or "").replace("\\", "/")
                if is_eligible_resurfacing_note(p) and p not in history:
                    chosen_path = p
                    fallback_snippet = str(h.get("content") or "")
                    break
        except Exception as e:
            logger.debug("Aviso na busca Qdrant para resurfacing: %s", e)

        # 2. Fallback para listagem do Vault
        if not chosen_path:
            try:
                all_notes = await self.obsidian.list_all_notes()
                eligible = sorted([
                    n.replace("\\", "/")
                    for n in (all_notes or [])
                    if is_eligible_resurfacing_note(n)
                ])
                if eligible:
                    preferred_prefixes = ("Estudos/", "Mestrado/", "Projetos/", "Decisoes/", "Inbox/")
                    candidates = [p for p in eligible if p not in history]
                    if not candidates:
                        history = []
                        candidates = eligible
                    prioritized = [p for p in candidates if p.startswith(preferred_prefixes)]
                    chosen_path = prioritized[0] if prioritized else candidates[0]
            except Exception as e:
                logger.warning("Aviso ao listar notas no resurfacing: %s", e)

        if not chosen_path:
            return {"triggered": False, "reason": "no_eligible_notes"}

        content = ""
        try:
            res = await self.knowledge.get_note_content(chosen_path)
            if res.success and res.message:
                content = res.message
        except Exception:
            pass
        if not content:
            content = fallback_snippet or chosen_path

        mode = "socratic" if _is_study_note(chosen_path, content) else "serendipity"
        if mode == "socratic":
            prompt = (
                "Você é a Maeve no Telegram enviando um desafio oral rápido (30 segundos de áudio) "
                "para ajudar o Erik a dominar o conteúdo.\n"
                "REGRAS: 3 a 5 linhas no máximo. NÃO use hashtags (`#`). Comece com "
                "`🧠 *Flashcard Socrático do Segundo Cérebro*` e cite o caminho "
                f"`{chosen_path}` entre crases. Faça UMA pergunta conceitual ou geométrica afiada.\n\n"
                f"Trecho da nota:\n{content[:1500]}"
            )
        else:
            focus_str = "; ".join(focus_items[:2]) if focus_items else "projetos atuais"
            prompt = (
                "Você é a Maeve no Telegram resgatando uma nota valiosa do Segundo Cérebro do Erik.\n"
                "REGRAS: 3 a 5 linhas no máximo. NÃO use hashtags (`#`). Comece com "
                "`💡 *Ressurgimento do Segundo Cérebro*` e cite o caminho "
                f"`{chosen_path}` entre crases. Resuma a ideia central e faça UMA conexão/pergunta prática "
                f"com os focos ativos ({focus_str}).\n\n"
                f"Trecho da nota:\n{content[:1500]}"
            )

        try:
            raw_card = await self.fast_llm.ainvoke(prompt)
            card_text = _extract_llm_text(raw_card)
        except Exception as llm_err:
            logger.debug("Fallback determinístico no resurfacing: %s", llm_err)
            card_text = ""

        if not card_text:
            snippet = content.strip().replace("\n", " ")[:220]
            if mode == "socratic":
                card_text = (
                    f"🧠 *Flashcard Socrático do Segundo Cérebro*\n"
                    f"Nota: `{chosen_path}`\n\n"
                    f"Em 30s de áudio, consegue me explicar a intuição principal de: _{snippet}_?"
                )
            else:
                card_text = (
                    f"💡 *Ressurgimento do Segundo Cérebro*\n"
                    f"Nota: `{chosen_path}`\n\n"
                    f"_{snippet}..._\nIsso ainda conversa com o que você está tocando hoje?"
                )

        new_history = (history + [chosen_path])[-15:]
        await self.db.update_user_preference(user_id, PREF_RESURFACED_HISTORY, new_history)
        await self.db.update_user_preference(user_id, PREF_RESURFACING_DATE, today_str)

        if send_telegram:
            await self._send_telegram(chat_id, card_text)

        return {
            "triggered": True,
            "note_path": chosen_path,
            "mode": mode,
            "message": card_text,
        }

    # --- Sensor 5: Weekly Vault Review via Operative `vault_synthesis` ---
    async def maybe_trigger_weekly_review(self, user_id: str, chat_id: str, now_sp: datetime) -> Optional[str]:
        if now_sp.weekday() != 6 or now_sp.hour not in (9, 10):
            return None
        today_str = now_sp.strftime("%Y-%m-%d")
        last_weekly = await self.db.get_user_preference(user_id, PREF_WEEKLY_DATE, "")
        if last_weekly == today_str:
            return None

        res = await self.operative_worker.submit_job(
            job_type="vault_synthesis",
            payload={"target": "semanal"},
            user_id=user_id,
            chat_id=chat_id,
            notify_telegram=True,
        )
        await self.db.update_user_preference(user_id, PREF_WEEKLY_DATE, today_str)
        await self.db.update_user_preference(user_id, "last_weekly_health_date", today_str)
        return str(res.get("short_id") or res.get("job_id") or "")

    # --- Sensor 6: Debriefing Noturno ---
    async def maybe_send_nightly_debriefing(self, user_id: str, chat_id: str, now_sp: datetime) -> bool:
        if not (now_sp.hour == 22 or (now_sp.hour == 23 and now_sp.minute <= 20)):
            return False
        today_str = now_sp.strftime("%Y-%m-%d")
        last_night = await self.db.get_user_preference(user_id, PREF_NIGHT_DATE, "")
        if last_night == today_str:
            return False
        from src.services.circadian_worker import _send_nightly_debriefing

        await _send_nightly_debriefing(self.telegram, chat_id, today_str)
        await self.db.update_user_preference(user_id, PREF_NIGHT_DATE, today_str)
        return True

    # --- Orquestrador Central de Pulso ---
    async def run_pulse(
        self,
        user_id: Optional[str] = None,
        now_sp: Optional[datetime] = None,
        run_mem0_check: bool = True,
        run_task_radar: bool = True,
    ) -> Dict[str, Any]:
        now_sp = now_sp or get_local_now()
        effective_user = user_id or os.getenv("TELEGRAM_ALLOWED_USER_ID") or "default"
        quiet = is_quiet_hours(now_sp)
        actions_taken: List[str] = []

        # 1. Mem0 Idle Sync (silencioso — roda inclusive nas Quiet Hours)
        if run_mem0_check:
            extracted_count = await self.check_mem0_idle_sessions()
            if extracted_count > 0:
                actions_taken.append(f"mem0_idle_sync:{extracted_count}")

        telegram_ready = self._is_telegram_ready(effective_user)
        if quiet or not telegram_ready:
            report = {
                "timestamp": now_sp.isoformat(),
                "quiet_hours": quiet,
                "telegram_ready": telegram_ready,
                "actively_chatting": False,
                "actions_taken": actions_taken,
                "noop": len(actions_taken) == 0,
            }
            await self.db.update_user_preference(effective_user, PREF_LAST_PULSE_SUMMARY, report)
            return report

        actively_chatting = await self.is_user_actively_chatting(effective_user, effective_user, now_sp)

        # 2. Briefing Matinal
        if await self.maybe_send_morning_briefing(effective_user, effective_user, now_sp):
            actions_taken.append("morning_briefing")

        # 3. Review Semanal via Operative (Domingos 09h-11h)
        weekly_job_id = await self.maybe_trigger_weekly_review(effective_user, effective_user, now_sp)
        if weekly_job_id:
            actions_taken.append(f"weekly_vault_review:{weekly_job_id}")

        # 4. Task Radar (a cada 15 min)
        if run_task_radar:
            radar_res = await self.maybe_run_task_radar(effective_user, effective_user, now_sp, actively_chatting)
            if radar_res.get("due_soon_alerted"):
                actions_taken.append(f"task_radar_due_soon:{radar_res['due_soon_alerted']}")
            if radar_res.get("overdue_nudged"):
                actions_taken.append("task_radar_overdue_nudge")

        # 5. Second Brain Resurfacing / Tutor Socrático (suprimido se usuário estiver em chat ativo)
        if not actively_chatting:
            resurf = await self.trigger_resurfacing(
                user_id=effective_user,
                chat_id=effective_user,
                now_sp=now_sp,
                force=False,
                send_telegram=True,
            )
            if resurf.get("triggered"):
                actions_taken.append(f"resurfacing:{resurf.get('mode')}:{resurf.get('note_path')}")

        # 6. Debriefing Noturno
        if await self.maybe_send_nightly_debriefing(effective_user, effective_user, now_sp):
            actions_taken.append("nightly_debriefing")

        report = {
            "timestamp": now_sp.isoformat(),
            "quiet_hours": quiet,
            "telegram_ready": telegram_ready,
            "actively_chatting": actively_chatting,
            "actions_taken": actions_taken,
            "noop": len(actions_taken) == 0,
        }
        await self.db.update_user_preference(effective_user, PREF_LAST_PULSE_SUMMARY, report)
        return report

    async def get_status_report(
        self,
        user_id: Optional[str] = None,
        now_sp: Optional[datetime] = None,
    ) -> str:
        now_sp = now_sp or get_local_now()
        effective_user = user_id or os.getenv("TELEGRAM_ALLOWED_USER_ID") or "default"
        quiet = is_quiet_hours(now_sp)
        active_chat = await self.is_user_actively_chatting(effective_user, effective_user, now_sp)

        last_morning = await self.db.get_user_preference(effective_user, PREF_MORNING_DATE, "—")
        last_night = await self.db.get_user_preference(effective_user, PREF_NIGHT_DATE, "—")
        last_weekly = await self.db.get_user_preference(effective_user, PREF_WEEKLY_DATE, "—")
        last_resurf = await self.db.get_user_preference(effective_user, PREF_RESURFACING_DATE, "—")
        resurf_hist = await self.db.get_user_preference(effective_user, PREF_RESURFACED_HISTORY, [])
        notified_due = await self.db.get_user_preference(effective_user, PREF_NOTIFIED_DUE_TASKS, {})
        last_nudge = await self.db.get_user_preference(effective_user, PREF_LAST_BACKLOG_NUDGE, "—")

        hist_count = len(resurf_hist) if isinstance(resurf_hist, list) else 0
        due_count = len(notified_due.get("ids", [])) if isinstance(notified_due, dict) else 0

        lines = [
            "## 💓 Status do Heartbeat Inteligente",
            f"- **Hora Oficial (SP):** {now_sp.strftime('%d/%m/%Y %H:%M')}",
            f"- **Quiet Hours (23h30–07h29):** {'ATIVA 🌙' if quiet else 'INATIVA ☀️'}",
            f"- **Conversa ativa (<20 min):** {'SIM (nudges não-urgentes em pausa)' if active_chat else 'NÃO'}",
            "",
            "### Sensores",
            f"- `morning_briefing`: {last_morning or '—'}",
            f"- `task_radar`: {due_count} tarefa(s) alertada(s) hoje | último nudge backlog: {last_nudge or '—'}",
            f"- `second_brain_resurfacing`: {last_resurf or '—'} ({hist_count}/15 notas no histórico anti-repetição)",
            f"- `weekly_vault_review` (Operative): {last_weekly or '—'}",
            f"- `nightly_debriefing`: {last_night or '—'}",
        ]
        return "\n".join(lines)
