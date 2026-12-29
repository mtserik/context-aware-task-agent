"""
Detector nativo da wake word 'Maeve' (PT-BR) sobre Silero VAD + Faster-Whisper GPU
e detecção de follow-up conversacional (quando a Maeve termina com uma pergunta).

Suporta dois modos naturais sem exigir pausa artificial:
1. One-shot (Alexa-style): "Maeve, toca Linkin Park" -> (True, "toca Linkin Park")
2. Two-shot: "Oi, Maeve" -> (True, "") -> abre escuta com bip para o comando seguinte.

Falas que apenas citam "Maeve" no meio da frase ("estou configurando a Maeve") são ignoradas.
"""
import re
from typing import Tuple

_MAEVE_WAKE_RE = re.compile(
    r"^\s*(?:(?:ei|hey|oi|ol[aá]|fala|al[oô]|e\s+a[ií]|bom\s+dia|boa\s+tarde|boa\s+noite)\s*[,!.\s]*)*"
    r"\b(?:maeve|maevi|meive|meivi|meivy|m[eê]ive|m[eê]ivi|mayve|maive|meiv|mave|mavi|meve|m[eê]ve|meives|maeves|mavy|mevy|neive)\b"
    r"(?:\s*[,:!?\-.]+\s*|\s+|$)(.*)$",
    re.IGNORECASE | re.DOTALL,
)

_TRAILING_DECORATION_RE = re.compile(
    r"[\s\"'”’)\]*_`~\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+$"
)


def parse_maeve_wake_phrase(transcript: str) -> Tuple[bool, str]:
    """
    Analisa uma transcrição em PT-BR e retorna `(matched, command_remainder)`.
    - `(False, "")`: fala comum sem invocação no início -> ignorar silenciosamente.
    - `(True, "")`: apenas chamou "Maeve" -> emitir bip e aguardar comando.
    - `(True, "<comando>")`: invocação direta com comando na mesma frase.
    """
    text = str(transcript or "").strip()
    if not text:
        return False, ""

    match = _MAEVE_WAKE_RE.match(text)
    if not match:
        return False, ""

    remainder = (match.group(1) or "").strip()
    if not remainder:
        return True, ""
    return True, remainder


def response_expects_followup(display_text: str) -> bool:
    """
    Detecta se a resposta da Maeve termina com uma pergunta direta ao usuário
    (ex.: 'Quer que eu coloque alguma faixa no Spotify? 🎵'), sinalizando que o
    microfone deve reabrir automaticamente para ouvir a resposta sem wake word.
    """
    text = str(display_text or "").strip()
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    last_line = lines[-1]
    if last_line.startswith("```"):
        return False
    cleaned = _TRAILING_DECORATION_RE.sub("", last_line)
    return cleaned.endswith("?")
