"""Tests for three-layer LLM failover: MegaSeek -> Kilo Gateway -> heuristic."""
import pytest
from engine.models import LegalArticle, FactCompleteness, LegalHierarchyLevel, RegulationStatus
from engine.reasoner import LegalReasoner


@pytest.fixture
def sample_article():
    return LegalArticle(
        id="test-art-1",
        regulation_name="Kitab Undang-Undang Hukum Pidana",
        regulation_number="WvS 1946",
        regulation_year=1946,
        hierarchy_level=LegalHierarchyLevel.UU_PERPPU,
        status=RegulationStatus.BERLAKU,
        article_number="340",
        content="Barang siapa sengaja dan dengan rencana lebih dahulu merampas nyawa orang lain, diancam, karena pembunuhan dengan rencana, dengan pidana mati atau pidana penjara seumur hidup atau selama waktu tertentu, paling lama dua puluh tahun."
    )


LLM_JSON = (
    '{"case_summary":"Ringkas","issue":"Isu","application_analysis":"Analisis",'
    '"conclusion":"Kesimpulan","aggravating_factors":[],"mitigating_factors":[],'
    '"procedural_steps":[]}'
)


def _fake_ok(provider, payload):
    return {
        "choices": [{"message": {"content": LLM_JSON}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def test_uses_megaseek_first(sample_article, monkeypatch):
    reasoner = LegalReasoner(mode="llm", megaseek_api_key="k", megaseek_base_url="http://x", timeout=1)
    calls = []

    def fake_call(provider, payload):
        calls.append(provider)
        return _fake_ok(provider, payload)

    monkeypatch.setattr(reasoner, "_call_provider", fake_call)
    a = reasoner.analyze("hukum", [sample_article], FactCompleteness(score=1.0), force_mode="llm")
    assert a.reasoning_mode == "megaseek"
    assert calls == ["megaseek"]
    assert a.token_usage == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def test_fallback_to_kilo_when_megaseek_fails(sample_article, monkeypatch):
    reasoner = LegalReasoner(mode="llm", megaseek_api_key="k", megaseek_base_url="http://x", timeout=1)
    calls = []

    def fake_call(provider, payload):
        calls.append(provider)
        if provider == "megaseek":
            raise RuntimeError("HTTP 429 rate limited")
        return _fake_ok(provider, payload)

    monkeypatch.setattr(reasoner, "_call_provider", fake_call)
    a = reasoner.analyze("hukum", [sample_article], FactCompleteness(score=1.0), force_mode="llm")
    assert a.reasoning_mode == "kilo"
    assert calls == ["megaseek", "kilo"]


def test_fallback_to_heuristic_when_both_llm_fail(sample_article, monkeypatch):
    reasoner = LegalReasoner(mode="llm", megaseek_api_key="k", megaseek_base_url="http://x", timeout=1)

    def fake_call(provider, payload):
        raise TimeoutError("timeout")

    monkeypatch.setattr(reasoner, "_call_provider", fake_call)
    query = "apakah seseorang yang membunuh satu keluarga bisa didakwakan seumur hidup?"
    a = reasoner.analyze(query, [sample_article], FactCompleteness(score=1.0), force_mode="llm")
    assert a.reasoning_mode == "heuristic"
    assert "SEUMUR HIDUP" in a.conclusion.upper()
    assert a.token_usage["total_tokens"] == 0


def test_heuristic_mode_skips_llm(sample_article, monkeypatch):
    reasoner = LegalReasoner(mode="heuristic", timeout=1)

    def fake_call(provider, payload):
        raise AssertionError("LLM should not be called in heuristic mode")

    monkeypatch.setattr(reasoner, "_call_provider", fake_call)
    a = reasoner.analyze("hukum", [sample_article], FactCompleteness(score=1.0), force_mode="heuristic")
    assert a.reasoning_mode == "heuristic"


def test_extract_json_handles_code_fence():
    from engine.reasoner import _extract_json_object
    assert _extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}


def test_megaseek_retries_once_on_transient_failure(sample_article, monkeypatch):
    reasoner = LegalReasoner(mode="llm", megaseek_api_key="k", megaseek_base_url="http://x", timeout=1)
    calls = []
    def fake_call(provider, payload):
        calls.append(provider)
        if len(calls) == 1:
            raise RuntimeError("empty LLM content")
        return _fake_ok(provider, payload)
    monkeypatch.setattr(reasoner, "_call_provider", fake_call)
    a = reasoner.analyze("hukum", [sample_article], FactCompleteness(score=1.0), force_mode="llm")
    assert a.reasoning_mode == "megaseek"
    assert calls == ["megaseek", "megaseek"]
