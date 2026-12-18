import React, { useMemo, useState } from "react";
import {
  ChevronRightIcon,
  PencilIcon,
  PlusIcon,
  SearchIcon,
  XIcon,
} from "lucide-react";
import type { AgentInfo } from "../api";
import { cn, fmtTime } from "../utils";

export function Sidebar({
  agents,
  current,
  busyAgentId,
  mobileOpen,
  onCloseMobile,
  onFocus,
  onNew,
  onRename,
}: {
  agents: AgentInfo[];
  current: string | null;
  busyAgentId?: string | null;
  mobileOpen: boolean;
  onCloseMobile: () => void;
  onFocus: (id: string) => void;
  onNew: () => void;
  onRename: (id: string, name: string | null) => Promise<void>;
}) {
  const [query, setQuery] = useState("");
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftName, setDraftName] = useState("");

  // 构建继承树：parent_agent_id 不在当前列表里即视作根（不再硬编码 "runtime-0"）
  const { childrenMap, rootList } = useMemo(() => {
    const idSet = new Set(agents.map((a) => a.agent_id));
    const map = new Map<string, AgentInfo[]>();
    const roots: AgentInfo[] = [];
    const sorted = [...agents].sort((a, b) => {
      const ta = a.modified_at ? Date.parse(a.modified_at) : 0;
      const tb = b.modified_at ? Date.parse(b.modified_at) : 0;
      if (tb !== ta) return tb - ta;
      return (a.name || a.agent_id).localeCompare(b.name || b.agent_id);
    });
    for (const a of sorted) {
      const p = a.parent_agent_id;
      if (p && idSet.has(p) && p !== a.agent_id) {
        if (!map.has(p)) map.set(p, []);
        map.get(p)!.push(a);
      } else {
        roots.push(a);
      }
    }
    return { childrenMap: map, rootList: roots };
  }, [agents]);

  const q = query.trim().toLowerCase();
  const filteredFlat = useMemo(() => {
    if (!q) return null;
    return agents.filter(
      (a) =>
        a.agent_id.toLowerCase().includes(q) ||
        (a.name || "").toLowerCase().includes(q) ||
        (a.last_reply || "").toLowerCase().includes(q),
    );
  }, [agents, q]);

  const toggle = (id: string) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const commitRename = async (id: string) => {
    const trimmed = draftName.trim();
    setEditingId(null);
    await onRename(id, trimmed || null);
  };

  const renderAgentRow = (a: AgentInfo, depth: number) => {
    const kids = childrenMap.get(a.agent_id) || [];
    const hasKids = !filteredFlat && kids.length > 0;
    const isCollapsed = collapsed.has(a.agent_id);
    const isActive = a.agent_id === current;
    const isBusy = a.agent_id === busyAgentId;
    const isEditing = editingId === a.agent_id;
    const mtime = fmtTime(a.modified_at);

    return (
      <div key={a.agent_id}>
        <div
          className={cn(
            "group mb-0.5 flex items-center rounded-md pr-1 transition-colors",
            isActive
              ? "bg-[var(--accent)] text-[var(--accent-foreground)]"
              : "text-[var(--foreground)] hover:bg-[var(--accent)]/60",
          )}
          style={{ paddingLeft: `${4 + depth * 12}px` }}
        >
          {hasKids ? (
            <button
              type="button"
              onClick={() => toggle(a.agent_id)}
              aria-label={isCollapsed ? "Expand children" : "Collapse children"}
              className="flex size-5 shrink-0 items-center justify-center rounded text-[var(--muted-foreground)] hover:bg-[var(--background)]/60"
            >
              <ChevronRightIcon className={cn("size-3 transition-transform", !isCollapsed && "rotate-90")} />
            </button>
          ) : (
            <span className="flex size-4 shrink-0 items-center justify-center">
              <span
                className={cn(
                  "size-1.5 rounded-full",
                  isBusy
                    ? "streaming-dot"
                    : a.active
                      ? "bg-[var(--success)]/75"
                      : "bg-[var(--muted-foreground)]/30",
                )}
                title={isBusy ? "Running" : a.active ? "Active" : "Dormant"}
              />
            </span>
          )}

          {isEditing ? (
            <input
              autoFocus
              value={draftName}
              onChange={(e) => setDraftName(e.target.value)}
              onBlur={() => commitRename(a.agent_id)}
              onKeyDown={(e) => {
                if (e.key === "Enter") commitRename(a.agent_id);
                if (e.key === "Escape") setEditingId(null);
              }}
              placeholder={a.agent_id}
              className="my-1 min-w-0 flex-1 rounded border border-[var(--ring)] bg-[var(--surface)] px-1.5 py-0.5 text-[12px] outline-none"
            />
          ) : (
            <button
              type="button"
              onClick={() => {
                onFocus(a.agent_id);
                onCloseMobile();
              }}
              className="min-w-0 flex-1 py-1.5 pl-1 text-left"
            >
              <div className="flex items-center justify-between gap-1">
                <span className="truncate text-[12.5px] font-medium">{a.name || a.agent_id}</span>
                {mtime && <span className="shrink-0 text-[9.5px] text-[var(--faint)]">{mtime}</span>}
              </div>
              <div className="mono truncate text-[10px] text-[var(--muted-foreground)]">
                {a.name ? `${a.agent_id}` : a.agent_type || "agent"}
                {a.last_reply ? ` · ${a.last_reply}` : ""}
              </div>
            </button>
          )}

          {!isEditing && (
            <button
              type="button"
              title="Rename agent"
              onClick={(e) => {
                e.stopPropagation();
                setEditingId(a.agent_id);
                setDraftName(a.name || "");
              }}
              className="hover-reveal flex size-5 shrink-0 items-center justify-center rounded text-[var(--muted-foreground)] hover:bg-[var(--background)]/70 hover:text-[var(--foreground)]"
            >
              <PencilIcon className="size-2.5" />
            </button>
          )}
        </div>
        {hasKids && !isCollapsed && kids.map((k) => renderAgentRow(k, depth + 1))}
      </div>
    );
  };

  const panel = (
    <aside className="flex h-full w-[260px] flex-col border-r border-[var(--border)] bg-[var(--sidebar-bg)]">
      <div className="flex items-center justify-between px-3 py-2.5">
        <span className="text-[13.5px] font-semibold tracking-tight">Flowing</span>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={onNew}
            title="New agent"
            className="flex size-6 items-center justify-center rounded-md border border-[var(--border)] bg-[var(--surface)] text-[var(--foreground)] hover:border-[var(--primary)]"
          >
            <PlusIcon className="size-3.5" />
          </button>
          {mobileOpen && (
            <button
              type="button"
              onClick={onCloseMobile}
              aria-label="Close sidebar"
              className="flex size-6 items-center justify-center rounded-md text-[var(--muted-foreground)] hover:bg-[var(--accent)] md:hidden"
            >
              <XIcon className="size-3.5" />
            </button>
          )}
        </div>
      </div>

      <div className="px-2 pb-2">
        <div className="flex items-center gap-1.5 rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 py-1">
          <SearchIcon className="size-3 text-[var(--faint)]" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Filter agents…"
            className="min-w-0 flex-1 bg-transparent text-[11.5px] outline-none placeholder:text-[var(--faint)]"
          />
          {query && (
            <button
              type="button"
              onClick={() => setQuery("")}
              aria-label="Clear filter"
              className="text-[var(--faint)] hover:text-[var(--foreground)]"
            >
              <XIcon className="size-3" />
            </button>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto px-2 pb-3">
        {filteredFlat ? (
          filteredFlat.length > 0 ? (
            filteredFlat.map((a) => renderAgentRow(a, 0))
          ) : (
            <p className="px-2 py-4 text-center text-[11.5px] text-[var(--faint)]">No matching agents</p>
          )
        ) : rootList.length > 0 ? (
          rootList.map((a) => renderAgentRow(a, 0))
        ) : (
          <p className="px-2 py-4 text-center text-[11.5px] text-[var(--faint)]">No agents yet</p>
        )}
      </div>
    </aside>
  );

  return (
    <>
      <div className="hidden h-full shrink-0 md:block">{panel}</div>
      {mobileOpen && (
        <div className="fixed inset-0 z-40 flex md:hidden">
          <div className="fixed inset-0 bg-black/35" onClick={onCloseMobile} />
          <div className="relative z-10 h-full">{panel}</div>
        </div>
      )}
    </>
  );
}
