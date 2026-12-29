"""
Síntese de Voz (TTS) plugável com streaming PCM bruto (24kHz) e Barge-In <40ms.

- Padrão recomendado (`auto` com `OPENAI_API_KEY`): `OpenAITTSProvider` via
  `with_streaming_response.create(..., response_format="pcm")` e cliente HTTP persistente.
- Fallback custo zero: `EdgeTTSProvider` (`edge-tts`) com decodificação MP3 -> PCM 24kHz.
"""
import asyncio
from io import BytesIO
import logging
import os
import threading
from typing import AsyncIterator, Optional, Protocol

import numpy as np

from desktop.config import DesktopConfig
from desktop.events import OrbState, StageEventBus

logger = logging.getLogger("DesktopTTS")

PCM_SAMPLE_RATE = 24000
# 40ms @ 24kHz mono int16 (24000 * 0.04 * 2 bytes = 1920 bytes)
PCM_CHUNK_BYTES = 1920


def decode_mp3_to_pcm_int16(mp3_bytes: bytes, target_sr: int = PCM_SAMPLE_RATE) -> bytes:
    """Decodifica MP3 -> PCM int16 LE mono em `target_sr` Hz (via miniaudio/soundfile)."""
    if not mp3_bytes:
        return b""
    try:
        import miniaudio

        decoded = miniaudio.decode(
            mp3_bytes,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=target_sr,
        )
        return bytes(decoded.samples)
    except Exception:
        import soundfile as sf

        samples, sr = sf.read(BytesIO(mp3_bytes), dtype="float32", always_2d=False)
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        if sr != target_sr and samples.size > 0:
            # Reamostragem linear simples para fallback
            ratio = target_sr / float(sr)
            new_len = max(1, int(round(samples.size * ratio)))
            x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
            samples = np.interp(x_new, x_old, samples).astype(np.float32)
        pcm_i16 = np.clip(samples * 32767.0, -32768.0, 32767.0).astype("<i2")
        return pcm_i16.tobytes()


class TTSProvider(Protocol):
    async def synthesize_mp3(self, text: str) -> bytes: ...
    def stream_pcm(self, text: str) -> AsyncIterator[bytes]: ...


class EdgeTTSProvider:
    """TTS neural custo zero via Microsoft Edge TTS com retry automático."""

    def __init__(self, voice: str = "pt-BR-FranciscaNeural"):
        self.voice = voice

    async def synthesize_mp3(self, text: str) -> bytes:
        import edge_tts

        voice_plan = [self.voice, "pt-BR-AntonioNeural"]
        last_err: Optional[Exception] = None
        for attempt, voice in enumerate(voice_plan, start=1):
            try:
                async def _stream_once() -> bytearray:
                    communicate = edge_tts.Communicate(text, voice=voice)
                    chunks = bytearray()
                    async for msg in communicate.stream():
                        if msg.get("type") == "audio" and msg.get("data"):
                            chunks.extend(msg["data"])
                    return chunks

                # Timeout curto: o Edge-TTS às vezes trava ~10s antes de falhar com código 1006
                chunks = await asyncio.wait_for(_stream_once(), timeout=5.0)
                if chunks:
                    if attempt > 1:
                        logger.info("🔊 Edge-TTS recuperado na tentativa %d (%s).", attempt, voice)
                    return bytes(chunks)
            except Exception as err:
                last_err = err
                logger.warning("Edge-TTS tentativa %d (%s) falhou: %s", attempt, voice, err)
                if attempt < len(voice_plan):
                    await asyncio.sleep(0.2)
        if last_err:
            raise last_err
        return b""

    async def stream_pcm(self, text: str) -> AsyncIterator[bytes]:
        mp3 = await self.synthesize_mp3(text)
        if not mp3:
            return
        pcm_bytes = await asyncio.to_thread(decode_mp3_to_pcm_int16, mp3, PCM_SAMPLE_RATE)
        for i in range(0, len(pcm_bytes), PCM_CHUNK_BYTES):
            yield pcm_bytes[i:i + PCM_CHUNK_BYTES]


class OpenAITTSProvider:
    """
    TTS de baixa latência via OpenAI Audio Speech API:
    - Mantém cliente `AsyncOpenAI` persistente (reuso de conexão HTTP/TLS).
    - Faz streaming direto de PCM bruto 24kHz (`response_format="pcm"`), eliminando
      espera pelo arquivo inteiro e decodificação MP3.
    """

    def __init__(
        self,
        model: str = "gpt-4o-mini-tts",
        voice: str = "nova",
        api_key: Optional[str] = None,
        instructions: Optional[str] = None,
        client=None,
    ):
        self.model = model
        self.voice = voice
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self.instructions = instructions
        self._client = client

    def _get_client(self):
        if self._client is None:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(api_key=self.api_key)
        return self._client

    def _speech_kwargs(self, text: str, response_format: str) -> dict:
        kwargs = {
            "model": self.model,
            "voice": self.voice,
            "input": text,
            "response_format": response_format,
        }
        if self.instructions and "gpt-4o" in self.model.lower():
            kwargs["instructions"] = self.instructions
        return kwargs

    async def warmup(self) -> None:
        """Pré-aquece DNS + TCP + TLS no pool keep-alive da OpenAI (custo zero)."""
        if not self.api_key:
            return
        try:
            client = self._get_client()
            raw_http = getattr(client, "_client", None)
            if raw_http is not None:
                await raw_http.get("https://api.openai.com/v1/models", timeout=4.0)
                logger.info("⚡ Conexão OpenAI TTS pré-aquecida (keep-alive TLS pronto).")
        except Exception as err:
            logger.debug("Aviso no warmup TLS da OpenAI TTS: %s", err)

    async def stream_pcm(self, text: str) -> AsyncIterator[bytes]:
        clean = str(text or "").strip()
        if not clean:
            return
        client = self._get_client()
        async with client.audio.speech.with_streaming_response.create(
            **self._speech_kwargs(clean, response_format="pcm")
        ) as response:
            async for chunk in response.iter_bytes(chunk_size=PCM_CHUNK_BYTES):
                if chunk:
                    yield chunk

    async def synthesize_mp3(self, text: str) -> bytes:
        clean = str(text or "").strip()
        if not clean:
            return b""
        client = self._get_client()
        response = await client.audio.speech.create(
            **self._speech_kwargs(clean, response_format="mp3")
        )
        return response.content


class ResilientTTSProvider:
    """Tenta o provedor primário e faz fallback automático se falhar antes de emitir áudio."""

    def __init__(self, primary: TTSProvider, fallback: Optional[TTSProvider] = None):
        self.primary = primary
        self.fallback = fallback

    async def warmup(self) -> None:
        fn = getattr(self.primary, "warmup", None)
        if callable(fn):
            await fn()

    async def stream_pcm(self, text: str) -> AsyncIterator[bytes]:
        yielded_any = False
        try:
            async for chunk in self.primary.stream_pcm(text):
                if chunk:
                    yielded_any = True
                    yield chunk
            if yielded_any:
                return
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if yielded_any or self.fallback is None:
                raise
            logger.warning("TTS primário (stream_pcm) falhou (%s) — usando fallback.", err)

        if not yielded_any and self.fallback is not None:
            async for chunk in self.fallback.stream_pcm(text):
                if chunk:
                    yield chunk

    async def synthesize_mp3(self, text: str) -> bytes:
        try:
            audio = await self.primary.synthesize_mp3(text)
            if audio:
                return audio
        except Exception as err:
            if self.fallback is None:
                raise
            logger.warning("TTS primário falhou (%s) — usando fallback.", err)
        if self.fallback is not None:
            return await self.fallback.synthesize_mp3(text)
        return b""


def build_tts_provider(config: DesktopConfig) -> TTSProvider:
    has_openai_key = bool(os.getenv("OPENAI_API_KEY", "").strip())
    provider = (config.tts_provider or "auto").lower()
    if provider == "auto":
        provider = "openai" if has_openai_key else "edge"

    edge = EdgeTTSProvider(voice=config.tts_voice)
    openai_tts = (
        OpenAITTSProvider(
            model=config.openai_tts_model,
            voice=config.openai_tts_voice,
            instructions=config.openai_tts_instructions,
        )
        if has_openai_key
        else None
    )

    if provider == "openai" and openai_tts is not None:
        logger.info(
            "🔊 TTS configurado: OpenAI Streaming PCM (%s / %s, 24kHz) + fallback Edge-TTS.",
            config.openai_tts_model,
            config.openai_tts_voice,
        )
        return ResilientTTSProvider(primary=openai_tts, fallback=edge)

    if openai_tts is not None:
        logger.info(
            "🔊 TTS configurado: Edge-TTS (%s) + fallback automático OpenAI (%s).",
            config.tts_voice,
            config.openai_tts_model,
        )
    else:
        logger.info("🔊 TTS configurado: Edge-TTS custo zero (%s).", config.tts_voice)
    return ResilientTTSProvider(primary=edge, fallback=openai_tts)


class StreamingAudioPlayer:
    """
    Reproduz MP3 decodificado em blocos de 50ms no `sounddevice`.
    Mantido por compatibilidade; o fluxo principal usa `TTSTaskManager` com streaming PCM.
    """

    def __init__(self, event_bus: StageEventBus, chunk_ms: int = 50):
        self.event_bus = event_bus
        self.chunk_ms = chunk_ms
        self._stop_event = threading.Event()
        self._speaking_event = threading.Event()

    @property
    def is_speaking(self) -> bool:
        return self._speaking_event.is_set()

    def barge_in(self) -> None:
        """Interrompe a reprodução em andamento em menos de 50ms."""
        self._stop_event.set()

    def _play_mp3_blocking(self, mp3_bytes: bytes) -> None:
        import sounddevice as sd

        if not mp3_bytes or self._stop_event.is_set():
            return

        pcm_bytes = decode_mp3_to_pcm_int16(mp3_bytes, PCM_SAMPLE_RATE)
        if not pcm_bytes:
            return
        samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
        sr = PCM_SAMPLE_RATE

        chunk_size = max(240, int(sr * (self.chunk_ms / 1000.0)))
        self._speaking_event.set()
        self.event_bus.emit_state(OrbState.SPEAKING, subtitle="Falando...")

        try:
            with sd.OutputStream(samplerate=sr, channels=1, dtype="float32") as stream:
                for start in range(0, samples.size, chunk_size):
                    if self._stop_event.is_set():
                        break
                    block = samples[start:start + chunk_size]
                    rms = float(np.sqrt(np.mean(np.square(block))))
                    self.event_bus.emit_rms(min(1.0, rms * 4.5))
                    stream.write(block.reshape(-1, 1))
        finally:
            self.event_bus.emit_rms(0.0)
            self._speaking_event.clear()

    async def speak(self, provider: TTSProvider, text: str) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        self._stop_event.clear()
        mp3_bytes = await provider.synthesize_mp3(clean)
        if self._stop_event.is_set():
            return
        await asyncio.to_thread(self._play_mp3_blocking, mp3_bytes)
