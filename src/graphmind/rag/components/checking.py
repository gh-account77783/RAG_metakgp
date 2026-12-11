"""Label each answer sentence by comparing it with the passages it cites."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
import re

from ...errors import GraphMindError
from .contracts import AnswerSentence, Evidence, Support

_NUMBER = re.compile(r"(?<![A-Za-z\d])\d+(?:[.,]\d+)*")
_QUOTE = re.compile("[\"“]([^\"“”]{12,400})[\"”]")
_WORDS = {word: str(value) for names in (
    ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
     "eleven", "twelve"),
    ("", "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"),
) for value, word in enumerate(names) if word}


def _digits(text: str) -> set[str]:
    """Numbers as written in figures, so that 1,050.00 and 1050 are the same."""
    return {re.sub(r"\.00$", "", re.sub(r",(?=\d{3}\b)", "", value)) for value in _NUMBER.findall(text)}


def _numbers(text: str) -> set[str]:
    return _digits(text) | {_WORDS[word] for word in re.findall(r"[a-z]+", text.casefold()) if word in _WORDS}


def _plain(text: str) -> str:
    return re.sub(r"\W+", " ", text.casefold()).strip()


def clearly_unsupported(claim: str, sources: str) -> bool:
    """Facts ordinary code can settle: a number or quotation the sources do not contain."""
    if _digits(claim) - _numbers(sources):
        return True
    available = _plain(sources)
    return any(_plain(quote) not in available for quote in _QUOTE.findall(claim))


def check_sentences(
    sentences: Sequence[AnswerSentence],
    evidence: Sequence[Evidence],
    judge: Callable[[Sequence[tuple[str, Sequence[str]]]], list[bool]] | None,
    question: str = "",
) -> tuple[tuple[AnswerSentence, ...], str]:
    """Return labelled sentences and whether the check was complete.

    Nothing is ever labelled supported by default. If the judging model fails,
    its sentences stay unchecked and the caller is told the check is incomplete.
    A number from the question, such as the asker's age, is left to the judge.
    """
    passages = {item.citation_id: "\n".join(filter(None, (
        f"{item.source_title or item.display_name} ({item.display_name}, {item.locator})", item.excerpt)))
        for item in evidence}
    labelled = list(sentences)
    pending: list[int] = []
    for index, sentence in enumerate(sentences):
        sources = [passages[value] for value in sentence.citation_ids if value in passages]
        if not sources or clearly_unsupported(sentence.text, "\n".join([*sources, question])):
            labelled[index] = replace(sentence, support=Support.UNSUPPORTED)
        else:
            pending.append(index)
    if not pending:
        return tuple(labelled), "complete"
    if judge is None:
        return tuple(labelled), "off"
    try:
        verdicts = judge([(sentences[index].text, [passages[value] for value in sentences[index].citation_ids])
                          for index in pending])
    except GraphMindError:
        return tuple(labelled), "unavailable"
    for index, supported in zip(pending, verdicts, strict=True):
        labelled[index] = replace(sentences[index],
                                  support=Support.SUPPORTED if supported else Support.UNSUPPORTED)
    return tuple(labelled), "complete"
