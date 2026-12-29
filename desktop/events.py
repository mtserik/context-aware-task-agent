"""Barramento de eventos desacoplado entre o motor de voz/WS e a camada visual (Orbe ou futuro avatar AIRI)."""
from dataclasses import dataclass
from enum import Enum
import queue
from typing import Callable, List, Optional


class OrbState(str, Enum):
    OFFLINE = "offline"
    IDLE = "idle"
    LISTENING = "listening"
    VISION_CAPTURE = "vision_capture"
    THINKING = "thinking"
    SPEAKING = "speaking"
    CONFIRM_PENDING = "confirm_pending"
    ERROR = "error"


@dataclass
class StageEvent:
    state: Optional[OrbState] = None
    rms: Optional[float] = None
    text: Optional[str] = None
    subtitle: Optional[str] = None
    vision_thumbnail_bytes: Optional[bytes] = None
    clear_thumbnail: bool = False
    confirm_id: Optional[str] = None
    confirm_prompt: Optional[str] = None


class StageEventBus:
    """Fila thread-safe + pub/sub leve para desacoplar o motor da interface gráfica."""

    def __init__(self, maxsize: int = 256):
        self._queue: "queue.Queue[StageEvent]" = queue.Queue(maxsize=maxsize)
        self._listeners: List[Callable[[StageEvent], None]] = []

    def subscribe(self, callback: Callable[[StageEvent], None]) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def publish(self, event: StageEvent) -> None:
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            # Descarta evento mais antigo se a UI estiver temporariamente ocupada (ex.: frames de RMS)
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(event)
            except Exception:
                pass
        for cb in list(self._listeners):
            try:
                cb(event)
            except Exception:
                pass

    def emit_state(self, state: OrbState, subtitle: Optional[str] = None, text: Optional[str] = None) -> None:
        self.publish(StageEvent(state=state, subtitle=subtitle, text=text))

    def emit_rms(self, rms: float) -> None:
        self.publish(StageEvent(rms=max(0.0, min(1.0, float(rms)))))

    def drain(self) -> List[StageEvent]:
        events: List[StageEvent] = []
        while True:
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return events
