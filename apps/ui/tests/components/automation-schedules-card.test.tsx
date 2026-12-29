import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const getMock = vi.fn();
const setMock = vi.fn();
const repoMock = vi.fn();
const triageSetMock = vi.fn();
const cacheRepoMock = vi.fn();
const previewMock = vi.fn();

vi.mock("@/lib/api/client", () => ({
  api: {
    orgs: {
      automationSchedules: (...a: unknown[]) => getMock(...a),
      setAutomationSchedules: (...a: unknown[]) => setMock(...a),
      setPrNudgeRepo: (...a: unknown[]) => repoMock(...a),
      setStaleCacheRepo: (...a: unknown[]) => cacheRepoMock(...a),
      previewStaleCache: (...a: unknown[]) => previewMock(...a),
    },
    dependabotTriage: {
      setRepo: (...a: unknown[]) => triageSetMock(...a),
    },
  },
}));

import { AutomationSchedulesCard } from "@/components/automation-schedules-card";
import type { AutomationSchedules } from "@/lib/api/types";

const off = { enabled: null, effective: false, cadence: null, instance_cadence: "off" as const };
const schedules = (over: Partial<AutomationSchedules> = {}): AutomationSchedules => ({
  pr_nudges: off,
  dependabot_triage: off,
  stale_cache_clear: off,
  pr_nudge_repos: [],
  triage_repos: ["acme/api"],
  stale_cache_repos: { "acme/web": 14 },
  ...over,
});

function renderCard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AutomationSchedulesCard orgLogin="acme" />
    </QueryClientProvider>,
  );
}

describe("AutomationSchedulesCard", () => {
  beforeEach(() => {
    [getMock, setMock, repoMock, triageSetMock].forEach((m) => m.mockReset());
    getMock.mockResolvedValue(schedules());
  });
  afterEach(cleanup);

  it("lets an admin switch scheduled nudges on for the org (#833)", async () => {
    setMock.mockResolvedValue(schedules({ pr_nudges: { enabled: true, effective: true, cadence: "weekly", instance_cadence: "off" } }));
    renderCard();

    fireEvent.change(await screen.findByLabelText("Nudge stale pull requests automatically"), { target: { value: "on" } });

    await waitFor(() => expect(setMock).toHaveBeenCalledWith("acme", { pr_nudges: true }));
    expect(await screen.findByText("Runs weekly.")).toBeInTheDocument();
  });

  it("adds a repository to scheduled nudges, defaulting the owner to the org, and removes one", async () => {
    getMock.mockResolvedValue(schedules({ pr_nudge_repos: ["acme/web"] }));
    repoMock.mockResolvedValue({ enabled: true });
    renderCard();

    fireEvent.change(await screen.findByLabelText("Repository to nudge"), { target: { value: "api" } });
    fireEvent.click(screen.getByRole("button", { name: "Add nudge repository" }));
    await waitFor(() => expect(repoMock).toHaveBeenCalledWith("acme", "acme", "api", true));

    fireEvent.click(screen.getByRole("button", { name: "Stop nudging acme/web" }));
    await waitFor(() => expect(repoMock).toHaveBeenLastCalledWith("acme", "acme", "web", false));
  });

  it("rejects a repository with extra path segments instead of enabling a different one", async () => {
    renderCard();

    fireEvent.change(await screen.findByLabelText("Repository to nudge"), { target: { value: "acme/api/extra" } });
    fireEvent.click(screen.getByRole("button", { name: "Add nudge repository" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/name or owner\/name/);
    expect(repoMock).not.toHaveBeenCalled();
  });

  it("says a scheduled nudge run does nothing until a repository is added, and lists the triage repos", async () => {
    renderCard();

    expect(await screen.findByText(/does nothing until a repository is added/)).toBeInTheDocument();
    expect(screen.getByText("acme/api")).toBeInTheDocument();
  });

  it("removes a triage repository by switching only `enabled`, so a mode saved meanwhile survives (#1168)", async () => {
    triageSetMock.mockResolvedValue({});
    renderCard();

    fireEvent.click(await screen.findByRole("button", { name: "Stop triaging acme/api" }));

    await waitFor(() =>
      expect(triageSetMock).toHaveBeenCalledWith("acme", "acme", "api", { enabled: false }),
    );
  });

  it("adds a triage repository, defaulting the owner to the org", async () => {
    triageSetMock.mockResolvedValue({});
    renderCard();

    fireEvent.change(await screen.findByLabelText("Repository to triage"), { target: { value: "web" } });
    fireEvent.click(screen.getByRole("button", { name: "Add triage repository" }));

    await waitFor(() =>
      expect(triageSetMock).toHaveBeenCalledWith("acme", "acme", "web", { enabled: true }),
    );
  });

  it("rejects a triage repository with extra path segments", async () => {
    renderCard();

    fireEvent.change(await screen.findByLabelText("Repository to triage"), { target: { value: "acme/api/extra" } });
    fireEvent.click(screen.getByRole("button", { name: "Add triage repository" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/name or owner\/name/);
    expect(triageSetMock).not.toHaveBeenCalled();
  });

  it("shows an error with a retry when the schedules cannot be loaded", async () => {
    getMock.mockRejectedValueOnce(new Error("boom"));
    renderCard();

    expect(await screen.findByText(/Couldn't load the automation schedules: boom/)).toBeInTheDocument();
    getMock.mockResolvedValue(schedules());
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByLabelText("Triage Dependabot pull requests automatically")).toBeInTheDocument();
  });

  it("lets an admin switch scheduled Dependabot triage off for the org", async () => {
    setMock.mockResolvedValue(schedules());
    renderCard();

    fireEvent.change(await screen.findByLabelText("Triage Dependabot pull requests automatically"), { target: { value: "off" } });
    await waitFor(() => expect(setMock).toHaveBeenCalledWith("acme", { dependabot_triage: false }));
  });

  it("lets an admin schedule idle-cache clearing and add a repository with its idle days", async () => {
    setMock.mockResolvedValue(schedules());
    cacheRepoMock.mockResolvedValue({ enabled: true, idle_days: 3 });
    renderCard();

    expect(await screen.findByText("idle for 14+ days")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Clear idle Actions caches automatically"), { target: { value: "on" } });
    await waitFor(() => expect(setMock).toHaveBeenCalledWith("acme", { stale_cache_clear: true }));

    fireEvent.change(screen.getByLabelText("Repository to clear caches of"), { target: { value: "api" } });
    fireEvent.change(screen.getByLabelText("Idle days before a cache is cleared"), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Add cache repository" }));
    await waitFor(() => expect(cacheRepoMock).toHaveBeenCalledWith("acme", "acme", "api", true, 3));

    fireEvent.click(screen.getByRole("button", { name: "Stop clearing caches of acme/web" }));
    await waitFor(() => expect(cacheRepoMock).toHaveBeenCalledWith("acme", "acme", "web", false, 14));
  });

  it("surfaces an error from saving a schedule or a repository", async () => {
    setMock.mockRejectedValue(new Error("save failed"));
    renderCard();

    fireEvent.change(await screen.findByLabelText("Triage Dependabot pull requests automatically"), { target: { value: "on" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("save failed");
  });
});

describe("stale-cache preview (#2096)", () => {
  afterEach(cleanup);
  beforeEach(() => {
    getMock.mockReset().mockResolvedValue(schedules());
    previewMock.mockReset();
  });

  async function preview(repo: string) {
    renderCard();
    fireEvent.change(await screen.findByLabelText("Repository to clear caches of"), { target: { value: repo } });
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  }

  it("shows what would be deleted and drops it when the input changes", async () => {
    previewMock.mockResolvedValue({ count: 2, bytes: 2048, capped: false, can_delete: true });
    await preview("web");
    expect(await screen.findByRole("status")).toHaveTextContent("2 caches");
    expect(previewMock).toHaveBeenCalledWith("acme", "acme", "web", 7);
    fireEvent.change(screen.getByLabelText("Idle days before a cache is cleared"), { target: { value: "30" } });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("says when nothing or a full run's worth would be deleted", async () => {
    previewMock.mockResolvedValue({ count: 0, bytes: 0, capped: false, can_delete: true });
    await preview("web");
    expect(await screen.findByRole("status")).toHaveTextContent("No cache would be deleted");
    cleanup();
    previewMock.mockResolvedValue({ count: 500, bytes: 1, capped: true, can_delete: false });
    await preview("web");
    expect(await screen.findByRole("status")).toHaveTextContent("any others go on later runs");
    cleanup();
    previewMock.mockResolvedValue({ count: 1, bytes: 1, capped: false });
    await preview("web");
    expect(await screen.findByRole("status")).toHaveTextContent("1 cache (");
    expect(await screen.findByText(/lacks the Actions write permission/)).toBeInTheDocument();
  });

  it("shows a failed preview", async () => {
    previewMock.mockRejectedValue(new Error("GitHub API error: 404"));
    await preview("web");
    expect(await screen.findByRole("alert")).toHaveTextContent("GitHub API error: 404");
  });
});
