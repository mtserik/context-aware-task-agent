# Maeve Desktop (MVP Windows)

Cliente local leve para o Windows (mantendo o container do Railway enxuto — a pasta `desktop/` é ignorada no `.dockerignore`).

## O que vem pronto
- **Orbe Flutuante Reativo** (*always-on-top*, arrastável, fundo transparente, mini-card HUD retrátil).
- **Voz Full-Duplex:** `openWakeWord` + VAD + **Barge-In** (automático por voz ou clique/`Ctrl+Shift+M`).
- **STT Local na RTX 3060:** `faster-whisper` em CUDA `float16` (fallback automático para CPU).
- **TTS Custo Zero:** `edge-tts` (`pt-BR-FranciscaNeural`), com upgrade plugável para OpenAI TTS (`MAEVE_TTS_PROVIDER=openai`).
- **Visão Sob Demanda:** Tela (`mss`) e Webcam (`OpenCV`, abre só por <1s e apaga o LED no `finally:`).
- **Ponte Bidirecional Railway ↔ Windows:** WebSocket `/ws/desktop` com trava de risco (`SAFE`, `CONFIRM`, `BLOCKED`).

## Instalação (venv isolado do Desktop)
```powershell
python -m venv desktop\.venv-desktop
desktop\.venv-desktop\Scripts\pip install -r desktop\requirements-desktop.txt
```

## Configuração (`.env` na raiz ou `desktop/.env`)
```env
MAEVE_BACKEND_URL=https://seu-app.up.railway.app
API_KEY=sua_api_key
MAEVE_TTS_PROVIDER=edge
MAEVE_TTS_VOICE=pt-BR-FranciscaNeural
MAEVE_STT_MODEL=small
```

## Execução
```powershell
# Orbe + Wake Word + Push-to-Talk (Ctrl+Shift+M)
desktop\.venv-desktop\Scripts\python -m desktop.app

# Somente Push-to-Talk (sem wake word)
desktop\.venv-desktop\Scripts\python -m desktop.app --no-wakeword

# Teste rápido sem microfone
desktop\.venv-desktop\Scripts\python -m desktop.app --text "Oi, Maeve!"
```
