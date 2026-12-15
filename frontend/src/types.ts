export type EngineId = "graphmind";
export interface Engine {
  engine_id: EngineId;
  display_name: string;
  implemented: boolean;
  configured: boolean;
  available: boolean;
  max_documents: number;
  requires_document: boolean;
}
export interface SourceDocument {
  document_id: string;
  version_id: string;
  display_name: string;
  media_type: string;
  engines: Record<EngineId, {state: string; ready: boolean}>;
}
export interface Catalog { engines: Engine[]; documents: SourceDocument[] }
/** One fact on the way from the question to a source. */
export interface Connection { subject: string; relation: string; object: string; display_name: string }
export interface Citation {
  citation_id: string;
  document_id: string;
  version_id: string;
  display_name: string;
  locator: string;
  excerpt: string;
  source_title?: string;
  page_number?: number;
  connections?: Connection[];
}
export type Support = "supported" | "unsupported" | "unchecked";
export interface Sentence { text: string; citation_ids: string[]; support: Support }
export interface Answer {
  outcome: "answer" | "insufficient_evidence";
  answer: string;
  sentences?: Sentence[];
  citations: Citation[];
}
export interface LibraryDocument {
  document_id: string;
  name: string;
  created_at: string;
  status: "processing" | "ready" | "failed";
  error_code: string | null;
}
export interface LibraryCollection {
  collection_id: string;
  name: string;
  shared: boolean;
  documents: LibraryDocument[];
}
export interface Library { can_upload: boolean; collections: LibraryCollection[] }
/** What the Admin page shows. */
export interface Overview {
  services: {name: string; works: boolean}[];
  models: {use: string; model: string; where: string}[];
  files: Record<LibraryDocument["status"], number>;
  failures: {name: string; error_code: string | null}[];
  checks: {on: boolean; configured: boolean};
  facts: {on: boolean; configured: boolean; facts: number; pending: number; done: number; failed: number} | null;
  people: {
    as_of: string;
    accounts: {email: string; role: "admin" | "reader"; active: boolean}[];
    apps: {name: string; active: boolean}[];
  } | null;
}
