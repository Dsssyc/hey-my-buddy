// The suite reads the Chinese text (ADR-029); jsdom reports an English browser.
Object.defineProperty(window.navigator, "languages", { value: ["zh-CN"], configurable: true });
// Loaded after the line above on purpose: the text picks its language when it loads.
await import("./i18n");

// jsdom has no ResizeObserver or DOMMatrixReadOnly. Scroll areas, lists, tooltips
// and React Flow ask for them in tests.
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} };
globalThis.DOMMatrixReadOnly ??= class DOMMatrixReadOnly {
  m11 = 1; m12 = 0; m21 = 0; m22 = 1; m41 = 0; m42 = 0;
  a = 1; b = 0; c = 0; d = 1; e = 0; f = 0;
  constructor(init?: string | number[]) {
    if (Array.isArray(init) && init.length >= 6) {
      [this.m11, this.m12, this.m21, this.m22, this.m41, this.m42] = init;
      [this.a, this.b, this.c, this.d, this.e, this.f] = init;
    }
  }
} as unknown as typeof DOMMatrixReadOnly;
// Nor does it capture pointers or scroll: the select list calls these on its trigger and its options.
Element.prototype.hasPointerCapture ??= () => false;
Element.prototype.releasePointerCapture ??= () => {};
Element.prototype.scrollIntoView ??= () => {};
Element.prototype.scrollTo ??= () => {};

// @testing-library/user-event stamps an own `view: null` getter onto synthetic MouseEvents,
// whereas real browsers always supply `window` (d3-drag reads `event.view.document` on mousedown/mouseup).
const nativeDispatchEvent = EventTarget.prototype.dispatchEvent;
EventTarget.prototype.dispatchEvent = function dispatchEventWithView(event: Event) {
  if (event instanceof MouseEvent && event.view === null && (event.type === "mousedown" || event.type === "mousemove" || event.type === "mouseup")) {
    const fixed = new MouseEvent(event.type, {
      bubbles: event.bubbles,
      cancelable: event.cancelable,
      composed: event.composed,
      detail: event.detail,
      screenX: event.screenX,
      screenY: event.screenY,
      clientX: event.clientX,
      clientY: event.clientY,
      ctrlKey: event.ctrlKey,
      shiftKey: event.shiftKey,
      altKey: event.altKey,
      metaKey: event.metaKey,
      button: event.button,
      buttons: event.buttons,
      relatedTarget: event.relatedTarget,
    });
    Object.defineProperty(fixed, "view", { value: window, configurable: true });
    const ok = nativeDispatchEvent.call(this, fixed);
    if (fixed.defaultPrevented) event.preventDefault();
    return ok;
  }
  return nativeDispatchEvent.call(this, event);
};

// Only semantic label-selection tests use this deterministic font metric. Real
// glyph widths and collision geometry are checked in Playwright.
Object.defineProperty(SVGElement.prototype, "getComputedTextLength", { configurable: true, value() { return [...(this.textContent ?? "")].reduce((width, char) => width + (/[^\x00-\x7f]/.test(char) ? 12 : 6), 0); } });

export {};
