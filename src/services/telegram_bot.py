import os
import re
import hmac
import asyncio
import logging
import tempfile
from typing import List, Tuple, Optional
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, ContextTypes, MessageHandler, filters, CommandHandler, CallbackQueryHandler
from openai import AsyncOpenAI
from src.services.document_parser import DocumentParserService

# Configuração de Logs
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)

def format_telegram_markdown(text: str) -> str:
    """
    Normaliza a saída Markdown para o padrão estrito do Telegram (Markdown v1):
    - Converte headers Markdown ('# Título', '## Título') em negrito '*Título*'.
    - Converte negrito padrão ('**texto**') para negrito Telegram ('*texto*').
    - Preserva intactos blocos de código (``` e `).
    """
    if not text:
        return ""

    # 1. Isola blocos de código com placeholders para não alterar conteúdo técnico interno
    code_blocks = []
    def save_code_block(match):
        code_blocks.append(match.group(0))
        return f"@@CODE_BLOCK_{len(code_blocks)-1}@@"

    # Salva blocos pré-formatados (```...```) e código inline (`...`)
    processed = re.sub(r"```[\s\S]*?```", save_code_block, text)
    processed = re.sub(r"`[^`\n]+`", save_code_block, processed)

    # 2. Converte headers (# Titulo, ## Titulo, ### Titulo) em negrito (*Titulo*)
    processed = re.sub(r"^[ \t]*#{1,6}\s+(.+?)[ \t]*$", r"*\1*", processed, flags=re.MULTILINE)

    # 3. Converte negrito Markdown padrão (**texto**) para negrito Telegram (*texto*)
    processed = re.sub(r"\*\*(.+?)\*\*", r"*\1*", processed)

    # 4. Remove marcações triplas redundantes (***texto*** -> *texto*)
    processed = re.sub(r"\*{3,}(.+?)\*{3,}", r"*\1*", processed)

    # 5. Restaura os blocos de código intactos
    for i, block in enumerate(code_blocks):
        processed = processed.replace(f"@@CODE_BLOCK_{i}@@", block)

    return processed


def _heal_markdown_boundary(chunk: str, next_chunk: str) -> Tuple[str, str]:
    """
    Assegura que entidades de formatação do Markdown (blocos de código, inline code, negrito)
    não fiquem abertas no final de um chunk e reabre adequadamente no início do chunk seguinte.
    """
    # 1. Blocos de código (```)
    code_block_matches = re.findall(r"```([a-zA-Z0-9_-]*)", chunk)
    total_code_fences = len(re.findall(r"```", chunk))
    if total_code_fences % 2 != 0:
        last_lang = code_block_matches[-1] if code_block_matches else ""
        chunk = chunk.rstrip() + "\n```"
        next_chunk = f"```{last_lang}\n" + next_chunk.lstrip()

    # 2. Código inline (crase única `)
    temp = re.sub(r"```[\s\S]*?```", "", chunk)
    single_ticks = len(re.findall(r"`", temp))
    if single_ticks % 2 != 0:
        chunk = chunk + "`"
        next_chunk = "`" + next_chunk

    # 3. Negrito Telegram (*)
    temp_no_code = re.sub(r"```[\s\S]*?```", "", chunk)
    temp_no_code = re.sub(r"`[^`\n]+`", "", temp_no_code)
    asterisks = len(re.findall(r"\*", temp_no_code))
    if asterisks % 2 != 0:
        chunk = chunk + "*"
        next_chunk = "*" + next_chunk

    return chunk, next_chunk


def split_into_semantic_chunks(
    text: str,
    max_chunk_size: int = 1200,
    target_chunk_size: int = 800,
    max_messages: int = 4
) -> List[str]:
    """
    Divide um texto extenso em balões de mensagem menores com quebras semanticamente naturais
    (parágrafos e sentenças), simulando um fluxo humano de pensamento e respeitando os limites do Telegram.
    """
    if not text or not text.strip():
        return []

    text = text.strip()
    if len(text) <= max_chunk_size:
        return [text]

    paragraphs = text.split("\n\n")
    atomic_pieces: List[str] = []

    for p in paragraphs:
        p = p.strip()
        if not p:
            continue
        if len(p) <= max_chunk_size:
            atomic_pieces.append(p)
        else:
            lines = re.split(r"((?<=[.!?])\s+|\n)", p)
            current_piece = ""
            for line in lines:
                if not line:
                    continue
                if len(current_piece) + len(line) <= max_chunk_size:
                    current_piece += line
                else:
                    if current_piece.strip():
                        atomic_pieces.append(current_piece.strip())
                    current_piece = line
            if current_piece.strip():
                atomic_pieces.append(current_piece.strip())

    raw_chunks: List[str] = []
    current_chunk = ""
    for piece in atomic_pieces:
        if not current_chunk:
            current_chunk = piece
        elif (len(current_chunk) + len(piece) + 2 <= max_chunk_size) and (len(current_chunk) < target_chunk_size):
            current_chunk += "\n\n" + piece
        else:
            raw_chunks.append(current_chunk)
            current_chunk = piece
    if current_chunk:
        raw_chunks.append(current_chunk)

    healed_chunks: List[str] = []
    for i in range(len(raw_chunks)):
        if i == 0:
            healed_chunks.append(raw_chunks[i])
        else:
            prev_chunk, curr_chunk = _heal_markdown_boundary(healed_chunks[-1], raw_chunks[i])
            healed_chunks[-1] = prev_chunk
            healed_chunks.append(curr_chunk)

    if len(healed_chunks) > max_messages:
        consolidated = healed_chunks[:max_messages - 1]
        remaining = "\n\n".join(healed_chunks[max_messages - 1:])
        if len(remaining) > 3800:
            remaining = remaining[:3800] + "\n\n📌 _(Conteúdo extenso resumido. Detalhes completos preservados no histórico.)_"
        consolidated.append(remaining)
        healed_chunks = consolidated

    return healed_chunks


class TelegramService:
    def __init__(self):
        self.token = os.getenv("TELEGRAM_BOT_TOKEN")
        self.allowed_user_id = os.getenv("TELEGRAM_ALLOWED_USER_ID")
        self.application = None
        # O agente será injetado ou acessado via main para evitar dupla inicialização de recursos pesados
        self.maeve = None 
        self.openai_client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        self._bg_tasks = set()
        
        if not self.token:
            logging.error("TELEGRAM_BOT_TOKEN não encontrado no ambiente.")

    def _is_user_authorized(self, user_id: str) -> bool:
        """
        Valida o remetente contra TELEGRAM_ALLOWED_USER_ID (fail-closed).
        Como o bot do Telegram recebe mensagens da internet pública, nunca permite acesso
        sem um TELEGRAM_ALLOWED_USER_ID explicitamente configurado.
        """
        allowed = (self.allowed_user_id or os.getenv("TELEGRAM_ALLOWED_USER_ID") or "").strip()
        if not allowed:
            logging.error(
                "🚫 [Telegram Auth] TELEGRAM_ALLOWED_USER_ID não configurado — bloqueando usuário %s.",
                user_id,
            )
            return False
        return hmac.compare_digest(str(user_id).strip(), allowed)

    def _schedule_previous_session_extraction(
        self,
        user_id: str,
        chat_id: str,
        session_meta: dict,
    ) -> None:
        """Agenda em background a extração Mem0 da sessão encerrada sem atrasar o turno atual."""
        prev_count = session_meta.get("previous_session_count")
        should_extract = session_meta.get("should_extract_previous", False)
        if not prev_count or not should_extract:
            return

        async def _run_extraction():
            try:
                from src.services.registry import get_memory_evolution_service
                evo = get_memory_evolution_service()
                await evo.process_closed_session(user_id, chat_id, int(prev_count))
            except Exception as err:
                logging.warning(
                    f"Aviso ao extrair memória Mem0 da sessão anterior {user_id}-s{prev_count}: {err}"
                )

        if not hasattr(self, "_bg_tasks"):
            self._bg_tasks = set()
        task = asyncio.create_task(_run_extraction())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handler para o comando /start."""
        user_id = str(update.effective_user.id)
        if not self._is_user_authorized(user_id):
            await update.message.reply_text("Sinto muito, mas não estou autorizada a conversar com você.")
            return

        await update.message.reply_text(
            f"Olá {update.effective_user.first_name}! Eu sou a Maeve.\n"
            "Seu Second Brain está conectado via Telegram. Como posso te ajudar?"
        )

    async def diario_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handler para o comando /diario — inicia o ritual de reflexão noturna."""
        user_id = str(update.effective_user.id)
        if not self._is_user_authorized(user_id):
            await update.message.reply_text("Sinto muito, mas não estou autorizada a conversar com você.")
            return

        from src.services.registry import get_journal_service
        journal_svc = get_journal_service()
        greeting = journal_svc.get_greeting()
        await update.message.reply_text(greeting, parse_mode="Markdown")

    async def novo_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handler para o comando /novo (e /reset) — inicia uma nova sessão limpa no Telegram."""
        user_id = str(update.effective_user.id)
        chat_id = str(update.effective_chat.id)
        if not self._is_user_authorized(user_id):
            await update.message.reply_text("Sinto muito, mas não estou autorizada a conversar com você.")
            return

        from src.services.registry import get_database_service, get_session_service
        db_service = get_database_service()
        session_service = get_session_service()

        session_meta = await db_service.start_new_session(user_id, chat_id)
        session_service.invalidate_cache(user_id)
        self._schedule_previous_session_extraction(user_id, chat_id, session_meta)
        logging.info(
            f"✨ [Telegram Bot]: Nova sessão manual iniciada para usuário {user_id} -> {session_meta['thread_id']}"
        )
        await update.message.reply_text(
            "✨ Sessão zerada! Pode mandar o novo assunto que estou com o contexto limpo e atualizado."
        )

    async def _send_long_message(self, messageable, text: str, context: Optional[ContextTypes.DEFAULT_TYPE] = None, **kwargs):
        """
        Envia mensagens dividindo em blocos semanticamente naturais (fluxo humano de pensamento)
        com espaçamento de leitura agradável no Telegram, aplicando pacing com typing,
        notificações silenciosas a partir do 2º balão e cura de entidades Markdown.
        """
        formatted_text = format_telegram_markdown(text)
        chunks = split_into_semantic_chunks(formatted_text, max_chunk_size=1200, target_chunk_size=800, max_messages=4)

        if not chunks:
            chunks = [formatted_text] if formatted_text else []

        for idx, chunk in enumerate(chunks):
            is_first = (idx == 0)
            send_kwargs = dict(kwargs)

            if not is_first:
                send_kwargs["disable_notification"] = True
                try:
                    if hasattr(messageable, "chat") and hasattr(messageable.chat, "send_action"):
                        await messageable.chat.send_action(action="typing")
                    elif context and hasattr(context, "bot") and hasattr(messageable, "chat_id"):
                        await context.bot.send_chat_action(chat_id=messageable.chat_id, action="typing")
                except Exception:
                    pass
                await asyncio.sleep(1.0)

            try:
                await messageable.reply_text(chunk, parse_mode="Markdown", **send_kwargs)
            except Exception as md_err:
                logging.warning(f"Falha ao enviar chunk {idx + 1} com parse_mode='Markdown' ({md_err}). Enviando como texto simples...")
                try:
                    await messageable.reply_text(chunk, **send_kwargs)
                except Exception as send_err:
                    logging.error(f"Erro definitivo ao enviar chunk {idx + 1} para o Telegram: {send_err}")

    async def _respond_with_voice(self, text: str, update: Update, context: Optional[ContextTypes.DEFAULT_TYPE] = None):
        """Converte texto em áudio e envia para o usuário."""
        temp_voice_path = None
        try:
            user_id = str(update.effective_user.id)
            from src.services.registry import get_database_service
            db_service = get_database_service()
            
            # Busca a voz preferida do usuário (default: shimmer)
            voice = await db_service.get_user_preference(user_id, "tts_voice", "shimmer")
            
            # 1. Gera o áudio via OpenAI TTS
            response = await self.openai_client.audio.speech.create(
                model="tts-1",
                voice=voice, 
                input=text[:4096] # Limite do modelo TTS da OpenAI
            )
            
            # 2. Usa um arquivo temporário para salvar e enviar
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as temp_voice:
                temp_voice_path = temp_voice.name
            
            response.write_to_file(temp_voice_path)

            # 3. Envia o áudio de volta
            with open(temp_voice_path, "rb") as audio:
                await update.message.reply_voice(voice=audio)
                
        except Exception as e:
            logging.error(f"Erro no TTS: {e}")
            await self._send_long_message(update.message, f"⚠️ Tive um problema ao gerar minha resposta em áudio, mas aqui está o texto:\n\n{text}", context=context)
        finally:
            # 4. Limpeza garantida
            if temp_voice_path and os.path.exists(temp_voice_path):
                os.remove(temp_voice_path)

    async def change_voice_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Comando /voz para escolher a voz do assistente."""
        user_id = str(update.effective_user.id)
        if not self._is_user_authorized(user_id):
            return

        keyboard = [
            [
                InlineKeyboardButton("Alloy (Neutra)", callback_data='voice_alloy'),
                InlineKeyboardButton("Echo (Masculina)", callback_data='voice_echo'),
            ],
            [
                InlineKeyboardButton("Fable (Britânica)", callback_data='voice_fable'),
                InlineKeyboardButton("Onyx (Profunda)", callback_data='voice_onyx'),
            ],
            [
                InlineKeyboardButton("Nova (Energética)", callback_data='voice_nova'),
                InlineKeyboardButton("Shimmer (Suave)", callback_data='voice_shimmer'),
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await update.message.reply_text("Escolha a voz da Maeve:", reply_markup=reply_markup)

    async def voice_callback_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Processa a escolha da voz via botões."""
        query = update.callback_query
        user_id = str(query.from_user.id)
        if not self._is_user_authorized(user_id):
            await query.answer("Acesso não autorizado.", show_alert=True)
            return

        voice_choice = query.data.replace('voice_', '')
        
        await query.answer()
        
        try:
            from src.services.registry import get_database_service
            db_service = get_database_service()
            await db_service.update_user_preference(user_id, "tts_voice", voice_choice)
            await query.edit_message_text(text=f"✅ Voz alterada para: *{voice_choice.capitalize()}*", parse_mode="Markdown")
        except Exception as e:
            logging.error(f"Erro ao salvar voz: {e}")
            await query.edit_message_text(text="Erro ao salvar sua preferência de voz.")

    async def _process_text(self, text: str, update: Update, context: ContextTypes.DEFAULT_TYPE, force_voice: bool = False):
        """Método auxiliar para processar texto com a Maeve usando streaming de eventos."""
        user_id = str(update.effective_user.id)
        chat_id = str(update.effective_chat.id)
        thread_id = f"tg-{user_id}-s1"
        status_msg = None
        
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
        
        try:
            from src.services.registry import get_maeve_agent, get_database_service, get_session_service
            from src.agent.engine import extract_text_from_message

            maeve = self.maeve or get_maeve_agent()
            if not maeve:
                await update.message.reply_text("O motor da Maeve está aquecendo. Tente novamente em alguns segundos.")
                return

            # Ancoragem Operacional Contínua + Rotação Automática de Sessão (paridade com Antigravity MCP)
            session_context = None
            try:
                db_service = get_database_service()
                session_service = get_session_service()
                session_meta = await db_service.resolve_session(user_id, chat_id, threshold_seconds=7200)
                thread_id = session_meta["thread_id"]
                if session_meta["is_new_session"]:
                    logging.info(
                        f"✨ [Telegram Bot]: Nova sessão detectada para usuário {user_id} -> {thread_id}. Recarregando contexto operacional..."
                    )
                    session_service.invalidate_cache(user_id)
                    self._schedule_previous_session_extraction(user_id, chat_id, session_meta)
                session_context = await session_service.get_living_session_context(user_id=user_id)
            except Exception as session_err:
                logging.warning(f"Erro ao verificar/construir contexto de sessão: {session_err}")

            from langchain_core.messages import HumanMessage
            msg = HumanMessage(content=text, additional_kwargs={"user_id": user_id, "chat_id": chat_id})
            
            final_response = ""

            # 1. Consome os eventos do agente
            async for event in maeve.run_stream(msg, thread_id=thread_id, session_context=session_context):
                kind = event.get("event")
                tags = event.get("tags", [])

                # Ignora eventos internos do Roteador para não vazar JSON no chat
                if "router_llm" in tags:
                    continue
                
                # Detecta se uma ferramenta foi chamada
                if kind == "on_tool_start":
                    # Qualquer texto emitido antes da execução da ferramenta era apenas
                    # narração intermediária de bastidores. Limpa o buffer para reter apenas
                    # a resposta humana final conclusiva pós-execução.
                    final_response = ""
                    tool_name = event.get("name", "")
                    if tool_name in ["web_search", "deep_research"] and not status_msg:
                        icon = "🌐" if tool_name == "web_search" else "🧠"
                        status_msg = await update.message.reply_text(f"{icon} _Pesquisando na web..._", parse_mode="Markdown")

                # Captura conteúdo parcial do modelo via stream
                elif kind == "on_chat_model_stream":
                    chunk = event.get("data", {}).get("chunk")
                    delta = extract_text_from_message(chunk)
                    if delta:
                        final_response += delta
                
                # Trata finalização do modelo
                elif kind == "on_chat_model_end":
                    output = event.get("data", {}).get("output")
                    # Verifica se o modelo acionou ferramentas neste turno
                    has_tool_calls = False
                    if hasattr(output, "generations") and output.generations:
                        gen_msg = getattr(output.generations[0], "message", None)
                        if gen_msg and getattr(gen_msg, "tool_calls", None):
                            has_tool_calls = True
                    elif getattr(output, "tool_calls", None):
                        has_tool_calls = True

                    if has_tool_calls:
                        # Se chamou ferramentas, descarta qualquer texto que o modelo tenha emitido
                        # neste passo (narração de intenção), mantendo silêncio operacional nos bastidores.
                        final_response = ""
                    else:
                        extracted = extract_text_from_message(output)
                        if extracted and not final_response:
                            final_response = extracted

                # Fallback no encerramento da cadeia (call_model ou LangGraph)
                elif kind == "on_chain_end":
                    node_name = event.get("name", "")
                    if node_name in ["call_model", "LangGraph"] and not final_response:
                        output = event.get("data", {}).get("output")
                        extracted = extract_text_from_message(output)
                        if extracted:
                            final_response = extracted

            # 2. Limpeza do status
            if status_msg:
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=status_msg.message_id)
                    status_msg = None
                except Exception:
                    pass

            # 3. Resposta final
            final_response = final_response.strip()
            if final_response:
                if force_voice or "responda em áudio" in text.lower() or "fale" in text.lower():
                    await self._respond_with_voice(final_response, update, context=context)
                else:
                    await self._send_long_message(update.message, final_response, context=context)
            else:
                await update.message.reply_text("Não consegui gerar uma resposta.")

        except Exception as e:
            logging.error(f"Erro no Telegram (Stream): {e}")
            if status_msg:
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=status_msg.message_id)
                except Exception:
                    pass
            await update.message.reply_text("Tive um erro interno ao processar sua mensagem.")

    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Encaminha as mensagens de texto para o MaeveAgent."""
        user_id = str(update.effective_user.id)
        
        # Trava de segurança (fail-closed)
        if not self._is_user_authorized(user_id):
            return

        await self._process_text(update.message.text, update, context)

    async def handle_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Processa áudio, transcreve com Whisper e envia para Maeve."""
        user_id = str(update.effective_user.id)
        chat_id = str(update.effective_chat.id)
        
        # Trava de segurança (fail-closed)
        if not self._is_user_authorized(user_id):
            return

        status_msg = await update.message.reply_text("Ouvindo... 🎙️")
        
        temp_audio_path = None
        try:
            # 1. Download do arquivo de voz
            voice_file = await context.bot.get_file(update.message.voice.file_id)
            
            with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as temp_audio:
                await voice_file.download_to_drive(custom_path=temp_audio.name)
                temp_audio_path = temp_audio.name

            # 2. Transcrição com OpenAI Whisper
            with open(temp_audio_path, "rb") as audio_file:
                transcript = await self.openai_client.audio.transcriptions.create(
                    model="whisper-1", 
                    file=audio_file,
                    response_format="text"
                )

            # Auto-deleção imediata da mensagem de feedback transitório 'Ouvindo...'
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=status_msg.message_id)
                status_msg = None
            except Exception:
                pass

            if transcript and str(transcript).strip():
                clean_transcript = str(transcript).strip()
                await update.message.reply_text(f"📝 _\"{clean_transcript}\"_", parse_mode="Markdown")
                # 3. Processar como se fosse texto (forçando resposta em voz)
                await self._process_text(clean_transcript, update, context, force_voice=True)
            else:
                await update.message.reply_text("Não consegui entender o áudio.")

        except Exception as e:
            logging.error(f"Erro ao processar áudio: {e}")
            if status_msg:
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=status_msg.message_id)
                except Exception:
                    pass
            await update.message.reply_text("Erro ao processar sua mensagem de voz.")
        finally:
            # Limpeza garantida
            if temp_audio_path and os.path.exists(temp_audio_path):
                os.remove(temp_audio_path)

    async def handle_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Processa documentos (.pdf, .docx, .txt, etc.), extrai texto e envia para a Maeve."""
        user_id = str(update.effective_user.id)
        if not self._is_user_authorized(user_id):
            return

        doc = update.message.document
        filename = doc.file_name or "documento"
        await update.message.reply_text(f"Recebi seu documento: {filename}. Processando conteúdo... 📖")

        # Determina a extensão do arquivo temporário a partir do nome
        ext = os.path.splitext(filename)[1].lower() or ".tmp"
        caption = (update.message.caption or "").lower()
        temp_doc_path = None
        try:
            file = await context.bot.get_file(doc.file_id)
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as temp_doc:
                await file.download_to_drive(custom_path=temp_doc.name)
                temp_doc_path = temp_doc.name

            # -------------------------------------------------------------
            # Detecção de Livro & Invariante Zero-Token (Sprint 20)
            # -------------------------------------------------------------
            is_book = False
            total_pages = 0

            if ext == ".epub":
                is_book = True
            elif ext == ".pdf":
                try:
                    import fitz
                    pdf_doc = fitz.open(temp_doc_path)
                    total_pages = len(pdf_doc)
                    pdf_doc.close()
                    if total_pages >= 15 or any(h in caption for h in ["#livro", "#rpg", "#math", "livro", "rpg"]):
                        is_book = True
                except Exception as pdf_err:
                    logging.debug(f"Erro ao verificar páginas do PDF: {pdf_err}")

            if is_book:
                from src.services.book_worker import get_book_worker
                from src.services.registry import get_obsidian_service
                import shutil

                storage_dir = os.path.join(tempfile.gettempdir(), "maeve_books")
                os.makedirs(storage_dir, exist_ok=True)
                persistent_path = os.path.join(storage_dir, filename)
                shutil.copyfile(temp_doc_path, persistent_path)

                chat_id = update.effective_chat.id
                pages_msg = f" (~{total_pages} páginas)" if total_pages else ""

                # 1. Notificação de Início (Start imediato)
                await update.message.reply_text(
                    f"📖 Recebi o livro '{filename}'{pages_msg}!\n"
                    f"Iniciando extração estruturada, criação do MOC no Obsidian e vetorização no Qdrant em segundo plano... ⏳\n"
                    f"Te aviso com a capa e resumo assim que estiver concluído!"
                )

                # Callbacks para notificação de conclusão (Finish)
                async def on_book_complete(res: dict):
                    obsidian = get_obsidian_service()
                    caption_msg = (
                        f"✅ *Livro Ingerido com Sucesso no Obsidian!*\n\n"
                        f"📚 *Título:* {res['title']}\n"
                        f"✍️ *Autoria:* {res['author']} ({res['year']})\n"
                        f"🎭 *Modo:* {res['mode'].upper()}\n"
                        f"📁 *Capítulos:* {res['chapter_count']} notas criadas\n"
                        f"🧠 *RAG:* {res['vectors_indexed']} chunks indexados no Qdrant\n"
                        f"🖼️ *Anexos:* {res['attachments_count']} imagens salvas\n"
                        f"📑 *MOC:* `{res['moc_path']}`\n\n"
                        f"A obra foi sincronizada no Git e já está pronta para buscas semânticas!"
                    )

                    # Tenta enviar foto da capa se disponível no disco
                    cover_local = os.path.join(obsidian.vault_path, f"Recursos/Livros/{res['title']}/attachments/cover.png")
                    if not os.path.exists(cover_local):
                        cover_local = os.path.join(obsidian.vault_path, f"Recursos/Livros/{res['title']}/attachments/cover.jpg")

                    try:
                        if os.path.exists(cover_local):
                            with open(cover_local, "rb") as photo_f:
                                await context.bot.send_photo(
                                    chat_id=chat_id,
                                    photo=photo_f,
                                    caption=caption_msg,
                                    parse_mode="Markdown"
                                )
                        else:
                            await context.bot.send_message(
                                chat_id=chat_id,
                                text=caption_msg,
                                parse_mode="Markdown"
                            )
                    except Exception as send_err:
                        logging.error(f"Erro ao enviar notificação de livro completo: {send_err}")
                        await context.bot.send_message(chat_id=chat_id, text=caption_msg)

                async def on_book_error(err_msg: str):
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"❌ Ocorreu um erro ao processar o livro '{filename}':\n`{err_msg}`",
                        parse_mode="Markdown"
                    )

                # Despacha para o worker
                hint_mode = "rpg" if "#rpg" in caption else ("math" if "#math" in caption else None)
                worker = get_book_worker()
                worker.submit_job(
                    file_path=persistent_path,
                    filename=filename,
                    mode=hint_mode,
                    extract_images=True,
                    on_complete=on_book_complete,
                    on_error=on_book_error
                )
                return

            # -------------------------------------------------------------
            # Fluxo Tradicional para Documentos Curtos / Currículos
            # -------------------------------------------------------------
            await update.message.reply_text(f"Recebi seu documento: {filename}. Processando conteúdo... 📄")
            parse_res = DocumentParserService.parse_document(
                file_path=temp_doc_path,
                filename=filename,
                mime_type=doc.mime_type
            )

            if not parse_res.get("success"):
                err_msg = parse_res.get("error", "Não consegui extrair o texto deste documento.")
                await update.message.reply_text(f"⚠️ {err_msg}")
                return

            if parse_res.get("is_cv"):
                await update.message.reply_text("Identifiquei seu Currículo / Perfil Profissional! Analisando sua trajetória para calibrar minha memória... 🎯")

            prompt = parse_res["suggested_prompt"]
            await self._process_text(prompt, update, context)

        except Exception as e:
            logging.error(f"Erro ao processar documento: {e}", exc_info=True)
            await update.message.reply_text("Erro inesperado ao ler o documento.")
        finally:
            if temp_doc_path and os.path.exists(temp_doc_path):
                os.remove(temp_doc_path)

    async def start_bot(self):
        """Inicializa e roda o bot de forma assíncrona."""
        if not self.token:
            return

        self.application = ApplicationBuilder().token(self.token).build()
        
        # Handlers
        self.application.add_handler(CommandHandler('start', self.start))
        self.application.add_handler(CommandHandler('novo', self.novo_command))
        self.application.add_handler(CommandHandler('reset', self.novo_command))
        self.application.add_handler(CommandHandler('voz', self.change_voice_command))
        self.application.add_handler(CommandHandler('diario', self.diario_command))
        self.application.add_handler(CallbackQueryHandler(self.voice_callback_handler))
        self.application.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), self.handle_message))
        self.application.add_handler(MessageHandler(filters.VOICE, self.handle_voice))
        self.application.add_handler(MessageHandler(filters.Document.ALL, self.handle_document))
        
        # Inicializa o app do telegram
        await self.application.initialize()
        await self.application.start()
        
        # Inicia o polling de forma não bloqueante
        await self.application.updater.start_polling()
        logging.info("🚀 Maeve Telegram Bot rodando via Polling...")

    async def stop_bot(self):
        """Para o bot graciosamente."""
        if self.application:
            await self.application.updater.stop()
            await self.application.stop()
            await self.application.shutdown()


# Alias para paridade semântica
TelegramBotService = TelegramService

