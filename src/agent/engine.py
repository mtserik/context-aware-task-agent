import os
import re
import json
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional

from langgraph.graph import StateGraph, END
from langgraph.prebuilt import ToolNode
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage, ToolMessage, BaseMessage
from dotenv import load_dotenv

try:
    from langchain_anthropic import ChatAnthropic
    _ANTHROPIC_AVAILABLE = True
except ImportError:
    _ANTHROPIC_AVAILABLE = False

from src.agent.state import AgentState, IntentDomain
from src.agent.prompts import SYSTEM_PROMPT_TEMPLATE, get_system_prompt, get_system_prompt_parts, get_planner_prompt_parts
from src.services.registry import get_vector_db_service, get_session_service
from src.domain.tasks import normalize_ticktick_date
from src.domain.temporal import resolve_temporal_context
from src.domain.session import SessionDomainService
from src.domain.query_expansion import ContextualQueryExpander
from src.agent.memory.summarizer import RollingMemorySummarizer
from src.agent.tools.pruning import prune_tool_messages
from src.agent.tools import (
    ALL_TOOLS,
    ALL_EXECUTABLE_TOOLS,
    UNIFIED_AGENT_TOOLS,
    TASK_TOOLS,
    KNOWLEDGE_TOOLS,
    REMINDER_TOOLS,
    SEARCH_TOOLS,
    get_tools_for_intent,
    get_tools_for_routed_domain,
    get_unified_agent_tools,
    # Re-export tools for backward compatibility
    create_ticktick_task,
    batch_update_ticktick_tasks,
    create_ticktick_project,
    get_ticktick_tasks,
    get_ticktick_item_details,
    delete_ticktick_item,
    list_ticktick_structure,
    verify_task_creation,
    get_ticktick_metrics_via_mcp,
    batch_create_ticktick_tasks,
    create_obsidian_note,
    list_obsidian_folders,
    delete_obsidian_item,
    move_obsidian_item,
    cleanup_empty_obsidian_folders,
    list_obsidian_notes,
    get_obsidian_note_details,
    get_obsidian_note_content,
    sync_obsidian_knowledge,
    set_reminder,
    list_active_reminders,
    web_search,
    deep_research,
)

load_dotenv()

logger = logging.getLogger("MaeveEngine")

# Alias para compatibilidade retroativa com suíte de testes
_normalize_ticktick_date = normalize_ticktick_date
tools = UNIFIED_AGENT_TOOLS
tool_node = ToolNode(ALL_EXECUTABLE_TOOLS)

# --- Funções Utilitárias de Pipeline ---

def _sanitize_message_history(raw_messages: List[BaseMessage], limit: int = 30) -> List[BaseMessage]:
    """
    Sanitiza o histórico de mensagens:
    1. Trunca na janela desejada sem cortar sequências no meio de chamadas de ferramentas.
    2. Remove ToolMessages órfãs no início para evitar loops e erros 400.
    3. Cura AIMessages pendentes sem resposta de ferramenta correspondente.
    """
    if len(raw_messages) <= limit:
        subset = list(raw_messages)
    else:
        subset = list(raw_messages[-limit:])
        while subset and isinstance(subset[0], ToolMessage) and limit < len(raw_messages):
            limit += 1
            subset = list(raw_messages[-limit:])

    # Elimina ToolMessages órfãs na cabeça da lista
    while subset and isinstance(subset[0], ToolMessage):
        subset = subset[1:]

    # Remove chamada pendente no final se for o último elemento
    if subset and isinstance(subset[-1], AIMessage) and subset[-1].tool_calls:
        subset = subset[:-1]

    # Cura mensagens intermediárias sem ToolMessage
    final_messages: List[BaseMessage] = []
    i = 0
    while i < len(subset):
        msg = subset[i]
        if isinstance(msg, AIMessage) and msg.tool_calls:
            if i + 1 < len(subset) and isinstance(subset[i + 1], ToolMessage):
                final_messages.append(msg)
            else:
                final_messages.append(AIMessage(content=msg.content or "Processando...", tool_calls=[]))
        else:
            final_messages.append(msg)
        i += 1

    return final_messages


def _apply_anthropic_history_cache(history: List[BaseMessage]) -> List[BaseMessage]:
    """
    Adiciona breakpoint de cache (cache_control ephemeral) na penúltima mensagem do histórico
    (final do turno anterior) para que todo o histórico de conversas acumulado seja lido com 90% de desconto.
    """
    if len(history) < 2:
        return history

    new_history = list(history)
    target_idx = len(new_history) - 2
    target_msg = new_history[target_idx]

    # Preserva blocos multimodais (ex.: image_url de tela/webcam) em HumanMessage
    if isinstance(target_msg, HumanMessage) and isinstance(target_msg.content, list):
        has_image = any(
            isinstance(blk, dict) and blk.get("type") in ("image", "image_url")
            for blk in target_msg.content
        )
        if has_image:
            updated_blocks = []
            cache_added = False
            for blk in target_msg.content:
                if isinstance(blk, dict) and blk.get("type") == "text" and not cache_added:
                    new_blk = dict(blk)
                    new_blk["cache_control"] = {"type": "ephemeral"}
                    updated_blocks.append(new_blk)
                    cache_added = True
                else:
                    updated_blocks.append(blk)
            new_history[target_idx] = HumanMessage(
                content=updated_blocks,
                additional_kwargs=getattr(target_msg, "additional_kwargs", {}),
                id=getattr(target_msg, "id", None),
            )
            return new_history

    text = extract_text_from_message(target_msg)
    if not text:
        return history

    cached_content = [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]

    if isinstance(target_msg, AIMessage):
        new_history[target_idx] = AIMessage(
            content=cached_content,
            tool_calls=getattr(target_msg, "tool_calls", []),
            id=getattr(target_msg, "id", None),
        )
    elif isinstance(target_msg, HumanMessage):
        new_history[target_idx] = HumanMessage(
            content=cached_content,
            additional_kwargs=getattr(target_msg, "additional_kwargs", {}),
            id=getattr(target_msg, "id", None),
        )
    elif isinstance(target_msg, ToolMessage):
        new_history[target_idx] = ToolMessage(
            content=cached_content,
            tool_call_id=getattr(target_msg, "tool_call_id", ""),
            id=getattr(target_msg, "id", None),
        )
    return new_history

def extract_text_from_message(data: Any) -> str:
    """
    Extrai texto puro de forma determinística e resiliente a partir de qualquer estrutura:
    - str
    - list (blocos de texto [{'type': 'text', 'text': ...}], comum no Claude/Anthropic)
    - AIMessage / AIMessageChunk / HumanMessage / BaseMessage
    - ChatResult (.generations[0].message.content)
    - dict (ex: {'messages': [...]}, {'content': ...})
    """
    if not data:
        return ""
    if isinstance(data, str):
        # Remove eventuais blocos de pensamento interno <think>...</think> caso presentes
        clean_text = re.sub(r"<think>.*?</think>", "", data, flags=re.DOTALL)
        return clean_text
    if isinstance(data, list):
        parts = []
        for item in data:
            if isinstance(item, str):
                parts.append(extract_text_from_message(item))
            elif isinstance(item, dict):
                # Ignora explicitamente blocos de pensamento interno (Anthropic extended thinking / reasoning)
                if item.get("type") in ["thinking", "reasoning"]:
                    continue
                if item.get("type") == "text":
                    parts.append(extract_text_from_message(item.get("text", "")))
                elif "content" in item:
                    parts.append(extract_text_from_message(item["content"]))
            elif hasattr(item, "text"):
                if getattr(item, "type", "") in ["thinking", "reasoning"]:
                    continue
                parts.append(str(item.text))
            elif hasattr(item, "content"):
                if getattr(item, "type", "") in ["thinking", "reasoning"]:
                    continue
                parts.append(extract_text_from_message(item.content))
        return "".join(parts)
    if hasattr(data, "generations") and data.generations:
        first_gen = data.generations[0]
        if hasattr(first_gen, "message"):
            return extract_text_from_message(first_gen.message.content)
    if hasattr(data, "content"):
        return extract_text_from_message(data.content)
    if isinstance(data, dict):
        if "content" in data:
            return extract_text_from_message(data["content"])
        if "messages" in data and data["messages"]:
            return extract_text_from_message(data["messages"][-1])
    return str(data)


def build_multimodal_human_message(
    text: str,
    image_base64: Optional[str] = None,
    image_media_type: str = "image/jpeg",
    user_id: str = "default",
    chat_id: str = "desktop",
) -> HumanMessage:
    """
    Constrói uma HumanMessage segura com suporte opcional a imagem (Screen/Webcam Vision).
    Evita que dados base64 sejam concatenados em strings de roteamento ou RAG.
    """
    kwargs = {"user_id": user_id, "chat_id": chat_id}
    if not image_base64:
        return HumanMessage(content=text, additional_kwargs=kwargs)

    clean_b64 = str(image_base64).strip()
    if "," in clean_b64 and clean_b64.startswith("data:"):
        clean_b64 = clean_b64.split(",", 1)[1].strip()

    content_blocks = [
        {"type": "text", "text": text},
        {
            "type": "image_url",
            "image_url": {"url": f"data:{image_media_type};base64,{clean_b64}"},
        },
    ]
    return HumanMessage(content=content_blocks, additional_kwargs=kwargs)

# Resolução temporal ciente de fuso horário (America/Sao_Paulo)
_resolve_temporal_context = resolve_temporal_context


def _is_anthropic_model(model: Any) -> bool:
    """Verifica de forma resiliente se o modelo é uma instância ou wrapper do Claude/Anthropic."""
    if _ANTHROPIC_AVAILABLE and isinstance(model, ChatAnthropic):
        return True
    model_name = getattr(model, "model_name", None)
    if isinstance(model_name, str) and "claude" in model_name.lower():
        return True
    model_attr = getattr(model, "model", None)
    if isinstance(model_attr, str) and "claude" in model_attr.lower():
        return True
    return False


def create_chat_model(
    model_name: str,
    temperature: Optional[float] = 0,
    max_tokens: Optional[int] = None,
) -> BaseChatModel:
    """
    Factory polimórfica para instanciação dinâmica de modelos de linguagem (LLMs).
    Suporta arquitetura híbrida multi-provedores (OpenAI, Anthropic Claude) seguindo o Open/Closed Principle (OCP).
    Em caso de chave ausente da Anthropic, realiza fallback gracioso para OpenAI.
    """
    model_name_clean = model_name.strip()
    if max_tokens is None:
        try:
            max_tokens = int(os.getenv("MAEVE_MAX_TOKENS", "4096"))
        except ValueError:
            max_tokens = 4096

    # 1. Provedor Anthropic Claude
    if model_name_clean.lower().startswith("claude"):
        anthropic_api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        if _ANTHROPIC_AVAILABLE and anthropic_api_key:
            logger.info("Inicializando ChatAnthropic com o modelo: %s", model_name_clean)
            # Modelos Claude recentes (Sonnet 5, etc.) depreciaram o parâmetro temperature na API /v1/messages.
            # Omitimos temperature passando None para evitar o erro 400 'temperature is deprecated for this model'.
            return ChatAnthropic(
                model=model_name_clean,
                temperature=None,
                max_tokens=max_tokens,
                api_key=anthropic_api_key,
                streaming=True,
            )
        else:
            fallback_model = os.getenv("MAEVE_SMART_FALLBACK_MODEL", "gpt-4o")
            logger.warning(
                "Modelo Anthropic '%s' configurado, mas ANTHROPIC_API_KEY não foi encontrada "
                "ou biblioteca indisponível. Realizando fallback gracioso para OpenAI (%s).",
                model_name_clean,
                fallback_model,
            )
            return ChatOpenAI(model=fallback_model, temperature=temperature or 0, max_tokens=max_tokens, streaming=True)

    # 2. Provedor OpenAI (GPT-5.6 Luna/Terra/Sol, o1, o3, GPT-4o, etc.)
    logger.info("Inicializando ChatOpenAI com o modelo: %s", model_name_clean)
    openai_kwargs: Dict[str, Any] = {
        "model": model_name_clean,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "streaming": True,
    }

    # Modelos com raciocínio (GPT-5.x, GPT-6.x, Luna, Terra, Sol, o1, o3):
    # No endpoint /v1/chat/completions, tools exigem explicitamente reasoning_effort='none'
    is_reasoning_model = (
        model_name_clean.lower().startswith(("gpt-5", "gpt-6", "o1", "o3"))
        or any(k in model_name_clean.lower() for k in ["luna", "terra", "sol"])
        or os.getenv("MAEVE_FORCE_REASONING_EFFORT_NONE", "false").lower() == "true"
    )
    if is_reasoning_model:
        openai_kwargs["reasoning_effort"] = "none"

    return ChatOpenAI(**openai_kwargs)


class MaeveAgent:
    """
    Orquestrador Central da Maeve (LangGraph StateGraph).
    Responsabilidade Única: Gerenciar a máquina de estados, roteamento por intenção e execução do modelo.
    """
    def __init__(self, checkpointer=None):
        fast_model_name = os.getenv("MAEVE_FAST_MODEL", "gpt-6-luna")
        planner_model_name = os.getenv("MAEVE_PLANNER_MODEL", "gpt-5.6-terra")
        smart_model_name = os.getenv("MAEVE_SMART_MODEL", "claude-sonnet-5-6")

        # Modelos base da Hierarquia Cognitiva Tri-Tier (Sonnet Brain, Terra Brain, Luna Executor)
        self.fast_model_base = create_chat_model(fast_model_name, temperature=0, max_tokens=2048)
        self.planner_model_base = create_chat_model(planner_model_name, temperature=0, max_tokens=2048)
        self.smart_model_base = create_chat_model(smart_model_name, temperature=0, max_tokens=4096)
        self.router_model = create_chat_model(fast_model_name, temperature=0, max_tokens=256)

        # Cache de modelos estáticos legados para compatibilidade
        self.fast_model = self.fast_model_base.bind_tools(ALL_TOOLS)
        self.smart_model = self.smart_model_base.bind_tools(UNIFIED_AGENT_TOOLS)

        self._vector_db = get_vector_db_service()

        # Expansor contextual de queries para RAG com resolução de anáforas (Sprint 23)
        self.query_expander = ContextualQueryExpander()

        # Motor de compactação hierárquica e contínua de memória (Sprint 22)
        self.summarizer = RollingMemorySummarizer(
            llm=self.fast_model_base,
            max_messages_before_summary=int(os.getenv("MAEVE_MAX_MESSAGES_BEFORE_SUMMARY", "16")),
            messages_to_keep=int(os.getenv("MAEVE_MESSAGES_TO_KEEP", "6")),
        )

        # Garante que SEMPRE exista um checkpointer ativo (evita que a máquina de estados fique sem memória)
        if checkpointer is None:
            from langgraph.checkpoint.memory import MemorySaver
            checkpointer = MemorySaver()
            logger.info("Nenhum checkpointer externo fornecido. Inicializando com MemorySaver volátil em memória.")

        self._graph = self._build_graph(checkpointer)

    @staticmethod
    def _is_unified_smart_mode() -> bool:
        """
        Modo Single-Brain Smart (opt-in via MAEVE_TELEGRAM_SMART_ONLY=true):
        Envia 100% dos turnos diretamente ao modelo de fronteira com todas as ferramentas.
        Por padrão (`false`), usa o Roteamento Híbrido 2-Tier (Fast-Path $0 + GPT-6 Luna
        com particionamento de tools para tarefas rotineiras, escalando para Claude Sonnet
        apenas em raciocínio complexo, visão detalhada ou Obsidian denso).
        """
        unified_brain = os.getenv("MAEVE_UNIFIED_BRAIN", "true").lower() == "true"
        smart_only = os.getenv("MAEVE_TELEGRAM_SMART_ONLY", "false").lower() == "true"
        return unified_brain and smart_only

    def _build_graph(self, checkpointer):
        workflow = StateGraph(AgentState)

        workflow.add_node("router", self._router_node)
        workflow.add_node("planner", self._planner_node)
        workflow.add_node("call_model", self._call_model_node)
        workflow.add_node("tools", tool_node)

        if self._is_unified_smart_mode():
            # Ciclo Single-Brain ReAct puro (idêntico ao Antigravity MCP):
            # zero chamada extra de roteamento e zero contaminação por inércia de domínio.
            workflow.set_entry_point("call_model")
        else:
            workflow.set_entry_point("router")
            workflow.add_conditional_edges(
                "router",
                lambda x: "planner" if (x.get("routing_metadata") or {}).get("plan_required") else "call_model"
            )
            workflow.add_edge("planner", "call_model")

        workflow.add_conditional_edges(
            "call_model",
            lambda x: "tools" if x['messages'][-1].tool_calls else END
        )
        workflow.add_edge("tools", "call_model")

        return workflow.compile(checkpointer=checkpointer)

    async def _router_node(self, state: AgentState) -> Dict[str, Any]:
        """
        Classifica a intenção (domínio), complexidade do pedido e necessidade de planejamento estratégico (Sonnet)
        considerando o contexto conversacional recente, precedência de entidades e inércia de domínio.
        Preenche AgentState.current_intent, AgentState.active_domain, AgentState.routing_metadata e reseta AgentState.plan.
        """
        messages = state.get('messages', [])
        last_msg = next((m for m in reversed(messages) if isinstance(m, HumanMessage)), None)
        if not last_msg:
            return {
                "current_intent": "chat",
                "active_domain": state.get("active_domain", "chat"),
                "routing_metadata": {"model": "fast", "complexity": 1, "domain": "chat", "reason": "No human message", "plan_required": False, "clarification_needed": False},
                "plan": None,
            }

        last_text = extract_text_from_message(last_msg)
        text_clean = last_text.strip().lower()
        active_domain = state.get("active_domain") or state.get("current_intent")

        # Encontra a última mensagem da Maeve (assistente) antes da mensagem humana atual
        last_ai_msg = None
        for m in reversed(messages):
            if isinstance(m, AIMessage):
                last_ai_msg = m
                break

        ai_text = extract_text_from_message(last_ai_msg).lower() if last_ai_msg else ""

        # 1. Precedência de Entidade Explícita:
        # Se o usuário cita expressamente a plataforma, elimina qualquer ambiguidade de palavras comuns (ex: "notas" com "TickTick")
        has_ticktick = any(k in text_clean for k in ["ticktick", "tick tick", "mcp ticktick"])
        has_obsidian = any(k in text_clean for k in ["obsidian", "vault", "segundo cérebro", "second brain"])

        # Identificação de comandos diretos de criação (não confundir com confirmações curtas)
        is_direct_note_creation = any(text_clean.startswith(p) for p in ["cria uma nota", "criar uma nota", "crie uma nota", "anota aí", "anota isso", "anota que", "nova nota"])
        is_direct_task_creation = any(text_clean.startswith(p) for p in ["cria uma tarefa", "criar uma tarefa", "crie uma tarefa", "agenda uma tarefa", "nova tarefa", "agenda aí", "agenda para"])

        # 2. Heurística Contextual de Confirmação:
        # Aplica-se APENAS se a Maeve tiver feito uma pergunta/proposta no turno anterior E a resposta for curta (ack)
        has_pending_question = bool(last_ai_msg and ("?" in ai_text or any(p in ai_text for p in ["quer que", "deseja que", "posso criar", "posso salvar", "posso agendar", "posso registrar", "devo criar", "devo salvar"])))
        is_short_ack = len(text_clean) <= 35
        confirmation_patterns = r"^(sim|pode|pode criar|pode salvar|pode fazer|faz isso|cria|salva|bora|manda bala|manda ver|com certeza|claro|por favor|confirmo|positivo|ok|ok pode|vai em frente|perfeito|fechado|isso|beleza|show)[\.\!\?]*$"
        is_confirmation = has_pending_question and is_short_ack and (
            bool(re.match(confirmation_patterns, text_clean)) or any(text_clean.startswith(p) for p in ["sim,", "pode ", "faz ", "ok "])
        )

        if is_confirmation and last_ai_msg:
            if has_obsidian or (any(k in ai_text for k in ["obsidian", "vault", "segundo cérebro", "second brain", "salvar esse", "salvar isso", "documentar"]) and not has_ticktick):
                logger.info("[Router Contextual]: Confirmação para ação de Obsidian detectada -> KNOWLEDGE / FAST (Luna)")
                return {
                    "current_intent": "knowledge",
                    "active_domain": "knowledge",
                    "routing_metadata": {
                        "complexity": 1,
                        "model": "fast",
                        "domain": "knowledge",
                        "reason": "Escrita operacional de nota no Obsidian a partir de contexto prévio (Luna)",
                        "plan_required": False,
                        "clarification_needed": False,
                    },
                    "plan": None,
                }
            if has_ticktick or (any(k in ai_text for k in ["tarefa", "task", "ticktick", "agendar", "backlog", "time-blocking"]) and not has_obsidian):
                logger.info("[Router Contextual]: Confirmação para ação de Tarefa detectada -> TASKS / FAST (Luna)")
                return {
                    "current_intent": "tasks",
                    "active_domain": "tasks",
                    "routing_metadata": {
                        "complexity": 1,
                        "model": "fast",
                        "domain": "tasks",
                        "reason": "Confirmação contextual do usuário para tarefa no TickTick",
                        "plan_required": False,
                        "clarification_needed": False,
                    },
                    "plan": None,
                }
            if any(k in ai_text for k in ["lembrete", "lembrar", "notificar"]) and not has_obsidian and not has_ticktick:
                logger.info("[Router Contextual]: Confirmação para ação de Lembrete detectada -> REMINDERS / FAST (Luna)")
                return {
                    "current_intent": "reminders",
                    "active_domain": "reminders",
                    "routing_metadata": {
                        "complexity": 1,
                        "model": "fast",
                        "domain": "reminders",
                        "reason": "Confirmação contextual do usuário para agendar lembrete",
                        "plan_required": False,
                        "clarification_needed": False,
                    },
                    "plan": None,
                }

        # 3. Heurística Fast-Path Camada 0: O(1) custo $0 (<1ms) antes de qualquer chamada de roteador LLM
        has_attached_image = isinstance(last_msg.content, list) and any(
            isinstance(blk, dict) and blk.get("type") in ("image", "image_url")
            for blk in last_msg.content
        )
        explicit_smart_re = re.compile(
            r"\b(usa\s+o\s+sonnet|modo\s+smart|pensa\s+fundo|analisa\s+a\s+fundo|"
            r"arquitetura|demonstra[çc][ãa]o|dedu[çc][ãa]o\s+matem[áa]tica|"
            r"prova\s+matem[áa]tica|refator[ae]|code\s*review|deep\s*research)\b",
            re.IGNORECASE,
        )
        is_explicit_smart = bool(explicit_smart_re.search(text_clean))

        if has_attached_image:
            logger.info("[Router Fast-Path]: Imagem anexada (Screen/Webcam Vision) -> GENERAL / SMART (Sonnet)")
            return {
                "current_intent": "general",
                "active_domain": "general",
                "routing_metadata": {
                    "complexity": 4,
                    "model": "smart",
                    "domain": "general",
                    "brain": "sonnet",
                    "reason": "Entrada multimodal com imagem anexada (Visão)",
                    "plan_required": False,
                    "clarification_needed": False,
                },
                "brain": "sonnet",
                "plan": None,
            }

        greeting_patterns = r"^(oi|olá|ola|bom dia|boa tarde|boa noite|valeu|obrigado|tchau|até mais|falou|ok|show|beleza|blz)(\s+(maeve|tudo bem|td bem))?[\.\!\?]*$"

        if not has_pending_question and re.match(greeting_patterns, text_clean):
            print(f"[Router Fast-Path]: Mensagem simples ('{text_clean[:30]}') -> Usando FAST sem chamar LLM.")
            return {
                "current_intent": "chat",
                "active_domain": active_domain or "chat",
                "routing_metadata": {
                    "complexity": 1,
                    "model": "fast",
                    "domain": "chat",
                    "brain": "none",
                    "reason": "Heuristic fast-path: trivial query/greeting",
                    "plan_required": False,
                    "clarification_needed": False,
                },
                "brain": "none",
                "plan": None,
            }

        smarthome_fast_re = re.compile(
            r"\b(acend[aeio]|apag[aeo]|interruptor(?:es)?|luz(?:es)?|l[âa]mpada(?:s)?|"
            r"aspirador|rob[ôo]\s+aspirador|xiaomi|zinnia|hisense|lava\s+e\s+seca|"
            r"lavadora|m[áa]quina\s+de\s+lavar|home\s+assistant|dispositivos?\s+inteligentes?|smart\s*home)\b",
            re.IGNORECASE,
        )
        if not has_obsidian and not has_ticktick and not is_explicit_smart and smarthome_fast_re.search(text_clean):
            logger.info("[Router Fast-Path]: Comando Smart Home detectado -> SMARTHOME / FAST (4 tools)")
            return {
                "current_intent": "smarthome",
                "active_domain": "smarthome",
                "routing_metadata": {
                    "complexity": 1,
                    "model": "fast",
                    "domain": "smarthome",
                    "brain": "none",
                    "reason": "Deterministic fast-path: Smart Home (Home Assistant)",
                    "plan_required": False,
                    "clarification_needed": False,
                },
                "brain": "none",
                "plan": None,
            }

        desktop_fast_re = re.compile(
            r"\b(spotify|toca(?:r)?\s+(?:uma\s+|a\s+)?|coloca(?:r)?\s+(?:uma\s+)?m[úu]sica|"
            r"p[õo]e\s+(?:uma\s+)?m[úu]sica|pr[óo]xima\s+(?:m[úu]sica|faixa)|faixa\s+anterior|"
            r"pausa(?:r)?\s+(?:a\s+)?m[úu]sica|aumenta(?:r)?\s+(?:o\s+)?volume|diminui(?:r)?\s+(?:o\s+)?volume|"
            r"muta(?:r)?|abr[aei]r?\s+(?:o\s+|a\s+)?(?:spotify|obsidian|chrome|edge|vscode|vs\s*code|calculadora|bloco\s+de\s+notas|terminal|explorer)|"
            r"processos?\s+abertos?|janelas?\s+abertas?|o\s+que\s+est[áa]\s+aberto)\b",
            re.IGNORECASE,
        )
        if not has_obsidian and not has_ticktick and not is_explicit_smart and desktop_fast_re.search(text_clean):
            logger.info("[Router Fast-Path]: Comando Desktop/Mídia detectado -> DESKTOP / FAST (6 tools)")
            return {
                "current_intent": "desktop",
                "active_domain": "desktop",
                "routing_metadata": {
                    "complexity": 1,
                    "model": "fast",
                    "domain": "desktop",
                    "brain": "none",
                    "reason": "Deterministic fast-path: Desktop / Spotify / Media",
                    "plan_required": False,
                    "clarification_needed": False,
                },
                "brain": "none",
                "plan": None,
            }

        # 4. Construção de Contexto Multi-Turn (Thread History para Inércia)
        recent_turns = []
        for m in messages[-7:-1]:
            role = "Erik" if isinstance(m, HumanMessage) else "Maeve"
            t = extract_text_from_message(m).strip()
            if t:
                recent_turns.append(f"- {role}: {t[:250]}")
        thread_context = "\n".join(recent_turns) if recent_turns else "[Início de nova conversa]"

        routing_prompt = f"""
        Analise o pedido do usuário abaixo considerando a conversa recente, a inércia do tópico e precedência de entidades.
        Responda APENAS em JSON estrito no formato:
        {{
            "complexity": int (1 a 5),
            "model": "fast" | "smart",
            "domain": "tasks" | "knowledge" | "search" | "reminders" | "chat" | "general",
            "reason": "string curta",
            "plan_required": true | false,
            "clarification_needed": true | false
        }}

        # DEFINIÇÕES DE DOMÍNIO:
        - tasks: TickTick, gerenciamento de afazeres, tarefas operacionais, subtarefas, projetos, prazos, prioridades, status de conclusão, time-blocking.
        - knowledge: Obsidian Vault, criação e gestão de notas de conhecimento, registros de reuniões, ideias, estudos, documentação técnica, pastas do Vault, Segundo Cérebro.
        - search: Pesquisa na web via Tavily, notícias, fatos em tempo real, deep research.
        - reminders: Lembretes pontuais no Telegram ("me lembra amanhã às 10h").
        - chat: Conversas reflexivas, saudações, bate-papo sem ferramentas.
        - general: Solicitações que combinam múltiplos domínios ou continuam fluxos anteriores.

        # REGRAS MANDATÓRIAS DE DOMÍNIO & INÉRCIA:
        1. PRECEDÊNCIA DE ENTIDADE EXPLÍCITA:
           - Se o usuário cita 'TickTick', 'no TickTick', 'do TickTick', 'MCP do TickTick', o domínio É OBRIGATORIAMENTE 'tasks'.
           - Se o usuário cita 'Obsidian', 'no Vault', 'Segundo Cérebro', o domínio É OBRIGATORIAMENTE 'knowledge'.
           - NUNCA envie um pedido citando 'TickTick' para 'knowledge', mesmo que contenha a palavra 'notas' ou 'caderno'.
           - NUNCA envie um pedido citando 'Obsidian' para 'tasks'.

        2. NOTAS vs TAREFAS (DISTINÇÃO SEMÂNTICA):
           - Comandos como 'cria uma nota sobre...', 'anota isso...', 'registra essa reflexão/reunião/estudo', 'salva uma nota com...' referem-se à base de conhecimento do Obsidian Vault (domínio 'knowledge'), exceto se o usuário citar expressamente 'TickTick'.
           - Comandos como 'cria uma tarefa...', 'agenda para as 15h', 'adiciona na minha lista de afazeres', 'conclui a tarefa' referem-se ao gerenciador de tarefas (domínio 'tasks').

        3. INÉRCIA CONVERSACIONAL (CONTINUIDADE DE TÓPICO):
           - Inércia Atual da Thread: '{active_domain or 'Nenhum'}'
           - Se a conversa recente estava tratando de tarefas, projetos ou itens no TickTick (Inércia = 'tasks') e a mensagem atual continua operando ou consultando afazeres/tarefas sem citar outra ferramenta (ex: 'me traz tudo que tem na lista notas', 'muda a prioridade', 'agenda pra amanhã', 'conclui essa'), MANTENHA o domínio 'tasks'.
           - A inércia de 'tasks' NÃO deve capturar novos comandos de criação de notas de conhecimento (ex: 'cria uma nota sobre...', 'anota o resumo'), que pertencem a 'knowledge'.
           - Se a conversa recente tratava do Vault/Obsidian e o usuário fala de notas/páginas/pastas, mantenha 'knowledge'.

        4. DESAMBIGUAÇÃO PROATIVA:
           - Se for um primeiro turno (sem inércia prévia) e a mensagem for ambígua entre plataformas (ex: 'o que tem em notas?' ou 'mostra minhas notas' sem especificar se é a lista de notas do TickTick ou as notas do Obsidian Vault), responda:
             "domain": "chat",
             "clarification_needed": true,
             "reason": "Ambiguidade entre lista de notas do TickTick e notas do Obsidian Vault"

        # Histórico Recente da Thread (Últimos Turnos):
{thread_context}

        # Pedido Atual do Usuário:
        "{last_text}"
        """

        try:
            raw_decision = await self.router_model.ainvoke(routing_prompt, config={"tags": ["router_llm"]})
            content_str = str(raw_decision.content).strip()

            json_match = re.search(r"\{.*?\}", content_str, re.DOTALL)
            if json_match:
                decision = json.loads(json_match.group(0))
            else:
                clean_json = content_str.replace("```json", "").replace("```", "").strip()
                decision = json.loads(clean_json)

            if not isinstance(decision, dict) or "model" not in decision:
                decision = {"complexity": 1, "model": "fast", "domain": "general", "reason": "Formato não-padrão", "plan_required": False, "clarification_needed": False}

            domain: IntentDomain = decision.get("domain", "general")

            # Trava determinística de precedência de entidade explícita
            if has_ticktick and not has_obsidian:
                domain = "tasks"
                decision["domain"] = "tasks"
                decision["reason"] = "Precedência determinística de entidade TickTick"
            elif has_obsidian and not has_ticktick:
                domain = "knowledge"
                decision["domain"] = "knowledge"
                decision["reason"] = "Precedência determinística de entidade Obsidian"
            elif has_obsidian and has_ticktick:
                domain = "general"
                decision["domain"] = "general"
                decision["reason"] = "Operação híbrida envolvendo TickTick e Obsidian"
            elif is_direct_note_creation and not has_ticktick and domain == "tasks":
                logger.info("[Router]: Correção determinística: criação de nota não deve ser aprisionada em 'tasks' -> KNOWLEDGE")
                domain = "knowledge"
                decision["domain"] = "knowledge"
                decision["reason"] = "Criação de nota direcionada para o Obsidian (knowledge)"
            elif is_direct_task_creation and not has_obsidian and domain == "knowledge":
                logger.info("[Router]: Correção determinística: criação de tarefa não deve ser aprisionada em 'knowledge' -> TASKS")
                domain = "tasks"
                decision["domain"] = "tasks"
                decision["reason"] = "Criação de tarefa direcionada para o TickTick (tasks)"

            # Hierarquia Cognitiva Tri-Tier & Single-Brain Unified ReAct (Sprint 23):
            # 1. 'sonnet': Alta complexidade (>=4), síntese do Obsidian/knowledge, raciocínio teórico
            #    - Se MAEVE_UNIFIED_BRAIN=true (padrão 2.0), plan_required=False: o Sonnet assume o ciclo
            #      ReAct diretamente no call_model_node com ferramentas, sem degradação na passagem para Luna.
            #    - Se MAEVE_UNIFIED_BRAIN=false (legado), plan_required=True: Sonnet gera plano e Luna executa.
            # 2. 'terra': Domínio 'tasks' (TickTick), planejamento diário, rotina, complexidade intermediária (1 a 3)
            # 3. 'none': Fast-path (saudações e confirmações curtas de turno anterior)
            unified_brain = os.getenv("MAEVE_UNIFIED_BRAIN", "true").lower() == "true"

            if is_confirmation:
                brain = "none"
                plan_required = False
            elif domain == "knowledge" or decision.get("complexity", 1) >= 4 or is_explicit_smart:
                brain = "sonnet"
                plan_required = not unified_brain
            elif not unified_brain and (domain == "tasks" or decision.get("complexity", 1) >= 2 or bool(decision.get("plan_required", False))):
                brain = "terra"
                plan_required = True
            else:
                # Modo 2-Tier moderno (MAEVE_UNIFIED_BRAIN=true): tarefas simples/rotineiras executam
                # diretamente no Fast (GPT-6 Luna) sem double-hop de Planner.
                brain = "none"
                plan_required = False

            decision["brain"] = brain
            decision["plan_required"] = plan_required
            decision["clarification_needed"] = bool(decision.get("clarification_needed", False))

            print(f"[Router]: Complexidade {decision.get('complexity', 1)} | Domínio: {domain.upper()} (Inércia: {active_domain}) | Brain: {brain.upper()} | Plan: {plan_required} | Clarify: {decision['clarification_needed']} -> {str(decision.get('model', 'fast')).upper()} ({decision.get('reason', '')})")

            new_active_domain = domain if domain in ["tasks", "knowledge", "search", "reminders"] else (active_domain or "general")

            return {
                "current_intent": domain,
                "active_domain": new_active_domain,
                "routing_metadata": decision,
                "brain": brain,
                "plan": None,
            }
        except Exception as e:
            print(f"[Router Warning]: Erro no Router: {e}. Defaulting to Fast/General.")
            unified_brain = os.getenv("MAEVE_UNIFIED_BRAIN", "true").lower() == "true"
            fallback_domain = "tasks" if has_ticktick else ("knowledge" if (has_obsidian or is_direct_note_creation) else (active_domain or "general"))
            fallback_brain = "sonnet" if fallback_domain == "knowledge" else ("terra" if fallback_domain == "tasks" else "none")
            fallback_plan_required = (fallback_brain == "terra") or (fallback_brain == "sonnet" and not unified_brain)
            return {
                "current_intent": fallback_domain,
                "active_domain": fallback_domain,
                "routing_metadata": {"model": "fast", "complexity": 1, "domain": fallback_domain, "brain": fallback_brain, "reason": "Fallback due to error", "plan_required": fallback_plan_required, "clarification_needed": False},
                "brain": fallback_brain,
                "plan": None,
            }

    async def _planner_node(self, state: AgentState) -> Dict[str, Any]:
        """
        Nó de Planejamento da Hierarquia Cognitiva Tri-Tier:
        - Claude Sonnet: Frontier Brain para tarefas de alta complexidade (>=4) e síntese densa do Obsidian Vault.
        - GPT-5.6 Terra: Operational Brain para planejamento de tarefas do TickTick, rotina e operações do dia a dia.
        O plano estruturado gerado é repassado ao nó 'call_model' (Luna) para execução física das ferramentas.
        """
        brain = state.get("brain") or (state.get("routing_metadata") or {}).get("brain", "terra")
        if brain == "sonnet":
            planner_model = self.smart_model_base
            brain_name = "Sonnet (Frontier Brain)"
        else:
            planner_model = self.planner_model_base
            brain_name = "Terra (Operational Brain)"

        messages = state.get("messages", [])
        pruned_messages = prune_tool_messages(messages)
        compacted_messages = await self.summarizer.compact_history(pruned_messages)
        final_messages = _sanitize_message_history(compacted_messages, limit=20)
        user_msg = next((m for m in reversed(final_messages) if isinstance(m, HumanMessage)), None)
        user_query = extract_text_from_message(user_msg) if user_msg else ""

        # Contexto do Obsidian com Contextual Query Expansion (Sprint 23) e corte de score cossenoidal
        current_intent = state.get("current_intent") or "general"
        should_search_rag = bool(user_query) and current_intent in ["knowledge", "general", "chat"]
        if should_search_rag:
            expanded_query = self.query_expander.expand_query(str(user_query), final_messages[:-1])
            context_docs = await self._vector_db.search_context(expanded_query, limit=3, score_threshold=0.68)
        else:
            context_docs = []
        context_str = "\n".join([
            f"- {doc['metadata'].get('title', 'Nota')}: {doc['content'][:800]}" for doc in context_docs
        ])

        temporal = _resolve_temporal_context()
        session_context = state.get("session_context")
        if not session_context and user_msg:
            try:
                u_id = user_msg.additional_kwargs.get("user_id", "unknown")
                session_service = get_session_service()
                session_context = await session_service.get_living_session_context(user_id=u_id)
            except Exception as e:
                logger.warning("Falha ao obter living session context no planner: %s", e)

        static_prompt, dynamic_prompt = get_planner_prompt_parts(
            obsidian_context=context_str or "[Nenhuma nota prévia diretamente relacionada]",
            session_context=session_context,
            **temporal,
        )

        is_anthropic = _is_anthropic_model(planner_model)

        if is_anthropic:
            system_message = SystemMessage(
                content=[
                    {
                        "type": "text",
                        "text": static_prompt,
                        "cache_control": {"type": "ephemeral"}
                    },
                    {
                        "type": "text",
                        "text": dynamic_prompt
                    }
                ]
            )
        else:
            system_message = SystemMessage(content=f"{static_prompt}\n\n{dynamic_prompt}")

        history = [m for m in final_messages if not isinstance(m, SystemMessage)]
        if is_anthropic and len(history) >= 2:
            history = _apply_anthropic_history_cache(history)

        prompt_messages = [system_message] + history

        try:
            logger.info("🧠 [Planner Node]: Invocando Cérebro %s...", brain_name)
            response = await planner_model.ainvoke(prompt_messages)
            plan_text = extract_text_from_message(response).strip()
            logger.info("✅ [Planner Node]: Plano gerado com sucesso pelo %s (%d caracteres).", brain_name, len(plan_text))
            return {"plan": plan_text}
        except Exception as e:
            logger.error("❌ Erro no Planner Node (%s): %s. Prosseguindo sem plano prévio...", brain_name, e)
            return {"plan": None}

    async def _call_model_node(self, state: AgentState) -> Dict[str, Any]:
        """
        Executa o ciclo ReAct com Anthropic Prompt Caching (90% desconto no bloco estático,
        catálogo de ferramentas e histórico).
        - Modo Padrão (Single-Brain Smart / Paridade Antigravity MCP): usa sempre `smart_model_base`
          com catálogo unificado (`UNIFIED_AGENT_TOOLS`) e busca semântica sob demanda via `memory_search`.
        - Modo Legado (`MAEVE_UNIFIED_BRAIN=false`): preserva roteamento Tri-Tier com tool binding por domínio.
        """
        routing = state.get("routing_metadata") or {"model": "smart", "domain": "general"}
        current_intent = state.get("current_intent") or routing.get("domain", "general")
        brain = state.get("brain") or routing.get("brain", "sonnet")
        unified_brain = os.getenv("MAEVE_UNIFIED_BRAIN", "true").lower() == "true"
        unified_smart = self._is_unified_smart_mode()

        if (
            unified_smart
            or os.getenv("MAEVE_ALWAYS_USE_SMART_FOR_EXECUTION", "false").lower() == "true"
            or (unified_brain and brain == "sonnet")
        ):
            base_model = self.smart_model_base
        else:
            base_model = self.fast_model_base

        is_anthropic = _is_anthropic_model(base_model)

        # 1. Tool Binding com Particionamento por Domínio (evita Tool Bloat) e Anthropic Tool Caching
        if unified_smart:
            active_tools = get_unified_agent_tools()
        else:
            active_tools = get_tools_for_routed_domain(current_intent)

        if active_tools:
            if is_anthropic and _ANTHROPIC_AVAILABLE:
                from langchain_anthropic.chat_models import convert_to_anthropic_tool
                formatted_tools = [convert_to_anthropic_tool(t) for t in active_tools]
                # Breakpoint de Cache: marca a última ferramenta ativa com cache_control ephemeral
                formatted_tools[-1]["cache_control"] = {"type": "ephemeral"}
                llm = base_model.bind(tools=formatted_tools)
            else:
                llm = base_model.bind_tools(active_tools)
        else:
            llm = base_model

        # 2. Poda de Tool Messages e Compactação Hierárquica de Histórico da Sessão Atual
        active_tier = "fast" if base_model == self.fast_model_base else "smart"
        history_limit = 12 if active_tier == "fast" else 24
        pruned_messages = prune_tool_messages(state['messages'])
        compacted_messages = await self.summarizer.compact_history(pruned_messages)
        session_summary, non_summary_messages = RollingMemorySummarizer.extract_existing_summary(compacted_messages)
        final_messages = _sanitize_message_history(non_summary_messages, limit=history_limit)

        # 3. Extração de Contexto do Usuário
        user_msg = next((m for m in reversed(final_messages) if isinstance(m, HumanMessage)), None)
        user_id = user_msg.additional_kwargs.get("user_id", "unknown") if user_msg else "unknown"
        chat_id = user_msg.additional_kwargs.get("chat_id", "unknown") if user_msg else "unknown"
        last_query = extract_text_from_message(user_msg) if user_msg else ""

        # 4. RAG Sob Demanda (padrão Antigravity MCP: sem auto-RAG cego contaminando mensagens)
        # Se MAEVE_AUTO_RAG=true for ativado explicitamente, mantém busca automática legada.
        auto_rag_enabled = os.getenv("MAEVE_AUTO_RAG", "false").lower() == "true"
        context_docs = []
        if auto_rag_enabled and last_query:
            clean_q = str(last_query).strip().lower()
            is_trivial = len(clean_q) < 5 or clean_q in ["oi", "olá", "ola", "bom dia", "boa tarde", "boa noite", "valeu", "ok"]
            if not is_trivial and (current_intent in ["knowledge", "general", "chat"] or len(str(last_query).split()) >= 3):
                expanded_query = self.query_expander.expand_query(str(last_query), final_messages[:-1])
                context_docs = await self._vector_db.search_context(expanded_query, limit=3, score_threshold=0.68)

        context_str = "\n".join([
            f"- {doc['metadata'].get('title', 'Nota')}: {doc['content'][:1000]}" for doc in context_docs
        ])

        # 5. Compilação de Contexto Temporal e System Prompt
        plan = state.get("plan")
        plan_directive = ""
        if plan:
            plan_directive = (
                "\n\n# PLANO ESTRATÉGICO DA STAFF (CLAUDE SONNET):\n"
                "O cérebro estratégico (Sonnet) analisou a solicitação e elaborou o seguinte plano de ação estruturado:\n"
                f"{plan}\n\n"
                "## DIRETRIZES MANDATÓRIAS DE EXECUÇÃO:\n"
                "1. Sua missão é colocar esse plano em prática de forma autônoma e silenciosa.\n"
                "2. Se o plano determinar ações em ferramentas (criar projeto no TickTick, criar tarefas/subtarefas em lote, "
                "criar notas no Obsidian com LaTeX MathJax, buscar na web, etc.), execute as ferramentas necessárias silenciosamente.\n"
                "3. Para criação de múltiplas tarefas no TickTick, utilize preferencialmente a ferramenta 'batch_create_ticktick_tasks'.\n"
                "4. Se o plano prescrever a criação de um projeto no TickTick seguido de tarefas, primeiro crie o projeto via 'create_ticktick_project' "
                "para obter o ID do projeto e em seguida adicione as tarefas associadas a ele.\n"
                "5. Após a execução física das ferramentas (ou se o pedido for puramente conceitual/explicativo), "
                "entregue ao Erik uma resposta final amigável, clara e concisa em 1 a 3 parágrafos no tom de dev peer brasileira da Maeve, "
                "confirmando o que foi realizado ou apresentando os pontos-chave sem expor o monólogo interno."
            )

        temporal = _resolve_temporal_context()
        session_context = state.get("session_context")
        if not session_context:
            try:
                session_service = get_session_service()
                session_context = await session_service.get_living_session_context(user_id=user_id)
            except Exception as e:
                logger.warning("Falha ao obter living session context no call_model: %s", e)

        static_prompt, dynamic_prompt = get_system_prompt_parts(
            tier=active_tier,
            user_id=user_id,
            chat_id=chat_id,
            obsidian_context=context_str,
            session_context=session_context,
            **temporal,
        )

        # Injeta o resumo consolidado da sessão atual (antes era descartado no filtro de SystemMessage!)
        if session_summary:
            dynamic_prompt += (
                "\n\n# RESUMO CONSOLIDADO DESTA SESSÃO:\n"
                f"<resumo_sessao_consolidada>\n{session_summary}\n</resumo_sessao_consolidada>"
            )

        if plan_directive:
            dynamic_prompt += plan_directive

        routing_meta = state.get("routing_metadata") or {}
        if routing_meta.get("clarification_needed"):
            clarification_directive = (
                "\n\n# PROTOCOLO DE DESAMBIGUAÇÃO ATIVA:\n"
                "Foi detectada ambiguidade real no pedido do Erik (por exemplo, dúvida se o pedido refere-se a notas/conhecimento no Obsidian Vault ou a uma lista/tarefas no TickTick).\n"
                "NÃO tente adivinhar ou executar ferramentas no escuro.\n"
                "Pergunte educadamente, de forma acolhedora, humana e direta em 1 a 2 parágrafos curtos para o Erik esclarecer exatamente em qual plataforma ou lista ele deseja atuar."
            )
            dynamic_prompt += clarification_directive

        if is_anthropic:
            # Anthropic Prompt Caching: Estrutura o SystemMessage em blocos com cache_control no bloco estático (>1024 tokens)
            system_message = SystemMessage(
                content=[
                    {
                        "type": "text",
                        "text": static_prompt,
                        "cache_control": {"type": "ephemeral"}
                    },
                    {
                        "type": "text",
                        "text": dynamic_prompt
                    }
                ]
            )
        else:
            system_message = SystemMessage(content=f"{static_prompt}\n\n{dynamic_prompt}")

        # 6. Invocação com Fallback Resiliente e Cache de Histórico
        history = [m for m in final_messages if not isinstance(m, SystemMessage)]
        if is_anthropic and len(history) >= 2:
            history = _apply_anthropic_history_cache(history)

        prompt_messages = [system_message] + history

        try:
            response = await llm.ainvoke(prompt_messages, config={"tags": ["maeve_response_llm"]})
            usage = getattr(response, "usage_metadata", None) or {}
            in_tok = usage.get("input_tokens", "?")
            out_tok = usage.get("output_tokens", "?")
            in_details = usage.get("input_token_details") or {}
            cached_tok = in_details.get("cache_read", in_details.get("cached_tokens", 0))
            model_label = getattr(base_model, "model_name", None) or getattr(base_model, "model", active_tier)
            logger.info(
                "💰 [LLM Usage] tier=%s | domain=%s | model=%s | tools=%d | in=%s | cached=%s | out=%s",
                active_tier,
                current_intent,
                model_label,
                len(active_tools),
                in_tok,
                cached_tok,
                out_tok,
            )
            return {"messages": [response]}
        except Exception as e:
            err_msg = str(e)
            logger.error("❌ Erro na invocação LLM: %s", err_msg)

            # Recuperação adaptativa caso o modelo OpenAI rejeite reasoning_effort com tools
            if "reasoning_effort" in err_msg:
                logger.info("Detectada restrição de reasoning_effort com ferramentas. Reconfigurando para reasoning_effort='none'...")
                try:
                    if hasattr(base_model, "model_copy"):
                        retry_base = base_model.model_copy(update={"reasoning_effort": "none"})
                        retry_llm = retry_base.bind_tools(active_tools) if active_tools else retry_base
                        return {"messages": [await retry_llm.ainvoke(prompt_messages, config={"tags": ["maeve_response_llm"]})]}
                except Exception as retry_err:
                    logger.warning("Falha na recuperação de reasoning_effort: %s", retry_err)

            # Recuperação adaptativa caso o provedor (ex: Anthropic) rejeite temperature
            if "temperature" in err_msg.lower():
                logger.info("Detectada restrição de temperature no modelo. Reconfigurando com temperature=None...")
                try:
                    if hasattr(base_model, "model_copy"):
                        retry_base = base_model.model_copy(update={"temperature": None})
                        retry_llm = retry_base.bind_tools(active_tools) if active_tools else retry_base
                        return {"messages": [await retry_llm.ainvoke(prompt_messages, config={"tags": ["maeve_response_llm"]})]}
                except Exception as retry_err:
                    logger.warning("Falha na recuperação de temperature: %s", retry_err)

            if "400" in err_msg:
                last_human = next((m for m in reversed(history) if isinstance(m, HumanMessage)), None)
                fallback_history = [last_human] if last_human else []
                return {"messages": [await base_model.ainvoke([system_message] + fallback_history, config={"tags": ["maeve_response_llm"]})]}
            raise e

    async def run_stream(self, user_input: Any, thread_id: str = "default-thread", session_context: Optional[str] = None):
        """Retorna stream de eventos para visualização e feedback no Telegram."""
        recursion_limit = int(os.getenv("MAEVE_RECURSION_LIMIT", "100"))
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": recursion_limit}
        input_msg = user_input if not isinstance(user_input, str) else ("user", user_input)
        input_state: Dict[str, Any] = {"messages": [input_msg]}
        if session_context:
            input_state["session_context"] = session_context

        async for event in self._graph.astream_events(input_state, config=config, version="v2"):
            yield event

    async def run(self, user_input: Any, thread_id: str = "default-thread", session_context: Optional[str] = None) -> str:
        """Execução direta assíncrona retornando a resposta em texto."""
        recursion_limit = int(os.getenv("MAEVE_RECURSION_LIMIT", "100"))
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": recursion_limit}
        input_msg = user_input if not isinstance(user_input, str) else ("user", user_input)
        input_state: Dict[str, Any] = {"messages": [input_msg]}
        if session_context:
            input_state["session_context"] = session_context
        result = await self._graph.ainvoke(input_state, config=config)
        for m in reversed(result.get("messages", [])):
            txt = extract_text_from_message(m)
            if txt:
                return txt
        return "Processado."

    async def get_thread_messages(self, thread_id: str) -> List[BaseMessage]:
        """Recupera o histórico de mensagens de uma thread via API oficial do LangGraph."""
        try:
            config = {"configurable": {"thread_id": thread_id}}
            snapshot = await self._graph.aget_state(config)
            if snapshot and getattr(snapshot, "values", None):
                return list(snapshot.values.get("messages", []))
        except Exception as e:
            logger.warning("Não foi possível ler estado da thread '%s': %s", thread_id, e)
        return []
