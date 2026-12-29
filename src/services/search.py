import os
import asyncio
import logging
from typing import List, Dict, Any
from tavily import TavilyClient

logger = logging.getLogger("SearchService")

class SearchService:
    def __init__(self):
        self.api_key = os.getenv("TAVILY_API_KEY")
        if not self.api_key:
            logger.warning("⚠️ TAVILY_API_KEY não configurada no ambiente.")
            self.client = None
        else:
            self.client = TavilyClient(api_key=self.api_key)

    async def search(self, query: str, search_depth: str = "basic", max_results: int = 5) -> List[Dict[str, Any]]:
        """
        Realiza uma busca na web usando Tavily.
        search_depth: "basic" ou "advanced".
        """
        if not self.client:
            return [{"error": "Tavily API Key não configurada."}]

        try:
            response = await asyncio.to_thread(
                self.client.search,
                query=query,
                search_depth=search_depth,
                max_results=max_results,
                include_answer=True
            )
            return response.get("results", [])
        except Exception as e:
            logger.error(f"Erro na busca Tavily: {e}")
            return [{"error": str(e)}]

    async def deep_research(self, query: str) -> str:
        """
        Realiza uma pesquisa aprofundada e retorna uma síntese.
        """
        if not self.client:
            return "Erro: Tavily API Key não configurada."

        try:
            response = await asyncio.to_thread(
                self.client.qna_search,
                query=query,
                search_depth="advanced"
            )
            return response
        except Exception as e:
            logger.error(f"Erro no Deep Research: {e}")
            return f"Erro ao realizar pesquisa aprofundada: {str(e)}"

    async def extract_url_content(self, url: str, max_chars: int = 12000) -> Dict[str, Any]:
        """
        Extrai conteúdo limpo em Markdown de URLs (artigos, docs, GitHub e YouTube).
        Estratégia em camadas:
        1. YouTube oEmbed para título/autoria quando aplicável.
        2. Tavily Extract API (se configurada e suportada).
        3. Fallback universal via httpx + BeautifulSoup + markdownify.
        """
        import urllib.parse
        import httpx
        from bs4 import BeautifulSoup
        from markdownify import markdownify as md

        clean_url = (url or "").strip()
        if not clean_url:
            return {
                "success": False,
                "url": "",
                "title": "",
                "author": None,
                "is_youtube": False,
                "content": "",
                "error": "URL vazia.",
            }

        is_youtube = ("youtube.com" in clean_url.lower()) or ("youtu.be" in clean_url.lower())
        title = ""
        author: Optional[str] = None
        content_parts: List[str] = []
        last_error: Optional[str] = None

        # 1. Metadados oEmbed para vídeos do YouTube
        if is_youtube:
            try:
                oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(clean_url, safe='')}&format=json"
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(oembed_url)
                    if resp.status_code == 200:
                        data = resp.json()
                        title = str(data.get("title") or "").strip()
                        author = str(data.get("author_name") or "").strip() or None
                        if title:
                            content_parts.append(
                                f"Vídeo do YouTube: {title}" + (f" (Canal: {author})" if author else "")
                            )
            except Exception as yt_err:
                logger.debug("Aviso ao buscar oEmbed do YouTube para %s: %s", clean_url, yt_err)

        # 2. Tentativa primária via Tavily Extract
        if self.client and hasattr(self.client, "extract"):
            try:
                extract_res = await asyncio.to_thread(self.client.extract, urls=[clean_url])
                if isinstance(extract_res, dict):
                    results = extract_res.get("results") or []
                    if results and isinstance(results[0], dict):
                        raw = str(results[0].get("raw_content") or "").strip()
                        if raw:
                            if not title:
                                title = str(results[0].get("title") or "").strip()
                            content_parts.append(raw)
            except Exception as tav_err:
                last_error = str(tav_err)
                logger.debug("Tavily extract falhou para %s (%s). Usando fallback HTML.", clean_url, tav_err)

        # 3. Fallback universal via httpx + BeautifulSoup + markdownify
        if len("\n\n".join(content_parts)) < 300:
            try:
                async with httpx.AsyncClient(
                    follow_redirects=True,
                    timeout=15.0,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; MaeveAgent/2.0)"},
                ) as client:
                    resp = await client.get(clean_url)
                    if resp.status_code < 400 and resp.text:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        if not title:
                            og_title = soup.find("meta", property="og:title")
                            if og_title and og_title.get("content"):
                                title = str(og_title["content"]).strip()
                            elif soup.title and soup.title.string:
                                title = soup.title.string.strip()

                        meta_desc = soup.find("meta", attrs={"name": "description"}) or soup.find(
                            "meta", property="og:description"
                        )
                        desc_text = str(meta_desc.get("content", "")).strip() if meta_desc else ""
                        if desc_text:
                            content_parts.append(f"Descrição: {desc_text}")

                        for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
                            tag.decompose()

                        main_node = soup.find("article") or soup.find("main") or soup.body
                        if main_node:
                            converted = md(str(main_node), strip=["img", "svg"]).strip()
                            if converted:
                                content_parts.append(converted)
                    else:
                        last_error = f"HTTP {resp.status_code}"
            except Exception as http_err:
                last_error = str(http_err)
                logger.warning("Fallback HTML falhou para %s: %s", clean_url, http_err)

        # 4. Complemento via busca Tavily para YouTube quando não há transcrição completa
        if is_youtube and title and len("\n\n".join(content_parts)) < 600 and self.client:
            try:
                search_hits = await self.search(f"{title} {clean_url}", search_depth="basic", max_results=3)
                snippets = [
                    f"- {h.get('title', '')} ({h.get('url', '')}): {str(h.get('content', ''))[:400]}"
                    for h in search_hits
                    if isinstance(h, dict) and "error" not in h
                ]
                if snippets:
                    content_parts.append("Referências complementares encontradas:\n" + "\n".join(snippets))
            except Exception:
                pass

        combined = "\n\n".join(p.strip() for p in content_parts if p and p.strip()).strip()
        if not title:
            parsed = urllib.parse.urlparse(clean_url)
            title = parsed.netloc or clean_url

        return {
            "success": bool(combined),
            "url": clean_url,
            "title": title,
            "author": author,
            "is_youtube": is_youtube,
            "content": combined[:max_chars],
            "error": None if combined else (last_error or "Não foi possível extrair conteúdo da URL."),
        }

    async def multi_query_research(
        self,
        queries: List[str],
        max_results_per_query: int = 4,
    ) -> List[Dict[str, Any]]:
        """
        Executa múltiplas buscas avançadas (até 3 queries), deduplicando resultados por URL
        e preservando títulos/URLs reais para citação no dossiê do Obsidian.
        """
        seen_urls = set()
        aggregated: List[Dict[str, Any]] = []

        for raw_q in (queries or [])[:3]:
            q = str(raw_q or "").strip()
            if not q:
                continue
            hits = await self.search(q, search_depth="advanced", max_results=max_results_per_query)
            for item in hits or []:
                if not isinstance(item, dict) or "error" in item:
                    continue
                url = str(item.get("url") or "").strip()
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                aggregated.append({
                    "title": str(item.get("title") or url).strip(),
                    "url": url,
                    "content": str(item.get("content") or "").strip(),
                    "query": q,
                })
        return aggregated
