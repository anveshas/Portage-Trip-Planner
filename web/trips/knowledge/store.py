"""Destination notes: loading them, and finding the ones that fit a request.

A note is quoted text from a named source. Nothing here writes or rewrites it.
On PostgreSQL the search runs in pgvector. SQLite, used for local development
and tests, compares the same vectors in Python.
"""

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

from django.db import connection, transaction
from django.db.models import FloatField
from django.db.models.expressions import RawSQL

from trips.models import KnowledgeChunk

logger = logging.getLogger(__name__)

NOTES_DIR = Path(__file__).resolve().parent / "notes"
CHUNK_CHARS = 800
PER_CITY = 2
MAX_NOTES = 6
DEFAULT_QUERY = "Getting around by metro, bus or taxi. Sights to see. Food to eat. Staying safe."
_SOURCE_FIELDS = ("city", "state", "place_code", "title", "url", "license")
# Planner places that another place's notes cover. By code, never by name, so a
# namesake elsewhere cannot pick them up.
NOTES_FOR = {"IN-1261481": "DEL"}  # New Delhi, Delhi


class NotesError(ValueError):
    """A notes file that cannot be loaded. The message names the file."""


def chunks(text, size=CHUNK_CHARS):
    """Whole paragraphs up to size; a longer one is cut at a sentence or space."""
    pieces, current = [], ""
    for paragraph in (line.strip() for line in text.split("\n")):
        while len(paragraph) > size:
            cut = max(paragraph.rfind(". ", 0, size) + 1, 0) or paragraph.rfind(" ", 0, size)
            cut = cut if cut > 0 else size
            pieces += [current] if current else []
            pieces.append(paragraph[:cut].strip())
            current, paragraph = "", paragraph[cut:].strip()
        if current and len(current) + len(paragraph) + 1 > size:
            pieces.append(current)
            current = ""
        if paragraph:
            current = f"{current}\n{paragraph}" if current else paragraph
    return pieces + ([current] if current else [])


def _read(path):
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
        if not all(isinstance(note[key], str) and note[key].strip() for key in _SOURCE_FIELDS):
            raise ValueError(f"{', '.join(_SOURCE_FIELDS)} must be text")
        if not note["url"].startswith(("https://", "http://")):
            raise ValueError("url must be a web address")
        if not all(isinstance(s["heading"], str) and isinstance(s["text"], str) for s in note["sections"]):
            raise ValueError("each section needs a heading and text")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise NotesError(f"{path.name}: {exc}") from exc
    return note


def _rows(directory):
    """The pieces these files make, by content hash."""
    files = sorted(Path(directory).glob("*.json"))
    if not files:
        raise NotesError(f"no .json notes in {directory}")
    wanted = {}
    for note in map(_read, files):  # every file is checked before anything changes
        for section in note["sections"]:
            for text in chunks(section["text"]):
                row = {
                    "city": note["city"], "state": note["state"], "place_code": note["place_code"],
                    "heading": section["heading"][:200],
                    "text": text, "title": note["title"], "url": note["url"], "license": note["license"],
                    "license_url": note.get("license_url", ""), "revision": str(note.get("revision", "")),
                    "revision_date": note.get("revision_date", ""), "retrieved": note.get("retrieved", ""),
                }
                digest = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
                wanted[digest] = row
    return wanted


def _stored(model_name):
    """Hashes of the pieces that can be found: those with a place code."""
    return set(
        KnowledgeChunk.objects.filter(embedding_model=model_name).exclude(place_code="")
        .values_list("content_hash", flat=True)
    )


def differences(embedder, directory=NOTES_DIR):
    """How the stored pieces differ from the files. Embeds nothing and changes nothing."""
    wanted, stored = set(_rows(directory)), _stored(embedder.name)
    codeless = KnowledgeChunk.objects.filter(embedding_model=embedder.name, place_code="").count()
    return {"missing": len(wanted - stored), "outdated": len(stored - wanted), "codeless": codeless}


def ingest(embedder, directory=NOTES_DIR):
    """Make the stored notes for this embedder match the files. Returns counts.

    The directory is the whole collection. Unchanged pieces are not embedded again.
    """
    wanted = _rows(directory)
    stored = _stored(embedder.name)
    new = [
        KnowledgeChunk(
            **row, content_hash=digest, embedding_model=embedder.name,
            embedding=embedder.embed(f"{row['city']}. {row['heading']}.\n{row['text']}"),
        )
        for digest, row in wanted.items() if digest not in stored
    ]
    with transaction.atomic():
        mine = KnowledgeChunk.objects.filter(embedding_model=embedder.name)
        removed, _ = mine.filter(place_code="").delete()  # they can never be found
        removed += mine.filter(content_hash__in=stored - set(wanted)).delete()[0]
        KnowledgeChunk.objects.bulk_create(new, ignore_conflicts=True)
    return {"added": len(new), "kept": len(wanted) - len(new), "removed": removed}


def _cosine(a, b):
    size = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / size if size else 0.0


def search(vector, model_name, place_code, limit=PER_CITY):
    """One place's closest notes as (chunk, similarity), most similar first."""
    if not place_code:  # never match stored pieces that have no place
        return []
    mine = KnowledgeChunk.objects.filter(embedding_model=model_name, place_code=place_code)
    if connection.vendor == "postgresql":
        query = json.dumps(vector, separators=(",", ":"))
        score = RawSQL("1 - (embedding <=> %s::vector)", (query,), output_field=FloatField())
        return [(chunk, chunk.score) for chunk in mine.annotate(score=score).order_by("-score", "pk")[:limit]]
    scored = [(chunk, _cosine(vector, chunk.embedding)) for chunk in mine.order_by("pk")]
    return sorted(scored, key=lambda item: -item[1])[:limit]


@dataclass
class Retrieval:
    status: str  # found, none, empty (nothing ingested), unavailable or off
    notes: list = field(default_factory=list)  # what was quoted, each with its source
    without: list = field(default_factory=list)  # cities with no relevant note
    embedding_model: str = ""
    embedding_tokens: int | None = None


def retrieve(embedder, places, interests=""):
    """Relevant notes for these places. A failure is reported, never raised.

    places is (place code, name to show) pairs. The code is the planner's, so
    two places with one name stay apart. A place with no code gets no notes.
    """
    if embedder is None:
        return Retrieval("off")
    places = list(dict.fromkeys(places))
    try:
        # Pieces without a place code can never match, so they do not count.
        if not KnowledgeChunk.objects.filter(embedding_model=embedder.name).exclude(place_code="").exists():
            return Retrieval("empty", embedding_model=embedder.name)
        before = embedder.tokens
        query = interests.strip() or DEFAULT_QUERY
        vector = embedder.embed(query)
        tokens = None if before is None else embedder.tokens - before
        found = [
            [
                (chunk, score) for chunk, score in search(vector, embedder.name, NOTES_FOR.get(code, code))
                if score >= embedder.min_score and embedder.related(query, f"{chunk.city}. {chunk.heading}. {chunk.text}")
            ]
            for code, _ in places
        ]
    except Exception as exc:  # the type only: messages could carry what the user typed
        logger.error("destination notes could not be searched: %s", type(exc).__name__)
        return Retrieval("unavailable", embedding_model=embedder.name)
    # One note from each city in turn, so a long trip does not lose its last cities.
    ranked = [mine[rank] for rank in range(PER_CITY) for mine in found if rank < len(mine)]
    # Delhi and New Delhi in one trip share notes: quote each once.
    ranked = list({chunk.pk: (chunk, score) for chunk, score in ranked}.values())
    notes = [
        {
            "ref": number, "city": chunk.city, "state": chunk.state, "heading": chunk.heading, "text": chunk.text, "title": chunk.title,
            "url": chunk.url, "license": chunk.license, "license_url": chunk.license_url,
            "revision_date": chunk.revision_date, "score": round(score, 3),
        }
        for number, (chunk, score) in enumerate(ranked[:MAX_NOTES], 1)
    ]
    without = [name for (_, name), mine in zip(places, found) if not mine]
    return Retrieval("found" if notes else "none", notes, without, embedder.name, tokens)
