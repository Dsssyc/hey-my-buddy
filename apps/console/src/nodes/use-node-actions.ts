import i18n from "i18next";
import { useRef, useState } from "react";
import type { z } from "zod";
import { ApiError, isSessionExpiredRefusal, type ConsoleApi } from "../api";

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

type Options<T> = { schema?: z.ZodType<T>; snapshot?: boolean; read?: boolean; signaling?: boolean };

/** Multi-bridge refusals whose meaning belongs beside the form that caused them. */
const MeshErrorCopy: Record<string, string> = {
  BRIDGE_IN_USE: "nodes:bridgeInUse",
  BRIDGE_TOKEN_MISMATCH: "nodes:bridgeTokenMismatch",
  BRIDGE_ALREADY_EXISTS: "nodes:bridgeAlreadyExists",
  PAIRING_CONFLICT: "nodes:pairingConflict",
};

export function useNodeActions({ api, csrf, writable, refreshLive, refreshSnapshot, onExpired }: Commands) {
  const [busy, setBusy] = useState(false);
  const [signaling, setSignaling] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const running = useRef(false);

  async function run<T = unknown>(operation: string, params: object, options: Options<T> = {}): Promise<{ value: T } | null> {
    if (!writable || running.current) return null;
    running.current = true;
    setBusy(true);
    setSignaling(Boolean(options.signaling));
    setError(null);
    try {
      const result = await api.command(operation, params, csrf);
      return { value: options.schema ? readReply(result, options.schema) : result as T };
    } catch (failure) {
      if (isSessionExpiredRefusal(failure)) onExpired();
      const key = failure instanceof ApiError && MeshErrorCopy[failure.code];
      if (key) setError(new ApiError(failure.code, () => i18n.t(key)));
      else setError(failure);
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
        setSignaling(false);
      }
    }
  }

  return { run, busy, signaling, error, canWrite: writable && !busy };
}

export type NodeActions = ReturnType<typeof useNodeActions>;
