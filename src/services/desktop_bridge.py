"""
Desktop Bridge Manager — Túnel WebSocket bidirecional Railway <-> Windows.

Mantém a conexão ativa do cliente Maeve Desktop (Windows) para que comandos
de desktop (`launch_app`, `open_url`, `control_media`) enviados pelo agente,
Telegram ou ESP32 sejam despachados em tempo real para a máquina local do Erik.
"""
import asyncio
import logging
import uuid
from typing import Any, Dict, Optional

from fastapi import WebSocket

logger = logging.getLogger("DesktopBridge")


class DesktopBridgeManager:
    """Gerencia o túnel WebSocket ativo entre o servidor Railway e o cliente Windows."""

    def __init__(self):
        self._ws: Optional[WebSocket] = None
        self._client_id: Optional[str] = None
        self._send_lock = asyncio.Lock()
        self._pending: Dict[str, asyncio.Future] = {}

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    @property
    def client_id(self) -> Optional[str]:
        return self._client_id

    async def register(self, ws: WebSocket, client_id: str = "windows-desktop") -> None:
        """Registra a conexão WebSocket ativa (substituindo eventual conexão antiga)."""
        old_ws = self._ws
        if old_ws is not None and old_ws is not ws:
            self._fail_all_pending("Conexão desktop substituída por uma nova sessão.")
            try:
                await old_ws.close(code=1000, reason="Replaced by new desktop connection")
            except Exception:
                pass
        self._ws = ws
        self._client_id = client_id
        logger.info("🖥️ DesktopBridge conectado: client_id=%s", client_id)

    def unregister(self, ws: WebSocket) -> None:
        """Remove a conexão ativa e falha imediatamente futures pendentes."""
        if self._ws is ws:
            self._ws = None
            self._client_id = None
            self._fail_all_pending("Cliente Maeve Desktop desconectou antes de responder.")
            logger.info("🔌 DesktopBridge desconectado.")

    def _fail_all_pending(self, message: str) -> None:
        for req_id, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_result({"success": False, "message": message})
            self._pending.pop(req_id, None)

    async def send_json(self, payload: Dict[str, Any], ws: Optional[WebSocket] = None) -> None:
        """Envia JSON protegido por lock para evitar frames concorrentes no WebSocket."""
        target = ws or self._ws
        if target is None:
            raise RuntimeError("Nenhum cliente Maeve Desktop conectado.")
        async with self._send_lock:
            await target.send_json(payload)

    def resolve_command_result(self, request_id: str, payload: Dict[str, Any]) -> bool:
        """Resolve a Future aguardando o resultado de um `desktop_command`."""
        fut = self._pending.pop(str(request_id or ""), None)
        if fut is None or fut.done():
            return False
        fut.set_result(payload)
        return True

    async def send_command(
        self,
        command: str,
        args: Dict[str, Any],
        risk_tier: str = "safe",
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        """Envia um comando RPC para o cliente Windows e aguarda `command_result`."""
        if self._ws is None:
            return {
                "success": False,
                "message": "Cliente Maeve Desktop (Windows) não está conectado no momento.",
            }

        request_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[request_id] = fut

        message = {
            "type": "desktop_command",
            "request_id": request_id,
            "command": command,
            "args": args or {},
            "risk_tier": risk_tier,
        }

        try:
            await self.send_json(message)
            result = await asyncio.wait_for(fut, timeout=timeout)
            if isinstance(result, dict):
                return {
                    "success": bool(result.get("success", False)),
                    "message": str(result.get("message", "Comando processado.")),
                    **{k: v for k, v in result.items() if k not in ("type", "request_id", "success", "message")},
                }
            return {"success": True, "message": str(result)}
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            return {
                "success": False,
                "message": f"Timeout ({timeout:.0f}s) aguardando resposta do Maeve Desktop para '{command}'.",
            }
        except Exception as e:
            self._pending.pop(request_id, None)
            logger.error("Erro ao despachar comando '%s' para DesktopBridge: %s", command, e)
            return {"success": False, "message": f"Falha ao enviar comando para o desktop: {e}"}
