"""
TTSTaskManager — Pipeline de Streaming PCM em Tempo Real com Prefetch Ordenado.

Garante:
1. Streaming PCM bruto (24kHz mono int16 -> float32) direto para um único
   `sounddevice.OutputStream` por turno — primeira sílaba em ~250–400ms.
2. Entrada incremental de sentenças (`start_stream_turn` -> `enqueue_sentence` ->
   `finish_and_wait`) integrada ao streaming LLM -> `/ws/desktop`, com prefetch
   paralelo da próxima sentença (semáforo max 2) e reprodução estritamente ordenada.
3. Reprodução serializada protegida por `threading.Lock` — fisicamente impossível
   duas vozes tocarem uma por cima da outra.
4. Callbacks `on_audio_start` e `on_sentence_start` disparados no instante exato em
   que o áudio entra no speaker (sincronização visual HUD <-> voz).
5. `cancel_event` isolado por geração (`clear()` corta o áudio em <40ms).
"""
import asyncio
import logging
import queue
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

from desktop.events import StageEventBus
from desktop.tts import PCM_SAMPLE_RATE, TTSProvider, decode_mp3_to_pcm_int16

logger = logging.getLogger("TTSTaskManager")

# Itens enviados para a thread de reprodução PCM
_PLAY_SENTENCE_START = "sentence_start"
_PLAY_PCM = "pcm"
_PLAY_EOF = "eof"


def split_sentences_for_tts(text: str, min_chunk_chars: int = 25) -> List[str]:
    """Divide texto sanitizado em sentenças naturais agrupando fragmentos muito curtos."""
    clean = str(text or "").strip()
    if not clean:
        return []

    raw_parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", clean) if p.strip()]
    if not raw_parts:
        return [clean]

    merged: List[str] = []
    buf = ""
    for part in raw_parts:
        if not buf:
            buf = part
        elif len(buf) < min_chunk_chars:
            buf = f"{buf} {part}"
        else:
            merged.append(buf)
            buf = part
    if buf:
        merged.append(buf)
    return merged


class _StreamTurnSession:
    """
    Sessão de fala incremental para um único turno de voz.
    Recebe sentenças conforme o LLM gera, faz prefetch paralelo limitado e entrega
    os chunks PCM em ordem estrita para a thread única de áudio.
    """

    def __init__(
        self,
        manager: "TTSTaskManager",
        gen_id: int,
        provider: TTSProvider,
        cancel_event: threading.Event,
        on_audio_start: Optional[Callable[[float], None]] = None,
        on_sentence_start: Optional[Callable[[int, str], None]] = None,
    ):
        self._manager = manager
        self.gen_id = gen_id
        self.provider = provider
        self.cancel_event = cancel_event
        self.on_audio_start = on_audio_start
        self.on_sentence_start = on_sentence_start

        self._sem = asyncio.Semaphore(manager._max_parallel_synth)
        self._sentence_queues: Dict[int, asyncio.Queue[Optional[bytes]]] = {}
        self._sentence_meta: Dict[int, str] = {}
        self._sentence_ready = asyncio.Event()
        self._next_enqueued_seq = 0
        self._finished_enqueuing = False
        self._tasks: List[asyncio.Task] = []

        self._play_queue: "queue.Queue[Tuple[str, object]]" = queue.Queue(maxsize=96)
        self._audio_started = False
        self._first_audio_ts: Optional[float] = None
        self._had_audio = False
        self._player_thread: Optional[threading.Thread] = None
        self._dispatch_task: Optional[asyncio.Task] = None

    @property
    def first_audio_ts(self) -> Optional[float]:
        return self._first_audio_ts

    @property
    def had_audio(self) -> bool:
        return self._had_audio

    def _is_cancelled(self) -> bool:
        return self.cancel_event.is_set() or self.gen_id != self._manager._generation_id

    def _ensure_started(self) -> None:
        if self._player_thread is None:
            self._player_thread = threading.Thread(
                target=self._manager._playback_loop,
                args=(self._play_queue, self.cancel_event, self._handle_audio_start, self._handle_sentence_start),
                daemon=True,
                name=f"maeve-tts-play-{self.gen_id}",
            )
            self._player_thread.start()
        if self._dispatch_task is None:
            self._dispatch_task = asyncio.create_task(self._dispatch_loop())

    def _handle_audio_start(self) -> None:
        if not self._audio_started:
            self._audio_started = True
            self._had_audio = True
            self._first_audio_ts = time.perf_counter()
            if self.on_audio_start:
                try:
                    self.on_audio_start(self._first_audio_ts)
                except Exception as err:
                    logger.debug("Aviso no callback on_audio_start: %s", err)

    def _handle_sentence_start(self, seq: int, display_text: str) -> None:
        if self.on_sentence_start:
            try:
                self.on_sentence_start(seq, display_text)
            except Exception as err:
                logger.debug("Aviso no callback on_sentence_start: %s", err)

    def _put_play_item(self, kind: str, payload: object) -> bool:
        """Insere item na fila da thread de reprodução respeitando cancelamento."""
        while not self._is_cancelled():
            try:
                self._play_queue.put((kind, payload), timeout=0.04)
                return True
            except queue.Full:
                continue
        return False

    async def _put_play_item_async(self, kind: str, payload: object) -> bool:
        """Versão não-bloqueante para o loop asyncio."""
        while not self._is_cancelled():
            try:
                self._play_queue.put_nowait((kind, payload))
                return True
            except queue.Full:
                await asyncio.sleep(0.015)
        return False

    async def _synthesize_sentence_worker(
        self,
        seq: int,
        spoken_text: str,
        out_q: asyncio.Queue[Optional[bytes]],
    ) -> None:
        try:
            async with self._sem:
                if self._is_cancelled() or not spoken_text.strip():
                    return

                # Usa streaming PCM nativo quando disponível; fallback para MP3
                if hasattr(self.provider, "stream_pcm"):
                    async for chunk in self.provider.stream_pcm(spoken_text):
                        if self._is_cancelled():
                            return
                        if chunk:
                            await out_q.put(chunk)
                else:
                    mp3 = await self.provider.synthesize_mp3(spoken_text)
                    if self._is_cancelled() or not mp3:
                        return
                    pcm = await asyncio.to_thread(decode_mp3_to_pcm_int16, mp3, PCM_SAMPLE_RATE)
                    if pcm:
                        await out_q.put(pcm)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.warning("Aviso ao sintetizar sentença #%d: %s", seq, err)
        finally:
            await out_q.put(None)

    def enqueue_sentence(self, spoken_text: str, display_text: Optional[str] = None) -> None:
        """Agenda uma nova sentença para síntese imediata e reprodução ordenada."""
        if self._is_cancelled() or self._finished_enqueuing:
            return
        clean_spoken = str(spoken_text or "").strip()
        clean_display = str(display_text if display_text is not None else clean_spoken).strip()
        if not clean_spoken and not clean_display:
            return

        self._ensure_started()
        seq = self._next_enqueued_seq
        self._next_enqueued_seq += 1

        q: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
        self._sentence_queues[seq] = q
        self._sentence_meta[seq] = clean_display

        if clean_spoken:
            task = asyncio.create_task(self._synthesize_sentence_worker(seq, clean_spoken, q))
            self._tasks.append(task)
            self._manager._register_task(self.gen_id, task)
        else:
            q.put_nowait(None)

        self._sentence_ready.set()

    async def _dispatch_loop(self) -> None:
        """Consome as filas de sentenças estritamente em ordem (0, 1, 2...) e envia PCM para o player."""
        next_seq = 0
        try:
            while not self._is_cancelled():
                if next_seq not in self._sentence_queues:
                    if self._finished_enqueuing and next_seq >= self._next_enqueued_seq:
                        break
                    self._sentence_ready.clear()
                    await self._sentence_ready.wait()
                    continue

                q = self._sentence_queues.pop(next_seq)
                display_text = self._sentence_meta.pop(next_seq, "")
                sent_header = False
                carry = b""

                while not self._is_cancelled():
                    chunk = await q.get()
                    if chunk is None:
                        break
                    if not chunk:
                        continue
                    data = carry + chunk
                    if len(data) % 2 == 1:
                        carry = data[-1:]
                        data = data[:-1]
                    else:
                        carry = b""
                    if not data:
                        continue
                    if not sent_header:
                        sent_header = True
                        await self._put_play_item_async(_PLAY_SENTENCE_START, (next_seq, display_text))
                    await self._put_play_item_async(_PLAY_PCM, data)

                # Se a sentença não gerou áudio (ex.: só código/erro), ainda libera o texto no HUD
                if not sent_header and display_text and not self._is_cancelled():
                    self._handle_sentence_start(next_seq, display_text)

                next_seq += 1
        except asyncio.CancelledError:
            raise
        finally:
            try:
                self._play_queue.put_nowait((_PLAY_EOF, None))
            except queue.Full:
                self._put_play_item(_PLAY_EOF, None)

    def abort(self) -> None:
        self.cancel_event.set()
        self._finished_enqueuing = True
        self._sentence_ready.set()
        for t in list(self._tasks):
            if not t.done():
                t.cancel()
        if self._dispatch_task and not self._dispatch_task.done():
            self._dispatch_task.cancel()
        try:
            self._play_queue.put_nowait((_PLAY_EOF, None))
        except queue.Full:
            pass

    async def finish_and_wait(self) -> None:
        """Sinaliza que não chegarão mais sentenças e aguarda o fim da reprodução."""
        self._finished_enqueuing = True
        self._sentence_ready.set()
        try:
            if self._dispatch_task is not None:
                await self._dispatch_task
            if self._player_thread is not None:
                await asyncio.to_thread(self._player_thread.join)
        except asyncio.CancelledError:
            self.abort()
            raise
        finally:
            self._manager._finish_generation(self.gen_id, self.cancel_event, self._tasks)


class TTSTaskManager:
    """Gerenciador serializado de síntese streaming PCM e reprodução com cancelamento <40ms."""

    def __init__(self, event_bus: StageEventBus, chunk_ms: int = 40, max_parallel_synth: int = 2):
        self.event_bus = event_bus
        self.chunk_ms = chunk_ms
        self._max_parallel_synth = max_parallel_synth
        self._generation_id = 0
        self._active_cancel_event: Optional[threading.Event] = None
        self._active_session: Optional[_StreamTurnSession] = None
        self._playback_lock = threading.Lock()
        self._synthesis_tasks: List[asyncio.Task] = []
        self._speaking_flag = threading.Event()

    @property
    def is_speaking(self) -> bool:
        return self._speaking_flag.is_set()

    def _register_task(self, gen_id: int, task: asyncio.Task) -> None:
        if gen_id == self._generation_id:
            self._synthesis_tasks.append(task)

    def _finish_generation(
        self,
        gen_id: int,
        cancel_event: threading.Event,
        tasks: List[asyncio.Task],
    ) -> None:
        if gen_id == self._generation_id:
            cancel_event.set()
            self._speaking_flag.clear()
            self.event_bus.emit_rms(0.0)
            self._active_session = None
        for t in tasks:
            if not t.done():
                t.cancel()
        if gen_id == self._generation_id:
            self._synthesis_tasks.clear()

    def clear(self) -> None:
        """Aborta imediatamente o áudio atual e invalida qualquer síntese pendente."""
        self._generation_id += 1
        if self._active_cancel_event is not None:
            self._active_cancel_event.set()
        if self._active_session is not None:
            self._active_session.abort()
            self._active_session = None
        for t in list(self._synthesis_tasks):
            if not t.done():
                t.cancel()
        self._synthesis_tasks.clear()
        self._speaking_flag.clear()
        self.event_bus.emit_rms(0.0)

    def _playback_loop(
        self,
        play_queue: "queue.Queue[Tuple[str, object]]",
        cancel_event: threading.Event,
        on_audio_start: Callable[[], None],
        on_sentence_start: Callable[[int, str], None],
    ) -> None:
        """
        Thread única de saída PCM 24kHz. Abre o dispositivo WASAPI uma única vez ao
        receber o 1º chunk PCM do turno e encerra em <40ms em caso de barge-in.
        """
        import sounddevice as sd

        chunk_samples = max(240, int(PCM_SAMPLE_RATE * (self.chunk_ms / 1000.0)))
        pending_sentence: Optional[Tuple[int, str]] = None
        stream = None

        with self._playback_lock:
            try:
                while not cancel_event.is_set():
                    try:
                        kind, payload = play_queue.get(timeout=0.05)
                    except queue.Empty:
                        continue

                    if kind == _PLAY_EOF:
                        break

                    if kind == _PLAY_SENTENCE_START:
                        seq, display_text = payload  # type: ignore[misc]
                        pending_sentence = (int(seq), str(display_text))
                        continue

                    if kind == _PLAY_PCM:
                        raw_bytes = payload  # type: ignore[assignment]
                        if not raw_bytes or cancel_event.is_set():
                            continue

                        if stream is None:
                            stream = sd.OutputStream(
                                samplerate=PCM_SAMPLE_RATE,
                                channels=1,
                                dtype="float32",
                            )
                            stream.start()
                            on_audio_start()

                        if pending_sentence is not None:
                            seq, dtxt = pending_sentence
                            pending_sentence = None
                            on_sentence_start(seq, dtxt)

                        samples = np.frombuffer(raw_bytes, dtype="<i2").astype(np.float32) / 32768.0
                        for start in range(0, samples.size, chunk_samples):
                            if cancel_event.is_set():
                                break
                            block = samples[start:start + chunk_samples]
                            rms = float(np.sqrt(np.mean(np.square(block))))
                            self.event_bus.emit_rms(min(1.0, rms * 4.5))
                            stream.write(block.reshape(-1, 1))
            finally:
                if stream is not None:
                    try:
                        if cancel_event.is_set():
                            stream.abort()
                        else:
                            stream.stop()
                    except Exception:
                        pass
                    try:
                        stream.close()
                    except Exception:
                        pass
                self.event_bus.emit_rms(0.0)

    def start_stream_turn(
        self,
        provider: TTSProvider,
        on_audio_start: Optional[Callable[[float], None]] = None,
        on_sentence_start: Optional[Callable[[int, str], None]] = None,
    ) -> _StreamTurnSession:
        """
        Inicia uma sessão incremental de fala para um turno de streaming LLM -> TTS.
        Sempre cancela qualquer geração anterior antes de iniciar a nova.
        """
        self.clear()
        gen_id = self._generation_id
        cancel_event = threading.Event()
        self._active_cancel_event = cancel_event
        self._speaking_flag.set()

        session = _StreamTurnSession(
            manager=self,
            gen_id=gen_id,
            provider=provider,
            cancel_event=cancel_event,
            on_audio_start=on_audio_start,
            on_sentence_start=on_sentence_start,
        )
        self._active_session = session
        return session

    async def speak_text(
        self,
        text: str,
        provider: TTSProvider,
        on_audio_start: Optional[Callable[[float], None]] = None,
    ) -> None:
        """
        Sintetiza sentenças em streaming PCM com prefetch paralelo e reproduz estritamente em ordem.
        """
        sentences = split_sentences_for_tts(text)
        if not sentences:
            return

        session = self.start_stream_turn(provider=provider, on_audio_start=on_audio_start)
        for s in sentences:
            session.enqueue_sentence(s)
        await session.finish_and_wait()
