import hmac
import os
from typing import Optional
from fastapi import HTTPException, Security
from fastapi.security.api_key import APIKeyHeader

API_KEY: Optional[str] = None  # Sobrescrevível em testes; em runtime lê os.getenv("API_KEY")
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()
API_KEY_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)


def is_production_env() -> bool:
    """Retorna True em produção explícita ou em qualquer deploy no Railway."""
    env_val = (os.getenv("ENVIRONMENT") or ENVIRONMENT or "development").strip().lower()
    return env_val == "production" or bool(
        os.getenv("RAILWAY_ENVIRONMENT")
        or os.getenv("RAILWAY_ENVIRONMENT_NAME")
        or os.getenv("RAILWAY_PROJECT_ID")
        or os.getenv("RAILWAY_SERVICE_ID")
    )


async def get_api_key(api_key: str = Security(api_key_header)) -> str:
    """Validador de segurança para endpoints protegidos (fail-closed em produção/Railway)."""
    expected_key = (API_KEY if API_KEY is not None else os.getenv("API_KEY", "")).strip()

    if not expected_key:
        if is_production_env():
            raise HTTPException(
                status_code=500,
                detail="Configuração insegura: API_KEY obrigatória em ambiente de produção."
            )
        return "dev-mode"

    if api_key and hmac.compare_digest(api_key.strip(), expected_key):
        return api_key

    raise HTTPException(status_code=403, detail="Acesso não autorizado: API Key inválida.")
