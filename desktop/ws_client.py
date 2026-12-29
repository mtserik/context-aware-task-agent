"""Cliente WebSocket persistente conectando o Maeve Desktop ao servidor Railway (`/ws/desktop`)."""
import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Optional
import uuid

from desktop.config import DesktopConfig
from desktop.events import OrbState, StageEventBus
from desktop.risk_gate import RiskTierGate

logger = logging.getLogger("DesktopWSClient")


class MaeveDesktopWSClient:
    def __init__(
        self,
        config: DesktopConfig,
        event_bus: StageEventBus,
        risk_gate: RiskTierGate,
        confirm_callback: Callable[[str], Awaitable[bool]],
    ):
        self.config = config
        self.event_bus = event_bus
        self.risk_gate = risk_gate
        self.confirm_callback = confirm_callback

        self._ws = None
        self._send_lock = asyncio.Lock()
        self._pending_turns: Dict[str, asyncio.Future] = {}
        self._sentence_callbacks: Dict[str, Callable[[Dict[str, Any]], None]] = {}
        self._stop = False

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    def stop(self) -> None:
        self._stop = True

    def _build_ws_url(self) -> str:
        sep = "&" if "?" in self.config.ws_url else "?"
        return f"{self.config.ws_url}{sep}client_id={self.config.client_id}"

    async def _send_json(self, payload: Dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("WebSocket não está conectado.")
        import json

        async with self._send_lock:
            await self._ws.send(json.dumps(payload, ensure_ascii=False))

    async def send_interrupt(self) -> None:
        """Envia sinal de interrupção ao backend para cancelar geração LLM em andamento."""
        if self._ws is None:
            return
        try:
            await self._send_json({"type": "interrupt"})
        except Exception as e:
            logger.debug("Aviso ao enviar interrupt: %s", e)

    def cancel_pending_turns(self) -> None:
        """Descarta imediatamente respostas atrasadas de turnos cancelados."""
        for req_id, fut in list(self._pending_turns.items()):
            if not fut.done():
                fut.cancel()
            self._pending_turns.pop(req_id, None)
            self._sentence_callbacks.pop(req_id, None)

    async def send_voice_turn(
        self,
        text: str,
        image_base64: Optional[str] = None,
        image_media_type: str = "image/jpeg",
        timeout: float = 90.0,
        on_sentence: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Envia um turno de voz/visão para o backend e recebe `voice_sentence` + `voice_response`."""
        if self._ws is None:
            return {"error": "Sem conexão com o servidor da Maeve."}

        req_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending_turns[req_id] = fut
        if on_sentence is not None:
            self._sentence_callbacks[req_id] = on_sentence

        payload: Dict[str, Any] = {
            "type": "voice_turn",
            "request_id": req_id,
            "text": text,
            "thread_id": self.config.thread_id,
            "user_id": self.config.user_id,
            "stream": on_sentence is not None,
        }
        if image_base64:
            payload["image_base64"] = image_base64
            payload["image_media_type"] = image_media_type

        try:
            await self._send_json(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending_turns.pop(req_id, None)
            self._sentence_callbacks.pop(req_id, None)
            return {"error": "Tempo esgotado aguardando resposta da Maeve."}
        except Exception as e:
            self._pending_turns.pop(req_id, None)
            self._sentence_callbacks.pop(req_id, None)
            return {"error": str(e)}

    async def _handle_command(self, msg: Dict[str, Any]) -> None:
        req_id = str(msg.get("request_id") or "")
        command = str(msg.get("command") or "")
        args = dict(msg.get("args") or {})
        risk_tier = str(msg.get("risk_tier") or "safe")

        result = await self.risk_gate.execute_with_policy(
            command=command,
            args=args,
            requested_tier=risk_tier,
            confirm_callback=self.confirm_callback,
            timeout=self.config.confirm_timeout,
        )
        try:
            await self._send_json(
                {
                    "type": "command_result",
                    "request_id": req_id,
                    **result,
                }
            )
        except Exception as e:
            logger.warning("Falha ao enviar command_result (%s): %s", req_id, e)

    async def _ping_loop(self, ws) -> None:
        while not self._stop and self._ws is ws:
            await asyncio.sleep(25)
            try:
                await self._send_json({"type": "ping"})
            except Exception:
                break

    async def run_forever(self) -> None:
        """Mantém conexão WebSocket com reconexão exponencial."""
        import json
        import websockets

        backoff = 1.0
        headers = {"X-API-Key": self.config.api_key} if self.config.api_key else {}

        while not self._stop:
            try:
                url = self._build_ws_url()
                logger.info("🔌 Conectando ao Maeve Backend: %s", url)
                async with websockets.connect(url, additional_headers=headers, ping_interval=None) as ws:
                    self._ws = ws
                    backoff = 1.0
                    self.event_bus.emit_state(OrbState.IDLE, subtitle="Conectada")
                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    try:
                        async for raw_msg in ws:
                            try:
                                msg = json.loads(raw_msg)
                            except Exception:
                                continue
                            if not isinstance(msg, dict):
                                continue

                            mtype = str(msg.get("type") or "").lower()
                            if mtype == "pong":
                                continue
                            if mtype == "agent_state":
                                state_val = str(msg.get("state") or "")
                                if state_val == "thinking":
                                    self.event_bus.emit_state(OrbState.THINKING, subtitle="Pensando...")
                                continue
                            if mtype == "voice_sentence":
                                req_id = str(msg.get("request_id") or "")
                                cb = self._sentence_callbacks.get(req_id)
                                if cb is not None:
                                    try:
                                        cb(msg)
                                    except Exception as cb_err:
                                        logger.debug("Aviso no callback on_sentence: %s", cb_err)
                                continue
                            if mtype in ("voice_response", "voice_error"):
                                req_id = str(msg.get("request_id") or "")
                                self._sentence_callbacks.pop(req_id, None)
                                fut = self._pending_turns.pop(req_id, None)
                                if fut and not fut.done():
                                    fut.set_result(msg)
                                continue
                            if mtype == "desktop_command":
                                asyncio.create_task(self._handle_command(msg))
                    finally:
                        ping_task.cancel()
                        self._ws = None
                        for req_id, fut in list(self._pending_turns.items()):
                            if not fut.done():
                                fut.set_result({"error": "Conexão encerrada durante o processamento."})
                            self._pending_turns.pop(req_id, None)
                            self._sentence_callbacks.pop(req_id, None)
            except Exception as e:
                if self._stop:
                    break
                logger.warning("Desconectado de /ws/desktop (%s). Tentando novamente em %.0fs...", e, backoff)
                self.event_bus.emit_state(OrbState.OFFLINE, subtitle="Reconectando...")
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 1.8)
