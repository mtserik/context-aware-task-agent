import os
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.messages import HumanMessage, AIMessage
from src.services.profile import UserProfileService
from src.services.database import DatabaseService
from src.services.registry import get_session_service
from src.domain.session import SessionDomainService
from src.domain.models import TaskResult
from src.agent.tools import UNIFIED_AGENT_TOOLS, FASTMCP_TOOLS, get_unified_agent_tools


class TestTelegramMCPParity(unittest.IsolatedAsyncioTestCase):
    """
    Suíte de Testes de Alinhamento Telegram <-> Antigravity MCP:
    - Briefing matinal 100% dinâmico (zero texto chumbado de PM003/Q35)
    - Unificação de user_id ('default') e prioridade de insights recentes no UserProfileService
    - Singleton de SessionDomainService no registry
    - Rotação automática de thread_id por sessão (>2h / virada de dia) + comando /novo
    - Single-Brain Smart ReAct com catálogo unificado FastMCP + CRUD operacional
    - Fim do auto-RAG cego + preservação do resumo consolidado da sessão
    """

    # =========================================================================
    # 1. Perfil Unificado & Prioridade de Insights Recentes
    # =========================================================================

    async def test_profile_prioritizes_recent_supabase_insights_over_defaults(self):
        """Insights novos do Supabase devem aparecer antes do baseline e nunca ser cortados por [:4]."""
        mock_db = MagicMock()
        mock_db.get_user_insights = AsyncMock(return_value=[
            {"category": "foco_atual", "insight": "Foco 2027: PM001 Álgebra Linear com Prof. Cintya"},
            {"category": "foco_atual", "insight": "Novo projeto de Dashboards GAS no iFood"},
        ])

        profile = UserProfileService(db_service=mock_db)
        summary = await profile.get_active_profile_summary(user_id="999999")

        # Deve consultar sempre o user_id canônico 'default' e active_only=True para paridade MCP <-> Telegram
        mock_db.get_user_insights.assert_called_with(user_id="default", limit=30, active_only=True)
        self.assertIn("Foco 2027: PM001 Álgebra Linear com Prof. Cintya", summary)
        self.assertIn("Novo projeto de Dashboards GAS no iFood", summary)
        self.assertNotIn("50 questões da Prova 1", summary)
        self.assertNotIn("Trilha de Dados JDE", summary)

        # Insights do Supabase vêm antes dos defaults
        pos_new = summary.index("Foco 2027: PM001")
        pos_default = summary.index("Evolução arquitetural da Maeve")
        self.assertLess(pos_new, pos_default)

    async def test_session_domain_uses_canonical_profile_and_singleton(self):
        """SessionDomainService deve usar o mesmo UserProfileService do MCP e ser singleton no registry."""
        self.assertIs(get_session_service(), get_session_service())

        mock_tasks = MagicMock()
        mock_tasks.get_tasks = AsyncMock(return_value=TaskResult(success=True, message="- [ ] Revisar PR da Maeve"))

        mock_db = MagicMock()
        mock_db.get_user_insights = AsyncMock(return_value=[
            {"category": "foco_atual", "insight": "Alinhar Telegram ao padrão MCP"}
        ])

        with patch("src.domain.session.get_database_service", return_value=mock_db):
            service = SessionDomainService(task_service=mock_tasks)
            block = await service.build_session_context_block(user_id="123456789")

            self.assertIn("Alinhar Telegram ao padrão MCP", block)
            self.assertIn("Modelo de Perfil & Padrões Ativos do Erik", block)
            self.assertIn("Revisar PR da Maeve", block)
            mock_db.get_user_insights.assert_called_with(user_id="default", limit=30, active_only=True)

    # =========================================================================
    # 2. Briefing Matinal 100% Dinâmico
    # =========================================================================

    async def test_morning_briefing_is_dynamic_without_hardcoded_pm003(self):
        """Briefing matinal deve usar focos dinâmicos do perfil e não texto chumbado da PM003/Q35."""
        from src.services.circadian_worker import _send_morning_briefing

        mock_bot = MagicMock()
        mock_bot.application = MagicMock()
        mock_bot.application.bot = MagicMock()
        mock_bot.application.bot.send_message = AsyncMock()

        mock_profile = MagicMock()
        mock_profile.get_current_focus_items = AsyncMock(return_value=[
            "Dominar PM001 (Álgebra Linear e Geometria Analítica)",
            "Evolução arquitetural da Maeve (paridade MCP + Telegram)",
        ])

        mock_tasks_instance = MagicMock()
        mock_tasks_instance.get_tasks = AsyncMock(
            return_value=TaskResult(success=True, message="- [ ] Revisar arquitetura da Maeve")
        )

        with patch("src.services.circadian_worker.TaskDomainService", return_value=mock_tasks_instance), \
             patch("src.services.circadian_worker.get_profile_service", return_value=mock_profile):
            await _send_morning_briefing(mock_bot, "12345", "2026-12-28", "Segunda-feira")

        mock_bot.application.bot.send_message.assert_called_once()
        sent_text = mock_bot.application.bot.send_message.call_args.kwargs["text"]
        self.assertIn("Dominar PM001", sent_text)
        self.assertIn("Revisar arquitetura da Maeve", sent_text)
        self.assertNotIn("Q35", sent_text)
        self.assertNotIn("27 de 50", sent_text)
        self.assertNotIn("Prova 1", sent_text)

    # =========================================================================
    # 3. Rotação Automática de Sessão & Comando /novo
    # =========================================================================

    async def test_database_resolve_and_start_new_session_rotation(self):
        """resolve_session rotaciona thread_id após >2h e start_new_session força nova sessão."""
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

        # 1) Primeira interação -> s1
        db.get_pool = AsyncMock(return_value=_make_mock_pool(None))
        s1 = await db.resolve_session("42", "42", threshold_seconds=7200)
        self.assertTrue(s1["is_new_session"])
        self.assertEqual(s1["thread_id"], "tg-42-s1")

        # 2) Dentro de 2h no mesmo dia -> mantém s1 (usa timedelta curto para não cruzar meia-noite)
        db.get_pool = AsyncMock(return_value=_make_mock_pool((now_utc - timedelta(seconds=10), 1)))
        s1_cont = await db.resolve_session("42", "42", threshold_seconds=7200)
        self.assertFalse(s1_cont["is_new_session"])
        self.assertEqual(s1_cont["thread_id"], "tg-42-s1")

        # 3) Após 2h30 -> rotaciona para s2
        db.get_pool = AsyncMock(return_value=_make_mock_pool((now_utc - timedelta(hours=2, minutes=30), 1)))
        s2 = await db.resolve_session("42", "42", threshold_seconds=7200)
        self.assertTrue(s2["is_new_session"])
        self.assertEqual(s2["thread_id"], "tg-42-s2")

        # 4) /novo manual -> incrementa imediatamente para s3
        db.get_pool = AsyncMock(return_value=_make_mock_pool((2,)))
        s3 = await db.start_new_session("42", "42")
        self.assertTrue(s3["is_new_session"])
        self.assertEqual(s3["thread_id"], "tg-42-s3")

    async def test_telegram_novo_command_rotates_session_and_invalidates_cache(self):
        """Comando /novo força nova sessão no banco, invalida cache de contexto e confirma ao usuário."""
        from src.services.telegram_bot import TelegramBotService

        bot_service = TelegramBotService()
        bot_service.allowed_user_id = "12345"

        mock_update = MagicMock()
        mock_update.effective_user.id = 12345
        mock_update.effective_chat.id = 12345
        mock_update.message.reply_text = AsyncMock()

        mock_db = MagicMock()
        mock_db.start_new_session = AsyncMock(return_value={
            "is_new_session": True,
            "session_count": 5,
            "thread_id": "tg-12345-s5",
        })
        mock_session_svc = MagicMock()
        mock_session_svc.invalidate_cache = MagicMock()

        with patch("src.services.registry.get_database_service", return_value=mock_db), \
             patch("src.services.registry.get_session_service", return_value=mock_session_svc):
            await bot_service.novo_command(mock_update, MagicMock())

        mock_db.start_new_session.assert_called_once_with("12345", "12345")
        mock_session_svc.invalidate_cache.assert_called_once_with("12345")
        mock_update.message.reply_text.assert_called_once()
        self.assertIn("Sessão zerada", mock_update.message.reply_text.call_args[0][0])

    async def test_telegram_process_text_uses_rotated_thread_id(self):
        """_process_text deve passar o thread_id rotacionado por sessão para maeve.run_stream."""
        from src.services.telegram_bot import TelegramBotService

        bot_service = TelegramBotService()
        bot_service.allowed_user_id = "12345"

        captured_kwargs = {}

        async def fake_run_stream(msg, thread_id=None, session_context=None):
            captured_kwargs["thread_id"] = thread_id
            captured_kwargs["session_context"] = session_context
            yield {
                "event": "on_chat_model_end",
                "tags": [],
                "data": {"output": AIMessage(content="Tudo certo, Erik!")},
            }

        mock_agent = MagicMock()
        mock_agent.run_stream = fake_run_stream
        bot_service.maeve = mock_agent

        mock_db = MagicMock()
        mock_db.resolve_session = AsyncMock(return_value={
            "is_new_session": True,
            "session_count": 7,
            "thread_id": "tg-12345-s7",
        })
        mock_session_svc = MagicMock()
        mock_session_svc.invalidate_cache = MagicMock()
        mock_session_svc.get_living_session_context = AsyncMock(return_value="# CONTEXTO VIVO ATUAL")

        mock_update = MagicMock()
        mock_update.effective_user.id = 12345
        mock_update.effective_chat.id = 12345
        mock_update.message.reply_text = AsyncMock()

        mock_context = MagicMock()
        mock_context.bot.send_chat_action = AsyncMock()

        with patch("src.services.registry.get_database_service", return_value=mock_db), \
             patch("src.services.registry.get_session_service", return_value=mock_session_svc):
            await bot_service._process_text("Fala Maeve, vamos revisar o projeto", mock_update, mock_context)

        self.assertEqual(captured_kwargs["thread_id"], "tg-12345-s7")
        self.assertEqual(captured_kwargs["session_context"], "# CONTEXTO VIVO ATUAL")
        mock_session_svc.invalidate_cache.assert_called_once_with("12345")

    # =========================================================================
    # 4. Paridade de Ferramentas, Single-Brain Smart e Zero Contaminação RAG
    # =========================================================================

    def test_unified_agent_tools_parity_and_anthropic_schema_conversion(self):
        """UNIFIED_AGENT_TOOLS contém as 24 tools do FastMCP + CRUD TickTick sem duplicatas e converte para Anthropic."""
        from langchain_anthropic.chat_models import convert_to_anthropic_tool

        unified = get_unified_agent_tools()
        names = [t.name for t in unified]

        # Zero nomes duplicados
        self.assertEqual(len(names), len(set(names)))

        # Todas as 24 tools canônicas do FastMCP presentes
        for mcp_tool in FASTMCP_TOOLS:
            self.assertIn(mcp_tool.name, names)

        # Ferramentas operacionais complementares presentes
        self.assertIn("complete_ticktick_task", names)
        self.assertIn("reschedule_ticktick_task", names)
        self.assertIn("get_obsidian_note_content", names)
        self.assertIn("memory_search", names)

        # Todas convertem sem erro para o formato de tool da Anthropic (Prompt Caching)
        for t in unified:
            anth_tool = convert_to_anthropic_tool(t)
            self.assertIn("name", anth_tool)
            self.assertIn("input_schema", anth_tool)

    @patch("src.agent.engine.create_chat_model")
    @patch("src.agent.engine.get_vector_db_service")
    async def test_single_brain_smart_skips_auto_rag_and_preserves_session_summary(self, mock_vdb_getter, mock_create_model):
        """
        No modo Single-Brain Smart (padrão):
        1. Usa sempre smart_model_base com UNIFIED_AGENT_TOOLS (mesmo em chat/saudação).
        2. Não dispara auto-RAG cego (vector_db.search_context não é chamado).
        3. Preserva <resumo_sessao_consolidada> no SystemMessage em vez de descartá-lo.
        """
        from src.agent.engine import MaeveAgent

        mock_vdb = AsyncMock()
        mock_vdb.search_context = AsyncMock(return_value=[])
        mock_vdb_getter.return_value = mock_vdb

        captured_prompt_messages = []

        mock_smart = AsyncMock()
        mock_smart.model_name = "claude-3-5-sonnet-20241022"
        mock_smart.model = "claude-3-5-sonnet-20241022"
        mock_smart.bind_tools = MagicMock(return_value=mock_smart)
        mock_smart.bind = MagicMock(return_value=mock_smart)

        async def capture_invoke(msgs, **kwargs):
            captured_prompt_messages.extend(msgs)
            return AIMessage(content="Resposta limpa do Single-Brain Smart.")

        mock_smart.ainvoke = AsyncMock(side_effect=capture_invoke)

        mock_fast = AsyncMock()
        mock_fast.model_name = "gpt-5.6-luna"
        mock_fast.bind_tools = MagicMock(return_value=mock_fast)
        mock_fast.bind = MagicMock(return_value=mock_fast)
        mock_fast.ainvoke = AsyncMock(return_value=AIMessage(content="Decisão resumida da sessão atual."))

        def side_effect(model_name, **kwargs):
            return mock_smart if "sonnet" in model_name else mock_fast

        mock_create_model.side_effect = side_effect

        with patch.dict(os.environ, {"MAEVE_UNIFIED_BRAIN": "true", "MAEVE_TELEGRAM_SMART_ONLY": "true", "MAEVE_AUTO_RAG": "false"}):
            agent = MaeveAgent()
            agent.smart_model_base = mock_smart
            agent.fast_model_base = mock_fast
            agent.summarizer.max_messages = 4
            agent.summarizer.keep_count = 2
            agent.summarizer.llm = None  # resumo determinístico para o teste

            # Histórico longo (> 4 msgs) para acionar compactação na sessão atual
            long_history = [
                HumanMessage(content="Vamos desenhar o endpoint de métricas do projeto."),
                AIMessage(content="Combinado, vamos usar o warehouse wh_example_000000."),
                HumanMessage(content="Salva isso na nota Projetos/Dashboard_iFood.md"),
                AIMessage(content="Salvo em Projetos/Dashboard_iFood.md."),
                HumanMessage(content="E agora como seguimos?"),
            ]

            state = {
                "messages": long_history,
                "current_intent": "chat",
                "brain": "none",
                "session_context": "# CONTEXTO OPERACIONAL ATIVO",
            }

            res = await agent._call_model_node(state)

            # 1. Usou o modelo smart (não fast) e passou as tools unificadas via bind(tools=...)
            self.assertEqual(res["messages"][0].content, "Resposta limpa do Single-Brain Smart.")
            mock_smart.ainvoke.assert_called_once()
            mock_smart.bind.assert_called()

            # 2. Zero auto-RAG cego (busca semântica agora é sob demanda via tool memory_search)
            mock_vdb.search_context.assert_not_called()

            # 3. Resumo da sessão NÃO foi descartado — está no SystemMessage enviado ao modelo!
            sys_msg = captured_prompt_messages[0]
            sys_text = str(sys_msg.content)
            self.assertIn("<resumo_sessao_consolidada>", sys_text)
            self.assertIn("Dashboard_iFood.md", sys_text)

    async def test_fastmcp_create_task_returns_message(self):
        """Regressão: tool FastMCP create_task deve retornar result.message (não None)."""
        from src.mcp.server import create_mcp_server

        server = create_mcp_server()
        create_task_fn = server._tool_manager._tools["create_task"].fn

        mock_svc = MagicMock()
        mock_svc.create_task = AsyncMock(return_value=TaskResult(success=True, message="✅ Tarefa criada!"))

        with patch("src.mcp.tools.tasks.TaskDomainService", return_value=mock_svc):
            out = await create_task_fn(title="Testar Telegram alinhado")
            self.assertEqual(out, "✅ Tarefa criada!")


if __name__ == "__main__":
    unittest.main()
