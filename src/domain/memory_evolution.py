from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
    from src.services.database import DatabaseService
    from src.services.profile import UserProfileService
    from src.services.vector_db import VectorDBService

from src.services.registry import (
    get_database_service,
    get_maeve_agent,
    get_profile_service,
    get_session_service,
    get_vector_db_service,
)

logger = logging.getLogger("MemoryEvolutionService")

VALID_CATEGORIES = (
    "foco_atual",
    "estilo_cognitivo",
    "carreira_stack",
    "preferencia_pessoal",
    "cultura_gostos",
    "ritmo_energia",
)

IGNORED_COMMANDS = ("/start", "/novo", "/reset", "/voz")


def normalize_project_slug(slug: Optional[str]) -> Optional[str]:
    """Normaliza `project_slug` para lowercase seguro (ex.: 'PM001' -> 'pm001')."""
    if not slug:
        return None
    cleaned = re.sub(r"[^a-z0-9\-_]+", "-", str(slug).strip().lower()).strip("-_")
    return cleaned or None


def normalize_category(category: Optional[str]) -> str:
    """Garante categoria válida dentro do catálogo do UserProfileService."""
    cat = (category or "").strip().lower()
    return cat if cat in VALID_CATEGORIES else "preferencia_pessoal"


def _extract_json_object(raw_content: Any) -> Optional[Dict[str, Any]]:
    """Extrai objeto JSON estrito de uma resposta de LLM (com ou sem cercas markdown)."""
    if raw_content is None:
        return None
    if isinstance(raw_content, list):
        parts = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        text = "".join(parts)
    else:
        text = str(raw_content)

    text = text.strip()
    if not text:
        return None

    match = re.search(r"\{.*\}", text, re.DOTALL)
    candidate = match.group(0) if match else text.replace("```json", "").replace("```", "").strip()
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _msg_to_text(msg: BaseMessage) -> str:
    """Extrai texto limpo de uma HumanMessage ou AIMessage."""
    content = getattr(msg, "content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return " ".join(parts).strip()
    return str(content or "").strip()


class MemoryEvolutionService:
    """
    Motor de memória auto-evolutiva e temporal inspirado em Mem0 + Graphiti.

    Pipeline `Extract -> Compare -> Decide -> Apply`:
    - `ADD`: fato novo -> grava no Supabase (`status='active'`) e indexa no Qdrant com o mesmo UUID.
    - `UPDATE`: fato evoluiu ou contradiz um anterior -> marca o antigo como `superseded` (`valid_until`),
      remove o vetor antigo do Qdrant, grava o novo fato e invalida o cache de sessão.
    - `ARCHIVE`: fato obsoleto/cancelado -> marca como `archived` e remove do Qdrant.
    - `NOOP`: fato redundante/duplicado -> ignora sem poluir o banco.
    """

    CANONICAL_USER_ID = "default"

    def __init__(
        self,
        db_service: Optional[DatabaseService] = None,
        vector_db_service: Optional[VectorDBService] = None,
        profile_service: Optional[UserProfileService] = None,
        llm: Optional[BaseChatModel] = None,
    ):
        self._db = db_service
        self._vector_db = vector_db_service
        self._profile = profile_service
        self._llm = llm
        self._in_flight_sessions: set[str] = set()

    @property
    def db(self) -> DatabaseService:
        if self._db is None:
            self._db = get_database_service()
        return self._db

    @property
    def vector_db(self) -> VectorDBService:
        if self._vector_db is None:
            self._vector_db = get_vector_db_service()
        return self._vector_db

    @property
    def profile(self) -> UserProfileService:
        if self._profile is None:
            self._profile = get_profile_service()
        return self._profile

    @property
    def llm(self) -> BaseChatModel:
        if self._llm is None:
            from src.agent.engine import create_chat_model

            fast_model = os.getenv("MAEVE_FAST_MODEL", "gpt-5.6-luna")
            self._llm = create_chat_model(fast_model, temperature=0, max_tokens=1024)
        return self._llm

    async def extract_facts_from_messages(self, messages: List[BaseMessage]) -> List[Dict[str, Any]]:
        """
        Extrai apenas fatos duráveis (decisões, mudanças de foco/trabalho/estudo, preferências
        e estado de projetos) a partir das mensagens de uma sessão encerrada.
        Aplica short-circuit zero-token quando não há conteúdo relevante.
        """
        dialogue: List[Dict[str, str]] = []
        has_substantial_human_msg = False

        for msg in messages or []:
            if isinstance(msg, HumanMessage):
                txt = _msg_to_text(msg)
                if not txt:
                    continue
                if txt.lower().split()[0] in IGNORED_COMMANDS:
                    continue
                if len(txt) >= 25:
                    has_substantial_human_msg = True
                dialogue.append({"role": "Erik", "text": txt[:500]})
            elif isinstance(msg, AIMessage):
                if getattr(msg, "tool_calls", None):
                    continue
                txt = _msg_to_text(msg)
                if not txt:
                    continue
                dialogue.append({"role": "Maeve", "text": txt[:500]})

        if not has_substantial_human_msg or not dialogue:
            return []

        transcript_lines = [f"{item['role']}: {item['text']}" for item in dialogue[-30:]]
        transcript = "\n".join(transcript_lines)

        prompt = f"""Analise a transcrição abaixo entre o Erik e a Maeve e extraia APENAS fatos duráveis e úteis para a memória de longo prazo.

Categorias válidas:
- foco_atual
- estilo_cognitivo
- carreira_stack
- preferencia_pessoal
- cultura_gostos
- ritmo_energia

Regras estritas:
1. Ignore cumprimentos, dúvidas passageiras, pedidos operacionais pontuais ("cria tarefa X às 14h") e conversa descartável.
2. Extraia apenas: mudanças de foco/disciplina/trabalho, decisões técnicas/arquiteturais, preferências duráveis, hábitos e estado relevante de projetos.
3. Se não houver nenhum fato durável, retorne {{"facts": []}}.
4. Responda APENAS em JSON estrito no formato:
{{"facts": [{{"category": "foco_atual", "project_slug": "pm001", "fact": "Texto conciso do fato"}}]}}
(use project_slug como null quando não se referir a um projeto específico, ex.: "maeve", "pm001", "ifood").

Transcrição:
{transcript}
"""

        try:
            res = await self.llm.ainvoke(prompt)
            parsed = _extract_json_object(getattr(res, "content", res))
            raw_facts = (parsed or {}).get("facts", [])
            if not isinstance(raw_facts, list):
                return []

            cleaned: List[Dict[str, Any]] = []
            for entry in raw_facts:
                if not isinstance(entry, dict):
                    continue
                fact_txt = str(entry.get("fact", "")).strip()
                if not fact_txt:
                    continue
                cleaned.append({
                    "category": normalize_category(entry.get("category")),
                    "project_slug": normalize_project_slug(entry.get("project_slug")),
                    "fact": fact_txt,
                })
            return cleaned
        except Exception as e:
            logger.warning("Falha ao extrair fatos da sessão via LLM: %s", e)
            return []

    async def _get_active_insights_safe(self, limit: int = 50) -> List[Dict[str, Any]]:
        try:
            return await self.db.get_user_insights(
                user_id=self.CANONICAL_USER_ID,
                limit=limit,
                active_only=True,
            )
        except TypeError:
            return await self.db.get_user_insights(user_id=self.CANONICAL_USER_ID, limit=limit)
        except Exception as e:
            logger.warning("Falha ao carregar insights ativos no Supabase: %s", e)
            return []

    async def _upsert_insight_vector(
        self,
        record_id: str,
        category: str,
        fact: str,
        source: str,
        project_slug: Optional[str],
    ) -> None:
        try:
            proj_suffix = f" [Projeto: {project_slug}]" if project_slug else ""
            text_for_vector = f"Insight de perfil do Erik [{category}]{proj_suffix}: {fact} (Fonte: {source})"
            metadata = {
                "point_id": record_id,
                "path": f"memory://insight/{record_id}",
                "type": "user_insight",
                "status": "active",
                "category": category,
                "project_slug": project_slug or "",
                "source": source,
                "created_at": datetime.now().isoformat(),
            }
            await self.vector_db.upsert_documents(texts=[text_for_vector], metadatas=[metadata])
        except Exception as e:
            logger.warning("Não foi possível vetorizar insight %s no Qdrant: %s", record_id, e)

    async def _delete_insight_vector(self, record_id: str) -> None:
        try:
            await self.vector_db.delete_point(record_id)
        except Exception as e:
            logger.warning("Não foi possível remover vetor %s do Qdrant: %s", record_id, e)

    async def _add_insight_db(
        self,
        category: str,
        fact: str,
        source: str,
        project_slug: Optional[str],
    ) -> Optional[str]:
        try:
            return await self.db.add_user_insight(
                user_id=self.CANONICAL_USER_ID,
                category=category,
                insight=fact,
                source=source,
                project_slug=project_slug,
                status="active",
            )
        except TypeError:
            return await self.db.add_user_insight(
                user_id=self.CANONICAL_USER_ID,
                category=category,
                insight=fact,
                source=source,
            )

    async def _plan_reconciliation_actions(
        self,
        candidates: List[Dict[str, Any]],
        active_insights: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Decide via LLM quais operações Mem0 (`ADD`, `UPDATE`, `ARCHIVE`, `NOOP`) aplicar."""
        if not candidates:
            return []
        if not active_insights:
            return [
                {
                    "action": "ADD",
                    "target_id": None,
                    "category": c["category"],
                    "project_slug": c["project_slug"],
                    "fact": c["fact"],
                }
                for c in candidates
            ]

        existing_payload = [
            {
                "id": str(item.get("id")),
                "category": item.get("category"),
                "project_slug": item.get("project_slug"),
                "insight": item.get("insight"),
            }
            for item in active_insights
            if item.get("id") and item.get("insight")
        ]

        prompt = f"""Você é o reconciliador temporal de memória da Maeve (estilo Mem0/Graphiti).
Compare os FATOS CANDIDATOS com os FATOS ATIVOS existentes e decida a operação exata para cada candidato.

Operações permitidas:
- "ADD": informação genuinamente nova, que não substitui nem duplica nenhum fato ativo.
- "UPDATE": o candidato evolui, atualiza ou contradiz um fato ativo existente (ex.: mudança de empresa, disciplina de mestrado, arquitetura ou preferência). Informe "target_id" com o id exato do fato substituído.
- "ARCHIVE": o candidato indica que um fato ativo deixou de ser verdade/foi abandonado sem substituto. Informe "target_id".
- "NOOP": o candidato é semanticamente duplicado de um fato ativo já registrado.

Fatos ATIVOS existentes:
{json.dumps(existing_payload, ensure_ascii=False)}

Fatos CANDIDATOS:
{json.dumps(candidates, ensure_ascii=False)}

Responda APENAS em JSON estrito no formato:
{{"actions": [{{"action": "ADD|UPDATE|ARCHIVE|NOOP", "target_id": "uuid-ou-null", "category": "categoria", "project_slug": "slug-ou-null", "fact": "texto do fato"}}]}}
"""

        try:
            res = await self.llm.ainvoke(prompt)
            parsed = _extract_json_object(getattr(res, "content", res))
            raw_actions = (parsed or {}).get("actions", [])
            if isinstance(raw_actions, list) and raw_actions:
                return [a for a in raw_actions if isinstance(a, dict)]
        except Exception as e:
            logger.warning("Falha na reconciliação via LLM (%s). Aplicando fallback ADD.", e)

        return [
            {
                "action": "ADD",
                "target_id": None,
                "category": c["category"],
                "project_slug": c["project_slug"],
                "fact": c["fact"],
            }
            for c in candidates
        ]

    async def reconcile_facts(
        self,
        candidate_facts: List[Dict[str, Any]],
        source: str = "mem0",
        sync_obsidian: bool = True,
    ) -> Dict[str, Any]:
        """Executa o pipeline completo `Compare -> Decide -> Apply` e mantém Supabase, Qdrant e Obsidian alinhados."""
        stats: Dict[str, Any] = {
            "added": 0,
            "updated": 0,
            "archived": 0,
            "noop": 0,
            "actions": [],
        }
        if not candidate_facts:
            return stats

        active_insights = await self._get_active_insights_safe(limit=50)
        active_by_id = {str(item["id"]): item for item in active_insights if item.get("id")}
        existing_texts_lower = {
            str(item.get("insight", "")).strip().lower()
            for item in active_insights
            if item.get("insight")
        }

        normalized_candidates: List[Dict[str, Any]] = []
        for raw in candidate_facts:
            fact_txt = str(raw.get("fact", "")).strip()
            if not fact_txt:
                continue
            cat = normalize_category(raw.get("category"))
            proj = normalize_project_slug(raw.get("project_slug"))
            if fact_txt.lower() in existing_texts_lower:
                stats["noop"] += 1
                stats["actions"].append({
                    "action": "NOOP",
                    "id": None,
                    "target_id": None,
                    "category": cat,
                    "project_slug": proj,
                    "fact": fact_txt,
                })
                continue
            normalized_candidates.append({
                "category": cat,
                "project_slug": proj,
                "fact": fact_txt,
            })

        planned_actions = await self._plan_reconciliation_actions(normalized_candidates, active_insights)

        for entry in planned_actions:
            action = str(entry.get("action", "ADD")).upper().strip()
            target_id = entry.get("target_id")
            target_id_str = str(target_id).strip() if target_id else None
            cat = normalize_category(entry.get("category"))
            proj = normalize_project_slug(entry.get("project_slug"))
            fact_txt = str(entry.get("fact", "")).strip()

            if action == "NOOP":
                stats["noop"] += 1
                stats["actions"].append({
                    "action": "NOOP",
                    "id": None,
                    "target_id": target_id_str,
                    "category": cat,
                    "project_slug": proj,
                    "fact": fact_txt,
                })
                continue

            if action == "ARCHIVE":
                if target_id_str and target_id_str in active_by_id:
                    try:
                        await self.db.archive_user_insight(target_id_str)
                    except Exception as e:
                        logger.warning("Falha ao arquivar insight %s no Supabase: %s", target_id_str, e)
                    await self._delete_insight_vector(target_id_str)
                    stats["archived"] += 1
                    stats["actions"].append({
                        "action": "ARCHIVE",
                        "id": target_id_str,
                        "target_id": target_id_str,
                        "category": cat,
                        "project_slug": proj,
                        "fact": fact_txt,
                    })
                else:
                    stats["noop"] += 1
                continue

            if not fact_txt:
                stats["noop"] += 1
                continue

            # Se UPDATE apontar para ID inexistente/alucinado, degrada com segurança para ADD
            if action == "UPDATE" and (not target_id_str or target_id_str not in active_by_id):
                action = "ADD"
                target_id_str = None

            new_id = None
            try:
                new_id = await self._add_insight_db(cat, fact_txt, source, proj)
            except Exception as e:
                logger.warning("Falha ao persistir insight no Supabase: %s", e)

            if action == "UPDATE" and target_id_str:
                if new_id:
                    try:
                        await self.db.supersede_user_insight(target_id_str, new_id)
                    except Exception as e:
                        logger.warning("Falha ao marcar insight %s como superseded: %s", target_id_str, e)
                await self._delete_insight_vector(target_id_str)
                if new_id:
                    await self._upsert_insight_vector(new_id, cat, fact_txt, source, proj)
                stats["updated"] += 1
                stats["actions"].append({
                    "action": "UPDATE",
                    "id": new_id,
                    "target_id": target_id_str,
                    "category": cat,
                    "project_slug": proj,
                    "fact": fact_txt,
                })
            else:
                if new_id:
                    await self._upsert_insight_vector(new_id, cat, fact_txt, source, proj)
                stats["added"] += 1
                stats["actions"].append({
                    "action": "ADD",
                    "id": new_id,
                    "target_id": None,
                    "category": cat,
                    "project_slug": proj,
                    "fact": fact_txt,
                })

        if (stats["added"] + stats["updated"] + stats["archived"]) > 0:
            try:
                get_session_service().invalidate_cache()
            except Exception as cache_err:
                logger.debug("Aviso ao invalidar cache de sessão: %s", cache_err)
            if sync_obsidian:
                try:
                    await self.profile.sync_profile_to_obsidian(user_id=self.CANONICAL_USER_ID)
                except Exception as obs_err:
                    logger.warning("Não foi possível sincronizar nota de perfil no Obsidian: %s", obs_err)

        return stats

    async def ingest_explicit_insight(
        self,
        category: str,
        insight: str,
        source: str = "chat",
        project_slug: Optional[str] = None,
        sync_obsidian: bool = True,
    ) -> Dict[str, Any]:
        """Reconcilia e persiste um único insight explícito (ex.: via MCP `log_user_insight`)."""
        cat = normalize_category(category)
        proj = normalize_project_slug(project_slug)
        insight_clean = (insight or "").strip()

        stats = await self.reconcile_facts(
            [{"category": cat, "project_slug": proj, "fact": insight_clean}],
            source=source,
            sync_obsidian=sync_obsidian,
        )
        primary = stats["actions"][0] if stats["actions"] else {"action": "NOOP", "id": None, "target_id": None}
        return {
            "success": True,
            "id": primary.get("id"),
            "action": primary.get("action", "ADD"),
            "superseded_id": primary.get("target_id") if primary.get("action") == "UPDATE" else None,
            "category": cat,
            "project_slug": proj,
            "insight": insight_clean,
            "source": source,
            "stats": stats,
        }

    async def process_closed_session(
        self,
        user_id: str,
        chat_id: str,
        session_number: int,
    ) -> Dict[str, Any]:
        """Extrai e reconcilia fatos duráveis de uma sessão encerrada do Telegram de forma idempotente."""
        lock_key = f"{user_id}:{chat_id}:{session_number}"
        if lock_key in self._in_flight_sessions:
            return {"skipped": True, "reason": "in_flight", "session_number": session_number}

        self._in_flight_sessions.add(lock_key)
        try:
            maeve = get_maeve_agent()
            if maeve is None:
                return {"skipped": True, "reason": "agent_unavailable", "session_number": session_number}

            thread_id = f"tg-{user_id}-s{session_number}"
            messages = await maeve.get_thread_messages(thread_id)
            if not messages:
                await self.db.mark_session_extracted(user_id, chat_id, session_number)
                return {
                    "skipped": False,
                    "session_number": session_number,
                    "facts_extracted": 0,
                    "stats": {"added": 0, "updated": 0, "archived": 0, "noop": 0, "actions": []},
                }

            facts = await self.extract_facts_from_messages(messages)
            stats = await self.reconcile_facts(facts, source=f"telegram_s{session_number}")
            await self.db.mark_session_extracted(user_id, chat_id, session_number)

            logger.info(
                "🧠 [Mem0]: Sessão %s processada (facts=%d | +%d ~%d -%d =%d).",
                thread_id,
                len(facts),
                stats["added"],
                stats["updated"],
                stats["archived"],
                stats["noop"],
            )
            return {
                "skipped": False,
                "session_number": session_number,
                "facts_extracted": len(facts),
                "stats": stats,
            }
        except Exception as e:
            logger.error("Erro ao processar sessão encerrada %s: %s", lock_key, e, exc_info=True)
            return {"skipped": True, "reason": str(e), "session_number": session_number}
        finally:
            self._in_flight_sessions.discard(lock_key)
