"""
Local Stage Bridge (Loopback-Only WebSocket `ws://127.0.0.1:<port>`).

Desacopla completamente o motor Python (VAD + Whisper + Streaming PCM + /ws/desktop)
da camada visual WebView2 (`pywebview` hoje, 100% compatível com Tauri v2 sem mudar
uma linha do frontend).
"""
import asyncio
import base64
import json
import logging
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from desktop.events import OrbState, StageEvent, StageEventBus

logger = logging.getLogger("StageBridge")


def serialize_stage_event(ev: StageEvent) -> Dict[str, Any]:
    """Serializa um `StageEvent` em dicionário JSON enxuto para o Stage WebView."""
    payload: Dict[str, Any] = {"type": "stage_event"}
    if ev.state is not None:
        payload["state"] = ev.state.value
    if ev.rms is not None:
        payload["rms"] = round(float(ev.rms), 4)
    if ev.text is not None:
        payload["text"] = ev.text
    if ev.subtitle is not None:
        payload["subtitle"] = ev.subtitle
    if ev.vision_thumbnail_bytes is not None:
        b64 = base64.b64encode(ev.vision_thumbnail_bytes).decode("ascii")
        payload["vision_thumbnail_b64"] = f"data:image/png;base64,{b64}"
    if ev.clear_thumbnail:
        payload["clear_thumbnail"] = True
    if ev.confirm_id is not None:
        payload["confirm_id"] = ev.confirm_id
    if ev.confirm_prompt is not None:
        payload["confirm_prompt"] = ev.confirm_prompt
    return payload


class LocalStageBridge:
    """
    Servidor WebSocket local (127.0.0.1) que escuta o `StageEventBus` e faz broadcast
    para o Stage Visual 2D (pywebview ou Tauri v2), recebendo interações do usuário.
    """

    def __init__(
        self,
        event_bus: StageEventBus,
        action_handlers: Dict[str, Callable[..., Any]],
        get_initial_state: Callable[[], Dict[str, Any]],
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        self.event_bus = event_bus
        self.action_handlers = action_handlers
        self.get_initial_state = get_initial_state
        self.host = host
        self.requested_port = port
        self.port: int = port

        self._clients: Set[Any] = set()
        self._server = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._last_state: str = OrbState.OFFLINE.value
        self._last_subtitle: str = "Inicializando..."
        self._last_text: str = ""
        self._subscribed = False

    def _on_bus_event(self, ev: StageEvent) -> None:
        """Callback chamado de qualquer thread pelo StageEventBus."""
        if ev.state is not None:
            self._last_state = ev.state.value
        if ev.subtitle is not None:
            self._last_subtitle = ev.subtitle
        if ev.text is not None:
            self._last_text = ev.text

        if not self._clients or self._loop is None or self._loop.is_closed():
            return

        payload = serialize_stage_event(ev)
        raw = json.dumps(payload, ensure_ascii=False)
        self._loop.call_soon_threadsafe(self._schedule_broadcast, raw)

    def _schedule_broadcast(self, raw_json: str) -> None:
        if not self._clients:
            return
        asyncio.create_task(self._broadcast(raw_json))

    async def _broadcast(self, raw_json: str) -> None:
        dead = []
        for ws in list(self._clients):
            try:
                await ws.send(raw_json)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)

    async def _handle_action(self, msg: Dict[str, Any]) -> None:
        action = str(msg.get("type") or "").strip().lower()
        handler = self.action_handlers.get(action)
        if not handler:
            logger.debug("Ação desconhecida no StageBridge: %s", action)
            return

        try:
            if action == "select_input_device":
                raw_dev = msg.get("device_id")
                dev_id = int(raw_dev) if raw_dev is not None and str(raw_dev).isdigit() else None
                res = handler(dev_id)
            elif action == "confirm_decision":
                res = handler(str(msg.get("confirm_id") or ""), bool(msg.get("approved", False)))
            elif action == "submit_text":
                res = handler(str(msg.get("text") or ""))
            else:
                res = handler()

            if asyncio.iscoroutine(res):
                await res

            # Após toggles de estado, reenvia snapshot atualizado para manter UI em sincronia
            if action in ("toggle_mute", "toggle_hands_free", "toggle_voice_barge_in", "select_input_device"):
                await self._broadcast(json.dumps(self._build_init_payload(), ensure_ascii=False))
        except Exception as err:
            logger.warning("Erro ao executar ação '%s' do Stage: %s", action, err)

    def _build_init_payload(self) -> Dict[str, Any]:
        snap = self.get_initial_state() or {}
        return {
            "type": "init",
            "state": self._last_state,
            "subtitle": self._last_subtitle,
            "text": self._last_text,
            **snap,
        }

    async def _ws_handler(self, websocket) -> None:
        self._clients.add(websocket)
        try:
            await websocket.send(json.dumps(self._build_init_payload(), ensure_ascii=False))
            async for raw in websocket:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if isinstance(msg, dict):
                    await self._handle_action(msg)
        except Exception:
            pass
        finally:
            self._clients.discard(websocket)

    async def start(self) -> int:
        """Inicia o servidor WebSocket loopback e retorna a porta ativa."""
        import websockets

        self._loop = asyncio.get_running_loop()
        if not self._subscribed:
            self.event_bus.subscribe(self._on_bus_event)
            self._subscribed = True

        self._server = await websockets.serve(
            self._ws_handler,
            self.host,
            self.requested_port,
            ping_interval=20,
            ping_timeout=20,
        )
        sockets = getattr(self._server, "sockets", None) or []
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        logger.info("🎭 Local Stage Bridge ativo em ws://%s:%d", self.host, self.port)
        return self.port

    async def stop(self) -> None:
        for ws in list(self._clients):
            try:
                await ws.close()
            except Exception:
                pass
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
