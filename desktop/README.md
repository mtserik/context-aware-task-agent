# Maeve Desktop (Windows — Tauri v2 Nativo)

Cliente nativo leve para o Windows (mantendo o container do Railway enxuto — a pasta `desktop/` é ignorada no `.dockerignore`).

## O que vem pronto
- **App Nativo Tauri v2 (`maeve-desktop.exe`, ~10 MB / ~30 MB RAM):** janela transparente *always-on-top*, **System Tray** nativo ao lado do relógio do Windows, arraste Win32 144Hz multi-monitor com persistência de posição (`desktop/.stage_pos.json`) e auto-spawn/encerramento limpo do motor Python em modo `--stage headless`.
- **Stage Visual 2D (Referência Wallpaper Dark Girl):** 5 sprites RGBA 2D consistentes (`neutral`, `blink`, `talk_mid`, `talk_open`, `thinking`), animação 60 FPS com piscar natural, respiração, lip-sync em 3 níveis e aberração cromática reativa + cards Glassmorphism com **Markdown + LaTeX (KaTeX)**.
- **Wake Word Nativa `'Maeve'` (PT-BR):** Silero VAD v6 (ONNX) + Faster-Whisper `large-v3-turbo` na RTX 3060 com one-shot (*"Maeve, abre o Spotify"*), two-shot (*"Oi, Maeve"*), follow-up automático de perguntas e chimes nativos HDMI (`winsound`).
- **Voz de Baixa Latência:** OpenAI `gpt-4o-mini-tts` em **streaming PCM 24kHz** + pré-aquecimento TLS + streaming de sentenças LLM → `/ws/desktop` + fallback automático Edge-TTS.
- **Visão Sob Demanda & Inspeção Real:** Tela (`mss`), Webcam (`OpenCV` com `release()` garantido), `inspect_desktop_processes` e `run_desktop_readonly_command` em terminal oculto UTF-8.
- **Ponte Bidirecional Railway ↔ Windows:** WebSocket `/ws/desktop` autenticado com trava de risco (`SAFE`, `CONFIRM`, `BLOCKED`) — permite comandar e inspecionar o PC inclusive pelo Telegram.

## Instalação & Build (Windows)
```powershell
# 1. Ambiente Python isolado do motor de voz/visão
python -m venv desktop\.venv-desktop
desktop\.venv-desktop\Scripts\pip install -r desktop\requirements-desktop.txt

# 2. Compilar o app nativo Tauri v2 (requer Rust + Visual Studio C++ Build Tools)
cd desktop\tauri-stage
npm install
npm run build
cd ..\..

# 3. Criar atalhos (Menu Iniciar, Área de Trabalho e Auto-Start apontando para maeve-desktop.exe)
desktop\.venv-desktop\Scripts\python scripts\install_windows_shortcut.py --autostart
```

## Configuração (`desktop/.env` — não versionado)
```env
MAEVE_BACKEND_URL=https://seu-app.up.railway.app
MAEVE_WAKEWORD_MODEL=maeve
MAEVE_TTS_PROVIDER=auto
MAEVE_OPENAI_TTS_MODEL=gpt-4o-mini-tts
MAEVE_OPENAI_TTS_VOICE=nova
```

## Modos Alternativos de Execução
```powershell
# App nativo Tauri v2 (padrão dos atalhos do Windows)
desktop\tauri-stage\src-tauri\target\release\maeve-desktop.exe

# Fallback WebView2 via pywebview (sem precisar recompilar Rust durante edição do UI)
desktop\.venv-desktop\Scripts\python -m desktop.app --stage web

# Fallback Orbe tkinter minimalista
desktop\.venv-desktop\Scripts\python -m desktop.app --stage orb
```
Os logs do motor ficam gravados com rotação automática em `desktop/maeve_desktop.log`.
