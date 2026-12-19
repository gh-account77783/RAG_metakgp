"""Contextual dense/BM25 fusion and query-aware explicit document references."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import math
import re
from itertools import zip_longest

from ...errors import EngineUnavailableError, EmbeddingMismatchError, ManifestUnavailableError, PublicationError, QueryBudgetError
from ...sources import SourceService
from ..components.artifacts import DerivedArtifactStore
from ..components.contracts import Evidence, Job
from ..components.index_contracts import IndexInventory, IndexRecipe, IndexStatus
from ..components.indexes import IndexRepository
from ..components.ranking import KEYWORD_SHARE, blend_by_score
from ..components.vector_store import VectorStore
from .connections import ConnectionSearch
from .lexical import LexicalIndex
from .reference_graph import GraphStore


REVISION = "hybrid-context-v1"
CANDIDATES = 50  # Different passages the reranker reads for one question.
RANK_OFFSET = 5  # The smaller it is, the more the first places of each order count.


class HybridGraphMind:
    def __init__(self, indexes: IndexRepository, sources: SourceService, artifacts: DerivedArtifactStore,
                 vector: VectorStore, graph: GraphStore, installation_id: str, reranker, *,
                 max_evidence: int = 12, max_question_chars: int = 2000, min_relevance: float = 0.05,
                 min_vector_score: float = 0.02, seed_limit: int = 10, graph_limit: int = 8,
                 max_evidence_chars: int = 24_000):
        self.indexes, self.sources, self.artifacts = indexes, sources, artifacts
        self.vector, self.graph, self.installation_id = vector, graph, installation_id
        self.reranker = reranker
        # Each reranker scores on its own scale, so it may set its own cut-off.
        min_relevance = getattr(reranker, "min_relevance", min_relevance)
        self.lexical = LexicalIndex(indexes)
        self.connections: ConnectionSearch | None = None
        self.max_evidence, self.max_question_chars = max_evidence, max_question_chars
        self.max_evidence_chars = max_evidence_chars
        self.min_relevance = min_relevance
        self.seed_limit, self.graph_limit, self.graph_scope = seed_limit, graph_limit, "document"
        self.min_vector_score = min_vector_score

    def identity(self) -> dict:
        return {"profile": "hybrid", "index_recipe": self.recipe().fingerprint,
                "reranker": (self.reranker.identity() if hasattr(self.reranker, "identity")
                             else {"implementation": type(self.reranker).__name__}),
                "candidate_limit": CANDIDATES, "keyword_share": KEYWORD_SHARE, "min_relevance": self.min_relevance,
                "reference_hops": 1, "connections": self.connections is not None, "per_source_evidence_share": 0.5,
                "query_recipe": "plain-question-added-ranks-v10", "cut_passages": "completed-v1"}

    @staticmethod
    def _diverse(items, *, limit: int, key):
        """Take the best items, letting one document fill at most half the places.

        A document may exceed its half only when places are left over, so a
        question about one long document still gets a full set of passages.
        """
        per_document = (limit + 1) // 2
        chosen, spare, seen, counts = [], [], set(), {}
        for item in items:
            identity = key(item)
            if identity in seen:
                continue
            seen.add(identity)
            document_id = item["document"].document_id
            if counts.get(document_id, 0) < per_document:
                counts[document_id] = counts.get(document_id, 0) + 1
                chosen.append(item)
            else:
                spare.append(item)
        chosen = chosen[:limit]
        return chosen + spare[:limit - len(chosen)]

    def _continued(self, items: list[dict], cache: dict) -> list[dict]:
        """Follow the best passages with the rest of their section, while there is room.

        A list or explanation often runs past the end of a passage, and its rest
        seldom repeats the words that were searched for.
        """
        result = list(items)
        taken = {self._passage_key(item) for item in items}
        for item in items[:self.max_evidence // 3]:
            if len(result) >= self.max_evidence:
                break
            passages = list(next(found for found in cache.values() if item["unit_id"] in found).values())
            position = next(place for place, found in enumerate(passages) if found["unit_id"] == item["unit_id"])
            # A heading's own entry repeats the text that comes after it.
            following = next((found for found in passages[position + 1:position + 3]
                              if self._passage_key(found) != self._passage_key(item)), None)
            if (following and self._section(following) == self._section(item)
                    and self._passage_key(following) not in taken):
                taken.add(self._passage_key(following))
                result.insert(result.index(item) + 1, {**following, "score": item["score"]})
        return result

    def _completed(self, items: list[dict], cache: dict) -> list[dict]:
        """Bring the other pieces of a passage that was cut, in order, while the answer still has room.

        A long row or section is cut into pieces, and the question often matches only one of them.
        """
        room = self.max_evidence_chars - sum(len(item["text"]) for item in items)
        result, taken = list(items), {self._passage_key(item) for item in items}
        for item in items:
            place = self._part(item)
            if place is None:
                continue
            passages = next(found for found in cache.values() if item["unit_id"] in found).values()
            pieces: dict[int, dict] = {}
            for found in passages:
                part = self._part(found)
                if part and part[0] == place[0] and part[1] not in pieces:
                    pieces[part[1]] = found
            missing = [found for _, found in sorted(pieces.items()) if self._passage_key(found) not in taken]
            size = sum(len(found["text"]) for found in missing)
            if not missing or size > room:
                continue
            room -= size
            taken.update(self._passage_key(found) for found in missing)
            # The whole passage stands where its best piece stood, its pieces in their own order.
            present = {self._passage_key(found): found for found in result}
            whole = [present.get(self._passage_key(found)) or {**found, "score": item["score"]}
                     for _, found in sorted(pieces.items())]
            at = result.index(item)
            keys = {self._passage_key(found) for found in whole}
            result = ([found for found in result[:at] if self._passage_key(found) not in keys] + whole
                      + [found for found in result[at:] if self._passage_key(found) not in keys])
        return result

    @staticmethod
    def _part(item) -> tuple[str, int] | None:
        """Where a piece of a cut passage belongs: the passage's own place, and the piece's number."""
        found = re.fullmatch(r"(.+), part (\d+)", item["locator"].rsplit("; ", 1)[-1])
        return (found[1], int(found[2])) if found else None

    @staticmethod
    def _section(item) -> str | None:
        heading = re.search(r'(?:^heading|under) "(.+?)"(?=[,;]| line|$)', item["locator"])
        return heading[1] if heading else None

    def _distinct(self, items) -> list[dict]:
        """Each passage once: a heading's entry and the text under it can be the same words."""
        first: dict = {}
        for item in items:
            first.setdefault(self._passage_key(item), item)
        return list(first.values())

    @staticmethod
    def _passage_key(item):
        body = item["text"].strip()
        heading = re.match(r'^heading "([^"]+)"[^;]*;', item["locator"])
        if heading and body.startswith(heading[1] + "\n"):
            body = body[len(heading[1]) + 1:]
        return item["version"].version_id, re.sub(r"\s+", " ", body.casefold())

    @staticmethod
    def _unit_id(index_id: str, chunk_id: str) -> str:
        return hashlib.sha256(f"{index_id}\0{chunk_id}".encode()).hexdigest()

    def recipe(self) -> IndexRecipe:
        return IndexRecipe.create("graphmind", REVISION,
            {"embedding": self.vector.embedding_fingerprint, "context": "title-locator-heading-next-v1"})

    def build(self, job: Job, index_id: str) -> None:
        index = self.indexes.index(index_id)
        if index is None or index.recipe != self.recipe():
            raise PublicationError("Index recipe differs from the configured GraphMind backend")
        snapshot = self.sources.snapshot_for_job(job)
        chunks = self.indexes.metadata.all_chunks_for_version(job.version_id)
        inventory = IndexInventory.from_unit_ids([item.chunk_id for item in chunks])
        if (inventory.unit_count, inventory.unit_digest) != (
                snapshot.version.expected_chunk_count, snapshot.version.chunk_digest):
            raise ManifestUnavailableError("Source chunk inventory differs")
        if index.status is IndexStatus.READY:
            expected = {item["unit_id"] for item in json.loads(self.artifacts.read(index)["passages.json"])}
            if self.vector.chunk_ids_for_version(self.installation_id, index_id) != expected:
                raise ManifestUnavailableError("Ready dense index inventory differs")
            return
        self.indexes.start(job, index_id)
        try:
            passages, vectors = [], []
            for position, chunk in enumerate(chunks):
                body, locator = chunk.text, chunk.locator
                # A standalone heading carries its following original passage.
                if locator.startswith('heading "') and position + 1 < len(chunks):
                    following = chunks[position + 1]
                    body += "\n" + following.text
                    locator += "; " + following.locator
                unit_id = self._unit_id(index_id, chunk.chunk_id)
                passages.append({"unit_id": unit_id, "origin_chunk_id": chunk.chunk_id,
                                 "locator": locator, "text": body})
                context = f"Source: {snapshot.document.display_name}\nLocation: {locator}\n\n{body}"
                vectors.append(replace(chunk, chunk_id=unit_id, version_id=index_id, text=context))
            self.indexes.metadata.assert_job_lease(job)
            self.vector.upsert_version(self.installation_id, vectors)
            if self.vector.chunk_ids_for_version(self.installation_id, index_id) != {item.chunk_id for item in vectors}:
                raise PublicationError("Dense inventory differs from the derived index")
            self.indexes.metadata.assert_job_lease(job)
            self.graph.upsert_version(self.installation_id, snapshot.document, snapshot.version, chunks)
            if self.graph.chunk_ids_for_version(self.installation_id, job.version_id) != {item.chunk_id for item in chunks}:
                raise PublicationError("Reference inventory differs from the source")
            self.lexical.replace(job, index_id, snapshot.document.display_name, passages)
            manifest = self.artifacts.publish(job, index_id, [item["unit_id"] for item in passages],
                {"passages.json": json.dumps(passages, ensure_ascii=False).encode("utf-8")})
            self.indexes.complete(job, index_id, manifest.inventory,
                                  artifact_ref=manifest.reference, artifact_digest=manifest.digest)
        except Exception as exc:
            from ...errors import JobLeaseError
            if not isinstance(exc, JobLeaseError):
                self.indexes.fail(job, index_id, getattr(exc, "code", "internal_error"))
            raise

    def audit(self) -> None:
        heads = self.indexes.current("graphmind", revision=REVISION)
        for index in heads:
            payload = json.loads(self.artifacts.read(index)["passages.json"])
            expected = {item["unit_id"] for item in payload}
            if (IndexInventory.from_unit_ids([item["unit_id"] for item in payload]) != index.inventory
                    or self.vector.chunk_ids_for_version(self.installation_id, index.index_id) != expected
                    or set(self.lexical.owners(list(expected), index_ids={index.index_id})) != expected
                    or self.graph.chunk_ids_for_version(self.installation_id, index.source_version_id)
                       != {item["origin_chunk_id"] for item in payload}):
                raise ManifestUnavailableError("Derived GraphMind inventories differ")
        if self.connections is not None and not self.connections.facts.consistent(
                {index.source_version_id for index in heads}):
            raise ManifestUnavailableError("The stores hold different facts")

    def _pool(self, query: str, heads: dict, cache: dict, *, references=False, connected=False) -> list[dict]:
        identifiers = set(heads)
        def source_title(index):
            version = self.indexes.metadata.version(index.source_version_id)
            document, _ = self.sources.active(version.document_id, version.version_id)
            chunks = self.indexes.metadata.all_chunks_for_version(version.version_id)
            opening = chunks[0].text.splitlines()[0] if chunks and chunks[0].text else ""
            titled = opening and (chunks[0].locator.startswith('heading "')
                                  or f' under "{opening}"' in chunks[0].locator)
            return opening[:500] if titled else document.display_name
        titles = {key: source_title(index) for key, index in heads.items()} if references else {}
        search_query = query + ("\nReferenced documents: " + "; ".join(titles.values()) if references else "")
        lexical = self.lexical.search(search_query, index_ids=identifiers, limit=2 * CANDIDATES)
        versions = {index.source_version_id: key for key, index in heads.items()}
        use_facts = connected and self.connections is not None and self.connections.facts.any(set(versions))
        # The question is turned into a vector once, for both passages and facts.
        shared = {"query_vector": self.vector.embedding.embed(search_query)} if use_facts else {}
        dense = [item for item in self.vector.search(self.installation_id, search_query, 2 * CANDIDATES,
                                                     active_version_ids=identifiers, **shared)
                 if item.score >= self.min_vector_score]
        fused = blend_by_score(dense, lexical, limit=4 * CANDIDATES)

        def load(wanted: list[str]) -> list[dict]:
            owners = self.lexical.owners(wanted, index_ids=identifiers)
            if set(wanted) - set(owners):
                raise ManifestUnavailableError("Retrieval cache and dense inventory differ")
            loaded = []
            for identifier in wanted:
                owner = owners[identifier]
                if owner not in cache:
                    index = heads[owner]
                    payload = json.loads(self.artifacts.read(index)["passages.json"])
                    inventory = IndexInventory.from_unit_ids([item["unit_id"] for item in payload])
                    if inventory != index.inventory:
                        raise ManifestUnavailableError("Passage inventory differs from the derived index")
                    document, version = self.sources.active(
                        self.indexes.metadata.version(index.source_version_id).document_id, index.source_version_id)
                    title = titles.get(owner) or source_title(index)
                    cache[owner] = {item["unit_id"]: {**item, "document": document, "version": version,
                                                   "title": title}
                                    for item in payload}
                if identifier not in cache[owner]:
                    raise ManifestUnavailableError("Retrieved passage is outside its authenticated inventory")
                loaded.append(dict(cache[owner][identifier]))
            return loaded

        loaded = load(fused)
        records = self._distinct(loaded)[:CANDIDATES]
        known = ""
        if use_facts:
            scores = {item.chunk_id: item.score for item in dense}
            found = self.connections.find(query, shared["query_vector"], set(versions), {
                item["origin_chunk_id"]: scores[item["unit_id"]] for item in loaded if item["unit_id"] in scores})
            if found is not None:
                known = "\nKnown facts: " + "; ".join(found.facts)
                chunks = self.indexes.metadata.active_chunks(found.passages)
                present = {self._passage_key(item): item for item in records}
                extra = []
                for place, item in enumerate(load([
                        self._unit_id(versions[chunks[key][0].version_id], key) for key in found.passages
                        if key in chunks and chunks[key][0].version_id in versions])):
                    known_item = present.get(self._passage_key(item))
                    if known_item is None:
                        extra.append({**item, "connections": found.chains.get(item["origin_chunk_id"], ()),
                                      "connected": True, "graph_place": place})
                    else:
                        known_item.setdefault("graph_place", place)
                # They take the last places, so the reranker still sees fifty at most.
                placed = [item for item in records if "graph_place" in item]
                others = [item for item in records if "graph_place" not in item]
                records = placed + others[:CANDIDATES - len(extra) - len(placed)] + extra
        if records:
            self.sources.assert_current(item["version"].version_id for item in records)
            passages = [f'{item["title"]}\n{item["document"].display_name}\n{item["locator"]}\n{item["text"]}'
                        for item in records]
            if references:
                scores = self.reranker.score_pairs([
                    (query + "\nReferenced document: " + item["title"], passage)
                    for item, passage in zip(records, passages, strict=True)])
            else:
                scores = self.reranker.score(query + known, passages)
            if len(scores) != len(records) or any(not math.isfinite(float(value)) for value in scores):
                raise ManifestUnavailableError("Reranker returned an invalid inventory")
            for item, score in zip(records, scores, strict=True):
                item["score"] = float(score)
        return sorted(records, key=lambda item: (-item["score"], item["unit_id"]))

    def retrieve_scoped(self, query, context):
        if context.engine_id != "graphmind":
            raise EngineUnavailableError("This backend serves GraphMind only")
        return self.retrieve(query, document_ids=context.document_ids,
                             collection_ids=context.collection_ids, use_graph=context.use_graph)

    def retrieve(self, query: str, *, document_ids: tuple[str, ...] = (),
                 collection_ids: frozenset[str] | None = None, use_graph: bool = True) -> list[Evidence]:
        if not query.strip():
            return []
        if len(query) > self.max_question_chars:
            raise QueryBudgetError("Question exceeds the configured character budget")
        for identifier in document_ids:
            self.sources.active(identifier)
        # Keyword, vector and reference search all start from these heads, so this
        # one filter confines the whole search to what the caller may read.
        heads = {item.index_id: item for item in
                 self.indexes.current("graphmind", revision=REVISION, collection_ids=collection_ids)}
        documents = self.indexes.metadata.active_documents(collection_ids)
        if document_ids:
            heads = {key: item for key, item in heads.items()
                     if documents.get(item.source_version_id) in document_ids}
            if set(document_ids) - {documents.get(item.source_version_id) for item in heads.values()}:
                raise ManifestUnavailableError("Selected documents have no ready hybrid index")
        expected = self.recipe().fingerprint
        if any(item.recipe.fingerprint != expected for item in heads.values()):
            raise EmbeddingMismatchError("Active GraphMind recipes differ; reindex explicitly")
        if not heads:
            if documents:
                raise ManifestUnavailableError("GraphMind hybrid indexes have not been built")
            return []
        cache = {}
        seeds = [item for item in self._pool(query, heads, cache, connected=use_graph)
                 if item["score"] >= self.min_relevance]
        # The reranker puts the second step of a chain last, because it says little about the question itself.
        # So both orders count: a passage gains by its place in each.
        by_graph = sorted((item for item in seeds if "graph_place" in item), key=lambda item: item["graph_place"])
        gained: dict = {}
        for order in (seeds, by_graph):
            for place, item in enumerate(self._distinct(order)):
                key = self._passage_key(item)
                gained[key] = gained.get(key, 0.0) + 1 / (RANK_OFFSET + place)
        seeds = sorted(self._distinct(seeds), key=lambda item: -gained[self._passage_key(item)])
        chosen = self._diverse(seeds, limit=self.seed_limit, key=self._passage_key)
        if not chosen:
            return []
        source_versions = {item.source_version_id for item in heads.values()}
        targets = self.graph.reference_targets(self.installation_id,
            [item["origin_chunk_id"] for item in chosen], active_version_ids=source_versions, limit=self.graph_limit)
        target_heads = {key: value for key, value in heads.items()
                        if documents.get(value.source_version_id) in targets}
        linked = self._pool(query, target_heads, cache, references=True) if target_heads else []
        linked_ids = {item["unit_id"] for item in linked}
        # Different bound questions produce different score scales. Interleave
        # ranked lists so both the reference origin and its target retain room.
        merged = [item for pair in zip_longest(chosen, linked) for item in pair if item is not None]
        merged = [item for item in merged if item["score"] >= self.min_relevance]
        chosen = self._continued(self._diverse(merged, limit=self.max_evidence, key=self._passage_key), cache)
        # Places still free go to the next best passages.
        chosen = self._distinct([*chosen, *seeds])[:self.max_evidence]
        chosen = self._completed(chosen, cache)
        evidence = [
            Evidence(item["unit_id"], item["document"].document_id, item["version"].version_id,
                     item["document"].display_name, item["locator"], item["text"],
                     "graph" if item["unit_id"] in linked_ids else "connections" if item.get("connected") else "hybrid",
                     item["score"], item["title"], connections=tuple(item.get("connections", ())))
            for item in chosen]
        self.sources.assert_current({version for item in evidence for version in (
            item.version_id, *(step["version_id"] for step in item.connections))})
        return evidence
