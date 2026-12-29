"""
Silero Neural VAD v6 (ONNX) — Port da arquitetura do `Open-LLM-VTuber/vad/silero.py`.

Usa o asset `silero_vad_v6.onnx` já embutido no `faster-whisper` (zero PyTorch extra).
Opera em frames nativos de 512 amostras (32ms @ 16kHz) com:
- Máquina de estados `IDLE -> ACTIVE -> INACTIVE -> IDLE`
- Histerese (Schmitt Trigger): limiar mais rígido para iniciar fala e mais tolerante para manter
- Endpointing adaptativo: janela ágil (~770ms) para wake word curta ('Maeve') e pausa natural
  longa (~1.4s, configurável via `MAEVE_VAD_SILENCE_MS`) para frases completas sem cortes
- `pre_buffer` circular de 20 frames (640ms) para nunca cortar a primeira sílaba da fala.
"""
from collections import deque
from dataclasses import dataclass
from enum import Enum
import logging
import os
from typing import List, Optional, Tuple, Union

import numpy as np

logger = logging.getLogger("SileroVAD")

VADEvent = Union[str, Tuple[str, np.ndarray]]


class VADState(Enum):
    IDLE = 1
    ACTIVE = 2
    INACTIVE = 3


@dataclass
class SileroVADConfig:
    sample_rate: int = 16000
    window_size_samples: int = 512  # 32ms @ 16kHz
    context_size_samples: int = 64
    prob_threshold: float = 0.36
    db_threshold: float = 34.0
    # Histerese (Schmitt Trigger): mantém fala ativa mesmo em sílabas finais mais baixas
    sustain_prob_threshold: float = 0.25
    sustain_db_threshold: float = 28.0
    required_hits: int = 2  # ~64ms para iniciar fala (captura wake word curta 'Maeve')
    # Pausa curta para wake word / acks ('Maeve', 'Sim') -> ~768ms total (2 x 12 x 32ms)
    short_required_misses: int = 12
    # Limiar de frames ativos acima do qual a fala é tratada como frase completa (~0.83s)
    long_speech_threshold_frames: int = 26
    # Pausa natural para frases longas -> ~1408ms total (2 x 22 x 32ms)
    required_misses: int = 22
    smoothing_window: int = 3
    pre_buffer_frames: int = 20  # 640ms de pré-áudio
    min_speech_frames: int = 4  # ~128ms após ataque (~250ms totais — não descarta 'Maeve' / 'Sim')
    max_speech_frames: int = 1250  # ~40s teto para frases longas sem corte

    @classmethod
    def from_silence_ms(cls, silence_ms: int) -> "SileroVADConfig":
        """Calcula `required_misses` a partir do orçamento total de silêncio em ms."""
        ms = max(650, min(4000, int(silence_ms)))
        frame_ms = (cls.window_size_samples / float(cls.sample_rate)) * 1000.0  # 32ms
        misses_per_stage = max(10, int(round((ms / 2.0) / frame_ms)))
        short_misses = min(misses_per_stage, 12)
        return cls(
            required_misses=misses_per_stage,
            short_required_misses=short_misses,
        )


class SileroVADStateMachine:
    """Máquina de estados com histerese, endpointing adaptativo e pre-buffer circular."""

    def __init__(self, config: SileroVADConfig):
        self.config = config
        self.state = VADState.IDLE
        self.prob_window: deque[float] = deque(maxlen=config.smoothing_window)
        self.db_window: deque[float] = deque(maxlen=config.smoothing_window)
        self.pre_buffer: deque[np.ndarray] = deque(maxlen=config.pre_buffer_frames)
        self.frames: List[np.ndarray] = []
        self.hit_count = 0
        self.miss_count = 0
        self.active_frames = 0

    @staticmethod
    def calculate_db(chunk_float: np.ndarray) -> float:
        int_chunk = chunk_float * 32767.0
        rms = float(np.sqrt(np.mean(np.square(int_chunk))))
        return float(20.0 * np.log10(rms + 1e-7)) if rms > 0 else -100.0

    def _current_required_misses(self) -> int:
        """Usa pausa mais curta para wake word/acks e pausa natural mais longa para frases completas."""
        if self.active_frames >= self.config.long_speech_threshold_frames:
            return self.config.required_misses
        return self.config.short_required_misses

    def reset(self, keep_pre_buffer: bool = False) -> None:
        self.state = VADState.IDLE
        self.prob_window.clear()
        self.db_window.clear()
        self.frames.clear()
        self.hit_count = 0
        self.miss_count = 0
        self.active_frames = 0
        if not keep_pre_buffer:
            self.pre_buffer.clear()

    def process(self, speech_prob: float, chunk_512: np.ndarray) -> List[VADEvent]:
        events: List[VADEvent] = []
        db = self.calculate_db(chunk_512)
        self.prob_window.append(float(speech_prob))
        self.db_window.append(db)

        smoothed_prob = float(np.mean(self.prob_window))
        smoothed_db = float(np.mean(self.db_window))

        if self.state == VADState.IDLE:
            is_speech = (
                smoothed_prob >= self.config.prob_threshold
                and smoothed_db >= self.config.db_threshold
            )
            self.pre_buffer.append(chunk_512.copy())
            if is_speech:
                self.hit_count += 1
                if self.hit_count >= self.config.required_hits:
                    self.state = VADState.ACTIVE
                    self.hit_count = 0
                    self.miss_count = 0
                    self.frames = list(self.pre_buffer)
                    self.active_frames = 1
                    events.append("speech_start")
            else:
                self.hit_count = 0
            return events

        # Em ACTIVE ou INACTIVE: aplica histerese mais suave e acumula frames
        is_speech = (
            smoothed_prob >= self.config.sustain_prob_threshold
            and smoothed_db >= self.config.sustain_db_threshold
        )
        self.frames.append(chunk_512.copy())
        req_misses = self._current_required_misses()

        if self.state == VADState.ACTIVE:
            if is_speech:
                self.miss_count = 0
                self.active_frames += 1
            else:
                self.miss_count += 1
                if self.miss_count >= req_misses:
                    self.state = VADState.INACTIVE
                    self.miss_count = 0
                    self.hit_count = 0
        elif self.state == VADState.INACTIVE:
            if is_speech:
                self.hit_count += 1
                self.active_frames += 1
                if self.hit_count >= self.config.required_hits:
                    self.state = VADState.ACTIVE
                    self.hit_count = 0
                    self.miss_count = 0
            else:
                self.hit_count = 0
                self.miss_count += 1
                if self.miss_count >= req_misses:
                    events.extend(self._flush_utterance())
                    return events

        if len(self.frames) >= self.config.max_speech_frames:
            events.extend(self._flush_utterance())

        return events

    def _flush_utterance(self) -> List[VADEvent]:
        events: List[VADEvent] = []
        if self.active_frames >= self.config.min_speech_frames and self.frames:
            audio = np.concatenate(self.frames, axis=0).astype(np.float32)
            events.append(("speech_end", audio))
        self.reset(keep_pre_buffer=False)
        return events


class SileroVADEngine:
    """Engine streaming ONNX para `silero_vad_v6.onnx` (embutido no faster-whisper)."""

    def __init__(self, config: Optional[SileroVADConfig] = None):
        import faster_whisper.vad as fw_vad
        import onnxruntime as ort

        self.config = config or SileroVADConfig()
        model_path = os.path.join(os.path.dirname(fw_vad.__file__), "assets", "silero_vad_v6.onnx")
        if not os.path.exists(model_path):
            raise FileNotFoundError(f"Asset Silero VAD v6 não encontrado em: {model_path}")

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.log_severity_level = 4

        self.session = ort.InferenceSession(
            model_path,
            providers=["CPUExecutionProvider"],
            sess_options=opts,
        )
        self.state_machine = SileroVADStateMachine(self.config)
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, self.config.context_size_samples), dtype=np.float32)
        logger.info(
            "✅ Silero VAD v6 (ONNX) inicializado (512 samples / 32ms | pausa curta=%dms | pausa frase=%dms).",
            self.config.short_required_misses * 2 * 32,
            self.config.required_misses * 2 * 32,
        )

    def reset(self) -> None:
        self._h.fill(0.0)
        self._c.fill(0.0)
        self._context.fill(0.0)
        self.state_machine.reset(keep_pre_buffer=False)

    def predict_prob(self, chunk_512: np.ndarray) -> float:
        """Retorna probabilidade neural de voz humana [0.0 .. 1.0] para um frame de 512 amostras."""
        audio_f32 = np.asarray(chunk_512, dtype=np.float32).reshape(1, self.config.window_size_samples)
        inp = np.concatenate([self._context, audio_f32], axis=1)  # (1, 576)
        prob_out, h_out, c_out = self.session.run(
            None,
            {"input": inp, "h": self._h, "c": self._c},
        )
        self._h = h_out
        self._c = c_out
        self._context = audio_f32[:, -self.config.context_size_samples:]
        return float(np.squeeze(prob_out))

    def process_frame(self, chunk_512: np.ndarray) -> Tuple[float, List[VADEvent]]:
        prob = self.predict_prob(chunk_512)
        events = self.state_machine.process(prob, chunk_512)
        return prob, events
