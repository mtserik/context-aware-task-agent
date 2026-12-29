from fastapi import APIRouter, HTTPException, Depends
from src.agent.engine import build_multimodal_human_message
from src.domain.tts_sanitizer import sanitize_for_tts
from src.models.schemas import ChatRequest, ChatResponse
from src.api.deps import get_api_key
from src.services.registry import get_maeve_agent

router = APIRouter(tags=["Chat"])


@router.post("/chat", response_model=ChatResponse, dependencies=[Depends(get_api_key)])
async def chat_with_maeve(request: ChatRequest):
    maeve = get_maeve_agent()
    if not maeve:
        raise HTTPException(status_code=503, detail="Agente não inicializado.")
    try:
        user_input = (
            build_multimodal_human_message(
                text=request.message,
                image_base64=request.image_base64,
                image_media_type=request.image_media_type,
                user_id="default",
                chat_id="api",
            )
            if request.image_base64
            else request.message
        )
        agent_response = await maeve.run(user_input, thread_id=request.thread_id)
        return ChatResponse(
            response=agent_response,
            spoken_text=sanitize_for_tts(agent_response),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
