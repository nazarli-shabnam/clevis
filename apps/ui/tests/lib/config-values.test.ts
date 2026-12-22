import { describe, expect, it } from "vitest";

import { initialConfigValues, mergeSavedConfigValue, unsavedConfigKeys } from "@/lib/config-values";

describe("initialConfigValues", () => {
  it("seeds the form from the server on first load", () => {
    const server = { worker_poll_seconds: "30", registration_enabled: "true" };
    expect(initialConfigValues({}, server)).toEqual(server);
  });

  it("preserves unsaved edits when config refetches", () => {
    const current = {
      worker_poll_seconds: "45",
      registration_enabled: "false",
    };
    const server = {
      worker_poll_seconds: "30",
      registration_enabled: "true",
    };
    expect(initialConfigValues(current, server)).toEqual(current);
  });
});

describe("mergeSavedConfigValue", () => {
  it("updates only the saved key after a successful save", () => {
    const current = {
      worker_poll_seconds: "45",
      registration_enabled: "false",
    };
    const server = {
      worker_poll_seconds: "45",
      registration_enabled: "true",
    };
    expect(mergeSavedConfigValue(current, server, "worker_poll_seconds")).toEqual({
      worker_poll_seconds: "45",
      registration_enabled: "false",
    });
  });

  it("keeps another key's newer cached value when an older save response arrives late", () => {
    const cachedAfterSaveB = { worker_poll_seconds: "45", registration_enabled: "true" };
    const lateResponseOfSaveA = { worker_poll_seconds: "60", registration_enabled: "false" };
    expect(mergeSavedConfigValue(cachedAfterSaveB, lateResponseOfSaveA, "worker_poll_seconds")).toEqual({
      worker_poll_seconds: "60",
      registration_enabled: "true",
    });
  });
});

describe("unsavedConfigKeys (#2049)", () => {
  const keys = ["a", "b", "c"];
  it("lists only keys edited to something the server does not hold", () => {
    expect(unsavedConfigKeys({ a: "1", b: "2" }, { a: "1", b: "9" }, keys)).toEqual(["b"]);
  });
  it("ignores a key nobody touched, even when the server has no value for it", () => {
    expect(unsavedConfigKeys({}, { a: "1" }, keys)).toEqual([]);
    expect(unsavedConfigKeys({}, undefined, keys)).toEqual([]);
  });
  it("counts an edit to a key the server never stored", () => {
    expect(unsavedConfigKeys({ c: "5" }, {}, keys)).toEqual(["c"]);
  });
});
