"""Camada de segurança por nível de risco para comandos locais executados no Windows."""
import asyncio
from enum import Enum
import re
from typing import Any, Awaitable, Callable, Dict, Optional

from desktop.hass_proxy import execute_local_hass_request, validate_hass_request
from src.services.desktop_gateway import (
    ALLOWED_APPS,
    DesktopGatewayService,
    validate_readonly_command,
)


class RiskLevel(str, Enum):
    SAFE = "safe"
    CONFIRM = "confirm"
    BLOCKED = "blocked"


BLOCKED_PATTERNS = (
    r"\bformat\s+[a-z]:",
    r"\brm\s+-rf\b",
    r"\bdel\s+/s\b",
    r"\brd\s+/s\b",
    r"\brmdir\s+/s\b",
    r"\bshutdown\b",
    r"\breg\s+delete\b",
    r"\bdiskpart\b",
    r"\bpowershell\b.*-enc",
)

VALID_MEDIA_ACTIONS = {
    "play", "pause", "play_pause", "next", "proxima",
    "prev", "previous", "anterior", "stop",
    "volume_up", "aumentar_volume", "volume_down", "diminuir_volume",
    "mute", "mudo",
}


class RiskTierGate:
    """
    Classifica comandos recebidos do servidor Railway antes de executá-los no Windows:
    - `SAFE`: mídia, URLs http(s), apps na whitelist -> executa direto.
    - `CONFIRM`: comandos fora da whitelist ou marcados como sensíveis -> exige confirmação do Erik.
    - `BLOCKED`: padrões destrutivos -> bloqueia imediatamente.
    """

    def __init__(self, gateway: Optional[DesktopGatewayService] = None):
        self._gateway = gateway or DesktopGatewayService()

    def _is_blocked(self, command: str, args: Dict[str, Any]) -> bool:
        haystack = f"{command} {args}".lower()
        return any(re.search(pat, haystack) for pat in BLOCKED_PATTERNS)

    def _is_allowed_app(self, app_name: str) -> bool:
        key = str(app_name or "").strip().lower()
        if not key:
            return False
        if key in ALLOWED_APPS:
            return True
        return any(k == key for k in ALLOWED_APPS)

    def classify(self, command: str, args: Dict[str, Any], requested_tier: str = "safe") -> RiskLevel:
        cmd = str(command or "").strip().lower()
        payload = args or {}

        if self._is_blocked(cmd, payload):
            return RiskLevel.BLOCKED

        if str(requested_tier or "safe").strip().lower() == "confirm":
            return RiskLevel.CONFIRM

        if cmd == "control_media":
            action = str(payload.get("action") or "").strip().lower()
            return RiskLevel.SAFE if action in VALID_MEDIA_ACTIONS else RiskLevel.CONFIRM

        if cmd == "open_url":
            url = str(payload.get("url") or "").strip().lower()
            return RiskLevel.SAFE if url.startswith(("http://", "https://")) else RiskLevel.CONFIRM

        if cmd == "launch_app":
            app_name = str(payload.get("app_name") or "").strip().lower()
            return RiskLevel.SAFE if self._is_allowed_app(app_name) else RiskLevel.CONFIRM

        if cmd == "inspect_processes":
            return RiskLevel.SAFE

        if cmd == "run_readonly_command":
            raw_cmd = str(payload.get("command") or "")
            ok, _reason = validate_readonly_command(raw_cmd)
            return RiskLevel.SAFE if ok else RiskLevel.BLOCKED

        if cmd == "hass_request":
            ok, _reason = validate_hass_request(
                str(payload.get("method") or ""),
                str(payload.get("path") or ""),
            )
            return RiskLevel.SAFE if ok else RiskLevel.BLOCKED

        return RiskLevel.CONFIRM

    def _execute_local(self, command: str, args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(command or "").strip().lower()
        payload = args or {}

        if cmd == "launch_app":
            return self._gateway.launch_app(str(payload.get("app_name") or ""))
        if cmd == "open_url":
            return self._gateway.open_url(str(payload.get("url") or ""))
        if cmd == "control_media":
            return self._gateway.control_media(str(payload.get("action") or ""))
        if cmd == "inspect_processes":
            return self._gateway.inspect_processes(str(payload.get("filter_name") or ""))
        if cmd == "run_readonly_command":
            return self._gateway.run_readonly_command(
                str(payload.get("command") or ""),
                cwd=str(payload.get("cwd") or "") or None,
            )
        if cmd == "hass_request":
            return execute_local_hass_request(
                method=str(payload.get("method") or "GET"),
                path=str(payload.get("path") or ""),
                payload=payload.get("payload") if isinstance(payload.get("payload"), dict) else None,
            )

        return {
            "success": False,
            "message": f"Comando '{command}' não possui executor local habilitado no MVP.",
        }

    async def execute_with_policy(
        self,
        command: str,
        args: Dict[str, Any],
        requested_tier: str = "safe",
        confirm_callback: Optional[Callable[[str], Awaitable[bool]]] = None,
        timeout: float = 12.0,
    ) -> Dict[str, Any]:
        level = self.classify(command, args, requested_tier=requested_tier)

        if level == RiskLevel.BLOCKED:
            return {
                "success": False,
                "risk_level": level.value,
                "message": f"Comando '{command}' bloqueado pela política de segurança.",
            }

        if level == RiskLevel.CONFIRM:
            if confirm_callback is None:
                return {
                    "success": False,
                    "risk_level": level.value,
                    "message": f"Comando '{command}' exige confirmação local (nenhum canal de confirmação ativo).",
                }
            description = f"Executar '{command}' com {args}?"
            try:
                approved = await asyncio.wait_for(confirm_callback(description), timeout=timeout)
            except asyncio.TimeoutError:
                return {
                    "success": False,
                    "risk_level": level.value,
                    "message": f"Confirmação expirada ({timeout:.0f}s) — comando '{command}' cancelado.",
                }
            if not approved:
                return {
                    "success": False,
                    "risk_level": level.value,
                    "message": f"Comando '{command}' cancelado pelo usuário.",
                }

        if str(command or "").strip().lower() == "hass_request":
            result = await asyncio.to_thread(self._execute_local, command, args)
        else:
            result = self._execute_local(command, args)
        result["risk_level"] = level.value
        return result
