import { useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import { cn } from "cn";

const FADE_PX = 28;

/** Read an overflowing single line at 40px/s, including inside a button. */
export function ScrollingTitle({ text, as: Tag = "span", className, trigger = "row", compact = false, focusable = trigger === "cell" }: {
  text: string; as?: "span" | "h2"; className?: string; focusable?: boolean;
  trigger?: "row" | "cell" | "pill"; compact?: boolean;
}) {
  const viewport = useRef<HTMLHeadingElement & HTMLSpanElement>(null);
  const content = useRef<HTMLSpanElement>(null);
  const [measurement, setMeasurement] = useState({ distance: 0, fade: FADE_PX });
  const { distance, fade } = measurement;
  useLayoutEffect(() => {
    const measure = () => {
      const width = viewport.current!.clientWidth;
      const overflow = content.current!.scrollWidth - width;
      const fade = compact ? Math.max(12, Math.min(18, Math.round(width * 0.24))) : FADE_PX;
      // Carry the last glyph past the fade, into fully opaque ink.
      const distance = overflow > 0 ? overflow + fade : 0;
      setMeasurement(previous => previous.distance === distance && previous.fade === fade ? previous : { distance, fade });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(viewport.current!);
    observer.observe(content.current!);
    return () => observer.disconnect();
  }, [text, compact]);
  return <Tag ref={viewport} data-slot="scrolling-title" data-overflow={distance > 0} data-trigger={trigger}
    tabIndex={focusable && (trigger !== "cell" || distance > 0) ? 0 : undefined} className={cn("scrolling-title", className)} style={{
      "--title-fade": `${fade}px`, "--title-distance": `${distance}px`, "--title-duration": `${distance / 40}s`,
    } as CSSProperties}>
    <span ref={content} data-slot="scrolling-title-text">{text}</span>
  </Tag>;
}
