import { describe, expect, it } from "vitest";

import { auditViewCodec, DEFAULT_MEMBERS_VIEW, DEFAULT_NOTIFICATIONS_VIEW, DEFAULT_PULL_VIEW, membersViewCodec, notificationsViewCodec, pullViewCodec } from "@/lib/list-views";
import { EMPTY_FORM } from "@/lib/audit-filters";

describe("list view URL codecs (#1128)", () => {
  it("keeps an unfiltered view out of the URL", () => {
    expect(pullViewCodec.toParams(DEFAULT_PULL_VIEW).toString()).toBe("");
    expect(membersViewCodec.toParams(DEFAULT_MEMBERS_VIEW).toString()).toBe("");
    expect(auditViewCodec.toParams({ applied: EMPTY_FORM, action: "" }).toString()).toBe("");
  });

  it("round-trips a filtered view", () => {
    const pulls = { status: "stale", author: "octo cat", sort: "oldest", group: "author" } as const;
    expect(pullViewCodec.fromParams(pullViewCodec.toParams(pulls))).toEqual(pulls);

    const members = { search: "ali", role: "admin", twoFaOff: true } as const;
    expect(membersViewCodec.fromParams(membersViewCodec.toParams(members))).toEqual(members);

    const audit = { applied: { actionPrefix: "waiver.", actor: "a@b.c", target: "acme", from: "2026-01-01", to: "2026-01-31" }, action: "waiver.create" };
    expect(auditViewCodec.fromParams(auditViewCodec.toParams(audit))).toEqual(audit);
  });

  it("drops an impossible or malformed audit date instead of keeping it", () => {
    const view = auditViewCodec.fromParams(new URLSearchParams("from=2026-13-01&to=2026-02-30"));
    expect(view.applied.from).toBe("");
    expect(view.applied.to).toBe("");
    expect(auditViewCodec.fromParams(new URLSearchParams("from=2026-02-28&to=soon")).applied).toMatchObject({ from: "2026-02-28", to: "" });
  });

  it("falls back to the defaults for an unknown value", () => {
    expect(pullViewCodec.fromParams(new URLSearchParams("status=bogus&sort=nope&group=x"))).toEqual(DEFAULT_PULL_VIEW);
    expect(membersViewCodec.fromParams(new URLSearchParams("role=owner&no2fa=yes"))).toEqual(DEFAULT_MEMBERS_VIEW);
  });
});

describe("notifications URL codec (#1419)", () => {
  it("keeps the unfiltered view out of the URL", () => {
    expect(notificationsViewCodec.toParams(DEFAULT_NOTIFICATIONS_VIEW).toString()).toBe("");
  });

  it("reads ?kind=sla_breach&unread=1 as one kind, unread only", () => {
    expect(notificationsViewCodec.fromParams(new URLSearchParams("kind=sla_breach&unread=1"))).toEqual({
      kinds: ["sla_breach"],
      pinnedKinds: ["sla_breach"],
      unreadOnly: true,
    });
  });

  it("round-trips a subset, no kind at all, and unread", () => {
    for (const view of [
      { kinds: ["critical_alert", "sla_breach"], pinnedKinds: ["critical_alert", "sla_breach"], unreadOnly: false },
      { kinds: ["critical_alert"], pinnedKinds: [], unreadOnly: false },
      { kinds: [], pinnedKinds: ["sla_breach"], unreadOnly: true },
      { kinds: [], pinnedKinds: [], unreadOnly: true },
    ] as const) {
      const params = notificationsViewCodec.toParams({ ...view, kinds: [...view.kinds], pinnedKinds: [...view.pinnedKinds] });
      expect(notificationsViewCodec.fromParams(params)).toEqual(view);
    }
  });

  it("ignores unknown kinds and shows every kind when none is left", () => {
    expect(notificationsViewCodec.fromParams(new URLSearchParams("kind=bogus,sla_breach")).kinds).toEqual(["sla_breach"]);
    expect(notificationsViewCodec.fromParams(new URLSearchParams("kind=bogus")).kinds).toEqual(DEFAULT_NOTIFICATIONS_VIEW.kinds);
    expect(notificationsViewCodec.fromParams(new URLSearchParams("unread=yes")).unreadOnly).toBe(false);
  });

  it("owns only the notification filters, so ?org= from a deep link survives", () => {
    expect(notificationsViewCodec.keys).toEqual(["kind", "kind_pins", "unread"]);
  });
});

