import { act, cleanup, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ScrollingTitle } from "./ScrollingTitle";

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("keeps the row default, allows focused cells, and measures a smaller fade for compact text", () => {
  let width = 64;
  let resize!: () => void;
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback: () => void) { resize = callback; }
    observe() {}
    disconnect() {}
  });
  vi.spyOn(Element.prototype, "clientWidth", "get").mockImplementation(() => width);
  vi.spyOn(Element.prototype, "scrollWidth", "get").mockReturnValue(100);
  const { container, rerender } = render(<ScrollingTitle text="Long model identifier" />);
  const title = container.querySelector<HTMLElement>("[data-slot=scrolling-title]")!;
  expect(title.dataset.trigger).toBe("row");
  expect(title.style.getPropertyValue("--title-fade")).toBe("28px");
  expect(title.style.getPropertyValue("--title-distance")).toBe("64px");

  rerender(<ScrollingTitle text="Long model identifier" trigger="cell" compact />);
  expect(title.dataset.trigger).toBe("cell");
  expect(title.tabIndex).toBe(0);
  expect(title.style.getPropertyValue("--title-fade")).toBe("15px");
  expect(title.style.getPropertyValue("--title-distance")).toBe("51px");
  width = 110;
  act(resize);
  expect(title.dataset.overflow).toBe("false");
  expect(title.hasAttribute("tabindex")).toBe(false);
});
