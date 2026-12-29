import asyncio
import logging
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from src.services.obsidian import ObsidianService
    from src.services.vector_db import VectorDBService
    from src.services.ticktick import TickTickService
    from src.services.database import DatabaseService
    from src.services.search import SearchService
    from src.services.telegram_bot import TelegramService
    from src.domain.session import SessionDomainService
    from src.domain.memory_evolution import MemoryEvolutionService
    from src.domain.operatives import OperativeDomainService
    from src.domain.heartbeat import HeartbeatDomainService
    from src.services.operative_worker import OperativeWorkerService
    from src.services.desktop_bridge import DesktopBridgeManager
    from src.services.spotify import SpotifyService
    from src.agent.engine import MaeveAgent

logger = logging.getLogger("ServiceRegistry")

# Instâncias únicas globais (Singletons)
_obsidian_service: Optional["ObsidianService"] = None
_vector_db_service: Optional["VectorDBService"] = None
_ticktick_service: Optional["TickTickService"] = None
_database_service: Optional["DatabaseService"] = None
_search_service: Optional["SearchService"] = None
_telegram_service: Optional["TelegramService"] = None
_profile_service: Optional["UserProfileService"] = None
_journal_service: Optional["JournalService"] = None
_culture_service: Optional["CultureService"] = None
_book_domain_service: Optional["BookDomainService"] = None
_session_service: Optional["SessionDomainService"] = None
_memory_evolution_service: Optional["MemoryEvolutionService"] = None
_operative_domain_service: Optional["OperativeDomainService"] = None
_operative_worker_service: Optional["OperativeWorkerService"] = None
_heartbeat_service: Optional["HeartbeatDomainService"] = None
_desktop_bridge: Optional["DesktopBridgeManager"] = None
_spotify_service: Optional["SpotifyService"] = None
_maeve_agent: Optional["MaeveAgent"] = None

def get_obsidian_service() -> "ObsidianService":
    global _obsidian_service
    if _obsidian_service is None:
        from src.services.obsidian import ObsidianService
        _obsidian_service = ObsidianService()
    return _obsidian_service

def get_vector_db_service() -> "VectorDBService":
    global _vector_db_service
    if _vector_db_service is None:
        from src.services.vector_db import VectorDBService
        _vector_db_service = VectorDBService()
    return _vector_db_service

def get_ticktick_service() -> "TickTickService":
    global _ticktick_service
    if _ticktick_service is None:
        from src.services.ticktick import TickTickService
        _ticktick_service = TickTickService()
    return _ticktick_service

def get_database_service() -> "DatabaseService":
    global _database_service
    if _database_service is None:
        from src.services.database import DatabaseService
        _database_service = DatabaseService()
    return _database_service

def get_search_service() -> "SearchService":
    global _search_service
    if _search_service is None:
        from src.services.search import SearchService
        _search_service = SearchService()
    return _search_service

def get_telegram_service() -> "TelegramService":
    global _telegram_service
    if _telegram_service is None:
        from src.services.telegram_bot import TelegramService
        _telegram_service = TelegramService()
    return _telegram_service

def get_profile_service() -> "UserProfileService":
    global _profile_service
    if _profile_service is None:
        from src.services.profile import UserProfileService
        _profile_service = UserProfileService()
    return _profile_service

def get_journal_service() -> "JournalService":
    global _journal_service
    if _journal_service is None:
        from src.services.journal import JournalService
        _journal_service = JournalService()
    return _journal_service

def get_culture_service() -> "CultureService":
    global _culture_service
    if _culture_service is None:
        from src.services.culture import CultureService
        _culture_service = CultureService()
    return _culture_service

def get_book_domain_service() -> "BookDomainService":
    global _book_domain_service
    if _book_domain_service is None:
        from src.domain.books import BookDomainService
        _book_domain_service = BookDomainService()
    return _book_domain_service

def get_session_service() -> "SessionDomainService":
    global _session_service
    if _session_service is None:
        from src.domain.session import SessionDomainService
        _session_service = SessionDomainService()
    return _session_service

def get_memory_evolution_service() -> "MemoryEvolutionService":
    global _memory_evolution_service
    if _memory_evolution_service is None:
        from src.domain.memory_evolution import MemoryEvolutionService
        _memory_evolution_service = MemoryEvolutionService()
    return _memory_evolution_service

def get_operative_domain_service() -> "OperativeDomainService":
    global _operative_domain_service
    if _operative_domain_service is None:
        from src.domain.operatives import OperativeDomainService
        _operative_domain_service = OperativeDomainService()
    return _operative_domain_service

def get_operative_worker_service() -> "OperativeWorkerService":
    global _operative_worker_service
    if _operative_worker_service is None:
        from src.services.operative_worker import OperativeWorkerService
        _operative_worker_service = OperativeWorkerService()
    return _operative_worker_service

def get_heartbeat_service() -> "HeartbeatDomainService":
    global _heartbeat_service
    if _heartbeat_service is None:
        from src.domain.heartbeat import HeartbeatDomainService
        _heartbeat_service = HeartbeatDomainService()
    return _heartbeat_service

def get_desktop_bridge() -> "DesktopBridgeManager":
    global _desktop_bridge
    if _desktop_bridge is None:
        from src.services.desktop_bridge import DesktopBridgeManager
        _desktop_bridge = DesktopBridgeManager()
    return _desktop_bridge

def get_spotify_service() -> "SpotifyService":
    global _spotify_service
    if _spotify_service is None:
        from src.services.spotify import SpotifyService
        _spotify_service = SpotifyService()
    return _spotify_service

def get_maeve_agent() -> Optional["MaeveAgent"]:
    global _maeve_agent
    return _maeve_agent

def set_maeve_agent(agent: "MaeveAgent") -> None:
    global _maeve_agent
    _maeve_agent = agent

async def shutdown_all_services() -> None:
    """Encerra todas as conexões ativas dos serviços de forma limpa."""
    global _telegram_service, _database_service, _ticktick_service, _vector_db_service, _operative_worker_service
    
    if _operative_worker_service:
        try:
            await _operative_worker_service.shutdown()
        except Exception as e:
            logger.warning(f"Erro ao parar Operative worker: {e}")

    if _telegram_service:
        try:
            await _telegram_service.stop_bot()
        except Exception as e:
            logger.warning(f"Erro ao parar Telegram bot: {e}")

    if _ticktick_service:
        try:
            await _ticktick_service.aclose()
        except Exception as e:
            logger.warning(f"Erro ao fechar TickTick client: {e}")

    if _vector_db_service:
        try:
            await _vector_db_service.close()
        except Exception as e:
            logger.warning(f"Erro ao fechar VectorDB client: {e}")

    if _database_service:
        try:
            await _database_service.close()
        except Exception as e:
            logger.warning(f"Erro ao fechar Database pool: {e}")
