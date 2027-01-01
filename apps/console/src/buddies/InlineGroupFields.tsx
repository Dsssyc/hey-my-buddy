import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { cn } from "cn";
import { Minus, Plus } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

function useDraft(value: string) {
  const [draft, setDraft] = useState<string | null>(null);
  useEffect(() => setDraft(null), [value]);
  return [draft ?? value, setDraft] as const;
}

function InlineActions({ changed, invalid, disabled, hideOnNarrow = false, onCancel }: {
  changed: boolean; invalid: boolean; disabled: boolean; hideOnNarrow?: boolean; onCancel: () => void;
}) {
  const { t } = useTranslation("buddies");
  return <span data-slot="inline-actions" className={cn("grid h-8 w-28 shrink-0 grid-cols-2 items-center gap-1", hideOnNarrow && !changed && "@max-[460px]:hidden")}>
    {changed && <>
      <Button type="submit" size="sm" variant="secondary" className="px-1 text-xs" disabled={disabled || invalid}>{t("limits.save")}</Button>
      <Button type="button" size="sm" variant="ghost" className="px-1 text-xs" disabled={disabled} onClick={onCancel}>{t("limits.cancel")}</Button>
    </>}
  </span>;
}

function cancelOnEscape(event: KeyboardEvent, cancel: () => void) {
  if (event.key === "Escape" && !event.nativeEvent.isComposing) {
    event.preventDefault();
    cancel();
  }
}

export function InlineGroupName({ headingId, title, kind, disabled, onSave }: {
  headingId: string; title: string; kind: "concurrency" | "cooling"; disabled: boolean; onSave: (name: string) => void;
}) {
  const { t } = useTranslation("buddies");
  const [draft, setDraft] = useDraft(title);
  const input = useRef<HTMLInputElement>(null);
  const name = draft.trim();
  const invalid = name === "";
  const changed = draft !== title;
  const errorId = `${headingId}-error`;
  function cancel() {
    setDraft(null);
    input.current?.focus();
  }
  return <form noValidate data-slot="inline-group-name"
    className="min-w-0 @max-[460px]:basis-full @min-[460px]:flex-1" onKeyDown={event => cancelOnEscape(event, cancel)}
    onSubmit={event => {
      event.preventDefault();
      if (!disabled && !invalid && name !== title) {
        input.current?.focus();
        onSave(name);
      }
    }}>
    <div className="flex min-w-0 flex-col items-start gap-1 @min-[460px]:flex-row @min-[460px]:items-center @min-[460px]:gap-2">
      <h2 id={headingId} aria-label={title} className="w-full min-w-0 text-lg font-semibold text-foreground @min-[460px]:max-w-[22rem] @min-[460px]:flex-1">
        <input ref={input} aria-label={t(kind === "concurrency" ? "limits.concurrency.name" : "limits.cooling.name")}
          className="w-full rounded-none border-b border-dashed border-line2 bg-transparent px-0.5 py-1 text-inherit outline-none transition-colors duration-150 motion-reduce:transition-none hover:border-foreground focus-visible:border-ring focus-visible:ring-1 focus-visible:ring-ring read-only:border-transparent"
          value={draft} maxLength={256} readOnly={disabled} aria-invalid={invalid || undefined}
          aria-describedby={invalid ? errorId : undefined} onChange={event => setDraft(event.target.value)} />
      </h2>
      <InlineActions changed={changed} invalid={invalid || name === title} disabled={disabled} hideOnNarrow onCancel={cancel} />
    </div>
    {invalid && <p id={errorId} role="alert" className="mt-1 text-xs text-fail">
      {t(kind === "concurrency" ? "limits.concurrency.nameRequired" : "limits.cooling.nameRequired")}
    </p>}
  </form>;
}

export function InlineGroupLimit({ limit, disabled, onSave }: {
  limit: number; disabled: boolean; onSave: (limit: number) => void;
}) {
  const { t } = useTranslation("buddies");
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const [draft, setDraft] = useDraft(String(limit));
  const value = Number(draft);
  const changed = draft !== String(limit);
  const invalid = changed && (!/^\d+$/.test(draft) || !Number.isSafeInteger(value) || value < 1);
  const raised = !invalid && value > 2 && value > limit;
  function cancel() {
    setDraft(null);
    input.current?.focus();
  }
  function step(delta: number) {
    const next = (invalid ? limit : value) + delta;
    if (Number.isSafeInteger(next) && next > 0) setDraft(String(next));
  }
  return <form noValidate data-slot="inline-group-limit" className="min-w-0" onKeyDown={event => cancelOnEscape(event, cancel)}
    onSubmit={event => {
      event.preventDefault();
      if (!disabled && !invalid && value !== limit) {
        input.current?.focus();
        onSave(value);
      }
    }}>
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <label htmlFor={id} className="text-xs text-ink2">{t("limits.concurrency.limit")}</label>
      <div data-slot="concurrency-stepper" className="inline-flex shrink-0 items-center rounded-md border border-line2">
        <Button type="button" variant="ghost" size="icon-sm" className="rounded-none" aria-label={t("limits.concurrency.decrease")}
          disabled={disabled || (invalid ? limit : value) <= 1 || !Number.isSafeInteger(invalid ? limit : value)}
          onClick={() => step(-1)}><Minus size={14} aria-hidden="true" /></Button>
        <Input ref={input} id={id} type="number" inputMode="numeric" min={1} step={1} value={draft} readOnly={disabled}
          className="h-7 w-16 rounded-none border-0 border-x border-line2 px-1 text-center text-sm tabular-nums shadow-none [appearance:textfield] focus-visible:ring-inset dark:bg-transparent [&::-webkit-inner-spin-button]:appearance-none"
          aria-invalid={invalid || undefined} aria-describedby={invalid || raised ? `${id}-note` : undefined}
          onChange={event => setDraft(event.target.value)} />
        <Button type="button" variant="ghost" size="icon-sm" className="rounded-none" aria-label={t("limits.concurrency.increase")}
          disabled={disabled || !Number.isSafeInteger((invalid ? limit : value) + 1)}
          onClick={() => step(1)}><Plus size={14} aria-hidden="true" /></Button>
      </div>
      <InlineActions changed={changed} invalid={invalid || value === limit} disabled={disabled} onCancel={cancel} />
    </div>
    {invalid && <p id={`${id}-note`} role="alert" className="mt-1 text-xs text-fail">{t("limits.concurrency.limitInvalid")}</p>}
    {raised && <p id={`${id}-note`} className="mt-1 max-w-72 border-l-2 border-hand-mark pl-2 text-xs text-hand">
      {t("limits.concurrency.limitNotice")}
    </p>}
  </form>;
}
