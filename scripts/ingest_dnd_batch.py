"""
Script genérico para processamento em lote de livros e expansões de RPG (ex.: D&D 5e).
Executa o pipeline Zero-Token, particionamento de capítulos, escrita no Obsidian Vault em Recursos/Livros,
indexação semântica no Qdrant e commit/push Git atômico por obra.

Uso:
    python scripts/ingest_dnd_batch.py "C:\\caminho\\para\\pasta_pdfs" [filtro_titulo]
    # ou defina DND_BOOKS_DIR / BOOKS_INPUT_DIR no .env
"""
import os
import sys
import asyncio
from pathlib import Path
from dotenv import load_dotenv

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))
load_dotenv(dotenv_path=project_root / ".env")

from src.services.registry import get_book_domain_service


async def process_all(input_dir: Path, title_filter: str | None = None):
    if not input_dir.exists() or not input_dir.is_dir():
        print(f"❌ Diretório de entrada inválido: {input_dir}")
        sys.exit(1)

    pdf_files = sorted(input_dir.rglob("*.pdf"))
    if title_filter:
        low = title_filter.lower()
        pdf_files = [p for p in pdf_files if low in p.stem.lower()]

    domain = get_book_domain_service()
    vault_env = os.getenv("OBSIDIAN_VAULT_PATH", "").strip()
    vault_dir = Path(vault_env) if vault_env else None

    total = len(pdf_files)
    results = []
    print(f"🚀 Iniciando processamento de {total} obra(s) em '{input_dir}'...")
    print("=" * 60)

    for idx, p in enumerate(pdf_files, start=1):
        custom_title = p.stem.replace("_", " ").replace("-", " ").strip()
        if vault_dir:
            moc_file = vault_dir / "Recursos" / "Livros" / custom_title / f"{custom_title}.md"
            if moc_file.exists():
                print(f"[{idx}/{total}] ⏩ Já ingerido anteriormente: '{custom_title}' (MOC existe). Pulando.")
                continue

        print(f"\n[{idx}/{total}] 📖 Processando: '{p.name}' ({p.stat().st_size / (1024 * 1024):.1f} MB)")
        try:
            res = await domain.ingest_book(
                file_path=str(p),
                mode="rpg",
                extract_images=True,
                sync_git=True,
                sync_vector_db=True,
                polish_with_llm=False,
            )
            results.append(res)
            print(f"  ✅ Concluído: '{res['title']}' ({res['chapter_count']} caps, {res['vectors_indexed']} vetores)")
        except Exception as e:
            print(f"  ❌ Erro ao processar '{p.name}': {e}")

    print("\n" + "=" * 60)
    print(f"🏁 Processamento finalizado! {len(results)}/{total} livros ingeridos com sucesso.")
    return results


if __name__ == "__main__":
    raw_dir = sys.argv[1] if len(sys.argv) > 1 else (os.getenv("DND_BOOKS_DIR") or os.getenv("BOOKS_INPUT_DIR") or "")
    if not raw_dir.strip():
        print("Uso: python scripts/ingest_dnd_batch.py <pasta_dos_pdfs> [filtro_opcional]")
        sys.exit(1)
    filt = sys.argv[2] if len(sys.argv) > 2 else None
    asyncio.run(process_all(Path(raw_dir.strip()), filt))
