import React, { useMemo, useState } from "react";
import { ChevronRightIcon, GitBranchIcon, GitCommitHorizontalIcon } from "lucide-react";
import type { Tree, TreeNode } from "../api";
import { cn, fmtTime } from "../utils";

interface TurnItem {
  id: string; // 目标 rewind message_id（通常为回合末消息）
  userId: string | null;
  prompt: string;
  reply: string;
  timestamp?: string | null;
  head: boolean;
  active: boolean;
  toolCount: number;
  forks: TurnItem[][];
}

/**
 * 将原始消息树归并为可读的 Turn 目录（借鉴 pi/apps/p2 TreePanel）：
 * - 按时间正序
 * - 当前分支（active）拉平在主列，分叉出来的兄弟分支缩进挂在分叉点之下
 * - 中间 tool / 过渡消息折叠进本 Turn，除非有分支从该节点分出
 */
function buildBranchTurns(startNode: TreeNode): TurnItem[] {
  const items: TurnItem[] = [];
  let cursor: TreeNode | null = startNode;

  while (cursor) {
    let prompt = "";
    let userId: string | null = null;
    let reply = "";
    let toolCount = 0;
    let endNode: TreeNode = cursor;
    let anyActive = Boolean(cursor.active);
    let anyHead = Boolean(cursor.head);
    const forks: TurnItem[][] = [];

    // 吸收一个回合：若以 user 开头，顺延吞并后续线性非 user 节点直到下一个 user 或分叉
    if (cursor.kind === "user") {
      userId = cursor.id;
      prompt = cursor.preview || "(empty user message)";
    } else {
      reply = cursor.preview || `[${cursor.kind}]`;
      if (cursor.tool_calls?.length) toolCount += cursor.tool_calls.length;
    }

    let next: TreeNode | null = null;
    let scan: TreeNode = cursor;

    while (true) {
      const kids = scan.children || [];
      if (kids.length === 0) {
        next = null;
        break;
      }
      if (kids.length > 1) {
        // 分叉点：把 active 分支继续留在主线，其余分支挂入 forks
        const activeIdx = kids.findIndex((k) => k.active);
        const primaryIdx = activeIdx >= 0 ? activeIdx : 0;
        kids.forEach((k, i) => {
          if (i !== primaryIdx) {
            forks.push(buildBranchTurns(k));
          }
        });
        next = kids[primaryIdx];
        break;
      }
      const only = kids[0];
      if (only.kind === "user") {
        next = only;
        break;
      }
      // 同一回合内的 provider / tool / event 消息
      scan = only;
      endNode = scan;
      if (scan.active) anyActive = true;
      if (scan.head) anyHead = true;
      if (scan.tool_calls?.length) toolCount += scan.tool_calls.length;
      if (scan.kind === "provider" && scan.preview) {
        reply = scan.preview;
      }
    }

    items.push({
      id: endNode.id,
      userId,
      prompt: prompt || `[${cursor.kind}]`,
      reply,
      timestamp: endNode.timestamp || cursor.timestamp,
      head: anyHead,
      active: anyActive,
      toolCount,
      forks,
    });
    cursor = next;
  }

  return items;
}

export function TreeView({
  tree,
  onRewind,
}: {
  tree: Tree;
  onRewind: (id: string) => void;
}) {
  const [mode, setMode] = useState<"turns" | "raw">("turns");
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [selected, setSelected] = useState<{
    id: string;
    label: string;
    preview: string;
    head: boolean;
    active?: boolean;
  } | null>(null);

  const toggle = (id: string) =>
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const turnBranches = useMemo(() => tree.roots.map((r) => buildBranchTurns(r)), [tree.roots]);

  const renderTurnList = (list: TurnItem[], depth: number): React.ReactNode => (
    <div className={cn(depth > 0 && "mt-1 ml-4 border-l border-[var(--border)] pl-3")}>
      {list.map((t) => {
        const isSel = selected?.id === t.id;
        const timeStr = fmtTime(t.timestamp);
        return (
          <div key={t.id} className="mb-1">
            <button
              type="button"
              onClick={() =>
                setSelected({
                  id: t.id,
                  label: t.userId ? "Turn" : "Node",
                  preview: t.reply ? `${t.prompt} → ${t.reply}` : t.prompt,
                  head: t.head,
                  active: t.active,
                })
              }
              className={cn(
                "flex w-full items-start gap-2 rounded-lg px-2.5 py-2 text-left transition-colors",
                isSel
                  ? "bg-[var(--accent)] text-[var(--accent-foreground)]"
                  : t.active
                    ? "hover:bg-[var(--accent)]/65"
                    : "text-[var(--muted-foreground)] hover:bg-[var(--accent)]/50",
              )}
            >
              <span
                className={cn(
                  "mt-1.5 size-2 shrink-0 rounded-full",
                  t.head
                    ? "bg-[var(--primary)]"
                    : t.active
                      ? "bg-[var(--foreground)]/55"
                      : "bg-[var(--muted-foreground)]/30",
                )}
              />
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5">
                  <span
                    className={cn(
                      "truncate text-[12.5px]",
                      t.active ? "font-medium text-[var(--foreground)]" : "text-[var(--muted-foreground)]",
                    )}
                  >
                    {t.prompt}
                  </span>
                  {t.head && (
                    <span className="shrink-0 rounded bg-[var(--primary)]/15 px-1.5 py-0.5 text-[9.5px] font-semibold text-[var(--primary)]">
                      head
                    </span>
                  )}
                  <span className="flex-1" />
                  {t.toolCount > 0 && (
                    <span className="mono shrink-0 text-[9.5px] text-[var(--faint)]">{t.toolCount}t</span>
                  )}
                  {timeStr && <span className="shrink-0 text-[9.5px] text-[var(--faint)]">{timeStr}</span>}
                </div>
                {t.reply && (
                  <div className="mt-0.5 truncate text-[11.5px] text-[var(--muted-foreground)]">{t.reply}</div>
                )}
              </div>
            </button>

            {t.forks.map((branch, idx) => (
              <div key={`${t.id}-f-${idx}`} className="mt-0.5">
                <div className="ml-4 flex items-center gap-1 text-[10px] text-[var(--faint)]">
                  <GitBranchIcon className="size-3" />
                  <span>Alternate branch</span>
                </div>
                {renderTurnList(branch, depth + 1)}
              </div>
            ))}
          </div>
        );
      })}
    </div>
  );

  const renderRawNodes = (nodes: TreeNode[]): React.ReactNode => {
    if (nodes.length === 0) return null;
    if (nodes.length === 1) {
      const n = nodes[0];
      const isSel = selected?.id === n.id;
      return (
        <div key={n.id}>
          <button
            type="button"
            title={n.id}
            onClick={() =>
              setSelected({
                id: n.id,
                label: n.kind,
                preview: n.preview,
                head: n.head,
                active: n.active,
              })
            }
            className={cn(
              "mono flex w-full items-center gap-1.5 rounded px-2 py-0.5 text-left text-[11px] hover:bg-[var(--accent)]/60",
              isSel && "bg-[var(--accent)]",
              n.head
                ? "font-semibold text-[var(--primary)]"
                : n.active
                  ? "text-[var(--foreground)]"
                  : "text-[var(--muted-foreground)]",
            )}
          >
            <GitCommitHorizontalIcon className="size-3 shrink-0 opacity-60" />
            <span className="shrink-0">
              {n.kind}:{String(n.id).slice(0, 10)}
            </span>
            {n.head && <span className="text-[9.5px] font-bold">←head</span>}
            <span className="truncate font-normal text-[var(--muted-foreground)]">{n.preview}</span>
          </button>
          {renderRawNodes(n.children || [])}
        </div>
      );
    }
    return nodes.map((n) => {
      const hasKids = (n.children?.length ?? 0) > 0;
      const isCollapsed = collapsed.has(n.id);
      const isSel = selected?.id === n.id;
      return (
        <div key={n.id}>
          <div className="flex items-center gap-0.5">
            {hasKids ? (
              <button
                type="button"
                onClick={() => toggle(n.id)}
                className="flex size-4 shrink-0 items-center justify-center rounded text-[var(--primary)] hover:bg-[var(--accent)]"
              >
                <ChevronRightIcon className={cn("size-3 transition-transform", !isCollapsed && "rotate-90")} />
              </button>
            ) : (
              <span className="size-4 shrink-0" />
            )}
            <button
              type="button"
              title={n.id}
              onClick={() =>
                setSelected({
                  id: n.id,
                  label: n.kind,
                  preview: n.preview,
                  head: n.head,
                  active: n.active,
                })
              }
              className={cn(
                "mono flex min-w-0 flex-1 items-center gap-1.5 rounded px-1.5 py-0.5 text-left text-[11px] hover:bg-[var(--accent)]/60",
                isSel && "bg-[var(--accent)]",
                n.head
                  ? "font-semibold text-[var(--primary)]"
                  : n.active
                    ? "text-[var(--foreground)]"
                    : "text-[var(--muted-foreground)]",
              )}
            >
              <span className="shrink-0">
                {n.kind}:{String(n.id).slice(0, 10)}
              </span>
              {n.head && <span className="text-[9.5px] font-bold">←head</span>}
              <span className="truncate font-normal text-[var(--muted-foreground)]">{n.preview}</span>
            </button>
          </div>
          {!isCollapsed && <div className="ml-4 border-l border-[var(--border)]/70 pl-1">{renderRawNodes(n.children || [])}</div>}
        </div>
      );
    });
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center justify-between border-b border-[var(--border)] px-4 py-2 text-[11.5px]">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setMode("turns")}
            className={cn(
              "rounded-md px-2 py-0.5",
              mode === "turns"
                ? "bg-[var(--accent)] font-medium text-[var(--accent-foreground)]"
                : "text-[var(--muted-foreground)] hover:bg-[var(--accent)]/50",
            )}
          >
            Turns
          </button>
          <button
            type="button"
            onClick={() => setMode("raw")}
            className={cn(
              "rounded-md px-2 py-0.5",
              mode === "raw"
                ? "bg-[var(--accent)] font-medium text-[var(--accent-foreground)]"
                : "text-[var(--muted-foreground)] hover:bg-[var(--accent)]/50",
            )}
          >
            All messages
          </button>
        </div>
        <span className="mono text-[10.5px] text-[var(--faint)]">
          head={tree.head ? tree.head.slice(0, 12) : "none"}
        </span>
      </div>

      <div className="flex-1 overflow-auto p-3">
        {tree.roots.length === 0 ? (
          <p className="mt-12 text-center text-[12px] text-[var(--faint)]">No messages in this agent yet.</p>
        ) : mode === "turns" ? (
          turnBranches.map((list, idx) => (
            <div key={idx} className={cn(idx > 0 && "mt-4 border-t border-[var(--border)] pt-3")}>
              {renderTurnList(list, 0)}
            </div>
          ))
        ) : (
          renderRawNodes(tree.roots)
        )}
      </div>

      {selected && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border)] bg-[var(--surface-raised)] px-4 py-2.5 text-[12px]">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className="mono text-[11px] font-semibold">
                {selected.label}:{selected.id.slice(0, 12)}
              </span>
              {selected.head && (
                <span className="rounded bg-[var(--primary)]/15 px-1.5 py-0.5 text-[10px] font-medium text-[var(--primary)]">
                  current head
                </span>
              )}
              {!selected.head && selected.active && (
                <span className="rounded bg-[var(--accent)] px-1.5 py-0.5 text-[10px] text-[var(--muted-foreground)]">
                  on active path
                </span>
              )}
            </div>
            <div className="truncate text-[11.5px] text-[var(--muted-foreground)]">{selected.preview}</div>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => setSelected(null)}
              className="rounded-md border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1 text-[11.5px] text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
            >
              Close
            </button>
            <button
              type="button"
              disabled={selected.head}
              onClick={() => {
                onRewind(selected.id);
                setSelected(null);
              }}
              className={cn(
                "rounded-md px-2.5 py-1 text-[11.5px] font-medium",
                selected.head
                  ? "cursor-not-allowed bg-[var(--muted)] text-[var(--faint)]"
                  : "bg-[var(--primary)] text-[var(--primary-foreground)] hover:opacity-90",
              )}
            >
              Switch head here
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
