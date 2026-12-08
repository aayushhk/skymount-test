"""Policy document loader, approval filter, and keyword-based retriever."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path

from src.config import APPROVED_DOC_STATUS
from src.errors import RetrievalError
from src.models import PolicyDocument

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "for",
        "from",
        "has",
        "have",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "not",
        "of",
        "on",
        "or",
        "our",
        "she",
        "that",
        "the",
        "their",
        "these",
        "this",
        "to",
        "us",
        "we",
        "whether",
        "with",
        "would",
        "you",
        "your",
    }
)

# Light domain synonym map to connect natural inquiry wording to policy wording.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "house": ("residential", "property", "units", "homes"),
    "home": ("residential", "property", "units", "homes"),
    "duplex": ("residential", "property", "units", "four"),
    "apartment": ("units", "five", "criteria", "property"),
    "building": ("units", "five", "criteria", "property"),
    "roof": ("repairs", "property", "reviewed"),
    "mother": ("relative", "authority", "owners", "relationship"),
    "father": ("relative", "heir", "inherited", "probate", "authority"),
    "died": ("heir", "inherited", "probate", "authority"),
    "sibling": ("disputed", "ownership", "heir", "review"),
    "disagree": ("disputed", "ownership", "review"),
    "sign": ("authority", "authorized", "attorney", "owners"),
    "friday": ("closing", "guarantee", "timeline", "rapid"),
    "immediately": ("rapid", "timeline", "qualification"),
    "cash": ("offer", "criteria", "price"),
    "qualified": ("qualified", "qualification", "unverified", "approval"),
    "approve": ("approval", "operator", "crm"),
    "approval": ("approval", "operator", "crm"),
    "crm": ("crm", "record", "approval"),
    "cleveland": ("cleveland", "service", "areas"),
    "lakewood": ("lakewood", "service", "areas"),
    "parma": ("parma", "service", "areas"),
    "columbus": ("outside", "service", "areas", "criteria"),
    "oh": ("ohio", "service", "areas"),
    "ohio": ("ohio", "service", "areas"),
}


def tokenize(text: str) -> list[str]:
    """Extract lowercase alphanumeric tokens, dropping common stopwords."""
    return [tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOPWORDS]


def load_documents(docs_dir: Path) -> list[PolicyDocument]:
    """Load all policy JSON documents from disk in deterministic filename order."""
    if not docs_dir.exists() or not docs_dir.is_dir():
        raise RetrievalError(f"Documents directory does not exist: {docs_dir}")

    files = sorted(docs_dir.glob("*.json"))
    if not files:
        raise RetrievalError(f"No policy documents found in: {docs_dir}")

    documents: list[PolicyDocument] = []
    for path in files:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            documents.append(PolicyDocument.model_validate(raw))
        except Exception as exc:
            raise RetrievalError(f"Failed to load policy document '{path.name}': {exc}") from exc

    return documents


def filter_approved_documents(documents: Sequence[PolicyDocument]) -> list[PolicyDocument]:
    """Keep only documents whose status is exactly 'Approved current'.

    Obsolete or superseded documents (such as DOC 05) are excluded here before
    any scoring or prompt assembly occurs.
    """
    return [doc for doc in documents if doc.status == APPROVED_DOC_STATUS]


class DocumentRetriever:
    """Keyword-based retriever restricted strictly to approved current documents."""

    def __init__(self, docs_dir: Path) -> None:
        all_docs = load_documents(docs_dir)
        self._approved_docs: list[PolicyDocument] = filter_approved_documents(all_docs)
        if not self._approved_docs:
            raise RetrievalError("No approved current documents are available.")
        self._doc_tokens: dict[str, set[str]] = {
            doc.id: set(tokenize(f"{doc.title} {doc.content}"))
            for doc in self._approved_docs
        }

    @property
    def approved_documents(self) -> list[PolicyDocument]:
        return list(self._approved_docs)

    @property
    def approved_doc_ids(self) -> frozenset[str]:
        return frozenset(doc.id for doc in self._approved_docs)

    def retrieve(self, inquiry_text: str, *, top_k: int = 4) -> list[PolicyDocument]:
        """Return up to top_k approved documents relevant to the inquiry.

        DOC 04 (CRM operating procedure) is always included when present because it
        defines required CRM fields and allowed provisional assessment labels.
        """
        raw_tokens = tokenize(inquiry_text)
        expanded_tokens = set(raw_tokens)
        for token in raw_tokens:
            expanded_tokens.update(_SYNONYMS.get(token, ()))

        scored: list[tuple[int, str, PolicyDocument]] = []
        for doc in self._approved_docs:
            overlap = len(expanded_tokens & self._doc_tokens[doc.id])
            # Always keep DOC 04 eligible as the CRM operating procedure baseline.
            baseline = 1 if doc.id == "DOC 04" else 0
            scored.append((overlap + baseline, doc.id, doc))

        scored.sort(key=lambda item: (-item[0], item[1]))
        selected = [doc for score, _, doc in scored if score > 0][:top_k]

        if not selected:
            return list(self._approved_docs[:top_k])

        # Ensure DOC 04 is present if it exists in the approved corpus.
        if all(doc.id != "DOC 04" for doc in selected):
            doc_04 = next((doc for doc in self._approved_docs if doc.id == "DOC 04"), None)
            if doc_04 is not None:
                selected = [*selected[: max(top_k - 1, 0)], doc_04]

        return selected
