"""
Proxy local seguro para a REST API do Home Assistant no Windows.

Permite que o backend da Maeve no Railway controle o Home Assistant rodando
em Docker no PC local (`http://127.0.0.1:8123`) através do túnel autenticado
`/ws/desktop`, sem precisar abrir portas no roteador nem configurar túnel externo.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Dict, Optional, Tuple
import urllib.error
import urllib.request

logger = logging.getLogger("DesktopHassProxy")

ALLOWED_SERVICE_DOMAINS = frozenset({
    "switch",
    "light",
    "vacuum",
    "climate",
    "fan",
    "cover",
    "scene",
    "script",
    "input_boolean",
    "media_player",
    "button",
    "humidifier",
    "water_heater",
    "select",
    "number",
})

_ENTITY_STATE_PATH_RE = re.compile(r"^/api/states/[a-z0-9_]+\.[a-z0-9_]+$")
_SERVICE_CALL_PATH_RE = re.compile(r"^/api/services/([a-z0-9_]+)/([a-z0-9_]+)$")


def validate_hass_request(method: str, path: str) -> Tuple[bool, str]:
    """Valida estritamente método e rota da REST API do Home Assistant."""
    m = str(method or "").strip().upper()
    p = str(path or "").strip()

    if not p.startswith("/api/") or ".." in p or "?" in p or "#" in p:
        return False, f"Rota HASS inválida: '{p}'."

    if m == "GET":
        if p in ("/api/", "/api/states") or _ENTITY_STATE_PATH_RE.match(p):
            return True, "OK"
        return False, f"Rota GET HASS não permitida: '{p}'."

    if m == "POST":
        match = _SERVICE_CALL_PATH_RE.match(p)
        if not match:
            return False, f"Rota POST HASS não permitida: '{p}'."
        domain = match.group(1)
        if domain not in ALLOWED_SERVICE_DOMAINS:
            return False, f"Domínio HASS '{domain}' fora da lista branca segura."
        return True, "OK"

    return False, f"Método HTTP '{m}' não permitido para proxy HASS."


def _read_env_file_value(env_path: Path, key: str) -> str:
    if not env_path.exists():
        return ""
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except Exception:
        return ""
    return ""


def load_local_hass_config() -> Tuple[str, str]:
    """
    Carrega HASS_URL e HASS_TOKEN do ambiente ou dos arquivos .env locais.
    Permite atualizar o token via setup_home_assistant.py sem precisar reiniciar o desktop.
    """
    desktop_dir = Path(__file__).resolve().parent
    repo_dir = desktop_dir.parent

    url = (
        os.getenv("HASS_URL", "").strip()
        or _read_env_file_value(desktop_dir / ".env", "HASS_URL")
        or _read_env_file_value(repo_dir / ".env", "HASS_URL")
        or "http://127.0.0.1:8123"
    ).rstrip("/")

    token = (
        os.getenv("HASS_TOKEN", "").strip()
        or _read_env_file_value(desktop_dir / ".env", "HASS_TOKEN")
        or _read_env_file_value(repo_dir / ".env", "HASS_TOKEN")
    )
    return url, token


def execute_local_hass_request(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """Executa requisição HTTP validada contra o Home Assistant local."""
    ok, reason = validate_hass_request(method, path)
    if not ok:
        return {"success": False, "blocked": True, "message": reason}

    base_url, token = load_local_hass_config()
    if not token:
        return {
            "success": False,
            "message": (
                "Home Assistant local sem HASS_TOKEN configurado no Windows. "
                "Rode scripts/setup_home_assistant.py para vincular o token."
            ),
        }

    m = method.strip().upper()
    url = f"{base_url}{path.strip()}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    body = None
    if m == "POST":
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=body, headers=headers, method=m)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else None
            return {
                "success": 200 <= status_code < 300,
                "status_code": status_code,
                "data": data,
                "message": "OK",
            }
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        logger.warning("HASS HTTP %d em %s %s: %s", e.code, m, path, err_body)
        return {
            "success": False,
            "status_code": e.code,
            "message": f"HASS retornou erro {e.code}: {err_body or e.reason}",
        }
    except urllib.error.URLError as e:
        logger.warning("Falha de conexão com HASS local (%s): %s", base_url, e.reason)
        return {
            "success": False,
            "status_code": 0,
            "message": f"Home Assistant local inacessível em {base_url}: {e.reason}",
        }
    except Exception as e:
        logger.error("Erro inesperado no proxy HASS (%s %s): %s", m, path, e)
        return {
            "success": False,
            "status_code": 0,
            "message": f"Erro ao falar com Home Assistant local: {e}",
        }
