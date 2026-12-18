// serve HTTP API 客户端（完整对齐 flowing.interfaces.serve.SERVE_ENDPOINTS）。

export interface AgentInfo {
  agent_id: string;
  agent_type?: string;
  name?: string | null;
  parent_agent_id?: string | null;
  created_at?: string | null;
  active?: boolean;
  last_reply?: string;
  modified_at?: string | null;
}

export interface ContentBlock {
  type: string;
  id?: string;
  text?: string;
  thinking?: string;
  signature?: string | null;
  name?: string;
  args?: unknown;
  data?: unknown;
  mime_type?: string;
}

export interface UsageInfo {
  input_tokens?: number;
  output_tokens?: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  total_tokens?: number;
  [key: string]: unknown;
}

export interface Message {
  id: string;
  parent_id: string | null;
  kind: string; // user / provider / tool / event / system / ...
  content: ContentBlock[];
  tool_call_id?: string | null;
  tool_status?: string | null;
  turn_end?: boolean;
  partial?: boolean;
  synthetic?: boolean;
  source?: string;
  tags?: string[];
  priority?: number;
  timestamp?: string | null;
  usage?: UsageInfo | null;
}

export interface TreeNode {
  id: string;
  parent_id?: string | null;
  kind: string;
  head: boolean;
  active?: boolean;
  turn_end?: boolean;
  tool_status?: string | null;
  tool_calls?: string[];
  timestamp?: string | null;
  preview: string;
  children: TreeNode[];
}

export interface Tree {
  head: string | null;
  roots: TreeNode[];
}

export interface ContextUsage {
  tokens: number;
  usage_ratio: number | null;
  context_window: number | null;
  measured?: number;
  estimated?: number;
  anchor_message_id?: string | null;
}

export interface AgentStatus {
  model_tag?: string | null;
  paused?: boolean;
  active_turn?: boolean;
  task_count?: number;
  context_usage?: ContextUsage | null;
  [key: string]: unknown;
}

export interface BackgroundTask {
  task_id: string;
  done: boolean;
  cancelled: boolean;
}

export interface CommandSpec {
  name: string;
  aliases?: string[];
  usage: string;
  scope: "runtime" | "agent" | "shell" | string;
  summary: string;
}

export interface ReadyEvent {
  agent_id: string;
  head: string | null;
  busy: boolean;
  paused: boolean;
  model_tag: string | null;
  context_usage: ContextUsage | null;
  task_count: number;
}

export interface TurnEndEvent {
  status: string;
  aborted?: boolean;
  head?: string | null;
  usage?: ContextUsage | null;
}

export interface DebugAttr {
  name: string;
  origin: "property" | "instance" | "extra" | string;
  value: unknown;
  raw_type: string;
  repr: string;
  editable: boolean;
  json_editable: boolean;
  is_private: boolean;
  deletable: boolean;
}

export interface DebugEvalResult {
  ok: boolean;
  expr: string;
  context?: "agent" | "runtime";
  value?: unknown;
  raw_type?: string;
  repr?: string;
  error?: string;
}

export interface DebugSnapshot {
  meta: {
    agent_id: string;
    agent_type?: string | null;
    head: string | null;
    busy: boolean;
    paused: boolean;
    message_count: number;
    task_count: number;
    model_tag?: string | null;
    state_bag_names: string[];
  };
  state: Record<string, unknown>;
  state_bags: Record<string, Record<string, unknown>>;
  attributes: DebugAttr[];
  watches: DebugEvalResult[];
}

export class ApiError extends Error {
  status: number;
  code?: string;
  constructor(status: number, message: string, code?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

async function parseError(resp: Response): Promise<ApiError> {
  const code = resp.headers.get("X-Error-Code") || undefined;
  let message = `${resp.status} ${resp.statusText}`;
  try {
    const data = await resp.json();
    if (data && typeof data.error === "string") {
      message = data.error;
    }
  } catch {
    // non-json error body
  }
  return new ApiError(resp.status, message, code);
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init);
  if (!resp.ok) throw await parseError(resp);
  return (await resp.json()) as T;
}

const enc = encodeURIComponent;

export const api = {
  agents: (active?: boolean) =>
    requestJson<AgentInfo[]>(
      active === undefined ? "/agents" : `/agents?active=${active ? "true" : "false"}`,
    ),

  createAgent: (payload: { agent_type?: string; args?: Record<string, unknown> } = {}) =>
    requestJson<{ agent_id: string }>("/agents", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),

  renameAgent: (id: string, name: string | null) =>
    requestJson<{ agent_id: string; name: string | null }>(`/agents/${enc(id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    }),

  messages: async (id: string, opts?: { limit?: number; before?: string }) => {
    const qs = new URLSearchParams();
    if (opts?.limit) qs.set("limit", String(opts.limit));
    if (opts?.before) qs.set("before", opts.before);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    const resp = await fetch(`/agents/${enc(id)}/messages${suffix}`);
    if (!resp.ok) throw await parseError(resp);
    const items = (await resp.json()) as Message[];
    const hasMore = resp.headers.get("X-Has-More") === "true";
    return { items, hasMore };
  },

  tree: (id: string) => requestJson<Tree>(`/agents/${enc(id)}/tree`),

  models: (id: string) =>
    requestJson<{ current: string | null; model_tags: string[] }>(`/agents/${enc(id)}/models`),

  setModel: (id: string, tag: string) =>
    requestJson<{ model_tag: string }>(`/agents/${enc(id)}/model`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model_tag: tag }),
    }),

  status: (id: string) => requestJson<AgentStatus>(`/agents/${enc(id)}/status`),

  send: (id: string, text: string, opts?: { requestId?: string; wait?: boolean }) => {
    const wait = opts?.wait ?? true;
    const qs = wait ? "" : "?wait=false";
    return requestJson<{ message_id?: string; final_text?: string; status?: string; request_id?: string }>(
      `/agents/${enc(id)}/message${qs}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          ...(opts?.requestId ? { request_id: opts.requestId } : {}),
        }),
      },
    );
  },

  command: (id: string, line: string) =>
    requestJson<{ lines: string[] }>(`/agents/${enc(id)}/command`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ line }),
    }),

  commands: () => requestJson<CommandSpec[]>("/commands"),

  cancel: (id: string) =>
    requestJson<{ status: string }>(`/agents/${enc(id)}/cancel`, { method: "POST" }),

  abort: (id: string) =>
    requestJson<{ status: string }>(`/agents/${enc(id)}/abort`, { method: "POST" }),

  pause: (id: string, recursive = false) =>
    requestJson<{ paused: boolean }>(`/agents/${enc(id)}/pause?recursive=${recursive}`, {
      method: "POST",
    }),

  resume: (id: string, recursive = false) =>
    requestJson<{ paused: boolean }>(`/agents/${enc(id)}/resume?recursive=${recursive}`, {
      method: "POST",
    }),

  rewind: (id: string, messageId: string) =>
    requestJson<{ head: string | null }>(`/agents/${enc(id)}/rewind`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message_id: messageId }),
    }),

  tasks: (id: string) => requestJson<BackgroundTask[]>(`/agents/${enc(id)}/tasks`),

  cancelTask: (id: string, taskId: string) =>
    requestJson<{ status: string }>(`/agents/${enc(id)}/tasks/${enc(taskId)}/cancel`, {
      method: "POST",
    }),

  exportUrl: (id: string, format: "md" | "jsonl", download = true) =>
    `/agents/${enc(id)}/export?format=${format}${download ? "&download=1" : ""}`,

  snapshot: () => requestJson<unknown>("/snapshot"),

  debugInspect: (id: string, opts?: { includePrivate?: boolean; watches?: string[] }) => {
    const qs = new URLSearchParams();
    if (opts?.includePrivate) qs.set("private", "true");
    for (const w of opts?.watches || []) qs.append("watch", w);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return requestJson<DebugSnapshot>(`/agents/${enc(id)}/debug${suffix}`);
  },

  debugMutate: (
    id: string,
    payload: {
      scope: "auto" | "state" | "state_bag" | "extra" | "attr";
      key: string;
      value?: unknown;
      op?: "set" | "delete";
      bag?: string;
    },
  ) =>
    requestJson<{ ok: boolean; scope: string; key: string; value?: unknown; deleted?: boolean; repr?: string }>(
      `/agents/${enc(id)}/debug`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
    ),

  debugEval: (id: string, expr: string, context: "agent" | "runtime" = "agent") =>
    requestJson<DebugEvalResult>(`/agents/${enc(id)}/debug/eval`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expr, context }),
    }),

  debugEvalBatch: (id: string, expressions: string[], context: "agent" | "runtime" = "agent") =>
    requestJson<{ results: DebugEvalResult[] }>(`/agents/${enc(id)}/debug/eval`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expressions, context }),
    }),
};
