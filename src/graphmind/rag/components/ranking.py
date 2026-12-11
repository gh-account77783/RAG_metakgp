"""Blend keyword and vector results, independent of engine libraries."""
from collections.abc import Sequence

from .contracts import SearchHit

KEYWORD_SHARE = 0.4


def _scaled(hits: Sequence[SearchHit], lowest: float) -> dict[str, float]:
    highest = max((hit.score for hit in hits), default=0.0)
    spread = highest - lowest
    return {hit.chunk_id: (hit.score - lowest) / spread if spread > 0 else 1.0 for hit in hits}


def blend_by_score(meaning: Sequence[SearchHit], keyword: Sequence[SearchHit], *, limit: int = 50) -> list[str]:
    """Order passages by how well they match, not only by their rank in each list.

    Ranks alone cannot tell a passage holding a rare code from one that only
    shares everyday words with the question, so both would count the same.
    """
    by_meaning = _scaled(meaning, min((hit.score for hit in meaning), default=0.0))
    by_keyword = _scaled(keyword, 0.0)
    scores = {identifier: (1 - KEYWORD_SHARE) * by_meaning.get(identifier, 0.0)
              + KEYWORD_SHARE * by_keyword.get(identifier, 0.0)
              for identifier in by_meaning.keys() | by_keyword.keys()}
    return sorted(scores, key=lambda value: (-scores[value], value))[:limit]
