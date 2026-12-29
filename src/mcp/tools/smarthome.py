"""
MCP Smart Home Tools — FastMCP wrappers over SmartHomeDomainService.

Disponibiliza listagem e controle do robô aspirador Xiaomi, interruptores Zinnia
e sensores/eletrodomésticos (lava e seca Hisense) via Home Assistant.
"""
import logging
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from src.domain.smarthome import SmartHomeDomainService

logger = logging.getLogger("MaeveMCP.tools.smarthome")
_smarthome_service = SmartHomeDomainService()


def register_smarthome_tools(mcp: FastMCP) -> None:
    """Registra as ferramentas de casa inteligente no servidor FastMCP."""

    @mcp.tool(
        name="list_smart_devices",
        description=(
            "Lista os dispositivos e entidades conectados no Home Assistant do Erik "
            "(interruptores Zinnia, robô aspirador Xiaomi, lava e seca Hisense, sensores). "
            "Use antes de controlar um dispositivo se não tiver certeza do entity_id exato."
        ),
    )
    async def list_smart_devices(
        domain_filter: Annotated[
            str,
            "Filtro opcional de domínio (ex: 'switch', 'light', 'vacuum', 'sensor'). Deixe vazio para listar todos.",
        ] = "",
    ) -> str:
        """Lista dispositivos disponíveis no Home Assistant."""
        return await _smarthome_service.list_devices_summary(domain_filter=domain_filter or None)

    @mcp.tool(
        name="control_vacuum",
        description=(
            "Controla o robô aspirador Xiaomi (iniciar limpeza, pausar, parar ou retornar à base de recarga). "
            "Ações suportadas: 'start' (ou 'clean'), 'pause', 'stop', 'dock' (ou 'base')."
        ),
    )
    async def control_vacuum(
        action: Annotated[str, "Ação desejada: 'start', 'pause', 'stop', 'dock'"],
        entity_id: Annotated[str, "ID da entidade ou nome no Home Assistant (default: 'vacuum.xiaomi_vacuum')"] = "vacuum.xiaomi_vacuum",
    ) -> str:
        """Controla o robô aspirador Xiaomi."""
        res = await _smarthome_service.control_vacuum(action, entity_id)
        return res.get("message", str(res))

    @mcp.tool(
        name="control_switch",
        description=(
            "Controla interruptores e iluminação inteligente (Zinnia / Tuya / Sonoff — sala, quarto, escritório). "
            "Aceita tanto o entity_id exato (ex: 'switch.luz_escritorio') quanto o nome do cômodo (ex: 'escritório', 'sala'). "
            "Ações suportadas: 'turn_on', 'turn_off', 'toggle'."
        ),
    )
    async def control_switch(
        action: Annotated[str, "Ação desejada: 'turn_on', 'turn_off', 'toggle'"],
        entity_id: Annotated[str, "ID da entidade ou nome do cômodo/interruptor no Home Assistant (ex: 'switch.luz_escritorio' ou 'escritório')"],
    ) -> str:
        """Controla interruptor ou circuito de iluminação."""
        res = await _smarthome_service.control_switch(action, entity_id)
        return res.get("message", str(res))

    @mcp.tool(
        name="get_device_status",
        description=(
            "Consulta o estado e telemetria de um dispositivo no Home Assistant "
            "(ex: lava e seca Hisense, interruptor Zinnia, aspirador Xiaomi). Aceita entity_id ou nome amigável."
        ),
    )
    async def get_device_status(
        entity_id: Annotated[str, "ID da entidade ou nome amigável no Home Assistant (ex: 'vacuum.xiaomi_vacuum', 'lava e seca', 'escritório')"],
    ) -> str:
        """Consulta o estado de um dispositivo inteligente."""
        res = await _smarthome_service.get_device_status(entity_id)
        return res.get("message", str(res))
