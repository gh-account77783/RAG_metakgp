import React from "react";
import type { ApiClient } from "./api";
import { reason } from "./documents";
import type { Overview } from "./types";

const SERVICES: Record<string, string> = {
  "storage-capacity": "Disk space", "private-files": "Uploaded files", chroma: "Search index", neo4j: "Graph",
  embedding: "Search model", "hash-embedding": "Search model", "answer-provider": "Answer model",
  reranker: "Ranking model", "local-reranker": "Ranking model", "bedrock-reranker": "Ranking model",
  "nvidia-reranker": "Ranking model", "cohere-reranker": "Ranking model", redis: "Remembered answers",
};
const USES: Record<string, string> = {
  answers: "Answering", checks: "Checking answers", search: "Searching", ranking: "Ranking what was found", facts: "Connecting facts",
};

function Badge({good, yes, no}: {good: boolean; yes: string; no: string}) {
  return <span className={`badge ${good ? "ready" : "failed"}`}>{good ? yes : no}</span>;
}

function Table({head, rows}: {head: string[]; rows: React.ReactNode[][]}) {
  return <div className="table-scroll"><table><thead><tr>{head.map(text => <th key={text}>{text}</th>)}</tr></thead>
    <tbody>{rows.map((row, index) => <tr key={index}>{row.map((cell, column) => <td key={column}>{cell}</td>)}</tr>)}</tbody>
  </table></div>;
}

export function AdminPage({api, message, onError}: {
  api: ApiClient; message: (error: unknown) => string; onError: (error: unknown) => void;
}) {
  const [found, setFound] = React.useState<Overview | null>(null);
  const [problem, setProblem] = React.useState("");
  const [round, setRound] = React.useState(0);
  const [busy, setBusy] = React.useState(false);
  const [switching, setSwitching] = React.useState(false);
  async function change(what: "facts" | "checks", on: boolean) {
    setSwitching(true);
    try { await api.post(`/api/admin/${what}`, {on}); setRound(value => value + 1); }
    catch (error) { onError(error); setProblem(message(error)); }
    finally { setSwitching(false); }
  }
  React.useEffect(() => {
    const controller = new AbortController();
    setBusy(true);
    api.post<Overview>("/api/admin", {}, controller.signal).then(value => { setFound(value); setProblem(""); })
      .catch(error => { if (!controller.signal.aborted) { onError(error); setProblem(message(error)); } })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [round]);

  const {files, facts, checks, people} = found ?? {};
  return <main className="library"><div className="section-heading"><h1>Admin</h1>
      <button type="button" className="secondary small" disabled={busy} onClick={() => setRound(round + 1)}>Refresh</button></div>
    {problem && <p className="notice failed" role="alert">{problem}</p>}
    {!found && !problem && <p className="muted" role="status">Loading…</p>}
    {found && <>
      <section className="collection"><h2>Health</h2>
        <Table head={["Part", "State"]} rows={found.services.map(item => [SERVICES[item.name] ?? item.name,
          <Badge good={item.works} yes="Ready" no="Problem" />])} /></section>
      <section className="collection"><h2>Models</h2>
        {found.models.length ? <><Table head={["Job", "Model", "Runs on"]} rows={found.models.map(item =>
            [USES[item.use] ?? item.use, item.model, item.where === "this computer" ? "This computer" : item.where])} />
          <p className="hint">To test each one, run <code>gm admin models</code> on the server.</p></>
          : <p className="muted">None. Answers are copied sentences.</p>}
        {checks?.configured && !!found.models.length && <p><button type="button" className="secondary small" disabled={switching || busy}
          onClick={() => void change("checks", !checks.on)}>{checks.on ? "Stop checking answers" : "Check answers"}</button>
          <span className="hint"> {checks.on ? <>Each sentence of an answer is checked against its passages
            {found.models.some(item => item.use === "checks") ? "." : ", by the answering model."}</>
            : "Answers are quicker, but their sentences are not checked."}</span></p>}</section>
      <section className="collection"><h2>Documents</h2>
        <p>{files!.ready} ready, {files!.processing} being processed, {files!.failed} failed</p>
        {facts && <p>{facts.on || facts.facts ? <>{facts.facts} connected facts from {facts.done} passages
          {facts.pending ? `, ${facts.pending} passages waiting` : ""}{facts.failed ? `, ${facts.failed} failed` : ""}
          {facts.on ? "" : "; reading new ones is off"}</> : "Connected facts are off"}</p>}
        {facts?.configured && <p><button type="button" className="secondary small" disabled={switching || busy}
          onClick={() => void change("facts", !facts.on)}>{facts.on ? "Stop reading new files" : "Read new files"}</button>
          <span className="hint"> {facts.on ? "New uploads are read into the graph."
            : "Turning it on also reads the files uploaded meanwhile."}</span></p>}
        {!!found.failures.length && <Table head={["Failed file", "Why"]}
          rows={found.failures.map(item => [item.name, reason(item.error_code)])} />}</section>
      <section className="collection"><h2>People and apps</h2>
        {people ? <><Table head={["Name", "Kind", "State"]} rows={[
            ...people.accounts.map(item => [item.email, item.role === "admin" ? "Administrator" : "Reader",
              <Badge good={item.active} yes="Active" no="Off" />]),
            ...people.apps.map(item => [item.name, "App", <Badge good={item.active} yes="Active" no="Off" />])]} />
          <p className="hint">As of {new Date(people.as_of).toLocaleString()}. Add or stop them on the server
            with <code>gm admin accounts</code> and <code>gm admin apps</code>, which also update this list.</p></>
          : <p className="muted">Run <code>gm admin accounts list</code> on the server to show them here.</p>}</section>
    </>}
  </main>;
}
