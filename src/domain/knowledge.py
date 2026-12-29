import asyncio
import os
import yaml
import hashlib
from typing import Optional, List, Dict, Any

from src.domain.models import KnowledgeResult
from src.services.registry import get_obsidian_service, get_vector_db_service
from src.services.obsidian import ObsidianService, sanitize_vault_filename
from src.services.vector_db import VectorDBService

# Lock transacional de escrita no Vault (por event loop) para evitar corrida
# sync -> write -> push entre múltiplos Operatives rodando em paralelo.
_VAULT_WRITE_LOCKS: Dict[int, asyncio.Lock] = {}


def _get_vault_write_lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    lock = _VAULT_WRITE_LOCKS.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _VAULT_WRITE_LOCKS[loop_id] = lock
    return lock

class KnowledgeDomainService:
    """
    Serviço de Domínio responsável pelas regras de conhecimento e notas do Obsidian Vault.
    Agnóstico de LangGraph, MCP ou qualquer interface de comunicação.
    """
    def __init__(
        self,
        obsidian_service: Optional[ObsidianService] = None,
        vector_db_service: Optional[VectorDBService] = None
    ):
        self._obsidian = obsidian_service
        self._vector_db = vector_db_service

    @property
    def obsidian(self) -> ObsidianService:
        if self._obsidian is None:
            self._obsidian = get_obsidian_service()
        return self._obsidian

    @property
    def vector_db(self) -> VectorDBService:
        if self._vector_db is None:
            self._vector_db = get_vector_db_service()
        return self._vector_db

    async def create_note(
        self,
        title: str,
        content: str,
        folder: str = "Inbox",
        frontmatter: Optional[Dict[str, Any]] = None,
        sync_vector_db: bool = True,
    ) -> KnowledgeResult:
        """
        Cria uma nova nota no Vault do Obsidian com versionamento Git e Write-Through imediato no Qdrant.
        """
        try:
            clean_title = sanitize_vault_filename(title)
            filename = f"{clean_title}.md" if not clean_title.endswith(".md") else clean_title
            relative_path = os.path.join(folder, filename).replace("\\", "/")
            commit_msg = f"Maeve: Criou nota '{clean_title}' em {folder}"

            async with _get_vault_write_lock():
                if frontmatter:
                    await self.obsidian.write_note_with_frontmatter(
                        relative_path, content, frontmatter, commit_message=commit_msg
                    )
                else:
                    await self.obsidian.write_note(relative_path, content, commit_message=commit_msg)

            # Write-Through imediato no Qdrant
            if sync_vector_db:
                try:
                    meta = {
                        "source": "obsidian",
                        "path": relative_path,
                        "title": title,
                        "folder": folder
                    }
                    if frontmatter:
                        meta.update({k: v for k, v in frontmatter.items() if isinstance(v, (str, int, float, bool, list))})
                    text_to_index = f"Título: {title}\nConteúdo: {content}"
                    await self.vector_db.upsert_documents(texts=[text_to_index], metadatas=[meta])
                except Exception as vec_err:
                    print(f"⚠️ [KnowledgeDomain] Nota salva mas falha ao indexar no Qdrant: {vec_err}")

            return KnowledgeResult(
                success=True,
                message=f"Nota '{title}' criada com sucesso na pasta '{folder}'.",
                path=relative_path
            )
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao criar nota: {str(e)}")

    async def append_to_daily_note(
        self,
        content: str,
        title: Optional[str] = None,
        category: str = "projeto",
        tags: Optional[List[str]] = None,
        date_str: Optional[str] = None,
    ) -> KnowledgeResult:
        """
        Anexa uma síntese estruturada de reunião, conversa, projeto ou brainstorming na Daily Note
        do dia (ex: 'Diário/YYYY-MM-DD.md').
        Garante o padrão anti-bagunça (Append-First), evitando fragmentação em micro-arquivos avulsos.
        Executa Write-Through no Qdrant para refletir o conteúdo atualizado em tempo real.
        """
        try:
            from src.domain.temporal import get_local_now
            now_sp = get_local_now()
            today_date = date_str or now_sp.strftime("%Y-%m-%d")
            time_str = now_sp.strftime("%H:%M")

            relative_path = f"Diário/{today_date}.md"
            session_title = title or "Sessão & Insights"

            tag_list = list(tags) if tags else []
            if category and category not in tag_list:
                tag_list.append(category)
            formatted_tags = " ".join([f"#{t.strip().lstrip('#')}" for t in tag_list if t.strip()])

            block = f"### [{time_str}] ⚡ {session_title}\n"
            if formatted_tags:
                block += f"- **Tags:** {formatted_tags}\n"
            block += f"\n{content.strip()}\n"

            commit_msg = f"Maeve: Registro de sessão diária ({today_date})"
            async with _get_vault_write_lock():
                await self.obsidian.append_note(
                    relative_path=relative_path,
                    content_to_append=block,
                    heading="## ⚡ Sessões & Insights Maeve",
                    commit_message=commit_msg,
                )

            # Write-Through re-index no Qdrant
            try:
                full_path = os.path.join(self.obsidian.vault_path, relative_path)
                updated_text = await self.obsidian.get_note_content(full_path)
                if updated_text:
                    meta = {
                        "source": "obsidian",
                        "path": relative_path,
                        "title": f"Daily Note {today_date}",
                        "folder": "Diário",
                        "date": today_date
                    }
                    await self.vector_db.upsert_documents(
                        texts=[f"Título: Daily Note {today_date}\nConteúdo: {updated_text}"],
                        metadatas=[meta]
                    )
            except Exception as vec_err:
                print(f"⚠️ [KnowledgeDomain] Falha ao reindexar Daily Note no Qdrant: {vec_err}")

            return KnowledgeResult(
                success=True,
                message=f"Sessão '{session_title}' anexada com sucesso em '{relative_path}'.",
                path=relative_path
            )
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao anexar à Daily Note: {str(e)}")

    async def list_folders(self) -> KnowledgeResult:
        """Lista pastas principais no Vault."""
        try:
            folders = await self.obsidian.list_folders()
            msg = "Pastas disponíveis:\n" + "\n".join([f"- {f}" for f in folders]) if folders else "Nenhuma pasta encontrada."
            return KnowledgeResult(success=True, message=msg, data=folders)
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao listar pastas: {str(e)}")

    async def delete_item(self, relative_path: str) -> KnowledgeResult:
        """Remove um arquivo ou pasta do Vault e expurga os pontos no Qdrant."""
        try:
            success = await self.obsidian.delete_item(
                relative_path,
                commit_message=f"Maeve: Removeu '{relative_path}'"
            )
            if success:
                try:
                    await self.vector_db.delete_by_path(relative_path)
                except Exception as vec_err:
                    print(f"⚠️ [KnowledgeDomain] Falha ao remover '{relative_path}' do Qdrant: {vec_err}")
            msg = f"Item '{relative_path}' removido." if success else f"Erro: Caminho '{relative_path}' não encontrado."
            return KnowledgeResult(success=success, message=msg, path=relative_path)
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao deletar item: {str(e)}")

    async def move_item(self, old_path: str, new_path: str) -> KnowledgeResult:
        """Move ou renomeia um arquivo ou pasta no Vault e atualiza o índice no Qdrant."""
        try:
            success = await self.obsidian.move_item(
                old_path,
                new_path,
                commit_message=f"Maeve: Moveu '{old_path}' para '{new_path}'"
            )
            if success:
                try:
                    await self.vector_db.delete_by_path(old_path)
                    full_path = os.path.join(self.obsidian.vault_path, new_path)
                    content = await self.obsidian.get_note_content(full_path)
                    if content:
                        meta = await self.obsidian.get_note_metadata(new_path)
                        await self.vector_db.upsert_documents(
                            texts=[f"Título: {meta['title']}\nConteúdo: {content}"],
                            metadatas=[{
                                "source": "obsidian",
                                "path": new_path,
                                "title": meta['title'],
                                "folder": meta.get('folder', '')
                            }]
                        )
                except Exception as vec_err:
                    print(f"⚠️ [KnowledgeDomain] Falha ao atualizar Qdrant após mover item: {vec_err}")
            msg = f"Item movido para '{new_path}'." if success else f"Erro ao mover '{old_path}'."
            return KnowledgeResult(success=success, message=msg, path=new_path)
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao mover: {str(e)}")

    async def search_semantic(
        self,
        query: str,
        limit: int = 5,
        score_threshold: Optional[float] = None
    ) -> KnowledgeResult:
        """Busca semântica vetorial com score cossenoidal e limiar de similaridade."""
        try:
            results = await self.vector_db.search_context(query, limit=limit, score_threshold=score_threshold)
            if not results:
                return KnowledgeResult(success=True, message="Nenhum resultado relevante encontrado.", data=[])

            lines = []
            for i, r in enumerate(results, 1):
                content = r.get("content", "").strip()
                meta = r.get("metadata", {})
                score = r.get("score")
                score_str = f" [Score: {score:.3f}]" if score is not None else ""
                title = meta.get("title", meta.get("path", "Nota"))
                path = meta.get("path", "desconhecido")
                lines.append(f"## [{i}] {title}{score_str}\nCaminho: {path}\n\n{content}")

            return KnowledgeResult(
                success=True,
                message="\n\n---\n\n".join(lines),
                data=results
            )
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro na busca semântica: {str(e)}", data=[])

    async def batch_move_notes(self, moves: List[Dict[str, str]]) -> KnowledgeResult:
        """
        Move múltiplas notas no Obsidian de forma atômica com um único commit/push final.
        """
        if not moves:
            return KnowledgeResult(success=False, message="Nenhuma movimentação informada.")
        try:
            res = await self.obsidian.batch_move_items(moves)
            success_count = res.get("success_count", 0)
            failed_count = res.get("failed_count", 0)
            msg = f"Movimentação em lote concluída: {success_count} notas movidas com sucesso."
            if failed_count > 0:
                msg += f" ({failed_count} falhas registradas)."
            return KnowledgeResult(
                success=(success_count > 0 or failed_count == 0),
                message=msg,
                data=res
            )
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro na movimentação em lote: {str(e)}")

    async def cleanup_empty_folders(self) -> KnowledgeResult:
        """Remove pastas vazias no Vault."""
        try:
            removed = await self.obsidian.cleanup_empty_folders(commit_message="Maeve: Limpeza de pastas")
            msg = "Pastas removidas:\n" + "\n".join([f"- {f}" for f in removed]) if removed else "Nenhuma pasta vazia."
            return KnowledgeResult(success=True, message=msg, data=removed)
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro na limpeza: {str(e)}")

    async def list_notes(self) -> KnowledgeResult:
        """Lista todas as notas no Vault."""
        try:
            notes = await self.obsidian.list_all_notes()
            msg = "Notas encontradas:\n" + "\n".join([f"- {n}" for n in notes]) if notes else "Nenhuma nota."
            return KnowledgeResult(success=True, message=msg, data=notes)
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao listar notas: {str(e)}")

    async def get_note_details(self, relative_path: str) -> KnowledgeResult:
        """Retorna metadados e frontmatter de uma nota."""
        try:
            metadata = await self.obsidian.get_note_metadata(relative_path)
            if not metadata:
                return KnowledgeResult(success=False, message=f"Erro: Nota '{relative_path}' não encontrada.")
            fm_str = yaml.dump(metadata.get('frontmatter', {}), allow_unicode=True) if metadata.get('frontmatter') else "Nenhum YAML"
            links_str = ', '.join(metadata.get('links', [])) or "Nenhum link"
            msg = f"Título: {metadata.get('title')}\nLinks: {links_str}\nYAML:\n{fm_str}"
            return KnowledgeResult(success=True, message=msg, path=relative_path, data=metadata)
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao ler metadados: {str(e)}")

    async def get_note_content(self, relative_path: str) -> KnowledgeResult:
        """
        Lê o conteúdo textual completo de uma nota.
        Consulta prioritariamente o Qdrant (fonte canônica de consulta e contexto),
        com fallback transparente para o disco local se ainda não estiver indexada.
        """
        try:
            # 1. Consulta prioritária no Qdrant
            clean_rel = relative_path.replace("\\", "/")
            doc = await self.vector_db.get_by_path(clean_rel)
            if doc and doc.get("content"):
                return KnowledgeResult(
                    success=True,
                    message=doc["content"],
                    path=clean_rel,
                    data=doc["content"]
                )

            # 2. Fallback para disco local caso seja uma nota recém-criada
            full_path = os.path.join(self.obsidian.vault_path, relative_path)
            content = await self.obsidian.get_note_content(full_path)
            if content is not None and content.strip():
                return KnowledgeResult(success=True, message=content, path=clean_rel, data=content)
            return KnowledgeResult(success=False, message=f"Nota '{relative_path}' não encontrada.")
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro ao ler conteúdo: {str(e)}")

    async def search_knowledge_context(
        self,
        query: str,
        limit: int = 5,
        score_threshold: Optional[float] = 0.68,
        recent_messages: Optional[List[Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Busca semântica enriquecida com Contextual Query Expansion (Sprint 23).
        Caso a consulta seja elíptica ou anafórica e haja histórico recente,
        enriquece os termos antes de calcular a similaridade cossenoidal no Qdrant.
        """
        effective_query = query
        if recent_messages:
            try:
                from src.domain.query_expansion import ContextualQueryExpander
                expander = ContextualQueryExpander()
                effective_query = expander.expand_query(query, recent_messages)
            except Exception as exp_err:
                print(f"⚠️ [KnowledgeDomain] Falha ao expandir consulta: {exp_err}")
        return await self.vector_db.search_context(
            effective_query, limit=limit, score_threshold=score_threshold
        )

    async def sync_knowledge(self) -> KnowledgeResult:
        """
        Sincroniza o repositório Git em modo ultra-leve (shallow + sparse) e reindexa
        incrementalmente o Vault no Qdrant.
        - Identifica notas alteradas via hash SHA-256 e pula notas idênticas (zero desperdício de tokens).
        - Remove do Qdrant notas deletadas no repositório.
        - Processa upserts em batches seguros contra timeouts na OpenAI.
        """
        try:
            await self.obsidian.sync()
            # Garante envio de quaisquer commits locais pendentes (ex: criados anteriormente sem push)
            try:
                await self.obsidian.push("Maeve: Sincronização de notas pendentes")
            except Exception as push_err:
                print(f"Aviso ao verificar commits pendentes no sync: {push_err}")

            notes = await self.obsidian.list_all_notes()
            indexed_map = await self.vector_db.get_indexed_metadata_map()

            texts_to_upsert: List[str] = []
            metas_to_upsert: List[Dict[str, Any]] = []
            skipped_count = 0
            current_paths = set()

            for note_path in notes:
                clean_path = note_path.replace("\\", "/")
                current_paths.add(clean_path)
                full_path = os.path.join(self.obsidian.vault_path, note_path)
                content = await self.obsidian.get_note_content(full_path)
                if not content or not content.strip():
                    continue

                meta = await self.obsidian.get_note_metadata(note_path)
                text_to_index = f"Título: {meta.get('title', clean_path)}\nConteúdo: {content}"
                content_hash = hashlib.sha256(text_to_index.encode("utf-8")).hexdigest()

                # Checagem incremental: se o hash já bate com o que está no Qdrant, pula re-embedding
                if indexed_map.get(clean_path) == content_hash:
                    skipped_count += 1
                    continue

                texts_to_upsert.append(text_to_index)
                metas_to_upsert.append({
                    "source": "obsidian",
                    "path": clean_path,
                    "title": meta.get("title", ""),
                    "folder": meta.get("folder", ""),
                    "content_hash": content_hash
                })

            # Detecta e remove notas apagadas no repositório
            deleted_count = 0
            for old_path in indexed_map.keys():
                if old_path not in current_paths:
                    try:
                        await self.vector_db.delete_by_path(old_path)
                        deleted_count += 1
                    except Exception as del_err:
                        print(f"Aviso ao expurgar '{old_path}' do Qdrant: {del_err}")

            # Upsert seguro em batches
            if texts_to_upsert:
                await self.vector_db.upsert_documents(
                    texts=texts_to_upsert,
                    metadatas=metas_to_upsert,
                    batch_size=25
                )

            total_synced = len(texts_to_upsert)
            msg = (
                f"Sincronização concluída com sucesso: {total_synced} notas atualizadas/indexadas, "
                f"{skipped_count} notas mantidas (sem alterações), {deleted_count} removidas."
            )
            return KnowledgeResult(
                success=True,
                message=msg,
                data={
                    "updated": total_synced,
                    "unchanged": skipped_count,
                    "deleted": deleted_count,
                    "total_vault": len(notes)
                }
            )
        except Exception as e:
            return KnowledgeResult(success=False, message=f"Erro na sincronização: {str(e)}")
