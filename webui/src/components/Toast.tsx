import React from "react";
import { AlertCircleIcon, CheckCircle2Icon, InfoIcon, XIcon } from "lucide-react";
import { cn } from "../utils";

export interface ToastItem {
  id: number;
  kind: "error" | "success" | "info";
  message: string;
}

export function ToastStack({
  items,
  onDismiss,
}: {
  items: ToastItem[];
  onDismiss: (id: number) => void;
}) {
  if (items.length === 0) return null;
  return (
    <div
      className="pointer-events-none fixed right-4 bottom-20 z-50 flex max-w-[360px] flex-col gap-2"
      role="status"
      aria-live="polite"
    >
      {items.map((t) => (
        <div
          key={t.id}
          className={cn(
            "pointer-events-auto flex items-start gap-2 rounded-lg border px-3 py-2 text-[12px] shadow-sm backdrop-blur-sm",
            t.kind === "error" &&
              "border-[var(--destructive)]/40 bg-[var(--destructive-soft)] text-[var(--destructive)]",
            t.kind === "success" &&
              "border-[var(--success)]/35 bg-[var(--surface)] text-[var(--foreground)]",
            t.kind === "info" &&
              "border-[var(--border)] bg-[var(--surface)] text-[var(--foreground)]",
          )}
        >
          {t.kind === "error" ? (
            <AlertCircleIcon className="mt-0.5 size-3.5 shrink-0" />
          ) : t.kind === "success" ? (
            <CheckCircle2Icon className="mt-0.5 size-3.5 shrink-0 text-[var(--success)]" />
          ) : (
            <InfoIcon className="mt-0.5 size-3.5 shrink-0 text-[var(--primary)]" />
          )}
          <span className="min-w-0 flex-1 break-words">{t.message}</span>
          <button
            type="button"
            onClick={() => onDismiss(t.id)}
            aria-label="Dismiss notification"
            className="rounded p-0.5 opacity-70 hover:opacity-100"
          >
            <XIcon className="size-3" />
          </button>
        </div>
      ))}
    </div>
  );
}
