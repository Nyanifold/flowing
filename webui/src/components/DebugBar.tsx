import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  BugIcon,
  CheckIcon,
  Columns2Icon,
  EyeIcon,
  PencilIcon,
  PlusIcon,
  RefreshCwIcon,
  Rows2Icon,
  SearchIcon,
  Trash2Icon,
  XIcon,
} from "lucide-react";
import {
  api,
  type DebugAttr,
  type DebugEvalResult,
  type DebugSnapshot,
} from "../api";
import { cn, safeGetStorage, safeSetStorage } from "../utils";

type DebugTab = "state" | "attrs" | "watch";
export type DebugDock = "bottom" | "right";

interface WatchEntry {
  expr: string;
  context: "agent" | "runtime";
}

interface EvalHistoryItem {
  id: number;
  expr: string;
  context: "agent" | "runtime";
  result: DebugEvalResult;
}

const WATCH_PREFIX = "flowing.web.debug.watches.";

function inferType(v: unknown): string {
  if (v === null) return "null";
  if (Array.isArray(v)) return "list";
  return typeof v;
}

function formatEditable(v: unknown): string {
  if (typeof v === "string") return JSON.stringify(v);
  try {
    return JSON.stringify(v, null, 2);
  } catch {
    return String(v);
  }
}

/** 解析用户输入值：优先 JSON.parse；失败则提示用户（避免静默变字符串覆盖数字/布尔）。 */
function parseUserValue(raw: string): { ok: true; value: unknown } | { ok: false; error: string } {
  const s = raw.trim();
  if (s === "") return { ok: true, value: "" };
  try {
    return { ok: true, value: JSON.parse(s) };
  } catch (err) {
    return {
      ok: false,
      error: `Invalid JSON (${(err as Error).message}). Wrap strings in double quotes.`,
    };
  }
}

function loadWatches(agentId: string): WatchEntry[] {
  try {
    const raw = safeGetStorage(WATCH_PREFIX + agentId);
    if (!raw) return [];
    const arr = JSON.parse(raw);
    if (!Array.isArray(arr)) return [];
    return arr.filter(
      (x): x is WatchEntry =>
        x && typeof x.expr === "string" && (x.context === "agent" || x.context === "runtime"),
    );
  } catch {
    return [];
  }
}

function InlineValueEditor({
  initialValue,
  onSave,
  onCancel,
}: {
  initialValue: unknown;
  onSave: (value: unknown) => Promise<void>;
  onCancel: () => void;
}) {
  const [text, setText] = useState(() => formatEditable(initialValue));
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const submit = async () => {
    const parsed = parseUserValue(text);
    if (!parsed.ok) {
      setError(parsed.error);
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await onSave(parsed.value);
    } catch (err) {
      setError((err as Error).message);
      setSaving(false);
    }
  };

  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-start gap-1">
        <textarea
          autoFocus
          rows={typeof initialValue === "object" && initialValue !== null ? 4 : 1}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              e.stopPropagation();
              onCancel();
            } else if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
          className="mono min-w-0 flex-1 resize-y rounded border border-[var(--ring)] bg-[var(--surface)] px-1.5 py-0.5 text-[11px] outline-none"
        />
        <button
          type="button"
          disabled={saving}
          onClick={submit}
          title="Save (Enter)"
          className="flex size-6 shrink-0 items-center justify-center rounded bg-[var(--primary)] text-[var(--primary-foreground)] hover:opacity-90 disabled:opacity-50"
        >
          <CheckIcon className="size-3" />
        </button>
        <button
          type="button"
          onClick={onCancel}
          title="Cancel (Esc)"
          className="flex size-6 shrink-0 items-center justify-center rounded border border-[var(--border)] text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
        >
          <XIcon className="size-3" />
        </button>
      </div>
      {error && <span className="text-[10.5px] text-[var(--destructive)]">{error}</span>}
    </div>
  );
}

export function DebugBar({
  open,
  dock,
  onDockChange,
  onClose,
  agentId,
  refreshSignal,
  onStatusChanged,
  onNotify,
}: {
  open: boolean;
  dock: DebugDock;
  onDockChange: (dock: DebugDock) => void;
  onClose: () => void;
  agentId: string | null;
  refreshSignal: number;
  onStatusChanged: () => void;
  onNotify: (kind: "error" | "success" | "info", message: string) => void;
}) {
  const [tab, setTab] = useState<DebugTab>("state");
  const [data, setData] = useState<DebugSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [pollMs, setPollMs] = useState<number>(2000);
  const [includePrivate, setIncludePrivate] = useState(false);
  const [filter, setFilter] = useState("");
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [changedKeys, setChangedKeys] = useState<Set<string>>(new Set());
  const prevValuesRef = useRef<Map<string, string>>(new Map());

  // 新增 state / attr 表单
  const [newKey, setNewKey] = useState("");
  const [newVal, setNewVal] = useState("");
  const [newBag, setNewBag] = useState<string>("__default__");

  // Watch & Eval 状态
  const [watches, setWatches] = useState<WatchEntry[]>([]);
  const [watchResults, setWatchResults] = useState<Map<string, DebugEvalResult>>(new Map());
  const [watchInput, setWatchInput] = useState("");
  const [watchCtx, setWatchCtx] = useState<"agent" | "runtime">("agent");
  const [evalInput, setEvalInput] = useState("");
  const [evalCtx, setEvalCtx] = useState<"agent" | "runtime">("agent");
  const [evalHistory, setEvalHistory] = useState<EvalHistoryItem[]>([]);
  const evalIdRef = useRef(1);

  useEffect(() => {
    if (!agentId) {
      setWatches([]);
      setData(null);
      return;
    }
    setWatches(loadWatches(agentId));
    setEditingKey(null);
    setNewBag("__default__");
    prevValuesRef.current.clear();
  }, [agentId]);

  useEffect(() => {
    if (!agentId) return;
    safeSetStorage(WATCH_PREFIX + agentId, JSON.stringify(watches));
  }, [agentId, watches]);

  const markDiffs = useCallback((snap: DebugSnapshot) => {
    const nextMap = new Map<string, string>();
    const changed = new Set<string>();
    const track = (id: string, val: unknown) => {
      const s = (() => {
        try {
          return JSON.stringify(val);
        } catch {
          return String(val);
        }
      })();
      nextMap.set(id, s);
      if (prevValuesRef.current.size > 0 && prevValuesRef.current.has(id) && prevValuesRef.current.get(id) !== s) {
        changed.add(id);
      }
    };
    for (const [k, v] of Object.entries(snap.state)) track(`state:${k}`, v);
    for (const [b, rec] of Object.entries(snap.state_bags)) {
      for (const [k, v] of Object.entries(rec)) track(`bag:${b}:${k}`, v);
    }
    for (const a of snap.attributes) track(`attr:${a.origin}:${a.name}`, a.value);
    prevValuesRef.current = nextMap;
    if (changed.size > 0) {
      setChangedKeys(changed);
      window.setTimeout(() => setChangedKeys(new Set()), 900);
    }
  }, []);

  const refresh = useCallback(async () => {
    if (!agentId || !open) return;
    setLoading(true);
    try {
      const agentWatches = watches.filter((w) => w.context === "agent").map((w) => w.expr);
      const runtimeWatches = watches.filter((w) => w.context === "runtime").map((w) => w.expr);

      const [snap, rtRes] = await Promise.all([
        api.debugInspect(agentId, { includePrivate, watches: agentWatches }),
        runtimeWatches.length > 0
          ? api.debugEvalBatch(agentId, runtimeWatches, "runtime")
          : Promise.resolve({ results: [] as DebugEvalResult[] }),
      ]);
      setData(snap);
      markDiffs(snap);

      const rMap = new Map<string, DebugEvalResult>();
      for (const r of snap.watches || []) rMap.set(`agent:${r.expr}`, r);
      for (const r of rtRes.results || []) rMap.set(`runtime:${r.expr}`, r);
      setWatchResults(rMap);
    } catch (err) {
      onNotify("error", `Debug inspect failed: ${(err as Error).message}`);
    } finally {
      setLoading(false);
    }
  }, [agentId, includePrivate, markDiffs, onNotify, open, watches]);

  // 打开 / 切换 agent / 外部状态变化时刷新
  useEffect(() => {
    if (open && agentId) refresh();
  }, [open, agentId, includePrivate, refreshSignal, refresh]);

  // 定时轮询（正在编辑某字段时暂停覆盖，避免干扰输入）
  useEffect(() => {
    if (!open || !agentId || pollMs <= 0 || editingKey) return;
    const t = window.setInterval(refresh, pollMs);
    return () => window.clearInterval(t);
  }, [agentId, editingKey, open, pollMs, refresh]);

  const mutate = async (payload: Parameters<typeof api.debugMutate>[1]) => {
    if (!agentId) return;
    await api.debugMutate(agentId, payload);
    setEditingKey(null);
    await refresh();
    if (payload.key === "paused" || payload.key === "model_tag") {
      onStatusChanged();
    }
  };

  const addStateOrAttr = async (mode: "state" | "attr") => {
    if (!agentId) return;
    const k = newKey.trim();
    if (!k) return;
    const parsed = parseUserValue(newVal);
    if (!parsed.ok) {
      onNotify("error", parsed.error);
      return;
    }
    try {
      if (mode === "state") {
        if (newBag === "__default__") {
          await mutate({ scope: "state", key: k, value: parsed.value });
        } else {
          await mutate({ scope: "state_bag", bag: newBag, key: k, value: parsed.value });
        }
      } else {
        await mutate({ scope: "attr", key: k, value: parsed.value });
      }
      setNewKey("");
      setNewVal("");
      onNotify("success", `Updated ${k}`);
    } catch (err) {
      onNotify("error", (err as Error).message);
    }
  };

  const addWatch = () => {
    const expr = watchInput.trim();
    if (!expr) return;
    if (watches.some((w) => w.expr === expr && w.context === watchCtx)) {
      setWatchInput("");
      return;
    }
    setWatches((prev) => [...prev, { expr, context: watchCtx }]);
    setWatchInput("");
  };

  const runEval = async () => {
    if (!agentId) return;
    const expr = evalInput.trim();
    if (!expr) return;
    setEvalInput("");
    try {
      const result = await api.debugEval(agentId, expr, evalCtx);
      setEvalHistory((prev) => [
        { id: evalIdRef.current++, expr, context: evalCtx, result },
        ...prev.slice(0, 29),
      ]);
      // eval 可能有副作用，顺带刷新视图
      refresh();
    } catch (err) {
      onNotify("error", (err as Error).message);
    }
  };

  const q = filter.trim().toLowerCase();

  const filteredAttrs = useMemo(() => {
    const list = data?.attributes || [];
    if (!q) return list;
    return list.filter(
      (a) =>
        a.name.toLowerCase().includes(q) ||
        a.repr.toLowerCase().includes(q) ||
        a.origin.toLowerCase().includes(q),
    );
  }, [data, q]);

  const filteredStateEntries = useMemo(() => {
    const entries = Object.entries(data?.state || {});
    if (!q) return entries;
    return entries.filter(([k, v]) => k.toLowerCase().includes(q) || JSON.stringify(v).toLowerCase().includes(q));
  }, [data, q]);

  if (!open) return null;

  const renderValueRow = (
    rowId: string,
    keyName: string,
    val: unknown,
    typeLabel: string,
    repr: string,
    editable: boolean,
    deletable: boolean,
    onSave: (v: unknown) => Promise<void>,
    onDelete?: () => Promise<void>,
    badge?: string,
  ) => {
    const isEditing = editingKey === rowId;
    const isChanged = changedKeys.has(rowId);
    const isBool = typeof val === "boolean" && editable;

    return (
      <div
        key={rowId}
        className={cn(
          "group border-b border-[var(--border)]/60 px-2.5 py-1.5 text-[11.5px] transition-colors last:border-b-0",
          isChanged && "bg-[var(--warning-soft)]",
        )}
      >
        <div className="flex items-start gap-2">
          <div className="flex min-w-[120px] max-w-[180px] shrink-0 items-center gap-1.5 pt-0.5">
            <span className="mono truncate font-medium text-[var(--primary)]" title={keyName}>
              {keyName}
            </span>
            {badge && (
              <span className="shrink-0 rounded bg-[var(--muted)] px-1 text-[9px] uppercase text-[var(--faint)]">
                {badge}
              </span>
            )}
          </div>

          <div className="min-w-0 flex-1">
            {isEditing ? (
              <InlineValueEditor
                initialValue={val}
                onSave={onSave}
                onCancel={() => setEditingKey(null)}
              />
            ) : isBool ? (
              <button
                type="button"
                onClick={() => onSave(!val).catch((e) => onNotify("error", (e as Error).message))}
                className={cn(
                  "mono rounded-full border px-2 py-0.5 text-[10.5px] font-medium transition-colors",
                  val
                    ? "border-[var(--success)]/40 bg-[var(--success)]/15 text-[var(--success)]"
                    : "border-[var(--border)] bg-[var(--muted)] text-[var(--muted-foreground)]",
                )}
              >
                {String(val)}
              </button>
            ) : (
              <div
                className={cn(
                  "mono break-all text-[11px]",
                  editable ? "cursor-pointer hover:text-[var(--foreground)]" : "text-[var(--muted-foreground)]",
                )}
                title={repr}
                onClick={() => editable && setEditingKey(rowId)}
              >
                {typeof val === "object" && val !== null ? JSON.stringify(val) : repr}
              </div>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1 pt-0.5">
            <span className="mono rounded bg-[var(--muted)] px-1 text-[9.5px] text-[var(--faint)]">
              {typeLabel}
            </span>
            {editable && !isEditing && (
              <button
                type="button"
                onClick={() => setEditingKey(rowId)}
                title="Edit value"
                className="hover-reveal rounded p-0.5 text-[var(--muted-foreground)] hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
              >
                <PencilIcon className="size-3" />
              </button>
            )}
            {deletable && onDelete && !isEditing && (
              <button
                type="button"
                onClick={() => onDelete().catch((e) => onNotify("error", (e as Error).message))}
                title="Delete"
                className="hover-reveal rounded p-0.5 text-[var(--muted-foreground)] hover:bg-[var(--destructive-soft)] hover:text-[var(--destructive)]"
              >
                <Trash2Icon className="size-3" />
              </button>
            )}
          </div>
        </div>
      </div>
    );
  };

  return (
    <section
      aria-label="Debug panel"
      className={cn(
        "flex shrink-0 flex-col bg-[var(--surface)]",
        dock === "bottom"
          ? "h-[280px] border-t border-[var(--border)]"
          : "h-full w-[380px] border-l border-[var(--border)] lg:w-[440px]",
      )}
    >
      {/* 工具栏 */}
      <div className="flex flex-wrap items-center gap-2 border-b border-[var(--border)] bg-[var(--surface-raised)] px-3 py-1.5 text-[11.5px]">
        <div className="flex items-center gap-1 font-semibold">
          <BugIcon className="size-3.5 text-[var(--primary)]" />
          <span>Debug</span>
        </div>

        <div className="flex items-center gap-0.5 rounded-md border border-[var(--border)] bg-[var(--surface)] p-0.5">
          {([
            ["state", "State"],
            ["attrs", "Attrs"],
            ["watch", "Watch & Eval"],
          ] as const).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setTab(key)}
              className={cn(
                "rounded px-2 py-0.5 text-[11px]",
                tab === key
                  ? "bg-[var(--accent)] font-medium text-[var(--accent-foreground)]"
                  : "text-[var(--muted-foreground)] hover:text-[var(--foreground)]",
              )}
            >
              {label}
              {key === "watch" && watches.length > 0 && (
                <span className="ml-1 text-[9.5px] text-[var(--primary)]">{watches.length}</span>
              )}
            </button>
          ))}
        </div>

        {tab !== "watch" && (
          <div className="flex items-center gap-1 rounded border border-[var(--border)] bg-[var(--surface)] px-1.5 py-0.5">
            <SearchIcon className="size-3 text-[var(--faint)]" />
            <input
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="Filter…"
              className="w-[100px] bg-transparent text-[11px] outline-none placeholder:text-[var(--faint)] sm:w-[130px]"
            />
          </div>
        )}

        {tab === "attrs" && (
          <label className="flex cursor-pointer items-center gap-1 text-[11px] text-[var(--muted-foreground)]">
            <input
              type="checkbox"
              checked={includePrivate}
              onChange={(e) => setIncludePrivate(e.target.checked)}
              className="size-3"
            />
            <span>_private</span>
          </label>
        )}

        <span className="flex-1" />

        <select
          value={String(pollMs)}
          onChange={(e) => setPollMs(Number(e.target.value))}
          title="Auto-refresh interval"
          className="rounded border border-[var(--border)] bg-[var(--surface)] px-1 py-0.5 text-[10.5px] text-[var(--muted-foreground)] outline-none"
        >
          <option value="0">Manual</option>
          <option value="1000">1s</option>
          <option value="2000">2s</option>
          <option value="5000">5s</option>
        </select>

        <button
          type="button"
          onClick={refresh}
          title="Refresh now"
          className="flex size-6 items-center justify-center rounded text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
        >
          <RefreshCwIcon className={cn("size-3.5", loading && "animate-spin")} />
        </button>

        <button
          type="button"
          onClick={() => onDockChange(dock === "bottom" ? "right" : "bottom")}
          title={dock === "bottom" ? "Dock right" : "Dock bottom"}
          className="flex size-6 items-center justify-center rounded text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
        >
          {dock === "bottom" ? <Columns2Icon className="size-3.5" /> : <Rows2Icon className="size-3.5" />}
        </button>

        <button
          type="button"
          onClick={onClose}
          aria-label="Close debug bar"
          className="flex size-6 items-center justify-center rounded text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
        >
          <XIcon className="size-3.5" />
        </button>
      </div>

      {/* 内容区 */}
      {!agentId ? (
        <div className="flex flex-1 items-center justify-center text-[12px] text-[var(--faint)]">
          Select an agent to inspect its state and attributes.
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col">
          {/* 元信息条 */}
          {data?.meta && (
            <div className="mono flex flex-wrap items-center gap-x-3 gap-y-0.5 border-b border-[var(--border)]/70 bg-[var(--muted)]/35 px-3 py-1 text-[10px] text-[var(--muted-foreground)]">
              <span>id={data.meta.agent_id}</span>
              <span>type={data.meta.agent_type || "?"}</span>
              <span className={cn(data.meta.busy && "text-[var(--primary)] font-semibold")}>
                busy={String(data.meta.busy)}
              </span>
              <span className={cn(data.meta.paused && "text-[var(--warning)] font-semibold")}>
                paused={String(data.meta.paused)}
              </span>
              <span>msgs={data.meta.message_count}</span>
              <span>tasks={data.meta.task_count}</span>
              <span>head={data.meta.head ? data.meta.head.slice(0, 10) : "none"}</span>
            </div>
          )}

          {/* TAB: State */}
          {tab === "state" && (
            <>
              <div className="flex-1 overflow-y-auto">
                <div className="bg-[var(--muted)]/40 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wide text-[var(--faint)]">
                  agent.state (default persistent bag)
                </div>
                {filteredStateEntries.length === 0 ? (
                  <p className="px-3 py-2 text-[11px] text-[var(--faint)]">No keys in default state bag.</p>
                ) : (
                  filteredStateEntries.map(([k, v]) =>
                    renderValueRow(
                      `state:${k}`,
                      k,
                      v,
                      inferType(v),
                      typeof v === "string" ? JSON.stringify(v) : JSON.stringify(v),
                      true,
                      true,
                      (val) => mutate({ scope: "state", key: k, value: val }),
                      () => mutate({ scope: "state", key: k, op: "delete" }),
                    ),
                  )
                )}

                {Object.entries(data?.state_bags || {}).map(([bagName, bagData]) => {
                  const entries = Object.entries(bagData).filter(
                    ([k, v]) => !q || k.toLowerCase().includes(q) || JSON.stringify(v).toLowerCase().includes(q),
                  );
                  return (
                    <div key={bagName} className="mt-1">
                      <div className="border-y border-[var(--border)]/60 bg-[var(--muted)]/40 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wide text-[var(--faint)]">
                        state_bag: {bagName}
                      </div>
                      {entries.length === 0 ? (
                        <p className="px-3 py-2 text-[11px] text-[var(--faint)]">Empty bag.</p>
                      ) : (
                        entries.map(([k, v]) =>
                          renderValueRow(
                            `bag:${bagName}:${k}`,
                            k,
                            v,
                            inferType(v),
                            JSON.stringify(v),
                            true,
                            true,
                            (val) => mutate({ scope: "state_bag", bag: bagName, key: k, value: val }),
                            () => mutate({ scope: "state_bag", bag: bagName, key: k, op: "delete" }),
                          ),
                        )
                      )}
                    </div>
                  );
                })}
              </div>

              {/* 新增 state 键 */}
              <div className="flex flex-wrap items-center gap-1.5 border-t border-[var(--border)] bg-[var(--surface-raised)] px-2.5 py-1.5">
                {data?.meta.state_bag_names && data.meta.state_bag_names.length > 0 && (
                  <select
                    value={newBag}
                    onChange={(e) => setNewBag(e.target.value)}
                    className="rounded border border-[var(--border)] bg-[var(--surface)] px-1.5 py-1 text-[11px] outline-none"
                  >
                    <option value="__default__">state</option>
                    {data.meta.state_bag_names.map((b) => (
                      <option key={b} value={b}>
                        {b}
                      </option>
                    ))}
                  </select>
                )}
                <input
                  value={newKey}
                  onChange={(e) => setNewKey(e.target.value)}
                  placeholder="key"
                  className="mono w-[110px] rounded border border-[var(--input)] bg-[var(--surface)] px-2 py-1 text-[11px] outline-none focus:border-[var(--ring)]"
                />
                <input
                  value={newVal}
                  onChange={(e) => setNewVal(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && addStateOrAttr("state")}
                  placeholder='JSON value (e.g. "hi", 42, true)'
                  className="mono min-w-[120px] flex-1 rounded border border-[var(--input)] bg-[var(--surface)] px-2 py-1 text-[11px] outline-none focus:border-[var(--ring)]"
                />
                <button
                  type="button"
                  onClick={() => addStateOrAttr("state")}
                  className="flex items-center gap-1 rounded bg-[var(--primary)] px-2 py-1 text-[11px] font-medium text-[var(--primary-foreground)] hover:opacity-90"
                >
                  <PlusIcon className="size-3" />
                  <span>Set</span>
                </button>
              </div>
            </>
          )}

          {/* TAB: Attrs */}
          {tab === "attrs" && (
            <>
              <div className="flex-1 overflow-y-auto">
                {filteredAttrs.length === 0 ? (
                  <p className="px-3 py-4 text-center text-[11px] text-[var(--faint)]">No matching attributes.</p>
                ) : (
                  filteredAttrs.map((a: DebugAttr) =>
                    renderValueRow(
                      `attr:${a.origin}:${a.name}`,
                      a.name,
                      a.value,
                      a.raw_type,
                      a.repr,
                      a.editable,
                      a.deletable,
                      (val) =>
                        mutate({
                          scope: a.origin === "extra" ? "extra" : "attr",
                          key: a.name,
                          value: val,
                        }),
                      () =>
                        mutate({
                          scope: a.origin === "extra" ? "extra" : "attr",
                          key: a.name,
                          op: "delete",
                        }),
                      a.origin,
                    ),
                  )
                )}
              </div>

              {/* 新增/覆盖属性 */}
              <div className="flex flex-wrap items-center gap-1.5 border-t border-[var(--border)] bg-[var(--surface-raised)] px-2.5 py-1.5">
                <input
                  value={newKey}
                  onChange={(e) => setNewKey(e.target.value)}
                  placeholder="attr name"
                  className="mono w-[120px] rounded border border-[var(--input)] bg-[var(--surface)] px-2 py-1 text-[11px] outline-none focus:border-[var(--ring)]"
                />
                <input
                  value={newVal}
                  onChange={(e) => setNewVal(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && addStateOrAttr("attr")}
                  placeholder='JSON value (e.g. "fast", true)'
                  className="mono min-w-[120px] flex-1 rounded border border-[var(--input)] bg-[var(--surface)] px-2 py-1 text-[11px] outline-none focus:border-[var(--ring)]"
                />
                <button
                  type="button"
                  onClick={() => addStateOrAttr("attr")}
                  className="flex items-center gap-1 rounded bg-[var(--primary)] px-2 py-1 text-[11px] font-medium text-[var(--primary-foreground)] hover:opacity-90"
                >
                  <PlusIcon className="size-3" />
                  <span>Set attr</span>
                </button>
              </div>
            </>
          )}

          {/* TAB: Watch & Eval */}
          {tab === "watch" && (
            <div className="flex min-h-0 flex-1 flex-col">
              <div className="flex items-center gap-1.5 border-b border-[var(--border)] px-2.5 py-1.5">
                <select
                  value={watchCtx}
                  onChange={(e) => setWatchCtx(e.target.value as "agent" | "runtime")}
                  className="rounded border border-[var(--border)] bg-[var(--surface)] px-1.5 py-1 text-[11px] outline-none"
                >
                  <option value="agent">agent</option>
                  <option value="runtime">runtime</option>
                </select>
                <input
                  value={watchInput}
                  onChange={(e) => setWatchInput(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && addWatch()}
                  placeholder="Add watch expr (e.g. model_tag, agent.state.count, self.snapshot().agents)"
                  className="mono min-w-0 flex-1 rounded border border-[var(--input)] bg-[var(--surface)] px-2 py-1 text-[11px] outline-none focus:border-[var(--ring)]"
                />
                <button
                  type="button"
                  onClick={addWatch}
                  className="flex items-center gap-1 rounded border border-[var(--border)] bg-[var(--surface)] px-2 py-1 text-[11px] hover:bg-[var(--accent)]"
                >
                  <EyeIcon className="size-3" />
                  <span>Watch</span>
                </button>
              </div>

              <div className="flex-1 overflow-y-auto px-2.5 py-1.5">
                {watches.length > 0 && (
                  <div className="mb-2 overflow-hidden rounded-md border border-[var(--border)]">
                    {watches.map((w) => {
                      const res = watchResults.get(`${w.context}:${w.expr}`);
                      return (
                        <div
                          key={`${w.context}:${w.expr}`}
                          className="flex items-start gap-2 border-b border-[var(--border)]/60 px-2 py-1 text-[11px] last:border-b-0"
                        >
                          <span className="mono shrink-0 rounded bg-[var(--muted)] px-1 text-[9px] text-[var(--faint)]">
                            {w.context}
                          </span>
                          <span className="mono shrink-0 font-medium text-[var(--primary)]">{w.expr}</span>
                          <span className="text-[var(--faint)]">=&gt;</span>
                          <span
                            className={cn(
                              "mono min-w-0 flex-1 break-all",
                              res && !res.ok && "text-[var(--destructive)]",
                            )}
                          >
                            {!res ? "…" : res.ok ? res.repr : res.error}
                          </span>
                          <button
                            type="button"
                            onClick={() =>
                              setWatches((prev) =>
                                prev.filter((x) => !(x.expr === w.expr && x.context === w.context)),
                              )
                            }
                            className="shrink-0 rounded p-0.5 text-[var(--faint)] hover:bg-[var(--accent)] hover:text-[var(--destructive)]"
                          >
                            <XIcon className="size-3" />
                          </button>
                        </div>
                      );
                    })}
                  </div>
                )}

                {evalHistory.length > 0 ? (
                  <div className="flex flex-col gap-1">
                    {evalHistory.map((item) => (
                      <div
                        key={item.id}
                        className="mono rounded border border-[var(--border)]/70 bg-[var(--muted)]/35 px-2 py-1 text-[11px]"
                      >
                        <div className="flex items-center gap-1.5 text-[var(--muted-foreground)]">
                          <span className="text-[9.5px] uppercase text-[var(--faint)]">[{item.context}]</span>
                          <span className="text-[var(--foreground)]">&gt;&gt;&gt; {item.expr}</span>
                        </div>
                        <div
                          className={cn(
                            "mt-0.5 break-all",
                            item.result.ok ? "text-[var(--primary)]" : "text-[var(--destructive)]",
                          )}
                        >
                          {item.result.ok ? item.result.repr : item.result.error}
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  watches.length === 0 && (
                    <p className="py-4 text-center text-[11px] text-[var(--faint)]">
                      Add watch expressions above or evaluate Jinja2 expressions below (same as <code className="mono">repl-debug</code>).
                    </p>
                  )
                )}
              </div>

              <div className="flex items-center gap-1.5 border-t border-[var(--border)] bg-[var(--surface-raised)] px-2.5 py-1.5">
                <select
                  value={evalCtx}
                  onChange={(e) => setEvalCtx(e.target.value as "agent" | "runtime")}
                  className="rounded border border-[var(--border)] bg-[var(--surface)] px-1.5 py-1 text-[11px] outline-none"
                >
                  <option value="agent">agent</option>
                  <option value="runtime">runtime</option>
                </select>
                <span className="mono text-[11px] text-[var(--faint)]">&gt;&gt;&gt;</span>
                <input
                  value={evalInput}
                  onChange={(e) => setEvalInput(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && runEval()}
                  placeholder="Evaluate expression (Enter)"
                  className="mono min-w-0 flex-1 rounded border border-[var(--input)] bg-[var(--surface)] px-2 py-1 text-[11px] outline-none focus:border-[var(--ring)]"
                />
                <button
                  type="button"
                  onClick={runEval}
                  className="rounded bg-[var(--primary)] px-2.5 py-1 text-[11px] font-medium text-[var(--primary-foreground)] hover:opacity-90"
                >
                  Eval
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
