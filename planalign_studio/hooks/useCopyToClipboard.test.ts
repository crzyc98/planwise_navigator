import { afterEach, describe, expect, it, vi } from 'vitest';
import { copyTextToClipboard } from './useCopyToClipboard';

interface MockTextarea {
  value: string;
  readOnly: boolean;
  tabIndex: number;
  style: Record<string, string>;
  attributes: Record<string, string>;
  setAttribute: (name: string, value: string) => void;
  focus: ReturnType<typeof vi.fn>;
  select: ReturnType<typeof vi.fn>;
  setSelectionRange: ReturnType<typeof vi.fn>;
  remove: ReturnType<typeof vi.fn>;
}

function setupMockDocument(execCommandResult: boolean | Error = true) {
  const textarea: MockTextarea = {
    value: '',
    readOnly: false,
    tabIndex: 0,
    style: {},
    attributes: {},
    setAttribute(name: string, value: string) {
      this.attributes[name] = value;
    },
    focus: vi.fn(),
    select: vi.fn(),
    setSelectionRange: vi.fn(),
    remove: vi.fn(),
  };
  const appendChild = vi.fn();
  const execCommand = vi.fn(() => {
    if (execCommandResult instanceof Error) {
      throw execCommandResult;
    }
    return execCommandResult;
  });

  vi.stubGlobal('document', {
    activeElement: null,
    body: { appendChild },
    createElement: vi.fn(() => textarea),
    execCommand,
  });

  return { textarea, appendChild, execCommand };
}

describe('copyTextToClipboard', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('uses navigator.clipboard.writeText in a secure context', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('window', { isSecureContext: true });
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    const { execCommand } = setupMockDocument(true);

    const result = await copyTextToClipboard('Year\tCost\n2026\t$1.0M');

    expect(result).toEqual({ ok: true });
    expect(writeText).toHaveBeenCalledWith('Year\tCost\n2026\t$1.0M');
    expect(execCommand).not.toHaveBeenCalled();
  });

  it('falls back synchronously to execCommand in non-secure HTTP contexts', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('window', { isSecureContext: false });
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    const { textarea, appendChild, execCommand } = setupMockDocument(true);

    const result = await copyTextToClipboard('hello\tworld');

    expect(result).toEqual({ ok: true });
    expect(writeText).not.toHaveBeenCalled();
    expect(appendChild).toHaveBeenCalledWith(textarea);
    expect(textarea.value).toBe('hello\tworld');
    expect(textarea.readOnly).toBe(false);
    expect(textarea.style.opacity).toBeUndefined();
    expect(textarea.style.pointerEvents).toBeUndefined();
    expect(textarea.style.left).toBe('-9999px');
    expect(textarea.focus).toHaveBeenCalledWith({ preventScroll: true });
    expect(textarea.select).toHaveBeenCalledOnce();
    expect(textarea.setSelectionRange).toHaveBeenCalledWith(0, 'hello\tworld'.length);
    expect(execCommand).toHaveBeenCalledWith('copy');
    expect(textarea.remove).toHaveBeenCalledOnce();
  });

  it('falls back when navigator.clipboard is unavailable', async () => {
    vi.stubGlobal('window', { isSecureContext: true });
    vi.stubGlobal('navigator', {});
    const { execCommand, textarea } = setupMockDocument(true);

    const result = await copyTextToClipboard('tab\tvalues');

    expect(result).toEqual({ ok: true });
    expect(execCommand).toHaveBeenCalledWith('copy');
    expect(textarea.remove).toHaveBeenCalledOnce();
  });

  it('falls back to execCommand when navigator.clipboard.writeText rejects', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('Document is not focused'));
    vi.stubGlobal('window', { isSecureContext: true });
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    const { execCommand, textarea } = setupMockDocument(true);

    const result = await copyTextToClipboard('fallback-data');

    expect(result).toEqual({ ok: true });
    expect(writeText).toHaveBeenCalledWith('fallback-data');
    expect(execCommand).toHaveBeenCalledWith('copy');
    expect(textarea.remove).toHaveBeenCalledOnce();
  });

  it('returns an error when both Clipboard API and execCommand fail', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('Clipboard permission denied'));
    vi.stubGlobal('window', { isSecureContext: true });
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    const { textarea } = setupMockDocument(false);

    const result = await copyTextToClipboard('blocked-data');

    expect(result).toEqual({ ok: false, error: 'Clipboard permission denied' });
    expect(textarea.remove).toHaveBeenCalledOnce();
  });

  it('returns a clear fallback message when no clipboard mechanism is available', async () => {
    vi.stubGlobal('window', { isSecureContext: false });
    vi.stubGlobal('navigator', {});
    setupMockDocument(false);

    const result = await copyTextToClipboard('blocked-data');

    expect(result).toEqual({
      ok: false,
      error: 'Clipboard access is unavailable in this browser',
    });
  });

  it('cleans up the textarea even if execCommand throws', async () => {
    vi.stubGlobal('window', { isSecureContext: false });
    vi.stubGlobal('navigator', {});
    const { textarea } = setupMockDocument(new Error('execCommand blocked'));

    const result = await copyTextToClipboard('data');

    expect(result).toEqual({ ok: false, error: 'execCommand blocked' });
    expect(textarea.remove).toHaveBeenCalledOnce();
  });
});
