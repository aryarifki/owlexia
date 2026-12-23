"""Tests for nomor+tahun+jenis filter/boost and document dedupe in retrieval."""
from engine.models import LegalArticle, LegalHierarchyLevel, RegulationStatus
from engine.retriever import LegalRetriever, extract_query_refs, article_key


def _art(reg_number, year, article_no, name, content="", doc_url=None, level=LegalHierarchyLevel.UU_PERPPU):
    return LegalArticle(
        id=f"{reg_number}-{year}-{article_no}",
        regulation_name=name,
        regulation_number=str(reg_number),
        regulation_year=year,
        hierarchy_level=level,
        status=RegulationStatus.BERLAKU,
        article_number=str(article_no),
        content=content or f"isi pasal {article_no} {name}",
        document_url=doc_url,
    )


def test_extract_refs_uu_and_mk():
    refs = extract_query_refs("Apa ketentuan Pasal 2 Undang-Undang Nomor 4 Tahun 2026 tentang Perubahan UU 4 Tahun 2023?")
    assert [(r["kind"], r.get("nomor"), r["tahun"]) for r in refs[:2]] == [
        ("uu", "4", 2026), ("uu", "4", 2023)
    ]
    mrefs = extract_query_refs("Apa amar Putusan Mahkamah Konstitusi Nomor 143/PUU-XXIII/2025?")
    assert len(mrefs) == 1 and mrefs[0]["kind"] == "mk"
    assert mrefs[0]["token"] == "143/PUU-XXIII/2025"


def test_uu_ref_filters_target_doc_before_semantic():
    articles = [
        _art("1", 2026, "I", "Penyesuaian Pidana"),
        _art("3", 2026, "2", "Pelindungan Saksi dan Korban"),
        _art("4", 2026, "1", "Sektor Keuangan", "perbankan syariah"),
        _art("4", 2026, "2", "Sektor Keuangan", "Lembaga Penjamin Simpanan"),
        _art("5", 2026, "26", "Kepolisian", "netralitas anggota kepolisian"),
    ]
    r = LegalRetriever(articles)
    res = r.search("Apa ketentuan Pasal 2 Undang-Undang Nomor 4 Tahun 2026 tentang Perubahan UU 4 Tahun 2023 tentang Sektor Keuangan?", top_k=3)
    assert res
    top, _ = res[0]
    assert top.regulation_number == "4" and top.regulation_year == 2026
    assert top.article_number == "2"
    assert all(a.regulation_number == "4" and a.regulation_year == 2026 for a, _ in res)


def test_mk_ref_returns_decision_top():
    articles = [
        _art("3", 2026, "20", "Pelindungan Saksi dan Korban", "restitusi"),
        _art("143/PUU-XXIII/2025", 2025, "Amar Putusan MK No. 143/PUU-XXIII/2025", "Putusan MK No. 143/PUU-XXIII/2025", "Mengabulkan sebagian", level=LegalHierarchyLevel.PUTUSAN_MK),
        _art("189/PUU-XXIII/2025", 2025, "Amar Putusan MK No. 189/PUU-XXIII/2025", "Putusan MK No. 189/PUU-XXIII/2025", "Mengabulkan sebagian", level=LegalHierarchyLevel.PUTUSAN_MK),
    ]
    r = LegalRetriever(articles)
    res = r.search("Apa amar Putusan Mahkamah Konstitusi Nomor 143/PUU-XXIII/2025?", top_k=3)
    assert res
    top, _ = res[0]
    assert "143/PUU-XXIII/2025" in top.regulation_number


def test_dedupe_prefers_drive_url():
    a = _art("3", 2026, "2", "Pelindungan Saksi dan Korban")
    b = _art("3", 2026, "2", "UNDANG-UNDANG No. 3 Tahun 2026", doc_url="https://drive.google.com/file/d/abc/view")
    r = LegalRetriever([a, b])
    assert len(r.articles) == 1
    assert r.articles[0].document_url == "https://drive.google.com/file/d/abc/view"
    assert article_key(a) == article_key(b)
