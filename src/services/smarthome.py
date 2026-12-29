"""
Smart Home Integration Service — Home Assistant REST API Client.

Suporta dois modos transparentes de comunicação:
1. Direto via HTTP (quando HASS_URL aponta para um endpoint remoto/público com HASS_TOKEN,
   ex.: Raspberry Pi + Cloudflare Tunnel / Nabu Casa, ou execução local direta).
2. Ponte via DesktopBridge (`/ws/desktop`) quando o Home Assistant roda em Docker
   no PC Windows local e o backend está no Railway — sem precisar abrir portas no roteador.
"""
import os
import logging
from typing import Dict, Any, Optional, List
from urllib.parse import urlparse
import httpx

logger = logging.getLogger("SmartHomeService")


def _is_local_or_private_url(url: str) -> bool:
    """Identifica URLs locais/LAN que o Railway não consegue alcançar diretamente."""
    raw = str(url or "").strip()
    if not raw:
        return True
    try:
        host = (urlparse(raw).hostname or "").strip().lower()
    except Exception:
        return True
    if not host or host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return True
    if host.endswith(".local") or host.startswith(("192.168.", "10.")):
        return True
    if host.startswith("172."):
        parts = host.split(".")
        if len(parts) >= 2 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return True
    return False


class HomeAssistantService:
    """Cliente assíncrono para a REST API do Home Assistant (direto ou via DesktopBridge)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        access_token: Optional[str] = None,
        timeout: float = 10.0,
    ):
        self.base_url = (base_url if base_url is not None else os.getenv("HASS_URL", "http://localhost:8123")).rstrip("/")
        self.access_token = access_token if access_token is not None else os.getenv("HASS_TOKEN", "")
        self.timeout = timeout

    def _get_connected_desktop_bridge(self):
        try:
            from src.services.registry import get_desktop_bridge

            bridge = get_desktop_bridge()
            if bridge and bridge.is_connected:
                return bridge
        except Exception:
            return None
        return None

    @property
    def has_public_direct_config(self) -> bool:
        """True quando há HASS_URL pública/remota + HASS_TOKEN no próprio backend."""
        return bool(self.access_token and self.base_url and not _is_local_or_private_url(self.base_url))

    @property
    def has_direct_config(self) -> bool:
        """True quando HASS_URL + HASS_TOKEN estão configurados diretamente neste processo."""
        return bool(self.access_token and self.base_url)

    @property
    def is_configured(self) -> bool:
        """Indica se há acesso direto configurado ou ponte ativa com o Maeve Desktop."""
        return self.has_direct_config or (self._get_connected_desktop_bridge() is not None)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

    async def _request_via_bridge(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Encaminha a chamada REST do Home Assistant pelo túnel `/ws/desktop` se aplicável."""
        if self.has_public_direct_config:
            return None
        bridge = self._get_connected_desktop_bridge()
        if bridge is None:
            return None
        return await bridge.send_command(
            "hass_request",
            {"method": method, "path": path, "payload": payload or {}},
            risk_tier="safe",
            timeout=self.timeout + 4.0,
        )

    async def get_states(self) -> List[Dict[str, Any]]:
        """Lista todas as entidades e seus estados atuais no Home Assistant."""
        bridged = await self._request_via_bridge("GET", "/api/states")
        if bridged is not None:
            if bridged.get("success") and isinstance(bridged.get("data"), list):
                return bridged["data"]
            logger.error("Erro ao obter estados do HASS via DesktopBridge: %s", bridged.get("message"))
            return []

        if not self.has_direct_config:
            logger.warning("Home Assistant não configurado (HASS_TOKEN ausente e Desktop desconectado).")
            return []

        url = f"{self.base_url}/api/states"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(url, headers=self._headers())
                if response.status_code == 200:
                    return response.json()
                logger.error("Erro ao obter estados do HASS: %d - %s", response.status_code, response.text)
                return []
        except Exception as e:
            logger.error("Falha na comunicação com o Home Assistant: %s", e)
            return []

    async def get_entity_state(self, entity_id: str) -> Optional[Dict[str, Any]]:
        """Recupera o estado e atributos de uma entidade específica."""
        bridged = await self._request_via_bridge("GET", f"/api/states/{entity_id}")
        if bridged is not None:
            if bridged.get("success") and isinstance(bridged.get("data"), dict):
                return bridged["data"]
            return None

        if not self.has_direct_config:
            return None

        url = f"{self.base_url}/api/states/{entity_id}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(url, headers=self._headers())
                if response.status_code == 200:
                    return response.json()
                return None
        except Exception as e:
            logger.error("Falha ao buscar entidade %s no HASS: %s", entity_id, e)
            return None

    async def call_service(
        self,
        domain: str,
        service: str,
        service_data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Executa um comando de serviço no Home Assistant.
        Ex: domain='vacuum', service='start', service_data={'entity_id': 'vacuum.xiaomi_robot'}
        """
        payload = service_data or {}
        bridged = await self._request_via_bridge("POST", f"/api/services/{domain}/{service}", payload)
        if bridged is not None:
            if bridged.get("success"):
                return {
                    "success": True,
                    "message": f"Serviço '{domain}.{service}' executado com sucesso.",
                    "data": bridged.get("data"),
                }
            err_msg = bridged.get("message") or f"Falha ao executar {domain}.{service} via DesktopBridge."
            logger.error(err_msg)
            return {"success": False, "message": err_msg}

        if not self.has_direct_config:
            return {
                "success": False,
                "message": "Home Assistant não configurado. Defina HASS_URL e HASS_TOKEN no ambiente ou conecte o Maeve Desktop.",
            }

        url = f"{self.base_url}/api/services/{domain}/{service}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(url, headers=self._headers(), json=payload)
                if response.status_code in (200, 201):
                    return {
                        "success": True,
                        "message": f"Serviço '{domain}.{service}' executado com sucesso.",
                        "data": response.json() if response.content else None,
                    }
                err_msg = f"HASS retornou erro {response.status_code}: {response.text}"
                logger.error(err_msg)
                return {"success": False, "message": err_msg}
        except Exception as e:
            err_msg = f"Exceção ao chamar serviço {domain}.{service}: {str(e)}"
            logger.error(err_msg)
            return {"success": False, "message": err_msg}
