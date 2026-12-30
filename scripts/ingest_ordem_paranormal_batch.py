"""
Script genérico para processamento em lote de livros e suplementos de RPG em PDF.
Executa o pipeline Zero-Token, particionamento de capítulos, escrita no Obsidian Vault,
indexação semântica no Qdrant e commit/push Git.

Uso:
    python scripts/ingest_ordem_paranormal_batch.py "C:\\caminho\\para\\pasta_pdfs"
    # ou defina RPG_BOOKS_DIR / BOOKS_INPUT_DIR no .env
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


async def process_all(input_dir: Path):
    if not input_dir.exists() or not input_dir.is_dir():
        print(f"❌ Diretório de entrada inválido: {input_dir}")
        sys.exit(1)

    pdf_files = sorted(input_dir.rglob("*.pdf"))
    domain = get_book_domain_service()
    total = len(pdf_files)
    results = []

    print(f"🚀 Iniciando processamento em lote de {total} obra(s) em '{input_dir}'...")
    print("=" * 60)

    for idx, p in enumerate(pdf_files, start=1):
        print(f"\n[{idx}/{total}] 📖 Processando: {p.name}")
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
    print(f"🏁 Processamento em lote finalizado! {len(results)}/{total} livros ingeridos com sucesso.")
    return results


if __name__ == "__main__":
    raw_dir = sys.argv[1] if len(sys.argv) > 1 else (os.getenv("RPG_BOOKS_DIR") or os.getenv("BOOKS_INPUT_DIR") or "")
    if not raw_dir.strip():
        print("Uso: python scripts/ingest_ordem_paranormal_batch.py <pasta_dos_pdfs>")
        sys.exit(1)
    asyncio.run(process_all(Path(raw_dir.strip())))
