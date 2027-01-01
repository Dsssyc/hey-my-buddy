import type { AutostartStatus } from "./types";

export const autostartOff: AutostartStatus = {
  supported: true, enabled: false, upToDate: false, mechanism: "launchd",
  location: "~/Library/LaunchAgents/io.hey-my-buddy.service.plist", reason: null,
};

export const autostartFromSource: AutostartStatus = {
  supported: false, enabled: false, upToDate: false, mechanism: null, location: null, reason: "source-mode",
};
