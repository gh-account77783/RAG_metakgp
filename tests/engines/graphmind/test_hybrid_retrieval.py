"""Hybrid retrieval primitives retain active-source and job ownership checks."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from graphmind.errors import PublicationError
from graphmind.embeddings import HashEmbedding
from graphmind.providers import ExtractiveProvider
from graphmind.service import GraphMindApplication
from graphmind.storage import MemoryGraphStore, MemoryVectorStore
from graphmind.rag.components.bedrock import NoReranker
from graphmind.rag.components.artifacts import DerivedArtifactStore
from graphmind.rag.components.index_contracts import IndexRecipe
from graphmind.rag.components.contracts import SearchHit
from graphmind.rag.components.ranking import blend_by_score
from graphmind.rag.graphmind.hybrid import HybridGraphMind
from graphmind.rag.graphmind.lexical import LexicalIndex
from tests.unit.test_ingestion_lifecycle import make_app, make_settings, run_submission


class FixtureReranker:
    def score(self, question, passages):
        return [0.9] * len(passages)

    def score_pairs(self, pairs):
        return [0.9] * len(pairs)


class NoDenseHits(MemoryVectorStore):
    def search(self, *args, **kwargs):
        return []


class HybridPrimitiveTests(unittest.TestCase):
    def test_meaning_leads_but_a_strong_keyword_match_still_ranks_high(self):
        meaning = [SearchHit("a", 0.8), SearchHit("b", 0.4), SearchHit("c", 0.3)]
        # Every passage shares the question's common words, so the meaning decides.
        shared = [SearchHit("c", 5.0), SearchHit("b", 4.9)]
        self.assertEqual(blend_by_score(meaning, shared), ["a", "b", "c"])
        # Only one passage holds the exact code that was asked about.
        code = [SearchHit("x", 9.0), SearchHit("c", 0.5)]
        self.assertEqual(blend_by_score(meaning, code), ["a", "x", "b", "c"])

    def test_either_search_alone_keeps_its_own_order(self):
        hits = [SearchHit("a", 2.0), SearchHit("b", 1.0), SearchHit("c", 0.5)]
        self.assertEqual(blend_by_score(hits, []), ["a", "b", "c"])
        self.assertEqual(blend_by_score([], hits), ["a", "b", "c"])
        self.assertEqual(blend_by_score([], []), [])
        self.assertEqual(blend_by_score(hits, [], limit=2), ["a", "b"])
        self.assertEqual(blend_by_score([SearchHit("a", 0.7)], []), ["a"])

    def test_lexical_publication_and_tombstone_follow_the_existing_source_head(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "Orion Guide.txt"
            path.write_text("The rare zephyr token identifies this original passage.", encoding="utf-8")
            with make_app(root) as app:
                submission = run_submission(app, path)
                recipe = IndexRecipe.create("graphmind", "hybrid-context-v1", {})
                queued = app.indexes.submit(submission.version.version_id, recipe, max_queued_jobs=10)
                self.assertTrue(app.metadata.acquire_writer("hybrid-test", 30))
                job = app.metadata.claim_next_job("hybrid-test", 30, job_id=queued.job_id)
                index_id = recipe.index_id(app.installation_id, job.version_id)
                app.indexes.start(job, index_id)
                lexical = LexicalIndex(app.indexes)
                passages = [{"unit_id": "fixture-unit", "locator": "line 1", "text": path.read_text()}]
                lexical.replace(job, index_id, path.name, passages)
                self.assertEqual(lexical.search("zephyr", index_ids={index_id}), [])
                store = DerivedArtifactStore(app.settings.data_dir, app.indexes)
                manifest = store.publish(job, index_id, ["fixture-unit"],
                                         {"passages.json": json.dumps(passages).encode()})
                app.indexes.complete(job, index_id, manifest.inventory, artifact_ref=manifest.reference,
                                      artifact_digest=manifest.digest)
                app.indexes.activate(job)
                self.assertEqual(lexical.search("zephyr", index_ids={index_id})[0].chunk_id, "fixture-unit")
                self.assertEqual(lexical.search('title: "OR" NEAR(zephyr)', index_ids={index_id})[0].chunk_id,
                                 "fixture-unit")
                self.assertEqual(lexical.search("???", index_ids={index_id}), [])
                # Everyday words match nothing by themselves, unless they are the whole question.
                self.assertEqual(lexical.search("What is this violin?", index_ids={index_id}), [])
                self.assertEqual(len(lexical.search("what is this", index_ids={index_id})), 1)
                self.assertEqual(len(app.indexes.current("graphmind", revision="hybrid-context-v1")), 1)
                app.metadata.finish_job(job.job_id, "hybrid-test", succeeded=True, job=job)
                app.metadata.release_writer("hybrid-test")
                app.ingestion.prepare_delete(job.document_id)
                self.assertEqual(lexical.search("zephyr", index_ids={index_id}), [])
                self.assertEqual(app.indexes.current("graphmind"), [])

    def test_reference_targets_collect_links_outside_seed_chunks_and_exclude_deleted_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "course.txt"
            first.write_text("Course overview.\n" * 16 + "Instructor: [[faculty.txt]]", encoding="utf-8")
            target = root / "faculty.txt"
            target.write_text("Dr Rowan teaches this course.", encoding="utf-8")
            with make_app(root) as app:
                course = run_submission(app, first)
                faculty = run_submission(app, target)
                seed = app.metadata.all_chunks_for_version(course.version.version_id)[0]
                self.assertEqual(seed.reference_names, ())
                arguments = (app.installation_id, [seed.chunk_id])
                self.assertEqual(app.graph.reference_targets(*arguments,
                    active_version_ids=app.metadata.active_version_ids()), [faculty.document.document_id])
                app.ingestion.prepare_delete(faculty.document.document_id)
                self.assertEqual(app.graph.reference_targets(*arguments,
                    active_version_ids=app.metadata.active_version_ids()), [])


class HybridLifecycleTests(unittest.TestCase):
    def test_duplicate_seed_aliases_leave_room_for_the_reference_relationship(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            course, faculty = root / "course.md", root / "faculty.md"
            course.write_text("# OR123\n\nSource URL: https://owned.example/OR123\n\n"
                              "## Autumn 2030\n\nInstructor: [[faculty.md]]\n", encoding="utf-8")
            faculty.write_text("# Dr Rowan\n\nYear joined: 2009.\n", encoding="utf-8")
            with self.application(root) as app:
                run_submission(app, course)
                run_submission(app, faculty)
                class Reranker:
                    seed_questions = []
                    target_questions = []
                    def score(self, question, passages):
                        self.seed_questions.append(question)
                        return [0.99 if "Source URL:" in item else 0.8 if "Instructor:" in item
                                else 0.001 for item in passages]
                    def score_pairs(self, pairs):
                        self.target_questions.extend(question for question, _ in pairs)
                        return [0.9 if "Year joined:" in item else 0.001 for _, item in pairs]
                app.hybrid.reranker = Reranker()
                question = "When did the first instructor listed on the OR123 page join?"
                evidence = app.retrieval.retrieve(question)
                self.assertTrue(any("Instructor:" in item.excerpt for item in evidence))
                self.assertTrue(any("Year joined:" in item.excerpt for item in evidence))
                self.assertEqual(app.hybrid.reranker.seed_questions, [question])  # Never rewritten.
                self.assertTrue(app.hybrid.reranker.target_questions)
                self.assertTrue(all(question in item for item in app.hybrid.reranker.target_questions))

    def test_reference_ranking_binds_original_target_title_and_keeps_both_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            course, faculty = root / "course.md", root / "opaque-name.md"
            course.write_text("# OR123\n\nInstructor: [[opaque-name.md]]\n", encoding="utf-8")
            faculty.write_text("# Dr Rowan\n\nYear joined: 2009.\n", encoding="utf-8")
            with self.application(root) as app:
                first, target = run_submission(app, course), run_submission(app, faculty)
                class PronounReranker:
                    pairs = []
                    def score(self, question, passages):
                        return [0.9 if "Instructor:" in passage else 0.001 for passage in passages]
                    def score_pairs(self, pairs):
                        self.pairs.extend(pairs)
                        return [0.8 if "Referenced document: Dr Rowan" in question and "2009" in passage
                                else 0.001 for question, passage in pairs]
                reranker = app.hybrid.reranker = PronounReranker()
                evidence = app.retrieval.retrieve("When did the OR123 instructor join?")
                self.assertEqual({item.document_id for item in evidence},
                                 {first.document.document_id, target.document.document_id})
                linked = [item for item in evidence if item.document_id == target.document.document_id]
                self.assertEqual(len(linked), 1)  # heading/body aliases share one original passage
                self.assertEqual(linked[0].source_title, "Dr Rowan")
                self.assertEqual(linked[0].via, "graph")
                self.assertTrue(reranker.pairs)

    def application(self, root, *, vector=None, graph=None, baseline=None, chunk_size=2200, reranker=None):
        settings = make_settings(root, retrieval_profile="hybrid", reranker_dir=str(root / "fixture-model"),
                                 chunk_size=chunk_size, chunk_overlap=12)
        embedding = HashEmbedding(settings.embedding_dimension)
        return GraphMindApplication(settings, vector=baseline or MemoryVectorStore(embedding),
            hybrid_vector=vector or NoDenseHits(embedding), graph=graph or MemoryGraphStore(),
            provider=ExtractiveProvider(), reranker=reranker or FixtureReranker())

    def test_one_long_document_fills_the_evidence_but_never_crowds_out_others(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manual = root / "manual.txt"
            manual.write_text("\n".join(f"Zephyr rule {number}: turn the valve {number * 7} degrees. " + "Detail. " * 12
                                        for number in range(40)), encoding="utf-8")
            with self.application(root, chunk_size=180) as app:
                first = run_submission(app, manual)
                alone = app.retrieval.retrieve("What are the zephyr valve rules?")
                self.assertGreater(first.version.expected_chunk_count, 20)
                self.assertGreaterEqual(len(alone), app.hybrid.seed_limit)
                self.assertEqual(len({item.excerpt for item in alone}), len(alone))
                note = root / "note.txt"
                note.write_text("Zephyr rule addendum: replace the valve yearly.", encoding="utf-8")
                second = run_submission(app, note)
                together = app.retrieval.retrieve("What are the zephyr valve rules?")
                self.assertGreaterEqual(len(together), app.hybrid.seed_limit)
                self.assertIn(second.document.document_id, {item.document_id for item in together})

    def test_a_long_documents_title_is_looked_up_once_in_a_search(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "manual.txt").write_text("\n".join(
                f"Zephyr rule {number}: turn the valve {number * 7} degrees." for number in range(40)), encoding="utf-8")
            with self.application(root, chunk_size=90) as app:
                self.assertGreater(run_submission(app, root / "manual.txt").version.expected_chunk_count, 20)
                with patch.object(app.metadata, "all_chunks_for_version",
                                  wraps=app.metadata.all_chunks_for_version) as read:
                    self.assertTrue(app.retrieval.retrieve("What are the zephyr valve rules?"))
                self.assertEqual(read.call_count, 1)

    def test_the_best_document_keeps_half_the_places_among_many(self):
        # A long list continues over several passages; other files must not push them out.
        items = [{"document": SimpleNamespace(document_id=name), "id": f"{name}{number}"}
                 for name in "abcd" for number in range(5)]
        chosen = HybridGraphMind._diverse(items, limit=8, key=lambda item: item["id"])
        self.assertEqual([item["id"] for item in chosen], ["a0", "a1", "a2", "a3", "b0", "b1", "b2", "b3"])
        only = HybridGraphMind._diverse(items[:5], limit=8, key=lambda item: item["id"])
        self.assertEqual(len(only), 5)

    def test_a_list_that_runs_into_the_next_passage_is_not_cut_off(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "guide.txt").write_text("\n".join(
                [f"Unrelated remark {number} about gardens and weather." for number in range(30)]
                + ["The zephyr launch steps in order, beginning with: open hatch, check seals,",
                   "prime pump, wait a minute, afterwards release clamp, finally signal tower."]
                + [f"Unrelated remark {number} about kitchens and music." for number in range(30)]), encoding="utf-8")
            with self.application(root, chunk_size=90) as app:
                run_submission(app, root / "guide.txt")
                evidence = app.retrieval.retrieve("What are the zephyr launch steps?")
                first = next(place for place, item in enumerate(evidence) if "zephyr launch" in item.excerpt)
                self.assertNotIn("release clamp", evidence[first].excerpt)
                self.assertIn("release clamp", evidence[first + 1].excerpt)
                self.assertLessEqual(len(evidence), app.hybrid.max_evidence)
                self.assertEqual(len({item.citation_id for item in evidence}), len(evidence))

    def long_row(self, root):
        rows = ["id,text", "a1,Bread is baked daily in the harbour canteen.",
                "a2," + " ".join(["The ferry rules begin here."] + [f"Rule {number} keeps the deck clear." for number in range(8)]
                                 + ["The zephyr valve must be closed before departure."]
                                 + [f"Rule {number} keeps the ramp dry." for number in range(8, 16)]
                                 + ["The ferry rules end here."]),
                "a3,Lunch is served at noon in the canteen."]
        (root / "rules.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

        class Strict(FixtureReranker):
            def score(self, question, passages):
                return [0.9 if "zephyr" in passage else 0.001 for passage in passages]
        return Strict()

    def test_a_cut_passage_arrives_whole_and_in_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.application(root, reranker=self.long_row(root), chunk_size=180) as app:
                run_submission(app, root / "rules.csv")
                evidence = app.retrieval.retrieve("When must the zephyr valve be closed?")
            parts = [item.locator for item in evidence]
            self.assertGreater(len(parts), 2)
            self.assertEqual(parts, sorted(parts, key=lambda locator: int(locator.rsplit("part ", 1)[1])))
            self.assertTrue(all(locator.startswith("row 3") for locator in parts))
            text = " ".join(item.excerpt for item in evidence)
            self.assertIn("rules begin here", text)
            self.assertIn("rules end here", text)
            self.assertNotIn("Lunch", text)

    def test_a_cut_passage_is_completed_only_while_it_fits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.application(root, reranker=self.long_row(root), chunk_size=180) as app:
                run_submission(app, root / "rules.csv")
                app.hybrid.max_evidence_chars = 300
                evidence = app.retrieval.retrieve("When must the zephyr valve be closed?")
            text = " ".join(item.excerpt for item in evidence)
            self.assertIn("zephyr valve", text)
            self.assertNotIn("rules begin here", text)

    def test_the_reranker_sees_fifty_different_passages(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            notice = "Zephyr valve notice: turn the zephyr valve far and wait. " + "Then wait. " * 4  # On every page.
            (root / "manual.md").write_text("\n\n".join([notice] * 30 + [
                f"Rule {number}: the zephyr valve turns {number * 7} degrees. " + "Then wait. " * 4
                for number in range(60)]), encoding="utf-8")

            class Watching(FixtureReranker):
                def score(self, question, passages):
                    self.passages = passages
                    return super().score(question, passages)
            watching = Watching()
            with self.application(root, reranker=watching, chunk_size=150) as app:
                run_submission(app, root / "manual.md")
                app.retrieval.retrieve("How far does the zephyr valve turn?")
            self.assertEqual(len(watching.passages), 50)
            self.assertEqual(len({passage.splitlines()[-1] for passage in watching.passages}), 50)

    def test_an_unrelated_next_section_takes_no_place(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "guide.md").write_text("# Valves\n\nThe zephyr valve turns left. " + "Then wait. " * 10
                                           + "\n\n# Canteen\n\nLunch is served at noon. " + "Bring a tray. " * 8, encoding="utf-8")

            class Strict(FixtureReranker):
                def score(self, question, passages):
                    return [0.9 if "zephyr" in passage else 0.001 for passage in passages]
            with self.application(root, reranker=Strict(), chunk_size=180) as app:
                run_submission(app, root / "guide.md")
                evidence = app.retrieval.retrieve("Which way does the zephyr valve turn?")
            self.assertEqual(len(evidence), 1)
            self.assertIn("turns left", evidence[0].excerpt)

    def test_places_left_over_go_to_the_next_best_passages(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.application(root) as app:
                for number in range(14):
                    path = root / f"rule-{number}.txt"
                    path.write_text(f"Zephyr valve rule {number}.", encoding="utf-8")
                    run_submission(app, path)
                evidence = app.retrieval.retrieve("What are the zephyr valve rules?")
                self.assertEqual(len(evidence), app.hybrid.max_evidence)
                self.assertEqual(len({item.document_id for item in evidence}), len(evidence))

    def test_shared_everyday_words_do_not_outrank_the_passage_that_answers(self):
        class ByMeaning(MemoryVectorStore):
            def search(self, installation_id, query, limit, *, active_version_ids=None):
                return sorted((SearchHit(key[1], 0.8 if "twenty days" in text else 0.3)
                               for key, (_, _, _, text) in self._items.items()),
                              key=lambda hit: (-hit.score, hit.chunk_id))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "leave.txt").write_text("Staff may be away for twenty days each year.", encoding="utf-8")
            for number in range(6):
                (root / f"other{number}.txt").write_text(
                    f"What is the policy of the company on parking, at site {number}?", encoding="utf-8")
            with self.application(root, vector=ByMeaning(HashEmbedding(384)), reranker=NoReranker()) as app:
                for path in sorted(root.glob("*.txt")):
                    run_submission(app, path)
                evidence = app.retrieval.retrieve("What is the policy of the company on holidays?")
                self.assertIn("twenty days", evidence[0].excerpt)

    def test_an_exact_code_is_found_among_passages_that_share_its_parts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "answer.txt").write_text("Form MV-44 renews a licence.", encoding="utf-8")
            for number in range(6):
                (root / f"other{number}.txt").write_text(
                    f"MV office {number}: 44 MV counters, 44 chairs, MV room 44.", encoding="utf-8")
            with self.application(root) as app:
                for path in sorted(root.glob("*.txt")):
                    run_submission(app, path)
                heads = {item.index_id for item in app.indexes.current("graphmind", revision="hybrid-context-v1")}
                top = app.hybrid.lexical.search("What is MV-44?", index_ids=heads)[0].chunk_id
                owner = app.hybrid.lexical.owners([top], index_ids=heads)[top]
                version = next(item.source_version_id for item in app.indexes.current(
                    "graphmind", revision="hybrid-context-v1") if item.index_id == owner)
                document = app.metadata.document(app.metadata.version(version).document_id)
                self.assertEqual(document.display_name, "answer.txt")

    def test_a_reranker_can_set_its_own_cut_off(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "note.txt"
            path.write_text("Zephyr maintenance is 47 days.", encoding="utf-8")
            class FaintReranker(FixtureReranker):
                def score(self, question, passages):
                    return [0.001] * len(passages)
            for minimum, expected in ((None, 0), (0.0, 1)):
                reranker = FaintReranker()
                if minimum is not None:
                    reranker.min_relevance = minimum
                with self.subTest(minimum=minimum), self.application(root, reranker=reranker) as app:
                    run_submission(app, path)
                    self.assertEqual(len(app.retrieval.retrieve("zephyr maintenance")), expected)

    def test_lexical_only_fact_keeps_the_original_passage_beyond_800_characters(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "operations.txt"
            path.write_text("Background details. " * 80 + "The zephyr maintenance interval is 47 days.", encoding="utf-8")
            with self.application(root) as app:
                submission = run_submission(app, path)
                evidence = app.retrieval.retrieve("What is the zephyr maintenance interval?")
                self.assertTrue(evidence)
                self.assertIn("47 days", evidence[0].excerpt)
                self.assertGreater(len(evidence[0].excerpt), 800)
                self.assertEqual(evidence[0].version_id, submission.version.version_id)
                self.assertEqual(app.vector.count_version(app.installation_id, submission.version.version_id), 0)
                self.assertTrue(app.audit_manifest().available)
                deletion = app.ingestion.prepare_delete(submission.document.document_id)
                self.assertEqual(app.retrieval.retrieve("zephyr maintenance"), [])
                app.jobs.run_job(deletion.job.job_id)
                self.assertEqual(list(app.artifacts.root.glob("*/manifest.json")), [])

    def test_failed_replacement_preserves_the_old_source_and_ready_index_then_retry_publishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "source.txt"
            path.write_text("Zephyr maintenance is 47 days.", encoding="utf-8")
            with self.application(root) as app:
                previous = run_submission(app, path)
                head = app.indexes.ready(previous.document.document_id, "graphmind")
                path.write_text("Zephyr maintenance is now 53 days.", encoding="utf-8")
                replacement = app.ingestion.prepare_import(path)
                with patch.object(app.hybrid.vector, "upsert_version", side_effect=PublicationError("injected")):
                    with self.assertRaises(PublicationError):
                        app.jobs.run_job(replacement.job.job_id)
                self.assertEqual(app.indexes.ready(previous.document.document_id, "graphmind").index_id, head.index_id)
                self.assertIn("47 days", app.retrieval.retrieve("zephyr maintenance")[0].excerpt)
                app.jobs.run_job(replacement.job.job_id)
                self.assertIn("53 days", app.retrieval.retrieve("zephyr maintenance")[0].excerpt)

    def test_switching_from_legacy_attaches_a_recipe_without_replacing_the_source_or_old_vectors(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "source.txt"
            path.write_text("Zephyr maintenance is 47 days.", encoding="utf-8")
            embedding = HashEmbedding(64)
            baseline, graph = MemoryVectorStore(embedding), MemoryGraphStore()
            with GraphMindApplication(make_settings(root), vector=baseline, graph=graph,
                                      provider=ExtractiveProvider()) as previous:
                original = run_submission(previous, path)
                old_count = baseline.count_version(previous.installation_id, original.version.version_id)
            with self.application(root, baseline=baseline, graph=graph, chunk_size=96) as app:
                submission = app.ingestion.prepare_import(path)
                self.assertEqual(submission.version.version_id, original.version.version_id)
                self.assertEqual(submission.version.private_file_ref, original.version.private_file_ref)
                app.jobs.run_job(submission.job.job_id)
                self.assertEqual(baseline.count_version(app.installation_id, original.version.version_id), old_count)
                self.assertEqual(app.indexes.ready(submission.document.document_id, "graphmind").recipe.revision,
                                 "hybrid-context-v1")
                self.assertIn("47 days", app.retrieval.retrieve("zephyr maintenance")[0].excerpt)

    def test_reference_traversal_retrieves_the_relevant_late_passage_inside_its_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            course, faculty = root / "course.txt", root / "faculty.txt"
            course.write_text("Orion course overview.\n" * 16 + "Staff: [[faculty.txt]]", encoding="utf-8")
            faculty.write_text("Unrelated faculty archive.\n" * 25 + "The instructor is Dr Rowan.", encoding="utf-8")
            with self.application(root, chunk_size=96) as app:
                source = run_submission(app, course)
                target = run_submission(app, faculty)
                target_id = app.indexes.ready(target.document.document_id, "graphmind").index_id
                search = app.hybrid.lexical.search

                def global_candidates_miss_the_target(query, *, index_ids, limit=50):
                    # Simulate the target falling outside the global candidate pool.
                    selected = index_ids - {target_id} if len(index_ids) > 1 else index_ids
                    return search(query, index_ids=selected, limit=limit)

                with patch.object(app.hybrid.lexical, "search", side_effect=global_candidates_miss_the_target):
                    evidence = app.retrieval.retrieve("Who is the Orion instructor?")
                linked = [item for item in evidence if item.document_id == target.document.document_id]
                self.assertTrue(linked)
                self.assertTrue(any("Dr Rowan" in item.excerpt and item.via == "graph" for item in linked))
                self.assertTrue(any(item.document_id == source.document.document_id for item in evidence))
