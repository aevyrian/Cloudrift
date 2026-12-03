import { useId, useLayoutEffect, useRef } from 'react';
import type { ButtonHTMLAttributes, ReactNode, RefObject } from 'react';
import { Icon } from './Icon.tsx';
import type { IconName } from './Icon.tsx';
import type { ToastNotice } from '../features/contracts.ts';

type IconButtonProps = Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'children' | 'style'> & {
  readonly label: string;
  readonly icon: IconName;
};
export function IconButton({ label, icon, className = '', ...props }: IconButtonProps) {
  return <button type="button" aria-label={label} title={label} {...props} className={'iconbtn ' + className}><Icon name={icon} /></button>;
}

interface SurfaceProps {
  readonly title: string;
  readonly onClose: () => void;
  readonly children: ReactNode;
  readonly initialFocus?: RefObject<HTMLElement | null>;
}

type SurfaceKind = 'drawer' | 'dialog' | 'command';
function Surface({ title, onClose, children, initialFocus, kind, modal = true, fullHeight = false }:
    SurfaceProps & { readonly kind: SurfaceKind; readonly modal?: boolean; readonly fullHeight?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const closeRef = useRef(onClose);
  useLayoutEffect(() => { closeRef.current = onClose; }, [onClose]);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (modal) {
      element.showModal();
      initialFocus?.current?.focus({ preventScroll: true });
    } else {
      element.show();
      previous?.focus({ preventScroll: true });
    }
    const escape = (event: KeyboardEvent) => {
      if (!modal && event.key === 'Escape' && !event.defaultPrevented && !document.fullscreenElement) {
        event.preventDefault();
        event.stopPropagation();
        closeRef.current();
      }
    };
    if (!modal) document.addEventListener('keydown', escape, true);
    return () => {
      if (!modal) document.removeEventListener('keydown', escape, true);
      const focusWasInside = element.contains(document.activeElement);
      element.close();
      if (modal || focusWasInside) {
        if (previous?.isConnected && !previous.closest('[inert],[hidden]')) previous.focus({ preventScroll: true });
        else document.querySelector<HTMLElement>('.view-scroll:not([hidden])')?.focus({ preventScroll: true });
      }
    };
  }, [initialFocus, modal]);

  return <dialog className={'surface surface--' + kind + (modal ? '' : ' surface--nonmodal') + (fullHeight ? ' surface--full' : '')}
    ref={ref} aria-labelledby={titleId} onCancel={event => { event.preventDefault(); onClose(); }}
    onKeyDown={event => {
      if (modal && event.key === 'Escape' && !event.defaultPrevented && !event.nativeEvent.isComposing) {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }
    }}
    onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
    <section className="surface-frame">
      {kind === 'command'
        ? <><h2 className="sr-only" id={titleId}>{title}</h2>{children}</>
        : <><header className="drawer-top"><h2 id={titleId} className="grow">{title}</h2>
          <IconButton label="关闭" icon="close" onClick={onClose} /></header>
          <div className="drawer-body">{children}</div></>}
    </section>
  </dialog>;
}

export function Drawer(props: SurfaceProps & { readonly modal?: boolean; readonly fullHeight?: boolean }) {
  return <Surface {...props} kind="drawer" />;
}
export function Dialog(props: SurfaceProps) { return <Surface {...props} kind="dialog" />; }
export function CommandDialog(props: SurfaceProps) { return <Surface {...props} kind="command" />; }

export function EmptyState({ title, detail, action }: { readonly title: string; readonly detail?: string; readonly action?: ReactNode }) {
  return <div className="empty"><h2>{title}</h2>{detail && <p>{detail}</p>}{action && <div className="empty-action">{action}</div>}</div>;
}
export function Skeleton({ variant = 'line', label }: { readonly variant?: 'line' | 'card' | 'row'; readonly label?: string }) {
  return label
    ? <div className={'skeleton skeleton--' + variant} role="status"><span className="sr-only">{label}</span></div>
    : <div className={'skeleton skeleton--' + variant} aria-hidden="true" />;
}
export function Progress({ value, max = 100, label }: { readonly value?: number; readonly max?: number; readonly label: string }) {
  const limit = Number.isFinite(max) && max > 0 ? max : 100;
  const reading = typeof value === 'number' && Number.isFinite(value) ? Math.max(0, Math.min(limit, value)) : undefined;
  return <progress className="progress" aria-label={label} max={limit} value={reading} />;
}
export function Toast({ notice }: { readonly notice?: ToastNotice }) {
  return <div className={'toast' + (notice ? ' toast--visible toast--' + (notice.tone ?? 'default') : '')}
    role="status" aria-live="polite" aria-atomic="true">{notice?.message}</div>;
}

