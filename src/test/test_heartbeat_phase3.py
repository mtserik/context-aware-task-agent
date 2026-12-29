import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage

from src.domain.heartbeat import (
    HeartbeatDomainService,
    classify_tasks_for_radar,
    is_quiet_hours,
)
from src.domain.models import KnowledgeResult, TaskResult
from src.services.database import DatabaseService

SP_TZ = ZoneInfo("America/Sao_Paulo")


class TestHeartbeatPhase3(unittest.IsolatedAsyncioTestCase):
    """
    Suíte de testes da Fase 3 — Heartbeat Inteligente:
    1. Quiet Hours (23h30–07h29 SP) bloqueia notificações, mantém Mem0 silencioso ativo
    2. Task Radar separa tarefas all-day de horário marcado + anti-repetição + cooldown 24h
    3. Resurfacing / Tutor Oral Socrático com histórico anti-repetição e supressão em chat ativo
    4. Domingo despacha Operative `vault_synthesis` 1 única vez
    5. Tool FastMCP `heartbeat_status` (status & trigger_resurfacing)
    """

    def _make_memory_db(self) -> DatabaseService:
        db = DatabaseService.__new__(DatabaseService)
        db._memory_preferences = {}
        db._memory_sessions = {}
        db.get_pool = AsyncMock(side_effect=RuntimeError("offline fallback"))
        db.get_idle_unextracted_sessions = AsyncMock(return_value=[])
        return db

    def _make_mock_tg(self):
        tg = MagicMock()
        tg.application = MagicMock()
        tg.application.bot = MagicMock()
        tg.application.bot.send_message = AsyncMock()
        return tg

    async def test_quiet_hours_blocks_notifications_but_runs_mem0_sync(self):
        """Durante Quiet Hours (23h30–07h29), nenhuma mensagem sai pro Telegram mas Mem0 silencioso roda."""
        self.assertTrue(is_quiet_hours(datetime(2026, 12, 29, 2, 15, tzinfo=SP_TZ)))
        self.assertTrue(is_quiet_hours(datetime(2026, 12, 29, 23, 45, tzinfo=SP_TZ)))
        self.assertTrue(is_quiet_hours(datetime(2026, 12, 29, 7, 29, tzinfo=SP_TZ)))
        self.assertFalse(is_quiet_hours(datetime(2026, 12, 29, 7, 30, tzinfo=SP_TZ)))

        db = self._make_memory_db()
        db.get_idle_unextracted_sessions = AsyncMock(return_value=[
            {"user_id": "12345", "chat_id": "12345", "session_count": 9}
        ])
        mock_evo = MagicMock()
        mock_evo.process_closed_session = AsyncMock(return_value={"skipped": False})
        mock_tg = self._make_mock_tg()

        hb = HeartbeatDomainService(db_service=db, memory_evolution_service=mock_evo, telegram_service=mock_tg)
        report = await hb.run_pulse(user_id="12345", now_sp=datetime(2026, 12, 29, 2, 15, tzinfo=SP_TZ))

        self.assertTrue(report["quiet_hours"])
        self.assertIn("mem0_idle_sync:1", report["actions_taken"])
        mock_evo.process_closed_session.assert_awaited_once_with("12345", "12345", 9)
        mock_tg.application.bot.send_message.assert_not_called()

    async def test_task_radar_distinguishes_all_day_and_prevents_duplicate_alerts(self):
        """All-day de hoje não é atrasada; horário marcado vencendo em 45m alerta 1 única vez."""
        now_sp = datetime(2026, 12, 29, 15, 0, tzinfo=SP_TZ)
        tasks = [
            # All-day de hoje (03:00 UTC == 00:00 SP) -> NÃO deve ser overdue nem due_soon
            {"id": "t_allday", "title": "Ler paper", "status": 0, "dueDate": "2026-12-29T03:00:00.000+0000"},
            # Horário marcado daqui 45 min (15:45 SP == 18:45 UTC) -> due_soon
            {"id": "t_soon", "title": "Call iFood", "status": 0, "dueDate": "2026-12-29T18:45:00.000+0000"},
        ]

        classified = classify_tasks_for_radar(tasks, now_sp, already_notified_ids=[])
        self.assertEqual([t["id"] for t in classified["due_soon"]], ["t_soon"])
        self.assertEqual(classified["overdue"], [])

        db = self._make_memory_db()
        mock_tg = self._make_mock_tg()
        mock_tasks = MagicMock()
        mock_tasks.get_tasks = AsyncMock(return_value=TaskResult(success=True, message="ok", data=tasks))

        hb = HeartbeatDomainService(db_service=db, tasks_service=mock_tasks, telegram_service=mock_tg)

        res1 = await hb.maybe_run_task_radar("12345", "12345", now_sp, actively_chatting=False)
        self.assertEqual(res1["due_soon_alerted"], 1)
        mock_tg.application.bot.send_message.assert_awaited_once()

        # Segundo pulso no mesmo dia -> não repete t_soon
        res2 = await hb.maybe_run_task_radar("12345", "12345", now_sp, actively_chatting=False)
        self.assertEqual(res2["due_soon_alerted"], 0)
        self.assertEqual(mock_tg.application.bot.send_message.await_count, 1)

    async def test_task_radar_overdue_suppressed_during_active_chat_and_cooldown(self):
        """Nudge de backlog (>=4 atrasadas) é suprimido em chat ativo e respeita cooldown 24h."""
        now_sp = datetime(2026, 12, 29, 15, 0, tzinfo=SP_TZ)
        overdue_tasks = [
            {"id": f"old_{i}", "title": f"Pendência {i}", "status": 0, "dueDate": "2026-12-27T03:00:00.000+0000"}
            for i in range(4)
        ]

        db = self._make_memory_db()
        mock_tg = self._make_mock_tg()
        mock_tasks = MagicMock()
        mock_tasks.get_tasks = AsyncMock(return_value=TaskResult(success=True, message="ok", data=overdue_tasks))
        hb = HeartbeatDomainService(db_service=db, tasks_service=mock_tasks, telegram_service=mock_tg)

        # Em conversa ativa -> suprime
        sup = await hb.maybe_run_task_radar("12345", "12345", now_sp, actively_chatting=True)
        self.assertFalse(sup["overdue_nudged"])
        mock_tg.application.bot.send_message.assert_not_called()

        # Sem conversa ativa -> dispara
        sent = await hb.maybe_run_task_radar("12345", "12345", now_sp, actively_chatting=False)
        self.assertTrue(sent["overdue_nudged"])
        self.assertEqual(mock_tg.application.bot.send_message.await_count, 1)

        # Dentro de 24h -> cooldown segura
        cooldown = await hb.maybe_run_task_radar("12345", "12345", now_sp + timedelta(hours=2), actively_chatting=False)
        self.assertFalse(cooldown["overdue_nudged"])
        self.assertEqual(mock_tg.application.bot.send_message.await_count, 1)

    async def test_resurfacing_rotates_notes_without_repeating_and_suppresses_in_chat(self):
        """Resurfacing gera flashcard socrático em nota de estudo e rotaciona para outra nota na vez seguinte."""
        db = self._make_memory_db()
        mock_tg = self._make_mock_tg()
        mock_vdb = MagicMock()
        mock_vdb.search_context = AsyncMock(return_value=[
            {
                "content": "Definição de transformação linear e núcleo em PM001.",
                "score": 0.85,
                "metadata": {"path": "Estudos/PM001_Transformacoes_Lineares.md"},
            },
            {
                "content": "Arquitetura Hexagonal aplicada na Maeve.",
                "score": 0.72,
                "metadata": {"path": "Projetos/Maeve_Arquitetura.md"},
            },
        ])
        mock_profile = MagicMock()
        mock_profile.get_current_focus_items = AsyncMock(return_value=["Dominar PM001"])
        mock_knowledge = MagicMock()
        mock_knowledge.get_note_content = AsyncMock(
            return_value=KnowledgeResult(success=True, message="Conteúdo de estudo sobre transformação linear e núcleo.")
        )
        mock_llm = AsyncMock()
        mock_llm.ainvoke = AsyncMock(return_value=AIMessage(
            content="🧠 *Flashcard Socrático do Segundo Cérebro*\nExplica geometricamente o núcleo trivial?"
        ))

        hb = HeartbeatDomainService(
            db_service=db,
            vector_db_service=mock_vdb,
            profile_service=mock_profile,
            knowledge_service=mock_knowledge,
            telegram_service=mock_tg,
            fast_llm=mock_llm,
        )

        # 1ª vez -> pega PM001 (modo socrático)
        r1 = await hb.trigger_resurfacing("12345", "12345", force=True, send_telegram=True)
        self.assertTrue(r1["triggered"])
        self.assertEqual(r1["note_path"], "Estudos/PM001_Transformacoes_Lineares.md")
        self.assertEqual(r1["mode"], "socratic")

        # 2ª vez -> não repete PM001, pega Maeve_Arquitetura
        r2 = await hb.trigger_resurfacing("12345", "12345", force=True, send_telegram=True)
        self.assertTrue(r2["triggered"])
        self.assertEqual(r2["note_path"], "Projetos/Maeve_Arquitetura.md")

    async def test_sunday_dispatches_weekly_vault_synthesis_once(self):
        """No domingo entre 09h e 11h, despacha Operative vault_synthesis uma única vez."""
        sunday_930 = datetime(2026, 12, 27, 9, 30, tzinfo=SP_TZ)
        db = self._make_memory_db()
        mock_worker = MagicMock()
        mock_worker.submit_job = AsyncMock(return_value={"short_id": "abc12345", "job_id": "abc12345-full"})

        hb = HeartbeatDomainService(db_service=db, operative_worker_service=mock_worker)

        first = await hb.maybe_trigger_weekly_review("12345", "12345", sunday_930)
        self.assertEqual(first, "abc12345")
        mock_worker.submit_job.assert_awaited_once()

        second = await hb.maybe_trigger_weekly_review("12345", "12345", sunday_930 + timedelta(minutes=1))
        self.assertIsNone(second)
        self.assertEqual(mock_worker.submit_job.await_count, 1)

    async def test_fastmcp_heartbeat_status_tool(self):
        """Valida execução da tool FastMCP heartbeat_status (status e trigger_resurfacing)."""
        from src.mcp.server import create_mcp_server

        mock_hb = MagicMock()
        mock_hb.get_status_report = AsyncMock(return_value="## 💓 Status do Heartbeat Inteligente\n- Quiet Hours: INATIVA")
        mock_hb.trigger_resurfacing = AsyncMock(return_value={
            "triggered": True,
            "note_path": "Estudos/PM001.md",
            "message": "🧠 *Flashcard Socrático*\nO que é autovetor?",
        })

        server = create_mcp_server()
        tool_fn = server._tool_manager._tools["heartbeat_status"].fn

        with patch("src.mcp.tools.heartbeat.get_heartbeat_service", return_value=mock_hb):
            out_status = await tool_fn(action="status")
            self.assertIn("Status do Heartbeat Inteligente", out_status)

            out_flash = await tool_fn(action="trigger_resurfacing")
            self.assertIn("autovetor", out_flash)


if __name__ == "__main__":
    unittest.main()
