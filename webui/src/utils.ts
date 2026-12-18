import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** 窗口容量格式化：>=1M 以 M 显示，小数位非 0 时保留一位（1M / 1.5M）。 */
export function fmtWindow(w: number): string {
  if (!w || w <= 0) return "?";
  if (w >= 1_000_000) {
    const m = w / 1_000_000;
    return (m % 1 === 0 ? m.toFixed(0) : m.toFixed(1)) + "M";
  }
  if (w >= 1000) {
    return (w / 1000).toFixed(w % 1000 === 0 ? 0 : 1) + "k";
  }
  return String(w);
}

export function fmtTokens(n: number): string {
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + "M";
  if (n >= 1000) return (n / 1000).toFixed(1) + "k";
  return String(n);
}

export function fmtTime(ts?: string | null): string | null {
  if (!ts) return null;
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return null;
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (sameDay) return `${hh}:${mm}`;
  const mo = String(d.getMonth() + 1).padStart(2, "0");
  const da = String(d.getDate()).padStart(2, "0");
  return `${mo}-${da} ${hh}:${mm}`;
}

/** 从工具参数提取一个可读的主参数摘要。 */
export function primaryParam(input: unknown): string | null {
  if (!input || typeof input !== "object") return null;
  const rec = input as Record<string, unknown>;
  for (const key of ["path", "file_path", "command", "cmd", "pattern", "url", "query", "agent_id", "name"]) {
    const v = rec[key];
    if (typeof v === "string" && v.trim().length > 0) {
      const s = v.replace(/\s+/g, " ").trim();
      return s.length > 60 ? s.slice(0, 60) + "…" : s;
    }
  }
  const first = Object.values(rec).find((v) => typeof v === "string" && v.trim().length > 0);
  if (typeof first === "string") {
    const s = first.replace(/\s+/g, " ").trim();
    return s.length > 60 ? s.slice(0, 60) + "…" : s;
  }
  return null;
}

/** 安全复制文本（兼容非 HTTPS localhost 回退）。 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fallback below
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export function safeGetStorage(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function safeSetStorage(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // quota / private mode
  }
}

export function safeRemoveStorage(key: string): void {
  try {
    localStorage.removeItem(key);
  } catch {
    // ignore
  }
}

export function genRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * 将 Markdown 按顶层块切分（尊重代码围栏），让流式渲染时已稳定的前序块
 * 走 React.memo，仅尾部未稳定块重新解析（避免长回复 O(N^2) 重绘）。
 */
export function splitMarkdownBlocks(markdown: string): string[] {
  if (!markdown) return [];
  const lines = markdown.split("\n");
  const blocks: string[] = [];
  let buf: string[] = [];
  let fenceChar: string | null = null;
  let fenceLen = 0;

  const flush = () => {
    if (buf.length > 0) {
      const joined = buf.join("\n");
      if (joined.trim().length > 0) blocks.push(joined);
      buf = [];
    }
  };

  for (const line of lines) {
    const trimmed = line.trimStart();
    if (!fenceChar) {
      const m = /^(`{3,}|~{3,})/.exec(trimmed);
      if (m) {
        fenceChar = m[1][0];
        fenceLen = m[1].length;
        buf.push(line);
        continue;
      }
      if (line.trim() === "") {
        flush();
        continue;
      }
      buf.push(line);
    } else {
      buf.push(line);
      const closeRe = fenceChar === "`" ? /^`{3,}\s*$/ : /^~{3,}\s*$/;
      if (closeRe.test(trimmed) && trimmed.trimEnd().length >= fenceLen) {
        fenceChar = null;
        fenceLen = 0;
        flush();
      }
    }
  }
  flush();
  return blocks;
}

/** CJK 输入法组合态守卫（含 Safari/Chromium compositionend 后短窗保护）。 */
export function isImeKeyEvent(
  e: { nativeEvent?: { isComposing?: boolean }; isComposing?: boolean; keyCode?: number },
  lastCompositionEndMs: number,
): boolean {
  const composing = Boolean(e.nativeEvent?.isComposing ?? e.isComposing);
  if (composing || e.keyCode === 229) return true;
  if (lastCompositionEndMs > 0 && Date.now() - lastCompositionEndMs < 80) return true;
  return false;
}
