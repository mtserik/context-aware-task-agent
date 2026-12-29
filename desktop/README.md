# Maeve Desktop (Windows)

Cliente local leve para o Windows (mantendo o container do Railway enxuto — a pasta `desktop/` é ignorada no `.dockerignore`).

## O que vem pronto
- **Orbe Flutuante Reativo** (*always-on-top*, arrastável, fundo transparente, mini-card HUD arrastável com scroll).
- **Wake Word Nativa `'Maeve'` (PT-BR):** Silero VAD v6 (ONNX) + Faster-Whisper `large-v3-turbo` na RTX 3060 com suporte a comando direto (*"Maeve, toca Linkin Park"*) e two-shot (*"Oi, Maeve"* → bip → comando), além de `Ctrl+Shift+M` e modo Hands-Free opcional.
- **Voz de Baixa Latência:** OpenAI `gpt-4o-mini-tts` em **streaming PCM 24kHz** + pré-aquecimento TLS no boot (~560–660ms até a 1ª sílaba) + streaming de sentenças LLM → `/ws/desktop` + fallback automático Edge-TTS.
- **Visão Sob Demanda:** Tela (`mss`) e Webcam (`OpenCV`, abre só por <1s e apaga o LED no `finally:`).
- **Ponte Bidirecional Railway ↔ Windows:** WebSocket `/ws/desktop` autenticado com trava de risco (`SAFE`, `CONFIRM`, `BLOCKED`) — permite comandar o PC inclusive pelo Telegram.

## Instalação (venv isolado do Desktop)
```powershell
python -m venv desktop\.venv-desktop
desktop\.venv-desktop\Scripts\pip install -r desktop\requirements-desktop.txt
```

## Configuração (`desktop/.env` — não versionado)
```env
MAEVE_BACKEND_URL=https://seu-app.up.railway.app
MAEVE_WAKEWORD_MODEL=maeve
MAEVE_TTS_PROVIDER=auto
MAEVE_OPENAI_TTS_MODEL=gpt-4o-mini-tts
MAEVE_OPENAI_TTS_VOICE=nova
```

## Execução & Atalho Silencioso no Windows
```powershell
# Criar atalho no Menu Iniciar e Área de Trabalho (sem janela de terminal)
python scripts\install_windows_shortcut.py

# Ativar também na inicialização automática do Windows
python scripts\install_windows_shortcut.py --autostart

# Execução manual via terminal
desktop\.venv-desktop\Scripts\python -m desktop.app
```
Os logs do modo silencioso ficam gravados com rotação automática em `desktop/maeve_desktop.log`.
