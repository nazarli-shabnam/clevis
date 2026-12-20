import { describe, expect, it } from "vitest";

import {
  NO_REPO_FILTERS,
  filterRepos,
  hasActiveRepoFilters,
  repoLanguages,
  repoViewFromParams,
  repoViewToParams,
  scoresFromMatrix,
  worstRepos,
  type RepoFilters,
} from "@/lib/repo-filters";
import type { RepoSummary } from "@/lib/api/types";

const NOW = Date.parse("2026-10-01T00:00:00Z");

function repo(over: Partial<RepoSummary> & { name: string }): RepoSummary {
  return {
    full_name: `acme/${over.name}`,
    private: false,
    description: null,
    language: null,
    stargazers_count: 0,
    forks_count: 0,
    watchers_count: 0,
    open_issues_count: 0,
    pushed_at: "2026-09-25T00:00:00Z",
    default_branch: "main",
    html_url: `https://github.com/acme/${over.name}`,
    ...over,
  };
}

const REPOS = [
  repo({ name: "api", language: "Python", private: true }),
  repo({ name: "web", language: "TypeScript" }),
  repo({ name: "old-lib", language: "Python", archived: true, pushed_at: "2024-01-01T00:00:00Z" }),
  repo({ name: "empty", pushed_at: null }),
  repo({ name: "odd-date", pushed_at: "not a date" }),
];

const names = (repos: RepoSummary[]) => repos.map((r) => r.name);
const only = (over: Partial<RepoFilters>): RepoFilters => ({ ...NO_REPO_FILTERS, ...over });

describe("filterRepos", () => {
  it("returns everything when no filter is set", () => {
    expect(names(filterRepos(REPOS, NO_REPO_FILTERS, NOW))).toEqual(["api", "web", "old-lib", "empty", "odd-date"]);
  });

  it("filters by language", () => {
    expect(names(filterRepos(REPOS, only({ language: "Python" }), NOW))).toEqual(["api", "old-lib"]);
  });

  it("filters by visibility", () => {
    expect(names(filterRepos(REPOS, only({ visibility: "private" }), NOW))).toEqual(["api"]);
    expect(names(filterRepos(REPOS, only({ visibility: "public" }), NOW))).toEqual(["web", "old-lib", "empty", "odd-date"]);
  });

  it("filters by archived status, treating a missing flag as not archived", () => {
    expect(names(filterRepos(REPOS, only({ status: "archived" }), NOW))).toEqual(["old-lib"]);
    expect(names(filterRepos(REPOS, only({ status: "active" }), NOW))).toEqual(["api", "web", "empty", "odd-date"]);
  });

  it("treats a repo as stale after 90 days without a push or when it was never pushed, but not on an unparsable date", () => {
    expect(names(filterRepos(REPOS, only({ stale: true }), NOW))).toEqual(["old-lib", "empty"]);
  });

  it("is stale only beyond the boundary", () => {
    const exactly90 = repo({ name: "edge", pushed_at: new Date(NOW - 90 * 24 * 60 * 60 * 1000).toISOString() });
    const just_over = repo({ name: "over", pushed_at: new Date(NOW - 91 * 24 * 60 * 60 * 1000).toISOString() });
    expect(names(filterRepos([exactly90, just_over], only({ stale: true }), NOW))).toEqual(["over"]);
  });

  it("requires every active filter to match", () => {
    expect(names(filterRepos(REPOS, only({ language: "Python", status: "archived", stale: true }), NOW))).toEqual(["old-lib"]);
    expect(filterRepos(REPOS, only({ language: "TypeScript", visibility: "private" }), NOW)).toEqual([]);
  });
});

describe("repoLanguages", () => {
  it("lists each language once, alphabetised, skipping repos without one", () => {
    expect(repoLanguages(REPOS)).toEqual(["Python", "TypeScript"]);
  });
});

describe("hasActiveRepoFilters", () => {
  it("is false for the defaults and true when any filter is set", () => {
    expect(hasActiveRepoFilters(NO_REPO_FILTERS)).toBe(false);
    expect(hasActiveRepoFilters(only({ language: "Go" }))).toBe(true);
    expect(hasActiveRepoFilters(only({ visibility: "public" }))).toBe(true);
    expect(hasActiveRepoFilters(only({ status: "active" }))).toBe(true);
    expect(hasActiveRepoFilters(only({ stale: true }))).toBe(true);
  });
});

describe("repo view <-> URL", () => {
  it("keeps defaults out of the query string", () => {
    expect(repoViewToParams({ search: "", sort: "pushed", filters: NO_REPO_FILTERS }).toString()).toBe("");
  });

  it("round-trips search, sort and filters", () => {
    const view = {
      search: "api",
      sort: "stars" as const,
      filters: { ...NO_REPO_FILTERS, language: "TypeScript", visibility: "private" as const, status: "active" as const, stale: true },
    };
    expect(repoViewFromParams(new URLSearchParams(repoViewToParams(view).toString()))).toEqual(view);
  });

  it("ignores unknown values and never restores the protection filter", () => {
    const view = repoViewFromParams(new URLSearchParams("sort=bogus&visibility=x&status=y&protection=unprotected"));
    expect(view).toEqual({ search: "", sort: "pushed", filters: NO_REPO_FILTERS });
  });
});

describe("security scores (#1287)", () => {
  const row = (repo: string, score: number) => ({ repo, score, unknown_dimensions: [] }) as never;

  it("keys matrix rows by repository name, whether or not the row says owner/repo", () => {
    const scores = scoresFromMatrix([row("api", 80), row("acme/web", 40)]);
    expect(scores.get("api")?.score).toBe(80);
    expect(scores.get("web")?.score).toBe(40);
  });

  it("keeps the lowest scores, ties by name, and skips repositories with no score", () => {
    const scores = scoresFromMatrix([row("b", 50), row("a", 50), row("c", 10), row("d", 90)]);
    const repos = ["a", "b", "c", "d", "unscored"].map((name) => repo({ name }));
    expect(worstRepos(repos, scores, 3).map((r) => r.name)).toEqual(["c", "a", "b"]);
  });

  it("never writes the score sort to the URL", () => {
    expect(repoViewToParams({ search: "", sort: "score", filters: NO_REPO_FILTERS }).toString()).toBe("");
  });
});
