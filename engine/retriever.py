"""Hybrid Legal Retrieval Engine (BM25 + Semantic Cosine + Metadata Filter).

Sesuai metodologi RAG Architect:
- Menggabungkan BM25 Okapi untuk pencarian pasal presisi (nomor pasal, istilah delik)
- Semantic Vectorizer (TF-IDF weighted cosine) untuk pemahaman bahasa alami kasus hukum
- Metadata Filtering: status keberlakuan peraturan & anotasi Putusan MK
- Filter/boost nomor+tahun+jenis (UU/Putusan MK) yang diekstrak dari pertanyaan
  SEBELUM tahap semantik (pgvector HNSW), lalu dedupe dokumen/pasal ganda.
"""
import re
import math
from typing import List, Tuple, Dict, Any, Optional
from rank_bm25 import BM25Okapi
from engine.models import LegalArticle, RegulationStatus, LegalHierarchyLevel


def tokenize(text: str) -> List[str]:
    """Tokenize Indonesian legal text into normalized lowercase tokens."""
    clean_text = re.sub(r"[^\w\s]", " ", text.lower())
    tokens = [t for t in clean_text.split() if len(t) > 1]
    return tokens


_DECISION_RE = re.compile(
    r"\b(\d{1,4})\s*/\s*([A-Z]{2,8})\s*[-/]\s*([A-Z0-9]{1,10})\s*/\s*(\d{4})\b",
    re.IGNORECASE,
)
_UU_RE = re.compile(
    r"\b(?:UU|Undang[-\s]?Undang|Perppu)\s*(?:No\.?|Nomor)?\s*(\d+)\s*(?:Tahun|Thn\.?|/)\s*(\d{4})\b",
    re.IGNORECASE,
)
_PASAL_RE = re.compile(r"\bPasal\s+(\d+[A-Za-z]?|[IVXLCDM]+)\b", re.IGNORECASE)


def normalize_reg_number(value: Any) -> str:
    s = str(value or "").strip().lower()
    if "wvs" in s or "kitab undang-undang hukum pidana" in s and "1946" in s:
        return "wvs"
    m = re.search(r"\d+", s)
    return m.group(0) if m else s


def normalize_decision_number(value: Any) -> Optional[str]:
    s = str(value or "").strip()
    m = _DECISION_RE.search(s)
    if not m:
        return None
    return f"{m.group(1)}/{m.group(2).upper()}-{m.group(3).upper()}/{m.group(4)}"


def _is_decision(article: LegalArticle) -> bool:
    if article.hierarchy_level == LegalHierarchyLevel.PUTUSAN_MK:
        return True
    s = f"{article.regulation_number} {article.regulation_name}".lower()
    return "putusan" in s or normalize_decision_number(article.regulation_number) is not None


def article_key(article: LegalArticle) -> Tuple[Any, ...]:
    """Kunci identitas dokumen+pasal untuk dedupe (seed vs DB vs parsed JSON)."""
    art_no = str(article.article_number or "").strip().lower()
    if _is_decision(article):
        dec = normalize_decision_number(article.regulation_number) or normalize_decision_number(
            f"{article.regulation_number} {article.regulation_name}"
        )
        dec = dec or str(article.regulation_number or "").upper().replace(" ", "")
        return ("mk", dec, int(article.regulation_year or 0), art_no)
    return (
        "reg",
        normalize_reg_number(article.regulation_number),
        int(article.regulation_year or 0),
        art_no,
    )


def extract_query_refs(query: str) -> List[Dict[str, Any]]:
    """Ekstrak referensi dokumen bernomor (UU/Perppu dan Putusan MK) dari pertanyaan."""
    refs: List[Dict[str, Any]] = []
    for m in _DECISION_RE.finditer(query):
        token = f"{m.group(1)}/{m.group(2).upper()}-{m.group(3).upper()}/{m.group(4)}"
        refs.append({
            "kind": "mk",
            "token": token,
            "nomor": m.group(1),
            "tahun": int(m.group(4)),
            "pos": m.start(),
        })
    for m in _UU_RE.finditer(query):
        refs.append({
            "kind": "uu",
            "nomor": str(int(m.group(1))),
            "tahun": int(m.group(2)),
            "pos": m.start(),
        })
    refs.sort(key=lambda r: r["pos"])
    return refs


def extract_pasal_refs(query: str) -> List[str]:
    out = []
    for m in _PASAL_RE.finditer(query):
        token = m.group(1).strip().lower()
        if token not in out:
            out.append(token)
    return out


class LegalRetriever:
    """Hybrid Retriever combining BM25 keyword matching, semantic vector scoring, and PostgreSQL FTS."""

    def __init__(self, articles: Optional[List[LegalArticle]] = None, db: Optional[Any] = None):
        self.db = db
        self.articles: List[LegalArticle] = articles or []
        self.bm25: Optional[BM25Okapi] = None
        self.corpus_tokens: List[List[str]] = []
        self.vocabulary: Dict[str, int] = {}
        self.idf: Dict[str, float] = {}

        if self.articles:
            self._include_court_decisions()
            self._index_articles()
        elif self.db:
            self.reload_from_db()

    def _include_court_decisions(self) -> None:
        """Muat putusan MK dari PostgreSQL agar dapat muncul sebagai sitasi."""
        if not self.db or not hasattr(self.db, "get_all_court_decisions_as_models"):
            return
        try:
            decisions = self.db.get_all_court_decisions_as_models()
        except Exception:
            decisions = []
        if not decisions:
            return
        existing = {article_key(a) for a in self.articles}
        for d in decisions:
            k = article_key(d)
            if k not in existing:
                self.articles.append(d)
                existing.add(k)

    def reload_from_db(self):
        """Loads all articles from PostgreSQL database and builds index."""
        if not self.db:
            return
        db_articles = self.db.get_all_articles_as_models()
        if db_articles:
            self.articles = db_articles
            self._include_court_decisions()
            self._index_articles()

    def add_articles(self, new_articles: List[LegalArticle]):
        self.articles.extend(new_articles)
        self._index_articles()

    def _index_articles(self):
        """Build BM25 index and TF-IDF semantic vector space (dengan dedupe)."""
        # Dedupe dokumen+pasal: utamakan versi yang punya document_url (Drive)
        deduped: List[LegalArticle] = []
        index_by_key: Dict[Tuple[Any, ...], int] = {}
        for article in self.articles:
            k = article_key(article)
            if k in index_by_key:
                idx = index_by_key[k]
                existing = deduped[idx]
                if article.document_url and not existing.document_url:
                    deduped[idx] = article
                continue
            index_by_key[k] = len(deduped)
            deduped.append(article)
        self.articles = deduped

        self.corpus_tokens = []
        doc_freq: Dict[str, int] = {}

        for article in self.articles:
            doc_str = (
                f"{article.regulation_name} {article.regulation_number} "
                f"Pasal {article.article_number} {article.content} "
                f"{article.explanation or ''} {article.chapter or ''} {article.notes or ''}"
            )
            tokens = tokenize(doc_str)
            self.corpus_tokens.append(tokens)

            # Document frequency for TF-IDF
            unique_tokens = set(tokens)
            for t in unique_tokens:
                doc_freq[t] = doc_freq.get(t, 0) + 1

        self.bm25 = BM25Okapi(self.corpus_tokens)

        # Compute IDF
        n_docs = len(self.articles)
        self.vocabulary = {term: idx for idx, term in enumerate(doc_freq.keys())}
        self.idf = {
            term: math.log((n_docs + 1) / (df + 1)) + 1.0
            for term, df in doc_freq.items()
        }

    def _vectorize(self, tokens: List[str]) -> Dict[str, float]:
        """Generate normalized TF-IDF vector dict."""
        tf: Dict[str, float] = {}
        for t in tokens:
            tf[t] = tf.get(t, 0.0) + 1.0

        vec: Dict[str, float] = {}
        sum_sq = 0.0
        for t, freq in tf.items():
            if t in self.idf:
                weight = (freq / len(tokens)) * self.idf[t]
                vec[t] = weight
                sum_sq += weight * weight

        magnitude = math.sqrt(sum_sq) or 1.0
        return {t: w / magnitude for t, w in vec.items()}

    def _cosine_similarity(self, vec_a: Dict[str, float], vec_b: Dict[str, float]) -> float:
        """Compute cosine similarity between two sparse TF-IDF vectors."""
        score = 0.0
        for term, weight in vec_a.items():
            if term in vec_b:
                score += weight * vec_b[term]
        return score

    def _matches_ref(self, article: LegalArticle, ref: Dict[str, Any]) -> bool:
        if ref["kind"] == "mk":
            if not _is_decision(article):
                return False
            token = normalize_decision_number(article.regulation_number) or normalize_decision_number(
                f"{article.regulation_number} {article.regulation_name}"
            )
            return token == ref["token"]
        # UU / Perppu: cocokkan nomor + tahun, jenis bukan putusan
        if _is_decision(article):
            return False
        return (
            normalize_reg_number(article.regulation_number) == ref["nomor"]
            and int(article.regulation_year or 0) == int(ref["tahun"])
        )

    def search(
        self,
        query: str,
        top_k: int = 5,
        filter_status: Optional[RegulationStatus] = None,
        alpha_bm25: float = 0.5,
        alpha_semantic: float = 0.5
    ) -> List[Tuple[LegalArticle, float]]:
        """
        Hybrid search combining BM25 Okapi and Semantic Cosine similarity.
        Bila pertanyaan menyebut nomor+tahun+jenis (UU/Perppu/Putusan MK),
        kandidat difilter/di-boost ke dokumen tersebut SEBELUM semantic HNSW.
        """
        if not self.articles or not self.bm25:
            return []

        query_tokens = tokenize(query)
        if not query_tokens:
            return []

        query_refs = extract_query_refs(query)
        pasal_refs = extract_pasal_refs(query)

        # 1. BM25 Scores
        bm25_raw_scores = self.bm25.get_scores(query_tokens)
        max_bm25 = max(bm25_raw_scores) if max(bm25_raw_scores) > 0 else 1.0
        normalized_bm25 = [score / max_bm25 for score in bm25_raw_scores]

        # 2. Semantic Vector Scores (TF-IDF lokal)
        query_vec = self._vectorize(query_tokens)
        semantic_scores = []
        for doc_tokens in self.corpus_tokens:
            doc_vec = self._vectorize(doc_tokens)
            sim = self._cosine_similarity(query_vec, doc_vec)
            semantic_scores.append(sim)

        # 3. Combine scores & filter
        scored_articles: List[Tuple[LegalArticle, float]] = []
        for i, article in enumerate(self.articles):
            if filter_status and article.status != filter_status:
                continue

            hybrid_score = (alpha_bm25 * normalized_bm25[i]) + (alpha_semantic * semantic_scores[i])

            # Bonus for exact article number match (e.g., query mentions "Pasal 340")
            art_no = str(article.article_number or "").strip().lower()
            if art_no and (art_no in pasal_refs or (not pasal_refs and art_no in query.lower())):
                hybrid_score += 0.3
                if art_no in pasal_refs:
                    hybrid_score += 0.5

            # Special boost if the article is a relevant Constitutional Court (MK) ruling
            if "tersangka" in query_tokens and "21/puu-xii/2014" in f"{article.regulation_number} {article.regulation_name}".lower():
                hybrid_score += 0.35

            scored_articles.append((article, hybrid_score))

        # 3b. FILTER/BOOST nomor+tahun+jenis SEBELUM semantik
        active_refs: List[Dict[str, Any]] = []
        ref_matched = False
        if query_refs:
            matched_pairs = []
            for article, score in scored_articles:
                matching = [r for r in query_refs if self._matches_ref(article, r)]
                if matching:
                    # Ref yang disebut lebih awal (dokumen target utama) dapat boost lebih besar
                    first_pos = min(matching, key=lambda r: r["pos"])["pos"]
                    order = min(idx for idx, r in enumerate(query_refs) if r in matching)
                    bonus = 2.0 if order == 0 else 1.5
                    matched_pairs.append((article, score + bonus))
            if matched_pairs:
                active_refs = query_refs
                ref_matched = True
                scored_articles = matched_pairs

        # 4. Dynamic PostgreSQL FTS Hybrid Boost (if database connection available)
        if self.db:
            try:
                db_matches = self.db.search_articles_as_models(query, limit=top_k * 2)
                existing_map = {article_key(a): idx for idx, (a, s) in enumerate(scored_articles)}
                for rank_idx, db_art in enumerate(db_matches):
                    fts_boost = max(0.15, 0.45 - (rank_idx * 0.05))
                    key = article_key(db_art)
                    if key in existing_map:
                        idx = existing_map[key]
                        art, old_score = scored_articles[idx]
                        if db_art.document_url and not art.document_url:
                            art = art.model_copy(update={"document_url": db_art.document_url, "source_url": db_art.source_url})
                        scored_articles[idx] = (art, old_score + fts_boost)
                    elif not ref_matched:
                        # Article in PostgreSQL but not in in-memory corpus
                        scored_articles.append((db_art, 0.6 + fts_boost))
                        existing_map[key] = len(scored_articles) - 1
            except Exception:
                pass

            # 5. pgvector HNSW semantic retrieval (embedding all-MiniLM-L6-v2 ONNX)
            try:
                from engine.embedder import embed_query

                query_embedding = embed_query(query)
                key_to_idx = {article_key(a): idx for idx, (a, s) in enumerate(scored_articles)}

                def apply_sem_row(row: Dict[str, Any], rank_idx: int, is_decision: bool = False) -> None:
                    nonlocal scored_articles, key_to_idx
                    sim = max(0.0, min(1.0, float(row.get("similarity") or 0.0)))
                    if is_decision:
                        db_art = self.db._court_row_to_model(row)
                    else:
                        db_art = self.db._row_to_model(row)
                    key = article_key(db_art)
                    sem_boost = (0.35 * sim) + max(0.0, 0.08 - rank_idx * 0.02)
                    if key in key_to_idx:
                        idx = key_to_idx[key]
                        art, old_score = scored_articles[idx]
                        updates = {"similarity": sim}
                        if db_art.document_url and not art.document_url:
                            updates["document_url"] = db_art.document_url
                        if db_art.source_url and not art.source_url:
                            updates["source_url"] = db_art.source_url
                        art = art.model_copy(update=updates)
                        scored_articles[idx] = (art, old_score + sem_boost)
                    elif not ref_matched:
                        score = 0.20 + (0.65 * sim) + max(0.0, 0.05 - rank_idx * 0.01)
                        scored_articles.append((db_art, score))
                        key_to_idx[key] = len(scored_articles) - 1

                if ref_matched and active_refs:
                    # Semantik dibatasi ke dokumen target yang cocok (nomor+tahun+jenis)
                    for ref in active_refs:
                        if ref["kind"] == "uu":
                            rows = self.db.search_articles_semantic(
                                query_embedding, limit=top_k * 2,
                                nomor=ref["nomor"], tahun=ref["tahun"],
                            )
                            for rank_idx, row in enumerate(rows):
                                apply_sem_row(row, rank_idx, is_decision=False)
                        else:
                            rows = self.db.search_court_decisions_semantic(
                                query_embedding, limit=3, nomor_putusan=ref["token"],
                            )
                            for rank_idx, row in enumerate(rows):
                                apply_sem_row(row, rank_idx, is_decision=True)
                else:
                    sem_rows = self.db.search_articles_semantic(query_embedding, limit=top_k * 2)
                    for rank_idx, row in enumerate(sem_rows):
                        apply_sem_row(row, rank_idx, is_decision=False)
                    dec_rows = self.db.search_court_decisions_semantic(query_embedding, limit=min(top_k, 3))
                    for rank_idx, row in enumerate(dec_rows):
                        apply_sem_row(row, rank_idx, is_decision=True)
            except Exception:
                pass

        # Sort descending by hybrid score
        scored_articles.sort(key=lambda x: x[1], reverse=True)
        return scored_articles[:top_k]
