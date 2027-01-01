import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "../components/ui/tooltip";
import { MeshSection, type MeshSettingsState } from "./MeshSection";

afterEach(cleanup);

function show(mesh: MeshSettingsState) {
  return render(<TooltipProvider><MeshSection mesh={mesh} /></TooltipProvider>);
}

describe("MeshSection", () => {
  it("toggles Mesh freely when idle and shows the Open Mesh link only when enabled", async () => {
    const user = userEvent.setup();
    const onToggle = vi.fn();
    const { rerender } = show({ enabled: false, locked: false, hasNodes: false, hasBridges: false, onToggle });
    const toggle = screen.getByRole("switch", { name: "启用 Mesh" });
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(toggle.getAttribute("aria-disabled")).toBeNull();
    expect(screen.queryByRole("link", { name: "打开 Mesh" })).toBeNull();

    await user.click(toggle);
    expect(onToggle).toHaveBeenCalledWith(true);

    rerender(<TooltipProvider><MeshSection mesh={{ enabled: true, locked: false, hasNodes: false, hasBridges: false, onToggle }} /></TooltipProvider>);
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("link", { name: "打开 Mesh" }).getAttribute("href")).toBe("#mesh");
    await user.click(toggle);
    expect(onToggle).toHaveBeenLastCalledWith(false);
  });

  it.each([
    { hasNodes: true, hasBridges: true, expected: "解绑全部设备并移除全部桥接器" },
    { hasNodes: false, hasBridges: true, expected: "移除全部桥接器" },
    { hasNodes: true, hasBridges: false, expected: "解绑全部设备" },
  ])("locks the switch with an exact unlock note (nodes=$hasNodes, bridges=$hasBridges)", async ({ hasNodes, hasBridges, expected }) => {
    const user = userEvent.setup();
    const onToggle = vi.fn();
    show({ enabled: true, locked: true, hasNodes, hasBridges, onToggle });
    const toggle = screen.getByRole("switch", { name: "启用 Mesh" });
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    expect(toggle.getAttribute("aria-disabled")).toBe("true");
    expect(screen.getByText(new RegExp(expected))).toBeTruthy();
    expect(screen.getByRole("link", { name: "打开 Mesh" }).getAttribute("href")).toBe("#mesh");

    await user.click(toggle);
    expect(onToggle).not.toHaveBeenCalled();
  });
});
