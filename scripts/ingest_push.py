"""Push idempoten dari kontainer (deb-arya) ke PostgreSQL owlexia_db di Altare.

Perintah:
  python scripts/ingest_push.py list   -> JSON manifest {slug: {...}}
  python scripts/ingest_push.py apply  -> baca 1 dokumen JSON dari stdin, upsert idempoten
  python scripts/ingest_push.py stats  -> ringkasan jumlah baris & embedding

Dokumen dianggap sudah ter-push bila slug ada di ingested_documents dengan
sha256 sama dan status INGESTED (skip tanpa menulis ulang / duplikasi).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.config import load_env_file, get_database_url  # noqa: E402
import psycopg2  # noqa: E402
from psycopg2.extras import Json, RealDictCursor  # noqa: E402

load_env_file()


def _conn():
    return psycopg2.connect(get_database_url())


def _vec_literal(vec) -> str:
    if not isinstance(vec, list) or len(vec) != 384:
        raise ValueError("embedding harus list 384 dimensi")
    return "[" + ",".join(f"{float(x):.7f}" for x in vec) + "]"


def ensure_schema(cur) -> None:
    try:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    except Exception:
        pass
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ingested_documents (
            slug TEXT PRIMARY KEY,
            doc_type VARCHAR(40) NOT NULL,
            portal VARCHAR(100) NOT NULL,
            sha256 CHAR(64) NOT NULL,
            drive_path TEXT NOT NULL,
            drive_url TEXT,
            title TEXT,
            article_count INTEGER DEFAULT 0,
            status VARCHAR(30) NOT NULL DEFAULT 'INGESTED',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        """
    )
    cur.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_legal_articles_embedding_hnsw
        ON legal_articles USING hnsw (embedding vector_cosine_ops);
        """
    )
    cur.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_court_decisions_embedding_hnsw
        ON court_decisions USING hnsw (embedding vector_cosine_ops);
        """
    )


def manifest() -> Dict[str, Dict[str, Any]]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            ensure_schema(cur)
            conn.commit()
            cur.execute(
                "SELECT slug, doc_type, portal, sha256, drive_path, drive_url, title, "
                "article_count, status, updated_at FROM ingested_documents ORDER BY slug;"
            )
            out = {}
            for r in cur.fetchall():
                row = dict(r)
                if row.get("updated_at") is not None:
                    row["updated_at"] = row["updated_at"].isoformat()
                out[row["slug"]] = row
            return out


def _apply_regulation(cur, doc: Dict[str, Any], drive_url: str | None) -> int:
    meta = dict(doc.get("metadata") or {})
    meta.update({
        "drive_path": doc["drive_path"],
        "drive_url": drive_url,
        "sha256": doc["sha256"],
        "portal": doc["portal"],
        "source_url": doc.get("sumber_url"),
    })
    cur.execute(
        """
        INSERT INTO regulations (
            peraturan_id_slug, jenis, nomor, tahun, judul, status,
            tanggal_pengundangan, sumber_url, pdf_path, total_pasal, metadata
        ) VALUES (
            %(slug)s, %(jenis)s, %(nomor)s, %(tahun)s, %(judul)s, %(status)s,
            %(tanggal)s, %(sumber_url)s, %(pdf_path)s, %(total_pasal)s, %(metadata)s
        )
        ON CONFLICT (peraturan_id_slug) DO UPDATE SET
            jenis = EXCLUDED.jenis,
            nomor = EXCLUDED.nomor,
            tahun = EXCLUDED.tahun,
            judul = EXCLUDED.judul,
            status = EXCLUDED.status,
            sumber_url = COALESCE(EXCLUDED.sumber_url, regulations.sumber_url),
            pdf_path = COALESCE(EXCLUDED.pdf_path, regulations.pdf_path),
            metadata = regulations.metadata || EXCLUDED.metadata,
            updated_at = NOW()
        RETURNING id;
        """,
        {
            "slug": doc["slug"],
            "jenis": doc.get("jenis") or "Undang-Undang",
            "nomor": str(doc.get("nomor") or "0"),
            "tahun": int(doc.get("tahun") or 0),
            "judul": doc.get("judul") or doc["slug"],
            "status": doc.get("status") or "BERLAKU",
            "tanggal": doc.get("tanggal_pengundangan"),
            "sumber_url": doc.get("sumber_url"),
            "pdf_path": drive_url,
            "total_pasal": len(doc.get("articles") or []),
            "metadata": Json(meta),
        },
    )
    reg_id = str(cur.fetchone()["id"])

    articles = doc.get("articles") or []
    for art in articles:
        cur.execute(
            """
            INSERT INTO legal_articles (
                regulation_id, article_number, chapter, part, content, explanation,
                category, status, keywords, metadata, embedding
            ) VALUES (
                %(reg_id)s, %(article_number)s, %(chapter)s, %(part)s, %(content)s,
                %(explanation)s, %(category)s, %(status)s, %(keywords)s, %(metadata)s,
                %(embedding)s::vector
            )
            ON CONFLICT (regulation_id, article_number) DO UPDATE SET
                chapter = COALESCE(EXCLUDED.chapter, legal_articles.chapter),
                part = COALESCE(EXCLUDED.part, legal_articles.part),
                content = EXCLUDED.content,
                explanation = COALESCE(EXCLUDED.explanation, legal_articles.explanation),
                category = COALESCE(EXCLUDED.category, legal_articles.category),
                status = EXCLUDED.status,
                keywords = EXCLUDED.keywords,
                metadata = legal_articles.metadata || EXCLUDED.metadata,
                embedding = EXCLUDED.embedding,
                updated_at = NOW();
            """,
            {
                "reg_id": reg_id,
                "article_number": str(art.get("article_number") or "0"),
                "chapter": art.get("chapter"),
                "part": art.get("part"),
                "content": art.get("content") or "",
                "explanation": art.get("explanation"),
                "category": art.get("category") or "umum",
                "status": art.get("status") or "BERLAKU",
                "keywords": art.get("keywords") or [],
                "metadata": Json(art.get("metadata") or {}),
                "embedding": _vec_literal(art.get("embedding")),
            },
        )
    cur.execute(
        "UPDATE regulations SET total_pasal = (SELECT COUNT(*) FROM legal_articles WHERE regulation_id = %s) "
        "WHERE id = %s;",
        (reg_id, reg_id),
    )
    return len(articles)


def _apply_court_decision(cur, doc: Dict[str, Any], drive_url: str | None) -> int:
    meta = dict(doc.get("metadata") or {})
    meta.update({
        "drive_path": doc["drive_path"],
        "drive_url": drive_url,
        "sha256": doc["sha256"],
        "portal": doc["portal"],
        "judul": doc.get("judul"),
        "para_pihak": doc.get("para_pihak"),
        "tanggal_putus": doc.get("tanggal_putus"),
        "sumber_url": doc.get("sumber_url"),
        "full_text": doc.get("full_text") or "",
    })
    amar = doc.get("amar_putusan") or doc.get("judul") or doc["slug"]
    kaidah = doc.get("kaidah_hukum") or doc.get("ringkasan") or amar[:4000]
    cur.execute(
        """
        INSERT INTO court_decisions (
            nomor_putusan, lembaga_peradilan, tahun, amar_putusan, kaidah_hukum,
            dampak_hukum, pdf_path, sumber_url, embedding, metadata
        ) VALUES (
            %(nomor)s, %(lembaga)s, %(tahun)s, %(amar)s, %(kaidah)s,
            %(dampak)s, %(pdf_path)s, %(sumber_url)s, %(embedding)s::vector, %(metadata)s
        )
        ON CONFLICT (nomor_putusan) DO UPDATE SET
            lembaga_peradilan = EXCLUDED.lembaga_peradilan,
            tahun = EXCLUDED.tahun,
            amar_putusan = EXCLUDED.amar_putusan,
            kaidah_hukum = EXCLUDED.kaidah_hukum,
            dampak_hukum = EXCLUDED.dampak_hukum,
            pdf_path = COALESCE(EXCLUDED.pdf_path, court_decisions.pdf_path),
            sumber_url = COALESCE(EXCLUDED.sumber_url, court_decisions.sumber_url),
            embedding = EXCLUDED.embedding,
            metadata = court_decisions.metadata || EXCLUDED.metadata;
        """,
        {
            "nomor": doc["nomor_putusan"],
            "lembaga": doc.get("lembaga") or "MK",
            "tahun": int(doc.get("tahun") or 0),
            "amar": amar,
            "kaidah": kaidah,
            "dampak": doc.get("dampak_hukum") or "Mengikat",
            "pdf_path": drive_url,
            "sumber_url": doc.get("sumber_url"),
            "embedding": _vec_literal(doc.get("embedding")),
            "metadata": Json(meta),
        },
    )
    return 1


def apply_document(doc: Dict[str, Any]) -> Dict[str, Any]:
    slug = str(doc["slug"]).strip()
    sha = str(doc["sha256"]).strip().lower()
    doc_type = doc.get("doc_type")
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise ValueError("sha256 tidak valid")
    if doc_type not in ("regulation", "court_decision"):
        raise ValueError("doc_type harus regulation/court_decision")
    drive_url = doc.get("drive_url")

    with _conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            ensure_schema(cur)
            conn.commit()
            cur.execute(
                "SELECT sha256, status FROM ingested_documents WHERE slug = %s FOR UPDATE;",
                (slug,),
            )
            existing = cur.fetchone()
            if existing and str(existing["sha256"]).lower() == sha and existing["status"] == "INGESTED":
                conn.rollback()
                return {
                    "status": "skipped",
                    "slug": slug,
                    "sha256": sha,
                    "reason": "already_ingested_same_sha256",
                }

            if doc_type == "regulation":
                count = _apply_regulation(cur, doc, drive_url)
            else:
                count = _apply_court_decision(cur, doc, drive_url)

            cur.execute(
                """
                INSERT INTO ingested_documents (
                    slug, doc_type, portal, sha256, drive_path, drive_url,
                    title, article_count, status, updated_at
                ) VALUES (
                    %(slug)s, %(doc_type)s, %(portal)s, %(sha256)s, %(drive_path)s,
                    %(drive_url)s, %(title)s, %(count)s, 'INGESTED', NOW()
                )
                ON CONFLICT (slug) DO UPDATE SET
                    doc_type = EXCLUDED.doc_type,
                    portal = EXCLUDED.portal,
                    sha256 = EXCLUDED.sha256,
                    drive_path = EXCLUDED.drive_path,
                    drive_url = EXCLUDED.drive_url,
                    title = EXCLUDED.title,
                    article_count = EXCLUDED.article_count,
                    status = 'INGESTED',
                    updated_at = NOW();
                """,
                {
                    "slug": slug,
                    "doc_type": doc_type,
                    "portal": doc["portal"],
                    "sha256": sha,
                    "drive_path": doc["drive_path"],
                    "drive_url": drive_url,
                    "title": doc.get("judul") or doc.get("nomor_putusan") or slug,
                    "count": count,
                },
            )
            conn.commit()
            return {
                "status": "applied",
                "slug": slug,
                "sha256": sha,
                "doc_type": doc_type,
                "count": count,
            }


def stats() -> Dict[str, Any]:
    with _conn() as conn:
        with conn.cursor() as cur:
            ensure_schema(cur)
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM ingested_documents;")
            docs = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*), COUNT(embedding) FROM legal_articles;")
            arts, art_emb = cur.fetchone()
            cur.execute("SELECT COUNT(*), COUNT(embedding) FROM court_decisions;")
            decs, dec_emb = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM regulations;")
            regs = cur.fetchone()[0]
            return {
                "ingested_documents": docs,
                "regulations": regs,
                "legal_articles": arts,
                "legal_articles_with_embedding": art_emb,
                "court_decisions": decs,
                "court_decisions_with_embedding": dec_emb,
            }


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "stats"
    if cmd == "list":
        print(json.dumps(manifest(), ensure_ascii=False))
    elif cmd == "apply":
        doc = json.load(sys.stdin)
        print(json.dumps(apply_document(doc), ensure_ascii=False))
    elif cmd == "stats":
        print(json.dumps(stats(), ensure_ascii=False))
    else:
        print(json.dumps({"error": f"unknown command {cmd}"}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
