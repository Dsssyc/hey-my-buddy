import type zh from "../zh/settings";

export default {
  title: "Settings", theme: "Theme", language: "Language", light: "Light", dark: "Dark", system: "System", browser: "Browser", chinese: "中文", english: "English",
  mesh: {
    title: "Mesh",
    enable: "Enable Mesh",
    description: "Shows the Mesh page in the top bar for connecting your own devices through Bridges.",
    openMesh: "Open Mesh",
    lockedBoth: "To disable Mesh, first unbind all devices and remove all Bridges in Mesh.",
    lockedBridges: "Configured Bridges are still connected in the background. Remove all Bridges in Mesh before disabling it.",
    lockedNodes: "Bound devices are still present. Unbind all devices in Mesh before disabling it.",
  },
  access: {
    title: "Access", allowAuthorized: "Allow only authorized browsers",
    description: "When enabled, new browsers need the link from hey-my-buddy console to access the console. Enable this when the computer has other accounts or the port is forwarded to another machine.",
    sessionData: "Sessions may contain sensitive command input and output. They are shown in the local console, and when a micro task continues in a reconstructed session (including across providers), the Worker may read prior attempts' non-reasoning entries on demand, sending that content to the active turn's model provider. Sessions are excluded from backups, exports, routing, maintenance, and profiling, and are deleted with their macro task.",
    browsers: "Authorized browsers", current: "Current", revoke: "Revoke", revokeBrowser: "Revoke browser {{id}}", revokeCurrent: "Revoke current browser",
    confirmTitle: "Revoke this browser?", confirmBody: "This browser will no longer be able to operate the console. Run hey-my-buddy console and use its link to authorize it again.", cancel: "Cancel", confirm: "Confirm revocation",
    enabled: "Browser authorization enabled. This browser is authorized.", disabled: "Browser authorization disabled. All previous authorizations were revoked.", revoked: "Browser authorization revoked.", loggedOut: "This browser was revoked. Run hey-my-buddy console to authorize it again.",
    unavailable: "Access settings are unavailable. Refresh the console.", disconnected: "The connection is interrupted or this browser cannot make changes.", busy: "Saving access settings.", loggedOutReason: "This browser's authorization was revoked. Authorize it again.",
  },
  reminders: {
    title: "Reminders", possiblyStuck: "Possibly stalled", minutesWithoutProgress: "minutes without progress", silenceMinutes: "Silence reminder threshold (minutes)",
    description: "An execution with no progress for this duration is marked as possibly stalled.", range: "Enter a whole number of minutes from 1 to 1440.", currentDuration: "The saved value is {{duration}}. Enter whole minutes to change it.",
    save: "Save", saving: "Saving", saved: "Reminder settings saved.", unavailable: "Reminder settings are unavailable. Refresh the console.", disconnected: "The connection is interrupted or this browser cannot make changes.", unchanged: "No changes to save.", busy: "Saving reminder settings.", unsaved: "Unsaved",
  },
  autostart: {
    title: "Autostart", startAtSignIn: "Start automatically at sign-in", sync: "Sync path",
    description: "Quietly starts the local service at sign-in without affecting manual stops or live upgrades. After a reboot, it waits for sign-in.",
    reasons: {
      "source-mode": "Autostart is unavailable when running from source.",
      "non-default-state": "Autostart requires the default local installation paths.",
      "not-installed": "Install hey-my-buddy to enable autostart.",
      "os-disabled": "Disabled in system settings or Task Manager. Turn on the switch to restore autostart.",
      "os-state-unknown": "Could not confirm the autostart state in the operating system.",
      conflict: "An existing registration at this location does not belong to this installation.",
      "systemd-user-unavailable": "The systemd user manager is unavailable.",
      "unsupported-platform": "Autostart is unavailable on this platform.",
    },
    unavailable: "Autostart status is unavailable.", disconnected: "The connection is interrupted or this browser cannot make changes.", busy: "Saving autostart settings.",
    enabled: "Autostart enabled.", disabled: "Autostart disabled.", synced: "Autostart path synced.",
    readFailed: "Could not read autostart status: {{error}}", writeFailed: "Could not save autostart settings: {{error}}",
  },
  version: {
    available: "Version {{version}} is available on PyPI",
    title: "Version", software: "Software version", installedAt: "Installed", details: "Details", contract: "Contract version", schema: "Schema", sourceCommit: "Source commit", unrecorded: "Not recorded",
    runningSource: "Running (source)", installedRuntime: "Installed runtime", loading: "Reading version…", unread: "Version not read yet", failed: "Unable to read version: {{error}}",
  },
} satisfies typeof zh;
