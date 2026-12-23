"""Generator slug tunggal untuk O-Crawler dan Owlexia (R4/Tahap-1).

Format BAKU regulasi: "<jenis>-no-<nomor>-tahun-<tahun>" (huruf kecil, tanpa spasi/titik).
Format BAKU putusan: "<lembaga>-<nomor_perkara>" (huruf kecil, "/" jadi "-").
Kedua repo WAJIB memakai fungsi ini agar upsert idempoten per slug.
"""
from __future__ import annotations
import re


def _clean(value: str) -> str:
    s = str(value).lower().replace("/", "-").replace(" ", "-")
    s = re.sub(r"[^a-z0-9\-]", "", s)
    return re.sub(r"-+", "-", s).strip("-")


def regulation_slug(jenis: str, nomor: str, tahun) -> str:
    """Slug regulasi, mis. ('Undang-Undang', '3', 2026) -> 'undang-undang-no-3-tahun-2026'."""
    return f"{_clean(jenis or 'peraturan')}-no-{_clean(nomor or '1')}-tahun-{_clean(tahun or 2026)}"


def decision_slug(lembaga: str, nomor_perkara: str) -> str:
    """Slug putusan, mis. ('MK', '21/PUU-XII/2014') -> 'mk-21-puu-xii-2014'."""
    return f"{_clean(lembaga or 'ma')}-{_clean(nomor_perkara or '1')}"
