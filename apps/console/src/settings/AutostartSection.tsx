import i18n from "i18next";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { errorText, parseAutostartStatus, type ConsoleApi } from "../api";
import { Hint } from "../components/hint";
import { Button } from "../components/ui/button";
import { StateMark } from "../components/ui/state-mark";
import { Switch } from "../components/ui/switch";
import { useCopyState } from "../i18n/use-copy-state";
import type { AutostartStatus } from "../types";
import { NOTICE_FADE_MS, useTimedNotice } from "../use-timed-notice";
import { Section } from "./Section";

const liveT = i18n.getFixedT(null, "settings");
type AutostartNote = "autostart.enabled" | "autostart.disabled" | "autostart.synced";

export function AutostartSection({ api, csrfToken, active, unavailable }: {
  api: ConsoleApi; csrfToken: string; active: boolean; unavailable: boolean;
}) {
  const { t } = useTranslation("settings");
  const switchId = useId();
  const [current, setCurrent] = useState<AutostartStatus>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useCopyState();
  const note = useTimedNotice();
  const sequence = useRef(0);
  const writing = useRef(false);

  const refresh = useCallback(async (signal?: AbortSignal) => {
    const request = ++sequence.current;
    const canApply = () => request === sequence.current && !writing.current && !signal?.aborted;
    try {
      const status = await api.autostart(signal);
      if (canApply()) { setCurrent(status); setError(""); }
    } catch (failure) {
      if (canApply()) setError(() => liveT("autostart.readFailed", { error: errorText(failure) }));
    }
  }, [api, setError]);

  useEffect(() => {
    if (!active) return;
    const reads = new AbortController();
    const read = () => void refresh(reads.signal);
    read();
    window.addEventListener("focus", read);
    return () => {
      window.removeEventListener("focus", read);
      reads.abort();
    };
  }, [active, refresh]);

  const conflict = current?.reason === "conflict";
  const statusReason = current?.reason ? t(`autostart.reasons.${current.reason}`) : undefined;
  const reason = unavailable ? t("autostart.disconnected") : busy ? t("autostart.busy")
    : !current?.supported || conflict ? statusReason ?? t("autostart.unavailable") : undefined;

  async function save(enabled: boolean, message: AutostartNote) {
    if (reason || writing.current) return;
    // Reads started before a write cannot publish, even if a write later fails.
    ++sequence.current;
    writing.current = true;
    setBusy(true);
    setError("");
    note.clear();
    try {
      const saved = parseAutostartStatus(await api.command("autostart_set", { enabled }, csrfToken));
      setCurrent(saved);
      note.setTimed(() => liveT(message));
    } catch (failure) {
      setError(() => liveT("autostart.writeFailed", { error: errorText(failure) }));
      return;
    } finally {
      ++sequence.current;
      writing.current = false;
      setBusy(false);
    }
    void refresh();
  }

  return <Section title={t("autostart.title")}>
    <div className="min-w-0 space-y-3" aria-busy={busy}>
      <label htmlFor={switchId} className="flex min-h-8 items-center gap-3">
        <Hint text={reason}><Switch id={switchId} checked={current?.enabled ?? false} aria-disabled={!!reason || undefined}
          onCheckedChange={checked => void save(checked, checked ? "autostart.enabled" : "autostart.disabled")} /></Hint>
        <span>{t("autostart.startAtSignIn")}</span>
      </label>
      <p className="max-w-[560px] text-xs leading-relaxed text-ink2">{t("autostart.description")}</p>
      {statusReason && (conflict
        ? <p className="flex items-center gap-2 text-xs text-fail" role="alert"><StateMark kind="fail" />{statusReason}</p>
        : <p className="text-xs text-ink2">{statusReason}</p>)}
      {current?.location && <p className="font-mono text-xs text-ink2 break-all">{current.location}</p>}
      {current?.supported && current.enabled && !current.upToDate &&
        <Hint text={reason}><Button variant="outline" size="sm" aria-disabled={!!reason || undefined}
          onClick={() => void save(true, "autostart.synced")}>{t("autostart.sync")}</Button></Hint>}
      {note.text && <div className="notice-collapse" data-fading={note.fading || undefined}
        style={note.fading ? { transitionDuration: `${NOTICE_FADE_MS}ms` } : undefined}>
        <div><p className="flex items-center gap-2 text-xs text-ink2" role="status"><StateMark kind="done" />{note.text}</p></div>
      </div>}
      {error && <p className="flex items-center gap-2 text-xs text-fail" role="alert"><StateMark kind="fail" /><span className="min-w-0 break-words">{error}</span></p>}
    </div>
  </Section>;
}
