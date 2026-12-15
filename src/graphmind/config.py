"""Validated, side-effect-free configuration loading."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from .errors import ConfigurationError
from .private_paths import mkdir_private


_ENV_KEYS = {
    "GRAPHMIND_DATA_DIR": "data_dir",
    "GRAPHMIND_ALLOWED_IMPORT_ROOTS": "allowed_import_roots",
    "GRAPHMIND_COLLECTION_ID": "collection_id",
    "GRAPHMIND_COLLECTION_NAME": "collection_name",
    "GRAPHMIND_MAX_FILE_BYTES": "max_file_bytes",
    "GRAPHMIND_MIN_FREE_DISK_BYTES": "min_free_disk_bytes",
    "GRAPHMIND_CHUNK_SIZE": "chunk_size",
    "GRAPHMIND_CHUNK_OVERLAP": "chunk_overlap",
    "GRAPHMIND_EMBEDDING_PROVIDER": "embedding_provider",
    "GRAPHMIND_EMBEDDING_MODEL": "embedding_model",
    "GRAPHMIND_EMBEDDING_MODEL_ID": "embedding_model_id",
    "GRAPHMIND_EMBEDDING_REVISION": "embedding_revision",
    "GRAPHMIND_EMBEDDING_PRECISION": "embedding_precision",
    "GRAPHMIND_EMBEDDING_BASE_URL": "embedding_base_url",
    "GRAPHMIND_EMBEDDING_API_KEY": "embedding_api_key",
    "GRAPHMIND_EMBEDDING_DIMENSION": "embedding_dimension",
    "GRAPHMIND_EMBEDDING_TIMEOUT_SECONDS": "embedding_timeout_seconds",
    "GRAPHMIND_EMBEDDING_BATCH_SIZE": "embedding_batch_size",
    "GRAPHMIND_JOB_LEASE_SECONDS": "job_lease_seconds",
    "GRAPHMIND_MAX_QUEUED_JOBS": "max_queued_jobs",
    "GRAPHMIND_MAX_EXTRACTED_CHARS": "max_extracted_chars",
    "GRAPHMIND_MAX_ARCHIVE_ENTRIES": "max_archive_entries",
    "GRAPHMIND_MAX_ARCHIVE_UNCOMPRESSED_BYTES": "max_archive_uncompressed_bytes",
    "GRAPHMIND_MAX_PDF_PAGES": "max_pdf_pages",
    "GRAPHMIND_PARSER_TIMEOUT_SECONDS": "parser_timeout_seconds",
    "GRAPHMIND_CSV_DELIMITER": "csv_delimiter",
    "NEO4J_URI": "neo4j_uri",
    "NEO4J_USERNAME": "neo4j_username",
    "NEO4J_PASSWORD": "neo4j_password",
    "NEO4J_DATABASE": "neo4j_database",
    "OLLAMA_BASE_URL": "ollama_base_url",
    "OLLAMA_API_KEY": "ollama_api_key",
    "ollama_api_key": "ollama_api_key",
    "GRAPHMIND_ANSWER_MODEL": "answer_model",
    "GRAPHMIND_ANSWER_PROVIDER": "answer_provider",
    "GRAPHMIND_ANSWER_MODE": "answer_mode",
    "GRAPHMIND_ANSWER_TIMEOUT_SECONDS": "answer_timeout_seconds",
    "GRAPHMIND_ANSWER_MAX_RETRIES": "answer_max_retries",
    "GRAPHMIND_ANSWER_MAX_CONTEXT_CHARS": "answer_max_context_chars",
    "GRAPHMIND_ANSWER_MAX_OUTPUT_TOKENS": "answer_max_output_tokens",
    "GRAPHMIND_ANSWER_CHECK": "answer_check",
    "GRAPHMIND_CHECK_BASE_URL": "check_base_url",
    "GRAPHMIND_CHECK_API_KEY": "check_api_key",
    "GRAPHMIND_CHECK_MODEL": "check_model",
    "GRAPHMIND_CHECK_REQUESTS_PER_MINUTE": "check_requests_per_minute",
    "GRAPHMIND_ANSWER_LOCAL_CONTEXT_TOKENS": "answer_local_context_tokens",
    "GRAPHMIND_RETRIEVAL_SEED_LIMIT": "retrieval_seed_limit",
    "GRAPHMIND_RETRIEVAL_PROFILE": "retrieval_profile",
    "GRAPHMIND_GRAPH_SEARCH": "graph_search",
    "GRAPHMIND_FACTS_PROVIDER": "facts_provider",
    "GRAPHMIND_FACTS_BASE_URL": "facts_base_url",
    "GRAPHMIND_FACTS_API_KEY": "facts_api_key",
    "GRAPHMIND_FACTS_MODEL": "facts_model",
    "GRAPHMIND_FACTS_REQUESTS_PER_MINUTE": "facts_requests_per_minute",
    "GRAPHMIND_ENABLED_ENGINES": "enabled_engines",
    "GRAPHMIND_CHROMA_MODE": "chroma_mode",
    "GRAPHMIND_CHROMA_HOST": "chroma_host",
    "GRAPHMIND_CHROMA_PORT": "chroma_port",
    "GRAPHMIND_RERANKER_DIR": "reranker_dir",
    "GRAPHMIND_RERANKER_PROVIDER": "reranker_provider",
    "GRAPHMIND_RERANKER_MODEL": "reranker_model",
    "GRAPHMIND_RERANKER_BASE_URL": "reranker_base_url",
    "GRAPHMIND_RERANKER_API_KEY": "reranker_api_key",
    "GRAPHMIND_BEDROCK_REGION": "bedrock_region",
    "GRAPHMIND_BEDROCK_API_KEY": "bedrock_api_key",
    "GRAPHMIND_OPENAI_BASE_URL": "openai_base_url",
    "GRAPHMIND_OPENAI_API_KEY": "openai_api_key",
    "GRAPHMIND_OPENAI_REQUESTS_PER_MINUTE": "openai_requests_per_minute",
    "GRAPHMIND_RETRIEVAL_GRAPH_LIMIT": "retrieval_graph_limit",
    "GRAPHMIND_RETRIEVAL_GRAPH_SCOPE": "retrieval_graph_scope",
    "GRAPHMIND_RETRIEVAL_MAX_EVIDENCE": "retrieval_max_evidence",
    "GRAPHMIND_RETRIEVAL_MIN_VECTOR_SCORE": "retrieval_min_vector_score",
    "GRAPHMIND_MAX_QUESTION_CHARS": "max_question_chars",
    "GRAPHMIND_MAX_CONCURRENT_QUERIES": "max_concurrent_queries",
    "GRAPHMIND_MAX_QUEUED_QUERIES": "max_queued_queries",
    "GRAPHMIND_QUERY_QUEUE_TIMEOUT_SECONDS": "query_queue_timeout_seconds",
    "GRAPHMIND_PUBLIC_BASE_URL": "public_base_url",
    "GRAPHMIND_IDENTITY_ISSUER_URL": "identity_issuer_url",
    "GRAPHMIND_IDENTITY_CA_FILE": "identity_ca_file",
    "GRAPHMIND_IDENTITY_BROWSER_CLIENT_ID": "identity_browser_client_id",
    "GRAPHMIND_IDENTITY_BROWSER_CLIENT_SECRET": "identity_browser_client_secret",
    "GRAPHMIND_IDENTITY_RESOURCE_CLIENT_ID": "identity_resource_client_id",
    "GRAPHMIND_IDENTITY_RESOURCE_CLIENT_SECRET": "identity_resource_client_secret",
    "GRAPHMIND_IDENTITY_ADMIN_CLIENT_ID": "identity_admin_client_id",
    "GRAPHMIND_IDENTITY_ADMIN_CLIENT_SECRET": "identity_admin_client_secret",
    "GRAPHMIND_IDENTITY_REQUIRED_SCOPE": "identity_required_scope",
    "GRAPHMIND_IDENTITY_WRITE_SCOPE": "identity_write_scope",
    "GRAPHMIND_SIGNUP_ENABLED": "signup_enabled",
    "GRAPHMIND_IDENTITY_MCP_AUDIENCE": "identity_mcp_audience",
    "GRAPHMIND_IDENTITY_FLOW_SIGNING_KEY": "identity_flow_signing_key",
    "GRAPHMIND_IDENTITY_HTTP_TIMEOUT_SECONDS": "identity_http_timeout_seconds",
    "GRAPHMIND_BROWSER_COOKIE_SECURE": "browser_cookie_secure",
    "GRAPHMIND_BROWSER_MAX_REQUEST_BYTES": "browser_max_request_bytes",
    "GRAPHMIND_BROWSER_MAX_FETCH_CHARS": "browser_max_fetch_chars",
    "GRAPHMIND_REDIS_URL": "redis_url",
    "GRAPHMIND_REDIS_PASSWORD": "redis_password",
    "GRAPHMIND_ANSWER_CACHE_SECONDS": "answer_cache_seconds",
    "GRAPHMIND_CALLER_REQUESTS_PER_MINUTE": "caller_requests_per_minute",
    "GRAPHMIND_METRICS_PORT": "metrics_port",
}


def _parse_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    parsed: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise ConfigurationError(f"Cannot read environment file: {path}") from exc
    for line_number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if not match:
            raise ConfigurationError(f"Invalid environment line {line_number} in {path}")
        value = match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        parsed[match.group(1)] = value
    return parsed


def _parse_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as source:
            payload = tomllib.load(source)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"Cannot parse configuration file: {path}") from exc
    section = payload.get("graphmind", payload)
    if not isinstance(section, dict):
        raise ConfigurationError("The graphmind configuration section must be a table")
    return dict(section)


def _coerce_path(value: object, base: Path) -> Path:
    path = Path(str(value)).expanduser()
    return (base / path).resolve() if not path.is_absolute() else path.resolve()


def _coerce_roots(value: object, base: Path) -> tuple[Path, ...]:
    if isinstance(value, (list, tuple)):
        parts = [str(item) for item in value]
    else:
        parts = [item for item in str(value).split(os.pathsep) if item]
    if not parts:
        raise ConfigurationError("At least one allowed import root is required")
    return tuple(_coerce_path(item, base) for item in parts)


def _private_address(url: str) -> bool:
    """Whether what is sent to this service stays secret on the way."""
    address = urlparse(url)
    local = address.hostname in {"127.0.0.1", "localhost", "::1"}
    return bool(address.hostname and not address.username and not address.query and not address.fragment
                and address.scheme in ({"http", "https"} if local else {"https"}))


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    allowed_import_roots: tuple[Path, ...]
    collection_id: str = "default"
    collection_name: str = "graphmind_chunks"
    chroma_mode: str = "embedded"
    chroma_host: str = "127.0.0.1"
    chroma_port: int = 18001
    max_file_bytes: int = 25 * 1024 * 1024
    min_free_disk_bytes: int = 512 * 1024 * 1024
    chunk_size: int = 1200
    chunk_overlap: int = 120
    embedding_provider: str = "hash"
    embedding_model: str = "bge-m3"
    embedding_model_id: str = "BAAI/bge-m3"
    embedding_revision: str = "auto"
    embedding_precision: str = "auto"
    embedding_base_url: str = "http://127.0.0.1:11434"
    embedding_api_key: str = field(default="", repr=False)
    embedding_dimension: int = 384
    embedding_timeout_seconds: int = 60
    embedding_batch_size: int = 16
    job_lease_seconds: int = 60
    max_queued_jobs: int = 100
    max_extracted_chars: int = 10_000_000
    max_archive_entries: int = 2048
    max_archive_uncompressed_bytes: int = 100 * 1024 * 1024
    max_pdf_pages: int = 1000
    parser_timeout_seconds: int = 30
    csv_delimiter: str = "auto"
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_username: str = "neo4j"
    neo4j_password: str = field(default="", repr=False)
    neo4j_database: str = "neo4j"
    ollama_base_url: str = "https://ollama.com"
    ollama_api_key: str = field(default="", repr=False)
    answer_model: str = "gemma4:31b"
    answer_provider: str = "ollama"
    answer_mode: str = "hosted"
    answer_timeout_seconds: int = 60
    answer_max_retries: int = 2
    answer_max_context_chars: int = 24_000
    answer_max_output_tokens: int = 1500
    answer_check: bool = True  # Judge every sentence against the passages it cites.
    # A model of its own for that, on any OpenAI-compatible service. Without one, the answering model does it.
    check_base_url: str = ""
    check_api_key: str = field(default="", repr=False)
    check_model: str = ""
    check_requests_per_minute: int = 0  # 0 means unlimited.
    answer_local_context_tokens: int = 16_384
    retrieval_seed_limit: int = 10
    retrieval_profile: str = "legacy"
    enabled_engines: tuple[str, ...] = ("graphmind",)
    reranker_provider: str = "local"  # "local", "bedrock", "nvidia", "cohere" or "none"
    reranker_model: str = "cohere.rerank-v3-5:0"
    reranker_base_url: str = ""  # For "cohere": any service that reranks in Cohere's format.
    reranker_api_key: str = field(default="", repr=False)
    reranker_dir: str = ""
    bedrock_region: str = "us-west-2"
    bedrock_api_key: str = field(default="", repr=False)
    openai_base_url: str = ""  # Any OpenAI-compatible service, ending in its version, e.g. /v1.
    openai_api_key: str = field(default="", repr=False)
    openai_requests_per_minute: int = 0  # 0 means unlimited.
    # Reading facts in uploaded files, for search through connections. Off until it has its own key.
    graph_search: bool = True  # Off: nothing new is read, and questions do not use what was.
    facts_provider: str = "openai"  # Or "ollama", for a model on this computer, which needs no key.
    facts_base_url: str = ""  # Any OpenAI-compatible service.
    facts_api_key: str = field(default="", repr=False)
    facts_model: str = ""
    facts_requests_per_minute: int = 0  # 0 means unlimited.
    retrieval_graph_limit: int = 8
    retrieval_graph_scope: str = "chunk"
    retrieval_max_evidence: int = 12
    retrieval_min_vector_score: float = 0.02
    max_question_chars: int = 2000
    max_concurrent_queries: int = 4
    max_queued_queries: int = 8
    query_queue_timeout_seconds: float = 30.0  # A question waits this long for its turn before it is refused.
    public_base_url: str = "http://127.0.0.1:8000"
    identity_issuer_url: str = "http://127.0.0.1:8080/realms/graphmind"
    identity_ca_file: str = ""
    identity_browser_client_id: str = "graphmind-web"
    identity_browser_client_secret: str = field(default="", repr=False)
    identity_resource_client_id: str = "graphmind-resource"
    identity_resource_client_secret: str = field(default="", repr=False)
    identity_admin_client_id: str = "graphmind-admin"
    identity_admin_client_secret: str = field(default="", repr=False)
    identity_required_scope: str = "graphmind:read"
    identity_write_scope: str = "graphmind:write"
    signup_enabled: bool = False  # Kept so older settings still load; public sign-up was removed.
    identity_mcp_audience: str = "http://127.0.0.1:8000/mcp"
    identity_flow_signing_key: str = field(default="", repr=False)
    identity_http_timeout_seconds: int = 10
    browser_cookie_secure: bool = True
    browser_max_request_bytes: int = 16_384
    browser_max_fetch_chars: int = 24_000
    redis_url: str = ""  # Optional; without it nothing is remembered and limits are counted in-process.
    redis_password: str = field(default="", repr=False)
    answer_cache_seconds: int = 3600  # How long Redis keeps an answer; 0 remembers none.
    caller_requests_per_minute: int = 300  # For each app and person; 0 means unlimited.
    metrics_port: int = 0  # Prometheus figures, on this computer only; 0 means off.

    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "metadata.sqlite3"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "chroma"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @classmethod
    def load(
        cls,
        *,
        config_path: Path | None = None,
        dotenv_path: Path | None = None,
        environ: Mapping[str, str] | None = None,
        explicit: Mapping[str, object] | None = None,
    ) -> "Settings":
        env = dict(os.environ if environ is None else environ)
        cwd = Path.cwd().resolve()
        selected_config = config_path
        if selected_config is None and env.get("GRAPHMIND_CONFIG_FILE"):
            selected_config = Path(env["GRAPHMIND_CONFIG_FILE"])
        if selected_config is None:
            candidate = cwd / "graphmind.toml"
            selected_config = candidate if candidate.is_file() else None
        selected_dotenv = dotenv_path
        if selected_dotenv is None:
            candidate = cwd / ".env"
            selected_dotenv = candidate if candidate.is_file() else None

        defaults = cls(data_dir=cwd / ".graphmind-data", allowed_import_roots=(cwd,))
        values: dict[str, object] = {item.name: getattr(defaults, item.name) for item in fields(cls)}
        if selected_config is not None:
            path = selected_config.expanduser().resolve()
            values.update(_parse_toml(path))
            base = path.parent
        else:
            base = cwd
        dotenv_values = _parse_dotenv(selected_dotenv.expanduser().resolve()) if selected_dotenv else {}
        for source in (dotenv_values, env):
            for env_key, field_name in _ENV_KEYS.items():
                if env_key in source:
                    values[field_name] = source[env_key]
        if explicit:
            values.update(explicit)

        values["data_dir"] = _coerce_path(values["data_dir"], base)
        values["allowed_import_roots"] = _coerce_roots(values["allowed_import_roots"], base)
        if values.get("reranker_dir"):
            values["reranker_dir"] = str(_coerce_path(values["reranker_dir"], base))
        if values.get('identity_ca_file'):
            values['identity_ca_file']=str(_coerce_path(values['identity_ca_file'],base))
        engines = values.get("enabled_engines", ("graphmind",))
        if isinstance(engines, str):
            engines = [value.strip() for value in engines.split(",") if value.strip()]
        if not isinstance(engines, (tuple, list)) or any(not isinstance(value, str) for value in engines):
            raise ConfigurationError("enabled_engines must be a list of engine identifiers")
        values["enabled_engines"] = tuple(sorted(set(engines)))
        for key in (
            "max_file_bytes",
            "min_free_disk_bytes",
            "chroma_port",
            "chunk_size",
            "chunk_overlap",
            "embedding_dimension",
            "embedding_timeout_seconds",
            "embedding_batch_size",
            "job_lease_seconds",
            "max_queued_jobs",
            "max_extracted_chars",
            "max_archive_entries",
            "max_archive_uncompressed_bytes",
            "max_pdf_pages",
            "parser_timeout_seconds",
            "answer_timeout_seconds",
            "answer_max_retries",
            "answer_max_context_chars",
            "answer_max_output_tokens",
            "answer_local_context_tokens",
            "retrieval_seed_limit",
            "retrieval_graph_limit",
            "retrieval_max_evidence",
            "max_question_chars",
            "max_concurrent_queries",
            "max_queued_queries",
            "openai_requests_per_minute",
            "facts_requests_per_minute",
            "check_requests_per_minute",
            "identity_http_timeout_seconds",
            "browser_max_request_bytes",
            "browser_max_fetch_chars",
            "answer_cache_seconds",
            "caller_requests_per_minute",
            "metrics_port",
        ):
            try:
                values[key] = int(values[key])
            except (TypeError, ValueError) as exc:
                raise ConfigurationError(f"{key} must be an integer") from exc
        for key in ("browser_cookie_secure", "signup_enabled", "answer_check", "graph_search"):
            if isinstance(values[key], str):
                lowered = str(values[key]).strip().casefold()
                if lowered not in {"true", "false", "1", "0", "yes", "no"}:
                    raise ConfigurationError(f"{key} must be true or false")
                values[key] = lowered in {"true", "1", "yes"}
            else:
                values[key] = bool(values[key])
        for key in ("retrieval_min_vector_score", "query_queue_timeout_seconds"):
            try:
                values[key] = float(values[key])
            except (TypeError, ValueError) as exc:
                raise ConfigurationError(f"{key} must be a number") from exc
        allowed = set(cls.__dataclass_fields__)
        unknown = sorted(set(values) - allowed)
        if unknown:
            raise ConfigurationError(f"Unknown configuration fields: {', '.join(unknown)}")
        settings = cls(**values)  # type: ignore[arg-type]
        settings.validate()
        return settings

    def validate(
        self,
        *,
        require_neo4j_secret: bool = False,
        require_provider_secret: bool = False,
        require_identity_secrets: bool = False,
        require_identity_admin_secret: bool = False,
    ) -> None:
        if self.retrieval_profile not in {"legacy", "hybrid"}:
            raise ConfigurationError("retrieval_profile must be legacy or hybrid")
        if self.signup_enabled:
            raise ConfigurationError("Public sign-up was removed; an administrator creates accounts")
        if self.chroma_mode not in {"embedded", "http"}:
            raise ConfigurationError("chroma_mode must be embedded or http")
        if self.chroma_host not in {"127.0.0.1", "localhost", "::1"} or not 1 <= self.chroma_port <= 65535:
            raise ConfigurationError("Chroma requires a loopback host and a port between 1 and 65535")
        if (not self.enabled_engines or set(self.enabled_engines) - {"graphmind"}):
            raise ConfigurationError("enabled_engines contains no supported selection")
        if self.reranker_provider not in {"local", "bedrock", "nvidia", "cohere", "none"}:
            raise ConfigurationError("reranker_provider must be 'local', 'bedrock', 'nvidia', 'cohere' or 'none'")
        # A key or a passage must never travel unencrypted.
        for used, name in (("openai" in {self.embedding_provider, self.answer_provider}, "openai_base_url"),
                           (self.embedding_provider == "openai" and self.embedding_api_key, "embedding_base_url"),
                           (self.reranker_provider == "cohere", "reranker_base_url"),
                           (self.facts_api_key, "facts_base_url"),
                           (self.check_api_key or self.check_model, "check_base_url")):
            if used and not _private_address(getattr(self, name)):
                raise ConfigurationError(f"{name} must be a plain HTTPS address, or HTTP on this computer")
        # It reuses the model service's key, which must never reach anyone else.
        if (self.reranker_provider == "nvidia"
                and urlparse(self.openai_base_url).hostname != "integrate.api.nvidia.com"):
            raise ConfigurationError("The nvidia reranker requires NVIDIA's openai_base_url")
        if self.facts_provider not in {"openai", "ollama"}:
            raise ConfigurationError("facts_provider must be 'openai' or 'ollama'")
        if self.facts_provider == "ollama" and (self.answer_provider, self.answer_mode) != ("ollama", "local"):
            raise ConfigurationError("Reading facts with Ollama needs answers from Ollama on this computer")
        if self.facts_api_key:
            if not self.facts_model.strip() or self.facts_requests_per_minute < 0:
                raise ConfigurationError("Reading facts needs a facts_model and a valid request limit")
        if (self.check_api_key or self.check_model or self.check_base_url) and not (
                self.check_api_key and self.check_model.strip() and self.check_requests_per_minute >= 0):
            raise ConfigurationError(
                "A checking model needs check_base_url, check_model, its key and a valid request limit")
        if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d", self.bedrock_region):
            raise ConfigurationError("bedrock_region must be an AWS region such as us-west-2")
        if (self.retrieval_profile == "hybrid" and "graphmind" in self.enabled_engines
                and self.reranker_provider == "local" and not self.reranker_dir):
            raise ConfigurationError("The hybrid profile requires a retained local reranker_dir")
        if not self.collection_id.strip() or not self.collection_name.strip():
            raise ConfigurationError("Collection identifiers cannot be empty")
        if self.max_file_bytes <= 0:
            raise ConfigurationError("max_file_bytes must be greater than zero")
        if self.min_free_disk_bytes < 1:
            raise ConfigurationError("min_free_disk_bytes must be greater than zero")
        if self.chunk_size <= 0 or self.chunk_overlap < 0 or self.chunk_overlap >= self.chunk_size:
            raise ConfigurationError("chunk overlap must be non-negative and smaller than chunk size")
        if self.embedding_dimension < 32:
            raise ConfigurationError("embedding_dimension must be at least 32")
        if self.embedding_provider not in {"hash", "ollama", "bedrock", "openai"}:
            raise ConfigurationError("GRAPHMIND_EMBEDDING_PROVIDER must be 'hash', 'ollama', 'bedrock' or 'openai'")
        if self.redis_url:
            service = urlparse(self.redis_url)
            if service.scheme not in {"redis", "rediss"} or not service.hostname or "@" in self.redis_url:
                raise ConfigurationError("redis_url must look like redis://127.0.0.1:6379/0, without a password")
        if self.answer_cache_seconds < 0 or self.caller_requests_per_minute < 0:
            raise ConfigurationError("answer_cache_seconds and caller_requests_per_minute cannot be negative")
        if not 0 <= self.metrics_port <= 65_535:
            raise ConfigurationError("metrics_port must be between 0 and 65535")
        if self.openai_requests_per_minute < 0:
            raise ConfigurationError("openai_requests_per_minute cannot be negative")
        if not self.embedding_model.strip() or not self.embedding_model_id.strip():
            raise ConfigurationError("Embedding model identifiers cannot be empty")
        if self.embedding_provider == "ollama" and (
            self.embedding_model_id.casefold() == "baai/bge-m3"
            and self.embedding_dimension != 1024
        ):
            raise ConfigurationError("BAAI/bge-m3 requires embedding_dimension=1024")
        if self.embedding_revision != "auto" and not re.fullmatch(
            r"[0-9a-fA-F]{64}", self.embedding_revision
        ):
            raise ConfigurationError("embedding_revision must be 'auto' or a full SHA-256 digest")
        if self.embedding_revision != "auto" and self.embedding_precision == "auto":
            raise ConfigurationError(
                "embedding_precision must be explicit when embedding_revision is pinned"
            )
        if self.embedding_precision.casefold() not in {
            "auto",
            "fp8",
            "f8",
            "fp16",
            "f16",
            "int8",
            "q8_0",
        }:
            raise ConfigurationError("embedding_precision must be auto, FP8, FP16, or INT8")
        if self.embedding_timeout_seconds < 1 or self.embedding_batch_size < 1:
            raise ConfigurationError("Embedding timeout and batch size must be positive")
        if self.job_lease_seconds < 5:
            raise ConfigurationError("job_lease_seconds must be at least 5")
        if self.max_queued_jobs < 1:
            raise ConfigurationError("max_queued_jobs must be at least 1")
        if self.max_extracted_chars < 1:
            raise ConfigurationError("max_extracted_chars must be at least 1")
        if self.max_archive_entries < 1:
            raise ConfigurationError("max_archive_entries must be at least 1")
        if self.max_archive_uncompressed_bytes < 1:
            raise ConfigurationError("max_archive_uncompressed_bytes must be at least 1")
        if self.max_pdf_pages < 1:
            raise ConfigurationError("max_pdf_pages must be at least 1")
        if self.parser_timeout_seconds < 1:
            raise ConfigurationError("parser_timeout_seconds must be at least 1")
        if self.csv_delimiter not in {"auto", "comma", "semicolon", "tab", "pipe"}:
            raise ConfigurationError(
                "csv_delimiter must be auto, comma, semicolon, tab, or pipe"
            )
        scheme = urlparse(self.neo4j_uri).scheme
        if scheme not in {"bolt", "bolt+s", "bolt+ssc", "neo4j", "neo4j+s", "neo4j+ssc"}:
            raise ConfigurationError("NEO4J_URI must use a Neo4j or Bolt scheme")
        provider_url = urlparse(self.ollama_base_url)
        if provider_url.scheme not in {"http", "https"} or not provider_url.netloc:
            raise ConfigurationError("OLLAMA_BASE_URL must be an absolute HTTP(S) URL")
        if self.answer_provider not in {"ollama", "bedrock", "openai", "extractive"}:
            raise ConfigurationError(
                "GRAPHMIND_ANSWER_PROVIDER must be 'ollama', 'bedrock', 'openai' or 'extractive'")
        if self.answer_mode not in {"local", "hosted"}:
            raise ConfigurationError("GRAPHMIND_ANSWER_MODE must be 'local' or 'hosted'")
        if self.answer_mode == "local" and provider_url.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ConfigurationError("Local answer mode requires a loopback OLLAMA_BASE_URL")
        if not self.answer_model.strip():
            raise ConfigurationError("GRAPHMIND_ANSWER_MODEL cannot be empty")
        embedding_url = urlparse(self.embedding_base_url)
        if embedding_url.scheme not in {"http", "https"} or not embedding_url.netloc:
            raise ConfigurationError("GRAPHMIND_EMBEDDING_BASE_URL must be an absolute HTTP(S) URL")
        if self.embedding_provider == "ollama" and embedding_url.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ConfigurationError("Ollama embeddings require a loopback embedding base URL")
        if self.answer_timeout_seconds < 1 or self.answer_max_retries not in range(0, 6):
            raise ConfigurationError("Answer timeout must be positive and retries must be between 0 and 5")
        if self.answer_max_context_chars < 1000 or self.answer_max_output_tokens < 1:
            raise ConfigurationError("Answer context and output budgets are invalid")
        if not 1024 <= self.answer_local_context_tokens <= 32_768:
            raise ConfigurationError("answer_local_context_tokens must be between 1024 and 32768")
        if self.retrieval_seed_limit < 1 or self.retrieval_graph_limit < 0:
            raise ConfigurationError("Retrieval seed/graph limits are invalid")
        if self.retrieval_graph_scope not in {"chunk", "document"}:
            raise ConfigurationError("retrieval_graph_scope must be 'chunk' or 'document'")
        if self.retrieval_max_evidence < self.retrieval_seed_limit:
            raise ConfigurationError("retrieval_max_evidence must be at least retrieval_seed_limit")
        if not -1.0 <= self.retrieval_min_vector_score <= 1.0:
            raise ConfigurationError("retrieval_min_vector_score must be between -1 and 1")
        if self.max_question_chars < 1 or self.max_concurrent_queries < 1:
            raise ConfigurationError("Question and concurrency budgets must be positive")
        if self.max_queued_queries < 0:
            raise ConfigurationError("max_queued_queries cannot be negative")
        if self.query_queue_timeout_seconds < 0:
            raise ConfigurationError("query_queue_timeout_seconds cannot be negative")
        public_url = urlparse(self.public_base_url)
        issuer_url = urlparse(self.identity_issuer_url)
        audience_url = urlparse(self.identity_mcp_audience)
        for label, parsed in (
            ("GRAPHMIND_PUBLIC_BASE_URL", public_url),
            ("GRAPHMIND_IDENTITY_ISSUER_URL", issuer_url),
            ("GRAPHMIND_IDENTITY_MCP_AUDIENCE", audience_url),
        ):
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ConfigurationError(f"{label} must be an absolute HTTP(S) URL")
            if parsed.scheme != "https" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise ConfigurationError(f"{label} must use HTTPS outside loopback development")
            if parsed.query or parsed.fragment:
                raise ConfigurationError(f"{label} cannot include a query or fragment")
        expected_audience = self.public_base_url.rstrip("/") + "/mcp"
        if not self.browser_cookie_secure and not (
            public_url.scheme == "http" and public_url.hostname in {"127.0.0.1", "localhost", "::1"}
        ):
            raise ConfigurationError("Secure browser cookies may only be disabled for loopback HTTP development")
        if self.identity_mcp_audience.rstrip("/") != expected_audience:
            raise ConfigurationError(
                "GRAPHMIND_IDENTITY_MCP_AUDIENCE must equal GRAPHMIND_PUBLIC_BASE_URL plus /mcp"
            )
        for label, value in (
            ("identity_browser_client_id", self.identity_browser_client_id),
            ("identity_resource_client_id", self.identity_resource_client_id),
            ("identity_admin_client_id", self.identity_admin_client_id),
            ("identity_required_scope", self.identity_required_scope),
            ("identity_write_scope", self.identity_write_scope),
        ):
            if not value.strip() or any(character.isspace() for character in value):
                raise ConfigurationError(f"{label} must be a non-empty token")
        if self.identity_http_timeout_seconds < 1:
            raise ConfigurationError("identity_http_timeout_seconds must be positive")
        if self.identity_ca_file and not Path(self.identity_ca_file).is_file():
            raise ConfigurationError('The configured identity CA file is unavailable')
        if self.browser_max_request_bytes < 1024 or self.browser_max_fetch_chars < 1000:
            raise ConfigurationError("Browser request and fetch budgets are too small")
        if require_identity_secrets:
            missing = [
                label
                for label, value in (
                    ("GRAPHMIND_IDENTITY_BROWSER_CLIENT_SECRET", self.identity_browser_client_secret),
                    ("GRAPHMIND_IDENTITY_RESOURCE_CLIENT_SECRET", self.identity_resource_client_secret),
                    ("GRAPHMIND_IDENTITY_FLOW_SIGNING_KEY", self.identity_flow_signing_key),
                )
                if not value
            ]
            if missing:
                raise ConfigurationError(f"Missing identity secrets: {', '.join(missing)}")
            if len(self.identity_flow_signing_key.encode("utf-8")) < 32:
                raise ConfigurationError("GRAPHMIND_IDENTITY_FLOW_SIGNING_KEY must be at least 32 bytes")
        if require_identity_admin_secret and not self.identity_admin_client_secret:
            raise ConfigurationError("GRAPHMIND_IDENTITY_ADMIN_CLIENT_SECRET is required for host account operations")
        if require_neo4j_secret and not self.neo4j_password:
            raise ConfigurationError("NEO4J_PASSWORD is required for Neo4j operations")
        if (
            require_provider_secret
            and self.answer_provider == "ollama"
            and self.answer_mode == "hosted"
            and not self.ollama_api_key
        ):
            raise ConfigurationError("OLLAMA_API_KEY is required for the selected answer provider")

    def ensure_private_paths(self) -> None:
        for path in (
            self.data_dir,
            self.files_dir,
            self.staging_dir,
            self.chroma_dir,
            self.logs_dir,
            self.backups_dir,
        ):
            try:
                mkdir_private(path, self.data_dir, exist_ok=True)
                probe = path / ".graphmind-write-check"
                probe.write_bytes(b"")
                probe.unlink()
            except OSError as exc:
                raise ConfigurationError(f"Data path is not writable: {path}") from exc

    def with_data_dir(self, path: Path) -> "Settings":
        updated = replace(self, data_dir=path.expanduser().resolve())
        updated.validate()
        return updated

    def diagnostics(self) -> dict[str, object]:
        return {
            "data_dir": str(self.data_dir),
            "allowed_import_roots": [str(path) for path in self.allowed_import_roots],
            "collection_id": self.collection_id,
            "collection_name": self.collection_name,
            "chroma_mode": self.chroma_mode,
            "chroma_host": self.chroma_host,
            "chroma_port": self.chroma_port,
            "retrieval_profile": self.retrieval_profile,
            "enabled_engines": list(self.enabled_engines),
            "reranker_provider": self.reranker_provider,
            "reranker_model": self.reranker_model,
            "reranker_base_url": self.reranker_base_url,
            "reranker_api_key": "<configured>" if self.reranker_api_key else "<missing>",
            "reranker_dir": self.reranker_dir,
            "bedrock_region": self.bedrock_region,
            "bedrock_api_key": "<configured>" if self.bedrock_api_key else "<missing>",
            "openai_base_url": self.openai_base_url,
            "openai_api_key": "<configured>" if self.openai_api_key else "<missing>",
            "openai_requests_per_minute": self.openai_requests_per_minute,
            "graph_search": self.graph_search,
            "facts_provider": self.facts_provider,
            "facts_base_url": self.facts_base_url,
            "facts_api_key": "<configured>" if self.facts_api_key else "<missing>",
            "facts_model": self.facts_model,
            "facts_requests_per_minute": self.facts_requests_per_minute,
            "max_file_bytes": self.max_file_bytes,
            "min_free_disk_bytes": self.min_free_disk_bytes,
            "chunk_size": self.chunk_size,
            "chunk_overlap": self.chunk_overlap,
            "embedding_provider": self.embedding_provider,
            "embedding_model": self.embedding_model,
            "embedding_model_id": self.embedding_model_id,
            "embedding_revision": self.embedding_revision,
            "embedding_precision": self.embedding_precision,
            "embedding_base_url": self.embedding_base_url,
            "embedding_api_key": "<configured>" if self.embedding_api_key else "<missing>",
            "embedding_dimension": self.embedding_dimension,
            "embedding_timeout_seconds": self.embedding_timeout_seconds,
            "embedding_batch_size": self.embedding_batch_size,
            "job_lease_seconds": self.job_lease_seconds,
            "max_queued_jobs": self.max_queued_jobs,
            "max_extracted_chars": self.max_extracted_chars,
            "max_archive_entries": self.max_archive_entries,
            "max_archive_uncompressed_bytes": self.max_archive_uncompressed_bytes,
            "max_pdf_pages": self.max_pdf_pages,
            "parser_timeout_seconds": self.parser_timeout_seconds,
            "csv_delimiter": self.csv_delimiter,
            "neo4j_uri": self.neo4j_uri,
            "neo4j_username": self.neo4j_username,
            "neo4j_password": "<configured>" if self.neo4j_password else "<missing>",
            "neo4j_database": self.neo4j_database,
            "answer_provider": self.answer_provider,
            "answer_model": self.answer_model,
            "answer_mode": self.answer_mode,
            "answer_timeout_seconds": self.answer_timeout_seconds,
            "answer_max_retries": self.answer_max_retries,
            "answer_max_context_chars": self.answer_max_context_chars,
            "answer_max_output_tokens": self.answer_max_output_tokens,
            "answer_check": self.answer_check,
            "check_base_url": self.check_base_url,
            "check_api_key": "<configured>" if self.check_api_key else "<missing>",
            "check_model": self.check_model,
            "check_requests_per_minute": self.check_requests_per_minute,
            "answer_local_context_tokens": self.answer_local_context_tokens,
            "retrieval_seed_limit": self.retrieval_seed_limit,
            "retrieval_graph_limit": self.retrieval_graph_limit,
            "retrieval_graph_scope": self.retrieval_graph_scope,
            "retrieval_max_evidence": self.retrieval_max_evidence,
            "retrieval_min_vector_score": self.retrieval_min_vector_score,
            "max_question_chars": self.max_question_chars,
            "max_concurrent_queries": self.max_concurrent_queries,
            "max_queued_queries": self.max_queued_queries,
            "query_queue_timeout_seconds": self.query_queue_timeout_seconds,
            "ollama_base_url": self.ollama_base_url,
            "ollama_api_key": "<configured>" if self.ollama_api_key else "<missing>",
            "public_base_url": self.public_base_url,
            "identity_issuer_url": self.identity_issuer_url,
            "identity_ca_file": self.identity_ca_file or '<public roots only>',
            "identity_browser_client_id": self.identity_browser_client_id,
            "identity_browser_client_secret": (
                "<configured>" if self.identity_browser_client_secret else "<missing>"
            ),
            "identity_resource_client_id": self.identity_resource_client_id,
            "identity_resource_client_secret": (
                "<configured>" if self.identity_resource_client_secret else "<missing>"
            ),
            "identity_admin_client_id": self.identity_admin_client_id,
            "identity_admin_client_secret": (
                "<configured>" if self.identity_admin_client_secret else "<missing>"
            ),
            "identity_required_scope": self.identity_required_scope,
            "identity_write_scope": self.identity_write_scope,
            "signup_enabled": self.signup_enabled,
            "identity_mcp_audience": self.identity_mcp_audience,
            "identity_flow_signing_key": (
                "<configured>" if self.identity_flow_signing_key else "<missing>"
            ),
            "identity_http_timeout_seconds": self.identity_http_timeout_seconds,
            "browser_cookie_secure": self.browser_cookie_secure,
            "browser_max_request_bytes": self.browser_max_request_bytes,
            "browser_max_fetch_chars": self.browser_max_fetch_chars,
            "redis_url": self.redis_url,
            "redis_password": "<configured>" if self.redis_password else "<missing>",
            "answer_cache_seconds": self.answer_cache_seconds,
            "caller_requests_per_minute": self.caller_requests_per_minute,
            "metrics_port": self.metrics_port,
        }
