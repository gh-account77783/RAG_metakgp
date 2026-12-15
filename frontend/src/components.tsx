import React from "react";
import { answerParts, connectionSteps, supportSummary } from "./answer";
import type { Answer, Citation, Engine, EngineId, SourceDocument } from "./types";

export function EnginePicker({engines, value, onChange}: {
  engines: Engine[]; value: EngineId; onChange: (value: EngineId) => void;
}) {
  if (engines.filter(engine => engine.configured).length < 2) return null;
  return <label>Retrieval method<select value={value} onChange={event => onChange(event.target.value as EngineId)}>
    {engines.map(engine => <option key={engine.engine_id} value={engine.engine_id}
      disabled={!engine.implemented || !engine.available}>
      {engine.display_name}{!engine.configured ? " — not configured" : !engine.available ? " — unavailable" : ""}
    </option>)}
  </select></label>;
}

export function DocumentPicker({documents, engine, selected, onChange}: {
  documents: SourceDocument[]; engine?: Engine; selected: string[]; onChange: (value: string[]) => void;
}) {
  const [filter, setFilter] = React.useState("");
  const visible = documents.filter(document => document.display_name.toLocaleLowerCase().includes(filter.toLocaleLowerCase()));
  const key = engine?.engine_id ?? "graphmind";
  return <section className="documents" aria-label="Document selection">
    <div className="section-heading"><h2>Search in</h2><span>{documents.filter(document => document.engines[key].ready).length} ready</span></div>
    <p className="muted">{engine?.requires_document ? "Choose one ready PDF." : selected.length ? `Only the ${selected.length} chosen below (up to 16).` : "All ready documents. Choose some to narrow the search."}</p>
    <input aria-label="Filter documents" type="search" placeholder="Find a document" value={filter}
      onChange={event => setFilter(event.target.value)} />
    <div className="document-list">
      {visible.map(document => <label className="document-row" key={document.document_id}>
        <input type={engine?.max_documents === 1 ? "radio" : "checkbox"} name="documents"
          checked={selected.includes(document.document_id)} disabled={!document.engines[key].ready}
          onChange={event => onChange(engine?.max_documents === 1 ? [document.document_id]
            : event.target.checked ? [...selected, document.document_id].slice(0, 16)
            : selected.filter(identifier => identifier !== document.document_id))} />
        <span>{document.display_name}{!document.engines[key].ready && <small>{document.engines[key].state.replaceAll("_", " ")}</small>}</span>
      </label>)}
      {!visible.length && <p className="muted">No matching documents.</p>}
    </div>
    {selected.length > 0 && <button type="button" className="secondary" onClick={() => onChange([])}>Clear selection</button>}
  </section>;
}

const LABELS = {supported: "Backed by its sources", unsupported: "Not backed by the cited sources", unchecked: "Not checked"};

export function AnswerPanel({answer, onSource}: {answer: Answer | null; onSource: (source: Citation) => void}) {
  if (!answer) return <section className="empty-state"><h2>Ask your documents</h2>
    <p>Every answer shows its sources, and says which sentences were checked against them.</p></section>;
  if (answer.outcome !== "answer") return <section className="answer-panel" aria-label="Answer">
    <h2>No supported answer</h2><p>{answer.answer}</p></section>;
  const parts = answerParts(answer);
  const summary = supportSummary(parts);
  const opener = (number: number) => <button key={number} type="button" className="cite"
    aria-label={`Open source ${number}`} onClick={() => onSource(answer.citations[number - 1])}>{number}</button>;
  return <section className="answer-panel" aria-label="Answer"><h2>Answer</h2>
    <div className="answer-text">{parts.length ? parts.map((part, index) => <React.Fragment key={index}>
      <span className={`sentence ${part.support}`} title={LABELS[part.support]}>{part.text}{part.support !== "supported" &&
        <span className="visually-hidden"> ({LABELS[part.support]})</span>}</span>{part.sources.map(opener)}{" "}
    </React.Fragment>) : answer.answer}</div>
    {parts.length > 0 && <p className={summary.warning ? "check warning" : "check"}>{summary.text}</p>}
    {!!answer.citations.length && <><h3>Sources</h3><ol className="citations">{answer.citations.map(source => {
      const steps = connectionSteps(source);
      return <li key={source.citation_id}><button type="button" className="source-link" onClick={() => onSource(source)}>
        {source.source_title || source.display_name} · {source.locator}</button>
        {steps.length > 0 && <p className="chain">Found through connections: {steps.join(" → ")}</p>}
        <p>{source.excerpt}</p></li>;
    })}</ol></>}
  </section>;
}

export interface Preview {source: Citation; imageUrl?: string; text?: string}
export function SourcePanel({preview, loading, onClose, onDownload}: {
  preview: Preview | null; loading: boolean; onClose: () => void; onDownload: () => void;
}) {
  if (!preview && !loading) return null;
  return <aside className="source-panel" aria-label="Source preview"><div className="section-heading"><h2>Source</h2>
    <button type="button" className="secondary" onClick={onClose}>Close</button></div>
    {loading ? <p role="status">Loading source…</p> : preview && <>
      <h3>{preview.source.display_name}</h3><p className="muted">{preview.source.locator}</p>
      {preview.imageUrl ? <img src={preview.imageUrl} alt={`Original ${preview.source.locator} of ${preview.source.display_name}`} />
        : <pre>{preview.text}</pre>}
      <button type="button" onClick={onDownload}>Download original</button>
    </>}
  </aside>;
}
