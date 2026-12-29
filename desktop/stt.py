"""
STT local via `faster-whisper` (`large-v3-turbo`) — Port do `Open-LLM-VTuber/asr/faster_whisper_asr.py`.

- CUDA float16 na RTX 3060 com registro automático de DLLs CUDA 12 e fallback CPU int8.
- `beam_size=5`, `condition_on_previous_text=False` e `initial_prompt` de domínio em PT-BR.
- Sem retry `vad_filter=False` em ruído; filtra `no_speech_prob > 0.75` e alucinações clássicas.
"""
import asyncio
import glob
import logging
import os
import site
import sys
from typing import List

import numpy as np

logger = logging.getLogger("DesktopSTT")

# Mantém handles de `os.add_dll_directory` vivos para não serem coletados pelo GC no Windows
_DLL_DIR_HANDLES: List[object] = []

DEFAULT_INITIAL_PROMPT = (
    "Maeve! Oi Maeve! Fala Maeve! Comandos para a assistente Maeve no Windows: "
    "Maeve, abre o Spotify, toca música no Spotify, abre o Obsidian, abre o VS Code, "
    "abre o Chrome, calculadora, pausa a música, olha minha tela, "
    "olha o que está aberto na minha tela, olha na câmera, TickTick, Databricks, PM001."
)

_SILENCE_HALLUCINATIONS = {
    "obrigado",
    "obrigado.",
    "obrigada",
    "obrigada.",
    "legendas pela comunidade amara.org",
    "inscreva-se",
    "inscreva-se no canal",
    "inscreva-se no canal.",
    "tchau",
    "tchau.",
    "...",
    ".",
}


def _register_nvidia_dll_dirs() -> None:
    """Registra pastas `site-packages/nvidia/*/bin` no loader de DLLs do Windows (CUDA 12)."""
    if sys.platform != "win32":
        return

    candidate_roots: List[str] = []
    try:
        candidate_roots.extend(site.getsitepackages())
    except Exception:
        pass
    candidate_roots.append(os.path.join(sys.prefix, "Lib", "site-packages"))

    seen = set()
    for root in candidate_roots:
        if not root or not os.path.isdir(root):
            continue
        for bin_dir in glob.glob(os.path.join(root, "nvidia", "*", "bin")):
            norm = os.path.normcase(os.path.abspath(bin_dir))
            if norm in seen or not os.path.isdir(bin_dir):
                continue
            seen.add(norm)
            try:
                if hasattr(os, "add_dll_directory"):
                    _DLL_DIR_HANDLES.append(os.add_dll_directory(bin_dir))
            except Exception as e:
                logger.debug("Aviso ao registrar DLL dir %s: %s", bin_dir, e)
            current_path = os.environ.get("PATH", "")
            if bin_dir not in current_path:
                os.environ["PATH"] = f"{bin_dir}{os.pathsep}{current_path}"


def _apply_gentle_agc(audio: np.ndarray) -> np.ndarray:
    """AGC conservador (teto 3.5x) para não amplificar ruído de fundo da webcam."""
    if audio.size == 0:
        return audio
    peak = float(np.max(np.abs(audio)))
    if 0.02 < peak < 0.65:
        gain = min(3.5, 0.72 / peak)
        return np.clip(audio * gain, -1.0, 1.0).astype(np.float32)
    return audio.astype(np.float32)


class FasterWhisperSTT:
    """Wrapper assíncrono do Faster-Whisper com `large-v3-turbo` e warmup em GPU."""

    def __init__(
        self,
        model_size: str = "large-v3-turbo",
        language: str = "pt",
        initial_prompt: str = DEFAULT_INITIAL_PROMPT,
    ):
        self.model_size = model_size
        self.language = language
        self.initial_prompt = initial_prompt
        self._model = None
        self._using_cpu = False

    def _load_model(self, force_cpu: bool = False):
        if self._model is not None and not force_cpu:
            return self._model

        from faster_whisper import WhisperModel

        if not force_cpu and not self._using_cpu:
            _register_nvidia_dll_dirs()
            try:
                logger.info("🎙️ Carregando Faster-Whisper '%s' em CUDA (float16)...", self.model_size)
                self._model = WhisperModel(self.model_size, device="cuda", compute_type="float16")
                logger.info("✅ Faster-Whisper '%s' pronto na GPU (CUDA).", self.model_size)
                return self._model
            except Exception as cuda_err:
                logger.warning("CUDA indisponível (%s) — usando CPU (int8).", cuda_err)

        logger.info("🎙️ Carregando Faster-Whisper '%s' em CPU (int8)...", self.model_size)
        self._using_cpu = True
        self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
        return self._model

    async def warmup(self) -> None:
        """Pré-carrega o modelo na RTX 3060 durante o boot para eliminar latência na 1ª fala."""
        await asyncio.to_thread(self._load_model)

    def _run_transcribe(self, model, audio: np.ndarray) -> str:
        segments, _info = model.transcribe(
            audio,
            language=self.language,
            beam_size=5,
            condition_on_previous_text=False,
            initial_prompt=self.initial_prompt,
            vad_filter=True,
            vad_parameters={
                "threshold": 0.30,
                "min_speech_duration_ms": 120,
                "min_silence_duration_ms": 350,
                "speech_pad_ms": 200,
            },
        )
        kept: List[str] = []
        for seg in list(segments):
            if getattr(seg, "no_speech_prob", 0.0) > 0.75:
                continue
            piece = seg.text.strip()
            if piece:
                kept.append(piece)

        text = " ".join(kept).strip()
        if text.lower() in _SILENCE_HALLUCINATIONS:
            return ""
        return text

    def _transcribe_blocking(self, audio_pcm_16k: np.ndarray) -> str:
        if audio_pcm_16k.size == 0:
            return ""

        audio = _apply_gentle_agc(audio_pcm_16k.astype(np.float32))
        model = self._load_model()

        try:
            return self._run_transcribe(model, audio)
        except Exception as err:
            err_lower = str(err).lower()
            is_cuda_runtime_err = any(k in err_lower for k in ("cublas", "cudnn", "cuda"))
            if is_cuda_runtime_err and not self._using_cpu:
                logger.warning(
                    "Erro CUDA em runtime (%s) — recarregando Faster-Whisper em CPU (int8)...",
                    err,
                )
                cpu_model = self._load_model(force_cpu=True)
                return self._run_transcribe(cpu_model, audio)
            raise

    async def transcribe(self, audio_pcm_16k: np.ndarray) -> str:
        return await asyncio.to_thread(self._transcribe_blocking, audio_pcm_16k)
