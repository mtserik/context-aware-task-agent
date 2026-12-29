"""
Desktop Domain Service — Regras de negócio para automação local e multimídia.
"""
import logging
from typing import Dict, Any, Optional
from src.services.desktop_gateway import DesktopGatewayService

logger = logging.getLogger("DesktopDomain")


class DesktopDomainService:
    """Serviço de domínio para orquestração de periféricos e aplicativos no desktop."""

    def __init__(self, gateway: Optional[DesktopGatewayService] = None):
        self._gateway = gateway or DesktopGatewayService()

    @property
    def gateway(self) -> DesktopGatewayService:
        return self._gateway

    def launch_app(self, app_name: str) -> Dict[str, Any]:
        """Inicia aplicativo no desktop."""
        return self.gateway.launch_app(app_name)

    def open_url(self, url: str) -> Dict[str, Any]:
        """Abre URL no navegador."""
        return self.gateway.open_url(url)

    def control_media(self, action: str) -> Dict[str, Any]:
        """Controla reprodução de mídia."""
        return self.gateway.control_media(action)

    async def launch_app_async(self, app_name: str) -> Dict[str, Any]:
        """Inicia aplicativo no desktop (local ou via DesktopBridge remoto)."""
        return await self.gateway.launch_app_async(app_name)

    async def open_url_async(self, url: str) -> Dict[str, Any]:
        """Abre URL no navegador (local ou via DesktopBridge remoto)."""
        return await self.gateway.open_url_async(url)

    async def control_media_async(self, action: str) -> Dict[str, Any]:
        """Controla reprodução de mídia (local ou via DesktopBridge remoto)."""
        return await self.gateway.control_media_async(action)

    async def inspect_processes_async(self, filter_name: str = "") -> Dict[str, Any]:
        """Inspeciona processos e janelas abertas no Windows conectado."""
        return await self.gateway.inspect_processes_async(filter_name)

    async def run_readonly_command_async(self, command: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        """Executa comando estritamente somente-leitura em terminal oculto no Windows conectado."""
        return await self.gateway.run_readonly_command_async(command, cwd=cwd)
