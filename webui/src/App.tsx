import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDownIcon,
  BugIcon,
  Loader2Icon,
  MenuIcon,
  MonitorIcon,
  MoonIcon,
  PanelRightIcon,
  SunIcon,
  WifiOffIcon,
  XIcon,
} from "lucide-react";
import {
  api,
  type AgentInfo,
  type CommandSpec,
  type ContextUsage,
  type Message,
  type ReadyEvent,
  type Tree,
  type TurnEndEvent,
} from "./api";
import { Composer } from "./components/Composer";
import { DebugBar, type DebugDock } from "./components/DebugBar";
import { InspectorDrawer, type InspectorTab } from "./components/InspectorDrawer";
import { MessageResponse, MessageRow, Reasoning } from "./components/MessageParts";
import { Sidebar } from "./components/Sidebar";
import { ToastStack, type ToastItem } from "./components/Toast";
import { TreeView } from "./components/TreeView";
import { cn, genRequestId, safeGetStorage, safeRemoveStorage, safeSetStorage } from "./utils";

const STORE_AGENT_KEY = "flowing.web.agent";
const STORE_THEME_KEY = "flowing.web.theme";
const STORE_HISTORY_KEY = "flowing.web.history";
const STORE_DEBUG_DOCK_KEY = "flowing.web.debug.dock";
const DRAFT_PREFIX = "flowing.web.draft.";
const FOLLOW_THRESHOLD_PX = 36;
const MAX_HISTORY = 50;

type ThemeMode = "light" | "dark" | "system";
type ConnState = "idle" | "connecting" | "connected" | "reconnecting" | "disconnected";

function applyTheme(mode: ThemeMode) {
  const prefersDark =
    typeof window !== "undefined" &&
    window.matchMedia &&
    window.matchMedia("(prefers-color-scheme: dark)").matches;
  const dark = mode === "dark" || (mode === "system" && prefersDark);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  document.documentElement.style.colorScheme = dark ? "dark" : "light";
}

function loadHistory(): string[] {
  try {
    const raw = safeGetStorage(STORE_HISTORY_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((x) => typeof x === "string").slice(-MAX_HISTORY) : [];
  } catch {
    return [];
  }
}

export default function App() {
  const [agents, setAgents] = useState<AgentInfo[]>([]);
  const [current, setCurrent] = useState<string | null>(null);
  const [view, setView] = useState<"record" | "tree">("record");
  const [messages, setMessages] = useState<Message[]>([]);
  const [tree, setTree] = useState<Tree | null>(null);
  const [models, setModels] = useState<{ current: string | null; model_tags: string[] }>({
    current: null,
    model_tags: [],
  });
  const [ctx, setCtx] = useState<ContextUsage | null>(null);
  const [paused, setPaused] = useState(false);
  const [busy, setBusy] = useState(false);
  const [taskCount, setTaskCount] = useState(0);
  const [connState, setConnState] = useState<ConnState>("idle");
  const [metaLines, setMetaLines] = useState<string[]>([]);
  const [commands, setCommands] = useState<CommandSpec[]>([]);
  const [input, setInput] = useState("");
  const [history, setHistory] = useState<string[]>(() => loadHistory());
  const [optimisticUser, setOptimisticUser] = useState<{ id: string; text: string } | null>(null);
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [mobileSidebar, setMobileSidebar] = useState(false);
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("controls");
  const [debugOpen, setDebugOpen] = useState(false);
  const [debugDock, setDebugDock] = useState<DebugDock>(() =>
    safeGetStorage(STORE_DEBUG_DOCK_KEY) === "right" ? "right" : "bottom",
  );
  const [debugSignal, setDebugSignal] = useState(0);
  const [theme, setTheme] = useState<ThemeMode>(() => {
    const saved = safeGetStorage(STORE_THEME_KEY);
    return saved === "light" || saved === "dark" || saved === "system" ? saved : "system";
  });
  const [followingTail, setFollowingTail] = useState(true);
  const [liveVersion, setLiveVersion] = useState(0);

  const convRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const esRef = useRef<EventSource | null>(null);
  const reconnectTimerRef = useRef<number | null>(null);
  const reconnectAttemptRef = useRef(0);
  const liveRef = useRef<Map<string, { thinking: string; text: string; toolDelta: string }>>(new Map());
  const rafRef = useRef<number | null>(null);
  const followRef = useRef(true);
  const currentRef = useRef<string | null>(null);
  const toastIdRef = useRef(1);
  const initializedRef = useRef(false);

  currentRef.current = current;

  const notify = useCallback((kind: ToastItem["kind"], message: string) => {
    const id = toastIdRef.current++;
    setToasts((prev) => [...prev.slice(-4), { id, kind, message }]);
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, kind === "error" ? 5000 : 2800);
  }, []);

  const dismissToast = useCallback((id: number) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  // 主题同步（监听系统主题变化）
  useEffect(() => {
    applyTheme(theme);
    safeSetStorage(STORE_THEME_KEY, theme);
    if (theme !== "system" || !window.matchMedia) return;
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = () => applyTheme("system");
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, [theme]);

  const cycleTheme = () => {
    setTheme((t) => (t === "light" ? "dark" : t === "dark" ? "system" : "light"));
  };

  // 草稿按 agent 持久化
  useEffect(() => {
    if (!current) return;
    if (input) safeSetStorage(DRAFT_PREFIX + current, input);
    else safeRemoveStorage(DRAFT_PREFIX + current);
  }, [input, current]);

  const scrollToBottom = useCallback((instant = false) => {
    const el = convRef.current;
    if (!el) return;
    followRef.current = true;
    setFollowingTail(true);
    if (instant) {
      el.scrollTop = el.scrollHeight;
    } else {
      requestAnimationFrame(() => {
        if (convRef.current) convRef.current.scrollTop = convRef.current.scrollHeight;
      });
    }
  }, []);

  const onTranscriptScroll = useCallback(() => {
    const el = convRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    const atBottom = dist <= FOLLOW_THRESHOLD_PX;
    if (atBottom !== followRef.current) {
      followRef.current = atBottom;
      setFollowingTail(atBottom);
    }
  }, []);

  // rAF 合并流式更新（避免每 chunk 重绘整棵 React 树）
  const scheduleLiveFlush = useCallback(() => {
    if (rafRef.current !== null) return;
    rafRef.current = requestAnimationFrame(() => {
      rafRef.current = null;
      setLiveVersion((v) => v + 1);
      if (followRef.current && convRef.current) {
        convRef.current.scrollTop = convRef.current.scrollHeight;
      }
    });
  }, []);

  const refreshAgents = useCallback(async () => {
    try {
      const list = await api.agents();
      setAgents(list);
      return list;
    } catch (err) {
      notify("error", `Failed to load agents: ${(err as Error).message}`);
      return [];
    }
  }, [notify]);

  const loadRecord = useCallback(
    async (id: string, stickBottom = false) => {
      try {
        const [msgsRes, t] = await Promise.all([api.messages(id), api.tree(id)]);
        if (currentRef.current !== id) return;
        setMessages(msgsRes.items);
        setTree(t);
        if (stickBottom || followRef.current) scrollToBottom();
      } catch (err) {
        if (currentRef.current === id) {
          notify("error", `Failed to load messages: ${(err as Error).message}`);
        }
      }
    },
    [notify, scrollToBottom],
  );

  const refreshStatus = useCallback(async (id: string) => {
    try {
      const st = await api.status(id);
      if (currentRef.current !== id) return;
      setCtx(st.context_usage ?? null);
      setPaused(Boolean(st.paused));
      if (typeof st.active_turn === "boolean") setBusy(st.active_turn);
      if (typeof st.task_count === "number") setTaskCount(st.task_count);
    } catch {
      // ignore transient status errors
    }
  }, []);

  const refreshModels = useCallback(async (id: string) => {
    try {
      const res = await api.models(id);
      if (currentRef.current === id) setModels(res);
    } catch {
      if (currentRef.current === id) setModels({ current: null, model_tags: [] });
    }
  }, []);

  const clearReconnectTimer = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      window.clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
  }, []);

  const openStream = useCallback(
    (id: string) => {
      clearReconnectTimer();
      esRef.current?.close();
      liveRef.current.clear();
      setLiveVersion((v) => v + 1);
      setConnState(reconnectAttemptRef.current > 0 ? "reconnecting" : "connecting");

      const es = new EventSource(`/agents/${encodeURIComponent(id)}/stream`);

      es.addEventListener("ready", (e) => {
        if (currentRef.current !== id) return;
        const wasReconnect = reconnectAttemptRef.current > 0;
        reconnectAttemptRef.current = 0;
        setConnState("connected");
        try {
          const d = JSON.parse((e as MessageEvent).data) as ReadyEvent;
          setBusy(Boolean(d.busy));
          setPaused(Boolean(d.paused));
          setCtx(d.context_usage ?? null);
          setTaskCount(d.task_count ?? 0);
        } catch {
          // ignore malformed ready payload
        }
        // 重连后重拉一次消息链与树，弥补断线窗口
        if (wasReconnect) {
          loadRecord(id);
          refreshAgents();
        }
      });

      es.onopen = () => {
        if (currentRef.current === id) setConnState("connected");
      };

      es.addEventListener("status", (e) => {
        if (currentRef.current !== id) return;
        try {
          const d = JSON.parse((e as MessageEvent).data) as { state?: string };
          if (d.state === "running") setBusy(true);
          else if (d.state === "aborted") {
            setBusy(false);
            liveRef.current.clear();
            scheduleLiveFlush();
          }
          setDebugSignal((n) => n + 1);
        } catch {
          // ignore
        }
      });

      es.addEventListener("thinking", (e) => {
        if (currentRef.current !== id) return;
        const d = JSON.parse((e as MessageEvent).data);
        const mid = String(d.message_id || "live");
        const cur = liveRef.current.get(mid) || { thinking: "", text: "", toolDelta: "" };
        cur.thinking += d.text || "";
        liveRef.current.set(mid, cur);
        setBusy(true);
        scheduleLiveFlush();
      });

      es.addEventListener("delta", (e) => {
        if (currentRef.current !== id) return;
        const d = JSON.parse((e as MessageEvent).data);
        const mid = String(d.message_id || "live");
        const cur = liveRef.current.get(mid) || { thinking: "", text: "", toolDelta: "" };
        cur.text += d.text || "";
        liveRef.current.set(mid, cur);
        setBusy(true);
        scheduleLiveFlush();
      });

      es.addEventListener("tool_delta", (e) => {
        if (currentRef.current !== id) return;
        const d = JSON.parse((e as MessageEvent).data);
        const mid = String(d.message_id || "live");
        const cur = liveRef.current.get(mid) || { thinking: "", text: "", toolDelta: "" };
        cur.toolDelta += d.text || "";
        liveRef.current.set(mid, cur);
        setBusy(true);
        scheduleLiveFlush();
      });

      es.addEventListener("message", (e) => {
        if (currentRef.current !== id) return;
        const m = JSON.parse((e as MessageEvent).data) as Message;
        // 修复 P0 Bug：不再在 message 事件里错误清空 busy！仅 turn_end / aborted 清除
        if (m.kind === "user") setOptimisticUser(null);
        liveRef.current.delete(String(m.id));
        scheduleLiveFlush();
        loadRecord(id);
        setDebugSignal((n) => n + 1);
      });

      es.addEventListener("turn_end", (e) => {
        if (currentRef.current !== id) return;
        setBusy(false);
        setOptimisticUser(null);
        liveRef.current.clear();
        scheduleLiveFlush();
        try {
          const d = JSON.parse((e as MessageEvent).data) as TurnEndEvent;
          if (d.usage !== undefined) setCtx(d.usage ?? null);
          if (d.aborted) notify("info", "Turn aborted");
        } catch {
          refreshStatus(id);
        }
        loadRecord(id);
        refreshAgents();
        setDebugSignal((n) => n + 1);
      });

      es.onerror = () => {
        if (currentRef.current !== id) return;
        es.close();
        if (esRef.current === es) esRef.current = null;
        const attempt = reconnectAttemptRef.current + 1;
        reconnectAttemptRef.current = attempt;
        const delay = Math.min(10_000, 500 * Math.pow(1.8, attempt - 1)) + Math.round(Math.random() * 250);
        setConnState(attempt > 6 ? "disconnected" : "reconnecting");
        reconnectTimerRef.current = window.setTimeout(() => {
          if (currentRef.current === id) openStream(id);
        }, delay);
      };

      esRef.current = es;
    },
    [clearReconnectTimer, loadRecord, notify, refreshAgents, refreshStatus, scheduleLiveFlush],
  );

  const focus = useCallback(
    async (id: string) => {
      reconnectAttemptRef.current = 0;
      setCurrent(id);
      currentRef.current = id;
      safeSetStorage(STORE_AGENT_KEY, id);
      setInput(safeGetStorage(DRAFT_PREFIX + id) || "");
      setOptimisticUser(null);
      setMetaLines([]);
      setMessages([]);
      setTree(null);
      followRef.current = true;
      setFollowingTail(true);
      openStream(id);
      await Promise.all([loadRecord(id, true), refreshModels(id), refreshStatus(id)]);
      textareaRef.current?.focus();
    },
    [loadRecord, openStream, refreshModels, refreshStatus],
  );

  // 单次初始化：避免双重 focus() 建两条 SSE
  useEffect(() => {
    if (initializedRef.current) return;
    initializedRef.current = true;

    api.commands().then(setCommands).catch(() => {});
    refreshAgents().then((list) => {
      if (!list.length) return;
      const saved = safeGetStorage(STORE_AGENT_KEY);
      const target = saved && list.some((a) => a.agent_id === saved) ? saved : list[0].agent_id;
      focus(target);
    });

    return () => {
      clearReconnectTimer();
      esRef.current?.close();
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
    };
  }, [clearReconnectTimer, focus, refreshAgents]);

  // 回到前台且断线时立即重连
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible" && currentRef.current && !esRef.current) {
        reconnectAttemptRef.current = 0;
        openStream(currentRef.current);
      }
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [openStream]);

  const newAgent = async () => {
    try {
      const b = await api.createAgent();
      await refreshAgents();
      await focus(b.agent_id);
    } catch (err) {
      notify("error", `Failed to create agent: ${(err as Error).message}`);
    }
  };

  const renameAgent = async (id: string, name: string | null) => {
    try {
      await api.renameAgent(id, name);
      await refreshAgents();
    } catch (err) {
      notify("error", `Rename failed: ${(err as Error).message}`);
    }
  };

  const cancelRun = useCallback(async () => {
    if (!current) return;
    try {
      await api.cancel(current);
      notify("info", "Cancel requested");
    } catch (err) {
      notify("error", `Cancel failed: ${(err as Error).message}`);
    }
  }, [current, notify]);

  const abortTurn = useCallback(async () => {
    if (!current) return;
    try {
      await api.abort(current);
      notify("info", "Abort turn requested");
    } catch (err) {
      notify("error", `Abort failed: ${(err as Error).message}`);
    }
  }, [current, notify]);

  const togglePause = useCallback(async () => {
    if (!current) return;
    try {
      const res = paused ? await api.resume(current) : await api.pause(current);
      setPaused(Boolean(res.paused));
      notify("info", res.paused ? "Agent paused" : "Agent resumed");
    } catch (err) {
      notify("error", `Failed to toggle pause: ${(err as Error).message}`);
    }
  }, [current, paused, notify]);

  // 全局 Esc 快捷键：优先关抽屉/菜单，其次终止运行
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (inspectorOpen) {
          setInspectorOpen(false);
        } else if (mobileSidebar) {
          setMobileSidebar(false);
        } else if (debugOpen) {
          setDebugOpen(false);
        } else if (busy) {
          cancelRun();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, cancelRun, debugOpen, inspectorOpen, mobileSidebar]);

  const changeDebugDock = useCallback((next: DebugDock) => {
    setDebugDock(next);
    safeSetStorage(STORE_DEBUG_DOCK_KEY, next);
  }, []);

  const pushHistory = (text: string) => {
    setHistory((prev) => {
      const next = prev[prev.length - 1] === text ? prev : [...prev, text].slice(-MAX_HISTORY);
      safeSetStorage(STORE_HISTORY_KEY, JSON.stringify(next));
      return next;
    });
  };

  const runCommand = async (text: string) => {
    const out: string[] = ["» " + text];
    const [cmd, ...rest] = text.slice(1).split(/\s+/);
    const arg = rest.join(" ").trim();
    try {
      if (cmd === "new") {
        await newAgent();
        out.push("bound (new agent)");
      } else if (cmd === "agent") {
        const hit = agents.find((a) => a.agent_id === arg || a.name === arg);
        if (hit) {
          await focus(hit.agent_id);
          out.push("focus " + hit.agent_id);
        } else {
          out.push("unknown agent: " + arg);
        }
      } else if (current) {
        const b = await api.command(current, text);
        out.push(...(b.lines || []));
        if (cmd === "model") refreshModels(current);
        if (cmd === "pause" || cmd === "resume") refreshStatus(current);
        if (cmd === "rewind") loadRecord(current, true);
      } else {
        out.push("no agent focused (select one in the sidebar)");
      }
    } catch (err) {
      out.push("error: " + (err as Error).message);
      notify("error", (err as Error).message);
    }
    setMetaLines(out);
  };

  const send = async () => {
    const text = input.trim();
    if (!text) return;
    pushHistory(text);

    if (text.startsWith("/")) {
      setInput("");
      await runCommand(text);
      return;
    }
    if (!current) return;

    const reqId = genRequestId();
    setInput("");
    setOptimisticUser({ id: reqId, text });
    setBusy(true);
    scrollToBottom(true);

    try {
      // 异步受理（wait=false），流式增量与终态完全走 SSE；防长回合 HTTP 超时
      await api.send(current, text, { requestId: reqId, wait: false });
    } catch (err) {
      // 失败回滚乐观气泡并恢复草稿，避免丢失用户输入
      setOptimisticUser(null);
      setInput(text);
      setBusy(false);
      notify("error", `Send failed: ${(err as Error).message}`);
    }
  };

  const rewind = async (mid: string) => {
    if (!current) return;
    try {
      await api.rewind(current, mid);
      await loadRecord(current, true);
      setView("record");
      notify("success", `Switched head to ${mid.slice(0, 10)}`);
    } catch (err) {
      notify("error", `Rewind failed: ${(err as Error).message}`);
    }
  };

  const handleBranchFromMessage = async (mid: string, kind: string) => {
    if (!current) return;
    try {
      await api.rewind(current, mid);
      await loadRecord(current, true);
      notify("info", `Head moved to ${kind} ${mid.slice(0, 10)} — next message starts a new branch`);
      textareaRef.current?.focus();
    } catch (err) {
      notify("error", `Branch failed: ${(err as Error).message}`);
    }
  };

  // tool_call_id → TOOL 消息配对表
  const toolResults = useMemo(() => {
    const map = new Map<string, Message>();
    for (const m of messages) {
      if (m.kind === "tool" && m.tool_call_id) {
        map.set(m.tool_call_id, m);
      }
    }
    return map;
  }, [messages]);

  const currentAgent = useMemo(
    () => agents.find((a) => a.agent_id === current) || null,
    [agents, current],
  );

  // 读取 liveVersion 以响应 rAF 合并后的流式 buffer
  const liveEntries = useMemo(() => {
    void liveVersion;
    return [...liveRef.current.entries()];
  }, [liveVersion]);

  const themeIcon =
    theme === "light" ? (
      <SunIcon className="size-3.5" />
    ) : theme === "dark" ? (
      <MoonIcon className="size-3.5" />
    ) : (
      <MonitorIcon className="size-3.5" />
    );

  return (
    <div className="flex h-screen w-full overflow-hidden bg-[var(--background)] text-[var(--foreground)]">
      <Sidebar
        agents={agents}
        current={current}
        busyAgentId={busy ? current : null}
        mobileOpen={mobileSidebar}
        onCloseMobile={() => setMobileSidebar(false)}
        onFocus={focus}
        onNew={newAgent}
        onRename={renameAgent}
      />

      <main className="flex min-w-0 flex-1 flex-col">
        {/* 头部 */}
        <header className="flex items-center gap-2 border-b border-[var(--border)] bg-[var(--surface)]/80 px-3 py-2 backdrop-blur-sm sm:px-4">
          <button
            type="button"
            onClick={() => setMobileSidebar(true)}
            aria-label="Open agents sidebar"
            className="flex size-7 items-center justify-center rounded-md text-[var(--muted-foreground)] hover:bg-[var(--accent)] md:hidden"
          >
            <MenuIcon className="size-4" />
          </button>

          <div className="flex items-center rounded-lg border border-[var(--border)] bg-[var(--muted)]/60 p-0.5">
            {(["record", "tree"] as const).map((v) => (
              <button
                key={v}
                type="button"
                onClick={() => setView(v)}
                className={cn(
                  "rounded-md px-2.5 py-0.5 text-[12px] transition-colors",
                  view === v
                    ? "bg-[var(--surface)] font-medium text-[var(--foreground)] shadow-xs"
                    : "text-[var(--muted-foreground)] hover:text-[var(--foreground)]",
                )}
              >
                {v === "record" ? "Record" : "Tree"}
              </button>
            ))}
          </div>

          <div className="hidden min-w-0 items-center gap-1.5 sm:flex">
            <span className="truncate text-[12.5px] font-medium">
              {currentAgent?.name || current || ""}
            </span>
            {currentAgent?.name && (
              <span className="mono truncate text-[10.5px] text-[var(--faint)]">{current}</span>
            )}
            {paused && (
              <span className="rounded bg-[var(--warning-soft)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--warning)]">
                paused
              </span>
            )}
          </div>

          <span className="flex-1" />

          {/* SSE 连接状态指示 */}
          {current && (connState === "reconnecting" || connState === "disconnected") && (
            <button
              type="button"
              onClick={() => {
                reconnectAttemptRef.current = 0;
                openStream(current);
              }}
              title="Click to reconnect stream"
              className="flex items-center gap-1 rounded-md border border-[var(--warning)]/40 bg-[var(--warning-soft)] px-2 py-0.5 text-[11px] text-[var(--warning)]"
            >
              <WifiOffIcon className="size-3" />
              <span>{connState === "reconnecting" ? "Reconnecting…" : "Disconnected"}</span>
            </button>
          )}

          {busy && (
            <span className="flex items-center gap-1 text-[11.5px] text-[var(--primary)]">
              <Loader2Icon className="size-3 animate-spin" />
              <span className="hidden sm:inline">Generating…</span>
            </span>
          )}

          {models.model_tags.length > 0 && (
            <select
              value={models.current || ""}
              title="Select model"
              onChange={async (e) => {
                if (!current) return;
                const tag = e.target.value;
                try {
                  await api.setModel(current, tag);
                  await Promise.all([refreshModels(current), refreshStatus(current)]);
                } catch (err) {
                  notify("error", `Model switch failed: ${(err as Error).message}`);
                }
              }}
              className="max-w-[160px] rounded-md border border-[var(--input)] bg-[var(--surface)] px-1.5 py-1 text-[11.5px] outline-none focus:border-[var(--ring)]"
            >
              {models.model_tags.map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          )}

          <button
            type="button"
            onClick={cycleTheme}
            title={`Theme: ${theme} (click to cycle)`}
            className="flex size-7 items-center justify-center rounded-md text-[var(--muted-foreground)] hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
          >
            {themeIcon}
          </button>

          <button
            type="button"
            onClick={() => setDebugOpen((v) => !v)}
            title="Toggle debug bar (inspect & edit state/attrs/watch)"
            className={cn(
              "flex size-7 items-center justify-center rounded-md hover:bg-[var(--accent)]",
              debugOpen
                ? "bg-[var(--accent)] text-[var(--primary)]"
                : "text-[var(--muted-foreground)] hover:text-[var(--foreground)]",
            )}
          >
            <BugIcon className="size-3.5" />
          </button>

          <button
            type="button"
            onClick={() => setInspectorOpen((v) => !v)}
            title="Toggle inspector panel"
            className={cn(
              "relative flex size-7 items-center justify-center rounded-md hover:bg-[var(--accent)]",
              inspectorOpen
                ? "bg-[var(--accent)] text-[var(--foreground)]"
                : "text-[var(--muted-foreground)] hover:text-[var(--foreground)]",
            )}
          >
            <PanelRightIcon className="size-3.5" />
            {taskCount > 0 && (
              <span className="absolute right-0.5 top-0.5 size-1.5 rounded-full bg-[var(--primary)]" />
            )}
          </button>
        </header>

        {/* 主体 */}
        {view === "record" ? (
          <div className="relative min-h-0 flex-1">
            <div
              ref={convRef}
              onScroll={onTranscriptScroll}
              className="h-full overflow-y-auto px-3 py-4 sm:px-5"
            >
              <div className="mx-auto max-w-[880px]">
                {messages
                  .filter((m) => m.kind !== "tool")
                  .map((m, idx, arr) => (
                    <MessageRow
                      key={m.id}
                      m={m}
                      toolResults={toolResults}
                      isHead={idx === arr.length - 1}
                      onBranchAt={handleBranchFromMessage}
                    />
                  ))}

                {optimisticUser && (
                  <div className="my-2 flex justify-end opacity-75">
                    <div className="max-w-[82%] whitespace-pre-wrap break-words rounded-2xl rounded-br-sm bg-[var(--user-bubble)] px-3.5 py-2 text-[13.5px] leading-relaxed text-[var(--user-bubble-fg)]">
                      {optimisticUser.text}
                    </div>
                  </div>
                )}

                {liveEntries.map(([mid, buf]) => (
                  <div key={mid} className="my-2 flex max-w-[94%] flex-col gap-1.5">
                    {buf.thinking && <Reasoning text={buf.thinking} streaming />}
                    {buf.toolDelta && (
                      <div className="mono truncate rounded border border-[var(--border)] bg-[var(--muted)]/50 px-2 py-1 text-[11px] text-[var(--muted-foreground)]">
                        {buf.toolDelta.slice(-200)}
                      </div>
                    )}
                    {buf.text && <MessageResponse text={buf.text} streaming />}
                  </div>
                ))}

                {!current && (
                  <div className="mt-20 text-center">
                    <p className="text-[13.5px] text-[var(--muted-foreground)]">
                      Select an agent on the left, or create a new one.
                    </p>
                  </div>
                )}

                {current && messages.length === 0 && !optimisticUser && liveEntries.length === 0 && (
                  <div className="mt-20 text-center">
                    <p className="text-[13px] text-[var(--faint)]">
                      Start a conversation or type <code className="mono">/help</code> for commands.
                    </p>
                  </div>
                )}
              </div>
            </div>

            {!followingTail && (
              <button
                type="button"
                onClick={() => scrollToBottom()}
                className="absolute bottom-3 left-1/2 flex -translate-x-1/2 items-center gap-1 rounded-full border border-[var(--border)] bg-[var(--surface)]/95 px-3 py-1 text-[11.5px] text-[var(--foreground)] shadow-sm backdrop-blur-sm hover:bg-[var(--accent)]"
              >
                <ArrowDownIcon className="size-3" />
                <span>Jump to bottom</span>
              </button>
            )}
          </div>
        ) : tree ? (
          <TreeView tree={tree} onRewind={rewind} />
        ) : (
          <div className="flex flex-1 items-center justify-center text-[12px] text-[var(--faint)]">
            No tree loaded.
          </div>
        )}

        {/* slash 命令输出 */}
        {metaLines.length > 0 && (
          <div className="relative max-h-[28%] border-t border-[var(--border)] bg-[var(--muted)]/55">
            <button
              type="button"
              onClick={() => setMetaLines([])}
              aria-label="Clear command output"
              className="absolute right-2 top-1.5 rounded p-0.5 text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
            >
              <XIcon className="size-3" />
            </button>
            <pre className="mono max-h-[220px] overflow-auto px-4 py-2 pr-8 text-[11px] leading-relaxed text-[var(--muted-foreground)]">
              {metaLines.join("\n")}
            </pre>
          </div>
        )}

        <Composer
          value={input}
          onChange={setInput}
          onSend={send}
          onCancel={cancelRun}
          onAbort={abortTurn}
          onOpenContext={() => {
            setInspectorTab("context");
            setInspectorOpen(true);
          }}
          busy={busy}
          paused={paused}
          disabled={!current}
          ctx={ctx}
          commands={commands}
          history={history}
          textareaRef={textareaRef}
        />

        {debugOpen && debugDock === "bottom" && (
          <DebugBar
            open={debugOpen}
            dock="bottom"
            onDockChange={changeDebugDock}
            onClose={() => setDebugOpen(false)}
            agentId={current}
            refreshSignal={debugSignal}
            onStatusChanged={() => {
              if (current) {
                refreshStatus(current);
                refreshModels(current);
              }
            }}
            onNotify={notify}
          />
        )}
      </main>

      {debugOpen && debugDock === "right" && (
        <DebugBar
          open={debugOpen}
          dock="right"
          onDockChange={changeDebugDock}
          onClose={() => setDebugOpen(false)}
          agentId={current}
          refreshSignal={debugSignal}
          onStatusChanged={() => {
            if (current) {
              refreshStatus(current);
              refreshModels(current);
            }
          }}
          onNotify={notify}
        />
      )}

      <InspectorDrawer
        open={inspectorOpen}
        tab={inspectorTab}
        onTabChange={setInspectorTab}
        onClose={() => setInspectorOpen(false)}
        agentId={current}
        paused={paused}
        busy={busy}
        onPauseToggle={togglePause}
        onCancel={cancelRun}
        onAbort={abortTurn}
        onNotify={notify}
      />

      <ToastStack items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
