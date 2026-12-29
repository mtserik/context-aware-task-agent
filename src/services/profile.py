from __future__ import annotations
import os
import logging
from datetime import datetime
from typing import Dict, Any, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from src.services.database import DatabaseService
    from src.services.obsidian import ObsidianService
    from src.services.vector_db import VectorDBService

from src.services.registry import get_database_service, get_obsidian_service, get_vector_db_service

logger = logging.getLogger("UserProfileService")

class UserProfileService:
    """
    Serviço de gerenciamento do Modelo Mental e Perfil Pessoal de Longo Prazo do Erik.
    Armazena insights comportamentais, cognitivos, operacionais e culturais no Supabase,
    vetoriza no Qdrant para busca semântica contínua e mantém atualizada a nota
    mestra 'Recursos/Perfil/Perfil Pessoal e Padrões - Erik.md' no Obsidian Vault.
    """

    CATEGORIES = {
        "foco_atual": "🎯 Focos e Metas Atuais",
        "estilo_cognitivo": "🧠 Estilo Cognitivo & Aprendizado",
        "carreira_stack": "💻 Carreira, Stack & Conhecimentos",
        "preferencia_pessoal": "🌿 Preferências Pessoais & Hábitos",
        "cultura_gostos": "🎬 Repertório Cultural & Pensamento Crítico",
        "ritmo_energia": "⚡ Ritmo Circadiano & Gestão de Energia"
    }

    CANONICAL_USER_ID = "default"

    # Baseline resiliente fundamentado no perfil atual do Erik (usado apenas como complemento aos insights do Supabase)
    DEFAULT_PROFILE = {
        "foco_atual": [
            "Mestrado IMECC/Unicamp: Construção de base sólida em Álgebra Linear e Geometria Analítica (PM001) antes de retomar Análise no Rn (PM003).",
            "Evolução arquitetural da Maeve: Parceira holística de vida, estudos e trabalho com paridade entre MCP e Telegram.",
            "Atuação em Dados e Engenharia de IA no iFood (Market Share, Databricks e automações)."
        ],
        "estilo_cognitivo": [
            "Alta profundidade analítica: Rende melhor em blocos de foco contínuos (Chunking de 1h30 a 2h) sem interrupções.",
            "Aversão à fragmentação e excesso de microtarefas operacionais; prefere foco direcionado e progresso visível.",
            "Raciocínio dedutivo e socrático: Prefere dominar a intuição geométrica e demonstração formal antes de avançar."
        ],
        "carreira_stack": [
            "Cientista de Dados / Engenheiro de IA: Especialista em Python, Machine Learning, RAG, Arquitetura Hexagonal, LLMs e Engenharia de Dados.",
            "Atuação estratégica em projetos de dados corporativos e produtos de alta escala."
        ],
        "preferencia_pessoal": [
            "Valoriza comunicação ágil, afiada, calorosa e sem burocracia ou rodeios corporativos.",
            "Usa o Segundo Cérebro (Obsidian) como centro de gravidade intelectual de longo prazo.",
            "Pratica o diário noturno como ritual de descompressão mental e fechamento de ciclo diário."
        ],
        "cultura_gostos": [
            "Aprecia cinema de horror psicológico, folk horror e dramas com camadas existenciais densas (ex: Ari Aster, Robert Eggers, Kubrick).",
            "Consome literatura de não-ficção profunda (história, antropologia, filosofia) com visão crítica.",
            "Usa o Sol de Entretenimento no Obsidian como laboratório ativo de pensamento crítico estilo Letterboxd/Goodreads."
        ],
        "ritmo_energia": [
            "Manhãs reservadas para planejamento e foco profundo; tardes voltadas para execução e tração.",
            "Noites dedicadas a wrap-up, descompressão reflexiva e desaceleração cognitiva."
        ]
    }

    def __init__(
        self,
        db_service: Optional[DatabaseService] = None,
        obsidian_service: Optional[ObsidianService] = None,
        vector_db_service: Optional[VectorDBService] = None
    ):
        self._db = db_service
        self._obsidian = obsidian_service
        self._vector_db = vector_db_service

    @property
    def db(self) -> DatabaseService:
        if self._db is None:
            self._db = get_database_service()
        return self._db

    @property
    def obsidian(self) -> ObsidianService:
        if self._obsidian is None:
            self._obsidian = get_obsidian_service()
        return self._obsidian

    @property
    def vector_db(self) -> VectorDBService:
        if self._vector_db is None:
            self._vector_db = get_vector_db_service()
        return self._vector_db

    async def add_insight(
        self,
        category: str,
        insight: str,
        source: str = "chat",
        user_id: str = "default",
        project_slug: Optional[str] = None,
        reconcile: bool = True,
    ) -> Dict[str, Any]:
        """
        Registra um novo insight sobre o Erik:
        - Se `reconcile=True` (padrão Mem0), executa reconciliação temporal (`ADD`, `UPDATE/superseded`, `NOOP`)
          via `MemoryEvolutionService`, mantendo Supabase, Qdrant e Obsidian sincronizados.
        - Se `reconcile=False`, grava diretamente com `point_id=record_id` no Qdrant.
        """
        cat = category.lower().strip()
        if cat not in self.CATEGORIES:
            cat = "preferencia_pessoal"

        insight_clean = insight.strip()
        effective_user_id = self.CANONICAL_USER_ID

        if reconcile:
            from src.domain.memory_evolution import MemoryEvolutionService
            evo = MemoryEvolutionService(
                db_service=self.db,
                vector_db_service=self.vector_db,
                profile_service=self,
            )
            return await evo.ingest_explicit_insight(
                category=cat,
                insight=insight_clean,
                source=source,
                project_slug=project_slug,
                sync_obsidian=True,
            )

        record_id = None
        # 1. Supabase (inserção direta sem reconciliação LLM)
        try:
            try:
                record_id = await self.db.add_user_insight(
                    user_id=effective_user_id,
                    category=cat,
                    insight=insight_clean,
                    source=source,
                    project_slug=project_slug,
                    status="active",
                )
            except TypeError:
                record_id = await self.db.add_user_insight(
                    user_id=effective_user_id,
                    category=cat,
                    insight=insight_clean,
                    source=source,
                )
        except Exception as e:
            logger.warning(f"Não foi possível salvar insight no Supabase: {e}")

        # 2. Qdrant (Memória Semântica Vetorial com point_id == UUID do Supabase)
        try:
            proj_suffix = f" [Projeto: {project_slug}]" if project_slug else ""
            text_for_vector = f"Insight de perfil do Erik [{cat}]{proj_suffix}: {insight_clean} (Fonte: {source})"
            metadata = {
                "type": "user_insight",
                "status": "active",
                "category": cat,
                "project_slug": project_slug or "",
                "source": source,
                "created_at": datetime.now().isoformat(),
            }
            if record_id:
                metadata["point_id"] = record_id
                metadata["path"] = f"memory://insight/{record_id}"
            await self.vector_db.upsert_documents(texts=[text_for_vector], metadatas=[metadata])
        except Exception as e:
            logger.warning(f"Não foi possível vetorizar insight no Qdrant: {e}")

        # 3. Atualiza Nota no Obsidian
        try:
            await self.sync_profile_to_obsidian(user_id=effective_user_id)
        except Exception as e:
            logger.warning(f"Não foi possível sincronizar nota de perfil no Obsidian: {e}")

        return {
            "success": True,
            "id": record_id,
            "action": "ADD",
            "superseded_id": None,
            "category": cat,
            "project_slug": project_slug,
            "insight": insight_clean,
            "source": source,
        }

    async def _fetch_active_insights_raw(self, query_user_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        try:
            return await self.db.get_user_insights(
                user_id=query_user_id,
                limit=limit,
                active_only=True,
            )
        except TypeError:
            return await self.db.get_user_insights(user_id=query_user_id, limit=limit)

    async def _load_prioritized_insights(
        self,
        user_id: str = "default",
        limit: int = 30,
        project_slug: Optional[str] = None,
    ) -> Dict[str, List[str]]:
        """
        Carrega insights priorizando SEMPRE os registros ativos mais recentes do Supabase antes do baseline estático.
        Unifica leituras no user_id canônico ('default') para garantir paridade entre MCP e Telegram.
        """
        insights_by_cat: Dict[str, List[str]] = {k: [] for k in self.CATEGORIES}
        extra_insights: List[str] = []
        project_insights: List[str] = []
        target_slug = project_slug.strip().lower() if project_slug else None

        # 1. Carrega insights dinâmicos ativos mais recentes do Supabase (ORDER BY created_at DESC)
        query_user_id = self.CANONICAL_USER_ID
        try:
            db_insights = await self._fetch_active_insights_raw(query_user_id=query_user_id, limit=limit)
            # Se a busca foi feita com um user_id legado específico e o canônico veio vazio, tenta o informado
            if not db_insights and user_id and user_id not in (self.CANONICAL_USER_ID, "unknown"):
                db_insights = await self._fetch_active_insights_raw(query_user_id=user_id, limit=limit)

            for item in db_insights or []:
                status = (item.get("status") or "active").lower().strip()
                if status in ("superseded", "archived"):
                    continue

                c = (item.get("category") or "").lower().strip()
                txt = (item.get("insight") or "").strip()
                item_slug = (item.get("project_slug") or "").strip().lower() or None
                if not txt:
                    continue

                display_txt = f"[{item_slug}] {txt}" if item_slug else txt
                if target_slug and item_slug == target_slug and txt not in project_insights:
                    project_insights.append(txt)

                if c in insights_by_cat:
                    if display_txt not in insights_by_cat[c]:
                        insights_by_cat[c].append(display_txt)
                else:
                    formatted_extra = f"[{c.upper()}] {display_txt}" if c else display_txt
                    if formatted_extra not in extra_insights:
                        extra_insights.append(formatted_extra)
        except Exception as e:
            logger.debug(f"Usando baseline padrão de perfil (Supabase offline ou vazio): {e}")

        # 2. Complementa com baseline apenas para preencher lacunas sem expulsar insights recentes
        for cat_key, default_items in self.DEFAULT_PROFILE.items():
            for d_item in default_items:
                if d_item not in insights_by_cat[cat_key]:
                    insights_by_cat[cat_key].append(d_item)

        if extra_insights:
            insights_by_cat["_extras"] = extra_insights
        if project_insights:
            insights_by_cat["_project"] = project_insights

        return insights_by_cat

    async def get_current_focus_items(self, user_id: str = "default", limit: int = 3) -> List[str]:
        """Retorna os focos prioritários mais recentes do Erik (Supabase primeiro, fallback no baseline)."""
        insights_by_cat = await self._load_prioritized_insights(user_id=user_id, limit=30)
        return insights_by_cat.get("foco_atual", [])[:limit]

    async def get_active_profile_summary(
        self,
        user_id: str = "default",
        project_slug: Optional[str] = None,
    ) -> str:
        """
        Gera um resumo Markdown estruturado do perfil e padrões ativos do Erik para ser injetado
        no get_personal_context (MCP) e no contexto vivo de sessão (Telegram).
        """
        insights_by_cat = await self._load_prioritized_insights(
            user_id=user_id,
            limit=30,
            project_slug=project_slug,
        )

        lines = ["## 👤 Modelo de Perfil & Padrões Ativos do Erik"]
        project_items = insights_by_cat.get("_project", [])
        if project_slug and project_items:
            lines.append(f"\n### 🚀 Contexto Ativo do Projeto: {project_slug.strip().lower()}")
            for item in project_items:
                lines.append(f"- {item}")

        for cat_key, title in self.CATEGORIES.items():
            items = insights_by_cat.get(cat_key, [])
            if items:
                lines.append(f"\n### {title}")
                for item in items[:4]:  # Top 4 mais recentes por categoria
                    lines.append(f"- {item}")

        extras = insights_by_cat.get("_extras", [])
        if extras:
            lines.append("\n### 📌 Outros Insights Recentes")
            for item in extras[:4]:
                lines.append(f"- {item}")

        return "\n".join(lines)

    async def sync_profile_to_obsidian(self, user_id: str = "default") -> None:
        """
        Regenera e salva a nota 'Recursos/Perfil/Perfil Pessoal e Padrões - Erik.md'
        mantendo o histórico completo dos padrões e preferências do Erik.
        """
        note_path = "Recursos/Perfil/Perfil Pessoal e Padrões - Erik.md"
        today = datetime.now().strftime("%Y-%m-%d")

        summary_md = await self.get_active_profile_summary(user_id=user_id)

        content = f"""---
title: "Perfil Pessoal e Padrões - Erik"
tipo: "perfil-pessoal"
data_atualizacao: "{today}"
tags:
  - pessoal
  - perfil
  - produtividade
  - modelo-mental
  - segundo-cerebro
---

# 👤 Perfil Pessoal, Cognitivo e Operacional — Erik

> [!ABSTRACT] **Memória Viva de Longo Prazo da Maeve**
> Este documento é atualizado continuamente pela Maeve a partir dos rituais de **Diário Noturno**, interações de estudo/trabalho e decisões registradas. Ele serve como a bússola para calibrar o tom de voz, o ritmo de sugestões e a proteção de foco do Erik.

---

{summary_md}

---

### 🔗 Conexões & Órbitas
- **MOC Central:** [[MOC - Produtividade e Vida]]
- **Carreira & Dados:** [[MOC - Data Science e Inteligência Artificial]]
- **Estudos Acadêmicos:** [[MOC - Análise no Rn]]
- **Cultura & Lazer:** [[MOC - Entretenimento e Cultura]]
"""
        commit_msg = f"Maeve: Atualizou perfil pessoal e padrões do Erik ({today})"
        await self.obsidian.write_note(note_path, content, commit_message=commit_msg)
