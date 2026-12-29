"""Configuração central do cliente Maeve Desktop carregada de variáveis de ambiente."""
from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv


def _http_to_ws_desktop_url(backend_url: str) -> str:
    base = backend_url.strip().rstrip("/")
    if base.startswith("ws://") or base.startswith("wss://"):
        return base if base.endswith("/ws/desktop") else f"{base}/ws/desktop"
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):] + "/ws/desktop"
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):] + "/ws/desktop"
    return f"ws://{base}/ws/desktop"


@dataclass
class DesktopConfig:
    ws_url: str
    api_key: str = ""
    client_id: str = "windows-desktop"
    thread_id: str = "desktop-main"
    user_id: str = "default"
    tts_provider: str = "auto"  # 'auto' (OpenAI se houver chave, senão Edge) | 'edge' | 'openai'
    tts_voice: str = "pt-BR-FranciscaNeural"
    openai_tts_voice: str = "nova"
    openai_tts_model: str = "gpt-4o-mini-tts"
    openai_tts_instructions: str = (
        "Language & Accent: Native Brazilian Portuguese (Sao Paulo), super natural and fluid everyday speech. "
        "Identity: Maeve, a clever, playful, warm Brazilian tech best friend and senior dev partner chatting with Erik. "
        "Tone: Expressive, lighthearted, genuine warmth with a slight smirk in her voice, never robotic or formal. "
        "Pacing: Lively, dynamic conversational rhythm with expressive emphasis on key words and natural breathing."
    )
    stt_model: str = "large-v3-turbo"
    stt_language: str = "pt"
    wakeword_model: str = "maeve"
    wakeword_threshold: float = 0.55
    hands_free_mode: bool = False
    input_device: int | None = None
    voice_barge_in: bool = False
    barge_in_multiplier: float = 2.2
    vad_silence_ms: int = 1400
    confirm_timeout: float = 12.0
    webcam_index: int = 0

    @classmethod
    def from_env(cls) -> "DesktopConfig":
        # Carrega .env da raiz do repo (se existir) e .env local em desktop/ (se existir)
        repo_env = Path(__file__).resolve().parent.parent / ".env"
        local_env = Path(__file__).resolve().parent / ".env"
        if repo_env.exists():
            load_dotenv(repo_env, override=False)
        if local_env.exists():
            load_dotenv(local_env, override=True)

        raw_input_dev = os.getenv("MAEVE_INPUT_DEVICE", "").strip()
        input_dev = int(raw_input_dev) if raw_input_dev.isdigit() else None
        backend_url = os.getenv("MAEVE_BACKEND_URL", "http://127.0.0.1:8000")
        return cls(
            ws_url=_http_to_ws_desktop_url(backend_url),
            api_key=os.getenv("API_KEY", "").strip(),
            client_id=os.getenv("MAEVE_DESKTOP_CLIENT_ID", "windows-desktop").strip(),
            thread_id=os.getenv("MAEVE_DESKTOP_THREAD_ID", "desktop-main").strip(),
            user_id=os.getenv("TELEGRAM_ALLOWED_USER_ID", "default").strip() or "default",
            tts_provider=os.getenv("MAEVE_TTS_PROVIDER", "auto").strip().lower(),
            tts_voice=os.getenv("MAEVE_TTS_VOICE", "pt-BR-FranciscaNeural").strip(),
            openai_tts_voice=os.getenv("MAEVE_OPENAI_TTS_VOICE", "nova").strip(),
            openai_tts_model=os.getenv("MAEVE_OPENAI_TTS_MODEL", "gpt-4o-mini-tts").strip(),
            openai_tts_instructions=os.getenv(
                "MAEVE_OPENAI_TTS_INSTRUCTIONS",
                (
                    "Language & Accent: Native Brazilian Portuguese (Sao Paulo), super natural and fluid everyday speech. "
                    "Identity: Maeve, a clever, playful, warm Brazilian tech best friend and senior dev partner chatting with Erik. "
                    "Tone: Expressive, lighthearted, genuine warmth with a slight smirk in her voice, never robotic or formal. "
                    "Pacing: Lively, dynamic conversational rhythm with expressive emphasis on key words and natural breathing."
                ),
            ).strip(),
            stt_model=os.getenv("MAEVE_STT_MODEL", "large-v3-turbo").strip(),
            stt_language=os.getenv("MAEVE_STT_LANGUAGE", "pt").strip(),
            wakeword_model=os.getenv("MAEVE_WAKEWORD_MODEL", "maeve").strip(),
            wakeword_threshold=float(os.getenv("MAEVE_WAKEWORD_THRESHOLD", "0.55")),
            hands_free_mode=os.getenv("MAEVE_HANDS_FREE", "false").strip().lower() == "true",
            input_device=input_dev,
            voice_barge_in=os.getenv("MAEVE_VOICE_BARGE_IN", "false").strip().lower() == "true",
            barge_in_multiplier=float(os.getenv("MAEVE_BARGE_IN_MULTIPLIER", "2.2")),
            vad_silence_ms=int(os.getenv("MAEVE_VAD_SILENCE_MS", "1400")),
            confirm_timeout=float(os.getenv("MAEVE_CONFIRM_TIMEOUT", "12.0")),
            webcam_index=int(os.getenv("MAEVE_WEBCAM_INDEX", "0")),
        )
