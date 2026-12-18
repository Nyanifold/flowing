import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangleIcon,
  BrainIcon,
  CheckIcon,
  ChevronRightIcon,
  CopyIcon,
  GitBranchIcon,
  LayersIcon,
  Loader2Icon,
  WrenchIcon,
  XIcon,
} from "lucide-react";
import type { Message } from "../api";
import { cn, copyText, fmtTime, fmtTokens, primaryParam } from "../utils";
import { CodeBlock, Md } from "./Markdown";

// ---- MessageResponse（流式呼吸点 + 分块增量 Markdown） ----
export function MessageResponse({ text, streaming }: { text: string; streaming?: boolean }) {
  return (
    <div className="flex w-full max-w-full items-start gap-2.5 text-sm leading-relaxed">
      <span className="relative mt-2 size-2 shrink-0">
        <span
          className={cn(
            "absolute inset-0 rounded-full transition-colors",
            streaming ? "streaming-dot" : "bg-[var(--muted-foreground)]/35",
          )}
        />
      </span>
      <div className="min-w-0 flex-1">
        <Md text={text} />
      </div>
    </div>
  );
}

// ---- Reasoning（思考折叠；hidden="until-found" 保持浏览器 Ctrl+F 可搜；
// 单调高度占位避免收起瞬间跳跃） -------------------------------------------
export function Reasoning({ text, streaming }: { text: string; streaming?: boolean }) {
  const [open, setOpen] = useState(Boolean(streaming));
  const [start, setStart] = useState<number | null>(streaming ? Date.now() : null);
  const [duration, setDuration] = useState<number | null>(null);
  const autoClosed = useRef(false);
  const bodyRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (streaming && start === null) setStart(Date.now());
    if (!streaming && start !== null) {
      setDuration(Math.max(1, Math.ceil((Date.now() - start) / 1000)));
      setStart(null);
    }
  }, [streaming, start]);

  useEffect(() => {
    if (!streaming && open && !autoClosed.current) {
      const t = setTimeout(() => {
        setOpen(false);
        autoClosed.current = true;
      }, 900);
      return () => clearTimeout(t);
    }
  }, [streaming, open]);

  // 监听 beforematch，使 Ctrl+F 命中折叠内容时自动展开
  useEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    const onMatch = () => setOpen(true);
    el.addEventListener("beforematch", onMatch);
    return () => el.removeEventListener("beforematch", onMatch);
  }, []);

  const previewLine = useMemo(() => {
    const lines = text.split("\n").map((s) => s.trim()).filter(Boolean);
    const last = lines[lines.length - 1] || "";
    return last.length > 72 ? last.slice(0, 72) + "…" : last;
  }, [text]);

  return (
    <div className="not-prose">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex max-w-full items-center gap-1.5 rounded px-1 py-0.5 text-left text-[12px] text-[var(--muted-foreground)] hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
      >
        <BrainIcon className="size-3.5 shrink-0" />
        <span className={cn("shrink-0", streaming && "italic text-[var(--foreground)]/80")}>
          {streaming ? "Thinking…" : duration != null ? `Thought for ${duration}s` : "Thought process"}
        </span>
        {!open && previewLine && (
          <span className="truncate text-[11.5px] text-[var(--faint)]">{previewLine}</span>
        )}
        <ChevronRightIcon className={cn("size-3.5 shrink-0 transition-transform", open && "rotate-90")} />
      </button>
      <div
        ref={bodyRef}
        hidden={!open ? ("until-found" as unknown as boolean) : undefined}
        className="mt-1 ml-1.5 max-h-[320px] overflow-y-auto border-l-2 border-[var(--border)] pl-3 text-[12px] leading-relaxed whitespace-pre-wrap text-[var(--muted-foreground)]"
      >
        {text}
      </div>
    </div>
  );
}

// ---- ToolCard（按内容形态智能渲染：JSON / 纯文本 / 错误；预览折叠 + Copy） ----
function detectOutputRender(output: unknown): { text: string; lang: string } {
  if (typeof output === "string") {
    const trimmed = output.trim();
    if (
      (trimmed.startsWith("{") && trimmed.endsWith("}")) ||
      (trimmed.startsWith("[") && trimmed.endsWith("]"))
    ) {
      try {
        return { text: JSON.stringify(JSON.parse(trimmed), null, 2), lang: "json" };
      } catch {
        // plain text fallback
      }
    }
    return { text: output, lang: "text" };
  }
  return { text: JSON.stringify(output, null, 2), lang: "json" };
}

export function ToolCard({
  name,
  args,
  output,
  status,
  streaming,
}: {
  name: string;
  args?: unknown;
  output?: unknown;
  status?: string | null;
  streaming?: boolean;
}) {
  const [open, setOpen] = useState(status === "error");
  const param = primaryParam(args);
  const argsJson = useMemo(() => JSON.stringify(args ?? {}, null, 2), [args]);
  const outInfo = useMemo(() => (output === undefined ? null : detectOutputRender(output)), [output]);

  const icon =
    status === "completed" ? (
      <CheckIcon className="size-3 shrink-0 text-[var(--success)]" />
    ) : status === "error" ? (
      <XIcon className="size-3 shrink-0 text-[var(--destructive)]" />
    ) : status === "blocked" ? (
      <AlertTriangleIcon className="size-3 shrink-0 text-[var(--warning)]" />
    ) : (
      <Loader2Icon className="size-3 shrink-0 animate-spin text-[var(--muted-foreground)]" />
    );

  return (
    <div className="not-prose w-full text-[12.5px]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className={cn(
          "flex max-w-full items-center gap-1.5 rounded px-1 py-0.5 text-left hover:bg-[var(--accent)]",
          status === "error" && "text-[var(--destructive)]",
        )}
      >
        <WrenchIcon className="size-3.5 shrink-0 text-[var(--muted-foreground)]" />
        <span className="font-medium text-[var(--primary)]">{name}</span>
        {icon}
        {param && !open && (
          <span className="mono truncate text-[11px] text-[var(--muted-foreground)]">{param}</span>
        )}
        {streaming && <span className="text-[10.5px] italic text-[var(--faint)]">running…</span>}
        <ChevronRightIcon
          className={cn("size-3.5 shrink-0 text-[var(--muted-foreground)] transition-transform", open && "rotate-90")}
        />
      </button>
      {open && (
        <div className="mt-1 ml-1.5 flex flex-col gap-1 border-l-2 border-[var(--border)] pl-3">
          <CodeBlock code={argsJson} lang="json" label="Parameters" maxPreviewLines={12} />
          {outInfo && (
            <CodeBlock
              code={outInfo.text.length > 200_000 ? outInfo.text.slice(0, 200_000) + "\n… (truncated)" : outInfo.text}
              lang={outInfo.lang}
              label={status === "error" ? "Error" : "Result"}
              maxPreviewLines={16}
            />
          )}
        </div>
      )}
    </div>
  );
}

// ---- ActivityGroup（合并连续的思考/工具步骤，减少视觉噪音） ----
export function ActivityGroup({
  items,
  streaming,
  toolCount,
  hasThinking,
  hasError,
}: {
  items: React.ReactNode[];
  streaming?: boolean;
  toolCount: number;
  hasThinking: boolean;
  hasError: boolean;
}) {
  const [open, setOpen] = useState(Boolean(streaming || hasError));
  const autoClosed = useRef(false);

  useEffect(() => {
    if (!streaming && open && !hasError && !autoClosed.current && items.length >= 2) {
      const t = setTimeout(() => {
        setOpen(false);
        autoClosed.current = true;
      }, 900);
      return () => clearTimeout(t);
    }
  }, [streaming, open, hasError, items.length]);

  if (items.length <= 1) {
    return <div className="flex flex-col gap-1">{items}</div>;
  }

  const parts: string[] = [];
  if (hasThinking) parts.push("Thought");
  if (toolCount > 0) parts.push(`${toolCount} tool${toolCount > 1 ? "s" : ""}`);
  const summary = parts.join(" · ") || `${items.length} steps`;

  return (
    <div className="rounded-lg border border-[var(--border)]/80 bg-[var(--surface-raised)]/50 px-2 py-1">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center gap-1.5 py-0.5 text-left text-[11.5px] text-[var(--muted-foreground)] hover:text-[var(--foreground)]"
      >
        <LayersIcon className="size-3.5 shrink-0" />
        <span className={cn("font-medium", hasError && "text-[var(--destructive)]")}>{summary}</span>
        {streaming && <Loader2Icon className="size-3 animate-spin text-[var(--primary)]" />}
        {hasError && <span className="text-[10.5px] text-[var(--destructive)]">(error)</span>}
        <span className="flex-1" />
        <ChevronRightIcon className={cn("size-3.5 transition-transform", open && "rotate-90")} />
      </button>
      {open && <div className="mt-1 flex flex-col gap-1.5 pb-1">{items}</div>}
    </div>
  );
}

// ---- MessageActionBar（复制 / 时间戳 / usage / 分支） ----
function MessageActionBar({
  text,
  timestamp,
  usageTokens,
  partial,
  branchTitle,
  onBranch,
  alignRight,
}: {
  text?: string;
  timestamp?: string | null;
  usageTokens?: number | null;
  partial?: boolean;
  branchTitle?: string;
  onBranch?: () => void;
  alignRight?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const timeLabel = fmtTime(timestamp);

  const onCopy = async () => {
    if (!text) return;
    if (await copyText(text)) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    }
  };

  return (
    <div
      className={cn(
        "hover-reveal mt-0.5 flex items-center gap-2 text-[10.5px] text-[var(--faint)]",
        alignRight && "justify-end",
      )}
    >
      {timeLabel && <span>{timeLabel}</span>}
      {usageTokens ? <span className="mono">{fmtTokens(usageTokens)} tok</span> : null}
      {partial && <span className="text-[var(--warning)]">partial</span>}
      {text && (
        <button
          type="button"
          onClick={onCopy}
          title="Copy message"
          className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
        >
          {copied ? <CheckIcon className="size-3 text-[var(--success)]" /> : <CopyIcon className="size-3" />}
        </button>
      )}
      {onBranch && (
        <button
          type="button"
          onClick={onBranch}
          title={branchTitle || "Branch from here"}
          className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
        >
          <GitBranchIcon className="size-3" />
        </button>
      )}
    </div>
  );
}

// ---- MessageRow ----
export function MessageRow({
  m,
  toolResults,
  onBranchAt,
  isHead,
}: {
  m: Message;
  toolResults: Map<string, Message>;
  onBranchAt?: (messageId: string, kind: string) => void;
  isHead?: boolean;
}) {
  if (m.kind === "user") {
    const userText = (m.content || []).map((b) => b.text || "").join("");
    return (
      <div className="group my-2 flex flex-col items-end">
        <div className="max-w-[82%] whitespace-pre-wrap break-words rounded-2xl rounded-br-sm bg-[var(--user-bubble)] px-3.5 py-2 text-[13.5px] leading-relaxed text-[var(--user-bubble-fg)]">
          {userText}
        </div>
        <MessageActionBar
          text={userText}
          timestamp={m.timestamp}
          alignRight
          branchTitle="Branch from before/at this message"
          onBranch={onBranchAt ? () => onBranchAt(m.id, m.kind) : undefined}
        />
      </div>
    );
  }

  if (m.kind === "tool") return null;

  if (m.kind === "provider") {
    const processNodes: React.ReactNode[] = [];
    const texts: string[] = [];
    const mediaNodes: React.ReactNode[] = [];
    let toolCount = 0;
    let hasThinking = false;
    let hasError = false;

    (m.content || []).forEach((b, i) => {
      if (b.type === "thinking" && b.thinking) {
        hasThinking = true;
        processNodes.push(<Reasoning key={`t-${i}`} text={b.thinking} />);
      } else if (b.type === "tool_call") {
        toolCount++;
        const res = b.id ? toolResults.get(b.id) : undefined;
        if (res?.tool_status === "error") hasError = true;
        const out = res
          ? res.content.map((x) => (x.data !== undefined ? x.data : x.text || ""))
          : undefined;
        const outputVal = out ? (out.length === 1 ? out[0] : out.join("\n")) : undefined;
        processNodes.push(
          <ToolCard
            key={`tc-${i}`}
            name={b.name || "tool"}
            args={b.args || {}}
            status={res ? res.tool_status : "pending"}
            output={outputVal}
          />,
        );
      } else if (b.text) {
        texts.push(b.text);
      } else if (b.data !== undefined) {
        texts.push("```json\n" + JSON.stringify(b.data, null, 2) + "\n```");
      } else if (b.type && b.type !== "text") {
        mediaNodes.push(
          <div
            key={`m-${i}`}
            className="mono inline-flex items-center gap-1 rounded border border-[var(--border)] bg-[var(--muted)] px-2 py-0.5 text-[11px] text-[var(--muted-foreground)]"
          >
            [{b.type}] {b.name || b.mime_type || ""}
          </div>,
        );
      }
    });

    const bodyText = texts.join("\n").trim();
    const totalTok =
      typeof m.usage?.total_tokens === "number"
        ? m.usage.total_tokens
        : (typeof m.usage?.input_tokens === "number" ? m.usage.input_tokens : 0) +
          (typeof m.usage?.output_tokens === "number" ? m.usage.output_tokens : 0);

    return (
      <div className="group my-2 flex max-w-[94%] flex-col gap-1.5">
        {processNodes.length > 0 && (
          <ActivityGroup
            items={processNodes}
            toolCount={toolCount}
            hasThinking={hasThinking}
            hasError={hasError}
          />
        )}
        {mediaNodes.length > 0 && <div className="flex flex-wrap gap-1">{mediaNodes}</div>}
        {bodyText !== "" && <MessageResponse text={bodyText} />}
        <MessageActionBar
          text={bodyText || undefined}
          timestamp={m.timestamp}
          usageTokens={totalTok > 0 ? totalTok : null}
          partial={Boolean(m.partial)}
          branchTitle="Fork new branch from this reply"
          onBranch={onBranchAt && !isHead ? () => onBranchAt(m.id, m.kind) : undefined}
        />
      </div>
    );
  }

  // system / event / peer 等辅助消息
  const summary = (m.content || []).map((b) => b.text || "").join(" ").trim();
  return (
    <div className="mono mx-auto my-1.5 max-w-[90%] rounded-md border border-[var(--border)]/70 bg-[var(--muted)]/45 px-2.5 py-1 text-[10.5px] text-[var(--muted-foreground)]">
      <span className="font-semibold">
        [{m.kind}
        {m.source ? `:${m.source}` : ""}]
      </span>{" "}
      <span className="break-words">{summary.slice(0, 260)}{summary.length > 260 ? "…" : ""}</span>
    </div>
  );
}
