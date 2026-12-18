import React, { useEffect, useState } from "react";
import {
  CopyIcon,
  DownloadIcon,
  PauseIcon,
  PlayIcon,
  RefreshCwIcon,
  SquareIcon,
  XIcon,
  ZapOffIcon,
} from "lucide-react";
import { api, type BackgroundTask } from "../api";
import { cn, copyText } from "../utils";
import { CodeBlock } from "./Markdown";

export type InspectorTab = "controls" | "tasks" | "context" | "snapshot";

export function InspectorDrawer({
  open,
  tab,
  onTabChange,
  onClose,
  agentId,
  paused,
  busy,
  onPauseToggle,
  onCancel,
  onAbort,
  onNotify,
}: {
  open: boolean;
  tab: InspectorTab;
  onTabChange: (tab: InspectorTab) => void;
  onClose: () => void;
  agentId: string | null;
  paused: boolean;
  busy: boolean;
  onPauseToggle: () => void;
  onCancel: () => void;
  onAbort: () => void;
  onNotify: (kind: "error" | "success" | "info", message: string) => void;
}) {
  const [tasks, setTasks] = useState<BackgroundTask[]>([]);
  const [contextLines, setContextLines] = useState<string[]>([]);
  const [snapshotJson, setSnapshotJson] = useState<string>("");
  const [loading, setLoading] = useState(false);

  const refreshTab = async (activeTab: InspectorTab) => {
    setLoading(true);
    try {
      if (activeTab === "tasks" && agentId) {
        setTasks(await api.tasks(agentId));
      } else if (activeTab === "context" && agentId) {
        const res = await api.command(agentId, "/context v");
        setContextLines(res.lines || []);
      } else if (activeTab === "snapshot") {
        const snap = await api.snapshot();
        setSnapshotJson(JSON.stringify(snap, null, 2));
      }
    } catch (err) {
      onNotify("error", (err as Error).message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) refreshTab(tab);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, tab, agentId]);

  if (!open) return null;

  return (
    <aside className="flex h-full w-[320px] shrink-0 flex-col border-l border-[var(--border)] bg-[var(--surface)] lg:w-[350px]">
      <div className="flex items-center justify-between border-b border-[var(--border)] px-3 py-2">
        <div className="flex items-center gap-1">
          {(["controls", "tasks", "context", "snapshot"] as const).map((t) => (
            <button
              key={t}
              type="button"
              onClick={() => onTabChange(t)}
              className={cn(
                "rounded-md px-2 py-1 text-[11.5px] capitalize",
                tab === t
                  ? "bg-[var(--accent)] font-medium text-[var(--accent-foreground)]"
                  : "text-[var(--muted-foreground)] hover:bg-[var(--accent)]/50",
              )}
            >
              {t}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-1">
          {tab !== "controls" && (
            <button
              type="button"
              onClick={() => refreshTab(tab)}
              title="Refresh"
              className="flex size-6 items-center justify-center rounded text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
            >
              <RefreshCwIcon className={cn("size-3.5", loading && "animate-spin")} />
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close inspector"
            className="flex size-6 items-center justify-center rounded text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
          >
            <XIcon className="size-3.5" />
          </button>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-3 text-[12px]">
        {tab === "controls" && (
          <div className="flex flex-col gap-3">
            {!agentId ? (
              <p className="text-[var(--faint)]">Select an agent first.</p>
            ) : (
              <>
                <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-raised)] p-2.5">
                  <div className="text-[10.5px] uppercase tracking-wide text-[var(--faint)]">Agent ID</div>
                  <div className="mt-1 flex items-center justify-between gap-2">
                    <span className="mono truncate text-[11.5px]">{agentId}</span>
                    <button
                      type="button"
                      onClick={async () => {
                        if (await copyText(agentId)) onNotify("success", "Copied agent ID");
                      }}
                      className="rounded p-1 text-[var(--muted-foreground)] hover:bg-[var(--accent)]"
                      title="Copy ID"
                    >
                      <CopyIcon className="size-3" />
                    </button>
                  </div>
                </div>

                <div className="flex flex-col gap-1.5">
                  <div className="text-[10.5px] uppercase tracking-wide text-[var(--faint)]">Lifecycle</div>
                  <button
                    type="button"
                    onClick={onPauseToggle}
                    className="flex items-center gap-2 rounded-lg border border-[var(--border)] px-3 py-2 text-left hover:bg-[var(--accent)]"
                  >
                    {paused ? <PlayIcon className="size-3.5 text-[var(--success)]" /> : <PauseIcon className="size-3.5 text-[var(--warning)]" />}
                    <span>{paused ? "Resume agent" : "Pause agent"}</span>
                  </button>
                  <button
                    type="button"
                    disabled={!busy}
                    onClick={onAbort}
                    className="flex items-center gap-2 rounded-lg border border-[var(--border)] px-3 py-2 text-left hover:bg-[var(--accent)] disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <ZapOffIcon className="size-3.5" />
                    <span>Abort current turn</span>
                  </button>
                  <button
                    type="button"
                    disabled={!busy}
                    onClick={onCancel}
                    className="flex items-center gap-2 rounded-lg border border-[var(--destructive)]/35 px-3 py-2 text-left text-[var(--destructive)] hover:bg-[var(--destructive-soft)] disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <SquareIcon className="size-3.5" />
                    <span>Cancel agent</span>
                  </button>
                </div>

                <div className="flex flex-col gap-1.5">
                  <div className="text-[10.5px] uppercase tracking-wide text-[var(--faint)]">Export chain</div>
                  <a
                    href={api.exportUrl(agentId, "md", true)}
                    download
                    className="flex items-center gap-2 rounded-lg border border-[var(--border)] px-3 py-2 hover:bg-[var(--accent)]"
                  >
                    <DownloadIcon className="size-3.5 text-[var(--muted-foreground)]" />
                    <span>Download Markdown (.md)</span>
                  </a>
                  <a
                    href={api.exportUrl(agentId, "jsonl", true)}
                    download
                    className="flex items-center gap-2 rounded-lg border border-[var(--border)] px-3 py-2 hover:bg-[var(--accent)]"
                  >
                    <DownloadIcon className="size-3.5 text-[var(--muted-foreground)]" />
                    <span>Download JSON (.json)</span>
                  </a>
                </div>
              </>
            )}
          </div>
        )}

        {tab === "tasks" && (
          <div className="flex flex-col gap-2">
            {!agentId ? (
              <p className="text-[var(--faint)]">Select an agent first.</p>
            ) : tasks.length === 0 ? (
              <p className="text-[var(--faint)]">No background tasks.</p>
            ) : (
              tasks.map((t) => (
                <div
                  key={t.task_id}
                  className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] px-2.5 py-2"
                >
                  <div className="min-w-0 flex-1">
                    <div className="mono truncate text-[11px]">{t.task_id}</div>
                    <div className="text-[10.5px] text-[var(--muted-foreground)]">
                      {t.cancelled ? "cancelled" : t.done ? "done" : "running"}
                    </div>
                  </div>
                  {!t.done && !t.cancelled && (
                    <button
                      type="button"
                      onClick={async () => {
                        try {
                          await api.cancelTask(agentId, t.task_id);
                          onNotify("info", `Cancelled task ${t.task_id}`);
                          refreshTab("tasks");
                        } catch (err) {
                          onNotify("error", (err as Error).message);
                        }
                      }}
                      className="rounded border border-[var(--destructive)]/40 px-2 py-0.5 text-[11px] text-[var(--destructive)] hover:bg-[var(--destructive-soft)]"
                    >
                      Cancel
                    </button>
                  )}
                </div>
              ))
            )}
          </div>
        )}

        {tab === "context" && (
          <div>
            {contextLines.length === 0 ? (
              <p className="text-[var(--faint)]">{loading ? "Loading…" : "No context breakdown available."}</p>
            ) : (
              <CodeBlock code={contextLines.join("\n")} lang="text" label="/context v" />
            )}
          </div>
        )}

        {tab === "snapshot" && (
          <div>
            {snapshotJson ? (
              <CodeBlock code={snapshotJson} lang="json" label="Runtime snapshot" />
            ) : (
              <p className="text-[var(--faint)]">{loading ? "Loading…" : "No snapshot loaded."}</p>
            )}
          </div>
        )}
      </div>
    </aside>
  );
}
