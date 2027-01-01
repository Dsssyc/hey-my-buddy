import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { concurrencyGroup } from "../node-fixtures";
import { ConcurrencySlots, ConcurrencyUsage } from "./LimitUsage";

afterEach(cleanup);

it("draws discrete idle, active and full slots at up to 12 and switches to a labeled count above 12", () => {
  const group = concurrencyGroup("pool", { active: 1, effectiveLimit: 2 });
  const { container, rerender } = render(<ConcurrencySlots group={group} />);
  const states = () => [...container.querySelectorAll("[data-slot=concurrency-slot]")].map(slot => slot.getAttribute("data-state"));
  expect(states()).toEqual(["active", "idle"]);
  rerender(<ConcurrencySlots group={{ ...group, active: 3 }} />);
  expect(states()).toEqual(["full", "full"]);
  const meter = screen.getByRole("meter");
  expect(meter.getAttribute("aria-valuenow")).toBe("2");
  expect(meter.getAttribute("aria-valuetext")).toBe("占用 3 / 2");
  rerender(<ConcurrencySlots group={{ ...group, effectiveLimit: 12 }} />);
  expect(states()).toHaveLength(12);
  rerender(<ConcurrencySlots group={{ ...group, effectiveLimit: 13 }} />);
  expect(states()).toEqual([]);
  expect(meter.textContent).toBe("运行中1 / 13");
  rerender(<ConcurrencySlots group={{ ...group, active: 0, effectiveLimit: 13 }} />);
  expect(meter.textContent).toBe("空闲0 / 13");
});

it.each([[0, "idle"], [1, "active"], [2, "full"]])("shows one compact status slot at active=%s", (active, state) => {
  const group = concurrencyGroup("pool", { active, effectiveLimit: 2 });
  render(<ConcurrencyUsage group={group} tight />);
  const meter = screen.getByRole("meter");
  expect(meter.getAttribute("data-state")).toBe(state);
  expect(meter.querySelectorAll("[data-slot=concurrency-status-dot]")).toHaveLength(1);
  expect(meter.querySelector("[data-slot=concurrency-slot]")).toBeNull();
  expect(meter.textContent).toBe(`${active}/2`);
});
