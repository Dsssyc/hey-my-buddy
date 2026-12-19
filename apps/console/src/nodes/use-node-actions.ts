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
      if (operation === "node_network" && failure instanceof ApiError && failure.code === "FORBIDDEN") {
        setError(new ApiError("MESH_DISABLE_FORBIDDEN", () => i18n.t("nodes:disableRefusal")));
      } else if (operation === "mesh_pair" && failure instanceof ApiError && failure.code === "MESH_CONFLICT") {
        setError(new ApiError("MESH_CONFLICT", () => i18n.t("nodes:meshConflict")));
      } else {
        setError(failure);
      }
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
