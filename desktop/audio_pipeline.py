"""
Pipeline de Áudio Full-Duplex baseado no `Open-LLM-VTuber`:
- Captura nativa em 16kHz / 512 amostras (32ms) para o `SileroVADEngine` (ONNX v6).
- `pre_buffer` circular de 640ms para nunca cortar a primeira sílaba (*"A-bre o Spotify"*).
- Wake word (`openWakeWord`) em buffer separado de 1280 amostras quando não estiver em modo Hands-Free.
- Suporte a modo Conversa Contínua (`hands_free_mode`) e troca a quente de microfone.
"""
import asyncio
import logging
import sys
import threading
import time
from typing import Awaitable, Callable, List, Optional, Tuple

import numpy as np

from desktop.config import DesktopConfig
from desktop.events import OrbState, StageEventBus
from desktop.silero_vad import SileroVADConfig, SileroVADEngine

logger = logging.getLogger("DesktopAudio")

SAMPLE_RATE = 16000
BLOCK_SAMPLES = 512  # 32ms @ 16kHz (nativo Silero VAD v6)
OWW_FRAME_SAMPLES = 1280  # 80ms @ 16kHz (nativo openWakeWord)


def list_input_devices() -> List[Tuple[Optional[int], str]]:
    """Lista dispositivos reais de entrada (microfones) disponíveis no Windows."""
    devices: List[Tuple[Optional[int], str]] = [(None, "Padrão do Sistema")]
    try:
        import sounddevice as sd

        seen_names = set()
        for idx, info in enumerate(sd.query_devices()):
            if int(info.get("max_input_channels", 0)) <= 0:
                continue
            name = str(info.get("name") or f"Dispositivo {idx}").strip()
            hostapi = int(info.get("hostapi", -1))
            # Prioriza entradas MME (hostapi 0) ou nomes únicos para não poluir o menu
            if hostapi != 0 and name in seen_names:
                continue
            if name in seen_names:
                continue
            seen_names.add(name)
            devices.append((idx, name))
    except Exception as e:
        logger.debug("Aviso ao listar dispositivos de entrada: %s", e)
    return devices


class FullDuplexAudioPipeline:
    def __init__(
        self,
        config: DesktopConfig,
        event_bus: StageEventBus,
        is_speaking_fn: Callable[[], bool],
        is_busy_fn: Callable[[], bool],
        on_utterance: Callable[..., Awaitable[None]],
        on_interrupt: Callable[[], None],
        enable_wakeword: bool = True,
    ):
        self.config = config
        self.event_bus = event_bus
        self.is_speaking_fn = is_speaking_fn
        self.is_busy_fn = is_busy_fn
        self.on_utterance = on_utterance
        self.on_interrupt = on_interrupt
        self.enable_wakeword = enable_wakeword

        self._running = False
        self._muted = False
        self._hands_free = bool(config.hands_free_mode)
        self._voice_barge_in = bool(config.voice_barge_in)
        self._input_device: Optional[int] = config.input_device
        self._reopen_stream = threading.Event()
        self._manual_listen = threading.Event()
        self._armed_subtitle = "🎤 Ouvindo... pode falar"
        self._armed_timeout_sec = 7.0
        self._last_chime_wav: Optional[bytes] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stream_thread: Optional[threading.Thread] = None

        self._use_maeve_whisper_wake = (
            enable_wakeword and (config.wakeword_model or "maeve").strip().lower() == "maeve"
        )
        self._oww_model = None
        self._vad: Optional[SileroVADEngine] = None
        self._last_speaking_end_ts = 0.0
        self._barge_in_hits = 0

    @property
    def wakeword_muted(self) -> bool:
        return self._muted

    @property
    def hands_free_mode(self) -> bool:
        return self._hands_free

    @property
    def voice_barge_in(self) -> bool:
        return self._voice_barge_in

    @property
    def input_device(self) -> Optional[int]:
        return self._input_device

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def set_hands_free(self, enabled: bool) -> None:
        self._hands_free = enabled
        if self._vad is not None:
            self._vad.reset()
        logger.info("🎧 Modo Hands-Free (Silero VAD contínuo): %s", "ON" if enabled else "OFF")

    def set_voice_barge_in(self, enabled: bool) -> None:
        self._voice_barge_in = enabled
        logger.info("✋ Interrupção por voz (fone): %s", "ON" if enabled else "OFF")

    def set_input_device(self, device_id: Optional[int]) -> None:
        self._input_device = device_id
        self._reopen_stream.set()
        logger.info("🎤 Microfone selecionado: %s", "Padrão do Sistema" if device_id is None else f"#{device_id}")

    def trigger_listen_or_barge_in(self) -> None:
        """
        Clique no Orbe / Ctrl+Shift+M:
        - Se estiver pensando ou falando -> interrompe imediatamente e já abre LISTENING.
        - Se já estiver em escuta manual -> cancela de volta para IDLE.
        - Se estiver em IDLE -> abre LISTENING com bip suave.
        """
        if self.is_busy_fn() or self.is_speaking_fn():
            self.on_interrupt()
            self._armed_subtitle = "🎤 Ouvindo... pode falar"
            self._armed_timeout_sec = 7.0
            self._manual_listen.set()
            return

        if self._manual_listen.is_set():
            self._manual_listen.clear()
            if self._vad is not None:
                self._vad.reset()
            self.event_bus.emit_rms(0.0)
            self.event_bus.emit_state(OrbState.IDLE, subtitle="Pronta")
            return

        self._armed_subtitle = "🎤 Ouvindo... pode falar"
        self._armed_timeout_sec = 7.0
        self._manual_listen.set()

    def arm_followup_listen(
        self,
        subtitle: str = "🎤 Pode responder...",
        timeout_sec: float = 8.5,
    ) -> None:
        """Abre escuta com bip após two-shot ('Oi, Maeve') ou pergunta direta da Maeve."""
        self._armed_subtitle = subtitle
        self._armed_timeout_sec = max(3.0, float(timeout_sec))
        self._manual_listen.set()

    def _play_tone_sequence(self, notes: List[Tuple[float, float, float]]) -> None:
        """
        Sintetiza um chime harmônico em WAV PCM 44.1kHz em memória e toca via `winsound`
        (Windows nativo, sem conflito com PortAudio/sounddevice) com 160ms de lead-in
        silencioso para acordar saídas HDMI/DisplayPort (NVIDIA High Definition Audio).
        `notes`: lista de `(freq_hz, duration_s, gain)`.
        """
        try:
            sr = 44100
            # Lead-in de 160ms com dither inaudível acorda o link HDMI/DP antes da 1ª nota
            lead_in = np.zeros(int(sr * 0.16), dtype=np.float32)
            tail = np.zeros(int(sr * 0.08), dtype=np.float32)
            parts = [lead_in]
            for freq, dur, gain in notes:
                n = max(1, int(sr * dur))
                t = np.linspace(0.0, dur, n, endpoint=False)
                attack_n = min(n // 4, int(sr * 0.012))
                env = np.exp(-t * (3.2 / max(dur, 0.05)))
                if attack_n > 0:
                    env[:attack_n] *= np.linspace(0.0, 1.0, attack_n)
                wave = (
                    0.78 * np.sin(2.0 * np.pi * freq * t)
                    + 0.22 * np.sin(2.0 * np.pi * (freq * 2.0) * t)
                )
                parts.append((gain * env * wave).astype(np.float32))
            parts.append(tail)
            audio = np.clip(np.concatenate(parts), -1.0, 1.0)
            pcm_i16 = (audio * 32767.0).astype("<i2").tobytes()

            if sys.platform == "win32":
                from io import BytesIO
                import wave as wave_mod
                import winsound

                buf = BytesIO()
                with wave_mod.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    wf.writeframes(pcm_i16)
                # winsound não permite SND_MEMORY | SND_ASYNC juntos: roda síncrono em thread daemon leve
                wav_bytes = buf.getvalue()
                self._last_chime_wav = wav_bytes
                threading.Thread(
                    target=winsound.PlaySound,
                    args=(wav_bytes, winsound.SND_MEMORY),
                    daemon=True,
                ).start()
                return

            import sounddevice as sd

            sd.play(audio, samplerate=sr, blocking=False)
        except Exception as err:
            logger.warning("Aviso ao reproduzir chime sonoro: %s", err)

    def _play_listen_beep(self) -> None:
        """Chime ascendente nítido (E5 -> B5) indicando que o microfone abriu."""
        self._play_tone_sequence([(659.25, 0.11, 0.42), (987.77, 0.18, 0.42)])

    def play_ack_chime(self) -> None:
        """Chime curto confirmando que o comando direto ('Maeve, ...') foi ouvido."""
        self._play_tone_sequence([(783.99, 0.09, 0.34), (1046.50, 0.14, 0.34)])

    def _play_close_chime(self) -> None:
        """Chime descendente suave indicando que a janela de escuta fechou por timeout."""
        self._play_tone_sequence([(659.25, 0.09, 0.28), (440.0, 0.15, 0.28)])

    def _init_models(self) -> None:
        try:
            vad_cfg = SileroVADConfig.from_silence_ms(self.config.vad_silence_ms)
            self._vad = SileroVADEngine(config=vad_cfg)
        except Exception as e:
            logger.error("Erro ao carregar Silero VAD v6: %s", e)
            self._vad = None

        if not self.enable_wakeword:
            return
        if self._use_maeve_whisper_wake:
            logger.info("👂 Wake word nativo ativo: 'Maeve' (Silero VAD + Faster-Whisper GPU — one-shot & two-shot).")
            return
        try:
            from openwakeword.model import Model

            model_spec = self.config.wakeword_model
            try:
                self._oww_model = Model(wakeword_models=[model_spec], inference_framework="onnx")
            except Exception:
                import openwakeword.utils

                logger.info("Baixando modelo openWakeWord '%s'...", model_spec)
                openwakeword.utils.download_models([model_spec])
                self._oww_model = Model(wakeword_models=[model_spec], inference_framework="onnx")
            logger.info("👂 Wake word carregado: '%s'", model_spec)
        except Exception as e:
            logger.warning("Wake word indisponível (%s). Operando em modo Push-to-Talk (Ctrl+Shift+M).", e)
            self._oww_model = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._running:
            return
        self._loop = loop
        self._running = True
        self._init_models()
        self._stream_thread = threading.Thread(target=self._run_capture_loop, daemon=True)
        self._stream_thread.start()

    def stop(self) -> None:
        self._running = False
        self._reopen_stream.set()

    def _dispatch_utterance(self, audio_pcm: np.ndarray, require_wakeword: bool = False) -> None:
        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self.on_utterance(audio_pcm, require_wakeword),
                self._loop,
            )

    def _run_capture_loop(self) -> None:
        try:
            import sounddevice as sd
        except Exception as e:
            logger.error("sounddevice indisponível: %s", e)
            return

        while self._running:
            self._reopen_stream.clear()
            oww_buf = np.array([], dtype=np.float32)
            armed = False
            armed_ts = 0.0
            speech_detected = False

            if self._vad is not None:
                self._vad.reset()

            try:
                with sd.InputStream(
                    samplerate=SAMPLE_RATE,
                    channels=1,
                    dtype="float32",
                    blocksize=BLOCK_SAMPLES,
                    device=self._input_device,
                ) as stream:
                    logger.info(
                        "🎤 Captura de microfone ativa (16kHz / 512 samples | device=%s).",
                        "default" if self._input_device is None else self._input_device,
                    )
                    while self._running and not self._reopen_stream.is_set():
                        data, _overflow = stream.read(BLOCK_SAMPLES)
                        chunk = data[:, 0].copy()
                        rms = float(np.sqrt(np.mean(np.square(chunk))))
                        now = time.monotonic()

                        # 1. Proteção de eco enquanto a Maeve fala pelas caixas de som
                        if self.is_speaking_fn():
                            self._last_speaking_end_ts = now
                            oww_buf = np.array([], dtype=np.float32)
                            if self._voice_barge_in and self._vad is not None:
                                prob = self._vad.predict_prob(chunk)
                                if prob >= 0.65:
                                    self._barge_in_hits += 1
                                    if self._barge_in_hits >= 5:  # ~160ms voz neural sustentada
                                        logger.info("✋ Barge-In neural detectado (prob=%.2f).", prob)
                                        self._barge_in_hits = 0
                                        self.on_interrupt()
                                        self._vad.reset()
                                        armed = True
                                        armed_ts = now
                                        speech_detected = False
                                        self.event_bus.emit_state(OrbState.LISTENING, subtitle="🎤 Ouvindo... pode falar")
                                else:
                                    self._barge_in_hits = 0
                            else:
                                self._barge_in_hits = 0
                            continue

                        # Cooldown pós-fala (550ms) para reverberação das caixas
                        if not armed and (now - self._last_speaking_end_ts) < 0.55:
                            oww_buf = np.array([], dtype=np.float32)
                            if self._oww_model is not None:
                                try:
                                    self._oww_model.reset()
                                except Exception:
                                    pass
                            if not self._manual_listen.is_set():
                                continue

                        # 2. Disparo manual (clique no Orbe / Ctrl+Shift+M) ou follow-up automático
                        if self._manual_listen.is_set() and not armed:
                            self._manual_listen.clear()
                            armed = True
                            armed_ts = now
                            speech_detected = False
                            oww_buf = np.array([], dtype=np.float32)
                            if self._vad is not None:
                                self._vad.reset()
                            self._play_listen_beep()
                            self.event_bus.emit_state(OrbState.LISTENING, subtitle=self._armed_subtitle)

                        # 3. Modo Conversa Contínua (Hands-Free): Silero VAD sempre ativo
                        if self._hands_free and not armed and not self.is_busy_fn() and self._vad is not None:
                            _prob, events = self._vad.process_frame(chunk)
                            for ev in events:
                                if ev == "speech_start":
                                    armed = True
                                    armed_ts = now
                                    speech_detected = True
                                    self.event_bus.emit_state(OrbState.LISTENING, subtitle="🎤 Ouvindo...")
                                elif isinstance(ev, tuple) and ev[0] == "speech_end":
                                    audio_pcm = ev[1]
                                    self.event_bus.emit_rms(0.0)
                                    self._dispatch_utterance(audio_pcm)
                            continue

                        # 4. Modo Wake Word (standby aguardando 'Maeve' via VAD+Whisper ou openWakeWord)
                        if not armed:
                            if not self._muted and self._use_maeve_whisper_wake and not self.is_busy_fn() and self._vad is not None:
                                _prob, events = self._vad.process_frame(chunk)
                                for ev in events:
                                    if isinstance(ev, tuple) and ev[0] == "speech_end":
                                        audio_pcm = ev[1]
                                        # Ignora cliques curtíssimos (<300ms) ou ruído longo demais (>42s)
                                        dur_s = len(audio_pcm) / float(SAMPLE_RATE)
                                        if 0.30 <= dur_s <= 42.0:
                                            self._dispatch_utterance(audio_pcm, require_wakeword=True)
                                continue

                            if not self._muted and self._oww_model is not None:
                                oww_buf = np.concatenate([oww_buf, chunk]) if oww_buf.size else chunk
                                while oww_buf.size >= OWW_FRAME_SAMPLES:
                                    frame = oww_buf[:OWW_FRAME_SAMPLES]
                                    oww_buf = oww_buf[OWW_FRAME_SAMPLES:]
                                    pcm_i16 = np.clip(frame * 32767.0, -32768, 32767).astype(np.int16)
                                    preds = self._oww_model.predict(pcm_i16)
                                    score = max(preds.values()) if preds else 0.0
                                    if score >= self.config.wakeword_threshold:
                                        logger.info("👂 Wake word detectado (score=%.2f).", score)
                                        try:
                                            self._oww_model.reset()
                                        except Exception:
                                            pass
                                        oww_buf = np.array([], dtype=np.float32)
                                        if self._vad is not None:
                                            self._vad.reset()
                                        armed = True
                                        armed_ts = now
                                        speech_detected = False
                                        self._play_listen_beep()
                                        self.event_bus.emit_state(OrbState.LISTENING, subtitle="🎤 Ouvindo... pode falar")
                                        break
                            continue

                        # 5. Em escuta armada: Silero VAD Neural segmenta início/fim da fala com pre-buffer
                        self.event_bus.emit_rms(min(1.0, rms * 6.0))
                        if self._vad is None:
                            armed = False
                            continue

                        _prob, events = self._vad.process_frame(chunk)
                        flushed = False
                        for ev in events:
                            if ev == "speech_start":
                                speech_detected = True
                            elif isinstance(ev, tuple) and ev[0] == "speech_end":
                                audio_pcm = ev[1]
                                armed = False
                                speech_detected = False
                                flushed = True
                                self.event_bus.emit_rms(0.0)
                                self._dispatch_utterance(audio_pcm)
                                break

                        if flushed:
                            continue

                        # Timeout caso ninguém fale após clicar no Orbe / wake word / pergunta de follow-up
                        if not speech_detected and (now - armed_ts) >= self._armed_timeout_sec:
                            armed = False
                            self._vad.reset()
                            self.event_bus.emit_rms(0.0)
                            self._play_close_chime()
                            self.event_bus.emit_state(OrbState.IDLE, subtitle="Pronta")
            except Exception as e:
                logger.error("Erro no loop de áudio: %s", e)
                self.event_bus.emit_state(OrbState.ERROR, subtitle="Erro no microfone")
                time.sleep(1.5)
