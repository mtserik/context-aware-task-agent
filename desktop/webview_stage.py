"""
Stage Visual 2D em Edge WebView2 (`pywebview`), 100% compatível com Tauri v2.

- Janela frameless, always-on-top, fundo transparente, redimensionamento dinâmico
  compacto (280x345 ao redor da Maeve) <-> expandido (690x455 com card Markdown/KaTeX)
  para nunca bloquear cliques no restante do monitor QHD.
- Atalho global `Ctrl+Shift+M` no Windows via Win32 `RegisterHotKey`.
"""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import sys
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger("WebViewStage")

COMPACT_W, COMPACT_H = 280, 355
EXPANDED_W, EXPANDED_H = 690, 465
_POS_FILE = Path(__file__).resolve().parent / ".stage_pos.json"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return


def _get_screen_size() -> tuple[int, int]:
    if sys.platform == "win32":
        try:
            import ctypes

            user32 = ctypes.windll.user32
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass
            return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
        except Exception:
            pass
    return 1920, 1080


class _StageJsApi:
    """API JS -> Python mínima (arraste suave, persistência de posição e resize compacto/expandido)."""

    def __init__(self, on_quit_cb: Callable[[], None]):
        self._window = None
        self._expanded = False
        self._on_quit_cb = on_quit_cb

    def bind(self, window) -> None:
        self._window = window

    def get_position(self) -> dict:
        if self._window is None:
            return {"x": 0, "y": 0}
        return {"x": int(self._window.x), "y": int(self._window.y)}

    def move_to(self, x: int, y: int) -> None:
        if self._window is None:
            return
        try:
            self._window.move(int(x), int(y))
        except Exception as err:
            logger.debug("Aviso ao mover janela do Stage: %s", err)

    def save_position(self) -> None:
        """Persiste a âncora compacta (canto inferior direito do avatar) em desktop/.stage_pos.json."""
        if self._window is None:
            return
        try:
            x = int(self._window.x)
            y = int(self._window.y)
            if self._expanded:
                x += EXPANDED_W - COMPACT_W
                y += EXPANDED_H - COMPACT_H
            _POS_FILE.write_text(json.dumps({"x": x, "y": y}), encoding="utf-8")
        except Exception:
            pass

    def set_expanded(self, expanded: bool) -> None:
        if self._window is None or bool(expanded) == self._expanded:
            return
        self._expanded = bool(expanded)
        try:
            x = int(self._window.x)
            y = int(self._window.y)
            if self._expanded:
                new_x = max(12, x - (EXPANDED_W - COMPACT_W))
                new_y = max(12, y - (EXPANDED_H - COMPACT_H))
                self._window.move(new_x, new_y)
                self._window.resize(EXPANDED_W, EXPANDED_H)
            else:
                new_x = x + (EXPANDED_W - COMPACT_W)
                new_y = y + (EXPANDED_H - COMPACT_H)
                self._window.resize(COMPACT_W, COMPACT_H)
                self._window.move(new_x, new_y)
        except Exception as err:
            logger.debug("Aviso ao redimensionar janela do Stage: %s", err)

    def close_app(self) -> None:
        self.save_position()
        self._on_quit_cb()
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass


class WebViewStageWindow:
    """Janela WebView2 transparente conectada ao `LocalStageBridge` via WebSocket loopback."""

    def __init__(
        self,
        ws_port: int,
        on_hotkey: Callable[[], None],
        on_quit: Callable[[], None],
        ui_dir: Optional[Path] = None,
    ):
        self.ws_port = ws_port
        self.on_hotkey = on_hotkey
        self.on_quit = on_quit
        self.ui_dir = ui_dir or (Path(__file__).resolve().parent / "stage_ui")

        self._http_server: Optional[ThreadingHTTPServer] = None
        self._hotkey_stop = threading.Event()
        self._window = None

    def _start_static_server(self) -> int:
        handler = partial(_QuietHandler, directory=str(self.ui_dir))
        self._http_server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = int(self._http_server.server_address[1])
        threading.Thread(
            target=self._http_server.serve_forever,
            daemon=True,
            name="maeve-stage-http",
        ).start()
        return port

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
            hotkey_id = 102

            user32 = ctypes.windll.user32
            if not user32.RegisterHotKey(None, hotkey_id, MOD_CONTROL | MOD_SHIFT, VK_M):
                return
            try:
                msg = wintypes.MSG()
                while not self._hotkey_stop.is_set():
                    if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == WM_HOTKEY and msg.wParam == hotkey_id:
                            self.on_hotkey()
                    else:
                        time.sleep(0.05)
            finally:
                user32.UnregisterHotKey(None, hotkey_id)

        threading.Thread(target=_worker, daemon=True, name="maeve-stage-hotkey").start()

    def close(self) -> None:
        self._hotkey_stop.set()
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
            except Exception:
                pass

    def run(self) -> None:
        import webview

        http_port = self._start_static_server()
        url = f"http://127.0.0.1:{http_port}/index.html?ws=ws://127.0.0.1:{self.ws_port}"

        sw, sh = _get_screen_size()
        init_x = max(16, sw - COMPACT_W - 24)
        init_y = max(16, sh - COMPACT_H - 68)
        if _POS_FILE.exists():
            try:
                saved = json.loads(_POS_FILE.read_text(encoding="utf-8"))
                init_x = int(saved.get("x", init_x))
                init_y = int(saved.get("y", init_y))
            except Exception:
                pass

        js_api = _StageJsApi(on_quit_cb=self._handle_quit)
        self._window = webview.create_window(
            title="Maeve Desktop",
            url=url,
            js_api=js_api,
            width=COMPACT_W,
            height=COMPACT_H,
            x=init_x,
            y=init_y,
            resizable=False,
            frameless=True,
            easy_drag=False,
            shadow=False,
            on_top=True,
            transparent=True,
            text_select=True,
        )
        js_api.bind(self._window)
        self._window.events.closed += self._handle_quit
        self._start_global_hotkey()
        logger.info("✨ Stage Visual 2D WebView2 aberto em %s", url)
        try:
            webview.start(gui="edgechromium", debug=False)
        finally:
            self._handle_quit()

    def _handle_quit(self) -> None:
        self._hotkey_stop.set()
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
            except Exception:
                pass
            self._http_server = None
        self.on_quit()
