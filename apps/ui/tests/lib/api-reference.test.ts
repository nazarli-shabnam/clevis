import { describe, expect, it } from "vitest";

import { apiReferenceRoutes, curlExample } from "@/lib/api-reference";

const DOC = {
  paths: {
    "/api/v1/orgs/{org_login}/scan": { post: { summary: "Run a security scan", description: "Scans.", "x-required-scope": "read" } },
    "/api/v1/orgs/{org_login}/score": { get: { summary: "Latest security score", description: "Newest." } },
  },
};

describe("API reference (#1345)", () => {
  it("lists each route with its method and scope, defaulting the scope to read", () => {
    const routes = apiReferenceRoutes(DOC);
    expect(routes.map((r) => `${r.method} ${r.path}`)).toEqual([
      "POST /api/v1/orgs/{org_login}/scan",
      "GET /api/v1/orgs/{org_login}/score",
    ]);
    expect(routes.map((r) => r.scope)).toEqual(["read", "read"]);
  });

  it("builds a curl line with the org filled in and the token left as a variable", () => {
    const [scan, score] = apiReferenceRoutes(DOC);
    expect(curlExample("https://api.example", score, "ac me")).toBe(
      'curl -s -H "Authorization: Bearer $CLEVIS_TOKEN" https://api.example/api/v1/orgs/ac%20me/score',
    );
    expect(curlExample("https://api.example", scan, "acme")).toContain("-X POST");
  });
});
