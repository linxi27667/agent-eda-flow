/**
 * Loopback Studio API client using meta-injected `X-AEF-Token`.
 */

export function getSessionToken(): string {
  const el = document.querySelector('meta[name="aef-token"]');
  return el?.getAttribute("content") || "";
}

async function requestJson<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  const token = getSessionToken();
  if (token) headers["X-AEF-Token"] = token;
  const init: RequestInit = { method, headers, cache: "no-store" };
  if (body !== undefined && method !== "GET") {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const resp = await fetch(path, init);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(String((data as Record<string, unknown>)?.error || `HTTP ${resp.status}`));
  }
  return data as T;
}

export type PluginRpcMethod =
  | "jlc_search"
  | "jlc_batch_resolve"
  | "canvas_inspect_board"
  | "canvas_query_signal"
  | "canvas_highlight_nets"
  | "canvas_capture_viewport"
  | "canvas_apply_explicit_patch";

export interface PluginRpcEnvelope<T = Record<string, any>> {
  ok: boolean;
  method: PluginRpcMethod;
  result: T;
}

export interface SignalTraceParams {
  net?: string;
  pin?: string;
  hops?: number;
  limit?: number;
  board_path?: string;
}

export async function callPluginRpc<T = Record<string, any>>(
  method: PluginRpcMethod,
  params: Record<string, any> = {},
  timeoutS = 15,
): Promise<PluginRpcEnvelope<T>> {
  return requestJson<PluginRpcEnvelope<T>>("POST", "/api/plugin/rpc/call", {
    method,
    params,
    timeout_s: timeoutS,
  });
}

export async function traceSignal(
  projectId: string,
  params: SignalTraceParams,
): Promise<Record<string, any>> {
  return requestJson<Record<string, any>>(
    "POST",
    `/api/projects/${encodeURIComponent(projectId)}/signal`,
    params,
  );
}

export const studioApi = {
  getMeta: () => requestJson<Record<string, any>>("GET", "/api/meta"),
  getProfiles: () => requestJson<Record<string, any>>("GET", "/api/profiles"),
  saveProfiles: (payload: Record<string, any>) => requestJson<Record<string, any>>("PUT", "/api/profiles", payload),
  probeProfile: (profileId: string) =>
    requestJson<Record<string, any>>("POST", `/api/profiles/${encodeURIComponent(profileId)}/probe`, {}),
  getWebhook: () => requestJson<Record<string, any>>("GET", "/api/settings/webhook"),
  saveWebhook: (payload: Record<string, any>) =>
    requestJson<Record<string, any>>("PUT", "/api/settings/webhook", payload),
  listProjects: () => requestJson<{ ok: boolean; projects: Record<string, any>[] }>("GET", "/api/projects"),
  createProject: (name: string, projectDir?: string) =>
    requestJson<{ ok: boolean; project: Record<string, any> }>("POST", "/api/projects", {
      name,
      project_dir: projectDir || null,
    }),
  getProject: (id: string) =>
    requestJson<{ ok: boolean; project: Record<string, any> }>("GET", `/api/projects/${encodeURIComponent(id)}`),
  sendChat: (id: string, message: string) =>
    requestJson<Record<string, any>>("POST", `/api/projects/${encodeURIComponent(id)}/chat`, { message }),
  cancelTurn: (id: string) =>
    requestJson<Record<string, any>>("POST", `/api/projects/${encodeURIComponent(id)}/cancel`, {}),
  setMode: (id: string, mode: "free" | "strict") =>
    requestJson<Record<string, any>>("POST", `/api/projects/${encodeURIComponent(id)}/mode`, { mode }),
  compactContext: (id: string) =>
    requestJson<Record<string, any>>("POST", `/api/projects/${encodeURIComponent(id)}/compact`, {}),
  decideGate: (id: string, action: "approve" | "revise" | "reject", planHash: string, note: string) =>
    requestJson<Record<string, any>>("POST", `/api/projects/${encodeURIComponent(id)}/gate/${action}`, {
      plan_hash: planHash,
      note,
    }),
  listArtifacts: (id: string) =>
    requestJson<{ ok: boolean; artifacts: Record<string, any>[] }>(
      "GET",
      `/api/projects/${encodeURIComponent(id)}/artifacts`,
    ),
  artifactFileUrl: (id: string, absOrRelPath: string) => {
    const q = new URLSearchParams({ path: absOrRelPath, token: getSessionToken() });
    return `/api/projects/${encodeURIComponent(id)}/artifacts/file?${q.toString()}`;
  },
  openInEasyEda: (id: string) =>
    requestJson<Record<string, any>>("POST", `/api/projects/${encodeURIComponent(id)}/open-in-easyeda`, {}),
  traceSignal: (id: string, params: SignalTraceParams) => traceSignal(id, params),
  queryPartFacts: (q: string) =>
    requestJson<{ ok: boolean; facts: Record<string, any>[] }>(
      "GET",
      `/api/part-facts?q=${encodeURIComponent(q)}`,
    ),
  savePartFact: (fact: Record<string, any>) =>
    requestJson<Record<string, any>>("POST", "/api/part-facts", fact),
  getPluginStatus: () => requestJson<Record<string, any>>("GET", "/api/plugin/status"),
  callPluginRpc,
  queryCanvasSignal: (params: { nets?: string[]; pins?: string[] }, timeoutS = 15) =>
    callPluginRpc("canvas_query_signal", params, timeoutS),
  queuePluginAction: (action: string, params: Record<string, any>, projectId?: string) =>
    requestJson<Record<string, any>>("POST", "/api/plugin/actions", {
      action,
      params,
      project_id: projectId || "",
    }),
};
