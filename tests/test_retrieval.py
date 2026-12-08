"""Behavioral tests for approved-only policy document retrieval."""

from __future__ import annotations

from src.retrieval import DocumentRetriever, load_documents
from tests.conftest import DOCS_DIR, SAMPLE_INQUIRIES


def test_obsolete_doc_05_is_excluded_before_retrieval() -> None:
    all_docs = load_documents(DOCS_DIR)
    all_ids = {doc.id for doc in all_docs}
    assert "DOC 05" in all_ids

    retriever = DocumentRetriever(DOCS_DIR)
    assert "DOC 05" not in retriever.approved_doc_ids
    assert retriever.approved_doc_ids == {"DOC 01", "DOC 02", "DOC 03", "DOC 04"}


def test_doc_05_is_never_retrieved_even_when_query_matches_legacy_script() -> None:
    retriever = DocumentRetriever(DOCS_DIR)

    legacy_probe = (
        "Do you buy anywhere in Ohio and guarantee a seven-day closing? "
        "Is every submitted inquiry a qualified lead?"
    )
    retrieved = retriever.retrieve(legacy_probe, top_k=5)
    retrieved_ids = [doc.id for doc in retrieved]

    assert "DOC 05" not in retrieved_ids
    assert "DOC 01" in retrieved_ids or "DOC 02" in retrieved_ids
    assert "DOC 04" in retrieved_ids


def test_retrieval_returns_only_approved_docs_for_inquiries_a_through_f() -> None:
    retriever = DocumentRetriever(DOCS_DIR)

    for inquiry_id, text in SAMPLE_INQUIRIES.items():
        retrieved = retriever.retrieve(text, top_k=4)
        ids = [doc.id for doc in retrieved]
        assert ids, f"Expected at least one approved document for inquiry {inquiry_id}"
        assert "DOC 05" not in ids
        assert "DOC 04" in ids
        assert set(ids).issubset({"DOC 01", "DOC 02", "DOC 03", "DOC 04"})
