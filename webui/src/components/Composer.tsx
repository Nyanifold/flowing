import React, { useEffect, useMemo, useRef, useState } from "react";
import { ArrowUpIcon, SquareIcon, ZapOffIcon } from "lucide-react";
import type { CommandSpec, ContextUsage } from "../api";
import { cn, fmtTokens, fmtWindow, isImeKeyEvent } from "../utils";

export function Composer({
  value,
  onChange,
  onSend,
  onCancel,
  onAbort,
  onOpenContext,
  busy,
  paused,
  disabled,
  ctx,
  commands,
  history,
  textareaRef,
}: {
  value: string;
  onChange: (next: string) => void;
  onSend: () => void;
  onCancel: () => void;
  onAbort: () => void;
  onOpenContext: () => void;
  busy: boolean;
  paused: boolean;
  disabled: boolean;
  ctx: ContextUsage | null;
  commands: CommandSpec[];
  history: string[];
  textareaRef: React.RefObject<HTMLTextAreaElement | null>;
}) {
  const lastCompEndRef = useRef(0);
  const [historyIdx, setHistoryIdx] = useState<number | null>(null);
  const [draftBeforeHistory, setDraftBeforeHistory] = useState("");
  const [menuIdx, setMenuIdx] = useState(0);
  const [menuDismissed, setMenuDismissed] = useState(false);

  // 动态调整 textarea 高度
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(el.scrollHeight, 180) + "px";
  }, [value, textareaRef]);

  // slash 命令匹配菜单（数据源来自 GET /commands）
  const matchingCommands = useMemo(() => {
    if (menuDismissed || !value.startsWith("/") || value.includes("\n") || value.includes(" ")) {
      return [];
    }
    const q = value.slice(1).toLowerCase();
    const expanded: { cmd: string; usage: string; summary: string; scope: string }[] = [];
    for (const c of commands) {
      expanded.push({ cmd: `/${c.name}`, usage: c.usage, summary: c.summary, scope: c.scope });
      for (const a of c.aliases || []) {
        expanded.push({ cmd: `/${a}`, usage: `/${a}`, summary: c.summary, scope: c.scope });
      }
    }
    return expanded.filter((item) => item.cmd.slice(1).toLowerCase().includes(q));
  }, [value, commands, menuDismissed]);

  useEffect(() => {
    setMenuIdx(0);
  }, [value]);

  const applyCommand = (cmd: string) => {
    onChange(`${cmd} `);
    setMenuDismissed(true);
    textareaRef.current?.focus();
  };

  const ratio = ctx?.usage_ratio ?? (ctx?.context_window ? ctx.tokens / ctx.context_window : null);
  const pct = ratio == null ? 0 : Math.min(100, Math.round(ratio * 100));

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    // 严格保护 CJK 输入法组合态（含 compositionend 后 80ms 窗口）
    if (isImeKeyEvent(e, lastCompEndRef.current)) return;

    if (matchingCommands.length > 0) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setMenuIdx((i) => (i + 1) % matchingCommands.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setMenuIdx((i) => (i - 1 + matchingCommands.length) % matchingCommands.length);
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        applyCommand(matchingCommands[menuIdx].cmd);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setMenuDismissed(true);
        return;
      }
      if (e.key === "Enter" && !e.shiftKey && value !== matchingCommands[menuIdx].cmd) {
        // 若输入尚未完整匹配，先补全命令名而非直接发出报错
        if (value.length < matchingCommands[menuIdx].cmd.length) {
          e.preventDefault();
          applyCommand(matchingCommands[menuIdx].cmd);
          return;
        }
      }
    }

    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!disabled && value.trim()) {
        setHistoryIdx(null);
        setMenuDismissed(false);
        onSend();
      }
      return;
    }

    // 历史回溯（光标在首行起点按 ArrowUp / 在末尾按 ArrowDown）
    const el = e.currentTarget;
    if (e.key === "ArrowUp" && el.selectionStart === 0 && el.selectionEnd === 0 && history.length > 0) {
      e.preventDefault();
      if (historyIdx === null) {
        setDraftBeforeHistory(value);
        setHistoryIdx(history.length - 1);
        onChange(history[history.length - 1]);
      } else if (historyIdx > 0) {
        const next = historyIdx - 1;
        setHistoryIdx(next);
        onChange(history[next]);
      }
      return;
    }
    if (
      e.key === "ArrowDown" &&
      historyIdx !== null &&
      el.selectionStart === value.length &&
      el.selectionEnd === value.length
    ) {
      e.preventDefault();
      if (historyIdx < history.length - 1) {
        const next = historyIdx + 1;
        setHistoryIdx(next);
        onChange(history[next]);
      } else {
        setHistoryIdx(null);
        onChange(draftBeforeHistory);
      }
    }
  };

  return (
    <footer className="relative px-3 pb-3 pt-1.5 sm:px-4">
      <div className="mx-auto max-w-[880px]">
        {/* slash 命令自动补全菜单 */}
        {matchingCommands.length > 0 && (
          <div
            role="listbox"
            className="mb-1.5 max-h-[220px] overflow-y-auto rounded-lg border border-[var(--border)] bg-[var(--surface)] p-1 shadow-sm"
          >
            {matchingCommands.map((item, idx) => (
              <button
                key={item.cmd}
                type="button"
                role="option"
                aria-selected={idx === menuIdx}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => applyCommand(item.cmd)}
                className={cn(
                  "flex w-full items-center gap-2 rounded-md px-2 py-1 text-left text-[12px]",
                  idx === menuIdx
                    ? "bg-[var(--accent)] text-[var(--accent-foreground)]"
                    : "hover:bg-[var(--accent)]/60",
                )}
              >
                <span className="mono shrink-0 font-medium text-[var(--primary)]">{item.usage}</span>
                <span className="truncate text-[11px] text-[var(--muted-foreground)]">{item.summary}</span>
                <span className="ml-auto shrink-0 rounded bg-[var(--muted)] px-1 text-[9.5px] text-[var(--faint)]">
                  {item.scope}
                </span>
              </button>
            ))}
          </div>
        )}

        {/* 上下文占用条（可点击打开详情） */}
        <button
          type="button"
          onClick={onOpenContext}
          title="Click to inspect context breakdown"
          className="relative mb-1.5 block h-[15px] w-full overflow-hidden rounded-full border border-[var(--border)] bg-[var(--surface)] text-left transition-colors hover:border-[var(--ring)]/60"
        >
          <div
            className="h-full transition-[width] duration-300"
            style={{
              width: `${pct}%`,
              background:
                ratio != null && ratio > 0.85
                  ? "var(--destructive)"
                  : ratio != null && ratio > 0.7
                    ? "var(--warning)"
                    : "var(--primary)",
              opacity: 0.25,
            }}
          />
          <span className="mono absolute inset-0 flex items-center justify-center text-[10px] text-[var(--muted-foreground)]">
            {ratio == null
              ? "context n/a"
              : `${fmtTokens(ctx?.tokens ?? 0)} / ${fmtWindow(ctx?.context_window ?? 0)} (${pct}%)`}
            {paused ? " · paused" : ""}
          </span>
        </button>

        {/* 圆角输入条 */}
        <div
          className={cn(
            "flex items-end gap-2 rounded-xl border bg-[var(--surface)] p-2 transition-colors focus-within:border-[var(--ring)]",
            paused ? "border-[var(--warning)]/60" : "border-[var(--input)]",
          )}
        >
          <textarea
            ref={textareaRef}
            value={value}
            rows={1}
            disabled={disabled}
            spellCheck={false}
            placeholder={
              disabled
                ? "Select or create an agent to start…"
                : busy
                  ? "Generating… (click Stop to cancel, or type next message)"
                  : "Message or /command (Enter to send, Shift+Enter for newline)"
            }
            onCompositionEnd={() => {
              lastCompEndRef.current = Date.now();
            }}
            onChange={(e) => {
              setMenuDismissed(false);
              setHistoryIdx(null);
              onChange(e.target.value);
            }}
            onKeyDown={onKeyDown}
            className="max-h-[180px] flex-1 resize-none bg-transparent px-1 py-1 text-[13.5px] leading-relaxed outline-none placeholder:text-[var(--faint)] disabled:cursor-not-allowed"
          />
          {busy ? (
            <div className="flex items-center gap-1">
              <button
                type="button"
                title="Abort current turn only"
                onMouseDown={(e) => e.preventDefault()}
                onClick={onAbort}
                className="flex size-8 items-center justify-center rounded-lg border border-[var(--border)] bg-[var(--surface)] text-[var(--muted-foreground)] hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
              >
                <ZapOffIcon className="size-3.5" />
              </button>
              <button
                type="button"
                title="Cancel agent run (Esc)"
                onMouseDown={(e) => e.preventDefault()}
                onClick={onCancel}
                className="flex size-8 items-center justify-center rounded-lg bg-[var(--destructive)] text-white hover:opacity-90"
              >
                <SquareIcon className="size-3.5" />
              </button>
            </div>
          ) : (
            <button
              type="button"
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => {
                if (!disabled && value.trim()) onSend();
              }}
              disabled={disabled || !value.trim()}
              title="Send (Enter)"
              className="flex size-8 items-center justify-center rounded-lg bg-[var(--primary)] text-[var(--primary-foreground)] transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-35"
            >
              <ArrowUpIcon className="size-4" />
            </button>
          )}
        </div>
      </div>
    </footer>
  );
}
