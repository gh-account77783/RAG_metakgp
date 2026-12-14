import React from "react";
import { createRoot } from "react-dom/client";
import { ApiClient, ApiError, isAuthenticationLoss } from "./api";
import { AdminPage } from "./admin";
import { DocumentsPage } from "./documents";
import { AnswerPanel, DocumentPicker, EnginePicker, SourcePanel } from "./components";
import type { Preview } from "./components";
import type { Answer, Catalog, Citation, EngineId } from "./types";
import "./style.css";

const api = new ApiClient();
const message = (error: unknown) => error instanceof ApiError ? error.message : "Request failed. Please retry.";

function AskPage({active, signedOut, onSignedOut}: {active: boolean; signedOut: boolean; onSignedOut: () => void}) {
  const [catalog, setCatalog] = React.useState<Catalog | null>(null);
  const [engineId, setEngineId] = React.useState<EngineId>("graphmind");
  const [selected, setSelected] = React.useState<string[]>([]);
  const [question, setQuestion] = React.useState("");
  const [useGraph, setUseGraph] = React.useState(true);
  const [answer, setAnswer] = React.useState<Answer | null>(null);
  const [status, setStatus] = React.useState("Loading documents…");
  const [busy, setBusy] = React.useState(false);
  const [seconds, setSeconds] = React.useState(0);
  const [preview, setPreview] = React.useState<Preview | null>(null);
  const [sourceBusy, setSourceBusy] = React.useState(false);
  const work = React.useRef<{id: number; controller?: AbortController}>({id: 0});
  const sourceWork = React.useRef<{id: number; controller?: AbortController; url?: string}>({id: 0});
  const engine = catalog?.engines.find(item => item.engine_id === engineId);

  function clearSource() {
    sourceWork.current.controller?.abort();
    if (sourceWork.current.url) URL.revokeObjectURL(sourceWork.current.url);
    sourceWork.current = {id: sourceWork.current.id + 1};
    setPreview(null); setSourceBusy(false);
  }
  function cancel() {
    work.current.controller?.abort();
    work.current = {id: work.current.id + 1};
    setBusy(false);
  }
  function reset() { cancel(); clearSource(); setAnswer(null); }
  function failed(error: unknown) {
    if (isAuthenticationLoss(error)) onSignedOut();
    setStatus(message(error));
  }

  // Documents can change on the other page, so look again on every return.
  React.useEffect(() => {
    if (!active || signedOut) return;
    const controller = new AbortController();
    api.post<Catalog>("/api/catalog", {}, controller.signal).then(value => {
      const usable = (id: EngineId) => value.engines.some(item => item.engine_id === id && item.implemented && item.available);
      const ready = (id: EngineId) => value.documents.some(document => document.engines[id].ready);
      const first = value.engines.find(item => usable(item.engine_id) && ready(item.engine_id)) ??
        value.engines.find(item => usable(item.engine_id));
      setEngineId(current => usable(current) && ready(current) ? current : first?.engine_id ?? current);
      setSelected(current => current.filter(id => value.documents.some(document => document.document_id === id)));
      if (!catalog) setStatus("Ready");
      setCatalog(value);
    }).catch(error => { if (!controller.signal.aborted) failed(error); });
    return () => controller.abort();
  }, [active, signedOut]);
  // Protected text must not stay on screen once access ends.
  React.useEffect(() => { if (signedOut) reset(); }, [signedOut]);
  React.useEffect(() => () => { work.current.controller?.abort(); sourceWork.current.controller?.abort();
    if (sourceWork.current.url) URL.revokeObjectURL(sourceWork.current.url); }, []);
  React.useEffect(() => {
    if (!busy) return;
    setSeconds(0);
    const timer = setInterval(() => setSeconds(value => value + 1), 1000);
    return () => clearInterval(timer);
  }, [busy]);

  async function ask(event: React.FormEvent) {
    event.preventDefault();
    if (!question.trim() || busy || !canAsk) return;
    reset();
    const controller = new AbortController();
    const id = work.current.id;
    work.current.controller = controller;
    setBusy(true); setStatus("Finding evidence and preparing an answer…");
    try {
      const result = await api.post<Answer>("/api/ask", {question, engine_id: engineId, document_ids: selected, use_graph: useGraph}, controller.signal);
      if (id !== work.current.id || controller.signal.aborted) return;
      if (!["answer", "insufficient_evidence"].includes(result.outcome) || !Array.isArray(result.citations))
        throw new Error("Invalid answer response");
      setAnswer(result); setStatus(result.outcome === "answer" ? "Answered" : "No supported answer");
    } catch (error) { if (!controller.signal.aborted && id === work.current.id) failed(error); }
    finally { if (id === work.current.id) setBusy(false); }
  }

  async function openSource(source: Citation) {
    clearSource();
    const controller = new AbortController();
    const id = sourceWork.current.id;
    sourceWork.current.controller = controller;
    setSourceBusy(true);
    const base = `/documents/${encodeURIComponent(source.document_id)}`;
    try {
      const response = await api.request(base + (source.page_number ? `/pages/${source.page_number}` : "") +
        `?version_id=${encodeURIComponent(source.version_id)}`, "GET", undefined, controller.signal);
      if (source.page_number) {
        if (!response.headers.get("content-type")?.startsWith("image/png")) throw new Error("Invalid page response");
        const blob = await response.blob();
        if (id !== sourceWork.current.id || controller.signal.aborted) return;
        const url = URL.createObjectURL(blob); sourceWork.current.url = url;
        setPreview({source, imageUrl: url});
      } else {
        const text = await response.text();
        if (id === sourceWork.current.id && !controller.signal.aborted) setPreview({source, text});
      }
    } catch (error) { if (!controller.signal.aborted && id === sourceWork.current.id) failed(error); }
    finally { if (id === sourceWork.current.id) setSourceBusy(false); }
  }

  async function download() {
    if (!preview) return;
    const {source} = preview;
    const controller = new AbortController();
    sourceWork.current.controller?.abort();
    sourceWork.current.controller = controller;
    const id = sourceWork.current.id;
    try {
      const response = await api.request(`/documents/${encodeURIComponent(source.document_id)}/original?version_id=${encodeURIComponent(source.version_id)}`, "GET", undefined, controller.signal);
      const blob = await response.blob();
      if (id !== sourceWork.current.id || controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a"); anchor.href = url; anchor.download = source.display_name;
      anchor.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) { if (!controller.signal.aborted && id === sourceWork.current.id) failed(error); }
  }

  const readyCount = catalog?.documents.filter(item => item.engines[engineId].ready).length ?? 0;
  const canAsk = !!engine?.available && readyCount > 0 && (!engine.requires_document || selected.length === 1) && !signedOut;
  const nothing = !!catalog && !catalog.documents.length;
  return <div className="reader-layout" hidden={!active}><nav className="selection-panel" aria-label="Search options">
      <EnginePicker engines={catalog?.engines ?? []} value={engineId} onChange={value => {
        reset(); setEngineId(value); setSelected([]); setStatus("Ready");
      }} />
      <DocumentPicker documents={catalog?.documents ?? []} engine={engine} selected={selected} onChange={value => {
        reset(); setSelected(value); setStatus("Ready");
      }} />
    </nav><main className="workspace"><form id="ask-form" onSubmit={event => void ask(event)}>
      <label htmlFor="question">Question</label><textarea id="question" maxLength={2000} required value={question}
        disabled={signedOut} readOnly={busy} onChange={event => setQuestion(event.target.value)}
        onKeyDown={event => { if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) void ask(event); }}
        placeholder="What would you like to know?" />
      {engineId === "graphmind" && <label className="option"><input type="checkbox" checked={useGraph}
        disabled={busy} onChange={event => setUseGraph(event.target.checked)} /> Also follow connected facts</label>}
      <div className="actions"><button type="submit" disabled={!canAsk || busy || !question.trim()}>Ask</button>
        {busy && <button type="button" className="secondary" onClick={() => { cancel(); setStatus("Cancelled"); }}>Cancel</button>}
        <button type="button" className="secondary" onClick={() => { reset(); setQuestion(""); setStatus("Ready"); }}>Clear</button></div>
    </form><p className="status"><span id="status" role="status">{nothing
        ? "No documents yet. An administrator can add them on the Documents page." : status}</span>
      {busy && <span aria-hidden="true"> {seconds} s</span>}</p>
      <AnswerPanel answer={answer} onSource={source => void openSource(source)} />
    </main><SourcePanel preview={preview} loading={sourceBusy} onClose={clearSource} onDownload={() => void download()} /></div>;
}

type Page = "ask" | "documents" | "admin";

function App({email, admin}: {email: string; admin: boolean}) {
  const [page, setPage] = React.useState<Page>("ask");
  const [session, setSession] = React.useState<"open" | "closing" | "ended">("open");
  const [problem, setProblem] = React.useState("");

  async function logout() {
    setSession("closing"); setProblem("");  // Clears protected text straight away.
    try { await api.post("/logout", {}); location.replace("/"); }
    catch (error) {
      setSession("open");
      setProblem("Sign-out could not be confirmed. Please retry. " + message(error));
    }
  }
  const onError = (error: unknown) => { if (isAuthenticationLoss(error)) setSession("ended"); };
  const tab = (id: Page, text: string) => <button type="button" className="tab"
    aria-current={page === id ? "page" : undefined} onClick={() => setPage(id)}>{text}</button>;
  return <div className="reader-shell"><header className="reader-header"><a className="brand" href="/">GraphMind</a>
    <nav className="tabs" aria-label="Pages">{tab("ask", "Ask")}{tab("documents", "Documents")}
      {admin && tab("admin", "Admin")}</nav>
    <div className="identity"><span>{email}</span>
    <button type="button" className="secondary small" onClick={() => void logout()}>Sign out</button></div></header>
    {problem && <p className="notice failed" role="alert">{problem}</p>}
    {session === "ended" && <p className="notice">You are signed out. <a href="/login">Sign in again</a></p>}
    <AskPage active={page === "ask"} signedOut={session !== "open"} onSignedOut={() => setSession("ended")} />
    {page === "documents" && session === "open" && <DocumentsPage api={api} message={message} onError={onError} />}
    {page === "admin" && session === "open" && <AdminPage api={api} message={message} onError={onError} />}
  </div>;
}

const mount = document.getElementById("graphmind-root");
if (mount) createRoot(mount).render(<App email={mount.dataset.email ?? ""} admin={mount.dataset.admin === "yes"} />);
const resume = document.getElementById("resume");
if (resume) void api.refresh().then(() => {
  const target = new URL(resume.dataset.returnTo ?? "/", location.origin);
  if (target.origin !== location.origin) throw new Error("Invalid return path");
  location.replace(target.pathname + target.search);
}).catch(() => {
  const status = document.getElementById("status");
  if (status) status.textContent = "Session renewal failed. Retry or sign in again.";
});
