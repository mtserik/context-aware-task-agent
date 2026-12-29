import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from desktop.risk_gate import RiskLevel, RiskTierGate
from desktop.vision import capture_webcam, detect_vision_intent
from src.agent.engine import _apply_anthropic_history_cache, build_multimodal_human_message
from src.api.routes.chat import router as chat_router
from src.api.routes.desktop_ws import router as desktop_ws_router
from src.domain.tts_sanitizer import sanitize_for_tts
from src.services.desktop_gateway import DesktopGatewayService
from src.services.registry import get_desktop_bridge
from src.services.spotify import SpotifyService


class TestMVPDesktopPresence(unittest.IsolatedAsyncioTestCase):
    """
    Suíte de testes do MVP Maeve Desktop (Fases A, B e C):
    1. Sanitizador de texto para TTS (Markdown, código, URLs, LaTeX)
    2. Mensagem multimodal segura + preservação de imagem no Anthropic cache + /chat spoken_text
    3. Túnel WebSocket /ws/desktop (auth, voice_turn, e desktop_command remoto sem deadlock)
    4. Detecção de intenção de visão PT-BR e garantia de cap.release() na webcam
    5. RiskTierGate (SAFE, CONFIRM aprovado/rejeitado/timeout, BLOCKED)
    """

    def test_sanitize_for_tts_cleans_markdown_code_urls_and_latex(self):
        raw = (
            "## Resumo 🚀\n"
            "Pronto, Spotify abrindo aí! 🎵 ✅\n"
            "Veja em [GitHub](https://github.com/mtserik/context-aware-task-agent) ou https://exemplo.com.\n"
            "Em $\\mathbb{R}^n$, a norma é **importante** e `user_id`.\n"
            "$$\\int_0^1 x^2 dx = \\frac{1}{3}$$\n"
            "```python\nprint('hello')\n```"
        )
        spoken = sanitize_for_tts(raw)
        self.assertNotIn("```", spoken)
        self.assertNotIn("$$", spoken)
        self.assertNotIn("https://", spoken)
        self.assertNotIn("**", spoken)
        self.assertNotIn("`", spoken)
        self.assertNotIn("##", spoken)
        self.assertNotIn("🎵", spoken)
        self.assertNotIn("🚀", spoken)
        self.assertNotIn("✅", spoken)
        self.assertIn("Pronto, Spotify abrindo aí!", spoken)
        self.assertIn("GitHub", spoken)
        self.assertIn("Veja a fórmula no card", spoken)
        self.assertIn("Veja o código no card", spoken)
        self.assertIn("R elevado a n", spoken)

    def test_multimodal_human_message_and_cache_preservation(self):
        msg = build_multimodal_human_message(
            text="Olha esse erro na tela",
            image_base64="data:image/jpeg;base64,ZmFrZV9pbWFnZQ==",
            image_media_type="image/jpeg",
            user_id="erik",
            chat_id="desktop",
        )
        self.assertIsInstance(msg.content, list)
        self.assertEqual(msg.content[0]["type"], "text")
        self.assertEqual(msg.content[1]["type"], "image_url")
        self.assertEqual(msg.content[1]["image_url"]["url"], "data:image/jpeg;base64,ZmFrZV9pbWFnZQ==")

        history = [msg, AIMessage(content="Vi o erro.")]
        cached = _apply_anthropic_history_cache(history)
        cached_human = cached[0]
        self.assertIsInstance(cached_human.content, list)
        self.assertEqual(cached_human.content[0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(cached_human.content[1]["type"], "image_url")

    def test_chat_endpoint_returns_spoken_text(self):
        app = FastAPI()
        app.include_router(chat_router)

        mock_agent = MagicMock()
        mock_agent.run = AsyncMock(return_value="Pronto! **Spotify** aberto em `windows`.")

        with patch("src.api.routes.chat.get_maeve_agent", return_value=mock_agent), \
             patch("src.api.deps.API_KEY", ""):
            client = TestClient(app)
            resp = client.post(
                "/chat",
                json={
                    "message": "Olha minha tela",
                    "thread_id": "t1",
                    "image_base64": "ZmFrZQ==",
                },
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["response"], "Pronto! **Spotify** aberto em `windows`.")
            self.assertEqual(data["spoken_text"], "Pronto! Spotify aberto em windows.")
            # Confirma que o agente recebeu HumanMessage multimodal
            sent_arg = mock_agent.run.await_args.args[0]
            self.assertIsInstance(sent_arg, HumanMessage)
            self.assertIsInstance(sent_arg.content, list)

    def test_desktop_ws_auth_and_non_blocking_remote_command(self):
        app = FastAPI()
        app.include_router(desktop_ws_router)

        async def _fake_run(human_msg, thread_id="desktop-main", session_context=None):
            # Dispara comando remoto no MESMO WebSocket durante o voice_turn (prova ausência de deadlock!)
            gw = DesktopGatewayService()
            gw.is_windows = False
            cmd_res = await gw.launch_app_async("spotify")
            return f"Resultado remoto: {cmd_res['message']}"

        mock_agent = MagicMock()
        mock_agent.run = AsyncMock(side_effect=_fake_run)
        mock_session = MagicMock()
        mock_session.get_living_session_context = AsyncMock(return_value="")

        with patch.dict(os.environ, {"API_KEY": "secret-key", "ENVIRONMENT": "production"}), \
             patch("src.api.routes.desktop_ws.get_maeve_agent", return_value=mock_agent), \
             patch("src.api.routes.desktop_ws.get_session_service", return_value=mock_session):
            client = TestClient(app)

            # 1. Chave inválida deve ser recusada (1008)
            with self.assertRaises(Exception):
                with client.websocket_connect("/ws/desktop", headers={"X-API-Key": "wrong"}):
                    pass

            # 2. Chave válida: ping/pong + voice_turn disparando desktop_command remoto
            with client.websocket_connect("/ws/desktop", headers={"X-API-Key": "secret-key"}) as ws:
                ws.send_json({"type": "ping"})
                self.assertEqual(ws.receive_json(), {"type": "pong"})

                ws.send_json({
                    "type": "voice_turn",
                    "request_id": "turn-1",
                    "text": "Abre o Spotify",
                    "thread_id": "desktop-main",
                })

                saw_thinking = False
                saw_command = False
                final_resp = None

                for _ in range(5):
                    msg = ws.receive_json()
                    if msg.get("type") == "agent_state" and msg.get("state") == "thinking":
                        saw_thinking = True
                    elif msg.get("type") == "desktop_command":
                        saw_command = True
                        self.assertEqual(msg["command"], "launch_app")
                        self.assertEqual(msg["args"]["app_name"], "spotify")
                        ws.send_json({
                            "type": "command_result",
                            "request_id": msg["request_id"],
                            "success": True,
                            "message": "Spotify aberto no Windows!",
                        })
                    elif msg.get("type") == "voice_response":
                        final_resp = msg
                        break

                self.assertTrue(saw_thinking)
                self.assertTrue(saw_command)
                self.assertIsNotNone(final_resp)
                self.assertIn("Spotify aberto no Windows!", final_resp["display_text"])
                self.assertIn("Spotify aberto no Windows!", final_resp["spoken_text"])

        self.assertFalse(get_desktop_bridge().is_connected)

    def test_vision_intent_detection(self):
        self.assertEqual(detect_vision_intent("Maeve, olha minha tela e vê esse erro"), "screen")
        self.assertEqual(detect_vision_intent("Maeve, consegue olhar minha tela e ver o que está aberto?"), "screen")
        self.assertEqual(detect_vision_intent("Dá uma olhada na minha tela"), "screen")
        self.assertEqual(detect_vision_intent("O que está aberto aqui agora?"), "screen")
        self.assertEqual(detect_vision_intent("olha essa query aqui no monitor"), "screen")
        self.assertEqual(detect_vision_intent("Maeve, olha na câmera meu caderno"), "webcam")
        self.assertEqual(detect_vision_intent("Consegue me ver pela webcam?"), "webcam")
        self.assertEqual(detect_vision_intent("vê pela webcam o que está na minha mão"), "webcam")
        self.assertIsNone(detect_vision_intent("Que horas são agora?"))
        self.assertIsNone(detect_vision_intent("Toca 50 Cent no Spotify"))

    def test_maeve_wake_word_parser(self):
        from desktop.wakeword import parse_maeve_wake_phrase

        # One-shot com e sem saudação + variantes fonéticas PT-BR
        self.assertEqual(parse_maeve_wake_phrase("Maeve, abre o Spotify"), (True, "abre o Spotify"))
        self.assertEqual(parse_maeve_wake_phrase("Fala, Meive! Olha minha tela"), (True, "Olha minha tela"))
        self.assertEqual(parse_maeve_wake_phrase("Oi Mayve, toca Linkin Park"), (True, "toca Linkin Park"))
        # Two-shot (somente invocação)
        self.assertEqual(parse_maeve_wake_phrase("Maeve."), (True, ""))
        self.assertEqual(parse_maeve_wake_phrase("Oi, Maeve!"), (True, ""))
        # Falsos positivos devem ser ignorados
        self.assertEqual(parse_maeve_wake_phrase("Estou configurando a Maeve no meu PC"), (False, ""))
        self.assertEqual(parse_maeve_wake_phrase("Bora fechar aquele PR hoje"), (False, ""))

    def test_response_expects_followup_detection(self):
        from desktop.wakeword import response_expects_followup

        self.assertTrue(response_expects_followup("Spotify aberto! Quer que eu coloque alguma faixa específica?"))
        self.assertTrue(response_expects_followup("Qual playlist você quer ouvir agora? 🎵"))
        self.assertTrue(response_expects_followup("Posso criar essa tarefa no TickTick?"))
        self.assertFalse(response_expects_followup("Pronto, coloquei In Da Club do 50 Cent pra tocar!"))
        self.assertFalse(response_expects_followup("Qualquer coisa é só chamar."))
        self.assertFalse(response_expects_followup("Aqui está o código:\n```python\nprint('?')\n```"))

    def test_webcam_always_releases_on_error(self):
        fake_cap = MagicMock()
        fake_cap.isOpened.return_value = True
        fake_cap.read.return_value = (False, None)

        fake_cv2 = MagicMock()
        fake_cv2.CAP_DSHOW = 700
        fake_cv2.CAP_ANY = 0
        fake_cv2.VideoCapture.return_value = fake_cap

        with patch.dict(sys.modules, {"cv2": fake_cv2}):
            with self.assertRaises(RuntimeError):
                capture_webcam(camera_index=0)

        fake_cap.release.assert_called_once()

    async def test_risk_gate_policies(self):
        mock_gw = MagicMock()
        mock_gw.launch_app.return_value = {"success": True, "message": "Spotify OK"}
        mock_gw.open_url.return_value = {"success": True, "message": "URL OK"}
        mock_gw.control_media.return_value = {"success": True, "message": "Mídia OK"}
        gate = RiskTierGate(gateway=mock_gw)

        # SAFE
        self.assertEqual(gate.classify("launch_app", {"app_name": "spotify"}), RiskLevel.SAFE)
        self.assertEqual(gate.classify("open_url", {"url": "https://openai.com"}), RiskLevel.SAFE)
        self.assertEqual(gate.classify("control_media", {"action": "play_pause"}), RiskLevel.SAFE)
        res_safe = await gate.execute_with_policy("launch_app", {"app_name": "spotify"})
        self.assertTrue(res_safe["success"])

        # BLOCKED
        self.assertEqual(gate.classify("run_shell", {"cmd": "rm -rf /"}), RiskLevel.BLOCKED)
        res_blk = await gate.execute_with_policy("run_shell", {"cmd": "rm -rf /"})
        self.assertFalse(res_blk["success"])
        self.assertEqual(res_blk["risk_level"], "blocked")

        # CONFIRM (aprovado, rejeitado, timeout)
        self.assertEqual(gate.classify("launch_app", {"app_name": "desconhecido"}), RiskLevel.CONFIRM)
        res_rej = await gate.execute_with_policy(
            "launch_app",
            {"app_name": "desconhecido"},
            confirm_callback=AsyncMock(return_value=False),
        )
        self.assertFalse(res_rej["success"])
        self.assertIn("cancelado", res_rej["message"].lower())

        async def _slow_confirm(_desc):
            await asyncio.sleep(0.2)
            return True

        res_to = await gate.execute_with_policy(
            "launch_app",
            {"app_name": "desconhecido"},
            confirm_callback=_slow_confirm,
            timeout=0.05,
        )
        self.assertFalse(res_to["success"])
        self.assertIn("expirada", res_to["message"].lower())

        res_ok = await gate.execute_with_policy(
            "launch_app",
            {"app_name": "spotify"},
            requested_tier="confirm",
            confirm_callback=AsyncMock(return_value=True),
        )
        self.assertTrue(res_ok["success"])

        # INSPECT_PROCESSES & READONLY COMMAND (SAFE vs BLOCKED)
        mock_gw.inspect_processes.return_value = {"success": True, "running": False, "message": "Spotify NÃO está rodando."}
        mock_gw.run_readonly_command.return_value = {"success": True, "message": "Python 3.11.9"}
        self.assertEqual(gate.classify("inspect_processes", {"filter_name": "spotify"}), RiskLevel.SAFE)
        self.assertEqual(gate.classify("run_readonly_command", {"command": "nvidia-smi"}), RiskLevel.SAFE)
        self.assertEqual(gate.classify("run_readonly_command", {"command": "git status"}), RiskLevel.SAFE)
        self.assertEqual(gate.classify("run_readonly_command", {"command": "python --version"}), RiskLevel.SAFE)
        # Bloqueios de segurança obrigatórios
        self.assertEqual(gate.classify("run_readonly_command", {"command": "Get-Process; Remove-Item x"}), RiskLevel.BLOCKED)
        self.assertEqual(gate.classify("run_readonly_command", {"command": "Get-Content .env"}), RiskLevel.BLOCKED)
        self.assertEqual(gate.classify("run_readonly_command", {"command": "python -c 'import os'"}), RiskLevel.BLOCKED)
        self.assertEqual(gate.classify("run_readonly_command", {"command": "git push origin main"}), RiskLevel.BLOCKED)
        self.assertEqual(gate.classify("run_readonly_command", {"command": "Stop-Process -Name spotify"}), RiskLevel.BLOCKED)

        res_proc = await gate.execute_with_policy("inspect_processes", {"filter_name": "spotify"})
        self.assertTrue(res_proc["success"])
        res_ro = await gate.execute_with_policy("run_readonly_command", {"command": "python --version"})
        self.assertTrue(res_ro["success"])
        res_bad = await gate.execute_with_policy("run_readonly_command", {"command": "Get-Content .env"})
        self.assertFalse(res_bad["success"])
        self.assertEqual(res_bad["risk_level"], "blocked")


class _FakeResp:
    def __init__(self, status_code=200, data=None, content=b"x"):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.content = content
        self.text = ""

    def json(self):
        return self._data


class TestSpotifyService(unittest.IsolatedAsyncioTestCase):
    def _svc(self):
        svc = SpotifyService()
        svc._load_credentials = lambda: ("cid", "csec", "rtok")
        return svc

    async def test_play_track_handles_204_and_search(self):
        svc = self._svc()
        calls = {"put": []}

        async def fake_post(self_c, url, **kw):
            return _FakeResp(200, {"access_token": "tok", "expires_in": 3600})

        async def fake_get(self_c, url, **kw):
            if url.endswith("/me/player/devices"):
                return _FakeResp(200, {"devices": [{"id": "dev1", "is_active": True, "type": "Computer"}]})
            if url.endswith("/search"):
                return _FakeResp(200, {"tracks": {"items": [
                    {"uri": "spotify:track:1", "name": "Song", "artists": [{"name": "Band"}]}
                ]}})
            return _FakeResp(404)

        async def fake_put(self_c, url, **kw):
            calls["put"].append((url, kw.get("json")))
            return _FakeResp(204, content=b"")

        with patch("httpx.AsyncClient.post", new=fake_post), \
             patch("httpx.AsyncClient.get", new=fake_get), \
             patch("httpx.AsyncClient.put", new=fake_put):
            res = await svc.play("Song", "track", volume_percent=40)

        self.assertTrue(res["success"])
        self.assertIn("Song", res["message"])
        play_calls = [c for c in calls["put"] if c[0].endswith("/me/player/play")]
        self.assertEqual(play_calls[0][1], {"uris": ["spotify:track:1"]})
        self.assertTrue(any(c[0].endswith("/me/player/volume") for c in calls["put"]))

    async def test_playlist_prioritizes_user_playlists(self):
        svc = self._svc()
        bodies = []

        async def fake_post(self_c, url, **kw):
            return _FakeResp(200, {"access_token": "tok", "expires_in": 3600})

        async def fake_get(self_c, url, **kw):
            if url.endswith("/me/player/devices"):
                return _FakeResp(200, {"devices": [{"id": "dev1", "is_active": True}]})
            if url.endswith("/me/playlists"):
                return _FakeResp(200, {"items": [{"name": "Foco Total", "uri": "spotify:playlist:mine"}]})
            raise AssertionError("não deveria buscar playlist pública")

        async def fake_put(self_c, url, **kw):
            bodies.append(kw.get("json"))
            return _FakeResp(204, content=b"")

        with patch("httpx.AsyncClient.post", new=fake_post), \
             patch("httpx.AsyncClient.get", new=fake_get), \
             patch("httpx.AsyncClient.put", new=fake_put):
            res = await svc.play("foco", "playlist")

        self.assertTrue(res["success"])
        self.assertEqual(bodies[-1], {"context_uri": "spotify:playlist:mine"})

    async def test_auto_opens_spotify_when_no_device(self):
        svc = self._svc()
        state = {"calls": 0}

        async def fake_post(self_c, url, **kw):
            return _FakeResp(200, {"access_token": "tok", "expires_in": 3600})

        async def fake_get(self_c, url, **kw):
            if url.endswith("/me/player/devices"):
                state["calls"] += 1
                if state["calls"] < 2:
                    return _FakeResp(200, {"devices": []})
                return _FakeResp(200, {"devices": [{"id": "dev1", "is_active": False, "type": "Computer"}]})
            if url.endswith("/search"):
                return _FakeResp(200, {"tracks": {"items": [{"uri": "spotify:track:1", "name": "S", "artists": []}]}})
            return _FakeResp(404)

        async def fake_put(self_c, url, **kw):
            return _FakeResp(204, content=b"")

        mock_launch = AsyncMock(return_value={"success": True})
        with patch("httpx.AsyncClient.post", new=fake_post), \
             patch("httpx.AsyncClient.get", new=fake_get), \
             patch("httpx.AsyncClient.put", new=fake_put), \
             patch("src.domain.desktop.DesktopDomainService.launch_app_async", new=mock_launch), \
             patch("asyncio.sleep", new=AsyncMock()):
            res = await svc.play("S", "track")

        self.assertTrue(res["success"])
        mock_launch.assert_awaited_once_with("spotify")


class TestVoiceStreamingLatency(unittest.IsolatedAsyncioTestCase):
    """Testes do pipeline de baixa latência: SentenceStreamBuffer, /ws/desktop streaming, OpenAI PCM e TTSTaskManager."""

    def test_sentence_stream_buffer_splits_and_protects_code_fences(self):
        from src.api.routes.desktop_ws import SentenceStreamBuffer

        buf = SentenceStreamBuffer(first_min_chars=18, min_chars=24)
        self.assertEqual(buf.push("Pronto, coloquei a "), [])
        s1 = buf.push("música pra tocar! Agora ")
        self.assertEqual(s1, ["Pronto, coloquei a música pra tocar!"])

        # Bloco de código aberto não pode quebrar no meio
        self.assertEqual(buf.push("veja:\n```python\nprint('oi.')\n"), [])
        self.assertEqual(buf.push("print('fim.')\n```\n\nPróxima "), ["Agora veja:\n```python\nprint('oi.')\nprint('fim.')\n```"])
        self.assertEqual(buf.flush(), ["Próxima"])

    def test_desktop_ws_streams_sentences_and_filters_internal_events(self):
        from langchain_core.messages import AIMessageChunk

        app = FastAPI()
        app.include_router(desktop_ws_router)

        async def _fake_run_stream(human_msg, thread_id="desktop-main", session_context=None):
            # Evento do summarizer interno deve ser ignorado!
            yield {
                "event": "on_chat_model_stream",
                "tags": ["internal_summarizer"],
                "metadata": {"langgraph_node": "call_model"},
                "data": {"chunk": AIMessageChunk(content="RESUMO INTERNO QUE NÃO PODE FALAR. ")},
            }
            # Chunk com tool_call_chunks deve ser ignorado!
            yield {
                "event": "on_chat_model_stream",
                "tags": ["maeve_response_llm"],
                "metadata": {"langgraph_node": "call_model"},
                "data": {
                    "chunk": AIMessageChunk(
                        content="",
                        tool_call_chunks=[{"name": "play_spotify", "args": "{}", "id": "tc1", "index": 0}],
                    )
                },
            }
            yield {"event": "on_tool_start", "name": "play_spotify", "data": {}}
            # Resposta real da Maeve em tokens incrementais
            for tok in ["Pronto, coloquei In Da Club pra tocar! ", "Aumentei o volume pra 60%. 🎵"]:
                yield {
                    "event": "on_chat_model_stream",
                    "tags": ["maeve_response_llm"],
                    "metadata": {"langgraph_node": "call_model"},
                    "data": {"chunk": AIMessageChunk(content=tok)},
                }

        mock_agent = MagicMock()
        mock_agent.run_stream = _fake_run_stream
        mock_session = MagicMock()
        mock_session.get_living_session_context = AsyncMock(return_value="")

        with patch.dict(os.environ, {"API_KEY": "", "ENVIRONMENT": "development"}), \
             patch("src.api.routes.desktop_ws.get_maeve_agent", return_value=mock_agent), \
             patch("src.api.routes.desktop_ws.get_session_service", return_value=mock_session):
            client = TestClient(app)
            with client.websocket_connect("/ws/desktop") as ws:
                ws.send_json({
                    "type": "voice_turn",
                    "request_id": "stream-1",
                    "text": "Toca 50 Cent",
                    "stream": True,
                })

                sentences = []
                final_resp = None
                for _ in range(10):
                    msg = ws.receive_json()
                    if msg.get("type") == "voice_sentence":
                        sentences.append(msg)
                    elif msg.get("type") == "voice_response":
                        final_resp = msg
                        break

                self.assertGreaterEqual(len(sentences), 2)
                self.assertEqual(sentences[0]["seq"], 0)
                self.assertIn("Pronto, coloquei In Da Club pra tocar!", sentences[0]["spoken_text"])
                self.assertNotIn("RESUMO INTERNO", sentences[0]["spoken_text"])
                self.assertNotIn("🎵", sentences[-1]["spoken_text"])
                self.assertIsNotNone(final_resp)
                self.assertTrue(final_resp["streamed"])
                self.assertNotIn("RESUMO INTERNO", final_resp["display_text"])

    async def test_openai_tts_streams_pcm_with_persistent_client(self):
        from desktop.tts import OpenAITTSProvider

        create_calls = []

        class _FakeStreamResp:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def iter_bytes(self, chunk_size=1920):
                yield b"\x01\x00" * 50
                yield b"\x02\x00" * 50

        class _FakeClient:
            def __init__(self):
                self.audio = MagicMock()
                self.audio.speech.with_streaming_response.create.side_effect = self._create

            def _create(self, **kwargs):
                create_calls.append(kwargs)
                return _FakeStreamResp()

        fake_client = _FakeClient()
        provider = OpenAITTSProvider(model="tts-1", voice="nova", api_key="k", client=fake_client)

        chunks1 = [c async for c in provider.stream_pcm("Primeira frase.")]
        chunks2 = [c async for c in provider.stream_pcm("Segunda frase.")]

        self.assertEqual(len(chunks1), 2)
        self.assertEqual(len(chunks2), 2)
        self.assertEqual(len(create_calls), 2)
        self.assertEqual(create_calls[0]["response_format"], "pcm")
        self.assertEqual(create_calls[1]["response_format"], "pcm")
        self.assertIs(provider._get_client(), fake_client)

    async def test_tts_manager_incremental_order_callbacks_and_odd_bytes(self):
        from desktop.events import StageEventBus
        from desktop.tts_manager import TTSTaskManager

        written_blocks = []
        started_sentences = []
        audio_starts = []

        class _FakeOutputStream:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def start(self):
                pass

            def write(self, data):
                written_blocks.append(len(data))

            def stop(self):
                pass

            def abort(self):
                pass

            def close(self):
                pass

        fake_sd = MagicMock()
        fake_sd.OutputStream.side_effect = lambda **kw: _FakeOutputStream(**kw)

        class _FakeStreamingProvider:
            async def synthesize_mp3(self, text: str) -> bytes:
                return b""

            async def stream_pcm(self, text: str):
                # Simula 1ª sentença mais lenta que a 2ª para validar ordenação estrita
                if "Primeira" in text:
                    await asyncio.sleep(0.03)
                    # Chunk com tamanho ímpar para validar carry-over de 1 byte
                    yield b"\x10\x00\x20"
                    yield b"\x00\x30\x00"
                else:
                    yield b"\x40\x00" * 10

        bus = StageEventBus()
        mgr = TTSTaskManager(bus, chunk_ms=40)
        with patch.dict(sys.modules, {"sounddevice": fake_sd}):
            session = mgr.start_stream_turn(
                provider=_FakeStreamingProvider(),
                on_audio_start=lambda ts: audio_starts.append(ts),
                on_sentence_start=lambda seq, txt: started_sentences.append((seq, txt)),
            )
            session.enqueue_sentence("Primeira frase.", display_text="Primeira frase.")
            session.enqueue_sentence("Segunda frase.", display_text="Segunda frase.")
            await session.finish_and_wait()

        self.assertEqual(len(audio_starts), 1)
        self.assertEqual(started_sentences, [(0, "Primeira frase."), (1, "Segunda frase.")])
        self.assertTrue(len(written_blocks) >= 2)
        self.assertEqual(fake_sd.OutputStream.call_count, 1)  # Aberto uma única vez no turno

    async def test_local_stage_bridge_events_and_actions(self):
        import json
        import websockets
        from desktop.events import OrbState, StageEvent, StageEventBus
        from desktop.stage_bridge import LocalStageBridge, serialize_stage_event

        ev_json = serialize_stage_event(
            StageEvent(
                state=OrbState.SPEAKING,
                rms=0.45678,
                subtitle="Maeve",
                text="Fórmula: $\\mathbb{R}^n$",
                vision_thumbnail_bytes=b"PNGDATA",
            )
        )
        self.assertEqual(ev_json["state"], "speaking")
        self.assertEqual(ev_json["rms"], 0.4568)
        self.assertTrue(ev_json["vision_thumbnail_b64"].startswith("data:image/png;base64,"))

        bus = StageEventBus()
        actions_called = []
        bridge = LocalStageBridge(
            event_bus=bus,
            action_handlers={
                "orb_click": lambda: actions_called.append("orb_click"),
                "confirm_decision": lambda cid, ok: actions_called.append((cid, ok)),
            },
            get_initial_state=lambda: {"hands_free": False, "muted": False, "input_devices": []},
            port=0,
        )
        port = await bridge.start()
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                init_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                self.assertEqual(init_msg["type"], "init")
                self.assertFalse(init_msg["hands_free"])

                bus.publish(StageEvent(state=OrbState.SPEAKING, subtitle="Maeve", text="Oi!"))
                pushed = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                self.assertEqual(pushed["type"], "stage_event")
                self.assertEqual(pushed["state"], "speaking")
                self.assertEqual(pushed["text"], "Oi!")

                await ws.send(json.dumps({"type": "orb_click"}))
                await ws.send(json.dumps({"type": "confirm_decision", "confirm_id": "c1", "approved": True}))
                await asyncio.sleep(0.05)
                self.assertIn("orb_click", actions_called)
                self.assertIn(("c1", True), actions_called)
        finally:
            await bridge.stop()

    def test_silero_vad_adaptive_pause_preserves_long_sentences(self):
        import numpy as np
        from desktop.silero_vad import SileroVADConfig, SileroVADStateMachine

        cfg = SileroVADConfig.from_silence_ms(1400)
        sm = SileroVADStateMachine(cfg)
        loud = np.full(512, 0.08, dtype=np.float32)
        silent = np.zeros(512, dtype=np.float32)

        # 1. Fala longa (~1.2s = 38 frames ativos)
        started = False
        for _ in range(38):
            evs = sm.process(0.85, loud)
            if "speech_start" in evs:
                started = True
        self.assertTrue(started)

        # 2. Pausa natural de ~800ms (25 frames de silêncio) no meio da frase: NÃO pode cortar!
        flushed_mid = []
        for _ in range(25):
            flushed_mid.extend(sm.process(0.05, silent))
        self.assertEqual(flushed_mid, [])

        # 3. Retoma a fala (+10 frames)
        for _ in range(10):
            evs = sm.process(0.80, loud)
            self.assertEqual(evs, [])

        # 4. Silêncio final de ~1.6s (50 frames) DEVE encerrar e emitir speech_end
        flushed_end = []
        for _ in range(50):
            flushed_end.extend(sm.process(0.02, silent))
        self.assertEqual(len(flushed_end), 1)
        self.assertEqual(flushed_end[0][0], "speech_end")


if __name__ == "__main__":
    unittest.main()
