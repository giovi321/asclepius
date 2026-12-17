import { describe, expect, it } from "vitest";
import { labName } from "./labNames";

const row = {
  test_name_canonical: "Hemoglobin",
  test_name_original: "Emoglobina (Hb)",
};

describe("labName", () => {
  it("defaults to the canonical name", () => {
    expect(labName(row, false)).toEqual({
      label: "Hemoglobin",
      other: "Emoglobina (Hb)",
    });
  });
  it("shows the printed name first when asked", () => {
    expect(labName(row, true)).toEqual({
      label: "Emoglobina (Hb)",
      other: "Hemoglobin",
    });
  });
  it("falls back when one name is missing or both are equal", () => {
    expect(labName({ test_name_original: "X" }, false)).toEqual({ label: "X" });
    expect(labName({ test_name_canonical: "Y" }, true)).toEqual({ label: "Y" });
    expect(
      labName({ test_name_canonical: "Z", test_name_original: "Z" }, true)
        .other,
    ).toBeUndefined();
  });
});
