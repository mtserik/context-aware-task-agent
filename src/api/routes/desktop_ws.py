"""
WebSocket Bidirecional `/ws/desktop` — Ponte Railway <-> Maeve Desktop (Windows).

Suporta:
- Processamento não-bloqueante de `voice_turn` em `asyncio.create_task` separado (zero deadlock
  quando `MaeveAgent` chama ferramentas desktop pelo mesmo WebSocket).
- Streaming incremental de sentenças LLM -> TTS (`voice_sentence` + `voice_response` final)
  para que a síntese de voz comece antes mesmo de o LLM terminar a resposta completa.
"""
import asyncio
import hmac
import inspect
import logging
import os
import re
import uuid
from typing import Any, Dict, List, Set

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from src.agent.engine import build_multimodal_human_message, extract_text_from_message
from src.api.deps import is_production_env
from src.domain.tts_sanitizer import sanitize_for_tts
from src.services.registry import get_desktop_bridge, get_maeve_agent, get_session_service

logger = logging.getLogger("DesktopWS")

router = APIRouter(tags=["Desktop"])

_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[.!?])\s+|\n\s*\n+")


class SentenceStreamBuffer:
    """
    Acumula tokens de streaming do LLM e libera sentenças completas incrementalmente
    sem quebrar no meio de blocos de código (```) ou fórmulas ($$).
    """

    def __init__(self, first_min_chars: int = 18, min_chars: int = 28):
        self.first_min_chars = first_min_chars
        self.min_chars = min_chars
        self._buf = ""
        self._emitted_count = 0

    def push(self, delta: str) -> List[str]:
        if not delta:
            return []
        self._buf += delta

        # Não quebra enquanto um bloco ``` ou $$ estiver aberto
        if self._buf.count("```") % 2 == 1 or self._buf.count("$$") % 2 == 1:
            return []

        emitted: List[str] = []
        while True:
            match = _SENTENCE_BOUNDARY_RE.search(self._buf)
            if not match:
                break
            candidate = self._buf[:match.start()].strip()
            threshold = self.first_min_chars if self._emitted_count == 0 else self.min_chars
            if len(candidate) < threshold:
                # Procura o próximo limite mais adiante para não falar fragmentos minúsculos
                next_match = _SENTENCE_BOUNDARY_RE.search(self._buf, match.end())
                if not next_match:
                    break
                candidate = self._buf[:next_match.start()].strip()
                self._buf = self._buf[next_match.end():]
            else:
                self._buf = self._buf[match.end():]

            if candidate:
                emitted.append(candidate)
                self._emitted_count += 1
        return emitted

    def flush(self) -> List[str]:
        rem = self._buf.strip()
        self._buf = ""
        if rem:
            self._emitted_count += 1
            return [rem]
        return []

    def reset(self) -> None:
        self._buf = ""


def _is_ws_authorized(websocket: WebSocket) -> bool:
    """Valida API Key via header X-API-Key, Authorization Bearer ou query ?token= (fail-closed em prod/Railway)."""
    expected_key = (os.getenv("API_KEY") or "").strip()

    if not expected_key:
        if is_production_env():
            logger.error("API_KEY não configurada em produção/Railway — bloqueando /ws/desktop.")
            return False
        return True

    header_key = (websocket.headers.get("x-api-key") or "").strip()
    if header_key and hmac.compare_digest(header_key, expected_key):
        return True

    auth_header = (websocket.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        bearer = auth_header[7:].strip()
        if bearer and hmac.compare_digest(bearer, expected_key):
            return True

    query_token = (websocket.query_params.get("token") or "").strip()
    if query_token and hmac.compare_digest(query_token, expected_key):
        return True

    return False


def _should_stream_event(event: Dict[str, Any]) -> bool:
    """Filtra apenas tokens reais da resposta da Maeve (ignora router, planner e summarizer)."""
    tags = set(event.get("tags") or [])
    if "internal_summarizer" in tags or "router_llm" in tags:
        return False
    if "maeve_response_llm" in tags:
        return True
    metadata = event.get("metadata") or {}
    return metadata.get("langgraph_node") == "call_model"


def _extract_stream_chunk_text(chunk: Any) -> str:
    """Extrai texto falável de um AIMessageChunk ignorando tool_call_chunks e thinking."""
    if chunk is None:
        return ""
    if getattr(chunk, "tool_call_chunks", None):
        return ""
    if getattr(chunk, "tool_calls", None):
        return ""
    content = getattr(chunk, "content", None)
    if content is None:
        return ""
    return extract_text_from_message(content)


async def _run_streaming_voice_turn(
    maeve: Any,
    human_msg: Any,
    thread_id: str,
    session_ctx: Any,
    request_id: str,
    websocket: WebSocket,
    bridge: Any,
) -> tuple[str, bool]:
    """
    Executa `maeve.run_stream(...)` emitindo `voice_sentence` conforme cada sentença fecha.
    Retorna `(display_text_final, emitted_any_sentence)`.
    """
    sentence_buf = SentenceStreamBuffer()
    display_chunks: List[str] = []
    seq = 0

    async def _emit_sentences(items: List[str]) -> None:
        nonlocal seq
        for raw_sentence in items:
            spoken = sanitize_for_tts(raw_sentence)
            await bridge.send_json(
                {
                    "type": "voice_sentence",
                    "request_id": request_id,
                    "seq": seq,
                    "display_delta": raw_sentence,
                    "spoken_text": spoken,
                },
                ws=websocket,
            )
            seq += 1

    async for event in maeve.run_stream(
        human_msg,
        thread_id=thread_id,
        session_context=session_ctx,
    ):
        ev_type = event.get("event")

        if ev_type == "on_tool_start":
            # Se o LLM abriu texto parcial antes de acionar uma ferramenta, libera ou limpa com segurança
            flushed = sentence_buf.flush()
            if flushed:
                await _emit_sentences(flushed)
            if display_chunks and not display_chunks[-1].endswith("\n"):
                display_chunks.append("\n\n")
            continue

        if ev_type != "on_chat_model_stream":
            continue
        if not _should_stream_event(event):
            continue

        chunk = (event.get("data") or {}).get("chunk")
        delta = _extract_stream_chunk_text(chunk)
        if not delta:
            continue

        display_chunks.append(delta)
        ready = sentence_buf.push(delta)
        if ready:
            await _emit_sentences(ready)

    tail = sentence_buf.flush()
    if tail:
        await _emit_sentences(tail)

    full_text = "".join(display_chunks).strip()
    return full_text, seq > 0


async def _handle_voice_turn(
    websocket: WebSocket,
    msg: Dict[str, Any],
    bridge,
) -> None:
    """Processa um turno de voz/visão fora do loop receptor do WebSocket."""
    request_id = str(msg.get("request_id") or uuid.uuid4())
    text = str(msg.get("text") or "").strip()
    thread_id = str(msg.get("thread_id") or "desktop-main").strip() or "desktop-main"
    user_id = str(msg.get("user_id") or os.getenv("TELEGRAM_ALLOWED_USER_ID") or "default")
    image_base64 = msg.get("image_base64")
    image_media_type = str(msg.get("image_media_type") or "image/jpeg")
    wants_stream = bool(msg.get("stream", True))

    if not text and not image_base64:
        await bridge.send_json(
            {
                "type": "voice_error",
                "request_id": request_id,
                "error": "Mensagem vazia recebida no turno de voz.",
            },
            ws=websocket,
        )
        return

    try:
        await bridge.send_json(
            {
                "type": "agent_state",
                "state": "thinking",
                "request_id": request_id,
            },
            ws=websocket,
        )

        maeve = get_maeve_agent()
        if not maeve:
            raise RuntimeError("Agente Maeve não inicializado.")

        session_ctx = None
        try:
            session_ctx = await get_session_service().get_living_session_context(user_id=user_id)
        except Exception as ctx_err:
            logger.debug("Aviso ao carregar living_session_context no /ws/desktop: %s", ctx_err)

        user_prompt = text or "Analise a imagem enviada."
        vision_note = (
            "Uma captura de imagem real da tela ou webcam do Erik ESTÁ ANEXADA nesta mensagem — "
            "analise diretamente o que aparece na imagem e responda sobre ela. "
            if image_base64
            else ""
        )
        channel_prompt = (
            f"{user_prompt}\n\n"
            f"[Contexto de canal: interação por voz no Maeve Desktop (Windows conectado). {vision_note}"
            "REGRA DE ESTADO REAL: NUNCA presuma pelo histórico que um app ainda está aberto — sempre execute `launch_desktop_app` ao pedido de abrir, ou valide processos reais com `inspect_desktop_processes` e diagnósticos somente-leitura via `run_desktop_readonly_command` (terminal oculto). "
            "Para abrir apps (spotify, obsidian, vscode, chrome, edge, calculator, notepad, terminal, explorer) use `launch_desktop_app`; "
            "para tocar música/artista/álbum/playlist/curtidas ou ver música atual no Spotify use `play_spotify`; "
            "para sites use `open_browser_url`; para pausar/pular/volume use `control_media_player`. "
            "Responda de forma direta, natural para fala e enxuta (1 a 3 parágrafos curtos), sem listas gigantescas a menos que solicitado.]"
        )
        human_msg = build_multimodal_human_message(
            text=channel_prompt,
            image_base64=image_base64,
            image_media_type=image_media_type,
            user_id=user_id,
            chat_id="desktop",
        )

        run_stream_fn = getattr(maeve, "run_stream", None)
        streamed = False
        if wants_stream and inspect.isasyncgenfunction(run_stream_fn):
            display_text, streamed = await _run_streaming_voice_turn(
                maeve=maeve,
                human_msg=human_msg,
                thread_id=thread_id,
                session_ctx=session_ctx,
                request_id=request_id,
                websocket=websocket,
                bridge=bridge,
            )
            if not display_text:
                display_text = "Processado."
        else:
            display_text = await maeve.run(
                human_msg,
                thread_id=thread_id,
                session_context=session_ctx,
            )

        spoken_text = sanitize_for_tts(display_text)

        await bridge.send_json(
            {
                "type": "voice_response",
                "request_id": request_id,
                "display_text": display_text,
                "spoken_text": spoken_text,
                "streamed": streamed,
            },
            ws=websocket,
        )
    except asyncio.CancelledError:
        logger.debug("voice_turn (%s) cancelado por interrupt.", request_id)
        raise
    except Exception as e:
        logger.error("Erro ao processar voice_turn (%s): %s", request_id, e, exc_info=True)
        try:
            await bridge.send_json(
                {
                    "type": "voice_error",
                    "request_id": request_id,
                    "error": str(e),
                },
                ws=websocket,
            )
        except Exception:
            pass


@router.websocket("/ws/desktop")
async def desktop_websocket(websocket: WebSocket):
    """Endpoint WebSocket autenticado para o cliente Maeve Desktop (Windows)."""
    if not _is_ws_authorized(websocket):
        await websocket.close(code=1008, reason="Unauthorized")
        return

    await websocket.accept()
    bridge = get_desktop_bridge()
    client_id = str(websocket.query_params.get("client_id") or "windows-desktop")
    await bridge.register(websocket, client_id=client_id)

    active_tasks: Set[asyncio.Task] = set()

    try:
        while True:
            msg = await websocket.receive_json()
            if not isinstance(msg, dict):
                continue

            msg_type = str(msg.get("type") or "").strip().lower()

            if msg_type == "ping":
                await bridge.send_json({"type": "pong"}, ws=websocket)
                continue

            if msg_type == "command_result":
                req_id = str(msg.get("request_id") or "")
                bridge.resolve_command_result(req_id, msg)
                continue

            if msg_type == "interrupt":
                cancelled = 0
                for t in list(active_tasks):
                    if not t.done():
                        t.cancel()
                        cancelled += 1
                logger.info("✋ Interrupt recebido em /ws/desktop (%d task(s) cancelada(s)).", cancelled)
                continue

            if msg_type == "voice_turn":
                task = asyncio.create_task(_handle_voice_turn(websocket, msg, bridge))
                active_tasks.add(task)
                task.add_done_callback(active_tasks.discard)
                continue

            logger.debug("Mensagem desconhecida ignorada em /ws/desktop: %s", msg_type)

    except WebSocketDisconnect:
        logger.info("Cliente /ws/desktop encerrou a conexão.")
    except Exception as e:
        logger.warning("Conexão /ws/desktop encerrada com erro: %s", e)
    finally:
        bridge.unregister(websocket)
        for t in list(active_tasks):
            if not t.done():
                t.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
