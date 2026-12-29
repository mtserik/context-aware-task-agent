"""
Desktop Gateway Service — Controle de Aplicações e Mídia no Windows.

Permite que a Maeve execute ações locais no computador de desenvolvimento:
- Inicialização de aplicativos permitidos (Spotify, Obsidian, VS Code, Navegador, etc.)
- Abertura de URLs seguras no navegador padrão
- Controle de mídia multimídia (Play/Pause, Próxima, Anterior, Volume)
"""
import os
import re
import shlex
import sys
import ctypes
import logging
import shutil
import webbrowser
import subprocess
from typing import Dict, Any, Optional, List, Tuple

logger = logging.getLogger("DesktopGateway")

# Flag do Windows para executar processos sem abrir janela de console
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# Comandos estritamente somente-leitura permitidos no terminal oculto
ALLOWED_READONLY_COMMANDS = {
    "get-process",
    "tasklist",
    "get-service",
    "get-date",
    "get-timezone",
    "get-childitem",
    "dir",
    "ls",
    "get-item",
    "test-path",
    "get-content",
    "type",
    "get-psdrive",
    "get-volume",
    "get-nettcpconnection",
    "netstat",
    "ipconfig",
    "resolve-dnsname",
    "test-netconnection",
    "ping",
    "hostname",
    "whoami",
    "systeminfo",
    "nvidia-smi",
    "where",
    "where.exe",
}

ALLOWED_READONLY_GIT_SUBCOMMANDS = {
    "status",
    "log",
    "branch",
    "diff",
    "rev-parse",
    "remote",
    "show",
}

_FORBIDDEN_SHELL_META_RE = re.compile(r"[;&|><`\r\n]|\$\(")
_FORBIDDEN_WRITE_TOKENS_RE = re.compile(
    r"\b("
    r"remove-item|set-item|set-content|add-content|out-file|new-item|stop-process|start-process|"
    r"restart-computer|stop-computer|clear-content|move-item|copy-item|rename-item|"
    r"invoke-expression|iex|invoke-webrequest|iwr|irm|curl|wget|del|erase|rm|rmdir|rd|"
    r"kill|taskkill|shutdown|reg|netsh|schtasks|diskpart|format|icacls|takeown|-enc|-encodedcommand"
    r")\b",
    re.IGNORECASE,
)
_FORBIDDEN_SENSITIVE_PATHS_RE = re.compile(
    r"(\.env\b|id_rsa|id_ed25519|\\\.ssh\\|/\.ssh/|\\\.aws\\|credentials|login\s+data|local\s+state)",
    re.IGNORECASE,
)


def validate_readonly_command(command: str) -> Tuple[bool, str]:
    """
    Valida estritamente se um comando é somente-leitura e seguro para rodar no terminal oculto.
    Bloqueia encadeamento, redirecionamento, comandos de escrita/destrutivos e arquivos sensíveis.
    """
    raw = str(command or "").strip()
    if not raw:
        return False, "Comando vazio."
    if len(raw) > 300:
        return False, "Comando excede o limite de 300 caracteres."
    if _FORBIDDEN_SHELL_META_RE.search(raw):
        return False, "Operadores de encadeamento/redirecionamento (;, |, &, >, <, ` ou $()) não são permitidos."
    if _FORBIDDEN_WRITE_TOKENS_RE.search(raw):
        return False, "Comando bloqueado: apenas operações estritamente de leitura são permitidas."
    if _FORBIDDEN_SENSITIVE_PATHS_RE.search(raw):
        return False, "Acesso a arquivos sensíveis (.env, chaves SSH, credenciais) é bloqueado."

    try:
        tokens = shlex.split(raw, posix=False)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        return False, "Comando vazio."

    head = tokens[0].strip("\"'").lower()

    if head == "git":
        sub = tokens[1].strip("\"'").lower() if len(tokens) > 1 else ""
        if sub not in ALLOWED_READONLY_GIT_SUBCOMMANDS:
            return False, f"Subcomando git '{sub}' não permitido (apenas leitura: {', '.join(sorted(ALLOWED_READONLY_GIT_SUBCOMMANDS))})."
        return True, "OK"

    if head in ("python", "python.exe", "py", "node", "node.exe"):
        if len(tokens) == 2 and tokens[1].strip("\"'") in ("--version", "-V", "-v"):
            return True, "OK"
        return False, f"Para '{head}', apenas verificação de versão (--version) é permitida no modo somente-leitura."

    if head not in ALLOWED_READONLY_COMMANDS:
        return False, f"Comando '{head}' não está na lista branca de leitura segura."

    return True, "OK"

# Lista branca de executáveis e aliases permitidos para segurança operacional
ALLOWED_APPS: Dict[str, List[str]] = {
    "spotify": ["spotify", "spotify.exe"],
    "obsidian": ["obsidian", "obsidian.exe"],
    "chrome": ["chrome", "chrome.exe", "google-chrome"],
    "edge": ["msedge", "msedge.exe"],
    "notepad": ["notepad", "notepad.exe"],
    "calculator": ["calc", "calc.exe"],
    "vscode": ["code", "code.cmd"],
    "terminal": ["wt", "wt.exe", "powershell.exe"],
    "explorer": ["explorer.exe"],
}

# Códigos de teclas virtuais multimídia do Windows
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_KEYUP = 0x0002


class DesktopGatewayService:
    """Gateway de automação de desktop e controle de periféricos no SO."""

    def __init__(self):
        self.is_windows = sys.platform == "win32"

    def _resolve_windows_target(self, key: str, candidates: List[str]) -> str:
        """Resolve caminhos reais no Windows (Spotify, Obsidian, VS Code, Chrome, Edge) ou fallback URI."""
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        known_paths: Dict[str, List[str]] = {
            "spotify": [
                os.path.join(appdata, "Spotify", "Spotify.exe"),
                os.path.join(localappdata, "Microsoft", "WindowsApps", "Spotify.exe"),
            ],
            "obsidian": [
                os.path.join(localappdata, "Programs", "Obsidian", "Obsidian.exe"),
                r"C:\Program Files\Obsidian\Obsidian.exe",
            ],
            "vscode": [
                os.path.join(localappdata, "Programs", "Microsoft VS Code", "Code.exe"),
            ],
            "chrome": [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            ],
            "edge": [
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            ],
        }
        uri_fallbacks: Dict[str, str] = {
            "spotify": "spotify:",
            "obsidian": "obsidian://",
            "vscode": "vscode:",
            "edge": "microsoft-edge:",
        }

        for path in known_paths.get(key, []):
            if path and os.path.exists(path):
                return path

        for cand in candidates:
            found = shutil.which(cand)
            if found:
                return found

        if key in uri_fallbacks:
            return uri_fallbacks[key]

        return candidates[0]

    def launch_app(self, app_name: str) -> Dict[str, Any]:
        """Inicia um aplicativo autorizado a partir de sua chave ou nome na lista branca."""
        key = app_name.strip().lower()
        candidates = ALLOWED_APPS.get(key)
        if not candidates:
            # Tenta encontrar correspondência parcial
            for k, val in ALLOWED_APPS.items():
                if k in key or key in k:
                    candidates = val
                    key = k
                    break

        if not candidates:
            allowed_list = ", ".join(ALLOWED_APPS.keys())
            return {
                "success": False,
                "message": f"Aplicativo '{app_name}' não está na lista branca de segurança. Permitidos: {allowed_list}",
            }

        try:
            if self.is_windows:
                target = self._resolve_windows_target(key, candidates)
                subprocess.Popen(f'start "" "{target}"', shell=True)
            else:
                subprocess.Popen([candidates[0]])

            return {
                "success": True,
                "app": key,
                "message": f"Aplicativo '{key.capitalize()}' iniciado com sucesso.",
            }
        except Exception as e:
            logger.error("Erro ao iniciar aplicativo %s: %s", key, e)
            return {"success": False, "message": f"Falha ao iniciar '{key}': {str(e)}"}

    def open_url(self, url: str) -> Dict[str, Any]:
        """Abre uma URL validada no navegador padrão do sistema."""
        url_clean = url.strip()
        if not (url_clean.startswith("http://") or url_clean.startswith("https://")):
            return {
                "success": False,
                "message": f"URL inválida: '{url}'. Deve começar com http:// ou https://.",
            }

        try:
            webbrowser.open(url_clean)
            return {
                "success": True,
                "url": url_clean,
                "message": f"Página '{url_clean}' aberta no navegador.",
            }
        except Exception as e:
            logger.error("Erro ao abrir URL %s: %s", url_clean, e)
            return {"success": False, "message": f"Erro ao abrir URL: {str(e)}"}

    def control_media(self, action: str) -> Dict[str, Any]:
        """
        Envia comandos de controle multimídia no sistema operacional.
        Ações suportadas: 'play_pause', 'next', 'previous', 'volume_up', 'volume_down', 'mute'.
        """
        if not self.is_windows:
            return {
                "success": False,
                "message": "Controle multimídia via teclas virtuais disponível apenas em ambiente Windows.",
            }

        action_clean = action.strip().lower()
        vk_map = {
            "play": VK_MEDIA_PLAY_PAUSE,
            "pause": VK_MEDIA_PLAY_PAUSE,
            "play_pause": VK_MEDIA_PLAY_PAUSE,
            "next": VK_MEDIA_NEXT_TRACK,
            "proxima": VK_MEDIA_NEXT_TRACK,
            "prev": VK_MEDIA_PREV_TRACK,
            "previous": VK_MEDIA_PREV_TRACK,
            "anterior": VK_MEDIA_PREV_TRACK,
            "stop": VK_MEDIA_STOP,
            "volume_up": VK_VOLUME_UP,
            "aumentar_volume": VK_VOLUME_UP,
            "volume_down": VK_VOLUME_DOWN,
            "diminuir_volume": VK_VOLUME_DOWN,
            "mute": VK_VOLUME_MUTE,
            "mudo": VK_VOLUME_MUTE,
        }

        vk_code = vk_map.get(action_clean)
        if not vk_code:
            return {
                "success": False,
                "message": f"Ação de mídia '{action}' inválida. Suportadas: play_pause, next, previous, volume_up, volume_down, mute.",
            }

        try:
            # Emite pressionamento e liberação da tecla virtual
            ctypes.windll.user32.keybd_event(vk_code, 0, 0, 0)
            ctypes.windll.user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)
            return {
                "success": True,
                "action": action_clean,
                "message": f"Comando de mídia '{action_clean}' executado.",
            }
        except Exception as e:
            logger.error("Erro ao enviar comando de mídia %s: %s", action_clean, e)
            return {"success": False, "message": f"Erro ao controlar mídia: {str(e)}"}

    def inspect_processes(self, filter_name: str = "") -> Dict[str, Any]:
        """
        Inspeciona processos e janelas reais em execução no Windows em terminal 100% oculto.
        Permite validar se um app (ex.: Spotify, Obsidian, Chrome) está realmente aberto.
        """
        if not self.is_windows:
            return {
                "success": False,
                "message": "Inspeção de processos disponível apenas no cliente Windows conectado.",
            }

        clean_filter = re.sub(r"[^a-zA-Z0-9._\-\s]", "", str(filter_name or "")).strip()
        utf8_prefix = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        if clean_filter:
            ps_cmd = (
                utf8_prefix
                + f"$q = '{clean_filter}'.ToLower(); "
                "$procs = Get-Process -ErrorAction SilentlyContinue | Where-Object { "
                "$_.ProcessName.ToLower().Contains($q) -or ($_.MainWindowTitle -and $_.MainWindowTitle.ToLower().Contains($q)) "
                "}; "
                "if (-not $procs) { Write-Output 'NOT_RUNNING' } else { "
                "$procs | Select-Object -First 15 ProcessName, Id, @{N='MemMB';E={[math]::Round($_.WorkingSet64/1MB,1)}}, MainWindowTitle | "
                "Format-Table -AutoSize | Out-String -Width 180 }"
            )
        else:
            ps_cmd = (
                utf8_prefix
                + "$wins = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle -and $_.MainWindowTitle.Trim() -ne '' } | "
                "Sort-Object WorkingSet64 -Descending | Select-Object -First 25 ProcessName, Id, "
                "@{N='MemMB';E={[math]::Round($_.WorkingSet64/1MB,1)}}, MainWindowTitle; "
                "$wins | Format-Table -AutoSize | Out-String -Width 180"
            )

        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                creationflags=_CREATE_NO_WINDOW,
            )
            out = (proc.stdout or "").strip()
            if clean_filter and (out == "NOT_RUNNING" or not out):
                return {
                    "success": True,
                    "running": False,
                    "filter": clean_filter,
                    "message": f"Processo '{clean_filter}' NÃO está em execução no Windows agora.",
                }
            header = (
                f"Processos encontrados para '{clean_filter}':\n"
                if clean_filter
                else "Aplicativos com janelas abertas no Windows agora:\n"
            )
            return {
                "success": True,
                "running": True,
                "filter": clean_filter,
                "message": f"{header}{out[:2800]}",
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "message": "Tempo esgotado ao inspecionar processos no Windows."}
        except Exception as e:
            logger.error("Erro ao inspecionar processos: %s", e)
            return {"success": False, "message": f"Erro ao inspecionar processos: {str(e)}"}

    def run_readonly_command(self, command: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        """
        Executa um comando estritamente somente-leitura em terminal PowerShell oculto
        (CREATE_NO_WINDOW), validado pela whitelist de segurança.
        """
        ok, reason = validate_readonly_command(command)
        if not ok:
            return {"success": False, "blocked": True, "message": f"Comando recusado: {reason}"}

        if not self.is_windows:
            return {
                "success": False,
                "message": "Execução de comando somente-leitura disponível apenas no cliente Windows conectado.",
            }

        work_dir = None
        if cwd and str(cwd).strip():
            cand = str(cwd).strip()
            if os.path.isdir(cand):
                work_dir = cand
            else:
                return {"success": False, "message": f"Diretório inválido: '{cand}'."}

        try:
            ps_command = f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; {command.strip()}"
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_command],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                cwd=work_dir,
                creationflags=_CREATE_NO_WINDOW,
            )
            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            combined = stdout if stdout else stderr
            if not combined:
                combined = "(sem saída)"
            if len(combined) > 3000:
                combined = combined[:3000] + "\n...[saída truncada]"
            return {
                "success": proc.returncode == 0,
                "returncode": proc.returncode,
                "message": combined,
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "message": "Comando somente-leitura excedeu o timeout de 8s."}
        except Exception as e:
            logger.error("Erro ao executar comando somente-leitura '%s': %s", command, e)
            return {"success": False, "message": f"Erro na execução: {str(e)}"}

    # --- Variantes Assíncronas (despacham via DesktopBridge quando o cliente Windows está conectado) ---

    async def launch_app_async(self, app_name: str) -> Dict[str, Any]:
        """Valida whitelist e despacha para o cliente Windows conectado (ou executa localmente)."""
        key = app_name.strip().lower()
        candidates = ALLOWED_APPS.get(key)
        if not candidates:
            for k, val in ALLOWED_APPS.items():
                if k in key or key in k:
                    candidates = val
                    key = k
                    break
        if not candidates:
            allowed_list = ", ".join(ALLOWED_APPS.keys())
            return {
                "success": False,
                "message": f"Aplicativo '{app_name}' não está na lista branca de segurança. Permitidos: {allowed_list}",
            }

        from src.services.registry import get_desktop_bridge

        bridge = get_desktop_bridge()
        if bridge.is_connected:
            return await bridge.send_command("launch_app", {"app_name": key}, risk_tier="safe")

        if self.is_windows:
            return self.launch_app(key)

        return {
            "success": False,
            "message": "Cliente Maeve Desktop (Windows) não está conectado no momento.",
        }

    async def open_url_async(self, url: str) -> Dict[str, Any]:
        """Valida protocolo http(s) e despacha para o cliente Windows conectado (ou executa localmente)."""
        url_clean = url.strip()
        if not (url_clean.startswith("http://") or url_clean.startswith("https://")):
            return {
                "success": False,
                "message": f"URL inválida: '{url}'. Deve começar com http:// ou https://.",
            }

        from src.services.registry import get_desktop_bridge

        bridge = get_desktop_bridge()
        if bridge.is_connected:
            return await bridge.send_command("open_url", {"url": url_clean}, risk_tier="safe")

        if self.is_windows:
            return self.open_url(url_clean)

        return {
            "success": False,
            "message": "Cliente Maeve Desktop (Windows) não está conectado no momento.",
        }

    async def control_media_async(self, action: str) -> Dict[str, Any]:
        """Valida ação multimídia e despacha para o cliente Windows conectado (ou executa localmente)."""
        action_clean = action.strip().lower()
        valid_actions = {
            "play", "pause", "play_pause", "next", "proxima",
            "prev", "previous", "anterior", "stop",
            "volume_up", "aumentar_volume", "volume_down", "diminuir_volume",
            "mute", "mudo",
        }
        if action_clean not in valid_actions:
            return {
                "success": False,
                "message": f"Ação de mídia '{action}' inválida. Suportadas: play_pause, next, previous, volume_up, volume_down, mute.",
            }

        from src.services.registry import get_desktop_bridge

        bridge = get_desktop_bridge()
        if bridge.is_connected:
            return await bridge.send_command("control_media", {"action": action_clean}, risk_tier="safe")

        if self.is_windows:
            return self.control_media(action_clean)

        return {
            "success": False,
            "message": "Cliente Maeve Desktop (Windows) não está conectado no momento.",
        }

    async def inspect_processes_async(self, filter_name: str = "") -> Dict[str, Any]:
        """Inspeciona processos/janelas abertas no Windows conectado (via DesktopBridge ou local)."""
        from src.services.registry import get_desktop_bridge

        bridge = get_desktop_bridge()
        if bridge.is_connected:
            return await bridge.send_command(
                "inspect_processes",
                {"filter_name": str(filter_name or "").strip()},
                risk_tier="safe",
            )

        if self.is_windows:
            return self.inspect_processes(filter_name)

        return {
            "success": False,
            "message": "Cliente Maeve Desktop (Windows) não está conectado no momento.",
        }

    async def run_readonly_command_async(
        self,
        command: str,
        cwd: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Valida whitelist de leitura e despacha comando para terminal oculto no Windows conectado."""
        ok, reason = validate_readonly_command(command)
        if not ok:
            return {"success": False, "blocked": True, "message": f"Comando recusado: {reason}"}

        from src.services.registry import get_desktop_bridge

        bridge = get_desktop_bridge()
        if bridge.is_connected:
            return await bridge.send_command(
                "run_readonly_command",
                {"command": command.strip(), "cwd": cwd or ""},
                risk_tier="safe",
            )

        if self.is_windows:
            return self.run_readonly_command(command, cwd=cwd)

        return {
            "success": False,
            "message": "Cliente Maeve Desktop (Windows) não está conectado no momento.",
        }
