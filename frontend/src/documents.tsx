import React from "react";
import type { ApiClient } from "./api";
import type { Library, LibraryCollection, LibraryDocument } from "./types";

const REFRESH_MS = 3000;
const REASONS: Record<string, string> = {
  empty_document: "It has no text.",
  ocr_required: "It is a scan, so it has no readable text.",
  encrypted_document: "It is protected by a password.",
  document_parse_error: "The file could not be read.",
  parser_limit: "It is too large or complex to read.",
  parser_timeout: "It took too long to read.",
};

export const reason = (code: string | null) => REASONS[code ?? ""] ?? "It could not be processed.";
const title = (collection: LibraryCollection) => collection.shared ? "Shared documents"
  : `${collection.name} (app collection ${collection.collection_id.slice(0, 8)})`;

function Row({document, onDelete}: {document: LibraryDocument; onDelete?: () => void}) {
  return <tr><td>{document.name}</td>
    <td><span className={`badge ${document.status}`}>{
      {processing: "Processing…", ready: "Ready", failed: "Failed"}[document.status]}</span>
      {document.status === "failed" && <small>{reason(document.error_code)}</small>}</td>
    <td>{new Date(document.created_at).toLocaleDateString()}</td>
    {onDelete && <td><button type="button" className="secondary small" aria-label={`Delete ${document.name}`}
      onClick={onDelete}>Delete</button></td>}</tr>;
}

export function DocumentsPage({api, message, onError}: {
  api: ApiClient; message: (error: unknown) => string; onError: (error: unknown) => void;
}) {
  const [library, setLibrary] = React.useState<Library | null>(null);
  const [target, setTarget] = React.useState("");
  const [notes, setNotes] = React.useState<{text: string; failed?: boolean}[]>([]);
  const [busy, setBusy] = React.useState("");
  const [dragging, setDragging] = React.useState(false);
  const mounted = React.useRef(new AbortController());

  async function load() {
    const {signal} = mounted.current;
    try {
      const value = await api.post<Library>("/api/documents", {}, signal);
      if (!signal.aborted) setLibrary(value);
    } catch (error) { if (!signal.aborted) { onError(error); note(message(error), true); } }
  }
  const note = (text: string, failed = false) => setNotes(current => [...current, {text, failed}].slice(-8));

  React.useEffect(() => {
    const controller = mounted.current = new AbortController();
    void load();
    return () => controller.abort();
  }, []);
  const waiting = library?.collections.some(item => item.documents.some(document => document.status === "processing"));
  React.useEffect(() => {
    if (!waiting) return;
    const timer = setTimeout(() => void load(), REFRESH_MS);
    return () => clearTimeout(timer);
  }, [library, waiting]);

  async function upload(files: File[]) {
    if (busy || !files.length) return;
    const {signal} = mounted.current;
    setNotes([]);
    for (const [index, file] of files.entries()) {
      setBusy(`Uploading ${file.name}${files.length > 1 ? ` (${index + 1} of ${files.length})` : ""}…`);
      try {
        await api.upload(file, target || library?.collections.find(item => item.shared)?.collection_id || "", signal);
        note(`${file.name} was added and is being processed.`);
      } catch (error) {
        if (signal.aborted) return;
        note(`${file.name}: ${message(error)}`, true);
        onError(error);
      }
      await load();
    }
    setBusy("");
  }

  async function remove(document: LibraryDocument) {
    if (!window.confirm(`Delete “${document.name}”? Its text is erased and cannot be recovered.`)) return;
    setNotes([]);
    try {
      await api.post("/api/documents/delete", {document_id: document.document_id}, mounted.current.signal);
      note(`${document.name} was deleted.`);
    } catch (error) {
      if (mounted.current.signal.aborted) return;
      note(`${document.name}: ${message(error)}`, true);
      onError(error);
    }
    await load();
  }

  const shown = library?.collections.filter(item => item.shared || item.documents.length) ?? [];
  return <main className="library"><h1>Documents</h1>
    {library?.can_upload && <section className={`upload${dragging ? " dragging" : ""}`} aria-label="Add documents"
      onDragOver={event => { event.preventDefault(); setDragging(true); }} onDragLeave={() => setDragging(false)}
      onDrop={event => { event.preventDefault(); setDragging(false); void upload([...event.dataTransfer.files]); }}>
      <div><strong>Drop files here</strong><p className="muted">PDF, Word, text, Markdown or CSV. A file with the same name replaces the old one.</p></div>
      {library.collections.length > 1 && <label>Add to<select value={target} disabled={!!busy}
        onChange={event => setTarget(event.target.value)}>
        {library.collections.map(item => <option key={item.collection_id} value={item.shared ? "" : item.collection_id}>{title(item)}</option>)}
      </select></label>}
      <label className={`button${busy ? " disabled" : ""}`}>Choose files<input type="file" multiple className="visually-hidden"
        accept=".pdf,.docx,.txt,.md,.markdown,.csv" disabled={!!busy} onChange={event => {
          const files = [...event.target.files ?? []]; event.target.value = ""; void upload(files); }} /></label>
    </section>}
    <div role="status">{busy && <p className="status">{busy}</p>}
      {notes.map((item, index) => <p key={index} className={item.failed ? "notice failed" : "notice"}>{item.text}</p>)}</div>
    {!library && !notes.length && <p className="muted">Loading documents…</p>}
    {shown.map(item => <section key={item.collection_id} className="collection"><div className="section-heading">
      <h2>{title(item)}</h2><span>{item.documents.length} {item.documents.length === 1 ? "document" : "documents"}</span></div>
      {item.documents.length ? <div className="table-scroll"><table><thead><tr><th>Name</th><th>Status</th><th>Added</th>
        {library?.can_upload && <th><span className="visually-hidden">Actions</span></th>}</tr></thead>
        <tbody>{item.documents.map(document => <Row key={document.document_id} document={document}
          onDelete={library?.can_upload ? () => void remove(document) : undefined} />)}</tbody></table></div>
        : <p className="muted">{library?.can_upload ? "Nothing here yet. Add your first file above."
          : "Nothing here yet. An administrator can add documents."}</p>}
    </section>)}
  </main>;
}
