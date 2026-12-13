"""Numbered runbook excerpts for a prompt, and the sources an answer actually cited."""

import re

from pydantic import BaseModel

from app.rag import Chunk


class Source(BaseModel):
    number: int
    file: str
    section: str


def format_context(chunks: list[Chunk]) -> str:
    return "\n\n".join(
        f"[{n}] {c.source}, {c.title}: {c.section}\n{c.text}" for n, c in enumerate(chunks, 1)
    )


def cited_sources(answer: str, chunks: list[Chunk]) -> list[Source]:
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
    return [
        Source(number=n, file=c.source, section=c.section)
        for n, c in enumerate(chunks, 1)
        if n in cited
    ]
