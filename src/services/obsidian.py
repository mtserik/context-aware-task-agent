import os
import asyncio
import subprocess
import glob
import re
import yaml
import tempfile
import shutil
from typing import List, Dict, Any, Optional

def sanitize_vault_filename(name: str) -> str:
    """
    Sanitiza nomes de arquivos e títulos de notas para garantir compatibilidade
    total entre Linux, macOS e Windows NTFS.
    Substitui ':' por ' - ', aspas duplas por simples, remove caracteres proibidos (< > | ? *),
    barras de caminho, e remove espaços ou pontos no final antes da extensão .md.
    """
    if not name:
        return "Sem_Titulo"
    has_md = name.endswith(".md")
    t = name[:-3] if has_md else name

    # Substituições compatíveis com NTFS
    t = t.replace(":", " -")
    t = t.replace('"', "'")
    t = t.replace("/", "_").replace("\\", "_")
    t = re.sub(r'[<>|?*]', '', t)

    # Normalização de espaços e pontuação residual
    t = re.sub(r'\s+', ' ', t).strip(' .')
    if not t:
        t = "Nota"

    return f"{t}.md" if has_md else t

class ObsidianService:
    """
    Serviço responsável pela integração com o Vault do Obsidian via Git.
    Gerencia a sincronização (pull/push), leitura de arquivos Markdown, 
    YAML frontmatter e links.
    """
    def __init__(self):
        self.repo_url = os.getenv("OBSIDIAN_REPO_URL")
        self.vault_path = os.getenv("OBSIDIAN_VAULT_PATH", "/app/obsidian_vault")
        self.ssh_key_source = "/root/.ssh/id_ed25519"
        self.ssh_key_dest = os.path.join(tempfile.gettempdir(), "id_ed25519_container")
        self.templates_folder = ".maeve/templates"
        self._git_lock = asyncio.Lock()
        
        self._setup_ssh()
        self._cleanup_git_locks()
        self._setup_git_user()

    def _get_git_lock(self) -> asyncio.Lock:
        """Retorna o lock assíncrono do Git (lazy para resiliência com instâncias via __new__)."""
        lock = getattr(self, "_git_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._git_lock = lock
        return lock

    async def _stage_all_markdown(self) -> None:
        """
        Adiciona alterações respeitando sparse-checkout (evita erro exit status 1 em 'git add .').
        Mantém 'add' como args[0] para compatibilidade com testes de resiliência.
        """
        try:
            await self._run_git(["add", "--sparse", "."])
            return
        except Exception as sparse_err:
            print(f"Aviso em 'git add --sparse .': {sparse_err}. Tentando fallback para arquivos .md...")
        try:
            await self._run_git(["add", "-A", "--", "*.md"])
            return
        except Exception as md_err:
            print(f"Aviso em 'git add -A -- *.md': {md_err}. Tentando fallback 'git add .'...")
        await self._run_git(["add", "."])

    def _cleanup_git_locks(self):
        """
        Garante que locks pendentes ou estados de rebase/merge abortados sejam limpos,
        prevenindo erros fatais como git status 128.
        """
        git_dir = os.path.join(self.vault_path, ".git")
        if not os.path.exists(git_dir):
            return

        # 1. Limpa index.lock se existir (processo anterior interrompido)
        index_lock = os.path.join(git_dir, "index.lock")
        if os.path.exists(index_lock):
            try:
                os.remove(index_lock)
                print("Lock index.lock órfão removido com sucesso.")
            except Exception as e:
                print(f"Aviso ao remover index.lock: {e}")

        # 2. Limpa estados de rebase pendentes
        rebase_merge = os.path.join(git_dir, "rebase-merge")
        rebase_apply = os.path.join(git_dir, "rebase-apply")
        if os.path.exists(rebase_merge) or os.path.exists(rebase_apply):
            try:
                subprocess.run(["git", "rebase", "--abort"], cwd=self.vault_path, capture_output=True, env=os.environ, check=False)
            except Exception:
                pass
            import shutil
            if os.path.exists(rebase_merge):
                shutil.rmtree(rebase_merge, ignore_errors=True)
            if os.path.exists(rebase_apply):
                shutil.rmtree(rebase_apply, ignore_errors=True)
            print("Estado de rebase pendente abortado e limpo.")

        # 3. Limpa merge pendente se existir
        merge_head = os.path.join(git_dir, "MERGE_HEAD")
        if os.path.exists(merge_head):
            try:
                subprocess.run(["git", "merge", "--abort"], cwd=self.vault_path, capture_output=True, env=os.environ, check=False)
            except Exception:
                pass
            if os.path.exists(merge_head):
                try:
                    os.remove(merge_head)
                except Exception:
                    pass

    def _setup_git_user(self):
        """Configura nome e email do Git para permitir commits e safe.directory."""
        try:
            # Configura safe.directory globalmente para evitar erro 128 de 'dubious ownership' em Docker/Railway
            subprocess.run(
                ["git", "config", "--global", "--add", "safe.directory", "*"],
                capture_output=True,
                check=False,
                env=os.environ
            )
            # Verifica se já está configurado no repositório
            if os.path.exists(os.path.join(self.vault_path, ".git")):
                self._run_git_sync(["config", "user.name", "Maeve AI Agent"])
                self._run_git_sync(["config", "user.email", "maeve-agent@internal.local"])
                print("Identidade Git configurada para Maeve.")
        except Exception as e:
            print(f"Aviso: Não foi possível configurar o usuário Git: {e}")

    def _setup_ssh(self):
        """
        Configura a chave SSH a partir de variável de ambiente ou arquivo local.
        Prioriza a variável SSH_PRIVATE_KEY para deploy cloud.
        """
        try:
            ssh_private_key = os.getenv("SSH_PRIVATE_KEY")
            
            if ssh_private_key:
                # 1. Modo Cloud: Chave via variável de ambiente
                # Garante que o conteúdo tenha as quebras de linha corretas
                key_content = ssh_private_key.replace("\\n", "\n").strip()
                if not key_content.endswith("\n"):
                    key_content += "\n"
                
                if "-----BEGIN" not in key_content:
                    print(f"ERRO: SSH_PRIVATE_KEY não contém '-----BEGIN'. Tamanho: {len(key_content)} caracteres.")
                else:
                    first_line = key_content.split("\n")[0]
                    print(f"SSH key detectada: {first_line}... [Tamanho total: {len(key_content)}]")

                with open(self.ssh_key_dest, "w", encoding="utf-8") as f:
                    f.write(key_content)
                
                if os.name != "nt":
                    subprocess.run(["chmod", "600", self.ssh_key_dest], check=True)
                print(f"SSH configurado em {self.ssh_key_dest}.")
            
            elif os.path.exists(self.ssh_key_source):
                # 2. Modo Local: Chave via mapeamento de volume
                shutil.copyfile(self.ssh_key_source, self.ssh_key_dest)
                if os.name != "nt":
                    subprocess.run(["chmod", "600", self.ssh_key_dest], check=True)
                print(f"SSH configurado usando mapeamento local em {self.ssh_key_dest}.")
            
            else:
                print("Aviso: Nenhuma chave SSH encontrada (variável ou arquivo). Git pode falhar.")
                return

            # Configura o comando Git para usar a chave correta de forma segura
            known_hosts_path = os.path.join(tempfile.gettempdir(), "maeve_known_hosts")
            ssh_options = [
                f"-i {self.ssh_key_dest}",
                "-o StrictHostKeyChecking=accept-new",
                f"-o UserKnownHostsFile={known_hosts_path}",
                "-o IdentitiesOnly=yes" # Garante que use APENAS a chave fornecida
            ]
            
            if "github.com" in (self.repo_url or ""):
                print("Configurando SSH para usar porta 443 (GitHub Fallback)...")
                ssh_options.append("-o HostName=ssh.github.com")
                ssh_options.append("-p 443")
            
            os.environ["GIT_SSH_COMMAND"] = f"ssh {' '.join(ssh_options)}"

        except Exception as e:
            print(f"Erro ao configurar SSH: {e}")

    def _run_git_sync(self, args: List[str]):
        """Executa um comando git no diretório do vault de forma síncrona."""
        if not os.path.exists(self.vault_path):
            raise FileNotFoundError(f"Diretório do vault não encontrado: {self.vault_path}")
        try:
            result = subprocess.run(
                ["git"] + args,
                cwd=self.vault_path,
                capture_output=True,
                text=True,
                check=True,
                env=os.environ
            )
            return result.stdout
        except subprocess.CalledProcessError as e:
            error_msg = e.stderr if e.stderr else str(e)
            print(f"Erro ao executar git {' '.join(args)}: {error_msg}")
            raise e

    async def _run_git(self, args: List[str]):
        """Executa comando git sem bloquear o Event Loop do asyncio."""
        return await asyncio.to_thread(self._run_git_sync, args)

    async def _ensure_branch(self) -> str:
        """
        Garante que o repositório local esteja na branch 'main' e alinhado com o remoto.
        Se a branch local for 'master' (padrão antigo do git init),
        renomeia automaticamente para 'main' via 'git branch -M main'.
        """
        try:
            current = (await self._run_git(["branch", "--show-current"])).strip()
            if not current:
                branches_output = await self._run_git(["branch"])
                if "main" in branches_output:
                    await self._run_git(["checkout", "main"])
                    current = "main"
                elif "master" in branches_output:
                    await self._run_git(["branch", "-M", "main"])
                    current = "main"
                else:
                    await self._run_git(["checkout", "-B", "main"])
                    current = "main"
            elif current == "master":
                print("Alinhando branch local de 'master' para 'main'...")
                await self._run_git(["branch", "-M", "main"])
                current = "main"
            return current or "main"
        except Exception as e:
            print(f"Aviso em _ensure_branch: {e}")
            return "main"

    async def _has_unpushed_commits(self, branch: str = "main") -> bool:
        """Verifica se existem commits locais pendentes de envio ao remoto."""
        try:
            output = await self._run_git(["rev-list", f"origin/{branch}..HEAD", "--count"])
            return int(output.strip()) > 0
        except Exception:
            return False

    async def _is_shallow(self) -> bool:
        """Verifica se o repositório local é um shallow clone (--depth 1)."""
        try:
            output = await self._run_git(["rev-parse", "--is-shallow-repository"])
            return output.strip().lower() == "true"
        except Exception:
            return False

    def _configure_sparse_checkout(self):
        """
        Configura o sparse-checkout para baixar APENAS arquivos Markdown (.md)
        e ignorar completamente imagens, PDFs, vídeos e anexos pesados.
        Reduz o consumo de disco do Vault no Railway de 1.4 GB para ~10 MB (99.3% de economia).
        """
        sparse_file = os.path.join(self.vault_path, ".git", "info", "sparse-checkout")
        os.makedirs(os.path.dirname(sparse_file), exist_ok=True)
        patterns = [
            "/*",
            "!**/attachments/",
            "!*.png",
            "!*.jpg",
            "!*.jpeg",
            "!*.webp",
            "!*.gif",
            "!*.pdf",
            "!*.mp4",
            "!*.zip",
            "!*.bin",
            "!*.tar.gz",
        ]
        with open(sparse_file, "w", encoding="utf-8") as f:
            f.write("\n".join(patterns) + "\n")

        try:
            self._run_git_sync(["config", "core.sparseCheckout", "true"])
        except Exception as e:
            print(f"Aviso ao ativar sparse-checkout: {e}")

    async def sync(self):
        """
        Garante que o repositório está clonado e atualizado em modo ultra-leve:
        - Shallow Clone (--depth 1) para não baixar histórico massivo de 700 MB.
        - Sparse Checkout para excluir anexos e imagens pesadas (695 MB).
        Mantém o repositório em torno de ~10 MB de disco no Railway, eliminando erros de falta de espaço.
        """
        async with self._get_git_lock():
            await self._sync_unlocked()

    async def _sync_unlocked(self):
        git_dir = os.path.join(self.vault_path, ".git")
        os.makedirs(self.vault_path, exist_ok=True)

        # Se não existe repositório ou se for um clone legado gigante não-shallow:
        needs_init = not os.path.exists(git_dir)
        if not needs_init:
            try:
                is_shallow = await self._is_shallow()
                if not is_shallow:
                    print(f"Detectado clone não-shallow volumoso em {self.vault_path}. Reconfigurando para modo shallow + sparse...")
                    import shutil
                    shutil.rmtree(git_dir)
                    needs_init = True
            except Exception:
                pass

        if needs_init:
            print(f"Inicializando repositório Obsidian ultra-leve em {self.vault_path}...")
            try:
                # 1. git init garantindo branch main
                try:
                    await asyncio.to_thread(subprocess.run, ["git", "init", "-b", "main"], cwd=self.vault_path, check=True)
                except Exception:
                    await asyncio.to_thread(subprocess.run, ["git", "init"], cwd=self.vault_path, check=True)
                    await asyncio.to_thread(subprocess.run, ["git", "branch", "-M", "main"], cwd=self.vault_path)

                # 2. Configurar remote
                try:
                    await asyncio.to_thread(subprocess.run, ["git", "remote", "remove", "origin"], cwd=self.vault_path, capture_output=True)
                except Exception:
                    pass
                await asyncio.to_thread(subprocess.run, ["git", "remote", "add", "origin", self.repo_url], cwd=self.vault_path, check=True)

                # 3. Configurar usuário Git e Sparse-Checkout
                self._setup_git_user()
                self._configure_sparse_checkout()

                # 4. Fetch shallow com fallback
                print(f"Baixando árvore leve de {self.repo_url} (--depth 1)...")
                fetch_success = False
                try:
                    await asyncio.to_thread(
                        subprocess.run,
                        ["git", "fetch", "--depth", "1", "--filter=blob:none", "origin", "main"],
                        cwd=self.vault_path,
                        env=os.environ,
                        check=True,
                        capture_output=True
                    )
                    fetch_success = True
                except Exception:
                    pass

                if not fetch_success:
                    await asyncio.to_thread(
                        subprocess.run,
                        ["git", "fetch", "--depth", "1", "origin", "main"],
                        cwd=self.vault_path,
                        env=os.environ,
                        check=True
                    )

                # 5. Checkout apenas dos arquivos permitidos pelo sparse-checkout
                try:
                    await asyncio.to_thread(subprocess.run, ["git", "checkout", "-B", "main", "origin/main"], cwd=self.vault_path, check=True)
                except Exception:
                    await asyncio.to_thread(subprocess.run, ["git", "reset", "--hard", "origin/main"], cwd=self.vault_path, check=True)
                    await asyncio.to_thread(subprocess.run, ["git", "branch", "-M", "main"], cwd=self.vault_path)

                print("Vault inicializado com sucesso em modo ultra-leve (~10 MB).")
            except subprocess.CalledProcessError as e:
                error_output = e.stderr.decode() if hasattr(e, 'stderr') and e.stderr else str(e)
                print(f"Erro crítico ao inicializar vault ultra-leve: {error_output}")
                raise Exception(f"Falha na inicialização do Git: {error_output}")
        else:
            print("Atualizando Vault ultra-leve (git fetch shallow + sparse)...")
            branch = await self._ensure_branch()
            self._configure_sparse_checkout()
            self._cleanup_git_locks()
            try:
                try:
                    await self._run_git(["fetch", "--depth", "1", "--filter=blob:none", "origin", branch])
                except Exception:
                    await self._run_git(["fetch", "--depth", "1", "origin", branch])

                status = (await self._run_git(["status", "--porcelain"])).strip()
                if not status:
                    await self._run_git(["reset", "--hard", f"origin/{branch}"])
                else:
                    await self._run_git(["pull", "--rebase", "origin", branch])
            except Exception as e:
                print(f"Aviso no update do vault: {e}. Tentando fallback seguro...")
                self._cleanup_git_locks()
                try:
                    await self._run_git(["pull", "origin", branch, "--no-edit"])
                except Exception as pull_err:
                    print(f"Aviso no pull fallback: {pull_err}")

    async def push(self, message: str = "Maeve Auto-update"):
        """
        Faz o commit e push das alterações locais, garantindo sincronia com o remoto.
        Compatível com shallow clone (--depth 1) e com recuperação atômica contra erro 128.
        """
        async with self._get_git_lock():
            await self._push_unlocked(message=message)

    async def _push_unlocked(self, message: str = "Maeve Auto-update"):
        if not os.path.exists(os.path.join(self.vault_path, ".git")):
            print(f"Aviso: Vault em '{self.vault_path}' não é um repositório Git. Pulando push Git.")
            return

        try:
            self._cleanup_git_locks()
            branch = await self._ensure_branch()
            self._setup_git_user()

            await self._stage_all_markdown()
            status = await self._run_git(["status", "--porcelain"])

            should_push = False
            if status.strip():
                await self._run_git(["commit", "-m", message])
                should_push = True
            elif await self._has_unpushed_commits(branch):
                print("Detectados commits locais não enviados ao remoto. Disparando sincronização...")
                should_push = True

            if should_push:
                print("Sincronizando com o remoto antes do push...")
                try:
                    await self._run_git(["push", "origin", f"HEAD:{branch}"])
                    print(f"Alterações enviadas com sucesso para origin/{branch}: {message}")
                except Exception as push_err:
                    print(f"Push direto rejeitado ({push_err}). Tentando sincronizar com fetch e rebase...")
                    # 1. Tenta aprofundar histórico recente para conectar grafos shallow
                    try:
                        await self._run_git(["fetch", "--deepen=20", "origin", branch])
                    except Exception:
                        try:
                            await self._run_git(["fetch", "--depth", "1", "origin", branch])
                        except Exception as fetch_err:
                            print(f"Aviso no fetch de recuperação: {fetch_err}")

                    # 2. Tenta rebase com tratamento seguro contra estados corrompidos (erro 128)
                    rebase_ok = False
                    try:
                        await self._run_git(["rebase", f"origin/{branch}"])
                        await self._run_git(["push", "origin", f"HEAD:{branch}"])
                        rebase_ok = True
                        print(f"Push concluído com sucesso após rebase: {message}")
                    except Exception as rebase_err:
                        print(f"Aviso: Rebase falhou ({rebase_err}). Abortando rebase e aplicando reconciliação atômica...")
                        self._cleanup_git_locks()

                    # 3. Fallback infalível para agente de notas (se rebase falhar por histórias desconexas / erro 128):
                    if not rebase_ok:
                        print("Executando reconciliação atômica por reaplicação de arquivos sobre origin/branch...")
                        try:
                            changed_files = []
                            try:
                                changed_files_out = await self._run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"])
                                changed_files = [f.strip() for f in changed_files_out.splitlines() if f.strip()]
                            except Exception:
                                pass

                            saved_contents = {}
                            for rel_file in changed_files:
                                full_file_path = os.path.join(self.vault_path, rel_file)
                                if os.path.isfile(full_file_path):
                                    with open(full_file_path, "r", encoding="utf-8") as rf:
                                        saved_contents[rel_file] = rf.read()

                            await self._run_git(["reset", "--hard", f"origin/{branch}"])

                            for rel_file, file_text in saved_contents.items():
                                full_file_path = os.path.join(self.vault_path, rel_file)
                                os.makedirs(os.path.dirname(full_file_path), exist_ok=True)
                                with open(full_file_path, "w", encoding="utf-8") as wf:
                                    wf.write(file_text)

                            await self._stage_all_markdown()
                            re_status = await self._run_git(["status", "--porcelain"])
                            if re_status.strip():
                                await self._run_git(["commit", "-m", message])
                                await self._run_git(["push", "origin", f"HEAD:{branch}"])
                                print(f"Push concluído com sucesso após reconciliação atômica: {message}")
                            else:
                                print("Reconciliação concluída: conteúdo já alinhado com o remoto.")
                        except Exception as fatal_rec_err:
                            self._cleanup_git_locks()
                            raise fatal_rec_err
            else:
                print("Nada para commitar ou enviar ao remoto.")
        except Exception as e:
            self._cleanup_git_locks()
            error_msg = f"FALHA CRÍTICA NO GIT: {str(e)}"
            print(error_msg)
            raise Exception(error_msg)

    async def list_all_notes(self) -> List[str]:
        """
        Retorna a lista de caminhos relativos de todos os arquivos .md no vault.
        """
        pattern = os.path.join(self.vault_path, "**", "*.md")
        abs_paths = glob.glob(pattern, recursive=True)
        return [os.path.relpath(p, self.vault_path) for p in abs_paths]

    def _safe_resolve(self, target_path: str) -> str:
        """
        Valida e resolve um caminho relativo ou absoluto para garantir que
        ele esteja estritamente dentro do vault_path, prevenindo Path Traversal.
        """
        if not target_path:
            raise ValueError("Caminho inválido ou vazio.")

        vault_real = os.path.realpath(self.vault_path)
        if os.path.isabs(target_path):
            resolved = os.path.realpath(target_path)
        else:
            resolved = os.path.realpath(os.path.join(vault_real, target_path))

        if os.path.commonpath([vault_real, resolved]) != vault_real:
            raise ValueError(f"Acesso negado: Tentativa de path traversal detectada para '{target_path}'.")

        return resolved

    async def get_note_metadata(self, relative_path: str) -> Dict[str, Any]:
        """
        Extrai metadados básicos de uma nota (título, pasta, links, frontmatter).
        """
        try:
            full_path = self._safe_resolve(relative_path)
        except ValueError as e:
            print(f"Aviso de segurança em get_note_metadata: {e}")
            return {}

        if not os.path.exists(full_path):
            return {}

        title = os.path.basename(relative_path).replace(".md", "")
        folder = os.path.dirname(os.path.relpath(full_path, self.vault_path))
        
        with open(full_path, "r", encoding="utf-8") as f:
            content = f.read()
        
        # Extração de Frontmatter (YAML)
        frontmatter = {}
        body = content
        if content.startswith("---"):
            parts = content.split("---", 2)
            if len(parts) >= 3:
                try:
                    frontmatter = yaml.safe_load(parts[1]) or {}
                    body = parts[2]
                except Exception as e:
                    print(f"Erro ao processar YAML em {relative_path}: {e}")

        # Links [[Link]]
        links = re.findall(r"\[\[(.*?)\]\]", body)
        
        return {
            "title": title,
            "path": os.path.relpath(full_path, self.vault_path),
            "folder": folder if folder != "." else "Raiz",
            "links": list(set(links)),
            "frontmatter": frontmatter,
            "char_count": len(body)
        }

    async def get_backlinks(self, note_title: str) -> List[str]:
        """
        Encontra todas as notas que mencionam a nota atual.
        """
        backlinks = []
        notes = await self.list_all_notes()
        pattern = f"[[{note_title}]]"
        
        for note_path in notes:
            content = await self.get_note_content(note_path)
            if pattern in content:
                backlinks.append(note_path)
        
        return backlinks

    async def apply_template(self, template_name: str, variables: Dict[str, str]) -> str:
        """
        Lê um template e substitui as variáveis.
        """
        template_rel = os.path.join(self.templates_folder, f"{template_name}.md")
        try:
            template_path = self._safe_resolve(template_rel)
        except ValueError:
            return f"Erro: Caminho de template inválido '{template_name}'"

        if not os.path.exists(template_path):
            return f"Erro: Template '{template_name}' não encontrado em {self.templates_folder}"
        
        with open(template_path, "r", encoding="utf-8") as f:
            content = f.read()
        
        for key, value in variables.items():
            content = content.replace(f"{{{{{key}}}}}", value)
            
        return content

    async def get_note_content(self, file_path: str) -> str:
        """
        Lê o conteúdo de uma nota Markdown. Aceita caminho absoluto ou relativo ao vault.
        """
        try:
            full_path = self._safe_resolve(file_path)
        except ValueError as e:
            print(f"Aviso de segurança em get_note_content: {e}")
            return ""
        
        if not os.path.exists(full_path):
            return ""
        
        with open(full_path, "r", encoding="utf-8") as f:
            content = f.read()
            
        # Opcional: Remover frontmatter (YAML entre ---)
        if content.startswith("---"):
            parts = content.split("---", 2)
            if len(parts) >= 3:
                content = parts[2].strip()
                
        return content

    async def write_note(self, relative_path: str, content: str, commit_message: str = None) -> str:
        """
        Cria ou atualiza uma nota no vault.
        relative_path: Caminho relativo ao vault (ex: 'Inbox/MinhaNota.md')
        """
        if commit_message:
            try:
                await self.sync()
            except Exception as sync_err:
                print(f"Aviso em sync pré-escrita: {sync_err}")

        folder, filename = os.path.split(relative_path)
        clean_filename = sanitize_vault_filename(filename)
        clean_relative_path = os.path.join(folder, clean_filename).replace("\\", "/") if folder else clean_filename

        full_path = self._safe_resolve(clean_relative_path)
        
        # Proteção contra diretórios
        if os.path.isdir(full_path):
            raise Exception(f"Erro: '{clean_relative_path}' é um diretório, não um arquivo.")

        # Garante que o diretório existe
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(content)
            
        print(f"Nota escrita em: {full_path}")
        
        if commit_message:
            await self.push(commit_message)
            
        return full_path

    async def write_note_with_frontmatter(self, relative_path: str, content: str, frontmatter: Dict[str, Any], commit_message: str = None) -> str:
        """
        Cria uma nota garantindo o bloco YAML no topo.
        """
        yaml_block = "---\n" + yaml.dump(frontmatter, allow_unicode=True) + "---\n"
        full_content = yaml_block + content
        return await self.write_note(relative_path, full_content, commit_message)

    async def write_binary_file(self, relative_path: str, data: bytes, commit_message: str = None) -> str:
        """
        Grava um arquivo binário (imagens, capas, anexos) no vault.
        """
        if commit_message:
            try:
                await self.sync()
            except Exception as sync_err:
                print(f"Aviso em sync pré-escrita binária: {sync_err}")

        folder, filename = os.path.split(relative_path)
        clean_filename = sanitize_vault_filename(filename)
        clean_relative_path = os.path.join(folder, clean_filename).replace("\\", "/") if folder else clean_filename

        full_path = self._safe_resolve(clean_relative_path)
        if os.path.isdir(full_path):
            raise Exception(f"Erro: '{clean_relative_path}' é um diretório, não um arquivo.")

        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as f:
            f.write(data)

        if commit_message:
            await self.push(commit_message)
        return full_path

    async def append_note(
        self,
        relative_path: str,
        content_to_append: str,
        heading: Optional[str] = None,
        commit_message: Optional[str] = None
    ) -> str:
        """
        Anexa conteúdo a uma nota existente (ou cria caso não exista).
        Se 'heading' for fornecido, anexa sob o cabeçalho (ex: '## ⚡ Sessões & Insights Maeve').
        """
        full_path = self._safe_resolve(relative_path)
        existing_content = ""
        if os.path.exists(full_path):
            with open(full_path, "r", encoding="utf-8") as f:
                existing_content = f.read()

        text_to_add = content_to_append.strip()
        if heading:
            if heading not in existing_content:
                addition = f"\n\n{heading}\n\n{text_to_add}\n"
            else:
                addition = f"\n\n{text_to_add}\n"
        else:
            addition = f"\n\n{text_to_add}\n" if existing_content else text_to_add

        updated_content = (existing_content + addition).strip() + "\n" if existing_content else text_to_add + "\n"
        return await self.write_note(relative_path, updated_content, commit_message=commit_message)

    async def list_folders(self) -> List[str]:
        """
        Lista as pastas existentes no vault (ignorando pastas ocultas como .git).
        """
        folders = []
        for entry in os.scandir(self.vault_path):
            if entry.is_dir() and not entry.name.startswith("."):
                folders.append(entry.name)
        return folders

    async def delete_item(self, relative_path: str, commit_message: str = None) -> bool:
        """
        Remove um arquivo ou pasta do vault.
        """
        if commit_message:
            try:
                await self.sync()
            except Exception as sync_err:
                print(f"Aviso em sync pré-deleção: {sync_err}")

        try:
            full_path = self._safe_resolve(relative_path)
        except ValueError as e:
            print(f"Aviso de segurança em delete_item: {e}")
            return False

        if not os.path.exists(full_path):
            return False
            
        import shutil
        if os.path.isdir(full_path):
            shutil.rmtree(full_path)
        else:
            os.remove(full_path)
            
        if commit_message:
            await self.push(commit_message)
        return True

    async def move_item(self, old_relative_path: str, new_relative_path: str, commit_message: str = None) -> bool:
        """
        Move ou renomeia um arquivo ou pasta.
        """
        if commit_message:
            try:
                await self.sync()
            except Exception as sync_err:
                print(f"Aviso em sync pré-movimentação: {sync_err}")

        old_full_path = self._safe_resolve(old_relative_path)
        new_full_path = self._safe_resolve(new_relative_path)
        
        if not os.path.exists(old_full_path):
            raise Exception(f"Caminho de origem não encontrado: {old_relative_path}")
            
        # Proteção contra movimentação de pastas raiz
        if old_relative_path.strip("/") in ["", ".", "Inbox", "Projects", "Areas", "Resources", "Archives"]:
            raise Exception(f"Operação negada: Não é permitido mover a pasta raiz '{old_relative_path}'")

        # Garante que a pasta de destino existe
        os.makedirs(os.path.dirname(new_full_path), exist_ok=True)
        
        import shutil
        try:
            shutil.move(old_full_path, new_full_path)
        except Exception as e:
            raise Exception(f"Erro ao mover: {str(e)}")
        
        if commit_message:
            await self.push(commit_message)
        return True

    async def batch_move_items(
        self,
        moves: List[Dict[str, str]],
        commit_message: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Move múltiplos arquivos/pastas no vault em uma única transação atômica,
        executando apenas um commit e push ao término de todas as operações.
        
        Args:
            moves: Lista de dicionários no formato [{'old_path': '...', 'new_path': '...'}, ...]
            commit_message: Mensagem personalizada de commit (opcional).
        """
        if commit_message:
            try:
                await self.sync()
            except Exception as sync_err:
                print(f"Aviso em sync pré-batch-move: {sync_err}")

        import shutil
        success_moves = []
        failed_moves = []

        for item in moves:
            old_rel = item.get("old_path", "").strip()
            new_rel = item.get("new_path", "").strip()
            if not old_rel or not new_rel:
                failed_moves.append({"old_path": old_rel, "new_path": new_rel, "error": "Caminhos inválidos"})
                continue

            try:
                old_full = self._safe_resolve(old_rel)
                new_full = self._safe_resolve(new_rel)

                if not os.path.exists(old_full):
                    failed_moves.append({"old_path": old_rel, "new_path": new_rel, "error": "Origem não encontrada"})
                    continue

                if old_rel.strip("/") in ["", ".", "Inbox", "Projects", "Areas", "Resources", "Archives"]:
                    failed_moves.append({"old_path": old_rel, "new_path": new_rel, "error": "Operação negada na raiz"})
                    continue

                os.makedirs(os.path.dirname(new_full), exist_ok=True)
                shutil.move(old_full, new_full)
                success_moves.append({"old_path": old_rel, "new_path": new_rel})
            except Exception as move_err:
                failed_moves.append({"old_path": old_rel, "new_path": new_rel, "error": str(move_err)})

        # Realiza apenas UM commit e push atômico se houve ao menos uma movimentação bem-sucedida
        if success_moves:
            msg = commit_message or f"Maeve: Movimentação em lote de {len(success_moves)} notas"
            await self.push(msg)

        return {
            "total": len(moves),
            "success_count": len(success_moves),
            "failed_count": len(failed_moves),
            "success_moves": success_moves,
            "failed_moves": failed_moves
        }

    async def cleanup_empty_folders(self, commit_message: str = None) -> List[str]:
        """
        Remove recursivamente todas as pastas vazias no vault, 
        preservando .git e .obsidian.
        Retorna a lista de pastas removidas.
        """
        if commit_message:
            try:
                await self.sync()
            except Exception as sync_err:
                print(f"Aviso em sync pré-cleanup: {sync_err}")

        removed_folders = []
        
        for root, dirs, files in os.walk(self.vault_path, topdown=False):
            for name in dirs:
                full_path = os.path.join(root, name)
                
                if any(part.startswith(".") for part in os.path.relpath(full_path, self.vault_path).split(os.sep)):
                    continue
                
                if not os.listdir(full_path):
                    os.rmdir(full_path)
                    removed_folders.append(os.path.relpath(full_path, self.vault_path))
        
        if removed_folders and commit_message:
            await self.push(commit_message)
            
        return removed_folders
