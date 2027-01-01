import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";

import { invalidateInstallations, invalidateScanData, invalidateTokens } from "@/lib/query-invalidation";
import { hasOrgLogin } from "@/lib/token-resolve";

describe("query invalidation helpers", () => {
  it("invalidateTokens refreshes the shared token list (Settings + sidebar scopes) and the org memberships a save can create", () => {
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    invalidateTokens(qc);
    expect(spy.mock.calls.map(([f]) => f?.queryKey)).toEqual([["tokens"], ["my-orgs"]]);
  });

  it("invalidateInstallations refreshes personal, per-org, permissions and workspace views", async () => {
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    await invalidateInstallations(qc);
    expect(spy.mock.calls.map(([f]) => f?.queryKey)).toEqual([
      ["installations"],
      ["installations.org"],
      ["installations.permissions"],
      ["admin-organizations"],
    ]);
  });

  it.each([true, false])("discards an initial inventory read on disconnect (still open: %s)", async (open) => {
    const qc = new QueryClient();
    const queryKey = ["admin-organizations"];
    const before = [{ login: "acme", has_installation: true }];
    const after = [{ login: "acme", has_installation: false }];
    const pending = Promise.withResolvers<typeof before>();
    const queryFn = vi.fn().mockReturnValueOnce(pending.promise).mockResolvedValue(after);
    const observer = new QueryObserver(qc, { queryKey, queryFn, staleTime: Infinity });
    const unsubscribe = observer.subscribe(() => {});
    try {
      expect(queryFn).toHaveBeenCalledTimes(1);
      if (!open) observer.setOptions({ queryKey, queryFn, enabled: false });
      await invalidateInstallations(qc);
      pending.resolve(before);
      await vi.waitFor(() => expect(qc.isFetching({ queryKey })).toBe(0));
      if (!open) {
        expect(queryFn).toHaveBeenCalledTimes(1);
        expect(qc.getQueryData(queryKey)).toBeUndefined();
        observer.setOptions({ queryKey, queryFn, enabled: true, staleTime: Infinity });
      }
      await vi.waitFor(() => expect(qc.getQueryData(queryKey)).toEqual(after));
      expect(queryFn).toHaveBeenCalledTimes(2);
    } finally {
      unsubscribe();
      qc.clear();
    }
  });

  it("marks cached installation views stale even when closed", async () => {
    const qc = new QueryClient();
    qc.setQueryData(["admin-organizations"], [{ login: "acme", has_installation: true }]);
    qc.setQueryData(["installations"], []);
    qc.setQueryData(["installations.org", "acme"], []);
    qc.setQueryData(["installations.permissions", "org", "acme"], []);
    await invalidateInstallations(qc);
    expect(qc.getQueryState(["admin-organizations"])?.isInvalidated).toBe(true);
    for (const key of [["installations"], ["installations.org", "acme"], ["installations.permissions", "org", "acme"]]) {
      expect(qc.getQueryState(key)?.isInvalidated).toBe(true);
    }
  });

  it("invalidateScanData marks the org's scan families and notification feed stale, leaving another org's feed fresh", async () => {
    const qc = new QueryClient();
    const scanKeys = [
      ["analytics.latest-scan", "acme"],
      ["analytics.history", "acme"],
      ["analytics.changes", "acme"],
      ["analytics.scans", "acme"],
      ["analytics.cockpit", "acme"],
    ];
    const notificationKeys = [
      ["notifications", "acme"],
      ["notifications", "acme", "full"],
    ];
    const otherOrgKey = ["notifications", "other"];
    for (const key of [...scanKeys, ...notificationKeys, otherOrgKey]) {
      qc.setQueryData(key, []);
    }

    await invalidateScanData(qc, "acme");

    for (const key of [...scanKeys, ...notificationKeys]) {
      expect(qc.getQueryState(key)?.isInvalidated).toBe(true);
    }
    expect(qc.getQueryState(otherOrgKey)?.isInvalidated ?? false).toBe(false);
  });
});

describe("hasOrgLogin", () => {
  it("accepts 1- and 2-character org logins and rejects blank input", () => {
    expect(hasOrgLogin("a")).toBe(true);
    expect(hasOrgLogin(" hp ")).toBe(true);
    expect(hasOrgLogin("   ")).toBe(false);
    expect(hasOrgLogin("")).toBe(false);
  });
});

it("clears the changes comparison whatever casing the owner was scanned with", async () => {
  const { invalidateScanData } = await import("@/lib/query-invalidation")
  const { scanChangesKey } = await import("@/components/scan-changes-card")
  const { QueryClient } = await import("@tanstack/react-query")
  const client = new QueryClient()
  client.setQueryData(scanChangesKey("Acme"), {})
  invalidateScanData(client, "acme")
  expect(client.getQueryState(scanChangesKey("Acme"))?.isInvalidated).toBe(true)
})
