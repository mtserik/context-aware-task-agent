"""
Spotify Web API Service (100% Async via `httpx`, zero dependências extras).

Recursos:
- Refresh automático de `access_token` via `SPOTIFY_REFRESH_TOKEN`.
- Recarga dinâmica de credenciais do `.env` local (dispensa restart após `setup_spotify.py`).
- Auto-wake do app Spotify no Windows via `DesktopDomainService.launch_app_async("spotify")`
  quando nenhum dispositivo estiver ativo.
- Suporte a `track`, `artist`, `album`, `playlist` (prioriza playlists pessoais), `liked` e `current`.
"""
import asyncio
import base64
import logging
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

from dotenv import dotenv_values
import httpx

logger = logging.getLogger("SpotifyService")

API_BASE = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
ROOT_ENV_PATH = Path(__file__).resolve().parent.parent.parent / ".env"


def _clean(val: Optional[str]) -> str:
    return (val or "").strip().strip('"').strip("'")


class SpotifyService:
    def __init__(self, env_path: Optional[Path] = None):
        self._env_path = env_path or ROOT_ENV_PATH
        self._access_token: Optional[str] = None
        self._expires_at: float = 0.0

    def _load_credentials(self) -> Tuple[str, str, str]:
        client_id = _clean(os.getenv("SPOTIFY_CLIENT_ID"))
        client_secret = _clean(os.getenv("SPOTIFY_CLIENT_SECRET"))
        refresh_token = _clean(os.getenv("SPOTIFY_REFRESH_TOKEN"))

        if (not client_id or not client_secret or not refresh_token) and self._env_path.exists():
            vals = dotenv_values(self._env_path)
            client_id = client_id or _clean(vals.get("SPOTIFY_CLIENT_ID"))
            client_secret = client_secret or _clean(vals.get("SPOTIFY_CLIENT_SECRET"))
            refresh_token = refresh_token or _clean(vals.get("SPOTIFY_REFRESH_TOKEN"))

        return client_id, client_secret, refresh_token

    @property
    def is_configured(self) -> bool:
        cid, csec, rtok = self._load_credentials()
        return bool(cid and csec and rtok)

    async def _get_access_token(self, client: httpx.AsyncClient) -> str:
        now = time.monotonic()
        if self._access_token and now < (self._expires_at - 60):
            return self._access_token

        cid, csec, rtok = self._load_credentials()
        if not cid or not csec or not rtok:
            raise RuntimeError(
                "Spotify não autenticado. Salve SPOTIFY_CLIENT_ID e SPOTIFY_CLIENT_SECRET no .env "
                "e rode `python scripts/setup_spotify.py` uma única vez."
            )

        basic = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
        resp = await client.post(
            TOKEN_URL,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "refresh_token", "refresh_token": rtok},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Falha ao renovar token do Spotify ({resp.status_code}): {resp.text[:200]}")

        data = resp.json()
        self._access_token = data["access_token"]
        self._expires_at = now + int(data.get("expires_in", 3600))
        return self._access_token

    async def _list_devices(self, client: httpx.AsyncClient, token: str) -> List[Dict[str, Any]]:
        resp = await client.get(
            f"{API_BASE}/me/player/devices",
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code == 200:
            return list((resp.json() or {}).get("devices") or [])
        return []

    def _pick_device(self, devices: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not devices:
            return None
        for d in devices:
            if d.get("is_active"):
                return d
        for d in devices:
            if str(d.get("type") or "").lower() == "computer":
                return d
        return devices[0]

    async def _resolve_device_id(self, client: httpx.AsyncClient, token: str) -> Optional[str]:
        devices = await self._list_devices(client, token)
        picked = self._pick_device(devices)
        if picked:
            return picked.get("id")

        # Auto-wake: abre o app do Spotify no Windows via DesktopDomainService e aguarda aparecer
        logger.info("🎧 Nenhum device Spotify ativo — abrindo app no Windows...")
        try:
            from src.domain.desktop import DesktopDomainService

            await DesktopDomainService().launch_app_async("spotify")
        except Exception as e:
            logger.warning("Aviso ao tentar abrir Spotify automaticamente: %s", e)

        for _ in range(6):
            await asyncio.sleep(1.5)
            devices = await self._list_devices(client, token)
            picked = self._pick_device(devices)
            if picked:
                return picked.get("id")
        return None

    async def _find_user_playlist(
        self,
        client: httpx.AsyncClient,
        token: str,
        query: str,
    ) -> Optional[Dict[str, Any]]:
        q_norm = query.strip().lower()
        if not q_norm:
            return None
        resp = await client.get(
            f"{API_BASE}/me/playlists",
            params={"limit": 20},
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code != 200:
            return None
        items = list((resp.json() or {}).get("items") or [])
        for pl in items:
            name = str(pl.get("name") or "").strip().lower()
            if name == q_norm:
                return pl
        for pl in items:
            name = str(pl.get("name") or "").strip().lower()
            if q_norm in name:
                return pl
        return None

    async def _start_playback(
        self,
        client: httpx.AsyncClient,
        token: str,
        device_id: str,
        body: Dict[str, Any],
    ) -> Tuple[bool, str]:
        headers = {"Authorization": f"Bearer {token}"}
        resp = await client.put(
            f"{API_BASE}/me/player/play",
            params={"device_id": device_id},
            headers=headers,
            json=body,
        )
        if resp.status_code in (200, 202, 204):
            return True, ""

        # Se retornou 404 logo após abrir o app, transfere playback e tenta 1 vez novamente
        if resp.status_code == 404:
            await client.put(
                f"{API_BASE}/me/player",
                headers=headers,
                json={"device_ids": [device_id], "play": False},
            )
            await asyncio.sleep(1.0)
            retry = await client.put(
                f"{API_BASE}/me/player/play",
                params={"device_id": device_id},
                headers=headers,
                json=body,
            )
            if retry.status_code in (200, 202, 204):
                return True, ""
            return False, f"Spotify recusou playback ({retry.status_code}): {retry.text[:200]}"

        return False, f"Spotify recusou playback ({resp.status_code}): {resp.text[:200]}"

    async def play(
        self,
        query: str = "",
        item_type: str = "track",
        volume_percent: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Busca e inicia reprodução no Spotify (música, artista, álbum, playlist, curtidas ou status atual)."""
        if not self.is_configured:
            return {
                "success": False,
                "message": (
                    "Spotify ainda não autenticado. Rode `python scripts/setup_spotify.py` "
                    "uma única vez para vincular sua conta."
                ),
            }

        kind = (item_type or "track").strip().lower()
        clean_query = (query or "").strip()

        async with httpx.AsyncClient(timeout=12.0) as client:
            try:
                token = await self._get_access_token(client)
            except Exception as err:
                return {"success": False, "message": str(err)}

            headers = {"Authorization": f"Bearer {token}"}

            if kind == "current":
                resp = await client.get(f"{API_BASE}/me/player/currently-playing", headers=headers)
                if resp.status_code == 204 or not resp.content:
                    return {"success": True, "message": "Nada tocando no Spotify agora."}
                if resp.status_code != 200:
                    return {"success": False, "message": f"Erro ao consultar Spotify ({resp.status_code})."}
                data = resp.json() or {}
                item = data.get("item") or {}
                name = item.get("name") or "Faixa desconhecida"
                artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name"))
                state = "Tocando" if data.get("is_playing") else "Pausado"
                return {
                    "success": True,
                    "message": f"{state}: {name}" + (f" — {artists}" if artists else ""),
                }

            device_id = await self._resolve_device_id(client, token)
            if not device_id:
                return {
                    "success": False,
                    "message": "Não encontrei nenhum dispositivo Spotify ativo. Abra o Spotify e tente novamente.",
                }

            if volume_percent is not None:
                vol = max(0, min(100, int(volume_percent)))
                await client.put(
                    f"{API_BASE}/me/player/volume",
                    params={"volume_percent": vol, "device_id": device_id},
                    headers=headers,
                )

            label = ""
            body: Dict[str, Any] = {}

            if kind == "liked":
                resp = await client.get(
                    f"{API_BASE}/me/tracks",
                    params={"limit": 20},
                    headers=headers,
                )
                if resp.status_code != 200:
                    return {"success": False, "message": f"Erro ao carregar músicas curtidas ({resp.status_code})."}
                tracks = [
                    it["track"]["uri"]
                    for it in ((resp.json() or {}).get("items") or [])
                    if isinstance(it, dict) and (it.get("track") or {}).get("uri")
                ]
                if not tracks:
                    return {"success": False, "message": "Nenhuma música curtida encontrada."}
                body = {"uris": tracks}
                label = "suas músicas curtidas"

            elif kind == "playlist":
                if not clean_query:
                    return {"success": False, "message": "Informe o nome da playlist para tocar."}
                pl = await self._find_user_playlist(client, token, clean_query)
                if not pl:
                    sresp = await client.get(
                        f"{API_BASE}/search",
                        params={"q": clean_query, "type": "playlist", "limit": 5},
                        headers=headers,
                    )
                    if sresp.status_code == 200:
                        items = ((sresp.json() or {}).get("playlists") or {}).get("items") or []
                        pl = next((p for p in items if isinstance(p, dict) and p.get("uri")), None)
                if not pl:
                    return {"success": False, "message": f"Não encontrei playlist para '{clean_query}'."}
                body = {"context_uri": pl["uri"]}
                label = f"a playlist {pl.get('name', clean_query)}"

            elif kind in ("artist", "album"):
                if not clean_query:
                    return {"success": False, "message": f"Informe o nome do {kind} para tocar."}
                sresp = await client.get(
                    f"{API_BASE}/search",
                    params={"q": clean_query, "type": kind, "limit": 5},
                    headers=headers,
                )
                if sresp.status_code != 200:
                    return {"success": False, "message": f"Erro na busca do Spotify ({sresp.status_code})."}
                key = f"{kind}s"
                items = ((sresp.json() or {}).get(key) or {}).get("items") or []
                found = next((x for x in items if isinstance(x, dict) and x.get("uri")), None)
                if not found:
                    return {"success": False, "message": f"Não encontrei {kind} para '{clean_query}'."}
                body = {"context_uri": found["uri"]}
                label = found.get("name", clean_query)

            else:  # track (padrão)
                if not clean_query:
                    return {"success": False, "message": "Informe o nome da música ou artista para tocar."}
                sresp = await client.get(
                    f"{API_BASE}/search",
                    params={"q": clean_query, "type": "track", "limit": 5},
                    headers=headers,
                )
                if sresp.status_code != 200:
                    return {"success": False, "message": f"Erro na busca do Spotify ({sresp.status_code})."}
                items = ((sresp.json() or {}).get("tracks") or {}).get("items") or []
                uris = [t["uri"] for t in items if isinstance(t, dict) and t.get("uri")]
                if not uris:
                    return {"success": False, "message": f"Não encontrei música para '{clean_query}'."}
                first = items[0]
                artists = ", ".join(a.get("name", "") for a in (first.get("artists") or []) if a.get("name"))
                body = {"uris": uris}
                label = f"{first.get('name', clean_query)}" + (f" de {artists}" if artists else "")

            ok, err = await self._start_playback(client, token, device_id, body)
            if not ok:
                return {"success": False, "message": err}

            vol_msg = f" (volume {max(0, min(100, int(volume_percent)))}%)" if volume_percent is not None else ""
            return {"success": True, "message": f"Tocando {label} no Spotify{vol_msg}."}
