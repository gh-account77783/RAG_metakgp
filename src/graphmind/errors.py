"""Typed errors used across CLI, services, and future HTTP/MCP adapters."""


class GraphMindError(Exception):
    code = "graphmind_error"


class RateLimitedError(GraphMindError):
    code = "rate_limited"


class ConfigurationError(GraphMindError):
    code = "configuration_error"


class PathValidationError(GraphMindError):
    code = "invalid_path"


class UnsupportedFileError(GraphMindError):
    code = "unsupported_file"


class EngineUnavailableError(GraphMindError):
    code = "engine_unavailable"


class EmptyDocumentError(GraphMindError):
    code = "empty_document"


class DocumentTooLargeError(GraphMindError):
    code = "document_too_large"


class DocumentEncodingError(GraphMindError):
    code = "document_encoding_error"


class DocumentParseError(GraphMindError):
    code = "document_parse_error"


class EncryptedDocumentError(DocumentParseError):
    code = "encrypted_document"


class OcrRequiredError(DocumentParseError):
    code = "ocr_required"


class ParserLimitError(DocumentParseError):
    code = "parser_limit"


class ParserTimeoutError(DocumentParseError):
    code = "parser_timeout"


class DocumentNotFoundError(GraphMindError):
    code = "document_not_found"


class CollectionNotFoundError(GraphMindError):
    code = "collection_not_found"


class CollectionConflictError(GraphMindError):
    code = "collection_conflict"


class SourceIntegrityError(GraphMindError):
    code = "source_integrity_error"


class DocumentBusyError(GraphMindError):
    code = "document_busy"


class MigrationError(GraphMindError):
    code = "migration_error"


class MigrationBusyError(MigrationError):
    code = "migration_busy"


class UnsupportedSchemaError(MigrationError):
    code = "unsupported_schema"


class JobLeaseError(GraphMindError):
    code = "job_lease_error"


class JobInputError(GraphMindError):
    code = "invalid_job_input"


class JobQueueFullError(GraphMindError):
    code = "job_queue_full"


class JobNotFoundError(GraphMindError):
    code = "job_not_found"


class JobNotReadyError(GraphMindError):
    code = "job_not_ready"


class JobExecutionError(GraphMindError):
    code = "job_execution_error"


class DependencyUnavailableError(GraphMindError):
    code = "dependency_unavailable"


class PublicationError(GraphMindError):
    code = "publication_error"


class ManifestUnavailableError(GraphMindError):
    code = "manifest_unavailable"


class RetryableQueryError(GraphMindError):
    code = "retryable_query_error"


class ProviderError(GraphMindError):
    code = "provider_error"


class ProviderResponseError(ProviderError):
    code = "invalid_provider_response"


class ProviderAuthenticationError(ProviderError):
    code = "provider_authentication_error"


class ProviderRateLimitError(ProviderError):
    code = "provider_rate_limited"


class ProviderTimeoutError(ProviderError):
    code = "provider_timeout"


class ProviderUnavailableError(ProviderError):
    code = "provider_unavailable"


class ModelNotFoundError(ProviderError):
    code = "model_not_found"


class EmbeddingError(GraphMindError):
    code = "embedding_error"


class EmbeddingUnavailableError(EmbeddingError):
    code = "embedding_unavailable"


class EmbeddingModelNotFoundError(EmbeddingError):
    code = "embedding_model_not_found"


class EmbeddingResponseError(EmbeddingError):
    code = "invalid_embedding_response"


class EmbeddingDimensionError(EmbeddingError):
    code = "embedding_dimension_mismatch"


class EmbeddingMismatchError(EmbeddingError):
    code = "embedding_fingerprint_mismatch"


class StorageCapacityError(GraphMindError):
    code = "storage_capacity_unavailable"


class QueryBudgetError(GraphMindError):
    code = "query_budget_exceeded"


class QueryCapacityError(GraphMindError):
    code = "query_capacity_exceeded"


class QueryCancelledError(GraphMindError):
    code = "query_cancelled"


class ReaderQueryError(GraphMindError):
    """A typed failed query, never a successful answer or abstention."""

    def __init__(self, code: str) -> None:
        super().__init__("The query could not be completed")
        self.code = code


class EvaluationError(GraphMindError):
    code = "evaluation_error"


class IdentityError(GraphMindError):
    code = "identity_error"


class IdentityUnavailableError(IdentityError):
    code = "identity_unavailable"


class IdentityGrantRejectedError(IdentityError):
    code = "identity_grant_rejected"


class IdentityResponseError(IdentityError):
    code = "invalid_identity_response"


class AuthenticationRequiredError(IdentityError):
    code = "authentication_required"


class AuthorizationDeniedError(IdentityError):
    code = "authorization_denied"


class AccountNotFoundError(IdentityError):
    code = "account_not_found"


class AccountStateError(IdentityError):
    code = "invalid_account_state"
