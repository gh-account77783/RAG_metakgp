"""When the passages are not enough, the answering model may name what is missing, and it is looked for once more."""
import json
import unittest
from types import SimpleNamespace

from graphmind.rag.components.contracts import Evidence, Outcome, QueryContext
from graphmind.errors import ManifestUnavailableError, ProviderResponseError
from graphmind.rag.components.pipeline import AnswerService
from tests.unit.test_sentence_checking import ScriptedProvider, answer_reply


def passage(name, text, score=1.0):
    return Evidence(name, "doc", "v", "Films.md", "line 1", text, "hybrid", score)


FILM = passage("film", "The film Dust was directed by Asha Rao.")
PERSON = passage("person", "Asha Rao was born in Porto.")
QUESTION = "Where was the director of Dust born?"


def missing(*searches):
    return {"outcome": "insufficient_evidence", "sentences": [], "searches": list(searches)}


class Library:
    """Finds the person only when asked by name."""

    def __init__(self, found=None):
        self.asked, self.found = [], found or {QUESTION: [FILM], "Asha Rao birthplace": [FILM, PERSON]}

    def retrieve_scoped(self, question, context):
        self.asked.append((question, context))
        found = self.found.get(question, [])
        if isinstance(found, Exception):
            raise found
        return found


class SecondLookTests(unittest.TestCase):
    def ask(self, *replies, library=None, context=QueryContext()):
        self.provider, self.library = ScriptedProvider(*replies), library or Library()
        self.readable = []
        sources = SimpleNamespace(assert_current=lambda ids: list(ids),
                                  assert_readable=lambda ids, collections: self.readable.append((set(ids), collections)))
        service = AnswerService(None, self.library, self.provider, sources=sources, check_answers=False)
        return service.query_with_evidence(QUESTION, context=context)

    def test_a_missing_passage_is_looked_for_by_the_name_the_first_ones_gave(self):
        result, evidence = self.ask(missing("Asha Rao birthplace"), answer_reply(("She was born in Porto.", ["E1", "E2"])))
        self.assertEqual((result.outcome, result.answer), (Outcome.ANSWER, "She was born in Porto."))
        self.assertEqual({item.citation_id for item in result.citations}, {"film", "person"})
        self.assertEqual([item.citation_id for item in evidence], ["film", "person"])  # Each passage once.
        self.assertEqual(result.verification["provider_calls"], 2)
        self.assertEqual(result.verification["evidence_count"], 2)

    def test_the_second_look_stays_inside_what_the_caller_may_read(self):
        context = QueryContext(collection_ids=frozenset({"mine"}), use_graph=False)
        self.ask(missing("Asha Rao birthplace"), missing(), context=context)
        self.assertEqual([asked for asked, _ in self.library.asked], [QUESTION, "Asha Rao birthplace"])
        for _, used in self.library.asked:
            self.assertEqual((used.collection_ids, used.use_graph), (frozenset({"mine"}), False))
        self.assertEqual([collections for _, collections in self.readable], [frozenset({"mine"})] * 2)

    def test_an_answer_never_searches_again(self):
        self.ask({**answer_reply(("Asha Rao directed it.", ["E1"])), "searches": ["Asha Rao birthplace"]})
        self.assertEqual(len(self.library.asked), 1)

    def test_nothing_named_or_nothing_new_costs_no_second_answer(self):
        for searches in ([], [QUESTION], ["  "], ["Something not in any file"], ["x" * 5000]):
            with self.subTest(searches=searches):
                result, _ = self.ask(missing(*searches))
                self.assertEqual(result.outcome, Outcome.INSUFFICIENT_EVIDENCE)
                self.assertEqual(result.verification["provider_calls"], 1)

    def test_it_stops_looking_after_a_while(self):
        library = Library({QUESTION: [FILM], **{f"s{n}": [passage(f"p{n}", f"Text {n}")] for n in range(9)}})
        result, evidence = self.ask(*(missing(f"s{n}") for n in range(9)), library=library)
        self.assertEqual(result.outcome, Outcome.INSUFFICIENT_EVIDENCE)
        self.assertLessEqual(result.verification["provider_calls"], 3)

    def test_a_search_that_fails_is_not_hidden(self):
        library = Library({QUESTION: [FILM], "Asha Rao birthplace": ManifestUnavailableError("stores differ")})
        result, _ = self.ask(missing("Asha Rao birthplace"), library=library)
        self.assertEqual((result.outcome, result.verification["error_code"]),
                         (Outcome.ERROR, ManifestUnavailableError("x").code))

    def test_the_reply_is_read_strictly(self):
        self.assertEqual(ScriptedProvider(missing("one", " two ", "one", "three", "four")).answer(QUESTION, [FILM]).searches,
                         ("one", "two", "three"))
        self.assertEqual(ScriptedProvider({"outcome": "insufficient_evidence", "sentences": []})
                         .answer(QUESTION, [FILM]).searches, ())
        for wrong in ("one", [1], None):
            with self.subTest(wrong=wrong), self.assertRaises(ProviderResponseError):
                ScriptedProvider({**missing(), "searches": wrong}).answer(QUESTION, [FILM])

    def test_the_model_is_told_how_to_ask(self):
        provider = ScriptedProvider(missing())
        provider.answer(QUESTION, [FILM])
        self.assertIn("searches", provider.prompts[0][0])


if __name__ == "__main__":
    unittest.main()
