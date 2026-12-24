"""Approved articles and search. MySQL full-text in production; simple word scoring on
SQLite. Add vector search only if the AI test set shows a need."""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Article, ArticleVersion

_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = {
    "the",
    "and",
    "for",
    "you",
    "your",
    "are",
    "can",
    "how",
    "what",
    "when",
    "where",
    "why",
    "with",
    "this",
    "that",
    "have",
    "does",
    "did",
    "was",
    "will",
    "from",
    "about",
    "please",
    "thanks",
    "hello",
}


@dataclass
class Hit:
    id: int
    public_id: str
    version: int
    title: str
    body: str
    score: float


def _words(value: str) -> set[str]:
    return {w for w in _WORD.findall(value.lower()) if w not in _STOP}


def audiences_for(audience: str) -> list[str]:
    return ["all", audience]


async def search(session: AsyncSession, query: str, audience: str, language: str = "en", limit: int = 3) -> list[Hit]:
    words = _words(query)
    if not words:
        return []
    allowed = audiences_for(audience)
    if session.bind.dialect.name == "mysql":
        # MySQL full-text finds candidates; scoring below is the same on every database,
        # so thresholds mean the same thing in tests and production.
        rows = (
            await session.execute(
                text(
                    "SELECT id FROM articles WHERE status = 'approved' AND language = :lang AND audience IN :aud "
                    "AND MATCH(title, body) AGAINST (:q IN NATURAL LANGUAGE MODE) LIMIT 20"
                ).bindparams(bindparam("aud", expanding=True)),
                {"q": " ".join(words), "lang": language, "aud": allowed},
            )
        ).all()
        ids = [r.id for r in rows]
        articles = (await session.scalars(select(Article).where(Article.id.in_(ids)))).all() if ids else []
    else:
        articles = (
            await session.scalars(
                select(Article).where(Article.status == "approved", Article.language == language, Article.audience.in_(allowed))
            )
        ).all()
    hits = []
    for art in articles:
        score = _score(words, art)
        if score > 0:
            hits.append(Hit(art.id, art.public_id, art.version, art.title, art.body, score))
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:limit]


def _score(words: set[str], art: Article) -> float:
    """Share of the question's words found in the article; title words count double."""
    title_words, body_words = _words(art.title), _words(art.body)
    return (2.0 * len(words & title_words) + len(words & body_words)) / max(1, len(words))


def snapshot(session: AsyncSession, art: Article, by: int | None) -> None:
    session.add(
        ArticleVersion(
            article_id=art.id,
            version=art.version,
            title=art.title,
            body=art.body,
            audience=art.audience,
            status=art.status,
            created_by=by,
        )
    )
