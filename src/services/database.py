import os
import asyncio
import socket
import json
import logging
import urllib.parse as urlparse
from typing import Any, Optional, List, Dict
from psycopg_pool import AsyncConnectionPool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

logger = logging.getLogger("DatabaseService")

class DatabaseService:
    """
    Versão Industrial para Supabase (IPv4 Direct).
    """
    def __init__(self):
        self.connection_string = os.getenv("SUPABASE_DB_URL")
        self.pool = None
        self._checkpointer = None
        self._memory_sessions: Dict[str, Dict[str, Any]] = {}

    async def get_pool(self) -> AsyncConnectionPool:
        if self.pool is None:
            if not self.connection_string:
                raise Exception("SUPABASE_DB_URL não configurada")
            
            # 1. Normaliza connection string (corrige prefixos duplicados ou antigos)
            conn_info = self.connection_string.strip()
            while conn_info.startswith("postgresql:postgresql://"):
                conn_info = "postgresql://" + conn_info[len("postgresql:postgresql://"):]
            if conn_info.startswith("postgres://"):
                conn_info = "postgresql://" + conn_info[len("postgres://"):]

            # 2. Resolve Hostname para IPv4 manualmente para evitar erro de rede no Docker
            try:
                url = urlparse.urlparse(conn_info)
                # Só tenta resolver se não for um IP puro
                if url.hostname and not url.hostname.replace('.', '').isdigit():
                    ipv4 = socket.gethostbyname(url.hostname)
                    # Mantém o hostname original para não quebrar SNI / SSL na Supabase
                    # e injeta hostaddr={ipv4} para conectar direto sem travar DNS
                    conn_info += ("&" if "?" in conn_info else "?") + f"hostaddr={ipv4}"
                    logger.info("DNS: %s -> hostaddr=%s", url.hostname, ipv4)
            except Exception as e:
                logger.warning("DNS Bypass: %s", e)

            # 3. Configurações de estabilidade e SSL
            if "sslmode" not in conn_info:
                conn_info += ("&" if "?" in conn_info else "?") + "sslmode=require"

            # 4. Inicializa Pool.
            # IMPORTANTE: prepare_threshold=None é OBRIGATÓRIO no Supabase (porta 6543 / PgBouncer)
            # para desativar prepared statements nomeados e evitar DuplicatePreparedStatement.
            self.pool = AsyncConnectionPool(
                conninfo=conn_info,
                min_size=1,
                max_size=10,
                kwargs={"autocommit": True, "prepare_threshold": None},
                open=False,
                reconnect_timeout=10,
                check=AsyncConnectionPool.check_connection
            )
            await self.pool.open(wait=True, timeout=10)
            logger.info("Conexão SQL ativa com Supabase.")
                
        return self.pool

    async def get_checkpointer(self) -> AsyncPostgresSaver:
        try:
            if self._checkpointer is None:
                pool = await self.get_pool()
                # 1. Garante que as tabelas customizadas existam
                await self._setup_custom_tables()
                
                # 2. Setup do checkpointer
                self._checkpointer = AsyncPostgresSaver(pool)
                await self._checkpointer.setup()
            return self._checkpointer
        except Exception as e:
            logger.error("Erro ao obter checkpointer: %s", e)
            if self.pool is not None:
                try:
                    await self.pool.close()
                except Exception:
                    pass
            self.pool = None # Força reinicialização limpa do pool na próxima tentativa
            self._checkpointer = None
            raise e

    async def _setup_custom_tables(self):
        """Cria as tabelas de lembretes e preferências se elas não existirem."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                # Extensão uuid-ossp
                await cur.execute("CREATE EXTENSION IF NOT EXISTS \"uuid-ossp\"")
                
                # Tabela de Lembretes
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS reminders (
                        id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
                        user_id TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        content TEXT NOT NULL,
                        reminder_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        is_completed BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                        metadata JSONB DEFAULT '{}'::jsonb
                    )
                """)
                await cur.execute("CREATE INDEX IF NOT EXISTS idx_reminders_reminder_at ON reminders(reminder_at) WHERE is_completed = FALSE")
                await cur.execute("CREATE INDEX IF NOT EXISTS idx_reminders_user_id ON reminders(user_id)")
                
                # Tabela de Preferências
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS user_preferences (
                        user_id TEXT PRIMARY KEY,
                        preferences JSONB DEFAULT '{}'::jsonb,
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    )
                """)

                # Tabela de Insights de Perfil e Comportamento (Sprint 2 + Mem0 Temporal)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS user_insights (
                        id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
                        user_id TEXT NOT NULL,
                        category TEXT NOT NULL,
                        insight TEXT NOT NULL,
                        source TEXT NOT NULL,
                        status TEXT DEFAULT 'active',
                        project_slug TEXT,
                        valid_from TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                        valid_until TIMESTAMP WITH TIME ZONE,
                        superseded_by UUID,
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                # Migração idempotente para bases existentes em produção
                await cur.execute("ALTER TABLE user_insights ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'active'")
                await cur.execute("ALTER TABLE user_insights ADD COLUMN IF NOT EXISTS project_slug TEXT")
                await cur.execute("ALTER TABLE user_insights ADD COLUMN IF NOT EXISTS valid_from TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP")
                await cur.execute("ALTER TABLE user_insights ADD COLUMN IF NOT EXISTS valid_until TIMESTAMP WITH TIME ZONE")
                await cur.execute("ALTER TABLE user_insights ADD COLUMN IF NOT EXISTS superseded_by UUID")
                await cur.execute("ALTER TABLE user_insights ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP")
                await cur.execute("UPDATE user_insights SET status = 'active' WHERE status IS NULL")
                await cur.execute("CREATE INDEX IF NOT EXISTS idx_user_insights_status ON user_insights(user_id, status)")
                await cur.execute("CREATE INDEX IF NOT EXISTS idx_user_insights_project ON user_insights(user_id, project_slug)")

                # Tabela de Sessões de Chat (Detecção de Nova Conversa + Mem0 pós-sessão)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS chat_sessions (
                        user_id TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        last_interaction_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        session_count INT DEFAULT 1,
                        last_extracted_session INT DEFAULT 0,
                        metadata JSONB DEFAULT '{}'::jsonb,
                        PRIMARY KEY (user_id, chat_id)
                    )
                """)
                await cur.execute("ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS last_extracted_session INT DEFAULT 0")

                # Tabela de Jobs Assíncronos dos Operatives (Fase 2 — OpenJarvis Background Engine)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_jobs (
                        id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
                        user_id TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        job_type TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        payload JSONB DEFAULT '{}'::jsonb,
                        result JSONB,
                        error TEXT,
                        attempts INT DEFAULT 0,
                        notify_telegram BOOLEAN DEFAULT TRUE,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                        started_at TIMESTAMP WITH TIME ZONE,
                        completed_at TIMESTAMP WITH TIME ZONE
                    )
                """)
                await cur.execute("CREATE INDEX IF NOT EXISTS idx_agent_jobs_status ON agent_jobs(status, created_at DESC)")
                await cur.execute("CREATE INDEX IF NOT EXISTS idx_agent_jobs_user ON agent_jobs(user_id, created_at DESC)")

                logger.info("Tabelas customizadas verificadas/criadas no Supabase.")

    async def close(self):
        if self.pool:
            try:
                await self.pool.close()
            except Exception as e:
                logger.warning("Erro ao fechar Database pool: %s", e)
            finally:
                self.pool = None
                self._checkpointer = None

    # --- Métodos de Lembretes ---
    async def create_reminder(self, user_id: str, chat_id: str, content: str, reminder_at: str, metadata: dict = None):
        """Cria um novo lembrete no banco de dados."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO reminders (user_id, chat_id, content, reminder_at, metadata) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (user_id, chat_id, content, reminder_at, json.dumps(metadata or {}))
                )
                res = await cur.fetchone()
                return res[0]

    async def get_pending_reminders(self):
        """Busca todos os lembretes pendentes que já passaram da hora."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id, user_id, chat_id, content, metadata FROM reminders WHERE is_completed = FALSE AND reminder_at <= CURRENT_TIMESTAMP"
                )
                return await cur.fetchall()

    async def mark_reminder_completed(self, reminder_id: str):
        """Marca um lembrete como concluído."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("UPDATE reminders SET is_completed = TRUE WHERE id = %s", (reminder_id,))

    async def list_user_reminders(self, user_id: str):
        """Lista todos os lembretes ativos de um usuário."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT content, reminder_at FROM reminders WHERE user_id = %s AND is_completed = FALSE ORDER BY reminder_at ASC",
                    (user_id,)
                )
                return await cur.fetchall()

    # --- Métodos de Preferências ---
    def _get_memory_preferences(self) -> Dict[str, Dict[str, Any]]:
        """Fallback em memória lazy para user_preferences (resiliente a __new__ e Supabase offline)."""
        store = getattr(self, "_memory_preferences", None)
        if store is None:
            store = {}
            self._memory_preferences = store
        return store

    async def get_user_preference(self, user_id: str, key: str, default: Any = None):
        """Busca uma preferência específica do usuário (com fallback em memória)."""
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT preferences FROM user_preferences WHERE user_id = %s", (user_id,))
                    res = await cur.fetchone()
                    if res and res[0]:
                        prefs = res[0]
                        if isinstance(prefs, str):
                            try:
                                prefs = json.loads(prefs)
                            except Exception:
                                prefs = {}
                        if isinstance(prefs, dict):
                            self._get_memory_preferences()[user_id] = dict(prefs)
                            return prefs.get(key, default)
                    return self._get_memory_preferences().get(user_id, {}).get(key, default)
        except Exception as e:
            logger.debug("Fallback em memória em get_user_preference(%s, %s): %s", user_id, key, e)
            return self._get_memory_preferences().get(user_id, {}).get(key, default)

    async def update_user_preference(self, user_id: str, key: str, value: Any):
        """Atualiza ou cria uma preferência para o usuário (espelhada em memória)."""
        mem_prefs = self._get_memory_preferences().setdefault(user_id, {})
        mem_prefs[key] = value
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    # Busca preferências atuais
                    await cur.execute("SELECT preferences FROM user_preferences WHERE user_id = %s", (user_id,))
                    res = await cur.fetchone()
                    
                    prefs = res[0] if res and res[0] else {}
                    if isinstance(prefs, str):
                        try:
                            prefs = json.loads(prefs)
                        except Exception:
                            prefs = {}
                    if not isinstance(prefs, dict):
                        prefs = {}
                    prefs[key] = value
                    self._get_memory_preferences()[user_id] = dict(prefs)
                    
                    await cur.execute(
                        "INSERT INTO user_preferences (user_id, preferences) VALUES (%s, %s) "
                        "ON CONFLICT (user_id) DO UPDATE SET preferences = EXCLUDED.preferences, updated_at = CURRENT_TIMESTAMP",
                        (user_id, json.dumps(prefs))
                    )
        except Exception as e:
            logger.warning("Falha ao atualizar preferência %s.%s no Supabase: %s", user_id, key, e)

    # --- Métodos de Insights de Perfil e Comportamento (Sprint 2 + Mem0 Temporal) ---
    async def add_user_insight(
        self,
        user_id: str,
        category: str,
        insight: str,
        source: str = "chat",
        project_slug: Optional[str] = None,
        status: str = "active",
    ) -> str:
        """Adiciona um novo insight temporal de perfil ou projeto do Erik."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO user_insights (user_id, category, insight, source, project_slug, status, valid_from, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) RETURNING id",
                    (user_id, category, insight, source, project_slug, status)
                )
                res = await cur.fetchone()
                return str(res[0])

    async def get_user_insights(
        self,
        user_id: str,
        limit: int = 15,
        category: Optional[str] = None,
        project_slug: Optional[str] = None,
        active_only: bool = True,
    ) -> list:
        """Recupera os insights mais recentes do perfil do Erik (filtrando apenas ativos por padrão)."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                conditions = ["user_id = %s"]
                params: List[Any] = [user_id]
                if active_only:
                    conditions.append("COALESCE(status, 'active') = 'active'")
                if category:
                    conditions.append("category = %s")
                    params.append(category)
                if project_slug:
                    conditions.append("project_slug = %s")
                    params.append(project_slug)
                params.append(limit)

                where_clause = " AND ".join(conditions)
                await cur.execute(
                    "SELECT id, category, insight, source, created_at, "
                    "COALESCE(status, 'active'), project_slug, valid_from, valid_until, superseded_by "
                    f"FROM user_insights WHERE {where_clause} ORDER BY created_at DESC LIMIT %s",
                    tuple(params)
                )
                rows = await cur.fetchall()
                results = []
                for r in rows:
                    item = {
                        "id": str(r[0]),
                        "category": r[1],
                        "insight": r[2],
                        "source": r[3],
                        "created_at": r[4].isoformat() if r[4] else None,
                    }
                    if len(r) >= 10:
                        item.update({
                            "status": r[5] or "active",
                            "project_slug": r[6],
                            "valid_from": r[7].isoformat() if r[7] else None,
                            "valid_until": r[8].isoformat() if r[8] else None,
                            "superseded_by": str(r[9]) if r[9] else None,
                        })
                    else:
                        item.update({
                            "status": "active",
                            "project_slug": None,
                            "valid_from": None,
                            "valid_until": None,
                            "superseded_by": None,
                        })
                    results.append(item)
                return results

    async def supersede_user_insight(self, old_insight_id: str, new_insight_id: str) -> bool:
        """Marca um insight antigo como substituído (superseded) preservando o histórico temporal."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE user_insights SET status = 'superseded', valid_until = CURRENT_TIMESTAMP, "
                    "superseded_by = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (new_insight_id, old_insight_id)
                )
                return True

    async def archive_user_insight(self, insight_id: str) -> bool:
        """Arquiva um insight obsoleto sem apagá-lo do histórico."""
        pool = await self.get_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE user_insights SET status = 'archived', valid_until = CURRENT_TIMESTAMP, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (insight_id,)
                )
                return True

    # --- Gestão de Sessões Conversacionais (Telegram / Contexto Inicial) ---

    def _get_memory_sessions(self) -> Dict[str, Dict[str, Any]]:
        """Acesso lazy ao fallback em memória (resiliente a instâncias criadas via __new__)."""
        store = getattr(self, "_memory_sessions", None)
        if store is None:
            store = {}
            self._memory_sessions = store
        return store

    @staticmethod
    def _format_thread_id(user_id: str, session_count: int) -> str:
        return f"tg-{user_id}-s{session_count}"

    async def resolve_session(
        self,
        user_id: str,
        chat_id: str,
        threshold_seconds: int = 7200,
    ) -> Dict[str, Any]:
        """
        Resolve a sessão conversacional ativa do usuário e gera um `thread_id` isolado por sessão.
        Dispara uma nova sessão (rotacionando `thread_id = tg-{user_id}-s{session_count}`) quando:
        1. Primeira interação registrada do usuário.
        2. Mais de `threshold_seconds` (padrão: 2h) de inatividade desde a última mensagem.
        3. Mudança de dia civil no fuso de São Paulo (America/Sao_Paulo).
        Atualiza `last_interaction_at` e `session_count` no Supabase (com fallback em memória).
        """
        from zoneinfo import ZoneInfo
        from datetime import datetime, timezone
        sp_tz = ZoneInfo("America/Sao_Paulo")
        now_utc = datetime.now(timezone.utc)
        now_sp = now_utc.astimezone(sp_tz)
        mem_key = f"{user_id}:{chat_id}"

        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT last_interaction_at, session_count, COALESCE(last_extracted_session, 0) "
                        "FROM chat_sessions WHERE user_id = %s AND chat_id = %s",
                        (user_id, chat_id)
                    )
                    row = await cur.fetchone()
                    previous_session_count = None
                    should_extract_previous = False
                    last_extracted = 0

                    if row is None:
                        is_new_session = True
                        new_count = 1
                    else:
                        last_utc = row[0]
                        session_count = row[1] or 1
                        last_extracted = int(row[2] or 0) if len(row) >= 3 else 0
                        if last_utc.tzinfo is None:
                            last_utc = last_utc.replace(tzinfo=timezone.utc)
                        last_sp = last_utc.astimezone(sp_tz)

                        elapsed = (now_utc - last_utc).total_seconds()
                        if elapsed >= threshold_seconds or now_sp.date() != last_sp.date():
                            is_new_session = True
                            new_count = session_count + 1
                            previous_session_count = session_count
                            should_extract_previous = last_extracted < session_count
                        else:
                            is_new_session = False
                            new_count = session_count

                    await cur.execute("""
                        INSERT INTO chat_sessions (user_id, chat_id, last_interaction_at, session_count)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (user_id, chat_id)
                        DO UPDATE SET last_interaction_at = EXCLUDED.last_interaction_at,
                                      session_count = EXCLUDED.session_count;
                    """, (user_id, chat_id, now_utc, new_count))

                    self._get_memory_sessions()[mem_key] = {
                        "last_interaction_at": now_utc,
                        "session_count": new_count,
                        "last_extracted_session": last_extracted,
                    }
                    result = {
                        "is_new_session": is_new_session,
                        "session_count": new_count,
                        "thread_id": self._format_thread_id(user_id, new_count),
                    }
                    if previous_session_count is not None:
                        result["previous_session_count"] = previous_session_count
                        result["should_extract_previous"] = should_extract_previous
                    return result
        except Exception as e:
            logger.warning("Falha ao resolver sessão no Supabase (%s). Usando fallback em memória.", e)
            store = self._get_memory_sessions()
            prev = store.get(mem_key)
            previous_session_count = None
            should_extract_previous = False
            last_extracted = int(prev.get("last_extracted_session", 0)) if prev else 0

            if prev is None:
                is_new_session = True
                new_count = 1
            else:
                last_utc = prev["last_interaction_at"]
                last_sp = last_utc.astimezone(sp_tz)
                elapsed = (now_utc - last_utc).total_seconds()
                if elapsed >= threshold_seconds or now_sp.date() != last_sp.date():
                    is_new_session = True
                    previous_session_count = prev["session_count"]
                    should_extract_previous = last_extracted < previous_session_count
                    new_count = prev["session_count"] + 1
                else:
                    is_new_session = False
                    new_count = prev["session_count"]

            store[mem_key] = {
                "last_interaction_at": now_utc,
                "session_count": new_count,
                "last_extracted_session": last_extracted,
            }
            result = {
                "is_new_session": is_new_session,
                "session_count": new_count,
                "thread_id": self._format_thread_id(user_id, new_count),
            }
            if previous_session_count is not None:
                result["previous_session_count"] = previous_session_count
                result["should_extract_previous"] = should_extract_previous
            return result

    async def start_new_session(self, user_id: str, chat_id: str) -> Dict[str, Any]:
        """
        Força imediatamente a abertura de uma nova sessão limpa (comando /novo no Telegram),
        incrementando `session_count` e gerando um novo `thread_id` isolado.
        """
        from datetime import datetime, timezone
        now_utc = datetime.now(timezone.utc)
        mem_key = f"{user_id}:{chat_id}"

        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT session_count, COALESCE(last_extracted_session, 0) "
                        "FROM chat_sessions WHERE user_id = %s AND chat_id = %s",
                        (user_id, chat_id)
                    )
                    row = await cur.fetchone()
                    prev_count = int(row[0] or 0) if row else 0
                    last_extracted = int(row[1] or 0) if (row and len(row) >= 2) else 0
                    new_count = prev_count + 1

                    await cur.execute("""
                        INSERT INTO chat_sessions (user_id, chat_id, last_interaction_at, session_count)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (user_id, chat_id)
                        DO UPDATE SET last_interaction_at = EXCLUDED.last_interaction_at,
                                      session_count = EXCLUDED.session_count;
                    """, (user_id, chat_id, now_utc, new_count))

                    self._get_memory_sessions()[mem_key] = {
                        "last_interaction_at": now_utc,
                        "session_count": new_count,
                        "last_extracted_session": last_extracted,
                    }
                    result = {
                        "is_new_session": True,
                        "session_count": new_count,
                        "thread_id": self._format_thread_id(user_id, new_count),
                    }
                    if prev_count >= 1:
                        result["previous_session_count"] = prev_count
                        result["should_extract_previous"] = last_extracted < prev_count
                    return result
        except Exception as e:
            logger.warning("Falha ao iniciar nova sessão no Supabase (%s). Usando fallback em memória.", e)
            store = self._get_memory_sessions()
            prev = store.get(mem_key)
            prev_count = int(prev["session_count"]) if prev else 0
            last_extracted = int(prev.get("last_extracted_session", 0)) if prev else 0
            new_count = prev_count + 1
            store[mem_key] = {
                "last_interaction_at": now_utc,
                "session_count": new_count,
                "last_extracted_session": last_extracted,
            }
            result = {
                "is_new_session": True,
                "session_count": new_count,
                "thread_id": self._format_thread_id(user_id, new_count),
            }
            if prev_count >= 1:
                result["previous_session_count"] = prev_count
                result["should_extract_previous"] = last_extracted < prev_count
            return result

    async def get_idle_unextracted_sessions(self, idle_seconds: int = 7200) -> List[Dict[str, Any]]:
        """Retorna sessões ociosas há pelo menos `idle_seconds` que ainda não passaram pelo Mem0."""
        from datetime import datetime, timezone
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT user_id, chat_id, session_count FROM chat_sessions "
                        "WHERE COALESCE(last_extracted_session, 0) < session_count "
                        "AND EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - last_interaction_at)) >= %s",
                        (idle_seconds,)
                    )
                    rows = await cur.fetchall()
                    return [
                        {"user_id": str(r[0]), "chat_id": str(r[1]), "session_count": int(r[2])}
                        for r in rows
                    ]
        except Exception as e:
            logger.debug("Fallback em memória ao buscar sessões ociosas não extraídas: %s", e)
            now_utc = datetime.now(timezone.utc)
            results: List[Dict[str, Any]] = []
            for key, data in self._get_memory_sessions().items():
                try:
                    u_id, c_id = key.split(":", 1)
                except ValueError:
                    continue
                s_count = int(data.get("session_count", 0))
                last_ext = int(data.get("last_extracted_session", 0))
                last_dt = data.get("last_interaction_at")
                if last_dt and last_ext < s_count and (now_utc - last_dt).total_seconds() >= idle_seconds:
                    results.append({"user_id": u_id, "chat_id": c_id, "session_count": s_count})
            return results

    async def mark_session_extracted(self, user_id: str, chat_id: str, session_number: int) -> None:
        """Registra que a sessão `session_number` já foi processada pelo Mem0."""
        mem_key = f"{user_id}:{chat_id}"
        mem_entry = self._get_memory_sessions().get(mem_key)
        if mem_entry is not None:
            mem_entry["last_extracted_session"] = max(
                int(mem_entry.get("last_extracted_session", 0)),
                int(session_number),
            )
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE chat_sessions "
                        "SET last_extracted_session = GREATEST(COALESCE(last_extracted_session, 0), %s) "
                        "WHERE user_id = %s AND chat_id = %s",
                        (int(session_number), user_id, chat_id)
                    )
        except Exception as e:
            logger.warning("Falha ao marcar sessão %s como extraída no Supabase: %s", session_number, e)

    async def check_and_update_session(
        self,
        user_id: str,
        chat_id: str,
        threshold_seconds: int = 7200,
    ) -> bool:
        """
        Wrapper retrocompatível que retorna apenas o booleano `is_new_session`.
        """
        res = await self.resolve_session(user_id, chat_id, threshold_seconds=threshold_seconds)
        return bool(res.get("is_new_session", False))

    async def get_session_info(self, user_id: str, chat_id: str) -> Optional[Dict[str, Any]]:
        """Retorna metadados da sessão conversacional atual (com fallback em memória)."""
        mem_key = f"{user_id}:{chat_id}"
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT last_interaction_at, session_count, metadata FROM chat_sessions WHERE user_id = %s AND chat_id = %s",
                        (user_id, chat_id)
                    )
                    row = await cur.fetchone()
                    if row:
                        return {
                            "last_interaction_at": row[0].isoformat() if row[0] else None,
                            "session_count": row[1],
                            "metadata": row[2] or {},
                        }
        except Exception as e:
            logger.warning("Erro ao buscar session_info: %s", e)

        mem = self._get_memory_sessions().get(mem_key)
        if mem:
            last_dt = mem.get("last_interaction_at")
            return {
                "last_interaction_at": last_dt.isoformat() if hasattr(last_dt, "isoformat") else last_dt,
                "session_count": mem.get("session_count", 1),
                "metadata": {},
            }
        return None

    # --- Persistência de Jobs Assíncronos (Operatives — Fase 2) ---

    def _get_memory_jobs(self) -> Dict[str, Dict[str, Any]]:
        """Fallback em memória lazy para agent_jobs (resiliente a __new__ e Supabase offline)."""
        store = getattr(self, "_memory_jobs", None)
        if store is None:
            store = {}
            self._memory_jobs = store
        return store

    @staticmethod
    def _parse_json_field(val: Any, default: Any = None) -> Any:
        if val is None:
            return default
        if isinstance(val, (dict, list)):
            return val
        if isinstance(val, str):
            try:
                return json.loads(val)
            except Exception:
                return default
        return default

    @classmethod
    def _row_to_agent_job(cls, r: Any) -> Dict[str, Any]:
        return {
            "id": str(r[0]),
            "user_id": str(r[1]),
            "chat_id": str(r[2]),
            "job_type": str(r[3]),
            "status": str(r[4]),
            "payload": cls._parse_json_field(r[5], {}),
            "result": cls._parse_json_field(r[6], None),
            "error": r[7],
            "attempts": int(r[8] or 0),
            "notify_telegram": bool(r[9]) if r[9] is not None else True,
            "created_at": r[10].isoformat() if hasattr(r[10], "isoformat") else r[10],
            "started_at": r[11].isoformat() if hasattr(r[11], "isoformat") else r[11],
            "completed_at": r[12].isoformat() if hasattr(r[12], "isoformat") else r[12],
        }

    async def create_agent_job(
        self,
        user_id: str,
        chat_id: str,
        job_type: str,
        payload: Dict[str, Any],
        notify_telegram: bool = True,
    ) -> str:
        """Cria um novo job de Operative em status PENDING."""
        import uuid
        from datetime import datetime, timezone

        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "INSERT INTO agent_jobs (user_id, chat_id, job_type, status, payload, attempts, notify_telegram) "
                        "VALUES (%s, %s, %s, 'PENDING', %s, 0, %s) RETURNING id",
                        (user_id, chat_id, job_type, json.dumps(payload or {}), bool(notify_telegram)),
                    )
                    res = await cur.fetchone()
                    job_id = str(res[0])
                    self._get_memory_jobs()[job_id] = {
                        "id": job_id,
                        "user_id": user_id,
                        "chat_id": chat_id,
                        "job_type": job_type,
                        "status": "PENDING",
                        "payload": dict(payload or {}),
                        "result": None,
                        "error": None,
                        "attempts": 0,
                        "notify_telegram": bool(notify_telegram),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "started_at": None,
                        "completed_at": None,
                    }
                    return job_id
        except Exception as e:
            logger.warning("Falha ao criar agent_job no Supabase (%s). Usando fallback em memória.", e)
            job_id = str(uuid.uuid4())
            self._get_memory_jobs()[job_id] = {
                "id": job_id,
                "user_id": user_id,
                "chat_id": chat_id,
                "job_type": job_type,
                "status": "PENDING",
                "payload": dict(payload or {}),
                "result": None,
                "error": None,
                "attempts": 0,
                "notify_telegram": bool(notify_telegram),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "started_at": None,
                "completed_at": None,
            }
            return job_id

    async def mark_agent_job_running(self, job_id: str) -> int:
        """Marca job como RUNNING e incrementa contador de tentativas."""
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat()
        mem = self._get_memory_jobs().get(job_id)
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE agent_jobs SET status = 'RUNNING', attempts = COALESCE(attempts, 0) + 1, "
                        "started_at = CURRENT_TIMESTAMP WHERE id = %s RETURNING attempts",
                        (job_id,),
                    )
                    res = await cur.fetchone()
                    attempts = int(res[0]) if res else 1
                    if mem is not None:
                        mem["status"] = "RUNNING"
                        mem["attempts"] = attempts
                        mem["started_at"] = now_iso
                    return attempts
        except Exception as e:
            logger.warning("Falha ao marcar agent_job %s como RUNNING no Supabase: %s", job_id, e)
            if mem is not None:
                mem["status"] = "RUNNING"
                mem["attempts"] = int(mem.get("attempts", 0)) + 1
                mem["started_at"] = now_iso
                return mem["attempts"]
            return 1

    async def mark_agent_job_completed(self, job_id: str, result: Dict[str, Any]) -> None:
        """Marca job como COMPLETED e persiste o resultado estruturado."""
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat()
        mem = self._get_memory_jobs().get(job_id)
        if mem is not None:
            mem["status"] = "COMPLETED"
            mem["result"] = result
            mem["error"] = None
            mem["completed_at"] = now_iso
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE agent_jobs SET status = 'COMPLETED', result = %s, error = NULL, "
                        "completed_at = CURRENT_TIMESTAMP WHERE id = %s",
                        (json.dumps(result or {}), job_id),
                    )
        except Exception as e:
            logger.warning("Falha ao marcar agent_job %s como COMPLETED no Supabase: %s", job_id, e)

    async def mark_agent_job_failed(self, job_id: str, error: str) -> None:
        """Marca job como FAILED e persiste a mensagem de erro."""
        from datetime import datetime, timezone

        clean_err = str(error or "")[:2000]
        now_iso = datetime.now(timezone.utc).isoformat()
        mem = self._get_memory_jobs().get(job_id)
        if mem is not None:
            mem["status"] = "FAILED"
            mem["error"] = clean_err
            mem["completed_at"] = now_iso
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE agent_jobs SET status = 'FAILED', error = %s, "
                        "completed_at = CURRENT_TIMESTAMP WHERE id = %s",
                        (clean_err, job_id),
                    )
        except Exception as e:
            logger.warning("Falha ao marcar agent_job %s como FAILED no Supabase: %s", job_id, e)

    async def get_agent_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Busca um job por UUID completo ou prefixo (ex.: 8 primeiros caracteres)."""
        key = str(job_id or "").strip()
        if not key:
            return None
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    select_cols = (
                        "id, user_id, chat_id, job_type, status, payload, result, error, "
                        "attempts, notify_telegram, created_at, started_at, completed_at"
                    )
                    if len(key) >= 36:
                        await cur.execute(f"SELECT {select_cols} FROM agent_jobs WHERE id = %s", (key,))
                    else:
                        await cur.execute(
                            f"SELECT {select_cols} FROM agent_jobs WHERE CAST(id AS TEXT) LIKE %s "
                            "ORDER BY created_at DESC LIMIT 1",
                            (f"{key}%",),
                        )
                    row = await cur.fetchone()
                    if row:
                        return self._row_to_agent_job(row)
                    return None
        except Exception as e:
            logger.debug("Fallback em memória em get_agent_job(%s): %s", key, e)
            store = self._get_memory_jobs()
            if key in store:
                return dict(store[key])
            for jid, data in sorted(
                store.items(),
                key=lambda item: str(item[1].get("created_at") or ""),
                reverse=True,
            ):
                if jid.startswith(key):
                    return dict(data)
            return None

    async def list_recent_agent_jobs(self, user_id: Optional[str] = None, limit: int = 5) -> List[Dict[str, Any]]:
        """Lista os jobs mais recentes (opcionalmente filtrados por user_id)."""
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    select_cols = (
                        "id, user_id, chat_id, job_type, status, payload, result, error, "
                        "attempts, notify_telegram, created_at, started_at, completed_at"
                    )
                    if user_id:
                        await cur.execute(
                            f"SELECT {select_cols} FROM agent_jobs WHERE user_id = %s "
                            "ORDER BY created_at DESC LIMIT %s",
                            (user_id, limit),
                        )
                    else:
                        await cur.execute(
                            f"SELECT {select_cols} FROM agent_jobs ORDER BY created_at DESC LIMIT %s",
                            (limit,),
                        )
                    rows = await cur.fetchall()
                    return [self._row_to_agent_job(r) for r in rows]
        except Exception as e:
            logger.debug("Fallback em memória em list_recent_agent_jobs: %s", e)
            items = list(self._get_memory_jobs().values())
            if user_id:
                items = [j for j in items if j.get("user_id") == user_id]
            items.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
            return [dict(j) for j in items[:limit]]

    async def get_recoverable_agent_jobs(self, max_attempts: int = 2) -> List[Dict[str, Any]]:
        """Retorna jobs em PENDING ou RUNNING para auto-recovery no boot."""
        try:
            pool = await self.get_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT id, user_id, chat_id, job_type, status, payload, result, error, "
                        "attempts, notify_telegram, created_at, started_at, completed_at "
                        "FROM agent_jobs WHERE status IN ('PENDING', 'RUNNING') "
                        "ORDER BY created_at ASC"
                    )
                    rows = await cur.fetchall()
                    return [self._row_to_agent_job(r) for r in rows]
        except Exception as e:
            logger.debug("Fallback em memória em get_recoverable_agent_jobs: %s", e)
            return [
                dict(j)
                for j in self._get_memory_jobs().values()
                if j.get("status") in ("PENDING", "RUNNING")
            ]


