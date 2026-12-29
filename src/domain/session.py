import time
import logging
from typing import Optional, Dict, Any

from src.domain.temporal import resolve_temporal_context
from src.domain.tasks import TaskDomainService
from src.services.registry import get_database_service
from src.services.profile import UserProfileService

logger = logging.getLogger("SessionDomainService")


class SessionDomainService:
    """
    Serviço de Domínio para montagem e manutenção do Bloco de Contexto Operacional de Sessão.
    Compartilha a mesma fonte única de verdade (UserProfileService + TickTick + Temporal)
    que a tool MCP `get_personal_context`, garantindo 100% de paridade entre Antigravity e Telegram.
    """

    def __init__(
        self,
        task_service: Optional[TaskDomainService] = None,
        profile_service: Optional[UserProfileService] = None,
    ):
        self._tasks = task_service or TaskDomainService()
        self._db = get_database_service()
        self._profile = profile_service or UserProfileService(db_service=self._db)
        self._cache: Dict[str, Dict[str, Any]] = {}

    def invalidate_cache(self, user_id: Optional[str] = None):
        """Invalida o cache para forçar reconstrução imediata."""
        if user_id:
            self._cache.pop(user_id, None)
        else:
            self._cache.clear()

    async def get_living_session_context(self, user_id: str, max_age_seconds: int = 180) -> str:
        """
        Retorna o contexto operacional contínuo (Living Grounding).
        Utiliza TTL cache de 3 minutos para evitar chamadas de rede redundantes a cada mensagem
        e garantir que alterações na agenda e perfil sejam refletidas rapidamente.
        """
        now = time.time()
        user_cache = self._cache.get(user_id)
        if user_cache and (now - user_cache.get("timestamp", 0)) < max_age_seconds:
            return user_cache["block"]

        fresh_block = await self.build_session_context_block(user_id)
        self._cache[user_id] = {
            "timestamp": now,
            "block": fresh_block,
        }
        return fresh_block

    async def build_session_context_block(self, user_id: str) -> str:
        """
        Monta um bloco estruturado idêntico ao `get_personal_context` do MCP contendo:
        1. Contexto Temporal estrito (Brasília / America/Sao_Paulo) e período circadiano.
        2. Backlog Operacional completo do TickTick (Hoje + Atrasadas com IDs e Projetos).
        3. Modelo Mental de Perfil & Padrões Ativos do Erik (UserProfileService / user_id canônico 'default').
        """
        temporal = resolve_temporal_context()
        today_iso = temporal["iso"][:10]  # YYYY-MM-DD

        period_label = {
            "manha": "Manhã — energia alta, foco em Big Rocks e planejamento estratégico.",
            "tarde": "Tarde — tração e execução. Combater dispersão. Fechar o que foi iniciado.",
            "noite": "Noite — wrap-up, revisão do dia, descompressão reflexiva. Evitar novas tarefas pesadas.",
            "madrugada": "Madrugada — foco cirúrgico. Resolver o problema e descansar.",
        }.get(temporal["period"], temporal["period"])

        # 1. Backlog Operacional do TickTick (Hoje + Atrasadas)
        tasks_block = "Nenhuma tarefa pendente encontrada."
        try:
            task_res = await self._tasks.get_tasks(date_filter=today_iso)
            if task_res.success and task_res.message:
                tasks_block = task_res.message
        except Exception as e:
            logger.warning("Falha ao carregar tarefas para contexto de sessão: %s", e)
            tasks_block = f"⚠️ Não foi possível consultar tarefas no momento ({e})."

        # 2. Modelo de Perfil & Padrões Ativos (mesma fonte do MCP get_personal_context)
        profile_block = ""
        try:
            profile_block = await self._profile.get_active_profile_summary(user_id="default")
        except Exception as e:
            logger.warning("Falha ao carregar perfil pessoal para contexto de sessão: %s", e)

        context_lines = [
            "# CONTEXTO OPERACIONAL ATIVO DA SESSÃO",
            f"- **Data Atual:** {temporal['date']} ({temporal['day_of_week']})",
            f"- **Hora Oficial:** {temporal['time']} (Horário de Brasília, UTC-3)",
            f"- **Momento Circadiano:** {period_label}",
            "",
            "## 📋 Backlog Operacional no TickTick (Hoje + Atrasadas)",
            tasks_block,
        ]

        if profile_block:
            context_lines.extend(["", profile_block])

        return "\n".join(context_lines)
