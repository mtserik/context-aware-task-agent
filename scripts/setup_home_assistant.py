"""
Script assistente para vincular o Home Assistant (Docker local ou Raspberry Pi) à Maeve.

Uso:
    .venv\\Scripts\\python.exe scripts\\setup_home_assistant.py
"""
from __future__ import annotations

import getpass
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_ENV = REPO_ROOT / "desktop" / ".env"
ROOT_ENV = REPO_ROOT / ".env"


def _upsert_env(env_path: Path, updates: dict[str, str]) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    seen = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        new_lines.append(line)

    for key, val in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={val}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _hass_get(base_url: str, token: str, path: str) -> tuple[int, object]:
    url = f"{base_url.rstrip('/')}{path}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw) if raw.strip() else {}


def main() -> int:
    print("=" * 64)
    print("  Maeve — Setup do Home Assistant (Smart Home)")
    print("=" * 64)
    default_url = "http://127.0.0.1:8123"
    entered_url = input(f"URL do Home Assistant [{default_url}]: ").strip()
    base_url = (entered_url or default_url).rstrip("/")

    print("\nComo gerar o token no Home Assistant:")
    print(f"  1. Abra {base_url} no navegador")
    print("  2. Clique no seu Perfil (canto inferior esquerdo) -> aba 'Seguranca'")
    print("  3. Role ate 'Tokens de acesso de longa duracao' -> 'Criar token'")
    print("  4. Nomeie como 'Maeve' e copie o token gerado.\n")

    token = getpass.getpass("Cole aqui o HASS_TOKEN (oculto ao digitar): ").strip()
    if not token:
        print("Token vazio. Abortando.")
        return 1

    print(f"\nTestando conexao com {base_url} ...")
    try:
        status, api_info = _hass_get(base_url, token, "/api/")
        print(f"OK (HTTP {status}): {api_info}")
        _, states = _hass_get(base_url, token, "/api/states")
    except urllib.error.HTTPError as e:
        print(f"Erro HTTP {e.code} ao autenticar no Home Assistant: {e.reason}")
        return 1
    except Exception as e:
        print(f"Falha ao conectar em {base_url}: {e}")
        return 1

    if isinstance(states, list):
        interesting = [
            s for s in states
            if str(s.get("entity_id") or "").startswith(
                ("switch.", "light.", "vacuum.", "sensor.", "binary_sensor.", "climate.")
            )
        ]
        print(f"\nTotal de entidades: {len(states)} | Smart Home relevantes: {len(interesting)}")
        for item in interesting[:30]:
            eid = item.get("entity_id")
            st = item.get("state")
            fname = (item.get("attributes") or {}).get("friendly_name", eid)
            print(f"  - {eid} ({fname}) => {st}")

    updates = {"HASS_URL": base_url, "HASS_TOKEN": token}
    _upsert_env(DESKTOP_ENV, updates)
    print(f"\nCredenciais salvas em {DESKTOP_ENV} (gitignored).")
    if ROOT_ENV.exists():
        _upsert_env(ROOT_ENV, updates)
        print(f"Credenciais espelhadas tambem em {ROOT_ENV} (gitignored).")

    print("\nPronto! A Maeve Desktop ja pode controlar sua casa via voz e tambem via Telegram!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
