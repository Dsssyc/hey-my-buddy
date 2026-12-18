import i18n from "i18next";
import { useEffect, useRef, useState } from "react";
import type { z } from "zod";
import { ApiError, isSessionExpiredRefusal, type ConsoleApi } from "../api";
import { documentVisibleNow } from "../page-visibility";
import { pairReply, type PairingRequest } from "./types";

type Commands = {
  api: Pick<ConsoleApi, "command">;
  csrf: string;
  writable: boolean;
  refreshLive: () => Promise<void>;
  refreshSnapshot: () => Promise<unknown>;
  onExpired: () => void;
};

function readReply<T>(result: unknown, schema: z.ZodType<T>) {
  const parsed = schema.safeParse(result);
  if (!parsed.success) throw new ApiError("INVALID_RESPONSE", () => i18n.t("nodes:invalidReply"));
  return parsed.data;
}

type Options<T> = { schema?: z.ZodType<T>; snapshot?: boolean; read?: boolean };

export function useNodeActions({ api, csrf, writable, refreshLive, refreshSnapshot, onExpired }: Commands) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const running = useRef(false);

  async function run<T = unknown>(operation: string, params: object, options: Options<T> = {}): Promise<{ value: T } | null> {
    if (!writable || running.current) return null;
    running.current = true;
    setBusy(true);
    setError(null);
    try {
      const result = await api.command(operation, params, csrf);
      return { value: options.schema ? readReply(result, options.schema) : result as T };
    } catch (failure) {
      if (isSessionExpiredRefusal(failure)) onExpired();
      setError(operation === "node_network" && failure instanceof ApiError && failure.code === "FORBIDDEN"
        ? new ApiError("MESH_DISABLE_FORBIDDEN", () => i18n.t("nodes:disableRefusal"))
        : failure);
      return null;
    } finally {
      try {
        await Promise.all([
          !options.read && refreshLive(),
          options.snapshot && refreshSnapshot(),
        ]);
      } finally {
        running.current = false;
        setBusy(false);
      }
    }
  }

  return { run, busy, error, canWrite: writable && !busy };
}

export type NodeActions = ReturnType<typeof useNodeActions>;

export function waitingForPairing(request: PairingRequest, now = Date.now()) {
  return request.side === "outgoing" && request.expiresAt * 1000 > now
    && request.status !== "expired" && request.status !== "rejected";
}

export function usePairingCompletion(commands: Commands, active: boolean, requests: PairingRequest[]) {
  const [feedback, setFeedback] = useState<{ name: string; error?: unknown } | null>(null);
  const latest = useRef({ commands, requests, active });
  latest.current = { commands, requests, active };
  const pending = active && commands.writable && requests.some(request => waitingForPairing(request));
  // Keep one in-flight pass even when the view or its visibility changes.
  const inFlight = useRef(false);
  useEffect(() => {
    if (!pending) return;
    let cancelled = false;
    let timer: number;
    const terminal = new Set<string>();
    async function poll() {
      if (!cancelled && !inFlight.current && documentVisibleNow()) {
        inFlight.current = true;
        try {
          for (const request of latest.current.requests) {
            const { commands: current } = latest.current;
            if (cancelled || !latest.current.active || !current.writable || !documentVisibleNow()) break;
            if (terminal.has(request.requestId) || !waitingForPairing(request)) continue;
            try {
              const result = readReply(await current.api.command("mesh_complete", { requestId: request.requestId }, current.csrf), pairReply);
              const complete = result.status === "complete";
              if (complete || result.status === "rejected" || result.status === "expired") terminal.add(request.requestId);
              if (complete) setFeedback({ name: result.peer.nodeName });
              else setFeedback(previous => previous?.name === request.nodeName && previous.error ? null : previous);
              await Promise.all([current.refreshLive(), complete && current.refreshSnapshot()]);
            } catch (error) {
              if (isSessionExpiredRefusal(error)) { current.onExpired(); break; }
              if (error instanceof ApiError && error.code === "PAIRING_NOT_FOUND") terminal.add(request.requestId);
              setFeedback({ name: request.nodeName, error });
              await current.refreshLive();
            }
          }
        } finally {
          inFlight.current = false;
        }
      }
      if (!cancelled) timer = window.setTimeout(() => void poll(), 2_000);
    }
    timer = window.setTimeout(() => void poll(), 2_000);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [pending]);
  return feedback;
}
