import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.messages import AIMessage

from src.domain.models import KnowledgeResult
from src.domain.operatives import OperativeDomainService
from src.services.database import DatabaseService
from src.services.operative_worker import OperativeWorkerService


class TestOperativesPhase2(unittest.IsolatedAsyncioTestCase):
    """
    Suíte de testes da Fase 2 — Operatives (OpenJarvis Background Engine):
    1. Ciclo de vida agent_jobs (PENDING -> RUNNING -> COMPLETED) + busca por prefixo de 8 chars
    2. link_capture ponta a ponta com [[wikilinks]] reais do Qdrant
    3. deep_research ponta a ponta com múltiplas fontes e URLs reais
    4. vault_synthesis ponta a ponta (Diários + Mem0 + Inbox)
    5. OperativeWorkerService assíncrono + notificação formatada no Telegram
    6. Auto-recovery no boot (reexecuta attempts < 2, falha attempts >= 2)
    7. Tools FastMCP dispatch_operative e get_operative_status
    """

    def _make_in_memory_db(self) -> DatabaseService:
        db = DatabaseService.__new__(DatabaseService)
        db._memory_jobs = {}
        db.get_pool = AsyncMock(side_effect=RuntimeError("offline fallback"))
        db.get_user_insights = AsyncMock(return_value=[
            {"category": "foco_atual", "insight": "Foco em PM001 Álgebra Linear", "status": "active"},
        ])
        return db

    async def test_agent_jobs_lifecycle_and_short_prefix_lookup(self):
        """Valida PENDING -> RUNNING -> COMPLETED e lookup por prefixo de 8 caracteres."""
        db = self._make_in_memory_db()

        job_id = await db.create_agent_job(
            user_id="12345",
            chat_id="12345",
            job_type="link_capture",
            payload={"target": "https://example.com/artigo"},
        )
        short_id = job_id[:8]

        job = await db.get_agent_job(short_id)
        self.assertIsNotNone(job)
        self.assertEqual(job["id"], job_id)
        self.assertEqual(job["status"], "PENDING")
        self.assertEqual(job["attempts"], 0)

        attempts = await db.mark_agent_job_running(job_id)
        self.assertEqual(attempts, 1)
        job_running = await db.get_agent_job(job_id)
        self.assertEqual(job_running["status"], "RUNNING")
        self.assertEqual(job_running["attempts"], 1)

        await db.mark_agent_job_completed(job_id, {"path": "Inbox/Artigo.md", "title": "Artigo"})
        job_done = await db.get_agent_job(short_id)
        self.assertEqual(job_done["status"], "COMPLETED")
        self.assertEqual(job_done["result"]["path"], "Inbox/Artigo.md")

    async def test_link_capture_connects_existing_vault_wikilinks(self):
        """link_capture extrai URL, busca notas no Qdrant e garante [[wikilinks]] na nota salva."""
        mock_search = MagicMock()
        mock_search.extract_url_content = AsyncMock(return_value={
            "success": True,
            "url": "https://example.com/graphrag",
            "title": "Guia Prático de GraphRAG",
            "author": "Autor X",
            "is_youtube": False,
            "content": "GraphRAG combina grafos de conhecimento com busca vetorial para melhorar contexto.",
            "error": None,
        })

        mock_vdb = MagicMock()
        mock_vdb.search_context = AsyncMock(return_value=[
            {
                "content": "Arquitetura RAG da Maeve usando Qdrant",
                "score": 0.82,
                "metadata": {"path": "Projetos/Maeve RAG.md", "title": "Maeve RAG"},
            },
            {
                "content": "Insight de memória temporal",
                "score": 0.80,
                "metadata": {"path": "memory://insight/123", "title": "Mem0"},
            },
        ])

        mock_profile = MagicMock()
        mock_profile.get_current_focus_items = AsyncMock(return_value=["Evolução arquitetural da Maeve"])

        mock_knowledge = MagicMock()
        mock_knowledge.create_note = AsyncMock(
            return_value=KnowledgeResult(success=True, message="Criada", path="Inbox/Guia Prático de GraphRAG.md")
        )

        # Mesmo se o LLM esquecer o wikilink, _ensure_wikilinks_section deve injetar [[Maeve RAG]]
        mock_llm = AsyncMock()
        mock_llm.ainvoke = AsyncMock(return_value=AIMessage(
            content="# Guia Prático de GraphRAG\n\n## 📌 Resumo Executivo\n- Combina grafo + embeddings."
        ))

        domain = OperativeDomainService(
            search_service=mock_search,
            knowledge_service=mock_knowledge,
            vector_db_service=mock_vdb,
            profile_service=mock_profile,
            llm=mock_llm,
        )
        res = await domain.run_link_capture("https://example.com/graphrag")

        self.assertEqual(res["job_type"], "link_capture")
        self.assertEqual(res["path"], "Inbox/Guia Prático de GraphRAG.md")
        self.assertEqual(res["connected_notes"], ["[[Maeve RAG]]"])
        saved_content = mock_knowledge.create_note.call_args.kwargs["content"]
        self.assertIn("[[Maeve RAG]]", saved_content)
        self.assertNotIn("memory://insight/123", saved_content)

    async def test_deep_research_multi_query_saves_dossier_with_sources(self):
        """deep_research decompõe sub-queries, agrega fontes reais e salva dossiê em Projetos/."""
        mock_search = MagicMock()
        mock_search.multi_query_research = AsyncMock(return_value=[
            {
                "title": "Zep Graphiti Paper",
                "url": "https://arxiv.org/abs/2501.00001",
                "content": "Temporal knowledge graphs track valid_from and valid_until.",
                "query": "graphiti temporal memory",
            }
        ])

        mock_vdb = MagicMock()
        mock_vdb.search_context = AsyncMock(return_value=[
            {
                "content": "Mem0 na Maeve",
                "score": 0.77,
                "metadata": {"path": "Decisoes/ADR Mem0.md", "title": "ADR Mem0"},
            }
        ])

        mock_knowledge = MagicMock()
        mock_knowledge.create_note = AsyncMock(
            return_value=KnowledgeResult(success=True, message="OK", path="Projetos/Dossiê Temporal Memory.md")
        )

        mock_fast_llm = AsyncMock()
        mock_fast_llm.ainvoke = AsyncMock(return_value=AIMessage(
            content=json.dumps({"queries": ["graphiti temporal memory", "mem0 vs zep benchmark"]})
        ))

        mock_smart_llm = AsyncMock()
        mock_smart_llm.ainvoke = AsyncMock(return_value=AIMessage(
            content="# Dossiê Temporal Memory\n\n## 🌐 Fontes Consultadas\n- [Zep Graphiti Paper](https://arxiv.org/abs/2501.00001)"
        ))

        domain = OperativeDomainService(
            search_service=mock_search,
            knowledge_service=mock_knowledge,
            vector_db_service=mock_vdb,
            llm=mock_smart_llm,
            fast_llm=mock_fast_llm,
        )
        res = await domain.run_deep_research("Comparar Mem0 vs Zep/Graphiti")

        self.assertEqual(res["job_type"], "deep_research")
        self.assertEqual(res["sources_count"], 1)
        self.assertEqual(res["path"], "Projetos/Dossiê Temporal Memory.md")
        self.assertEqual(res["connected_notes"], ["[[ADR Mem0]]"])
        mock_search.multi_query_research.assert_awaited_once()

    async def test_vault_synthesis_reads_diaries_inbox_and_insights(self):
        """vault_synthesis lê Diário/, Inbox/ e insights ativos do Mem0 e salva em Diário/Reviews/."""
        mock_obsidian = MagicMock()
        mock_obsidian.list_all_notes = AsyncMock(return_value=[
            "Diário/2026-12-28.md",
            "Diário/Reviews/2026-12-21 - Review Semanal.md",
            "Inbox/Link pendente.md",
        ])
        mock_obsidian.get_note_content = AsyncMock(return_value="Avancei na arquitetura da Maeve 2.0.")

        mock_db = self._make_in_memory_db()
        mock_knowledge = MagicMock()
        mock_knowledge.create_note = AsyncMock(
            return_value=KnowledgeResult(success=True, message="OK", path="Diário/Reviews/2026-12-29 - Review Semanal.md")
        )

        mock_llm = AsyncMock()
        mock_llm.ainvoke = AsyncMock(return_value=AIMessage(
            content="# Review Semanal\n\n## 🌟 Principais Avanços\n- Evolução da Maeve."
        ))

        domain = OperativeDomainService(
            obsidian_service=mock_obsidian,
            db_service=mock_db,
            knowledge_service=mock_knowledge,
            llm=mock_llm,
        )
        res = await domain.run_vault_synthesis(scope="semanal")

        self.assertEqual(res["job_type"], "vault_synthesis")
        self.assertEqual(res["diaries_analyzed"], 1)
        self.assertEqual(res["inbox_count"], 1)
        self.assertEqual(mock_knowledge.create_note.call_args.kwargs["folder"], "Diário/Reviews")

    async def test_worker_submit_executes_async_and_notifies_telegram(self):
        """OperativeWorkerService retorna PENDING imediatamente, conclui em background e notifica Telegram."""
        db = self._make_in_memory_db()
        mock_domain = MagicMock()
        mock_domain.run_link_capture = AsyncMock(return_value={
            "job_type": "link_capture",
            "title": "Artigo Legal",
            "path": "Inbox/Artigo_Legal.md",
            "connected_notes": ["[[Maeve]]"],
            "summary": "Resumo enxuto do artigo.",
        })

        mock_tg = MagicMock()
        mock_tg.application = MagicMock()
        mock_tg.application.bot = MagicMock()
        mock_tg.application.bot.send_message = AsyncMock()

        worker = OperativeWorkerService(
            db_service=db,
            domain_service=mock_domain,
            telegram_service=mock_tg,
            max_concurrency=2,
        )

        submitted = await worker.submit_job(
            job_type="link_capture",
            payload={"target": "https://example.com/artigo"},
            user_id="99999",
            chat_id="99999",
            notify_telegram=True,
        )
        self.assertEqual(submitted["status"], "PENDING")
        await asyncio.gather(*list(worker._active_tasks), return_exceptions=True)

        stored = await db.get_agent_job(submitted["job_id"])
        self.assertEqual(stored["status"], "COMPLETED")
        mock_tg.application.bot.send_message.assert_awaited_once()
        sent_text = mock_tg.application.bot.send_message.call_args.kwargs["text"]
        self.assertIn("Artigo Legal", sent_text)
        self.assertIn("`Inbox/Artigo_Legal.md`", sent_text)

    async def test_worker_recover_pending_jobs_respects_max_attempts(self):
        """recover_pending_jobs retoma jobs com attempts < 2 e falha jobs com attempts >= 2."""
        db = self._make_in_memory_db()
        id_retry = await db.create_agent_job("42", "42", "vault_synthesis", {"target": "semanal"}, notify_telegram=False)
        id_exhausted = await db.create_agent_job("42", "42", "deep_research", {"target": "tema"}, notify_telegram=False)
        # Simula que o segundo job já sofreu 2 quedas
        await db.mark_agent_job_running(id_exhausted)
        await db.mark_agent_job_running(id_exhausted)

        mock_domain = MagicMock()
        mock_domain.run_vault_synthesis = AsyncMock(return_value={
            "job_type": "vault_synthesis",
            "title": "Review",
            "path": "Diário/Reviews/Review.md",
            "summary": "Feito",
        })

        worker = OperativeWorkerService(db_service=db, domain_service=mock_domain, telegram_service=MagicMock())
        recovered = await worker.recover_pending_jobs(max_attempts=2)
        await asyncio.gather(*list(worker._active_tasks), return_exceptions=True)

        self.assertEqual(recovered, 1)
        self.assertEqual((await db.get_agent_job(id_retry))["status"], "COMPLETED")
        self.assertEqual((await db.get_agent_job(id_exhausted))["status"], "FAILED")

    async def test_fastmcp_dispatch_and_status_tools(self):
        """Valida execução das tools FastMCP dispatch_operative e get_operative_status."""
        from src.mcp.server import create_mcp_server

        db = self._make_in_memory_db()
        mock_worker = MagicMock()
        mock_worker.submit_job = AsyncMock(return_value={
            "job_id": "abcdef12-3456-7890-abcd-ef1234567890",
            "short_id": "abcdef12",
            "job_type": "deep_research",
            "status": "PENDING",
        })

        server = create_mcp_server()
        dispatch_fn = server._tool_manager._tools["dispatch_operative"].fn
        status_fn = server._tool_manager._tools["get_operative_status"].fn

        with patch("src.mcp.tools.operatives.get_operative_worker_service", return_value=mock_worker), \
             patch("src.mcp.tools.operatives.get_database_service", return_value=db):
            out_dispatch = await dispatch_fn(job_type="deep_research", target="RAG híbrido")
            self.assertIn("abcdef12", out_dispatch)
            self.assertIn("PENDING", out_dispatch)

            jid = await db.create_agent_job("42", "42", "deep_research", {"target": "RAG híbrido"})
            await db.mark_agent_job_completed(jid, {"path": "Projetos/RAG.md", "summary": "Resumo ok"})

            out_single = await status_fn(job_id=jid[:8])
            self.assertIn("COMPLETED", out_single)
            self.assertIn("Projetos/RAG.md", out_single)

            out_list = await status_fn()
            self.assertIn("Últimos Operatives", out_list)
            self.assertIn(jid[:8], out_list)


if __name__ == "__main__":
    unittest.main()
