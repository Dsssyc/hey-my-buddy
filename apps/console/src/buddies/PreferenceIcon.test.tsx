import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { PreferenceIcon } from "./PreferenceIcon";

afterEach(cleanup);

it("names each glyph, includes a recorded reason, and reserves a blank slot for no preference", () => {
  const { container } = render(<TooltipProvider>
    <PreferenceIcon mode="prefer" note="  Quiet review sessions  " />
    <PreferenceIcon mode="pin" note=" " />
    <PreferenceIcon mode="exclude" />
    <PreferenceIcon mode="unset" />
    <PreferenceIcon mode={null} />
  </TooltipProvider>);
  const icons = [...container.querySelectorAll("[data-slot=preference-icon]")];
  expect(icons.map(icon => icon.getAttribute("data-preference"))).toEqual(["prefer", "pin", "exclude", "unset", "unset"]);
  expect(icons.map(icon => icon.getAttribute("aria-description"))).toEqual(["优先 · Quiet review sessions", "固定", "排除", null, null]);
  expect(icons.slice(0, 3).map(icon => icon.querySelector("svg")?.getAttribute("aria-hidden"))).toEqual(["true", "true", "true"]);
  expect(icons.slice(3).every(icon => !icon.firstElementChild)).toBe(true);
  expect(screen.queryByRole("img")).toBeNull();
});
