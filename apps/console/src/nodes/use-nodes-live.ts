import { useCallback, useEffect, useRef, useState } from "react";
import type { ConsoleApi } from "../api";
import { documentVisibleNow, useDocumentVisible } from "../page-visibility";
import { retainEqual } from "../retain-equal";
import type { NodesLive } from "./types";

const TOPOLOGY_MS = 2_500;
const BACKGROUND_MS = 10_000;

export function useNodesLive(api: Pick<ConsoleApi, "nodesLive">, active: boolean, configured: boolean) {
  const [live, setLive] = useState<NodesLive | null>(null);
  const [error, setError] = useState<unknown>(null);
  const visible = useDocumentVisible();
  const inFlight = useRef<AbortController | null>(null);
  const refresh = useCallback(async (replace = true) => {
    if (inFlight.current && !replace) return;
    inFlight.current?.abort();
    const request = new AbortController();
    inFlight.current = request;
    try {
      const result = await api.nodesLive(request.signal);
      if (!request.signal.aborted) {
        setLive(previous => retainEqual(previous, result));
        setError(null);
      }
    } catch (failure) {
      if (!request.signal.aborted) setError(failure);
    } finally {
      if (inFlight.current === request) inFlight.current = null;
    }
  }, [api]);

  useEffect(() => () => inFlight.current?.abort(), []);
  // One foreground read cadence keeps the badge and offline controls current
  // even if the user disables the mesh from a different console.
  const watchMesh = configured || live?.network.configured === true;
  useEffect(() => {
    if (!visible || (!active && !watchMesh)) return;
    const read = () => { if (documentVisibleNow()) void refresh(false); };
    read();
    const timer = window.setInterval(read, active ? TOPOLOGY_MS : BACKGROUND_MS);
    return () => {
      window.clearInterval(timer);
      if (!documentVisibleNow()) {
        inFlight.current?.abort();
        inFlight.current = null;
      }
    };
  }, [active, watchMesh, refresh, visible]);

  return { live, error, refresh };
}
