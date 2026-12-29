"""
Smart Home Domain Service — Regras de negócio para controle residencial da Maeve.

Orquestra dispositivos domésticos suportando:
- Aspirador Xiaomi (vacuum)
- Interruptores Zinnia (switch/light)
- Máquina lava e seca Hisense / sensores residenciais (sensor/binary_sensor)
- Resolução inteligente por nome amigável (ex.: "escritório", "sala", "lava e seca")
"""
import inspect
import logging
import re
from typing import Dict, Any, Optional, List, Sequence
import unicodedata

from src.services.smarthome import HomeAssistantService

logger = logging.getLogger("SmartHomeDomain")

_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

_RELEVANT_DOMAINS = (
    "vacuum",
    "light",
    "switch",
    "climate",
    "fan",
    "cover",
    "media_player",
    "sensor",
    "binary_sensor",
    "button",
    "select",
)

_DOMAIN_PRIORITY = {d: i for i, d in enumerate(_RELEVANT_DOMAINS)}

_IGNORED_PREFIXES = (
    "sensor.backup_",
    "sensor.sun_",
)

_PT_SYNONYMS: Dict[str, tuple[str, ...]] = {
    "lava": ("washing", "washer", "laundry"),
    "lavadora": ("washing", "washer", "laundry"),
    "maquina": ("washing", "machine", "laundry"),
    "seca": ("washing", "dry", "laundry"),
    "aspirador": ("vacuum", "robot"),
    "robo": ("vacuum", "robot"),
    "escritorio": ("escritorio", "office"),
    "sala": ("sala", "living"),
    "quarto": ("quarto", "bedroom"),
}


def _normalize_text(value: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(value or "").strip().lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", without_accents).strip()


class SmartHomeDomainService:
    """Serviço de domínio para orquestração de casa inteligente."""

    def __init__(self, hass_service: Optional[HomeAssistantService] = None):
        self._hass = hass_service or HomeAssistantService()

    @property
    def hass(self) -> HomeAssistantService:
        return self._hass

    async def _safe_get_states(self) -> List[Dict[str, Any]]:
        """Invoca get_states() com segurança (compatível com mocks parciais em testes)."""
        getter = getattr(self.hass, "get_states", None)
        if getter is None:
            return []
        try:
            res = getter()
            if inspect.isawaitable(res):
                res = await res
            return res if isinstance(res, list) else []
        except Exception as e:
            logger.debug("Aviso ao listar estados do HASS: %s", e)
            return []

    async def resolve_entity_id(
        self,
        query: str,
        preferred_domains: Optional[Sequence[str]] = None,
    ) -> Optional[str]:
        """
        Resolve um nome amigável (ex.: 'escritório', 'luz da sala', 'aspirador')
        para o `entity_id` real no Home Assistant.
        """
        raw = str(query or "").strip()
        if not raw:
            return None

        states = await self._safe_get_states()
        if not states:
            return raw if _ENTITY_ID_RE.match(raw) else None

        # 1. Correspondência exata de entity_id
        for item in states:
            eid = str(item.get("entity_id") or "")
            if eid == raw:
                return eid

        norm_query = _normalize_text(raw)
        if not norm_query:
            return None
        query_tokens = [tok for tok in norm_query.split() if len(tok) >= 2]
        expanded_tokens = set(query_tokens)
        for tok in query_tokens:
            expanded_tokens.update(_PT_SYNONYMS.get(tok, ()))

        preferred = tuple(preferred_domains or ())
        best_eid: Optional[str] = None
        best_score = 0

        for item in states:
            eid = str(item.get("entity_id") or "")
            if "." not in eid:
                continue
            domain = eid.split(".", 1)[0]
            if preferred and domain not in preferred:
                continue

            attrs = item.get("attributes") or {}
            friendly = str(attrs.get("friendly_name") or "")
            haystack = _normalize_text(f"{eid} {friendly}")
            if not haystack:
                continue

            score = 0
            if norm_query == _normalize_text(friendly) or norm_query == _normalize_text(eid):
                score += 100
            elif norm_query in haystack:
                score += 60

            matched_direct = sum(1 for tok in query_tokens if tok in haystack)
            matched_expanded = sum(1 for tok in expanded_tokens if tok in haystack)
            if query_tokens and matched_direct == len(query_tokens):
                score += 35
            else:
                score += matched_direct * 15 + max(0, matched_expanded - matched_direct) * 10

            # Prioriza sensores de status principal e entidades disponíveis
            if any(k in eid for k in ("machine_status", "remaining_time", "current_program", "interruptor")):
                score += 8
            if str(item.get("state") or "") not in ("unavailable", "unknown"):
                score += 5

            if score > best_score:
                best_score = score
                best_eid = eid

        return best_eid if best_score >= 12 else None

    async def control_vacuum(self, action: str, entity_id: str = "vacuum.xiaomi_vacuum") -> Dict[str, Any]:
        """
        Controla o robô aspirador Xiaomi.
        Ações suportadas: 'start', 'clean', 'pause', 'stop', 'dock', 'return_to_base'.
        """
        action_clean = action.strip().lower()
        mapping = {
            "start": "start",
            "clean": "start",
            "limpar": "start",
            "iniciar": "start",
            "pause": "pause",
            "pausar": "pause",
            "stop": "stop",
            "parar": "stop",
            "dock": "return_to_base",
            "base": "return_to_base",
            "recarregar": "return_to_base",
            "return_to_base": "return_to_base",
        }
        service_name = mapping.get(action_clean)
        if not service_name:
            return {
                "success": False,
                "message": f"Ação de aspirador '{action}' inválida. Suportadas: start, pause, stop, dock.",
            }

        target_eid = entity_id.strip()
        if not _ENTITY_ID_RE.match(target_eid):
            resolved = await self.resolve_entity_id(target_eid, preferred_domains=("vacuum",))
            if resolved:
                target_eid = resolved
        elif target_eid == "vacuum.xiaomi_vacuum":
            # Se o default não existir com esse nome exato, tenta descobrir o único vacuum no HASS
            states = await self._safe_get_states()
            vacuums = [str(s.get("entity_id")) for s in states if str(s.get("entity_id") or "").startswith("vacuum.")]
            if vacuums and target_eid not in vacuums:
                target_eid = vacuums[0]

        return await self.hass.call_service(
            domain="vacuum",
            service=service_name,
            service_data={"entity_id": target_eid},
        )

    async def control_switch(self, action: str, entity_id: str) -> Dict[str, Any]:
        """
        Controla interruptores e iluminação inteligente (Zinnia / Tuya).
        Aceita tanto `entity_id` completo (`switch.luz_escritorio`) quanto nome amigável (`escritório`).
        Ações suportadas: 'turn_on', 'turn_off', 'toggle'.
        """
        action_clean = action.strip().lower()
        mapping = {
            "on": "turn_on",
            "turn_on": "turn_on",
            "ligar": "turn_on",
            "acender": "turn_on",
            "off": "turn_off",
            "turn_off": "turn_off",
            "desligar": "turn_off",
            "apagar": "turn_off",
            "toggle": "toggle",
            "alternar": "toggle",
        }
        service_name = mapping.get(action_clean)
        if not service_name:
            return {
                "success": False,
                "message": f"Ação de interruptor '{action}' inválida. Suportadas: turn_on, turn_off, toggle.",
            }

        target_eid = entity_id.strip()
        if not _ENTITY_ID_RE.match(target_eid):
            resolved = await self.resolve_entity_id(target_eid, preferred_domains=("switch", "light"))
            if not resolved:
                return {
                    "success": False,
                    "message": (
                        f"Não encontrei interruptor ou luz correspondente a '{entity_id}' no Home Assistant. "
                        "Use list_smart_devices para ver os IDs disponíveis."
                    ),
                }
            target_eid = resolved

        domain = "light" if target_eid.startswith("light.") else "switch"
        return await self.hass.call_service(
            domain=domain,
            service=service_name,
            service_data={"entity_id": target_eid},
        )

    async def get_device_status(self, entity_id: str) -> Dict[str, Any]:
        """Recupera o estado e telemetria relevante de uma entidade no ecossistema residencial."""
        target_eid = entity_id.strip()
        state_data = None
        if _ENTITY_ID_RE.match(target_eid):
            state_data = await self.hass.get_entity_state(target_eid)

        if not state_data:
            resolved = await self.resolve_entity_id(target_eid)
            if resolved and resolved != target_eid:
                target_eid = resolved
                state_data = await self.hass.get_entity_state(target_eid)

        if not state_data:
            return {
                "success": False,
                "message": f"Dispositivo '{entity_id}' não encontrado ou Home Assistant offline.",
            }

        state_val = state_data.get("state", "desconhecido")
        attrs = state_data.get("attributes", {}) or {}
        friendly_name = attrs.get("friendly_name", target_eid)

        extras: List[str] = []
        unit = attrs.get("unit_of_measurement")
        state_display = f"{state_val} {unit}".strip() if unit else str(state_val)

        battery = attrs.get("battery_level") if "battery_level" in attrs else attrs.get("battery")
        if battery is not None:
            extras.append(f"bateria: {battery}%")
        for key, label in (
            ("status", "status"),
            ("current_program", "programa"),
            ("wash_stage", "etapa"),
            ("remaining_time", "tempo restante"),
            ("remain_time", "tempo restante"),
        ):
            val = attrs.get(key)
            if val not in (None, "", "unknown", "unavailable"):
                extras.append(f"{label}: {val}")

        extra_suffix = f" ({', '.join(extras)})" if extras else ""
        return {
            "success": True,
            "entity_id": target_eid,
            "name": friendly_name,
            "state": state_val,
            "attributes": attrs,
            "message": f"Dispositivo '{friendly_name}' ({target_eid}) está em estado '{state_display}'{extra_suffix}.",
        }

    async def list_devices(self, domain_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        """Lista todos os dispositivos, opcionalmente filtrados por domínio (vacuum, switch, light, sensor)."""
        states = await self._safe_get_states()
        if not domain_filter:
            return states

        prefix = f"{domain_filter.strip().lower()}."
        return [s for s in states if str(s.get("entity_id") or "").startswith(prefix)]

    async def list_devices_summary(self, domain_filter: Optional[str] = None) -> str:
        """Retorna resumo legível dos dispositivos disponíveis no Home Assistant."""
        clean_filter = str(domain_filter or "").strip().lower()
        states = await self.list_devices(clean_filter or None)
        if not states:
            if not self.hass.is_configured:
                return "Home Assistant não configurado ou Maeve Desktop desconectado."
            return (
                f"Nenhum dispositivo encontrado no Home Assistant"
                f"{f' para o domínio {clean_filter}' if clean_filter else ''}."
            )

        filtered = []
        for s in states:
            eid = str(s.get("entity_id") or "")
            domain = eid.split(".", 1)[0] if "." in eid else ""
            if not clean_filter:
                if domain not in _RELEVANT_DOMAINS:
                    continue
                if eid.startswith(_IGNORED_PREFIXES):
                    continue
                state_val = str(s.get("state") or "").lower()
                # Omite sub-entidades indisponíveis ruidosas quando listando tudo,
                # preservando sensores-chave de status (ex.: machine_status, remaining_time)
                if state_val == "unavailable" and domain not in ("vacuum", "light"):
                    if not any(k in eid for k in ("machine_status", "remaining_time", "current_program", "door_status")):
                        continue
            filtered.append(s)

        filtered.sort(
            key=lambda x: (
                _DOMAIN_PRIORITY.get(str(x.get("entity_id") or "").split(".", 1)[0], 99),
                1 if str(x.get("state") or "").lower() in ("unavailable", "unknown") else 0,
                str(x.get("entity_id") or ""),
            )
        )

        if not filtered:
            return "Home Assistant conectado, mas nenhuma entidade de casa inteligente (switch, light, vacuum, sensor) foi encontrada ainda."

        lines = [f"Dispositivos no Home Assistant ({len(filtered)}):"]
        for item in filtered[:45]:
            eid = str(item.get("entity_id") or "")
            state = str(item.get("state") or "unknown")
            attrs = item.get("attributes") or {}
            friendly = str(attrs.get("friendly_name") or eid)
            unit = attrs.get("unit_of_measurement")
            state_str = f"{state} {unit}".strip() if unit else state
            lines.append(f"- `{eid}` — {friendly}: **{state_str}**")

        if len(filtered) > 45:
            lines.append(f"... e mais {len(filtered) - 45} entidades (use domain_filter para filtrar).")
        return "\n".join(lines)
