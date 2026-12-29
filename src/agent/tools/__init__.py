from typing import List, Dict, Any, Optional
from langchain_core.tools import BaseTool

from src.agent.tools.task_tools import (
    complete_ticktick_task,
    reschedule_ticktick_task,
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
    create_focus_block,
    TASK_TOOLS,
)
from src.agent.tools.knowledge_tools import (
    create_obsidian_note,
    list_obsidian_folders,
    delete_obsidian_item,
    move_obsidian_item,
    cleanup_empty_obsidian_folders,
    list_obsidian_notes,
    get_obsidian_note_details,
    get_obsidian_note_content,
    sync_obsidian_knowledge,
    log_cultural_review,
    log_daily_journal,
    log_user_insight,
    KNOWLEDGE_TOOLS,
)
from src.agent.tools.reminder_tools import (
    set_reminder,
    list_active_reminders,
    REMINDER_TOOLS,
)
from src.agent.tools.search_tools import (
    web_search,
    deep_research,
    SEARCH_TOOLS,
)

CHAT_TOOLS: List[BaseTool] = []

ALL_TOOLS: List[BaseTool] = (
    TASK_TOOLS + KNOWLEDGE_TOOLS + REMINDER_TOOLS + SEARCH_TOOLS
)

# Registro dinâmico de ferramentas por domínio de intenção
DOMAIN_TOOL_REGISTRY: Dict[str, List[BaseTool]] = {
    "tasks": TASK_TOOLS,
    "knowledge": KNOWLEDGE_TOOLS,
    "reminders": REMINDER_TOOLS,
    "search": SEARCH_TOOLS,
    "chat": CHAT_TOOLS,
    "general": ALL_TOOLS,
}

from src.agent.tools.mcp_bridge import (
    fastmcp_bridge,
    FastMCPToolBridge,
    fastmcp_tool_to_langchain_tool,
)

# Catálogo canônico unificado derivado diretamente do servidor FastMCP (Sprint 24)
FASTMCP_TOOLS: List[BaseTool] = fastmcp_bridge.get_all_tools()
SMARTHOME_TOOLS: List[BaseTool] = fastmcp_bridge.get_tools_for_domain("smarthome")
DESKTOP_TOOLS: List[BaseTool] = fastmcp_bridge.get_tools_for_domain("desktop")

# Registra os novos domínios no registry mantendo compatibilidade total com domínios legados
DOMAIN_TOOL_REGISTRY["smarthome"] = SMARTHOME_TOOLS
DOMAIN_TOOL_REGISTRY["desktop"] = DESKTOP_TOOLS

# Ferramentas operacionais complementares (TickTick CRUD completo, leitura de notas Obsidian e listagem de lembretes)
# que não existem no servidor maeve FastMCP porque no Antigravity são providas pelo servidor MCP dedicado do TickTick.
COMPLEMENTARY_OPERATIONAL_TOOLS: List[BaseTool] = [
    complete_ticktick_task,
    reschedule_ticktick_task,
    batch_update_ticktick_tasks,
    batch_create_ticktick_tasks,
    create_ticktick_project,
    get_ticktick_item_details,
    delete_ticktick_item,
    list_ticktick_structure,
    get_obsidian_note_content,
    list_obsidian_folders,
    delete_obsidian_item,
    move_obsidian_item,
    cleanup_empty_obsidian_folders,
    list_active_reminders,
]


def _deduplicate_tools(tool_lists: List[List[BaseTool]]) -> List[BaseTool]:
    seen = set()
    unified: List[BaseTool] = []
    for tools_group in tool_lists:
        for tool in tools_group:
            if tool.name not in seen:
                seen.add(tool.name)
                unified.append(tool)
    return unified


# Catálogo unificado para o agente Telegram/HTTP: 100% das 24 tools do FastMCP + CRUD operacional do TickTick/Obsidian
UNIFIED_AGENT_TOOLS: List[BaseTool] = _deduplicate_tools([
    FASTMCP_TOOLS,
    COMPLEMENTARY_OPERATIONAL_TOOLS,
])

# Superconjunto executável para o ToolNode (inclui aliases legados sem duplicar nomes)
ALL_EXECUTABLE_TOOLS: List[BaseTool] = _deduplicate_tools([
    UNIFIED_AGENT_TOOLS,
    ALL_TOOLS,
])


def get_unified_agent_tools() -> List[BaseTool]:
    """Retorna o catálogo unificado completo (FastMCP canônico + CRUD operacional) para paridade com Antigravity."""
    return list(UNIFIED_AGENT_TOOLS)


def get_canonical_mcp_tools(domain: Optional[str] = None) -> List[BaseTool]:
    """Retorna as ferramentas canônicas originadas diretamente do registro do servidor FastMCP."""
    if not domain or domain == "general":
        return fastmcp_bridge.get_all_tools()
    return fastmcp_bridge.get_tools_for_domain(domain)


def get_tools_for_intent(intent: str) -> List[BaseTool]:
    """Retorna o subconjunto de ferramentas estritamente necessário para o domínio informado."""
    if intent == "unified":
        return list(UNIFIED_AGENT_TOOLS)
    return DOMAIN_TOOL_REGISTRY.get(intent, UNIFIED_AGENT_TOOLS)


def get_tools_for_routed_domain(intent: str) -> List[BaseTool]:
    """
    Retorna o subconjunto enxuto (FastMCP + operacional) para roteamento 2-Tier sem Tool Bloat:
    - smarthome: apenas 4 tools de casa inteligente
    - desktop: apenas 6 tools de desktop/Spotify/mídia
    - chat: 0 tools
    - search: 2 tools (web_search, deep_research)
    - reminders: 2 tools (set_reminder, list_active_reminders + get_personal_context)
    - tasks: tools do TickTick (FastMCP + CRUD operacional)
    - knowledge: tools do Obsidian/Segundo Cérebro (FastMCP + leitura/pastas)
    - general: catálogo unificado completo
    """
    key = str(intent or "general").strip().lower()
    if key == "chat":
        return []
    if key == "smarthome":
        return list(SMARTHOME_TOOLS)
    if key == "desktop":
        return list(DESKTOP_TOOLS)
    if key == "search":
        return list(fastmcp_bridge.get_tools_for_domain("search") or SEARCH_TOOLS)
    if key == "reminders":
        return _deduplicate_tools([fastmcp_bridge.get_tools_for_domain("reminders"), REMINDER_TOOLS])
    if key == "tasks":
        return _deduplicate_tools([fastmcp_bridge.get_tools_for_domain("tasks"), TASK_TOOLS])
    if key == "knowledge":
        return _deduplicate_tools([fastmcp_bridge.get_tools_for_domain("knowledge"), KNOWLEDGE_TOOLS])
    return list(UNIFIED_AGENT_TOOLS)

