import { useCallback, useEffect, useRef, useState } from "react";
import { useCopyState } from "./i18n/use-copy-state";

/** A success note shows this long, then fades; notes that need the reader stay until handled. */
export const SUCCESS_NOTICE_MS = 4000;
/** The fade's own length; the notice line draws its transition at the same duration. */
export const NOTICE_FADE_MS = 200;

/** Language-reactive notice that can either persist until cleared or fade out after a brief display. */
export function useTimedNotice() {
  const [text, setCopy] = useCopyState();
  const [fading, setFading] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const stop = useCallback(() => {
    if (timer.current === null) return;
    clearTimeout(timer.current);
    timer.current = null;
  }, []);
  useEffect(() => stop, [stop]);
  const setPersistent = useCallback((next: string | (() => string)) => {
    stop();
    setFading(false);
    setCopy(next);
  }, [stop, setCopy]);
  const clear = useCallback(() => setPersistent(""), [setPersistent]);
  const setTimed = useCallback((next: string | (() => string)) => {
    setPersistent(next);
    timer.current = setTimeout(() => {
      timer.current = null;
      if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) { setCopy(""); return; }
      setFading(true);
      timer.current = setTimeout(() => {
        timer.current = null;
        setCopy("");
        setFading(false);
      }, NOTICE_FADE_MS);
    }, SUCCESS_NOTICE_MS);
  }, [setPersistent, setCopy]);
  return { text, fading, setPersistent, setTimed, clear };
}
