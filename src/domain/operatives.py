from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
    from src.domain.knowledge import KnowledgeDomainService
    from src.services.database import DatabaseService
    from src.services.obsidian import ObsidianService
    from src.services.profile import UserProfileService
    from src.services.search import SearchService
    from src.services.vector_db import VectorDBService

from src.domain.temporal import resolve_temporal_context
from src.services.obsidian import sanitize_vault_filename
from src.services.registry import (
    get_database_service,
    get_obsidian_service,
    get_profile_service,
    get_search_service,
    get_vector_db_service,
)

logger = logging.getLogger("OperativeDomainService")


def _extract_llm_text(raw: Any) -> str:
    """Extrai texto limpo de retorno LangChain (str, list Anthropic ou AIMessage)."""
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


def _extract_title_from_markdown(markdown_text: str, fallback_title: str) -> str:
    """Extrai o primeiro header '# Título' de um Markdown ou usa o fallback sanitizado."""
    for line in (markdown_text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            candidate = stripped[2:].strip()
            if candidate:
                return sanitize_vault_filename(candidate)[:90].strip(" .")
    return sanitize_vault_filename(fallback_title)[:90].strip(" .")


def _ensure_wikilinks_section(markdown_body: str, related_notes: List[Dict[str, Any]]) -> str:
    """Garante que os [[wikilinks]] reais encontrados no Vault constem na nota final."""
    if not related_notes:
        return markdown_body
    missing = [n["wikilink"] for n in related_notes if n["wikilink"] not in markdown_body]
    if not missing:
        return markdown_body
    links_block = "\n".join(f"- {wl}" for wl in missing)
    if "## 🔗 Conexões no Segundo Cérebro" in markdown_body:
        return markdown_body.rstrip() + "\n" + links_block + "\n"
    return (
        markdown_body.rstrip()
        + "\n\n## 🔗 Conexões no Segundo Cérebro\n"
        + links_block
        + "\n"
    )


def _short_summary_from_markdown(markdown_body: str, max_chars: int = 360) -> str:
    """Gera resumo curto e legível para a notificação do Telegram."""
    lines = []
    for raw in (markdown_body or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith("---") or s.startswith("```"):
            continue
        lines.append(s)
        if len(" ".join(lines)) >= max_chars:
            break
    summary = " ".join(lines).strip()
    if len(summary) > max_chars:
        summary = summary[:max_chars].rstrip() + "..."
    return summary or "Nota salva no Obsidian Vault e indexada no Qdrant."


class OperativeDomainService:
    """
    Regras de domínio dos 3 Operatives autônomos (Fase 2 — OpenJarvis):
    1. `link_capture`: captura de URLs (artigos/docs/YouTube) com conexão automática via [[wikilinks]].
    2. `deep_research`: pesquisa multi-fonte com citações reais cruzada com o Qdrant.
    3. `vault_synthesis`: curadoria/review semanal (ou por tema) de Diários, Mem0 e Inbox.
    """

    def __init__(
        self,
        search_service: Optional[SearchService] = None,
        knowledge_service: Optional[KnowledgeDomainService] = None,
        vector_db_service: Optional[VectorDBService] = None,
        profile_service: Optional[UserProfileService] = None,
        obsidian_service: Optional[ObsidianService] = None,
        db_service: Optional[DatabaseService] = None,
        llm: Optional[BaseChatModel] = None,
        fast_llm: Optional[BaseChatModel] = None,
    ):
        self._search = search_service
        self._knowledge = knowledge_service
        self._vector_db = vector_db_service
        self._profile = profile_service
        self._obsidian = obsidian_service
        self._db = db_service
        self._llm = llm
        self._fast_llm = fast_llm

    @property
    def search(self) -> SearchService:
        if self._search is None:
            self._search = get_search_service()
        return self._search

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
    def db(self) -> DatabaseService:
        if self._db is None:
            self._db = get_database_service()
        return self._db

    @property
    def llm(self) -> BaseChatModel:
        if self._llm is None:
            from src.agent.engine import create_chat_model

            smart_model = os.getenv("MAEVE_SMART_MODEL", "claude-3-5-sonnet-20241022")
            self._llm = create_chat_model(smart_model, temperature=0.2, max_tokens=3072)
        return self._llm

    @property
    def fast_llm(self) -> BaseChatModel:
        if self._fast_llm is None:
            from src.agent.engine import create_chat_model

            fast_model = os.getenv("MAEVE_FAST_MODEL", "gpt-5.6-luna")
            self._fast_llm = create_chat_model(fast_model, temperature=0, max_tokens=512)
        return self._fast_llm

    async def _find_related_vault_notes(self, query_text: str, limit: int = 4) -> List[Dict[str, Any]]:
        """Busca notas reais do Obsidian no Qdrant para criar [[wikilinks]] verdadeiros."""
        if not query_text or not query_text.strip():
            return []
        try:
            hits = await self.vector_db.search_context(
                query=query_text[:1000],
                limit=limit + 3,
                score_threshold=0.58,
            )
        except Exception as e:
            logger.warning("Aviso ao buscar notas relacionadas no Qdrant: %s", e)
            return []

        seen_paths = set()
        related: List[Dict[str, Any]] = []
        for h in hits or []:
            meta = h.get("metadata") or {}
            path = str(meta.get("path") or "").replace("\\", "/")
            if not path or not path.endswith(".md") or path.startswith("memory://"):
                continue
            if path in seen_paths:
                continue
            seen_paths.add(path)
            note_name = os.path.splitext(os.path.basename(path))[0]
            related.append({
                "title": str(meta.get("title") or note_name),
                "wikilink": f"[[{note_name}]]",
                "path": path,
                "snippet": str(h.get("content") or "")[:350],
                "score": h.get("score"),
            })
            if len(related) >= limit:
                break
        return related

    async def _decompose_research_queries(self, topic: str, instructions: str = "") -> List[str]:
        """Decompõe o tema de pesquisa em até 3 sub-queries complementares."""
        prompt = (
            "Quebre o tema de pesquisa abaixo em até 3 queries objetivas e complementares "
            "para busca na web (em português ou inglês, conforme o tema).\n"
            'Responda APENAS JSON estrito: {"queries": ["q1", "q2", "q3"]}.\n\n'
            f"Tema: {topic}\n"
            + (f"Instruções adicionais: {instructions}\n" if instructions else "")
        )
        try:
            raw = await self.fast_llm.ainvoke(prompt)
            text = _extract_llm_text(raw)
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                parsed = json.loads(match.group(0))
                queries = parsed.get("queries")
                if isinstance(queries, list):
                    cleaned = [str(q).strip() for q in queries if str(q).strip()][:3]
                    if cleaned:
                        return cleaned
        except Exception as e:
            logger.debug("Fallback determinístico em _decompose_research_queries: %s", e)
        return [topic.strip()]

    async def run_link_capture(
        self,
        url: str,
        instructions: str = "",
        folder: str = "Inbox",
    ) -> Dict[str, Any]:
        """
        Operative `link_capture`: extrai URL (artigo/doc/GitHub/YouTube),
        sintetiza sob os focos ativos do Erik e conecta com notas existentes via [[wikilinks]].
        """
        extracted = await self.search.extract_url_content(url)
        if not extracted.get("success") and not extracted.get("content"):
            raise ValueError(
                f"Não foi possível extrair conteúdo de '{url}': {extracted.get('error') or 'conteúdo vazio'}"
            )

        temporal = resolve_temporal_context()
        today_iso = temporal["iso"][:10]
        src_title = extracted.get("title") or url
        src_content = extracted.get("content") or ""
        related = await self._find_related_vault_notes(f"{src_title}\n{src_content[:800]}", limit=4)

        try:
            focus_items = await self.profile.get_current_focus_items(limit=3)
        except Exception:
            focus_items = []

        related_block = "\n".join(
            f"- {n['wikilink']} (`{n['path']}`): {n['snippet']}" for n in related
        ) or "[Nenhuma nota diretamente relacionada encontrada]"
        focus_block = "\n".join(f"- {f}" for f in focus_items) or "[Sem focos explícitos]"
        extra_instr = f"\nInstruções adicionais do Erik:\n{instructions.strip()}\n" if instructions.strip() else ""

        prompt = f"""Você é a Maeve criando uma nota de captura estruturada para o Segundo Cérebro (Obsidian) do Erik.

Fonte capturada:
- URL: {url}
- Título original: {src_title}
- Tipo: {"YouTube" if extracted.get("is_youtube") else "Artigo / Web"}
- Data: {today_iso}

Focos ativos atuais do Erik:
{focus_block}

Notas já existentes no Vault relacionadas:
{related_block}
{extra_instr}
Conteúdo extraído:
{src_content[:9000]}

Redija a nota em Markdown limpo contendo:
1. `# <Título Claro e Conciso>` na primeira linha
2. `## 📌 Resumo Executivo` (3 a 5 bullets densos)
3. `## 🧠 Principais Conceitos & Insights` (use LaTeX MathJax `$...$` / `$$...$$` se houver matemática)
4. `## 🎯 Aplicação aos Focos do Erik` (conectando com o contexto real do Erik e respondendo às instruções, se houver)
5. `## 🔗 Conexões no Segundo Cérebro` (usando os `[[wikilinks]]` listados acima)
6. `## 🌐 Fonte` com link Markdown `[Título]({url})`

NÃO inclua frontmatter YAML (ele será adicionado automaticamente). Retorne apenas o Markdown da nota."""

        raw_note = await self.llm.ainvoke(prompt)
        markdown_body = _extract_llm_text(raw_note)
        if not markdown_body:
            markdown_body = f"# {src_title}\n\n## 📌 Resumo Executivo\n{src_content[:1200]}\n\n## 🌐 Fonte\n- [{src_title}]({url})\n"

        markdown_body = _ensure_wikilinks_section(markdown_body, related)
        note_title = _extract_title_from_markdown(markdown_body, src_title)
        target_folder = (folder or "Inbox").strip() or "Inbox"

        create_res = await self.knowledge.create_note(
            title=note_title,
            content=markdown_body,
            folder=target_folder,
            frontmatter={
                "source_url": url,
                "type": "captura_web",
                "captured_at": today_iso,
                "tags": ["captura", "operative"],
            },
            sync_vector_db=True,
        )
        if not create_res.success:
            raise RuntimeError(create_res.message)

        return {
            "job_type": "link_capture",
            "title": note_title,
            "path": create_res.path,
            "url": url,
            "connected_notes": [n["wikilink"] for n in related],
            "summary": _short_summary_from_markdown(markdown_body),
        }

    async def run_deep_research(
        self,
        topic: str,
        instructions: str = "",
        folder: str = "Projetos",
    ) -> Dict[str, Any]:
        """
        Operative `deep_research`: pesquisa multi-query com fontes reais cruzada com o Qdrant
        e salva um dossiê completo em Markdown no Obsidian Vault.
        """
        clean_topic = (topic or "").strip()
        if not clean_topic:
            raise ValueError("Tema de pesquisa vazio.")

        temporal = resolve_temporal_context()
        today_iso = temporal["iso"][:10]

        queries = await self._decompose_research_queries(clean_topic, instructions=instructions)
        sources = await self.search.multi_query_research(queries, max_results_per_query=4)
        related = await self._find_related_vault_notes(clean_topic, limit=4)

        sources_block = "\n\n".join(
            f"- **[{s['title']}]({s['url']})** (query: `{s['query']}`)\n  {s['content'][:600]}"
            for s in sources
        ) or "[Nenhuma fonte externa retornada — sintetize de forma honesta destacando lacunas.]"

        related_block = "\n".join(
            f"- {n['wikilink']} (`{n['path']}`): {n['snippet']}" for n in related
        ) or "[Nenhuma nota prévia diretamente relacionada no Vault]"

        extra_instr = f"\nInstruções adicionais do Erik:\n{instructions.strip()}\n" if instructions.strip() else ""

        prompt = f"""Você é a Maeve (Staff Software Engineer & Staff Data Scientist) elaborando um dossiê técnico para o Segundo Cérebro (Obsidian) do Erik.

Tema: {clean_topic}
Data: {today_iso}
Sub-queries executadas: {queries}
{extra_instr}
Conhecimento prévio no Vault do Erik:
{related_block}

Fontes web coletadas:
{sources_block}

Redija um dossiê estruturado em Markdown contendo:
1. `# <Título Claro do Dossiê>` na primeira linha
2. `## 🧭 Visão Geral`
3. `## 🔬 Análise Aprofundada & Trade-offs` (use LaTeX MathJax `$...$` / `$$...$$` se houver matemática)
4. `## 🛠️ Recomendações Práticas`
5. `## 🔗 Conexões no Segundo Cérebro` (com os `[[wikilinks]]` listados acima)
6. `## 🌐 Fontes Consultadas` (citando APENAS as URLs reais listadas acima no formato `[Título](url)`)

NÃO inclua frontmatter YAML. Retorne apenas o Markdown da nota."""

        raw_note = await self.llm.ainvoke(prompt)
        markdown_body = _extract_llm_text(raw_note)
        if not markdown_body:
            markdown_body = (
                f"# Dossiê: {clean_topic}\n\n"
                f"## 🌐 Fontes Consultadas\n"
                + "\n".join(f"- [{s['title']}]({s['url']})" for s in sources)
            )

        markdown_body = _ensure_wikilinks_section(markdown_body, related)
        dossier_title = _extract_title_from_markdown(markdown_body, clean_topic)
        target_folder = (folder or "Projetos").strip() or "Projetos"

        create_res = await self.knowledge.create_note(
            title=dossier_title,
            content=markdown_body,
            folder=target_folder,
            frontmatter={
                "type": "deep_research",
                "topic": clean_topic[:120],
                "sources_count": len(sources),
                "created_at": today_iso,
                "tags": ["pesquisa", "operative"],
            },
            sync_vector_db=True,
        )
        if not create_res.success:
            raise RuntimeError(create_res.message)

        return {
            "job_type": "deep_research",
            "title": dossier_title,
            "path": create_res.path,
            "sources_count": len(sources),
            "connected_notes": [n["wikilink"] for n in related],
            "summary": _short_summary_from_markdown(markdown_body),
        }

    async def run_vault_synthesis(
        self,
        scope: str = "semanal",
        instructions: str = "",
        folder: str = "Diário/Reviews",
    ) -> Dict[str, Any]:
        """
        Operative `vault_synthesis`: curadoria e review das notas recentes de `Diário/`,
        insights ativos do Mem0 e itens pendentes do `Inbox/`.
        """
        clean_scope = (scope or "semanal").strip() or "semanal"
        temporal = resolve_temporal_context()
        today_iso = temporal["iso"][:10]
        today_dt = datetime.strptime(today_iso, "%Y-%m-%d")
        cutoff_iso = (today_dt - timedelta(days=7)).strftime("%Y-%m-%d")

        all_notes: List[str] = []
        try:
            all_notes = await self.obsidian.list_all_notes()
        except Exception as e:
            logger.warning("Aviso ao listar notas do Vault em vault_synthesis: %s", e)

        normalized_notes = [n.replace("\\", "/") for n in all_notes]
        inbox_notes = sorted([
            n for n in normalized_notes
            if n.startswith("Inbox/") and n.endswith(".md") and not n.endswith(".gitkeep")
        ])

        diary_candidates = sorted(
            [
                n for n in normalized_notes
                if n.startswith("Diário/") and n.endswith(".md") and "/Reviews/" not in n
            ],
            reverse=True,
        )
        recent_diary_paths = [
            p for p in diary_candidates
            if os.path.splitext(os.path.basename(p))[0] >= cutoff_iso
        ][:7] or diary_candidates[:5]

        recent_diaries: List[Dict[str, str]] = []
        for d_path in recent_diary_paths:
            try:
                content = await self.obsidian.get_note_content(d_path)
                if content and content.strip():
                    recent_diaries.append({"path": d_path, "content": content[:1200]})
            except Exception:
                continue

        try:
            active_insights = await self.db.get_user_insights(
                user_id="default",
                limit=20,
                active_only=True,
            )
        except TypeError:
            active_insights = await self.db.get_user_insights(user_id="default", limit=20)
        except Exception:
            active_insights = []

        related_topic_notes: List[Dict[str, Any]] = []
        if clean_scope.lower() != "semanal":
            related_topic_notes = await self._find_related_vault_notes(clean_scope, limit=5)

        diaries_block = "\n\n".join(
            f"### {d['path']}\n{d['content']}" for d in recent_diaries
        ) or "[Nenhum diário recente encontrado]"
        insights_block = "\n".join(
            f"- [{i.get('category', 'geral')}] {i.get('insight', '')}" for i in active_insights
        ) or "[Nenhum insight ativo registrado]"
        inbox_block = "\n".join(f"- {p}" for p in inbox_notes[:20]) or "[Inbox zerado!]"
        related_block = "\n".join(
            f"- {n['wikilink']} (`{n['path']}`): {n['snippet']}" for n in related_topic_notes
        )
        extra_instr = f"\nInstruções adicionais do Erik:\n{instructions.strip()}\n" if instructions.strip() else ""

        prompt = f"""Você é a Maeve fazendo a curadoria e síntese do Segundo Cérebro (Obsidian) do Erik.

Escopo da síntese: {clean_scope}
Data: {today_iso}
{extra_instr}
## Diários Recentes ({len(recent_diaries)} analisados)
{diaries_block}

## Insights Ativos no Mem0
{insights_block}

## Notas Pendentes no Inbox ({len(inbox_notes)})
{inbox_block}
""" + (f"\n## Notas Relacionadas ao Tema '{clean_scope}'\n{related_block}\n" if related_block else "") + """
Redija uma nota de Review em Markdown limpo contendo:
1. `# Review <Escopo> — <Data>` na primeira linha
2. `## 🌟 Principais Avanços & Decisões`
3. `## ⚡ Padrões Cognitivos & Energia`
4. `## 🔗 Conexões Ocultas & Próximos Passos` (usando `[[wikilinks]]` reais das notas mencionadas)
5. `## 🗂️ Sugestão de Triagem do Inbox` (se houver notas pendentes)

NÃO inclua frontmatter YAML. Retorne apenas o Markdown da nota."""

        raw_note = await self.llm.ainvoke(prompt)
        markdown_body = _extract_llm_text(raw_note)
        if not markdown_body:
            markdown_body = (
                f"# Review {clean_scope.capitalize()} — {today_iso}\n\n"
                f"- Diários analisados: {len(recent_diaries)}\n"
                f"- Notas no Inbox: {len(inbox_notes)}\n"
            )

        markdown_body = _ensure_wikilinks_section(markdown_body, related_topic_notes)
        review_title = sanitize_vault_filename(f"{today_iso} - Review {clean_scope.capitalize()}")
        target_folder = (folder or "Diário/Reviews").strip() or "Diário/Reviews"

        create_res = await self.knowledge.create_note(
            title=review_title,
            content=markdown_body,
            folder=target_folder,
            frontmatter={
                "type": "vault_synthesis",
                "scope": clean_scope,
                "created_at": today_iso,
                "diaries_analyzed": len(recent_diaries),
                "inbox_count": len(inbox_notes),
                "tags": ["review", "sintese", "operative"],
            },
            sync_vector_db=True,
        )
        if not create_res.success:
            raise RuntimeError(create_res.message)

        return {
            "job_type": "vault_synthesis",
            "title": review_title,
            "path": create_res.path,
            "inbox_count": len(inbox_notes),
            "diaries_analyzed": len(recent_diaries),
            "summary": _short_summary_from_markdown(markdown_body),
        }
