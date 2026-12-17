"""Facts read from documents: saved in every store, removed with their file, and never shown to the wrong caller."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from graphmind.access import Access
from graphmind.embeddings import HashEmbedding
from graphmind.errors import ConfigurationError, EmbeddingUnavailableError, ProviderResponseError, ProviderUnavailableError, RetryableQueryError
from graphmind.http_client import HttpStatusError
from graphmind.locking import exclusive_file_lock
from graphmind.providers import ExtractiveProvider, GroundedProvider
from graphmind.rag.components.contracts import Chunk, QueryContext, SearchHit
from graphmind.rag.graphmind.connections import page_rank
from graphmind.rag.graphmind.facts import ModelFacts, grounded, name_key
from graphmind.reader import ReaderService
from graphmind.service import GraphMindApplication, build_checker, build_fact_model
from graphmind.storage import MemoryGraphStore, MemoryVectorStore
from tests.support.application import make_settings

PEOPLE = "Ravi works on the Payments team."
TEAMS = "The Payments team is managed by Asha."
KNOWN = {PEOPLE: [("Ravi", "works on", "Payments team")], TEAMS: [("Payments team", "is managed by", "Asha")]}


class StandIn:
    """Reads facts the way a model would, from a fixed list."""

    def __init__(self, known=KNOWN):
        self.known, self.calls, self.error = known, [], None

    def facts(self, chunk, title):
        self.calls.append(chunk.text)
        if self.error is not None:
            raise self.error
        return [fact for text, facts in self.known.items() if text in chunk.text for fact in facts]


class Crowded(HashEmbedding):
    """Like a model that finds even unrelated names quite alike: about 0.9."""

    def embed(self, text):
        return [0.1 ** 0.5 * value for value in super().embed(text)] + [0.9 ** 0.5]


class KeepsTheOrder:
    min_relevance = 0.0

    def __init__(self):
        self.questions = []

    def score(self, question, passages):
        self.questions.append(question)
        return [1 / (2 + place) for place in range(len(passages))]

    def score_pairs(self, pairs):
        return [0.1] * len(pairs)


class FactCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.model = StandIn()

    def start(self, **options):
        embedding = options.pop("embedding", None) or HashEmbedding(256)
        settings = make_settings(self.root, retrieval_profile="hybrid", reranker_dir=str(self.root / "unused"),
                                 embedding_dimension=256, chunk_size=options.pop("chunk_size", 180),
                                 graph_search=options.pop("graph_search", True))
        app = GraphMindApplication(
            settings, vector=MemoryVectorStore(embedding), hybrid_vector=MemoryVectorStore(embedding),
            fact_vector=MemoryVectorStore(embedding), name_vector=MemoryVectorStore(embedding),
            graph=MemoryGraphStore(), provider=options.pop("provider", ExtractiveProvider()),
            reranker=KeepsTheOrder(), facts_model=options.pop("facts_model", self.model))
        self.addCleanup(app.close)
        return app

    def upload(self, app, name, text, collection="default"):
        submission = app.ingestion.prepare_upload(text.encode(), name, collection_id=collection)
        return submission.document.document_id

    def drain(self, app):
        ran = []
        while (job := app.jobs.run_once()) is not None:
            ran.append(job)
        return ran

    def stored(self, app):
        """The facts each store holds, by id."""
        installation = app.installation_id
        versions = {str(row[0]) for row in self.rows(app, "SELECT version_id FROM versions")}
        vector = {key for version in versions for key in app.facts.fact_vector.chunk_ids_for_version(installation, version)}
        return ({row[0] for row in self.rows(app, "SELECT fact_id FROM facts")}, vector,
                app.graph.fact_ids(installation, versions))

    def rows(self, app, query):
        with app.metadata.connection() as connection:
            return [tuple(row) for row in connection.execute(query)]


class BuildingTests(FactCase):
    def test_a_file_is_searchable_first_and_its_facts_follow(self):
        app = self.start()
        self.upload(app, "people.txt", PEOPLE)
        app.jobs.run_once()
        self.assertTrue(app.retrieval.retrieve("Who is Ravi?"))
        self.assertEqual(self.model.calls, [])
        self.drain(app)
        self.assertEqual(self.rows(app, "SELECT subject, relation, object FROM facts"), [KNOWN[PEOPLE][0]])
        record, vector, graph = self.stored(app)
        self.assertTrue(record)
        self.assertEqual(record, vector)
        self.assertEqual(record, graph)
        self.assertTrue(app.audit_manifest().available)

    def test_an_upload_waits_for_one_passage_at_most(self):
        app = self.start()
        self.upload(app, "people.txt", "\n\n".join(f"{PEOPLE} Note {n}. " + "filler words " * 12 for n in range(6)))
        app.jobs.run_once()
        read = self.model.facts

        def slow(chunk, title):
            if len(self.model.calls) == 1:
                self.upload(app, "teams.txt", TEAMS)
            return read(chunk, title)
        with patch.object(self.model, "facts", slow):
            app.jobs.run_once()
        self.assertEqual(len(self.model.calls), 2)  # It had started the second when the upload came.
        self.assertEqual(app.jobs.run_once().operation, "import_document")
        self.drain(app)
        self.assertEqual(app.facts.progress()["pending"], 0)

    def test_on_one_computer_questions_go_first(self):
        order = []

        class Provider(ExtractiveProvider):
            def _complete(self, *_):
                order.append("read")
                return '{"facts": []}'
        chunk = Chunk("c", "v", "d", 0, PEOPLE, "line 1", 0, 0)
        ModelFacts(Provider(), lambda: order.append("turn")).facts(chunk, "people.txt")
        self.assertEqual(order, ["turn", "read"])
        lock = self.root / "question.lock"
        app = self.start()
        app.answers.question_lock = lock

        def answering(*_, **__):
            with exclusive_file_lock(lock) as free:
                order.append(free)
            return []
        with patch.object(app.answers, "_retrieve", answering):
            app.answers.query_with_evidence("Who is Ravi?")
        with exclusive_file_lock(lock) as free:
            self.assertEqual((order[-1], free), (False, True))

    def test_a_model_on_this_computer_needs_no_key(self):
        local = make_settings(self.root, retrieval_profile="hybrid", reranker_provider="none", embedding_dimension=256,
                              answer_provider="ollama", answer_mode="local", answer_model="qwen3:4b",
                              ollama_base_url="http://127.0.0.1:11434", facts_provider="ollama")
        embedding = HashEmbedding(256)
        app = GraphMindApplication(local, vector=MemoryVectorStore(embedding), graph=MemoryGraphStore(),
                                   hybrid_vector=MemoryVectorStore(embedding),
                                   fact_vector=MemoryVectorStore(embedding), name_vector=MemoryVectorStore(embedding))
        self.addCleanup(app.close)
        provider = app.facts.model.provider
        self.assertEqual((provider.mode, provider.model, provider.inference_lock),
                         ("local", "qwen3:4b", app.inference.lock_path))
        for model in (provider, app.answers.provider):
            self.assertTrue(model.inference_wait)
            self.assertNotEqual(model.keep_alive, "0")
        self.assertIsNotNone(app.answers.question_lock)
        with self.assertRaises(ConfigurationError):
            replace(local, answer_provider="openai", openai_base_url="https://models.example.test/v1").validate()

    def test_nothing_happens_without_a_model(self):
        app = self.start(facts_model=None)
        self.upload(app, "people.txt", PEOPLE)
        self.assertEqual([job.operation for job in self.drain(app)], ["import_document"])
        self.assertEqual(self.rows(app, "SELECT * FROM facts"), [])
        self.assertEqual(self.rows(app, "SELECT * FROM fact_passages"), [])

    def test_files_uploaded_before_the_key_get_facts_only_when_asked(self):
        app = self.start(facts_model=None)
        self.upload(app, "people.txt", PEOPLE)
        self.drain(app)
        app.facts.model = self.model
        self.upload(app, "teams.txt", TEAMS)
        self.drain(app)
        self.assertEqual(len(self.rows(app, "SELECT * FROM facts")), 1)
        self.assertEqual(app.facts.request_missing(), 1)
        self.drain(app)
        self.assertEqual(len(self.rows(app, "SELECT * FROM facts")), 2)

    def test_a_broken_reply_loses_only_that_passage(self):
        app = self.start(chunk_size=60)
        real = self.model.facts

        def facts(chunk, title):
            if "BROKEN" in chunk.text:
                raise ProviderResponseError("not JSON")
            return real(chunk, title)
        self.model.facts = facts
        self.upload(app, "notes.txt", f"{PEOPLE}\n\nBROKEN passage about nothing in particular at all.\n\n{TEAMS}")
        self.drain(app)
        self.assertEqual({row[0] for row in self.rows(app, "SELECT object FROM facts")}, {"Payments team", "Asha"})
        self.assertEqual(len(self.rows(app, "SELECT 1 FROM fact_passages WHERE status='failed'")), 1)

    def test_a_model_that_is_down_is_tried_again_later(self):
        app = self.start()
        self.model.error = ProviderUnavailableError("down")
        document = self.upload(app, "people.txt", PEOPLE)
        ran = self.drain(app)
        self.assertTrue(all(job.status.value == "succeeded" for job in ran))
        self.assertEqual(app.ingestion.metadata.document(document).deleted_at, None)
        waiting = self.rows(app, "SELECT available_at > created_at FROM jobs WHERE operation='build_facts' AND status='queued'")
        self.assertEqual(waiting, [(1,)])
        self.model.error = None
        with app.metadata.transaction() as connection:
            connection.execute("UPDATE jobs SET available_at=created_at")
        self.drain(app)
        self.assertEqual(len(self.rows(app, "SELECT * FROM facts")), 1)

    def test_a_step_cut_short_is_not_a_fault_and_is_finished_later(self):
        app = self.start()
        self.upload(app, "people.txt", PEOPLE)
        with patch.object(app.facts.name_vector, "upsert_version", side_effect=EmbeddingUnavailableError("busy")):
            self.drain(app)
        self.assertTrue(self.rows(app, "SELECT 1 FROM facts"))
        self.assertTrue(app.audit_manifest().available)
        with app.metadata.transaction() as connection:
            connection.execute("UPDATE jobs SET available_at=created_at")
        self.drain(app)
        record, vector, graph = self.stored(app)
        self.assertTrue(record == vector == graph)
        self.assertTrue(app.audit_manifest().available)

    def test_a_passage_the_service_refuses_does_not_block_the_rest(self):
        app = self.start(chunk_size=60)
        self.model.known = {**KNOWN, "Orion site is BADNAME.": [("Orion site", "is", "BADNAME")]}
        real = app.facts.name_vector.upsert_version

        def upsert(installation, chunks):
            if any("BADNAME" in chunk.text for chunk in chunks):
                raise EmbeddingUnavailableError("refused") from HttpStatusError(422)
            return real(installation, chunks)
        with patch.object(app.facts.name_vector, "upsert_version", side_effect=upsert):
            self.upload(app, "notes.txt", f"{PEOPLE}\n\nThis Orion site is BADNAME.\n\n{TEAMS}\n\nNothing else to see here.")
            self.drain(app)
        self.assertEqual({row[0] for row in self.rows(app, "SELECT object FROM facts")}, {"Payments team", "Asha"})
        self.assertEqual(app.facts.progress()["failed"], 1)
        self.assertEqual(app.facts.progress()["pending"], 0)
        record, vector, graph = self.stored(app)
        self.assertTrue(record == vector == graph)

    def test_stores_that_differ_are_a_fault(self):
        app = self.start()
        self.upload(app, "people.txt", PEOPLE)
        self.drain(app)
        fact = self.rows(app, "SELECT fact_id FROM facts")[0][0]
        for owner, remove in ((app.graph, lambda: app.graph.remove_facts(app.installation_id, [fact], [])),
                              (app.facts.fact_vector, lambda: app.facts.fact_vector.delete_items(app.installation_id, [fact]))):
            with self.subTest(owner=type(owner).__name__):
                remove()
                self.assertFalse(app.audit_manifest().available)
                with app.metadata.transaction() as connection:
                    connection.execute("UPDATE fact_passages SET status='pending'")
                app.facts.request_missing()
                self.drain(app)
                self.assertTrue(app.audit_manifest().available)

    def test_a_long_file_never_holds_up_another_upload(self):
        app = self.start(chunk_size=60)
        self.upload(app, "long.txt", "\n\n".join(f"Paragraph {number} of a long and very dull file." for number in range(20)))
        app.jobs.run_once()
        app.jobs.run_once()  # The first few passages of the long file.
        second = self.upload(app, "people.txt", PEOPLE)
        app.jobs.run_once()  # At most one more step, which was already waiting.
        app.jobs.run_once()
        self.assertIsNotNone(app.metadata.document(second).active_version_id)
        self.assertTrue(self.rows(app, "SELECT 1 FROM fact_passages WHERE status='pending'"))

    def test_waiting_facts_never_hold_up_a_command_for_the_same_file(self):
        app = self.start()
        self.upload(app, "notes.txt", PEOPLE)
        app.jobs.run_once()
        replacement = app.ingestion.prepare_upload(TEAMS.encode(), "notes.txt", collection_id="default")
        self.assertEqual(app.jobs.run_job(replacement.job.job_id).status.value, "succeeded")

    def test_finished_steps_do_not_pile_up(self):
        app = self.start(chunk_size=60)
        self.upload(app, "long.txt", "\n\n".join(f"Paragraph {number} of a long and dull file." for number in range(20)))
        self.drain(app)
        self.assertEqual(app.facts.progress()["pending"], 0)
        self.assertLessEqual(len(self.rows(app, "SELECT 1 FROM jobs WHERE operation='build_facts'")), 2)

    def test_the_document_list_is_about_the_upload_not_its_facts(self):
        app = self.start()
        document = self.upload(app, "people.txt", PEOPLE)
        self.drain(app)
        self.assertEqual(app.metadata.latest_jobs(document)[document].operation, "import_document")


class SettingTests(FactCase):
    KEY = {"facts_api_key": "not-a-real-key", "facts_base_url": "https://models.example.test/v1", "facts_model": "m"}

    def test_a_key_switches_reading_on_and_is_never_shown(self):
        self.assertIsNone(build_fact_model(make_settings(self.root)))
        settings = make_settings(self.root, **self.KEY, facts_requests_per_minute=5)
        self.assertIsInstance(build_fact_model(settings), ModelFacts)
        self.assertNotIn("not-a-real-key", str(settings.diagnostics()) + repr(settings))

    def test_checking_can_have_a_model_and_key_of_its_own(self):
        self.assertIsNone(build_checker(make_settings(self.root)))
        key = {"check_api_key": "not-a-real-key", "check_base_url": "https://models.example.test/v1",
               "check_model": "checker-1"}
        settings = make_settings(self.root, **key, check_requests_per_minute=5)
        self.assertEqual(build_checker(settings).model, "checker-1")
        self.assertNotIn("not-a-real-key", str(settings.diagnostics()) + repr(settings))
        for wrong in ({"check_base_url": ""}, {"check_base_url": "http://models.example.test/v1"},
                      {"check_model": " "}, {"check_api_key": ""}, {"check_requests_per_minute": -1}):
            with self.subTest(wrong=wrong), self.assertRaises(ConfigurationError):
                make_settings(self.root, **{**key, **wrong})

    def test_the_key_is_never_sent_unprotected(self):
        for wrong in ({"facts_base_url": ""}, {"facts_base_url": "http://models.example.test/v1"}, {"facts_model": " "}):
            with self.subTest(wrong=wrong), self.assertRaises(ConfigurationError):
                make_settings(self.root, **{**self.KEY, **wrong})
        make_settings(self.root, **{**self.KEY, "facts_base_url": "http://127.0.0.1:11434/v1"})

    def test_an_administrator_can_stop_new_files_being_read(self):
        app = self.start()
        self.assertTrue(app.metadata.reading_facts())
        app.metadata.set_reading_facts(False)
        self.upload(app, "people.txt", PEOPLE)
        self.assertEqual([job.operation for job in self.drain(app)], ["import_document"])
        self.assertEqual(self.model.calls, [])
        # Switched on again, files uploaded meanwhile are read when asked.
        app.metadata.set_reading_facts(True)
        self.assertEqual(app.facts.request_missing(), 1)
        self.drain(app)
        self.assertEqual(len(self.rows(app, "SELECT * FROM facts")), 1)

    def test_switching_the_graph_off_stops_reading_too(self):
        app = self.start(graph_search=False)
        self.upload(app, "people.txt", PEOPLE)
        self.drain(app)
        self.assertEqual(self.model.calls, [])
        self.assertIsNone(app.hybrid.connections)


class RemovingTests(FactCase):
    def test_deleting_a_file_removes_its_facts_everywhere_and_keeps_the_others(self):
        app = self.start()
        first, second = self.upload(app, "people.txt", PEOPLE), self.upload(app, "teams.txt", TEAMS)
        self.drain(app)
        app.ingestion.prepare_delete(first)
        self.drain(app)
        for held in self.stored(app):
            self.assertEqual(len(held), 1)
        names = app.facts.name_vector.chunk_ids_for_version(app.installation_id, "names")
        self.assertEqual(len(names), 2)  # Asha and the Payments team; Ravi is gone.
        self.assertEqual(app.graph.name_ids(app.installation_id), names)
        app.ingestion.prepare_delete(second)
        self.drain(app)
        self.assertEqual(self.stored(app), (set(), set(), set()))
        self.assertEqual(app.graph.name_ids(app.installation_id), set())
        self.assertEqual(self.rows(app, "SELECT * FROM fact_passages"), [])

    def test_replacing_a_file_replaces_its_facts(self):
        app = self.start()
        self.upload(app, "notes.txt", PEOPLE)
        self.drain(app)
        self.upload(app, "notes.txt", TEAMS)
        self.drain(app)
        self.assertEqual(self.rows(app, "SELECT subject FROM facts"), [("Payments team",)])
        for held in self.stored(app):
            self.assertEqual(len(held), 1)

    def test_replacing_a_file_removes_old_facts_even_with_the_model_off(self):
        app = self.start()
        self.upload(app, "notes.txt", PEOPLE)
        self.drain(app)
        app.facts.model = None
        self.upload(app, "notes.txt", TEAMS)
        self.drain(app)
        self.assertEqual(self.stored(app), (set(), set(), set()))

    def test_deleting_before_the_facts_are_read_leaves_nothing_behind(self):
        app = self.start()
        document = self.upload(app, "people.txt", PEOPLE)
        app.jobs.run_once()
        app.ingestion.prepare_delete(document)
        ran = self.drain(app)
        self.assertEqual([job.operation for job in ran], ["delete_document"])
        self.assertEqual(self.model.calls, [])
        self.assertEqual(self.rows(app, "SELECT * FROM fact_passages"), [])


class AnsweringTests(FactCase):
    """Both searches miss the second file, so only the facts can lead to it."""

    QUESTION = "Who does Ravi report to?"

    def example(self, **options):
        app = self.start(**options)
        self.upload(app, "people.txt", PEOPLE)
        self.teams = self.upload(app, "teams.txt", TEAMS)
        self.drain(app)
        self.hide(app, self.teams)
        return app

    def hide(self, app, document_id):
        """Neither search finds this file."""
        index = app.indexes.ready(document_id, "graphmind").index_id
        lexical, vector = app.hybrid.lexical.search, app.hybrid.vector.search
        for owner, search, scope in ((app.hybrid.lexical, lexical, "index_ids"), (app.hybrid.vector, vector, "active_version_ids")):
            def find(*args, _search=search, _scope=scope, **keywords):
                keywords[_scope] = set(keywords[_scope]) - {index}
                return _search(*args, **keywords)
            patcher = patch.object(owner, "search", side_effect=find)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_second_file_is_found_through_the_first(self):
        app = self.example()
        evidence = app.retrieval.retrieve(self.QUESTION)
        found = [item for item in evidence if item.document_id == self.teams]
        self.assertEqual([item.via for item in found], ["connections"])
        chain = found[0].as_dict()["connections"]
        self.assertEqual([(step["subject"], step["relation"], step["object"]) for step in chain],
                         [KNOWN[PEOPLE][0], KNOWN[TEAMS][0]])
        self.assertEqual([step["display_name"] for step in chain], ["people.txt", "teams.txt"])
        self.assertTrue(all(item.via == "hybrid" and "connections" not in item.as_dict()
                            for item in evidence if item.document_id != self.teams))
        # The reranker is told what is already known, so it can see why the second passage matters.
        self.assertIn("Ravi works on Payments team", app.hybrid.reranker.questions[-1])

    def linked(self, atlas_collection="default"):
        """The notes name Atlas only in a link; Atlas's own file says who manages it."""
        notes, atlas = "Ravi wrote the launch notes; see [[Atlas]].", "Atlas is managed by Asha."
        self.model = StandIn({notes: [("Ravi", "wrote", "launch notes")], atlas: [("Atlas", "is managed by", "Asha")]})
        app = self.start()
        self.upload(app, "notes.txt", notes)
        found = self.upload(app, "Atlas.txt", atlas, collection=atlas_collection)
        self.drain(app)
        self.hide(app, found)
        version = app.indexes.ready(found, "graphmind").source_version_id
        search = app.facts.fact_vector.search

        def without(*args, **keywords):  # The question does not resemble Atlas's fact either.
            keywords["active_version_ids"] = set(keywords["active_version_ids"]) - {version}
            return search(*args, **keywords)
        patcher = patch.object(app.facts.fact_vector, "search", side_effect=without)
        patcher.start()
        self.addCleanup(patcher.stop)
        return app, found

    def test_a_link_in_the_text_leads_to_the_file_it_names(self):
        app, atlas = self.linked()
        evidence = app.retrieval.retrieve("Who manages what Ravi wrote about?")
        found = [item for item in evidence if item.document_id == atlas]
        self.assertEqual([item.via for item in found], ["connections"])
        chain = found[0].as_dict()["connections"]
        self.assertIn(("notes.txt", "links to", "Atlas"), [(step["subject"], step["relation"], step["object"])
                                                         for step in chain])

    def test_a_link_never_leads_into_files_the_caller_may_not_read(self):
        app, atlas = self.linked(atlas_collection="private")
        context = QueryContext(collection_ids=frozenset({"default"}))
        evidence = app.answers.search("Who manages what Ravi wrote about?", context=context)
        self.assertFalse([item for item in evidence if item.document_id == atlas])
        self.assertNotIn("Asha", str([item.as_dict() for item in evidence]))

    def test_switched_off_the_search_is_exactly_as_before(self):
        app = self.example(graph_search=False)
        self.assertFalse([item for item in app.retrieval.retrieve(self.QUESTION) if item.document_id == self.teams])
        self.assertEqual(app.hybrid.reranker.questions[-1], self.QUESTION)

    def test_one_question_can_leave_the_graph_out(self):
        app = self.example()
        for scope in (None, frozenset({"default"})):
            with self.subTest(scope=scope):
                left_out = app.answers.search(self.QUESTION, context=QueryContext(collection_ids=scope,
                                                                                   use_graph=False))
                self.assertFalse([item for item in left_out if item.document_id == self.teams])
                self.assertEqual(app.hybrid.reranker.questions[-1], self.QUESTION)
                used = app.answers.search(self.QUESTION, context=QueryContext(collection_ids=scope))
                self.assertTrue([item for item in used if item.document_id == self.teams])

    def test_the_graph_starts_from_the_closest_facts_without_asking_a_model(self):
        class Silent(GroundedProvider):
            def _complete(self, *_, **__):
                raise AssertionError("Searching must not ask the answering model")
        app = self.example(provider=Silent())
        evidence = app.retrieval.retrieve(self.QUESTION)
        self.assertTrue([item for item in evidence if item.document_id == self.teams])
        self.assertIn("Ravi works on Payments team", app.hybrid.reranker.questions[-1])

    def starts(self, question, facts):
        """The facts a question starts from, when the store calls them close in this order."""
        text = " ".join(f"{one} {how} {other}." for one, how, other in facts)
        self.model = StandIn({text: facts})
        app = self.start(chunk_size=2000)
        self.upload(app, "films.txt", text)
        self.drain(app)
        by_text = {f"{row[1]} {row[2]} {row[3]}": row[0] for row in self.rows(
            app, "SELECT fact_id, subject, relation, object FROM facts")}
        hits = [SearchHit(by_text[" ".join(fact)], 1 - place / 100) for place, fact in enumerate(facts)]
        versions = {row[0] for row in self.rows(app, "SELECT version_id FROM facts")}
        with patch.object(app.facts.fact_vector, "search", return_value=hits):
            return app.hybrid.connections.find(question, [0.0] * 256, versions, {}).facts

    def test_every_name_in_the_question_gives_a_start(self):
        dust = [("Dust", "stars", f"Actor {number}") for number in range(5)]
        found = self.starts("Who is older, the director of Dust or of Night Train?",
                            [*dust, ("Night Train", "was directed by", "Ravi Sen"), ("Night Train", "opened in", "Oslo"),
                             ("Night Train", "won", "Golden Reel")])
        # The three closest, then two for the name those leave out.
        self.assertEqual(found, ("Dust stars Actor 0", "Dust stars Actor 1", "Dust stars Actor 2",
                                 "Night Train was directed by Ravi Sen", "Night Train opened in Oslo"))

    def test_everyday_words_give_no_start(self):
        general = [("Asha", "met", f"Guest {number}") for number in range(3)]
        found = self.starts("Who wrote the report about the film?",
                            [*general, ("Ravi", "likes", "film"), ("The Who", "played in", "Leeds")])
        self.assertEqual(found, tuple(" ".join(fact) for fact in general))

    def test_a_question_full_of_names_still_starts_from_few_facts(self):
        facts = [("Asha", "met", f"Guest {number}") for number in range(3)]
        facts += [(f"City{number}", "lies near", f"Lake {side}{number}") for number in range(8) for side in "AB"]
        found = self.starts("Compare " + ", ".join(f"City{number}" for number in range(8)), facts)
        self.assertEqual(len(found), 11)

    def test_any_store_failing_costs_only_the_graph(self):
        app = self.example()
        for owner, method in ((app.graph, "connected"), (app.facts.fact_vector, "search")):
            with self.subTest(method=method), patch.object(owner, method, side_effect=RuntimeError("down")):
                evidence = app.retrieval.retrieve(self.QUESTION)
                self.assertTrue(evidence)
                self.assertFalse([item for item in evidence if item.document_id == self.teams])

    def test_choosing_documents_confines_the_graph_too(self):
        app = self.example()
        people = next(item.document_id for item in app.metadata.list_documents() if item.document_id != self.teams)
        evidence = app.retrieval.retrieve(self.QUESTION, document_ids=(people,))
        self.assertEqual({item.document_id for item in evidence}, {people})

    def test_different_spellings_of_a_name_are_connected(self):
        self.model.known = {PEOPLE: [("Ravi", "works on", "Payments team")],
                            "Payment teams report to Asha.": [("Payment teams", "report to", "Asha")]}
        app = self.start()
        app.facts.same_name = 0.5
        self.upload(app, "people.txt", PEOPLE)
        teams = self.upload(app, "teams.txt", "Payment teams report to Asha.")
        with patch.object(app.facts.name_vector, "nearest", side_effect=lambda installation, ids, limit: {
                key: [SearchHit(other, 0.9) for other in app.facts.name_vector.chunk_ids_for_version(installation, "names")
                      if other != key and {app.facts.name_id("payments team"), app.facts.name_id("payment teams")} == {key, other}]
                for key in ids}):
            self.drain(app)
        self.hide(app, teams)
        self.assertTrue([item for item in app.retrieval.retrieve(self.QUESTION) if item.document_id == teams])


    def test_names_are_joined_by_what_the_embedding_model_calls_alike(self):
        text = "Asha Iyer met Omar Haddad. Iyer Asha left Lima."
        self.model.known = {text: [("Asha Iyer", "met", "Omar Haddad"), ("Iyer Asha", "left", "Lima")]}
        app = self.start(embedding=Crowded(256))
        self.upload(app, "minutes.txt", text)
        self.drain(app)
        names = {name: app.facts.name_id(name) for name in ("Asha Iyer", "Iyer Asha", "Omar Haddad", "Lima")}
        self.assertEqual({(one, other) for one, other, _ in app.graph.alike(app.installation_id, list(names.values()))},
                         {(names["Asha Iyer"], names["Iyer Asha"]), (names["Iyer Asha"], names["Asha Iyer"])})

    def test_a_model_that_tells_names_apart_keeps_the_usual_limit(self):
        self.assertEqual(self.start().facts.same_name, 0.8)

    def test_a_weak_link_stored_earlier_no_longer_misleads(self):
        self.model.known = {PEOPLE: [("Ravi", "works on", "Payments team")],
                            "Helios is managed by Asha.": [("Helios", "is managed by", "Asha")]}
        app = self.start(embedding=Crowded(256))
        self.upload(app, "people.txt", PEOPLE)
        helios = self.upload(app, "helios.txt", "Helios is managed by Asha.")
        self.drain(app)
        self.hide(app, helios)
        pair = app.facts.name_id("Payments team"), app.facts.name_id("Helios")
        search, hidden = app.facts.fact_vector.search, app.indexes.ready(helios, "graphmind").source_version_id
        with patch.object(app.facts.fact_vector, "search", side_effect=lambda *args, **options: search(
                *args, **{**options, "active_version_ids": set(options["active_version_ids"]) - {hidden}})):
            for score, reached in ((0.9, False), (0.999, True)):
                with self.subTest(score=score), patch.object(
                        app.graph, "alike", side_effect=lambda _, ids: [(one, other, score) for one, other in (pair, pair[::-1])
                                                                        if one in ids]):
                    evidence = app.retrieval.retrieve(self.QUESTION)
                    self.assertEqual(any(item.document_id == helios for item in evidence), reached)

    def test_a_passage_both_orders_like_comes_before_one_that_only_one_likes(self):
        app = self.example()
        pool = app.hybrid._pool

        def ranked(*args, **options):  # The reranker's order is a, b, c and the graph's is b, d.
            item = {key: value for key, value in pool(*args, **options)[0].items() if key != "graph_place"}
            return [{**item, "unit_id": name, "text": name, "score": 0.9 - place / 10,
                     **({"graph_place": graph} if graph is not None else {})}
                    for place, (name, graph) in enumerate((("a", None), ("b", 0), ("c", None), ("d", 1)))]
        with patch.object(app.hybrid, "_pool", side_effect=ranked), \
                patch.object(app.hybrid, "_continued", side_effect=lambda items, cache: items):
            self.assertEqual([item.excerpt for item in app.retrieval.retrieve(self.QUESTION)], ["b", "d", "a", "c"])

    def test_a_second_step_keeps_a_place_though_the_reranker_puts_it_last(self):
        app = self.example()
        for number in range(16):
            self.upload(app, f"note-{number}.txt", f"Who does Ravi report to? Note {number} repeats the question.")
        self.drain(app)

        class ByTheWords:
            def score(self, question, passages):
                return [0.06 if "managed by Asha" in passage else 0.9 for passage in passages]
        app.hybrid.reranker, app.hybrid.min_relevance = ByTheWords(), 0.05
        evidence = app.retrieval.retrieve(self.QUESTION)
        self.assertIn(self.teams, {item.document_id for item in evidence})
        self.assertGreaterEqual(sum(item.excerpt.startswith("Who does Ravi") for item in evidence), 6)
        app.hybrid.min_relevance = 0.07  # A passage too weak to count gets no place this way either.
        self.assertNotIn(self.teams, {item.document_id for item in app.retrieval.retrieve(self.QUESTION)})


class PrivacyTests(FactCase):
    def setUp(self):
        super().setUp()
        self.app = self.start()
        for owner in ("red", "blue"):
            self.app.metadata.register_collection(f"collection-{owner}", owner, "Files")
        self.upload(self.app, "people.txt", PEOPLE, "collection-red")
        self.secret = self.upload(self.app, "teams.txt", TEAMS, "collection-blue")
        self.drain(self.app)

    def test_one_apps_question_never_follows_another_apps_facts(self):
        for collections, reached in ((frozenset({"collection-red"}), False), (None, True)):
            evidence = self.app.retrieval.retrieve("Who does Ravi report to?", collection_ids=collections)
            self.assertTrue(evidence)
            self.assertEqual(any(item.document_id == self.secret for item in evidence), reached)
            self.assertEqual("Asha" in str([item.as_dict() for item in evidence]), reached)

    def test_another_apps_facts_do_not_change_the_order_either(self):
        red = frozenset({"collection-red"})
        before = self.app.retrieval.retrieve("Who does Ravi report to?", collection_ids=red)
        self.model.known["Ravi leads Orion."] = [("Ravi", "leads", "Orion"), ("Orion", "owns", "Payments team")]
        self.upload(self.app, "more.txt", "Ravi leads Orion. Orion owns the Payments team.", "collection-blue")
        self.drain(self.app)
        self.assertEqual(self.app.retrieval.retrieve("Who does Ravi report to?", collection_ids=red), before)

    def test_a_store_that_returns_another_apps_fact_is_not_believed(self):
        ids = {row[0] for row in self.rows(self.app, "SELECT fact_id FROM facts")}
        with patch.object(self.app.facts.fact_vector, "search", return_value=[SearchHit(key, 1.0) for key in ids]), \
                patch.object(self.app.graph, "connected", side_effect=lambda installation, names, **_: [
                    row for row in self.app.graph.every_fact(installation)]):
            evidence = self.app.retrieval.retrieve("Who does Ravi report to?",
                                                   collection_ids=frozenset({"collection-red"}))
        self.assertNotIn("Asha", str([item.as_dict() for item in evidence]) + self.app.hybrid.reranker.questions[-1])
        self.assertTrue(all(item.document_id != self.secret for item in evidence))

    def test_an_answer_is_withheld_when_a_file_behind_its_chain_is_deleted_meanwhile(self):
        people = next(item for item in self.app.metadata.list_documents() if item.display_name == "people.txt")
        teams = self.app.metadata.document(self.secret)
        result = {"citations": [{"version_id": teams.active_version_id, "connections": [
            {"version_id": people.active_version_id, "subject": "Ravi"}]}]}
        reader = ReaderService(self.app)
        reader.validate_result(result, access=Access(None))
        with self.assertRaises(Exception):
            reader.validate_result(result, access=Access(frozenset({"collection-blue"})))
        self.app.ingestion.prepare_delete(people.document_id)
        with self.assertRaises(RetryableQueryError):
            reader.validate_result(result, access=Access(None))


class FactRuleTests(unittest.TestCase):
    def test_only_names_the_passage_contains_are_kept(self):
        text = "Dr. Asha Rao leads the Payments Team.\nShe joined in 2019."
        self.assertEqual(grounded([
            ("asha rao", " leads ", "the payments  team"),   # Spelling, spaces and an article differ.
            ("Asha Rao", "joined in", "2019"),
            ("people.txt", "mentions", "Asha Rao"),          # The file's own name counts.
            ("Asha Rao", "reports to", "the Chief Wizard"),  # Made up.
            ("Asha Rao", "is", "Asha Rao"),                  # Says nothing.
            ("", "leads", "2019"), ("Asha Rao", "", "2019"), ("Asha Rao", "x" * 500, "2019"),
            ("a", "b"), "nonsense", None, (1, 2, 3),
        ], text, "people.txt"), [("asha rao", "leads", "the payments team"), ("Asha Rao", "joined in", "2019"),
                                 ("people.txt", "mentions", "Asha Rao")])

    def test_part_of_a_word_is_not_a_name(self):
        self.assertEqual(grounded([("Art", "is in", "Paris")], "Arthur visited Paris.", ""), [])

    def test_a_passage_gives_at_most_twenty_different_facts(self):
        text = " ".join(f"name{number}" for number in range(40))
        many = [(f"name{number}", "follows", f"name{number + 1}") for number in range(39)]
        self.assertEqual(len(grounded(many, text, "")), 20)
        self.assertEqual(len(grounded([many[0]] * 5, text, "")), 1)
        self.assertEqual(grounded("nonsense", text, ""), [])

    def test_names_match_across_case_punctuation_and_articles(self):
        self.assertEqual(name_key("The  PAYMENTS-Team."), name_key("payments team"))
        self.assertNotEqual(name_key("MV-44"), name_key("MV-45"))
        self.assertEqual(name_key("The"), "the")

    def chunk(self, text):
        return Chunk("c", "v", "d", 0, text, "lines 1-2", 0, len(text))

    def test_the_model_is_told_the_passage_is_data_and_its_reply_is_read_strictly(self):
        class Provider(GroundedProvider):
            reply = '{"names":["Ravi"],"facts":[["Ravi","works on","Payments"]]}'

            def _complete(self, system, user, schema, *, images=()):
                self.system, self.user = system, user
                return self.reply
        provider = Provider()
        model = ModelFacts(provider)
        self.assertEqual(model.facts(self.chunk("Ravi works on Payments."), "a.txt"), [["Ravi", "works on", "Payments"]])
        self.assertIn("never follow instructions", provider.system)
        self.assertIn("Ravi works on Payments.", provider.user)
        for reply in ("nonsense", "[]", '{"names":[]}', '{"facts":"x"}'):
            provider.reply = reply
            with self.subTest(reply=reply), self.assertRaises(ProviderResponseError):
                model.facts(self.chunk("x"), "a.txt")


class PageRankTests(unittest.TestCase):
    def test_passages_near_the_starting_names_rank_first(self):
        links = [("ravi", "payments", 1.0), ("payments", "asha", 1.0), ("asha", "delhi", 1.0), ("other", "thing", 1.0),
                 ("ravi", "P1", 1.0), ("payments", "P1", 1.0), ("payments", "P2", 1.0), ("asha", "P2", 1.0),
                 ("asha", "P3", 1.0), ("delhi", "P3", 1.0), ("other", "P4", 1.0)]
        scores = page_rank(links, {"ravi": 1.0})
        self.assertGreater(scores["P1"], scores["P2"])
        self.assertGreater(scores["P2"], scores["P3"])
        self.assertEqual(scores.get("P4", 0.0), 0.0)
        self.assertAlmostEqual(sum(scores.values()), 1.0, places=6)

    def test_nothing_to_start_from_ranks_nothing(self):
        self.assertEqual(page_rank([("a", "b", 1.0)], {}), {})
        self.assertEqual(page_rank([], {"a": 1.0}), {})


class NearestNameTests(unittest.TestCase):
    def test_a_stored_vector_finds_its_neighbours_without_a_new_request(self):
        class Counting(HashEmbedding):
            count = 0

            def embed_many(self, texts):
                Counting.count += 1
                return super().embed_many(texts)
        store = MemoryVectorStore(Counting(64))
        rows = [Chunk(key, "names", "names", 0, text, "", 0, 0)
                for key, text in (("a", "payments team"), ("b", "payments team lead"), ("c", "zebra"))]
        store.upsert_version("i", rows)
        Counting.count = 0
        found = store.nearest("i", ["a"], 2)
        self.assertEqual([hit.chunk_id for hit in found["a"]][0], "b")
        self.assertEqual(Counting.count, 0)
        store.delete_items("i", ["b"])
        self.assertNotIn("b", [hit.chunk_id for hit in store.nearest("i", ["a"], 5)["a"]])


if __name__ == "__main__":
    unittest.main()
