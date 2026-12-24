"""Articles: agents read, the support lead writes and approves. Every edit is a new version."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Article, ArticleVersion
from app.modules.auth.deps import get_session, not_found, require_lead, require_staff
from app.modules.auth.principal import Principal
from app.modules.conversations import service as svc
from app.modules.knowledge import service as kb

router = APIRouter(prefix="/v1/inbox/articles", tags=["articles"])

Audience = Literal["all", "patient", "clinic", "client", "guest"]


class ArticleIn(BaseModel):
    title: str = Field(min_length=3, max_length=255)
    body: str = Field(min_length=10, max_length=20000)
    audience: Audience = "all"
    language: str = Field(default="en", max_length=8)


class ArticlePatch(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=255)
    body: str | None = Field(default=None, min_length=10, max_length=20000)
    audience: Audience | None = None
    status: Literal["draft", "approved", "archived"] | None = None


def _out(a: Article) -> dict:
    return {
        "id": a.public_id,
        "title": a.title,
        "body": a.body,
        "audience": a.audience,
        "language": a.language,
        "status": a.status,
        "version": a.version,
        "approved_by": a.approved_by,
        "updated_at": a.updated_at,
    }


@router.get("")
async def list_articles(
    status: Literal["draft", "approved", "archived"] | None = None,
    staff: Principal = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    query = select(Article).order_by(Article.title)
    if status:
        query = query.where(Article.status == status)
    return [_out(a) for a in (await session.scalars(query)).all()]


@router.get("/search")
async def search_articles(
    q: str = Query(min_length=2, max_length=200),
    audience: Audience = "all",
    staff: Principal = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    hits = await kb.search(session, q, audience, limit=5)
    return [{"id": h.public_id, "title": h.title, "version": h.version, "score": h.score} for h in hits]


@router.post("", status_code=201)
async def create_article(data: ArticleIn, lead: Principal = Depends(require_lead), session: AsyncSession = Depends(get_session)):
    art = Article(
        title=data.title, body=data.body, audience=data.audience, language=data.language, status="draft", version=1, updated_by=lead.user_id
    )
    session.add(art)
    await session.flush()
    kb.snapshot(session, art, lead.user_id)
    svc.audit(session, None, "article_created", lead.key, article_id=art.public_id)
    await session.commit()
    return _out(art)


@router.patch("/{article_id}")
async def update_article(
    article_id: str, data: ArticlePatch, lead: Principal = Depends(require_lead), session: AsyncSession = Depends(get_session)
):
    art = await session.scalar(select(Article).where(Article.public_id == article_id).with_for_update())
    if art is None:
        raise not_found()
    changes = data.model_dump(exclude_none=True)
    if not changes:
        return _out(art)
    for key, value in changes.items():
        setattr(art, key, value)
    if data.status == "approved":
        art.approved_by = lead.user_id
    elif any(k in changes for k in ("title", "body", "audience")) and art.status == "approved":
        # Changed text needs approval again before the AI may use it.
        art.status = "draft"
        art.approved_by = None
    art.version += 1
    art.updated_by = lead.user_id
    kb.snapshot(session, art, lead.user_id)
    svc.audit(session, None, "article_changed", lead.key, article_id=art.public_id, version=art.version, status=art.status)
    await session.commit()
    return _out(art)


@router.get("/{article_id}/versions")
async def versions(article_id: str, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    art = await session.scalar(select(Article).where(Article.public_id == article_id))
    if art is None:
        raise not_found()
    rows = (
        await session.scalars(select(ArticleVersion).where(ArticleVersion.article_id == art.id).order_by(ArticleVersion.version.desc()))
    ).all()
    return [
        {"version": v.version, "title": v.title, "body": v.body, "audience": v.audience, "status": v.status, "created_at": v.created_at}
        for v in rows
    ]
