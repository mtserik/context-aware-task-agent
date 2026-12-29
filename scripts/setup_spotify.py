"""
Setup OAuth 2.0 único do Spotify para a Maeve (gera `SPOTIFY_REFRESH_TOKEN` no `.env`).

Uso:
  python scripts/setup_spotify.py
"""
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import secrets
import sys
import urllib.parse
import webbrowser

from dotenv import load_dotenv
import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"

SCOPES = (
    "user-read-playback-state "
    "user-modify-playback-state "
    "user-read-currently-playing "
    "playlist-read-private "
    "playlist-read-collaborative "
    "user-library-read"
)


def _clean(val: str) -> str:
    return (val or "").strip().strip('"').strip("'")


def _upsert_env_key(env_path: Path, key: str, value: str) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    updated = False
    new_lines = []
    for line in lines:
        if line.strip().startswith(f"{key}="):
            new_lines.append(f"{key}={value}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        new_lines.append(f"{key}={value}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def main() -> None:
    load_dotenv(ENV_PATH, override=True)

    client_id = _clean(os.getenv("SPOTIFY_CLIENT_ID", ""))
    client_secret = _clean(os.getenv("SPOTIFY_CLIENT_SECRET", ""))
    redirect_uri = _clean(os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"))

    if not client_id or not client_secret:
        print("❌ SPOTIFY_CLIENT_ID ou SPOTIFY_CLIENT_SECRET não encontrados no .env.")
        print(f"   Verifique o arquivo: {ENV_PATH}")
        sys.exit(1)

    parsed_redirect = urllib.parse.urlparse(redirect_uri)
    host = parsed_redirect.hostname or "127.0.0.1"
    port = parsed_redirect.port or 8888
    expected_path = parsed_redirect.path or "/callback"

    state = secrets.token_urlsafe(16)
    auth_params = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": SCOPES,
            "state": state,
            "show_dialog": "false",
        }
    )
    auth_url = f"https://accounts.spotify.com/authorize?{auth_params}"

    result_box = {"code": None, "error": None}

    class CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            req = urllib.parse.urlparse(self.path)
            if req.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return

            qs = urllib.parse.parse_qs(req.query)
            returned_state = (qs.get("state") or [""])[0]
            if returned_state != state:
                result_box["error"] = "Estado OAuth inválido (proteção CSRF)."
                html = "<h2>Erro de validação OAuth. Tente novamente.</h2>"
            elif "error" in qs:
                result_box["error"] = (qs.get("error") or ["unknown"])[0]
                html = f"<h2>Autorização negada: {result_box['error']}</h2>"
            elif "code" in qs:
                result_box["code"] = qs["code"][0]
                html = (
                    "<html><body style='font-family:Segoe UI,sans-serif;background:#0f172a;color:#e2e8f0;"
                    "display:flex;align-items:center;justify-content:center;height:90vh'>"
                    "<div style='text-align:center'><h1>✅ Spotify conectado à Maeve!</h1>"
                    "<p>Pode fechar esta aba e voltar para o terminal.</p></div></body></html>"
                )
            else:
                result_box["error"] = "Código de autorização ausente."
                html = "<h2>Código de autorização ausente.</h2>"

            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class ReusableHTTPServer(HTTPServer):
        allow_reuse_address = True

    server = ReusableHTTPServer((host, port), CallbackHandler)
    print(f"🎧 Aguardando autorização do Spotify em {redirect_uri} ...")
    print(f"   Se o navegador não abrir sozinho, acesse:\n   {auth_url}\n")
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass

    try:
        while result_box["code"] is None and result_box["error"] is None:
            server.handle_request()
    finally:
        server.server_close()

    if result_box["error"] or not result_box["code"]:
        print(f"❌ Falha na autorização: {result_box['error'] or 'sem código retornado'}")
        sys.exit(1)

    basic_token = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    with httpx.Client(timeout=15.0) as client:
        tok_resp = client.post(
            "https://accounts.spotify.com/api/token",
            headers={
                "Authorization": f"Basic {basic_token}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "authorization_code",
                "code": result_box["code"],
                "redirect_uri": redirect_uri,
            },
        )
        if tok_resp.status_code != 200:
            print(f"❌ Erro ao trocar código por token ({tok_resp.status_code}): {tok_resp.text[:300]}")
            sys.exit(1)

        tok_data = tok_resp.json()
        refresh_token = tok_data.get("refresh_token")
        access_token = tok_data.get("access_token")
        if not refresh_token:
            print("❌ O Spotify não retornou refresh_token.")
            sys.exit(1)

        me_resp = client.get(
            "https://api.spotify.com/v1/me",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        display_name = "conta"
        product = "desconhecido"
        if me_resp.status_code == 200:
            me = me_resp.json()
            display_name = me.get("display_name") or me.get("id") or "conta"
            product = me.get("product") or "desconhecido"

    _upsert_env_key(ENV_PATH, "SPOTIFY_REFRESH_TOKEN", refresh_token)
    print(f"✅ SPOTIFY_REFRESH_TOKEN salvo com sucesso em {ENV_PATH}!")
    print(f"   Conta vinculada: {display_name} (plano: {product})")
    if product.lower() != "premium":
        print("   ⚠️ Aviso: o controle remoto de playback da Web API exige Spotify Premium.")


if __name__ == "__main__":
    main()
