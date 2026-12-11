"""What an administrator can see about an installation. Never a key, a question or document text."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .errors import GraphMindError
from .http_client import HttpClientError
from .rag.components.contracts import Chunk, Evidence

HERE = "this computer"
SAMPLE = "Asha Rao manages the harbour office in Leeds."


def models_in_use(settings: Settings) -> list[dict[str, str]]:
    """Which model does each job, and whose computer it runs on."""
    def entry(use: str, provider: str, model: str, address: str) -> dict[str, str]:
        host = urlparse(address).hostname or ""
        where = {"bedrock": f"Amazon Bedrock, {settings.bedrock_region}", "local": HERE,
                 "nvidia": "integrate.api.nvidia.com"}.get(provider, host)
        return {"use": use, "model": model, "where": HERE if where in {"127.0.0.1", "localhost", "::1"} else where}

    found = []
    if settings.answer_provider != "extractive":
        found.append(entry("answers", settings.answer_provider, settings.answer_model,
                           {"openai": settings.openai_base_url}.get(settings.answer_provider, settings.ollama_base_url)))
    if "graphmind" in settings.enabled_engines and settings.embedding_provider != "hash":
        own = settings.embedding_provider == "ollama" or settings.embedding_api_key
        found.append(entry("search", settings.embedding_provider, settings.embedding_model,
                           settings.embedding_base_url if own else settings.openai_base_url))
    if settings.retrieval_profile == "hybrid" and settings.reranker_provider != "none":
        local = settings.reranker_provider == "local"
        found.append(entry("ranking", settings.reranker_provider,
                           "bge-reranker-v2-m3" if local else settings.reranker_model, settings.reranker_base_url))
    if settings.graph_search and settings.facts_provider == "ollama":
        found.append(entry("facts", "ollama", settings.answer_model, settings.ollama_base_url))
    elif settings.graph_search and settings.facts_api_key:
        found.append(entry("facts", "openai", settings.facts_model, settings.facts_base_url))
    return found


def check_models(app: Any) -> list[dict[str, Any]]:
    """Ask each model one small question, so that a wrong key, name or address shows at once."""
    def ranking() -> None:
        # Its usual method hides a failure, because a question can be answered without it.
        getattr(app.hybrid.reranker, "ask", app.hybrid.reranker.score)("Who manages it?", [SAMPLE, "Something else."])

    tests = {
        "answers": lambda: app.answers.provider.answer("Who manages the harbour office?", [
            Evidence("c1", "check", "check", "check.txt", "line 1", SAMPLE, "check", 1.0)]),
        "search": lambda: app.embedding.embed(SAMPLE),
        "ranking": ranking,
        "facts": lambda: app.facts.model.facts(Chunk("check", "check", "check", 0, SAMPLE, "line 1", 0, 0), "check.txt"),
    }
    results = []
    for entry in models_in_use(app.settings):
        problem = ""
        try:
            tests[entry["use"]]()
        except (GraphMindError, HttpClientError) as exc:
            cause = exc.__cause__ if isinstance(exc.__cause__, HttpClientError) else ""
            problem = f"{exc}" + (f": {cause}" if cause and str(cause) not in str(exc) else "")
        except (KeyError, TypeError, ValueError, ArithmeticError):
            problem = "It answered in a form that is not understood"
        results.append({**entry, "works": not problem, "problem": problem})
    return results
