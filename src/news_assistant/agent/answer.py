"""Small cited-answer contract for the developer CLI, before M2 evidence checks."""

import re
from datetime import UTC, datetime, timedelta

from pydantic import Field, ValidationError

from news_assistant.config import NewsSettings
from news_assistant.news.sources import SourceRegistry
from news_assistant.tools.contracts import Contract


class _Item(Contract):
    summary: str = Field(min_length=1, max_length=2000)
    source_ids: list[str] = Field(min_length=1, max_length=5)


class _Answer(Contract):
    items: list[_Item] = Field(min_length=1, max_length=20)


def answer_instructions(settings: NewsSettings) -> str:
    end = datetime.now(UTC).replace(microsecond=0)
    start = end - timedelta(hours=settings.period_hours)
    return (
        f" Сейчас {end.isoformat()}. Если пользователь не задал период, ищи с "
        f"{start.isoformat()} до {end.isoformat()}. Для важных фактов прочитай статью. "
        f"Верни до {min(settings.max_items, 20)} новостей. Финальный ответ — только JSON вида "
        '{"items":[{"summary":"Краткая новость без URL","source_ids":["src_..."]}]}. '
        "Для каждой новости используй только source_id из результатов этого запроса. "
        "Если публикаций нет, верни пустой список items."
    )


def render_answer(raw: str, sources: SourceRegistry, limit: int) -> str | None:
    try:
        answer = _Answer.model_validate_json(raw)
    except ValidationError:
        return None
    if len(answer.items) > limit:
        return None
    lines = []
    for index, item in enumerate(answer.items, 1):
        summary = " ".join(item.summary.split())
        if not summary or re.search(r"(?i)://|www\.|mailto:|\]\(|[\x00-\x1f\x7f-\x9f]", summary):
            return None
        lines.append(f"{index}. {summary}")
        for source_id in dict.fromkeys(item.source_ids):
            source = sources.resolve(source_id)
            if source is None:
                return None
            date = "дата неизвестна"
            if source.published_at:
                date = source.published_at.strftime("%Y-%m-%d %H:%M UTC")
                if source.date_confidence != "confirmed":
                    date += " (дата публикации не подтверждена)"
            lines.append(f"   {source.publisher} · {date} · {source.url}")
    return "\n".join(lines)
