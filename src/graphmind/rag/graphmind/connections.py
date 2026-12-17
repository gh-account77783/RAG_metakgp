"""Find passages through connected facts, after HippoRAG 2 (arXiv:2502.14802).

The facts closest to the question, and the closest ones about each name in it,
give the names to start from. Personalised PageRank over the connections then scores the passages that state them.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import logging
import re
import unicodedata

import numpy as np

from .facts import Fact, FactGraph, name_key

log = logging.getLogger(__name__)

NEAR_FACTS = 200  # Read by how close they are to the question. The search starts from very few of them:
FIRST_FACTS = 3  # the closest ones,
FACTS_A_NAME = 2  # and so many for each name in the question, as one name's facts can be closer than all others'.
MOST_FOR_NAMES = 8  # More places to start lead to more passages that have nothing to do with the question.
# A band or a film can be called Who or It, but a question seldom means them.
QUESTION_WORDS = frozenset(
    "who whom whose what when where which why how is are was were did do does in on at of the a an and or to for by "
    "from with has have had can name after before during that this it its he she they".split())
HOPS = 2
MOST_LINKS = 2000  # Read from the graph in each hop, so that a large library stays fast.
DAMPING = 0.5
PASSAGE_WEIGHT = 0.05  # A passage the question resembles counts a little, as in HippoRAG 2.


@dataclass(frozen=True, slots=True)
class Connections:
    facts: tuple[str, ...]  # The sentences to start from.
    passages: tuple[str, ...]  # Chunk ids, the best connected first.
    chains: Mapping[str, tuple[dict[str, str], ...]]


def page_rank(links: Iterable[tuple[str, str, float]], start: Mapping[str, float], *, damping: float = DAMPING,
              rounds: int = 50) -> dict[str, float]:
    """Scores from walks along the links that keep returning to where they started."""
    links = list(links)
    places = {name: number for number, name in enumerate(dict.fromkeys(
        name for first, second, _ in links for name in (first, second)))}
    home = np.zeros(len(places))
    for name, weight in start.items():
        if name in places and weight > 0:
            home[places[name]] = weight
    if not places or not home.sum():
        return {}
    home /= home.sum()
    first = np.array([places[link[0]] for link in links])
    second = np.array([places[link[1]] for link in links])
    weight = np.array([link[2] for link in links], dtype=float)
    source, target, weight = np.concatenate([first, second]), np.concatenate([second, first]), np.tile(weight, 2)
    share = weight / np.bincount(source, weight, len(places))[source]
    score = home.copy()
    for _ in range(rounds):
        score = (1 - damping) * home + damping * np.bincount(target, score[source] * share, len(places))
    return {name: float(score[place]) for name, place in places.items()}


class ConnectionSearch:
    def __init__(self, facts: FactGraph, *, limit: int = 15) -> None:
        self.facts, self.graph, self.limit = facts, facts.graph, limit

    def embed(self, question: str) -> list[float]:
        return self.facts.fact_vector.embedding.embed(question)

    def find(self, question: str, vector: list[float], version_ids: set[str],
             similar: Mapping[str, float]) -> Connections | None:
        """Passages connected to the question. Any failure costs only these passages."""
        try:
            return self._find(question, vector, version_ids, similar)
        except Exception as exc:
            log.warning("Connections are unavailable (%s); searching without them", type(exc).__name__)
            return None

    def _find(self, question, vector, version_ids, similar) -> Connections | None:
        installation = self.facts.installation_id
        hits = self.facts.fact_vector.search(installation, question, NEAR_FACTS,
                                             active_version_ids=version_ids, query_vector=vector)
        known = self.facts.visible([hit.chunk_id for hit in hits], version_ids)
        first = self._starts(question, [
            (known[hit.chunk_id], hit.score) for hit in hits if hit.chunk_id in known and hit.score > 0])
        if not first:
            return None

        # Everything the caller may see within two steps of those names.
        ends = lambda fact: (self.facts.name_id(fact.subject), self.facts.name_id(fact.object))
        seen = dict.fromkeys(name for fact, _ in first for name in ends(fact))
        alike: dict[tuple[str, str], float] = {}
        edges: dict[str, dict] = {}
        linked: dict[tuple[str, str], str] = {}  # (passage, name id) -> the name a link in it gives.
        frontier = list(seen)
        for _ in range(HOPS):
            spelled = [pair for pair in self.graph.alike(installation, frontier) if pair[2] > self.facts.same_name]
            alike.update({(one, other): score for one, other, score in spelled})
            around = [*frontier, *(other for _, other, _ in spelled)]
            rows = self.graph.connected(installation, around, active_version_ids=version_ids, limit=MOST_LINKS)
            edges.update({row["fact_id"]: row for row in rows})
            # A link such as [[Atlas]] says the passage is about that name too.
            names = self.facts.metadata.reference_names(sorted({row["chunk_id"] for row in rows}))
            fresh = {(chunk, self.facts.name_id(name)): name for chunk, given in names.items() for name in given}
            linked.update(fresh)
            frontier = [name for name in dict.fromkeys([
                *(other for _, other, _ in spelled),
                *(row[end] for row in rows for end in ("subject_id", "object_id")),
                *(name for _, name in fresh)]) if name not in seen]
            seen.update(dict.fromkeys(frontier))
            if not frontier:
                break
        known.update(self.facts.visible(edges, version_ids))
        # SQLite's word on what may be seen is the only one that counts.
        facts = {key: fact for key, fact in known.items() if key in edges}
        if not facts:
            return None
        named = {name for fact in facts.values() for name in ends(fact)}
        alike = {pair: score for pair, score in alike.items() if set(pair) <= named}

        passages = {fact.chunk_id for fact in facts.values()}
        linked = {pair: text for pair, text in linked.items() if pair[0] in passages and pair[1] in named}
        mentions = sorted({(name, fact.chunk_id) for fact in facts.values() for name in ends(fact)}
                          | {(name, chunk) for chunk, name in linked})
        links = [(*ends(fact), 1.0) for fact in facts.values()]
        links += [(name, chunk, 1.0) for name, chunk in mentions]
        links += [(*pair, score) for pair, score in alike.items()]
        popularity: dict[str, int] = {}
        for name, _ in mentions:
            popularity[name] = popularity.get(name, 0) + 1
        start: dict[str, float] = {}
        for fact, score in first:
            for name in ends(fact):
                start[name] = start.get(name, 0.0) + score / popularity.get(name, 1)
        best = max(similar.values(), default=0.0)
        for chunk, score in similar.items():
            if best > 0 and score > 0:
                start[chunk] = PASSAGE_WEIGHT * score / best * max(start.values())
        scores = page_rank(sorted(links), start)
        ranked = sorted((chunk for chunk in passages if scores.get(chunk, 0.0) > 0),
                        key=lambda chunk: (-scores[chunk], chunk))[:self.limit]
        chains = self._chains(ranked, [fact for fact, _ in first], facts, alike, ends,
                              self._link_steps(linked, facts, ends))
        return Connections(tuple(fact.sentence for fact, _ in first), tuple(ranked), chains)

    @staticmethod
    def _starts(question: str, near: list[tuple[Fact, float]]) -> list[tuple[Fact, float]]:
        """The closest facts, then the closest about each name in the question that has too few of them."""
        asked = f" {' '.join(re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', question).casefold()))} "

        def names(fact: Fact) -> set[str]:  # Written in small letters, it is an everyday word such as film.
            return {key for name in (fact.subject, fact.object) if not name.islower()
                    and (key := name_key(name)) not in QUESTION_WORDS and f" {key} " in asked}
        chosen = near[:FIRST_FACTS]
        count = Counter(name for fact, _ in chosen for name in names(fact))
        for fact, score in near[FIRST_FACTS:]:
            if len(chosen) == FIRST_FACTS + MOST_FOR_NAMES:
                break
            if any(count[name] < FACTS_A_NAME for name in names(fact)):
                chosen.append((fact, score))
                count.update(names(fact))
        return chosen

    @staticmethod
    def _link_steps(linked, facts, ends) -> list[tuple[str, str, Fact]]:
        """Each link as a step from the names its passage states to the name it gives."""
        spelled = {name: text for fact in facts.values()
                   for name, text in zip(ends(fact), (fact.subject, fact.object))}
        steps = []
        for (chunk, name), text in sorted(linked.items()):
            stated = [fact for fact in facts.values() if fact.chunk_id == chunk]
            if not stated:
                continue
            source = min(stated, key=lambda item: item.fact_id)
            step = Fact(f"link:{chunk}:{name}", source.version_id, source.document_id, chunk,
                        source.display_name, "links to", spelled.get(name, text), source.display_name)
            steps += [(one, name, step) for fact in stated for one in ends(fact)]
        return steps

    @staticmethod
    def _chains(passages, first, facts, alike, ends, link_steps=()) -> dict[str, tuple[dict[str, str], ...]]:
        """For each passage, the shortest run of facts from the question to it."""
        path: dict[str, tuple[Fact, ...]] = {}
        for fact in first:
            for name in ends(fact):
                path.setdefault(name, (fact,))
        beside: dict[str, list[tuple[str, Fact | None]]] = {}
        for fact in sorted(facts.values(), key=lambda item: item.fact_id):
            one, other = ends(fact)
            beside.setdefault(one, []).append((other, fact))
            beside.setdefault(other, []).append((one, fact))
        for one, other in alike:
            beside.setdefault(one, []).append((other, None))
            beside.setdefault(other, []).append((one, None))
        for one, other, step in link_steps:
            beside.setdefault(one, []).append((other, step))
        line = list(path)
        for name in line:  # Grows as it goes.
            for other, fact in beside.get(name, ()):
                if other not in path:
                    path[other] = path[name] + ((fact,) if fact is not None and fact not in path[name] else ())
                    line.append(other)
        chains = {}
        for chunk in passages:
            inside = [(path[name], fact) for fact in facts.values() if fact.chunk_id == chunk
                      for name in ends(fact) if name in path]
            if inside:
                steps, last = min(inside, key=lambda item: (len(item[0]), item[1].fact_id))
                steps = steps if last in steps else (*steps, last)
                chains[chunk] = tuple(
                    {"subject": step.subject, "relation": step.relation, "object": step.object,
                     "document_id": step.document_id, "version_id": step.version_id,
                     "display_name": step.display_name} for step in steps[:4])
        return chains
