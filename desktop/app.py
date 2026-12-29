"""
Ponto de entrada do cliente local Maeve Desktop (Windows).

Arquitetura de conversação espelhada no `Open-LLM-VTuber`:
- Apenas UMA `_current_turn_task` ativa por vez com token monotônico `_turn_id`.
- `interrupt()` cancela imediatamente o TTS (`TTSTaskManager.clear()`), a task local
  e envia sinal `interrupt` ao backend via WebSocket.
- Pré-aquecimento do Faster-Whisper `large-v3-turbo` na RTX 3060 durante o boot.
"""
import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import threading
import time
from typing import Dict, List, Optional
import uuid

from desktop.audio_pipeline import FullDuplexAudioPipeline, list_input_devices
from desktop.config import DesktopConfig
from desktop.events import OrbState, StageEvent, StageEventBus
from desktop.orb_ui import ReactiveOrbWindow
from desktop.risk_gate import RiskTierGate
from desktop.stage_bridge import LocalStageBridge
from desktop.stt import FasterWhisperSTT
from desktop.tts import build_tts_provider
from desktop.tts_manager import TTSTaskManager, split_sentences_for_tts
from desktop.vision import capture_screen, capture_webcam, detect_vision_intent
from desktop.wakeword import parse_maeve_wake_phrase, response_expects_followup
from desktop.ws_client import MaeveDesktopWSClient

_LOG_FILE = Path(__file__).resolve().parent / "maeve_desktop.log"
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(_LOG_FILE, maxBytes=2_000_000, backupCount=2, encoding="utf-8"),
    ],
)
logger = logging.getLogger("MaeveDesktopApp")


class MaeveDesktopController:
    def __init__(self, config: DesktopConfig, enable_wakeword: bool = True):
        self.config = config
        self.enable_wakeword = enable_wakeword
        self.event_bus = StageEventBus()
        self.tts_provider = build_tts_provider(config)
        self.tts_manager = TTSTaskManager(self.event_bus)
        self.stt = FasterWhisperSTT(model_size=config.stt_model, language=config.stt_language)
        self.risk_gate = RiskTierGate()

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._pending_confirms: Dict[str, asyncio.Future] = {}
        self._current_turn_task: Optional[asyncio.Task] = None
        self._turn_id = 0
        self.stage_bridge: Optional[LocalStageBridge] = None
        self._stage_port_ready = threading.Event()
        self._stage_ws_port: int = 0
        self._quit_ui_cb: Optional[object] = None

        self.ws_client = MaeveDesktopWSClient(
            config=config,
            event_bus=self.event_bus,
            risk_gate=self.risk_gate,
            confirm_callback=self.request_user_confirmation,
        )
        self.audio = FullDuplexAudioPipeline(
            config=config,
            event_bus=self.event_bus,
            is_speaking_fn=lambda: self.tts_manager.is_speaking,
            is_busy_fn=self.is_busy,
            on_utterance=self.schedule_audio_utterance,
            on_interrupt=self.interrupt,
            enable_wakeword=enable_wakeword,
        )

    def is_busy(self) -> bool:
        return (
            self.tts_manager.is_speaking
            or (self._current_turn_task is not None and not self._current_turn_task.done())
        )

    def interrupt(self) -> None:
        """Cancela fala, task atual e geração no backend (padrão Open-LLM-VTuber)."""
        self._turn_id += 1
        self.tts_manager.clear()
        self.ws_client.cancel_pending_turns()
        if self._current_turn_task is not None and not self._current_turn_task.done():
            self._current_turn_task.cancel()
        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.ws_client.send_interrupt(), self._loop)
        self.event_bus.emit_state(OrbState.IDLE, subtitle="Interrompida")
        logger.info("⏹️ Turno interrompido (turn_id=%d).", self._turn_id)

    async def request_user_confirmation(self, prompt: str) -> bool:
        cid = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending_confirms[cid] = fut
        self.event_bus.publish(
            StageEvent(
                state=OrbState.CONFIRM_PENDING,
                confirm_id=cid,
                confirm_prompt=prompt,
            )
        )
        try:
            return bool(await fut)
        finally:
            self._pending_confirms.pop(cid, None)

    def resolve_confirmation(self, confirm_id: str, approved: bool) -> None:
        fut = self._pending_confirms.pop(confirm_id, None)
        if fut and not fut.done() and self._loop:
            self._loop.call_soon_threadsafe(fut.set_result, approved)

    async def _run_turn(
        self,
        turn_id: int,
        text: str,
        force_vision: Optional[str] = None,
        stt_ms: Optional[float] = None,
    ) -> None:
        image_b64: Optional[str] = None
        vision_mode = force_vision or detect_vision_intent(text)
        t_turn_start = time.perf_counter()
        t_first_sentence: Optional[float] = None
        t_first_audio: Optional[float] = None
        speech_session = None
        revealed_parts: List[str] = []
        text_shown = False

        def _on_audio_start(ts: float) -> None:
            nonlocal t_first_audio
            if t_first_audio is None:
                t_first_audio = ts

        def _on_sentence_start(_seq: int, display_delta: str) -> None:
            nonlocal text_shown
            if turn_id != self._turn_id:
                return
            if display_delta:
                revealed_parts.append(display_delta)
                text_shown = True
                self.event_bus.publish(
                    StageEvent(
                        state=OrbState.SPEAKING,
                        subtitle="Maeve",
                        text="\n".join(revealed_parts) if len(revealed_parts) > 1 else revealed_parts[0],
                    )
                )

        def _on_ws_sentence(msg: Dict) -> None:
            nonlocal t_first_sentence, speech_session
            if turn_id != self._turn_id:
                return
            spoken = str(msg.get("spoken_text") or "").strip()
            display_delta = str(msg.get("display_delta") or spoken).strip()
            if not spoken and not display_delta:
                return
            if t_first_sentence is None:
                t_first_sentence = time.perf_counter()
            if speech_session is None:
                speech_session = self.tts_manager.start_stream_turn(
                    provider=self.tts_provider,
                    on_audio_start=_on_audio_start,
                    on_sentence_start=_on_sentence_start,
                )
            speech_session.enqueue_sentence(spoken, display_text=display_delta)

        try:
            if vision_mode == "screen":
                self.event_bus.emit_state(OrbState.VISION_CAPTURE, subtitle="📸 Capturando tela...")
                image_b64, thumb = await asyncio.to_thread(capture_screen)
                if turn_id != self._turn_id:
                    return
                logger.info("📸 Visão de tela capturada (%d KB base64).", len(image_b64) // 1024)
                self.event_bus.publish(StageEvent(subtitle="Tela capturada", vision_thumbnail_bytes=thumb))
            elif vision_mode == "webcam":
                self.event_bus.emit_state(OrbState.VISION_CAPTURE, subtitle="📷 Capturando webcam...")
                image_b64, thumb = await asyncio.to_thread(capture_webcam, self.config.webcam_index)
                if turn_id != self._turn_id:
                    return
                logger.info("📷 Visão de webcam capturada (%d KB base64).", len(image_b64) // 1024)
                self.event_bus.publish(StageEvent(subtitle="Webcam capturada", vision_thumbnail_bytes=thumb))

            self.event_bus.emit_state(OrbState.THINKING, subtitle="🤔 Pensando...")
            t_llm_start = time.perf_counter()
            resp = await self.ws_client.send_voice_turn(
                text=text,
                image_base64=image_b64,
                on_sentence=_on_ws_sentence,
            )
            t_llm_end = time.perf_counter()

            if turn_id != self._turn_id:
                if speech_session is not None:
                    speech_session.abort()
                return

            if resp.get("error"):
                if speech_session is not None:
                    speech_session.abort()
                err_txt = str(resp["error"])
                self.event_bus.publish(StageEvent(state=OrbState.ERROR, subtitle="Erro", text=err_txt))
                return

            display_text = str(resp.get("display_text") or "")
            spoken_text = str(resp.get("spoken_text") or display_text)

            if speech_session is not None:
                await speech_session.finish_and_wait()
                if turn_id == self._turn_id and display_text:
                    # Garante formatação final completa no card (mesmo se alguma sentença falhou no TTS)
                    self.event_bus.publish(
                        StageEvent(state=OrbState.IDLE, subtitle="Pronta", text=display_text)
                    )
                    text_shown = True
            else:
                # Fallback não-streaming: revela texto sincronizado com o 1º chunk PCM
                t_first_sentence = t_llm_end

                def _reveal_full_on_audio(ts: float) -> None:
                    nonlocal text_shown
                    _on_audio_start(ts)
                    if turn_id == self._turn_id and not text_shown:
                        text_shown = True
                        self.event_bus.publish(
                            StageEvent(state=OrbState.SPEAKING, subtitle="Maeve", text=display_text)
                        )

                sentences = split_sentences_for_tts(spoken_text)
                if sentences:
                    speech_session = self.tts_manager.start_stream_turn(
                        provider=self.tts_provider,
                        on_audio_start=_reveal_full_on_audio,
                    )
                    for s in sentences:
                        speech_session.enqueue_sentence(s)
                    await speech_session.finish_and_wait()

                if turn_id == self._turn_id:
                    if not text_shown and display_text:
                        self.event_bus.publish(
                            StageEvent(state=OrbState.IDLE, subtitle="Pronta", text=display_text)
                        )
                    else:
                        self.event_bus.emit_state(OrbState.IDLE, subtitle="Pronta")

            if turn_id == self._turn_id:
                llm_first_ms = int(((t_first_sentence or t_llm_end) - t_llm_start) * 1000)
                llm_total_ms = int((t_llm_end - t_llm_start) * 1000)
                tts_ttfa_ms = (
                    int((t_first_audio - t_first_sentence) * 1000)
                    if (t_first_audio is not None and t_first_sentence is not None)
                    else -1
                )
                total_to_voice_ms = (
                    int((t_first_audio - t_turn_start) * 1000 + (stt_ms or 0.0))
                    if t_first_audio is not None
                    else -1
                )
                logger.info(
                    "⏱️ Turno #%d | stt=%dms | llm_first=%dms | llm_total=%dms | tts_ttfa=%dms | total_to_voice=%dms",
                    turn_id,
                    int(stt_ms) if stt_ms is not None else 0,
                    llm_first_ms,
                    llm_total_ms,
                    tts_ttfa_ms,
                    total_to_voice_ms,
                )

                # Follow-up automático: se a Maeve terminou com uma pergunta, reabre o mic
                # após o cooldown de eco (550ms) para o Erik responder sem chamar "Maeve" de novo.
                if (
                    not self.audio.hands_free_mode
                    and not self.audio.wakeword_muted
                    and response_expects_followup(display_text)
                ):
                    await asyncio.sleep(0.55)
                    if turn_id == self._turn_id and not self.tts_manager.is_speaking:
                        logger.info("💬 Pergunta detectada na resposta — reabrindo microfone para follow-up.")
                        self.audio.arm_followup_listen(
                            subtitle="🎤 Aguardando sua resposta...",
                            timeout_sec=8.5,
                        )
        except asyncio.CancelledError:
            if speech_session is not None:
                speech_session.abort()
            logger.debug("Turno #%d cancelado.", turn_id)
            raise

    async def process_turn(
        self,
        text: str,
        force_vision: Optional[str] = None,
    ) -> None:
        self.tts_manager.clear()
        self._turn_id += 1
        my_turn = self._turn_id
        await self._run_turn(my_turn, text, force_vision=force_vision)

    def _start_turn_task(self, text: str, force_vision: Optional[str] = None) -> None:
        self.tts_manager.clear()
        self.ws_client.cancel_pending_turns()
        if self._current_turn_task is not None and not self._current_turn_task.done():
            self._current_turn_task.cancel()
        self._turn_id += 1
        my_turn = self._turn_id
        self._current_turn_task = asyncio.create_task(
            self._run_turn(my_turn, text, force_vision=force_vision)
        )

    async def schedule_audio_utterance(self, audio_pcm, require_wakeword: bool = False) -> None:
        if require_wakeword:
            # Escuta passiva em background: não interrompe turno ativo nem pisca a UI
            if self.is_busy():
                return
            t_stt_start = time.perf_counter()
            try:
                transcript = await self.stt.transcribe(audio_pcm)
            except Exception as e:
                logger.debug("Aviso STT em modo wake word passivo: %s", e)
                return
            stt_ms = (time.perf_counter() - t_stt_start) * 1000.0
            if not transcript:
                return
            matched, remainder = parse_maeve_wake_phrase(transcript)
            if not matched:
                logger.info("🔇 Ignorado (sem wake word 'Maeve'): %s", transcript)
                return
            if not remainder:
                logger.info("👂 Wake word 'Maeve' detectado (two-shot, stt=%dms) — aguardando comando.", int(stt_ms))
                self.audio.arm_followup_listen(subtitle="🎤 Sim? Pode falar...", timeout_sec=7.0)
                return

            logger.info("👂 Wake word 'Maeve' (one-shot, stt=%dms): %s", int(stt_ms), remainder)
            self.audio.play_ack_chime()
            self.tts_manager.clear()
            self.ws_client.cancel_pending_turns()
            if self._current_turn_task is not None and not self._current_turn_task.done():
                self._current_turn_task.cancel()
            self._turn_id += 1
            my_turn = self._turn_id
            self.event_bus.publish(
                StageEvent(state=OrbState.THINKING, subtitle="Você disse:", text=remainder)
            )
            self._current_turn_task = asyncio.create_task(
                self._run_turn(my_turn, remainder, stt_ms=stt_ms)
            )
            return

        # Modo armado (clique no Orbe, Ctrl+Shift+M, two-shot ou Hands-Free)
        self.tts_manager.clear()
        self.ws_client.cancel_pending_turns()
        if self._current_turn_task is not None and not self._current_turn_task.done():
            self._current_turn_task.cancel()
        self._turn_id += 1
        my_turn = self._turn_id

        self.event_bus.emit_state(OrbState.THINKING, subtitle="🧠 Transcrevendo...")
        t_stt_start = time.perf_counter()
        try:
            transcript = await self.stt.transcribe(audio_pcm)
        except Exception as e:
            logger.error("Erro no STT: %s", e)
            self.event_bus.publish(
                StageEvent(state=OrbState.ERROR, subtitle="Erro na transcrição", text=str(e))
            )
            return
        stt_ms = (time.perf_counter() - t_stt_start) * 1000.0

        if my_turn != self._turn_id:
            return
        if not transcript:
            self.event_bus.emit_state(OrbState.IDLE, subtitle="Pronta")
            return

        logger.info("🗣️ Erik: %s (stt=%dms)", transcript, int(stt_ms))
        self.event_bus.publish(
            StageEvent(state=OrbState.THINKING, subtitle="Você disse:", text=transcript)
        )
        self._current_turn_task = asyncio.create_task(
            self._run_turn(my_turn, transcript, stt_ms=stt_ms)
        )

    def submit_vision_capture(self, mode: str) -> None:
        if not self._loop:
            return
        prompt = (
            "O que está aparecendo na minha tela agora?"
            if mode == "screen"
            else "O que você está vendo na webcam agora?"
        )
        self._loop.call_soon_threadsafe(self._start_turn_task, prompt, mode)

    def submit_text_prompt(self, text: str) -> None:
        clean = str(text or "").strip()
        if not clean or not self._loop:
            return
        self.event_bus.publish(
            StageEvent(state=OrbState.THINKING, subtitle="Você escreveu:", text=clean)
        )
        self._loop.call_soon_threadsafe(self._start_turn_task, clean, None)

    def _build_stage_bridge(self, port: int = 0) -> LocalStageBridge:
        return LocalStageBridge(
            event_bus=self.event_bus,
            action_handlers={
                "orb_click": self.audio.trigger_listen_or_barge_in,
                "interrupt": self.interrupt,
                "capture_screen": lambda: self.submit_vision_capture("screen"),
                "capture_webcam": lambda: self.submit_vision_capture("webcam"),
                "toggle_mute": lambda: self.audio.set_muted(not self.audio.wakeword_muted),
                "toggle_hands_free": lambda: self.audio.set_hands_free(not self.audio.hands_free_mode),
                "toggle_voice_barge_in": lambda: self.audio.set_voice_barge_in(not self.audio.voice_barge_in),
                "select_input_device": self.audio.set_input_device,
                "confirm_decision": self.resolve_confirmation,
                "submit_text": self.submit_text_prompt,
                "quit": self._request_quit_from_stage,
            },
            get_initial_state=lambda: {
                "hands_free": self.audio.hands_free_mode,
                "voice_barge_in": self.audio.voice_barge_in,
                "muted": self.audio.wakeword_muted,
                "input_devices": list_input_devices(),
                "current_input_device": self.audio.input_device,
            },
            port=port,
        )

    def _request_quit_from_stage(self) -> None:
        self.stop()
        if callable(self._quit_ui_cb):
            try:
                self._quit_ui_cb()
            except Exception:
                pass

    def start_background_loop(
        self,
        start_mic: bool = True,
        enable_stage_bridge: bool = False,
        stage_port: int = 0,
    ) -> int:
        async def _boot():
            if enable_stage_bridge:
                self.stage_bridge = self._build_stage_bridge(port=stage_port)
                self._stage_ws_port = await self.stage_bridge.start()
                self._stage_port_ready.set()
            ws_task = asyncio.create_task(self.ws_client.run_forever())
            self.event_bus.emit_state(OrbState.THINKING, subtitle="Carregando Whisper GPU...")
            tts_warmup = getattr(self.tts_provider, "warmup", None)
            warmup_coros = [self.stt.warmup()]
            if callable(tts_warmup):
                warmup_coros.append(tts_warmup())
            results = await asyncio.gather(*warmup_coros, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    logger.warning("Aviso no warmup de boot: %s", res)
            if start_mic:
                self.audio.start(asyncio.get_running_loop())
            self.event_bus.emit_state(OrbState.IDLE, subtitle="Conectada • Pronta")
            await ws_task

        def _runner():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(_boot())

        threading.Thread(target=_runner, daemon=True).start()
        if enable_stage_bridge:
            self._stage_port_ready.wait(timeout=5.0)
        return self._stage_ws_port

    def run_headless_stage(self, stage_port: int = 8765) -> None:
        """
        Executa somente o motor Python (VAD + Whisper GPU + TTS PCM + /ws/desktop + LocalStageBridge)
        sem abrir janela própria — modo utilizado como sidecar pelo app nativo Tauri v2 (`Maeve.exe`).
        """
        stop_evt = threading.Event()
        hotkey_stop = threading.Event()

        def _start_hotkey():
            if os.name != "nt":
                return
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            if not user32.RegisterHotKey(None, 103, 0x0002 | 0x0004, 0x4D):  # Ctrl+Shift+M
                return
            try:
                msg = wintypes.MSG()
                while not hotkey_stop.is_set():
                    if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == 0x0312 and msg.wParam == 103:
                            self.audio.trigger_listen_or_barge_in()
                    else:
                        time.sleep(0.05)
            finally:
                user32.UnregisterHotKey(None, 103)

        self._quit_ui_cb = stop_evt.set
        port = self.start_background_loop(
            start_mic=True,
            enable_stage_bridge=True,
            stage_port=stage_port,
        )
        threading.Thread(target=_start_hotkey, daemon=True, name="maeve-headless-hotkey").start()
        logger.info("🧠 Motor Maeve Headless pronto para Tauri v2 em ws://127.0.0.1:%d", port)
        try:
            while not stop_evt.is_set():
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
        finally:
            hotkey_stop.set()
            self.stop()

    def stop(self) -> None:
        self.audio.stop()
        self.interrupt()
        self.ws_client.stop()


async def _run_single_text(controller: MaeveDesktopController, message: str) -> None:
    task = asyncio.create_task(controller.ws_client.run_forever())
    for _ in range(40):
        if controller.ws_client.is_connected:
            break
        await asyncio.sleep(0.25)
    if not controller.ws_client.is_connected:
        print("❌ Não foi possível conectar ao /ws/desktop do servidor.")
        controller.ws_client.stop()
        task.cancel()
        return

    await controller.process_turn(message)
    controller.ws_client.stop()
    task.cancel()


def main() -> None:
    parser = argparse.ArgumentParser(description="Maeve Desktop Client (Windows)")
    parser.add_argument("--no-wakeword", action="store_true", help="Desativa wake word e usa apenas Push-to-Talk.")
    parser.add_argument("--text", type=str, default=None, help="Envia uma mensagem de texto única sem abrir o Orbe/microfone.")
    parser.add_argument(
        "--stage",
        choices=["web", "orb", "headless"],
        default=os.getenv("MAEVE_STAGE_UI", "web").strip().lower(),
        help="Interface visual: 'web' (pywebview), 'orb' (tkinter) ou 'headless' (motor para Tauri v2).",
    )
    parser.add_argument(
        "--stage-port",
        type=int,
        default=int(os.getenv("MAEVE_STAGE_PORT", "8765")),
        help="Porta loopback do LocalStageBridge no modo --stage headless (padrão: 8765).",
    )
    args = parser.parse_args()

    config = DesktopConfig.from_env()
    controller = MaeveDesktopController(config=config, enable_wakeword=not args.no_wakeword)

    if args.text:
        asyncio.run(_run_single_text(controller, args.text))
        return

    # Evita abrir duas instâncias simultâneas do Stage ao clicar no atalho do Windows
    _singleton_handle = None
    if os.name == "nt":
        try:
            import ctypes

            _singleton_handle = ctypes.windll.kernel32.CreateMutexW(
                None, False, "Local\\MaeveDesktopClientSingleton"
            )
            if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                logger.info("ℹ️ Maeve Desktop já está em execução — encerrando instância duplicada.")
                return
        except Exception:
            pass

    if args.stage == "headless":
        controller.run_headless_stage(stage_port=args.stage_port)
        return

    use_web_stage = args.stage == "web"
    if use_web_stage:
        try:
            from desktop.webview_stage import WebViewStageWindow
            import webview  # noqa: F401
        except Exception as err:
            logger.warning("WebView2 Stage indisponível (%s) — usando fallback Orbe tkinter.", err)
            use_web_stage = False

    if use_web_stage:
        ws_port = controller.start_background_loop(start_mic=True, enable_stage_bridge=True)
        stage_win = WebViewStageWindow(
            ws_port=ws_port,
            on_hotkey=controller.audio.trigger_listen_or_barge_in,
            on_quit=controller.stop,
        )
        controller._quit_ui_cb = stage_win.close
        stage_win.run()
        return

    controller.start_background_loop(start_mic=True)

    window = ReactiveOrbWindow(
        event_bus=controller.event_bus,
        on_orb_click=controller.audio.trigger_listen_or_barge_in,
        on_interrupt=controller.interrupt,
        on_capture_screen=lambda: controller.submit_vision_capture("screen"),
        on_capture_webcam=lambda: controller.submit_vision_capture("webcam"),
        on_toggle_mute=lambda: (
            controller.audio.set_muted(not controller.audio.wakeword_muted) or controller.audio.wakeword_muted
        ),
        on_toggle_hands_free=lambda: (
            controller.audio.set_hands_free(not controller.audio.hands_free_mode)
            or controller.audio.hands_free_mode
        ),
        on_toggle_voice_barge_in=lambda: (
            controller.audio.set_voice_barge_in(not controller.audio.voice_barge_in)
            or controller.audio.voice_barge_in
        ),
        input_devices=list_input_devices(),
        initial_input_device=config.input_device,
        initial_hands_free=config.hands_free_mode,
        initial_voice_barge_in=config.voice_barge_in,
        on_select_input_device=controller.audio.set_input_device,
        on_confirm_decision=controller.resolve_confirmation,
        on_quit=controller.stop,
    )
    window.run()


if __name__ == "__main__":
    main()
