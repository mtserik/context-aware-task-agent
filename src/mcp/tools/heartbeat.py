"""
MCP Heartbeat Tool — heartbeat_status (Fase 3 — Maestro Autônomo).

Permite inspecionar os 6 sensores do Heartbeat Inteligente, forçar um pulso de
avaliação ou acionar imediatamente um Flashcard Socrático / Resurfacing do Segundo Cérebro.
"""
import logging
import os
from typing import Annotated

from mcp.server.fastmcp import FastMCP

from src.services.registry import get_heartbeat_service

logger = logging.getLogger("MaeveMCP.tools.heartbeat")


def register_heartbeat_tools(mcp: FastMCP) -> None:
    """Registra a ferramenta `heartbeat_status` no servidor FastMCP."""

    @mcp.tool(
        name="heartbeat_status",
        description=(
            "Inspeciona ou aciona sob demanda o Heartbeat Inteligente da Maeve. "
            "Valores aceitos para 'action': "
            "'status' (exibe painel dos 6 sensores, Quiet Hours e cooldowns), "
            "'pulse' (executa avaliação imediata dos sensores), "
            "'trigger_resurfacing' (sorteia uma nota não repetida do Vault e gera um flashcard socrático "
            "de 30s ou conexão prática com os focos ativos)."
        ),
    )
    async def heartbeat_status(
        action: Annotated[
            str,
            "Ação desejada: 'status', 'pulse' ou 'trigger_resurfacing'",
        ] = "status",
    ) -> str:
        """Consulta painel do Heartbeat, roda pulso ou aciona resurfacing socrático."""
        try:
            hb = get_heartbeat_service()
            uid = os.getenv("TELEGRAM_ALLOWED_USER_ID") or "default"
            clean_action = (action or "status").strip().lower()

            if clean_action == "trigger_resurfacing":
                res = await hb.trigger_resurfacing(
                    user_id=uid,
                    chat_id=uid,
                    force=True,
                    send_telegram=True,
                )
                if res.get("triggered"):
                    return str(res.get("message") or f"Nota ressurgida: `{res.get('note_path')}`")
                return f"Nenhuma nota elegível encontrada ({res.get('reason', 'indisponível')})."

            if clean_action == "pulse":
                res = await hb.run_pulse(user_id=uid, run_mem0_check=True, run_task_radar=True)
                actions = res.get("actions_taken") or []
                if not actions:
                    reason = "Quiet Hours ativa" if res.get("quiet_hours") else "nenhum gatilho pendente"
                    return f"💓 Pulso concluído: NO_OP ({reason})."
                return "💓 Pulso concluído! Ações disparadas:\n" + "\n".join(f"- `{a}`" for a in actions)

            return await hb.get_status_report(user_id=uid)
        except Exception as e:
            logger.error("Erro em heartbeat_status: %s", e)
            return f"Erro em heartbeat_status: {str(e)}"
