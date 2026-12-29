"""
MCP Operative Tools — dispatch_operative e get_operative_status (Fase 2 — OpenJarvis).

Despacha tarefas intelectuais assíncronas em background (captura de links/YouTube,
pesquisa profunda multi-fonte e síntese/curadoria do Vault) com persistência no
Supabase (`agent_jobs`) e notificação proativa no Telegram ao concluir.
"""
import logging
import os
from typing import Annotated, Optional

from mcp.server.fastmcp import FastMCP

from src.services.registry import get_database_service, get_operative_worker_service

logger = logging.getLogger("MaeveMCP.tools.operatives")


def register_operative_tools(mcp: FastMCP) -> None:
    """Registra as ferramentas de Operatives assíncronos no servidor FastMCP."""

    @mcp.tool(
        name="dispatch_operative",
        description=(
            "Despacha um Operative assíncrono em background no servidor da Maeve (com persistência no Supabase "
            "e notificação no Telegram ao concluir). "
            "Tipos suportados em job_type: "
            "'link_capture' (captura artigo/doc/GitHub/YouTube, resume e conecta com notas do Vault via [[wikilinks]]), "
            "'deep_research' (pesquisa profunda multi-fonte com URLs reais e salva dossiê no Vault), "
            "'vault_synthesis' (curadoria e review semanal ou temático de Diários, Mem0 e Inbox)."
        ),
    )
    async def dispatch_operative(
        job_type: Annotated[
            str,
            "Tipo do Operative: 'link_capture', 'deep_research' ou 'vault_synthesis'",
        ],
        target: Annotated[
            str,
            "URL alvo (link_capture), tema/pergunta (deep_research) ou escopo como 'semanal'/projeto (vault_synthesis)",
        ],
        instructions: Annotated[
            str,
            "Instruções ou foco adicional opcional do Erik",
        ] = "",
        folder: Annotated[
            Optional[str],
            "Pasta destino opcional no Obsidian Vault (ex: 'Inbox', 'Projetos', 'Diário/Reviews')",
        ] = None,
    ) -> str:
        """Enfileira execução de Operative em background e retorna imediatamente o ID do job."""
        try:
            user_id = os.getenv("TELEGRAM_ALLOWED_USER_ID") or "default"
            worker = get_operative_worker_service()
            res = await worker.submit_job(
                job_type=job_type,
                payload={
                    "target": target,
                    "instructions": instructions,
                    "folder": folder,
                },
                user_id=user_id,
                chat_id=user_id,
                notify_telegram=True,
            )
            return (
                f"🚀 Operative `{res['job_type']}` em campo! [job `{res['short_id']}` | status: {res['status']}]\n"
                f"A nota será salva no Obsidian Vault (indexada no Qdrant) e te aviso no Telegram assim que terminar."
            )
        except Exception as e:
            logger.error("Erro em dispatch_operative: %s", e)
            return f"Erro ao despachar Operative: {str(e)}"

    @mcp.tool(
        name="get_operative_status",
        description=(
            "Consulta o status e o resultado de um Operative em background pelo ID (completo ou prefixo de 8 chars). "
            "Se 'job_id' for omitido, lista os 5 Operatives mais recentes."
        ),
    )
    async def get_operative_status(
        job_id: Annotated[
            Optional[str],
            "ID completo ou prefixo de 8 caracteres do job (opcional)",
        ] = None,
    ) -> str:
        """Consulta status de um Operative específico ou lista os 5 mais recentes."""
        try:
            db = get_database_service()
            if job_id and job_id.strip():
                job = await db.get_agent_job(job_id.strip())
                if not job:
                    return f"Nenhum Operative encontrado para o ID '{job_id}'."
                lines = [
                    f"## Operative `{job['id'][:8]}` ({job['job_type']})",
                    f"- **Status:** {job['status']} (tentativas: {job['attempts']})",
                ]
                result = job.get("result") or {}
                if result.get("path"):
                    lines.append(f"- **Nota no Vault:** `{result['path']}`")
                if result.get("connected_notes"):
                    lines.append(f"- **Conexões:** {', '.join(result['connected_notes'][:5])}")
                if result.get("summary"):
                    lines.append(f"- **Resumo:** {result['summary']}")
                if job.get("error"):
                    lines.append(f"- **Erro:** `{job['error']}`")
                return "\n".join(lines)

            jobs = await db.list_recent_agent_jobs(limit=5)
            if not jobs:
                return "Nenhum Operative registrado até o momento."

            lines = ["## Últimos Operatives"]
            for j in jobs:
                res = j.get("result") or {}
                extra = f" → `{res['path']}`" if res.get("path") else (f" (erro: {j['error'][:60]})" if j.get("error") else "")
                lines.append(f"- `{j['id'][:8]}` | **{j['job_type']}** | {j['status']}{extra}")
            return "\n".join(lines)
        except Exception as e:
            logger.error("Erro em get_operative_status: %s", e)
            return f"Erro ao consultar status de Operatives: {str(e)}"
