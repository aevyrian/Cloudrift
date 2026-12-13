
import { useLayoutEffect, useState } from 'react';
import type { RefObject } from 'react';

interface WindowMeasure {
  columns: number;
  pitch: number;
  top: number;
  height: number;
}

export function useGridWindow(ref: RefObject<HTMLElement | null>, viewport: RefObject<HTMLElement | null>, active: boolean,
  count: number, anchorIndex: number, anchorOffset: number, scrollKey: string) {
  const [measure, setMeasure] = useState<WindowMeasure>({ columns: 5, pitch: 260, top: 0, height: 800 });
  useLayoutEffect(() => {
    const wall = ref.current, scroller = viewport.current;
    if (!wall || !scroller || !active || !count) return;
    let frame = 0;
    const update = () => {
      const computed = getComputedStyle(wall);
      const number = (name: string) => parseFloat(computed.getPropertyValue(name)) || 0;
      const width = wall.clientWidth - number('padding-left') - number('padding-right');
      if (!(width > 0)) return;
      const columns = number('--b-cols') || 5;
      const pitch = (width - (columns - 1) * number('--b-col-gap')) / columns * (number('--b-ratio-height') || 1.25) + number('--b-copy') + number('--b-row-gap');
      const top = Math.max(0, scroller.getBoundingClientRect().top - wall.getBoundingClientRect().top - number('padding-top'));
      const height = scroller.clientHeight;
      setMeasure(prior => prior.columns === columns && prior.pitch === pitch && prior.top === top && prior.height === height
        ? prior : { columns, pitch, top, height });
    };
    const schedule = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(update);
    };
    update();
    const observer = new ResizeObserver(schedule);
    // Dense mode can change the column count without resizing the viewport.
    const appearance = new MutationObserver(schedule);
    appearance.observe(document.documentElement, { attributes: true, attributeFilter: ['data-pc-dense'] });
    observer.observe(wall);
    observer.observe(scroller);
    scroller.addEventListener('scroll', schedule, { passive: true });
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      appearance.disconnect();
      scroller.removeEventListener('scroll', schedule);
    };
  }, [ref, viewport, active, count > 0, scrollKey]);

  const { columns, pitch, height } = measure;
  const rows = Math.ceil(count / columns);
  const top = anchorIndex >= 0 ? Math.max(0, Math.floor(anchorIndex / columns) * pitch - anchorOffset) : measure.top;
  const start = Math.min(Math.max(0, rows - 1), Math.max(0, Math.floor(top / pitch) - 3));
  const end = Math.min(rows, Math.max(start + 1, Math.ceil((top + height) / pitch) + 3));
  return { start: start * columns, end: end * columns, skippedBefore: start, skippedAfter: rows - end };
}

export function GridSpacer({ rows }: { rows: number }) {
  // Binary blocks let CSS reserve exact row heights without per-element style attributes.
  const blocks = [];
  let remaining = rows;
  for (let bit = 0; remaining > 0; bit++, remaining = Math.floor(remaining / 2)) {
    if (remaining % 2) blocks.push(<div className={'b-grid-space b-grid-space-' + bit} key={bit} />);
  }
  return blocks.length ? <div aria-hidden="true">{blocks}</div> : null;
}
