"""
Stage Visual Minimalista — Orbe Flutuante Reativo (`tkinter` always-on-top).

Desacoplado do motor via `StageEventBus` para permitir substituir no futuro por
um Stage Electron/Tauri com avatar Live2D/VRM estilo AIRI sem alterar o backend.
"""
from io import BytesIO
import math
import sys
import threading
import time
import tkinter as tk
from typing import Callable, Optional

from desktop.events import OrbState, StageEvent, StageEventBus

TRANS_KEY = "#010203"

STATE_COLORS = {
    OrbState.OFFLINE: ("#475569", "#1e293b"),
    OrbState.IDLE: ("#14b8a6", "#0f766e"),
    OrbState.LISTENING: ("#10b981", "#047857"),
    OrbState.VISION_CAPTURE: ("#f59e0b", "#b45309"),
    OrbState.THINKING: ("#8b5cf6", "#5b21b6"),
    OrbState.SPEAKING: ("#06b6d4", "#0e7490"),
    OrbState.CONFIRM_PENDING: ("#f97316", "#c2410c"),
    OrbState.ERROR: ("#ef4444", "#991b1b"),
}


class ReactiveOrbWindow:
    def __init__(
        self,
        event_bus: StageEventBus,
        on_orb_click: Callable[[], None],
        on_interrupt: Callable[[], None],
        on_capture_screen: Callable[[], None],
        on_capture_webcam: Callable[[], None],
        on_toggle_mute: Callable[[], bool],
        on_toggle_hands_free: Callable[[], bool],
        on_toggle_voice_barge_in: Callable[[], bool],
        input_devices: list,
        initial_input_device: Optional[int],
        initial_hands_free: bool,
        initial_voice_barge_in: bool,
        on_select_input_device: Callable[[Optional[int]], None],
        on_confirm_decision: Callable[[str, bool], None],
        on_quit: Callable[[], None],
    ):
        self.event_bus = event_bus
        self.on_orb_click = on_orb_click
        self.on_interrupt = on_interrupt
        self.on_capture_screen = on_capture_screen
        self.on_capture_webcam = on_capture_webcam
        self.on_toggle_mute = on_toggle_mute
        self.on_toggle_hands_free = on_toggle_hands_free
        self.on_toggle_voice_barge_in = on_toggle_voice_barge_in
        self.on_select_input_device = on_select_input_device
        self.on_confirm_decision = on_confirm_decision
        self.on_quit = on_quit

        self.root = tk.Tk()
        self.root.title("Maeve Desktop")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=TRANS_KEY)
        if sys.platform == "win32":
            self.root.attributes("-transparentcolor", TRANS_KEY)

        self.orb_size = 116
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        self.root.geometry(f"{self.orb_size}x{self.orb_size}+{sw - 160}+{sh - 190}")

        self.canvas = tk.Canvas(
            self.root,
            width=self.orb_size,
            height=self.orb_size,
            bg=TRANS_KEY,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack()

        self._state = OrbState.OFFLINE
        self._rms = 0.0
        self._target_rms = 0.0
        self._phase = 0.0
        self._drag_start = None
        self._dragged = False
        self._card_drag_start = None
        self._card_manual_pos: Optional[tuple[int, int]] = None
        self._card_pinned = False
        self._mouse_over_card = False
        self._hide_after_id: Optional[str] = None
        self._active_confirm_id: Optional[str] = None
        self._thumb_photo = None
        self._current_text = ""

        # Mini-card HUD arrastável com scroll e limites seguros de tela
        self.card = tk.Toplevel(self.root)
        self.card.overrideredirect(True)
        self.card.attributes("-topmost", True)
        self.card.configure(bg="#0f172a", highlightbackground="#334155", highlightthickness=1)
        self.card.withdraw()

        self.header_frame = tk.Frame(self.card, bg="#1e293b", cursor="fleur")
        self.header_frame.pack(fill="x")

        self.card_subtitle = tk.Label(
            self.header_frame,
            text="Maeve",
            fg="#e2e8f0",
            bg="#1e293b",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            cursor="fleur",
            padx=10,
            pady=5,
        )
        self.card_subtitle.pack(side="left", fill="x", expand=True)

        self.close_btn = tk.Button(
            self.header_frame,
            text="✕",
            fg="#94a3b8",
            bg="#1e293b",
            activebackground="#334155",
            activeforeground="white",
            relief="flat",
            bd=0,
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=3,
            cursor="hand2",
            command=self._hide_card,
        )
        self.close_btn.pack(side="right")

        self.card_thumb = tk.Label(self.card, bg="#0f172a")

        self.text_frame = tk.Frame(self.card, bg="#0f172a")
        self.text_frame.pack(fill="both", expand=True, padx=10, pady=(6, 8))

        self.card_scrollbar = tk.Scrollbar(
            self.text_frame,
            orient="vertical",
            bg="#1e293b",
            troughcolor="#0f172a",
            activebackground="#475569",
            width=8,
        )
        self.card_text = tk.Text(
            self.text_frame,
            wrap="word",
            width=42,
            height=4,
            fg="#e2e8f0",
            bg="#0f172a",
            insertbackground="#e2e8f0",
            selectbackground="#334155",
            selectforeground="#f8fafc",
            font=("Segoe UI", 10),
            relief="flat",
            bd=0,
            highlightthickness=0,
            yscrollcommand=self.card_scrollbar.set,
            state="disabled",
        )
        self.card_scrollbar.configure(command=self.card_text.yview)
        self.card_text.pack(side="left", fill="both", expand=True)

        self.confirm_frame = tk.Frame(self.card, bg="#0f172a")
        tk.Button(
            self.confirm_frame,
            text="Confirmar",
            bg="#059669",
            fg="white",
            relief="flat",
            padx=10,
            pady=3,
            command=lambda: self._resolve_confirm(True),
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            self.confirm_frame,
            text="Cancelar",
            bg="#b91c1c",
            fg="white",
            relief="flat",
            padx=10,
            pady=3,
            command=lambda: self._resolve_confirm(False),
        ).pack(side="left")

        # Bindings de arrastar no topo do card
        for w in (self.header_frame, self.card_subtitle):
            w.bind("<ButtonPress-1>", self._on_card_press)
            w.bind("<B1-Motion>", self._on_card_drag)

        # Mantém card aberto enquanto mouse estiver sobre ele + suporte a scroll
        self.card.bind("<Enter>", lambda _e: self._set_mouse_over_card(True))
        self.card.bind("<Leave>", lambda _e: self._set_mouse_over_card(False))
        self.card_text.bind("<MouseWheel>", self._on_mouse_wheel)

        # Menu de contexto (botão direito)
        self.menu = tk.Menu(self.root, tearoff=0, bg="#1e293b", fg="#f1f5f9")
        self.menu.add_command(label="🎤 Falar agora (Ctrl+Shift+M)", command=self.on_orb_click)
        self.menu.add_command(label="⏹ Parar fala / Interromper", command=self.on_interrupt)
        self.menu.add_separator()
        self.menu.add_command(label="📸 Olhar minha tela", command=self.on_capture_screen)
        self.menu.add_command(label="📷 Olhar webcam (1 frame)", command=self.on_capture_webcam)
        self.menu.add_separator()

        self._hands_free_var = tk.BooleanVar(value=initial_hands_free)
        self._barge_in_var = tk.BooleanVar(value=initial_voice_barge_in)
        self._mic_var = tk.StringVar(value="__default__" if initial_input_device is None else str(initial_input_device))

        self.menu.add_checkbutton(
            label="Modo Conversa Contínua (Hands-Free VAD)",
            variable=self._hands_free_var,
            command=self._toggle_hands_free,
        )
        self.menu.add_checkbutton(
            label="Interrupção por Voz (Usar com Fone)",
            variable=self._barge_in_var,
            command=self._toggle_barge_in,
        )
        self.menu.add_command(label="Silenciar / Ativar Wake Word", command=self._toggle_mute)

        mic_menu = tk.Menu(self.menu, tearoff=0, bg="#1e293b", fg="#f1f5f9")
        for dev_id, dev_name in input_devices:
            val = "__default__" if dev_id is None else str(dev_id)
            label = dev_name[:42]
            mic_menu.add_radiobutton(
                label=label,
                variable=self._mic_var,
                value=val,
                command=lambda d=dev_id, n=label: self._select_mic(d, n),
            )
        self.menu.add_cascade(label="Microfone", menu=mic_menu)
        self.menu.add_separator()
        self.menu.add_command(label="Sair", command=self._quit)

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._show_menu)

        self._hotkey_stop = threading.Event()
        self._start_global_hotkey()

    def _set_mouse_over_card(self, is_over: bool) -> None:
        self._mouse_over_card = is_over

    def _on_mouse_wheel(self, event) -> str:
        delta = -1 if event.delta > 0 else 1
        self.card_text.yview_scroll(delta, "units")
        return "break"

    def _on_card_press(self, event) -> None:
        self._card_drag_start = (event.x_root - self.card.winfo_x(), event.y_root - self.card.winfo_y())
        self._card_pinned = True
        self._cancel_hide_timer()

    def _on_card_drag(self, event) -> None:
        if self._card_drag_start:
            nx = event.x_root - self._card_drag_start[0]
            ny = event.y_root - self._card_drag_start[1]
            self._card_manual_pos = (nx, ny)
            self._reposition_card()

    def _cancel_hide_timer(self) -> None:
        if self._hide_after_id is not None:
            try:
                self.root.after_cancel(self._hide_after_id)
            except Exception:
                pass
            self._hide_after_id = None

    def _hide_card(self) -> None:
        self._cancel_hide_timer()
        self._card_pinned = False
        if not self._active_confirm_id:
            self.card.withdraw()

    def _maybe_auto_hide(self) -> None:
        self._hide_after_id = None
        if self._active_confirm_id or self._card_pinned:
            return
        if self._mouse_over_card:
            self._hide_after_id = self.root.after(4000, self._maybe_auto_hide)
            return
        self.card.withdraw()

    def _toggle_mute(self) -> None:
        muted = self.on_toggle_mute()
        self._show_card("Wake Word mutado" if muted else "Wake Word ativo", "", auto_hide_ms=2500)

    def _toggle_hands_free(self) -> None:
        enabled = self.on_toggle_hands_free()
        self._hands_free_var.set(enabled)
        self._show_card(
            "Hands-Free VAD ativo" if enabled else "Hands-Free desativado",
            "Fale naturalmente sem precisar chamar 'Maeve'." if enabled else "Diga 'Maeve', clique no Orbe ou use Ctrl+Shift+M.",
            auto_hide_ms=3000,
        )

    def _toggle_barge_in(self) -> None:
        enabled = self.on_toggle_voice_barge_in()
        self._barge_in_var.set(enabled)
        self._show_card(
            "Interrupção por Voz ativa" if enabled else "Interrupção por Voz desativada",
            "Recomendado usar com fone de ouvido para evitar eco." if enabled else "Use clique no Orbe ou Ctrl+Shift+M para interromper.",
            auto_hide_ms=3000,
        )

    def _select_mic(self, device_id: Optional[int], label: str) -> None:
        self.on_select_input_device(device_id)
        self._show_card("Microfone alterado", label, auto_hide_ms=2500)

    def _quit(self) -> None:
        self._hotkey_stop.set()
        self.on_quit()
        try:
            self.card.destroy()
            self.root.destroy()
        except Exception:
            pass

    def _resolve_confirm(self, approved: bool) -> None:
        if self._active_confirm_id:
            cid = self._active_confirm_id
            self._active_confirm_id = None
            self.confirm_frame.pack_forget()
            self.on_confirm_decision(cid, approved)
            self._hide_card()

    def _on_press(self, event) -> None:
        self._drag_start = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())
        self._dragged = False

    def _on_drag(self, event) -> None:
        if self._drag_start:
            self._dragged = True
            nx = event.x_root - self._drag_start[0]
            ny = event.y_root - self._drag_start[1]
            self.root.geometry(f"+{nx}+{ny}")
            if not self._card_manual_pos:
                self._reposition_card()

    def _on_release(self, _event) -> None:
        if not self._dragged:
            self.on_orb_click()

    def _show_menu(self, event) -> None:
        self.menu.tk_popup(event.x_root, event.y_root)

    def _reposition_card(self) -> None:
        self.card.update_idletasks()
        ox = self.root.winfo_x()
        oy = self.root.winfo_y()
        req_w = max(340, self.card.winfo_reqwidth())
        req_h = max(80, self.card.winfo_reqheight())
        safe_sw = self.root.winfo_screenwidth() - 16
        safe_sh = self.root.winfo_screenheight() - 72  # desconto da barra de tarefas

        if self._card_manual_pos is not None:
            mx, my = self._card_manual_pos
            cx = max(16, min(mx, safe_sw - req_w))
            cy = max(16, min(my, safe_sh - req_h))
        else:
            # Ancorado à esquerda e crescendo PARA CIMA a partir da base do Orbe
            cx = max(16, min(ox - req_w - 14, safe_sw - req_w))
            cy = max(16, min(oy + self.orb_size - req_h, safe_sh - req_h))

        self.card.geometry(f"+{cx}+{cy}")

    def _estimate_lines(self, text: str, chars_per_line: int = 40) -> int:
        if not text:
            return 1
        total = 0
        for para in text.split("\n"):
            total += max(1, math.ceil(len(para) / chars_per_line))
        return total

    def _show_card(self, subtitle: str, text: str, thumb_bytes: Optional[bytes] = None, auto_hide_ms: int = 0) -> None:
        self._cancel_hide_timer()
        self.card_subtitle.configure(text=subtitle)
        clean_text = (text or "").strip()
        self._current_text = clean_text

        self.card_text.configure(state="normal")
        self.card_text.delete("1.0", "end")
        if clean_text:
            self.card_text.insert("1.0", clean_text)
            est_lines = self._estimate_lines(clean_text, chars_per_line=40)
            height = max(2, min(11, est_lines))
            self.card_text.configure(height=height)
            self.text_frame.pack(fill="both", expand=True, padx=10, pady=(6, 8))
            if est_lines > 11:
                self.card_scrollbar.pack(side="right", fill="y", padx=(4, 0))
                self.card_text.see("end")
            else:
                self.card_scrollbar.pack_forget()
        else:
            self.card_text.configure(height=1)
            self.card_scrollbar.pack_forget()
            self.text_frame.pack_forget()
        self.card_text.configure(state="disabled")

        if thumb_bytes:
            try:
                from PIL import Image, ImageTk

                pil = Image.open(BytesIO(thumb_bytes))
                self._thumb_photo = ImageTk.PhotoImage(pil)
                self.card_thumb.configure(image=self._thumb_photo)
                self.card_thumb.pack(padx=10, pady=(6, 2), before=self.text_frame if clean_text else None)
            except Exception:
                self.card_thumb.pack_forget()
        else:
            self.card_thumb.pack_forget()

        self.card.deiconify()
        self._reposition_card()

        if auto_hide_ms > 0 and not self._card_pinned and not self._active_confirm_id:
            self._hide_after_id = self.root.after(auto_hide_ms, self._maybe_auto_hide)

    def _start_global_hotkey(self) -> None:
        """Registra Ctrl+Shift+M globalmente no Windows via user32.RegisterHotKey."""
        if sys.platform != "win32":
            return

        def _worker():
            import ctypes
            from ctypes import wintypes

            MOD_CONTROL = 0x0002
            MOD_SHIFT = 0x0004
            VK_M = 0x4D
            WM_HOTKEY = 0x0312
            hotkey_id = 101

            user32 = ctypes.windll.user32
            if not user32.RegisterHotKey(None, hotkey_id, MOD_CONTROL | MOD_SHIFT, VK_M):
                return
            try:
                msg = wintypes.MSG()
                while not self._hotkey_stop.is_set():
                    if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == WM_HOTKEY and msg.wParam == hotkey_id:
                            self.root.after(0, self.on_orb_click)
                    else:
                        time.sleep(0.05)
            finally:
                user32.UnregisterHotKey(None, hotkey_id)

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_event(self, ev: StageEvent) -> None:
        if ev.rms is not None:
            self._target_rms = ev.rms
        if ev.state is not None:
            self._state = ev.state
        if ev.confirm_id:
            self._active_confirm_id = ev.confirm_id
            self.confirm_frame.pack(fill="x", padx=10, pady=(0, 8))
            self._show_card("Confirmação necessária", ev.confirm_prompt or "Confirmar ação?")
        elif ev.text is not None or ev.vision_thumbnail_bytes is not None:
            sub = ev.subtitle or f"Maeve • {self._state.value}"
            hide = 25000 if self._state in (OrbState.IDLE, OrbState.ERROR) else 0
            if self._state != OrbState.SPEAKING:
                self._card_pinned = False
            self._show_card(sub, ev.text or "", thumb_bytes=ev.vision_thumbnail_bytes, auto_hide_ms=hide)
        elif ev.subtitle is not None:
            if self._state == OrbState.IDLE:
                if self._current_text and not self._active_confirm_id and not self._card_pinned:
                    self._cancel_hide_timer()
                    self._hide_after_id = self.root.after(25000, self._maybe_auto_hide)
                elif not self._current_text and not self._active_confirm_id:
                    self._hide_card()
            else:
                keep_text = self._current_text if self._state in (OrbState.SPEAKING, OrbState.LISTENING) else ""
                self._show_card(ev.subtitle, keep_text)
        elif ev.clear_thumbnail:
            self.card_thumb.pack_forget()

    def _draw_orb(self) -> None:
        self.canvas.delete("all")
        cx = cy = self.orb_size / 2
        self._phase += 0.08 if self._state == OrbState.THINKING else 0.04
        self._rms = self._rms * 0.65 + self._target_rms * 0.35

        outer_col, inner_col = STATE_COLORS.get(self._state, STATE_COLORS[OrbState.IDLE])
        pulse = math.sin(self._phase) * 3.0 + self._rms * 14.0

        # Halo externo
        r3 = 38 + pulse * 0.9
        self.canvas.create_oval(cx - r3, cy - r3, cx + r3, cy + r3, outline=outer_col, width=2)

        # Corpo principal
        r2 = 28 + pulse * 0.45
        self.canvas.create_oval(cx - r2, cy - r2, cx + r2, cy + r2, fill=inner_col, outline=outer_col, width=3)

        # Núcleo brilhante
        r1 = 12 + self._rms * 6.0
        self.canvas.create_oval(cx - r1, cy - r1, cx + r1, cy + r1, fill=outer_col, outline="")

        # Arco orbital quando pensando
        if self._state == OrbState.THINKING:
            start_deg = (self._phase * 80) % 360
            self.canvas.create_arc(
                cx - 46, cy - 46, cx + 46, cy + 46,
                start=start_deg, extent=90, style="arc", outline="#c4b5fd", width=3
            )

    def _tick(self) -> None:
        for ev in self.event_bus.drain():
            self._apply_event(ev)
        self._draw_orb()
        self.root.after(33, self._tick)  # ~30 FPS

    def run(self) -> None:
        self._tick()
        self.root.mainloop()
