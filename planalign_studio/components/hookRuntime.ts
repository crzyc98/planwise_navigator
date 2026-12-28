import type { ReactElement, ReactNode } from 'react';

/**
 * Test support: runs one component's hooks (state, refs, memo, effects with
 * dependencies and cleanups) without a DOM, which this project doesn't install.
 * Use with `vi.mock('react', ...)`, spreading `hookMocks` over the real module.
 */
interface Cell {
  value?: unknown;
  set?: (next: unknown) => void;
  deps?: readonly unknown[];
  cleanup?: void | (() => void);
  effect?: () => void | (() => void);
}

let cells: Cell[] = [];
let slot = 0;
let pending: Cell[] = [];
let render: (() => ReactNode) | null = null;
let tree: ReactNode = null;
let queued = false;

function nextCell(): [Cell, boolean] {
  const index = slot++;
  const isNew = !(index in cells);
  if (isNew) cells[index] = {};
  return [cells[index], isNew];
}

const changed = (before: readonly unknown[] | undefined, after: readonly unknown[] | undefined) =>
  !before || !after || before.length !== after.length || before.some((value, i) => !Object.is(value, after[i]));

function rerender(): void {
  if (!render) return;
  slot = 0;
  tree = render();
  const effects = pending;
  pending = [];
  // As in React: every cleanup of a commit runs before any of its effects.
  for (const cell of effects) { cell.cleanup?.(); cell.cleanup = undefined; }
  for (const cell of effects) cell.cleanup = cell.effect!();
}

function schedule(): void {
  if (queued || !render) return;
  queued = true;
  queueMicrotask(() => { queued = false; rerender(); });
}

function memoCell<T>(make: () => T, deps?: readonly unknown[]): T {
  const [cell] = nextCell();
  if (changed(cell.deps, deps)) { cell.value = make(); cell.deps = deps; }
  return cell.value as T;
}

export const hookMocks = {
  useState(initial: unknown) {
    const [cell, isNew] = nextCell();
    if (isNew) {
      cell.value = typeof initial === 'function' ? (initial as () => unknown)() : initial;
      cell.set = next => {
        const value = typeof next === 'function' ? (next as (prev: unknown) => unknown)(cell.value) : next;
        if (Object.is(value, cell.value)) return;
        cell.value = value;
        schedule();
      };
    }
    return [cell.value, cell.set];
  },
  useRef(initial: unknown) {
    const [cell, isNew] = nextCell();
    if (isNew) cell.value = { current: initial };
    return cell.value;
  },
  useMemo: memoCell,
  useCallback: <T>(callback: T, deps?: readonly unknown[]): T => memoCell(() => callback, deps),
  useEffect(effect: () => void | (() => void), deps?: readonly unknown[]) {
    const [cell] = nextCell();
    if (!changed(cell.deps, deps)) return;
    cell.deps = deps;
    cell.effect = effect;
    pending.push(cell);
  },
};

/** Mount as React's StrictMode does: every effect runs, is cleaned up, and runs again. */
export function mount(component: () => ReactNode): void {
  unmount();
  render = component;
  rerender();
  const effects = cells.filter(cell => cell.effect);
  for (const cell of effects) { cell.cleanup?.(); cell.cleanup = undefined; }
  for (const cell of effects) cell.cleanup = cell.effect!();
}

/** Render again after something outside the component, such as a mocked context, changed. */
export const update = (): void => rerender();

export function unmount(): void {
  render = null;
  for (const cell of cells) cell.cleanup?.();
  cells = [];
  pending = [];
  tree = null;
}

export type AnyElement = ReactElement<Record<string, any>>;

/** What the component last rendered. */
export const rendered = (): ReactNode => tree;

/** Every element under a node. Function components named in `expand` are called; others stay as they are. */
export function elements(expand: string[], node: ReactNode): AnyElement[] {
  if (Array.isArray(node)) return node.flatMap(child => elements(expand, child));
  if (!node || typeof node !== 'object' || !('props' in node)) return [];
  const element = node as AnyElement;
  return [element, ...elements(expand, childrenOf(element, expand))];
}

function childrenOf(element: AnyElement, expand: string[]): ReactNode {
  const { type } = element;
  if (typeof type === 'function' && expand.includes(type.name)) {
    return (type as (props: unknown) => ReactNode)(element.props);
  }
  return element.props.children;
}

export function textOf(expand: string[], node: ReactNode): string {
  if (Array.isArray(node)) return node.map(child => textOf(expand, child)).join('');
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (!node || typeof node !== 'object' || !('props' in node)) return '';
  return textOf(expand, childrenOf(node as AnyElement, expand));
}
