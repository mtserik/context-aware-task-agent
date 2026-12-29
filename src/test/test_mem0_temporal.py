import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.messages import AIMessage, HumanMessage

from src.domain.memory_evolution import MemoryEvolutionService
from src.services.database import DatabaseService
from src.services.obsidian import ObsidianService
from src.services.profile import UserProfileService
from src.services.vector_db import VectorDBService


class TestMem0Temporal(unittest.IsolatedAsyncioTestCase):
    """
    Suíte de testes da Fase 1 — Mem0 & Memória Temporal:
    1. ADD de fato novo com point_id == UUID do Supabase no Qdrant
    2. UPDATE / Supersede temporal com remoção do vetor antigo e invalidação de cache
    3. ARCHIVE e NOOP (deduplicação determinística zero-token)
    4. Filtro estrito de ativos no VectorDBService e UserProfileService (+ project_slug)
    5. Extração pós-sessão idempotente e short-circuit zero-token em sessões triviais
    6. Gatilhos previous_session_count / should_extract_previous em resolve_session e start_new_session
    7. Fix sparse-checkout (`git add --sparse .`) + `_git_lock` sem deadlock em `ObsidianService`
    """

    def _make_mock_db(self, active_insights=None):
        db = MagicMock()
        db.get_user_insights = AsyncMock(return_value=active_insights or [])
        db.add_user_insight = AsyncMock(return_value="11111111-2222-3333-4444-555555555555")
        db.supersede_user_insight = AsyncMock(return_value=True)
        db.archive_user_insight = AsyncMock(return_value=True)
        db.mark_session_extracted = AsyncMock(return_value=None)
        return db

    def _make_mock_vdb(self):
        vdb = MagicMock()
        vdb.upsert_documents = AsyncMock(return_value=None)
        vdb.delete_point = AsyncMock(return_value=True)
        return vdb

    def _make_mock_profile(self):
        profile = MagicMock()
        profile.sync_profile_to_obsidian = AsyncMock(return_value=None)
        return profile

    async def test_reconcile_add_new_fact_uses_supabase_uuid_as_qdrant_point_id(self):
        """ADD grava no Supabase como 'active' e indexa no Qdrant com point_id == UUID do Supabase."""
        new_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        db = self._make_mock_db(active_insights=[])
        db.add_user_insight = AsyncMock(return_value=new_uuid)
        vdb = self._make_mock_vdb()
        profile = self._make_mock_profile()
        llm = AsyncMock()

        evo = MemoryEvolutionService(db_service=db, vector_db_service=vdb, profile_service=profile, llm=llm)
        mock_session_svc = MagicMock()
        mock_session_svc.invalidate_cache = MagicMock()

        with patch("src.domain.memory_evolution.get_session_service", return_value=mock_session_svc):
            stats = await evo.reconcile_facts(
                [{"category": "foco_atual", "project_slug": "PM001", "fact": "Cursar PM001 com Prof. Cintya em 2027"}],
                source="telegram_s4",
            )

        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["archived"], 0)
        self.assertEqual(stats["noop"], 0)
        # Sem fatos ativos prévios -> nem precisa gastar chamada de LLM para reconciliar
        llm.ainvoke.assert_not_called()

        db.add_user_insight.assert_awaited_once_with(
            user_id="default",
            category="foco_atual",
            insight="Cursar PM001 com Prof. Cintya em 2027",
            source="telegram_s4",
            project_slug="pm001",
            status="active",
        )
        vdb.upsert_documents.assert_awaited_once()
        upserted_meta = vdb.upsert_documents.call_args.kwargs["metadatas"][0]
        self.assertEqual(upserted_meta["point_id"], new_uuid)
        self.assertEqual(upserted_meta["status"], "active")
        self.assertEqual(upserted_meta["project_slug"], "pm001")
        mock_session_svc.invalidate_cache.assert_called_once()
        profile.sync_profile_to_obsidian.assert_awaited_once_with(user_id="default")

    async def test_reconcile_update_supersedes_old_insight_and_deletes_old_vector(self):
        """UPDATE marca o fato antigo como superseded, remove vetor antigo do Qdrant e invalida cache."""
        old_uuid = "11111111-1111-1111-1111-111111111111"
        new_uuid = "22222222-2222-2222-2222-222222222222"
        db = self._make_mock_db(active_insights=[
            {
                "id": old_uuid,
                "category": "foco_atual",
                "project_slug": "pm003",
                "insight": "Estudando PM003 Prova 1",
                "status": "active",
            }
        ])
        db.add_user_insight = AsyncMock(return_value=new_uuid)
        vdb = self._make_mock_vdb()
        profile = self._make_mock_profile()

        llm = AsyncMock()
        llm.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps({
            "actions": [
                {
                    "action": "UPDATE",
                    "target_id": old_uuid,
                    "category": "foco_atual",
                    "project_slug": "pm001",
                    "fact": "Foco em PM001 Álgebra Linear em 2027",
                }
            ]
        })))

        evo = MemoryEvolutionService(db_service=db, vector_db_service=vdb, profile_service=profile, llm=llm)
        mock_session_svc = MagicMock()
        mock_session_svc.invalidate_cache = MagicMock()

        with patch("src.domain.memory_evolution.get_session_service", return_value=mock_session_svc):
            res = await evo.ingest_explicit_insight(
                category="foco_atual",
                insight="Foco em PM001 Álgebra Linear em 2027",
                source="chat",
                project_slug="pm001",
            )

        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "UPDATE")
        self.assertEqual(res["id"], new_uuid)
        self.assertEqual(res["superseded_id"], old_uuid)

        db.supersede_user_insight.assert_awaited_once_with(old_uuid, new_uuid)
        vdb.delete_point.assert_awaited_once_with(old_uuid)
        upserted_meta = vdb.upsert_documents.call_args.kwargs["metadatas"][0]
        self.assertEqual(upserted_meta["point_id"], new_uuid)
        mock_session_svc.invalidate_cache.assert_called_once()
        profile.sync_profile_to_obsidian.assert_awaited_once()

    async def test_reconcile_archive_and_deterministic_noop(self):
        """Deduplicação exata retorna NOOP zero-token; ARCHIVE arquiva no DB e remove vetor do Qdrant."""
        old_uuid = "33333333-3333-3333-3333-333333333333"
        db = self._make_mock_db(active_insights=[
            {
                "id": old_uuid,
                "category": "foco_atual",
                "project_slug": "jde",
                "insight": "Trilha de Dados JDE",
                "status": "active",
            }
        ])
        vdb = self._make_mock_vdb()
        profile = self._make_mock_profile()
        llm = AsyncMock()

        # 1) NOOP determinístico (zero chamada ao LLM)
        evo = MemoryEvolutionService(db_service=db, vector_db_service=vdb, profile_service=profile, llm=llm)
        noop_stats = await evo.reconcile_facts(
            [{"category": "foco_atual", "project_slug": "jde", "fact": "trilha de dados jde"}]
        )
        self.assertEqual(noop_stats["noop"], 1)
        self.assertEqual(noop_stats["added"], 0)
        llm.ainvoke.assert_not_called()
        db.add_user_insight.assert_not_called()

        # 2) ARCHIVE
        llm.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps({
            "actions": [
                {
                    "action": "ARCHIVE",
                    "target_id": old_uuid,
                    "category": "foco_atual",
                    "project_slug": "jde",
                    "fact": "Saiu da JDE",
                }
            ]
        })))
        mock_session_svc = MagicMock()
        mock_session_svc.invalidate_cache = MagicMock()

        with patch("src.domain.memory_evolution.get_session_service", return_value=mock_session_svc):
            arch_stats = await evo.reconcile_facts(
                [{"category": "foco_atual", "project_slug": "jde", "fact": "Não trabalho mais na JDE"}]
            )

        self.assertEqual(arch_stats["archived"], 1)
        db.archive_user_insight.assert_awaited_once_with(old_uuid)
        vdb.delete_point.assert_awaited_once_with(old_uuid)
        mock_session_svc.invalidate_cache.assert_called_once()

    async def test_active_only_filters_in_vector_db_and_profile_summary(self):
        """VectorDB.search_context e ProfileService filtram superseded/archived e destacam project_slug."""
        vdb = VectorDBService()
        mock_client = AsyncMock()
        pt_old = MagicMock()
        pt_old.payload = {"content": "Fato antigo PM003", "status": "superseded", "type": "user_insight"}
        pt_old.score = 0.95
        pt_active = MagicMock()
        pt_active.payload = {"content": "Fato ativo PM001", "status": "active", "type": "user_insight"}
        pt_active.score = 0.88
        pt_note = MagicMock()
        pt_note.payload = {"content": "Nota Obsidian sem status", "path": "Projetos/Maeve.md"}
        pt_note.score = 0.80

        mock_response = MagicMock()
        mock_response.points = [pt_old, pt_active, pt_note]
        mock_client.query_points = AsyncMock(return_value=mock_response)
        vdb._get_client = AsyncMock(return_value=mock_client)
        vdb.embeddings = MagicMock()
        vdb.embeddings.aembed_query = AsyncMock(return_value=[0.1] * 1536)

        results = await vdb.search_context("mestrado", limit=2)
        self.assertEqual(len(results), 2)
        contents = [r["content"] for r in results]
        self.assertNotIn("Fato antigo PM003", contents)
        self.assertIn("Fato ativo PM001", contents)
        self.assertIn("Nota Obsidian sem status", contents)

        # ProfileService ignora superseded/archived e destaca project_slug
        mock_db = self._make_mock_db(active_insights=[
            {"id": "1", "category": "foco_atual", "insight": "Velho PM003", "status": "superseded", "project_slug": "pm003"},
            {"id": "2", "category": "foco_atual", "insight": "Arquivado JDE", "status": "archived", "project_slug": "jde"},
            {"id": "3", "category": "foco_atual", "insight": "Implementar Mem0 Temporal", "status": "active", "project_slug": "maeve"},
        ])
        profile = UserProfileService(db_service=mock_db)
        summary = await profile.get_active_profile_summary(project_slug="maeve")

        self.assertNotIn("Velho PM003", summary)
        self.assertNotIn("Arquivado JDE", summary)
        self.assertIn("Contexto Ativo do Projeto: maeve", summary)
        self.assertIn("Implementar Mem0 Temporal", summary)

    async def test_process_closed_session_skips_trivial_and_extracts_dense(self):
        """process_closed_session aplica short-circuit zero-token em sessão trivial e extrai sessão densa."""
        db = self._make_mock_db(active_insights=[])
        vdb = self._make_mock_vdb()
        profile = self._make_mock_profile()
        llm = AsyncMock()

        mock_agent = MagicMock()
        # 1) Sessão trivial ("oi")
        mock_agent.get_thread_messages = AsyncMock(return_value=[
            HumanMessage(content="oi"),
            AIMessage(content="Fala, Erik!"),
        ])

        evo = MemoryEvolutionService(db_service=db, vector_db_service=vdb, profile_service=profile, llm=llm)
        with patch("src.domain.memory_evolution.get_maeve_agent", return_value=mock_agent):
            res_trivial = await evo.process_closed_session("123", "123", 4)

        self.assertFalse(res_trivial["skipped"])
        self.assertEqual(res_trivial["facts_extracted"], 0)
        llm.ainvoke.assert_not_called()
        db.mark_session_extracted.assert_awaited_once_with("123", "123", 4)

        # 2) Sessão densa
        db.mark_session_extracted.reset_mock()
        mock_agent.get_thread_messages = AsyncMock(return_value=[
            HumanMessage(content="Decidi que em 2027 vou cursar PM001 Álgebra Linear antes de voltar pra PM003."),
            AIMessage(content="Excelente decisão estratégica, Erik!"),
        ])
        llm.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps({
            "facts": [
                {
                    "category": "foco_atual",
                    "project_slug": "pm001",
                    "fact": "Cursar PM001 Álgebra Linear em 2027 antes de retomar PM003",
                }
            ]
        })))

        mock_session_svc = MagicMock()
        mock_session_svc.invalidate_cache = MagicMock()
        with patch("src.domain.memory_evolution.get_maeve_agent", return_value=mock_agent), \
             patch("src.domain.memory_evolution.get_session_service", return_value=mock_session_svc):
            res_dense = await evo.process_closed_session("123", "123", 5)

        mock_agent.get_thread_messages.assert_awaited_once_with("tg-123-s5")
        self.assertEqual(res_dense["facts_extracted"], 1)
        self.assertEqual(res_dense["stats"]["added"], 1)
        db.mark_session_extracted.assert_awaited_once_with("123", "123", 5)

    async def test_database_session_rotation_signals_previous_extraction(self):
        """resolve_session e start_new_session retornam previous_session_count e should_extract_previous."""
        db = DatabaseService.__new__(DatabaseService)

        def _make_mock_pool(fetchone_value):
            mock_pool = MagicMock()
            mock_conn = MagicMock()
            mock_cur = AsyncMock()
            mock_cur.fetchone = AsyncMock(return_value=fetchone_value)
            mock_cur.execute = AsyncMock()
            mock_conn.cursor.return_value.__aenter__ = AsyncMock(return_value=mock_cur)
            mock_conn.cursor.return_value.__aexit__ = AsyncMock()
            mock_pool.connection.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
            mock_pool.connection.return_value.__aexit__ = AsyncMock()
            return mock_pool

        now_utc = datetime.now(timezone.utc)

        # Inativo há 3h, sessão 4 ainda não extraída (last_extracted=3) -> deve extrair s4
        db.get_pool = AsyncMock(return_value=_make_mock_pool((now_utc - timedelta(hours=3), 4, 3)))
        s_rot = await db.resolve_session("42", "42", threshold_seconds=7200)
        self.assertTrue(s_rot["is_new_session"])
        self.assertEqual(s_rot["previous_session_count"], 4)
        self.assertTrue(s_rot["should_extract_previous"])
        self.assertEqual(s_rot["thread_id"], "tg-42-s5")

        # Inativo há 3h, sessão 4 já extraída (last_extracted=4) -> não deve reextrair s4
        db.get_pool = AsyncMock(return_value=_make_mock_pool((now_utc - timedelta(hours=3), 4, 4)))
        s_rot_done = await db.resolve_session("42", "42", threshold_seconds=7200)
        self.assertFalse(s_rot_done["should_extract_previous"])

        # /novo manual com sessão 5 não extraída (last_extracted=4) -> deve extrair s5
        db.get_pool = AsyncMock(return_value=_make_mock_pool((5, 4)))
        s_new = await db.start_new_session("42", "42")
        self.assertEqual(s_new["previous_session_count"], 5)
        self.assertTrue(s_new["should_extract_previous"])
        self.assertEqual(s_new["thread_id"], "tg-42-s6")

    async def test_obsidian_stage_sparse_and_no_deadlock(self):
        """ObsidianService usa `git add --sparse .` e write_note não sofre deadlock com _git_lock."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = ObsidianService()
            service.vault_path = tmp_dir
            os.makedirs(os.path.join(tmp_dir, ".git"), exist_ok=True)

            captured_calls = []

            async def fake_run_git(args):
                captured_calls.append(list(args))
                if args[0] == "branch":
                    return "main"
                if args[0] == "status":
                    return ""
                if args[0] == "rev-list":
                    return "0"
                return ""

            with patch.object(service, "_run_git", side_effect=fake_run_git):
                await service.push("Maeve: teste sparse")
                self.assertIn(["add", "--sparse", "."], captured_calls)

            # Verifica que write_note executa sync() seguido de push() sem deadlock
            with patch.object(service, "_sync_unlocked", new_callable=AsyncMock) as mock_sync, \
                 patch.object(service, "_push_unlocked", new_callable=AsyncMock) as mock_push:
                await asyncio.wait_for(
                    service.write_note("Inbox/TesteLock.md", "# Teste", commit_message="Maeve: lock test"),
                    timeout=3.0,
                )
                mock_sync.assert_awaited_once()
                mock_push.assert_awaited_once_with(message="Maeve: lock test")


if __name__ == "__main__":
    unittest.main()
