"""
Sanitizador determinístico de texto para síntese de voz (TTS).

Separa `display_text` (Markdown/LaTeX rico para o card visual) de `spoken_text`
(limpo, natural e sem leitura literal de símbolos, URLs ou blocos de código).
Usa exclusivamente a stdlib do Python (`re`).
"""
import re

_EMOJI_PATTERN = re.compile(
    r"[\U0001F1E0-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF\uFE00-\uFE0F\u200D]+"
)


def _clean_inline_latex(expr: str) -> str:
    """Converte expressões LaTeX inline simples em texto falável em português."""
    s = expr.strip()
    s = re.sub(r"\\mathbb\{([A-Za-z])\}", r"\1", s)
    s = re.sub(r"\\mathbf\{([^}]*)\}", r"\1", s)
    s = re.sub(r"\\text\{([^}]*)\}", r"\1", s)
    s = re.sub(r"\\frac\{([^}]*)\}\{([^}]*)\}", r"\1 sobre \2", s)
    s = re.sub(r"\\sqrt\{([^}]*)\}", r"raiz de \1", s)
    s = re.sub(r"\\([A-Za-z]+)", r" \1 ", s)
    s = s.replace("^", " elevado a ").replace("_", " ")
    s = re.sub(r"[{}]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def sanitize_for_tts(text: str) -> str:
    """
    Remove marcações Markdown, blocos de código, URLs e LaTeX pesado,
    retornando um texto limpo e natural para motores TTS.
    """
    if not text:
        return ""

    s = str(text)

    # 1. Blocos de código (```...```) -> mensagem curta
    s = re.sub(r"```[\s\S]*?```", " Veja o código no card. ", s)

    # 2. Blocos LaTeX ($$...$$ ou \[...\]) -> mensagem curta
    s = re.sub(r"\$\$[\s\S]*?\$\$", " Veja a fórmula no card. ", s)
    s = re.sub(r"\\\[[\s\S]*?\\\]", " Veja a fórmula no card. ", s)

    # 3. LaTeX inline ($...$ ou \(...\))
    s = re.sub(r"\\\((.+?)\\\)", lambda m: _clean_inline_latex(m.group(1)), s)
    s = re.sub(r"(?<!\$)\$(?!\$)([^$\n]+?)(?<!\$)\$(?!\$)", lambda m: _clean_inline_latex(m.group(1)), s)

    # 4. Links Markdown [label](url) -> label; remove URLs soltas
    s = re.sub(r"\[([^\]]+)\]\((?:https?://|file://)[^)]+\)", r"\1", s)
    s = re.sub(r"https?://\S+", "", s)

    # 5. Callouts Obsidian (> [!NOTE] etc.) e citações
    s = re.sub(r"^[ \t]*>\s*\[![A-Za-z0-9_-]+\][+-]?\s*", "", s, flags=re.MULTILINE)
    s = re.sub(r"^[ \t]*>\s*", "", s, flags=re.MULTILINE)

    # 6. Cabeçalhos Markdown (# Título) e listas
    s = re.sub(r"^[ \t]*#{1,6}\s+", "", s, flags=re.MULTILINE)
    s = re.sub(r"^[ \t]*[-*•]\s+", "", s, flags=re.MULTILINE)

    # 7. Código inline (`...`) -> mantém apenas o conteúdo
    s = re.sub(r"`([^`\n]+)`", r"\1", s)

    # 8. Wikilinks [[Nota|Alias]] ou [[Nota]]
    s = re.sub(r"\[\[[^\]|]+\|([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)

    # 9. Negrito / itálico / riscado (preservando snake_case interno quando possível)
    s = re.sub(r"\*{1,3}(.+?)\*{1,3}", r"\1", s)
    s = re.sub(r"~~(.+?)~~", r"\1", s)
    s = re.sub(r"(?<!\w)_{1,2}([^_\n]+?)_{1,2}(?!\w)", r"\1", s)
    s = s.replace("*", "").replace("`", "")

    # 10. Remove emojis para que o TTS não leia "nota musical", "foguete", etc.
    s = _EMOJI_PATTERN.sub(" ", s)

    # 11. Limpa excesso de linhas/espaços e espaços antes de pontuação
    s = re.sub(r"\n+", " ", s)
    s = re.sub(r"\s+([.,!?;:])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s
