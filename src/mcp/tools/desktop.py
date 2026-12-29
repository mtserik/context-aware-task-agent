"""
MCP Desktop Automation Tools — FastMCP wrappers over DesktopDomainService.

Disponibiliza inicialização de aplicativos (Spotify, Obsidian, etc.),
abertura de páginas no navegador e controle de mídia multimídia via MCP.
"""
import logging
from typing import Annotated, Optional

from mcp.server.fastmcp import FastMCP
from src.domain.desktop import DesktopDomainService
from src.services.registry import get_spotify_service

logger = logging.getLogger("MaeveMCP.tools.desktop")
_desktop_service = DesktopDomainService()


def register_desktop_tools(mcp: FastMCP) -> None:
    """Registra as ferramentas de desktop no servidor FastMCP."""

    @mcp.tool(
        name="launch_desktop_app",
        description=(
            "Inicia um aplicativo autorizado no computador de desenvolvimento (Windows). "
            "Aplicativos suportados: 'spotify', 'obsidian', 'chrome', 'edge', 'vscode', 'notepad', 'calculator', 'terminal'."
        ),
    )
    async def launch_desktop_app(
        app_name: Annotated[str, "Nome do aplicativo a iniciar (ex: 'spotify', 'obsidian', 'chrome')"],
    ) -> str:
        """Inicia um aplicativo local no desktop."""
        res = await _desktop_service.launch_app_async(app_name)
        return res.get("message", str(res))

    @mcp.tool(
        name="open_browser_url",
        description=(
            "Abre uma página web no navegador padrão do sistema operacional. "
            "A URL deve começar com http:// ou https://."
        ),
    )
    async def open_browser_url(
        url: Annotated[str, "URL completa a ser aberta no navegador"],
    ) -> str:
        """Abre uma URL no navegador padrão."""
        res = await _desktop_service.open_url_async(url)
        return res.get("message", str(res))

    @mcp.tool(
        name="control_media_player",
        description=(
            "Envia comandos de controle de mídia e reprodução multimídia (Spotify, YouTube, etc.) no Windows. "
            "Ações suportadas: 'play_pause', 'next', 'previous', 'volume_up', 'volume_down', 'mute'."
        ),
    )
    async def control_media_player(
        action: Annotated[str, "Comando de mídia: 'play_pause', 'next', 'previous', 'volume_up', 'volume_down', 'mute'"],
    ) -> str:
        """Envia comandos multimídia no Windows."""
        res = await _desktop_service.control_media_async(action)
        return res.get("message", str(res))

    @mcp.tool(
        name="play_spotify",
        description=(
            "Busca e toca uma música, artista, álbum, playlist (prioriza playlists pessoais) "
            "ou músicas curtidas no Spotify via Web API oficial (abre o app automaticamente se fechado). "
            "Use item_type='current' para consultar o que está tocando agora."
        ),
    )
    async def play_spotify(
        query: Annotated[str, "Nome da música, artista, álbum ou playlist (opcional se item_type='liked' ou 'current')"] = "",
        item_type: Annotated[str, "Tipo: 'track', 'artist', 'album', 'playlist', 'liked' ou 'current'"] = "track",
        volume_percent: Annotated[Optional[int], "Volume opcional de 0 a 100"] = None,
    ) -> str:
        """Busca e reproduz conteúdo no Spotify via Web API."""
        res = await get_spotify_service().play(
            query=query,
            item_type=item_type,
            volume_percent=volume_percent,
        )
        return res.get("message", str(res))

    @mcp.tool(
        name="inspect_desktop_processes",
        description=(
            "Inspeciona em tempo real quais aplicativos e processos estão realmente abertos no Windows "
            "(em terminal oculto). Passe `filter_name` (ex: 'spotify', 'chrome', 'obsidian', 'code') para "
            "validar se um app específico está rodando, ou deixe vazio para listar todas as janelas abertas. "
            "Use sempre que precisar confirmar o estado real do PC em vez de assumir pelo histórico."
        ),
    )
    async def inspect_desktop_processes(
        filter_name: Annotated[str, "Filtro opcional de processo/janela (ex: 'spotify', 'obsidian') ou vazio para todas as janelas"] = "",
    ) -> str:
        """Lista janelas/processos reais em execução no Windows."""
        res = await _desktop_service.inspect_processes_async(filter_name=filter_name)
        return res.get("message", str(res))

    @mcp.tool(
        name="run_desktop_readonly_command",
        description=(
            "Executa um comando estritamente somente-leitura em um terminal PowerShell oculto no Windows "
            "(sem abrir janela). Permitidos: Get-Process, tasklist, Get-Service, Get-ChildItem/dir/ls, "
            "Get-Content/type, Test-Path, Get-PSDrive, Get-Volume, Get-NetTCPConnection/netstat, ipconfig, "
            "ping, hostname, whoami, systeminfo, nvidia-smi, git status/log/branch/diff, python/node --version. "
            "Bloqueia qualquer escrita, encadeamento (;, |, &&, >) ou leitura de arquivos sensíveis (.env, chaves)."
        ),
    )
    async def run_desktop_readonly_command(
        command: Annotated[str, "Comando somente-leitura simples (sem pipes ou redirecionamento, ex: 'nvidia-smi' ou 'Get-Process spotify')"],
        cwd: Annotated[Optional[str], "Diretório de trabalho opcional no Windows"] = None,
    ) -> str:
        """Executa diagnóstico somente-leitura em terminal oculto no Windows."""
        res = await _desktop_service.run_readonly_command_async(command=command, cwd=cwd)
        return res.get("message", str(res))
