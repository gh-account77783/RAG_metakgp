export class ApiError extends Error {
  readonly code: string;
  readonly status: number;
  constructor(code: string, message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
  }
}

const AUTHENTICATION_ERRORS = new Set([
  "authentication_required", "authentication_expired", "authorization_revoked",
]);

export function isAuthenticationLoss(error: unknown): error is ApiError {
  return error instanceof ApiError && error.status === 401 && AUTHENTICATION_ERRORS.has(error.code);
}

function csrf(): string {
  const value = document.cookie.split("; ").find(item => item.startsWith("graphmind_csrf="));
  return decodeURIComponent(value?.slice("graphmind_csrf=".length) ?? "");
}

export class ApiClient {
  private renewal: Promise<void> | null = null;
  private readonly fetcher: typeof fetch;
  private readonly token: () => string;
  constructor(fetcher: typeof fetch = globalThis.fetch.bind(globalThis), token: () => string = csrf) {
    this.fetcher = fetcher;
    this.token = token;
  }

  private send(path: string, method: string, body?: unknown, signal?: AbortSignal,
               extra: Record<string, string> = {}): Promise<Response> {
    if (!path.startsWith("/") || path.startsWith("//")) throw new Error("A same-origin path is required");
    signal?.throwIfAborted();
    const file = body instanceof Blob;
    return this.fetcher(path, {method, credentials: "same-origin", redirect: "error", signal,
      headers: method === "POST" ? {"Content-Type": file ? "application/octet-stream" : "application/json",
        "X-GraphMind-CSRF": this.token(), ...extra} : {},
      ...(body === undefined ? {} : {body: file ? body : JSON.stringify(body)})});
  }

  private async error(response: Response): Promise<ApiError> {
    let payload: {error?: string; message?: string} = {};
    try { payload = await response.clone().json(); } catch { /* A proxy may return a non-JSON error. */ }
    return new ApiError(payload.error ?? "request_failed", payload.message ?? "Request failed. Please retry.", response.status);
  }

  async refresh(): Promise<void> {
    if (!this.renewal) {
      this.renewal = (async () => {
        const response = await this.send("/auth/refresh", "POST", {});
        if (!response.ok) throw await this.error(response);
      })().finally(() => { this.renewal = null; });
    }
    return this.renewal;
  }

  async request(path: string, method: string, body?: unknown, signal?: AbortSignal,
                extra?: Record<string, string>): Promise<Response> {
    let response = await this.send(path, method, body, signal, extra);
    // Only authentication_required is returned before reader/model execution.
    // Never replay revoked, failed or timed-out model work.
    if (response.status === 401 && path !== "/auth/refresh") {
      const problem = await this.error(response);
      if (problem.code === "authentication_required") {
        await this.refresh();
        signal?.throwIfAborted();
        response = await this.send(path, method, body, signal, extra);
      }
    }
    if (!response.ok) throw await this.error(response);
    return response;
  }

  async post<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
    return (await this.request(path, "POST", body, signal)).json();
  }

  /** The name travels in a header, so it stays out of addresses and logs. */
  async upload<T>(file: File, collectionId: string, signal?: AbortSignal): Promise<T> {
    return (await this.request(`/api/upload?collection_id=${encodeURIComponent(collectionId)}`, "POST", file, signal,
      {"X-GraphMind-Filename": encodeURIComponent(file.name)})).json();
  }
}
