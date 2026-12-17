import { useState, useCallback, useEffect, useRef } from 'react';

export interface UseCopyToClipboardReturn {
  copy: (text: string) => Promise<boolean>;
  copied: boolean;
  error: string | null;
}

export type ClipboardCopyResult =
  | { ok: true }
  | { ok: false; error: string };

function copyWithLegacyCommand(text: string): boolean {
  if (
    typeof document === 'undefined'
    || !document.body
    || typeof document.execCommand !== 'function'
  ) {
    return false;
  }

  const textarea = document.createElement('textarea');
  const activeElement =
    typeof HTMLElement !== 'undefined' && document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;

  textarea.value = text;
  textarea.setAttribute('aria-hidden', 'true');
  textarea.tabIndex = -1;
  // Keep full opacity, real dimensions, and editable state off-screen horizontally:
  // readOnly, opacity: 0, 1px sizing, and pointer-events: none can prevent
  // selection or execCommand('copy') in Safari/WebKit and restricted browsers.
  Object.assign(textarea.style, {
    position: 'fixed',
    top: '0',
    left: '-9999px',
    width: '2em',
    height: '2em',
    padding: '0',
    border: 'none',
    outline: 'none',
    boxShadow: 'none',
    background: 'transparent',
    fontSize: '12pt',
  });

  document.body.appendChild(textarea);
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    return document.execCommand('copy');
  } finally {
    if (typeof textarea.remove === 'function') {
      textarea.remove();
    } else {
      textarea.parentNode?.removeChild(textarea);
    }
    if (activeElement && typeof activeElement.focus === 'function') {
      activeElement.focus({ preventScroll: true });
    }
  }
}

/**
 * Copy text to the clipboard using the async Clipboard API when available in a
 * secure context, falling back to a synchronous textarea + execCommand('copy').
 */
export async function copyTextToClipboard(text: string): Promise<ClipboardCopyResult> {
  let clipboardError: unknown = null;

  const canUseAsyncClipboard =
    typeof navigator !== 'undefined'
    && typeof navigator.clipboard?.writeText === 'function'
    && (typeof window === 'undefined' || window.isSecureContext !== false);

  if (canUseAsyncClipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return { ok: true };
    } catch (err) {
      clipboardError = err;
    }
  }

  try {
    if (copyWithLegacyCommand(text)) {
      return { ok: true };
    }
  } catch (err) {
    clipboardError ??= err;
  }

  const errorMessage =
    clipboardError instanceof Error && clipboardError.message
      ? clipboardError.message
      : 'Clipboard access is unavailable in this browser';
  return { ok: false, error: errorMessage };
}

/**
 * Custom hook for copying text to clipboard with visual feedback.
 * @param resetDelay - Time in ms before copied state resets (default: 2000ms)
 */
export function useCopyToClipboard(resetDelay = 2000): UseCopyToClipboardReturn {
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const resetTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearResetTimer = useCallback(() => {
    if (resetTimerRef.current !== null) {
      clearTimeout(resetTimerRef.current);
      resetTimerRef.current = null;
    }
  }, []);

  useEffect(() => clearResetTimer, [clearResetTimer]);

  const copy = useCallback(async (text: string): Promise<boolean> => {
    const result = await copyTextToClipboard(text);
    clearResetTimer();

    if (result.ok) {
      setCopied(true);
      setError(null);
      resetTimerRef.current = setTimeout(() => {
        setCopied(false);
        resetTimerRef.current = null;
      }, resetDelay);
      return true;
    }

    setCopied(false);
    setError(result.error);
    return false;
  }, [clearResetTimer, resetDelay]);

  return { copy, copied, error };
}

export default useCopyToClipboard;
