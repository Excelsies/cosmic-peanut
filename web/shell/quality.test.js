import { describe, expect, it } from "vitest";
import { qualityProfile } from "./quality.js";

describe("qualityProfile", () => {
  it("maps each mode to DPR and fps caps (maxDpr 0 = native, fpsCap 0 = uncapped)", () => {
    expect(qualityProfile("high")).toEqual({ maxDpr: 0, fpsCap: 0, renderScaleMax: 1 });
    expect(qualityProfile("auto")).toEqual({ maxDpr: 0, fpsCap: 0, renderScaleMax: 1 });
    expect(qualityProfile("balanced")).toEqual({ maxDpr: 1.5, fpsCap: 0, renderScaleMax: 1 });
    expect(qualityProfile("battery")).toEqual({ maxDpr: 1, fpsCap: 30, renderScaleMax: 1 });
  });

  it("caps the DPR at the monitor's true scale, except in High (0 = unknown)", () => {
    const caps = (/** @type {number} */ scale) =>
      /** @type {const} */ (["auto", "high", "balanced", "battery"]).map((q) => qualityProfile(q, 60, scale).maxDpr);
    expect(caps(0)).toEqual([0, 0, 1.5, 1]);
    expect(caps(1.5)).toEqual([1.5, 0, 1.5, 1]);
    expect(caps(1.25)).toEqual([1.25, 0, 1.25, 1]);
    expect(caps(2)).toEqual([2, 0, 1.5, 1]);
    expect(caps(1)).toEqual([1, 0, 1, 1]);
  });

  it("caps fps at a display's refresh rate under 55 Hz (0 = unknown)", () => {
    expect(qualityProfile("high", 30).fpsCap).toBe(30);
    expect(qualityProfile("auto", 29.97).fpsCap).toBe(29.97);
    expect(qualityProfile("battery", 24).fpsCap).toBe(24);
    expect(qualityProfile("battery", 50).fpsCap).toBe(30);
    expect(qualityProfile("auto", 59.95).fpsCap).toBe(0);
    expect(qualityProfile("auto", 144).fpsCap).toBe(0);
    expect(qualityProfile("auto", 0).fpsCap).toBe(0);
  });
});
