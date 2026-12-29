"""
Visão Multimodal 100% Sob Demanda (Screen Vision + Webcam Vision).

Privacidade por design:
- Nenhum streaming contínuo de tela ou webcam.
- Webcam abre com CAP_DSHOW no Windows, aquece 3 frames, captura 1 frame e SEMPRE fecha no `finally:`.
"""
import base64
from io import BytesIO
import re
import sys
from typing import Optional, Tuple

_WEBCAM_PATTERNS = (
    r"\b(?:olha(?:r|da)?|v[eê]r?|vendo|enxerga(?:r)?|usa(?:r)?|abre|abrir|liga(?:r)?|analisa(?:r)?)\s+(?:na\s+|pela\s+|a\s+|minha\s+|essa\s+)?(?:c[aâ]mera|webcam)\b",
    r"\b(?:na|pela|da)\s+(?:minha\s+)?(?:c[aâ]mera|webcam)\b",
    r"\b(?:consegue|pode|d[aá]\s+pra)\s+me\s+ver\b",
    r"\b(?:t[aá]|est[aá])\s+me\s+vendo\b",
    r"\bolha(?:r)?\s+(?:o\s+|meu\s+|esse\s+)?caderno\b",
    r"\bno\s+(?:meu\s+)?papel\b",
    r"\bna\s+minha\s+m[aã]o\b",
    r"\bsegurando\b",
    r"\baqui\s+na\s+frente\b",
)

_SCREEN_PATTERNS = (
    r"\b(?:olha(?:r|da)?|v[eê]r?|vendo|enxerga(?:r)?|l[eê]r?|analisa(?:r)?|checa(?:r)?|confere|conferir|captura(?:r)?)\s+(?:para\s+|pra\s+|a\s+|na\s+|minha\s+|essa\s+|o\s+|meu\s+|esse\s+)?(?:tela|monitor)\b",
    r"\b(?:na|da)\s+(?:minha\s+|essa\s+)?(?:tela|monitor)\b",
    r"\b(?:minha|essa)\s+tela\b",
    r"\b(?:meu|esse)\s+monitor\b",
    r"\bver?\s+(?:o\s+que\s+.*?\s+)?(?:na|a|minha)\s+tela\b",
    r"\bo\s+que\s+(?:t[aá]|est[aá])\s+aberto(?:\s+(?:aqui|agora|no\s+(?:pc|computador|windows)))?\b",
    r"\bolha(?:r)?\s+esse\s+(?:erro|c[oó]digo|bug|gr[aá]fico|print|terminal|site)\b",
    r"\bolha(?:r)?\s+essa\s+(?:query|tabela|f[oó]rmula|planilha|janela|aba|p[aá]gina)\b",
    r"\bo\s+que\s+(?:t[aá]|est[aá])\s+(?:na|aparecendo\s+na)\s+(?:minha\s+)?tela\b",
    r"\btira(?:r)?\s+(?:um\s+)?print\b",
)


def detect_vision_intent(transcript: str) -> Optional[str]:
    """Detecta intenção de visão em PT-BR: 'webcam', 'screen' ou None."""
    text = str(transcript or "").strip().lower()
    if not text:
        return None
    if any(re.search(p, text) for p in _WEBCAM_PATTERNS):
        return "webcam"
    if any(re.search(p, text) for p in _SCREEN_PATTERNS):
        return "screen"
    return None


def _encode_image_and_thumb(pil_image, max_width: int, jpeg_quality: int) -> Tuple[str, bytes]:
    from PIL import Image

    img = pil_image.convert("RGB")
    if img.width > max_width:
        ratio = max_width / float(img.width)
        new_h = max(1, int(img.height * ratio))
        img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

    buf = BytesIO()
    img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    b64_jpeg = base64.b64encode(buf.getvalue()).decode("ascii")

    thumb = img.copy()
    thumb.thumbnail((220, 140), Image.Resampling.LANCZOS)
    tbuf = BytesIO()
    thumb.save(tbuf, format="PNG")
    return b64_jpeg, tbuf.getvalue()


def capture_screen(max_width: int = 1600, jpeg_quality: int = 82) -> Tuple[str, bytes]:
    """Captura 1 frame do monitor principal usando `mss` e retorna `(base64_jpeg, thumbnail_png)`."""
    import mss
    from PIL import Image

    with mss.mss() as sct:
        monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(monitor)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        return _encode_image_and_thumb(img, max_width=max_width, jpeg_quality=jpeg_quality)


def capture_webcam(
    camera_index: int = 0,
    max_width: int = 1280,
    jpeg_quality: int = 85,
    warmup_frames: int = 3,
) -> Tuple[str, bytes]:
    """
    Abre a webcam, aquece `warmup_frames` para auto-exposição, captura 1 único frame
    e garante `cap.release()` no `finally:` para apagar o LED imediatamente.
    """
    import cv2
    from PIL import Image

    backend = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
    cap = cv2.VideoCapture(camera_index, backend)
    try:
        if not cap.isOpened():
            raise RuntimeError(f"Não foi possível abrir a webcam (índice {camera_index}).")

        frame = None
        ret = False
        for _ in range(max(1, warmup_frames)):
            ret, frame = cap.read()

        if not ret or frame is None:
            raise RuntimeError("Falha ao capturar imagem da webcam.")

        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = Image.fromarray(rgb_frame)
        return _encode_image_and_thumb(img, max_width=max_width, jpeg_quality=jpeg_quality)
    finally:
        cap.release()
