import type { LocalWorkId, PageRoute } from './routes.ts';

export type FilterValue = string | boolean | number | null | readonly string[];
export interface ReturnAnchor {
  readonly route: PageRoute;
  readonly localWorkId: LocalWorkId;
  readonly queryKey: string;
  readonly filters: Readonly<Record<string, FilterValue>>;
  readonly scrollTop: number;
  readonly viewportOffset: number;
  readonly page?: number;
  readonly cursor?: string | null;
  readonly focusKey?: string;
  readonly nearbyWorkIds?: readonly LocalWorkId[];
}

export type CaptureReturnAnchor = Omit<ReturnAnchor, 'scrollTop' | 'viewportOffset'> & {
  readonly scroller: HTMLElement;
  readonly card: HTMLElement;
};

export function captureReturnAnchor({ scroller, card, ...anchor }: CaptureReturnAnchor): ReturnAnchor {
  return {
    ...anchor,
    scrollTop: scroller.scrollTop,
    viewportOffset: card.getBoundingClientRect().top - scroller.getBoundingClientRect().top,
  };
}

const attr = (value: string) => '"' + value.replace(/["\\\x00-\x1f\x7f]/g, ch => '\\' + ch.charCodeAt(0).toString(16) + ' ') + '"';
export type AnchorRestoration = 'exact' | 'nearby' | 'scroll-position';

export function restoreReturnAnchor(scroller: HTMLElement, anchor: ReturnAnchor): AnchorRestoration {
  for (const id of [anchor.localWorkId, ...anchor.nearbyWorkIds ?? []]) {
    const card = scroller.querySelector<HTMLElement>('[data-work-id=' + attr(id) + ']');
    if (!card) continue;
    scroller.scrollTop += card.getBoundingClientRect().top - scroller.getBoundingClientRect().top - anchor.viewportOffset;
    const target = (anchor.focusKey && card.querySelector<HTMLElement>('[data-focus-key=' + attr(anchor.focusKey) + ']'))
      || card.querySelector<HTMLElement>('[data-focus-key],button,a[href],[tabindex]') || card;
    if (target === card && !card.hasAttribute('tabindex')) card.tabIndex = -1;
    target.focus({ preventScroll: true });
    return id === anchor.localWorkId ? 'exact' : 'nearby';
  }
  scroller.scrollTop = anchor.scrollTop;
  scroller.focus({ preventScroll: true });
  return 'scroll-position';
}

