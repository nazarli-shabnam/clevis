import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

const statusMock = vi.fn();
vi.mock("@/lib/api/client", () => ({
  api: { orgs: { scheduledScanStatus: (...args: unknown[]) => statusMock(...args) } },
}));

import { ScheduledScanFailureBanner } from "@/components/scheduled-scan-failure-banner";

const status = (over: Record<string, unknown>) => ({
  state: "retrying",
  cadence: "daily",
  last_scan_at: "2026-12-18T00:00:00Z",
  last_failure_at: "2026-12-19T00:00:00Z",
  last_failure_reason: "missing permission",
  next_due_at: "2026-12-19T06:00:00Z",
  ...over,
});

function renderBanner(onScanNow = vi.fn(), scanning = false) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <ScheduledScanFailureBanner orgLogin="acme" onScanNow={onScanNow} scanning={scanning} />
    </QueryClientProvider>,
  );
  return onScanNow;
}

afterEach(() => {
  cleanup();
  statusMock.mockReset();
});

describe("ScheduledScanFailureBanner (#1598)", () => {
  it("names the failure and offers Scan now when it is newer than the last scan", async () => {
    statusMock.mockResolvedValue(status({}));
    const scan = renderBanner();

    expect(await screen.findByRole("status")).toHaveTextContent(/scheduled scan failed.*\(missing permission\)/);
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    expect(scan).toHaveBeenCalledTimes(1);
  });

  it("says nothing once a later scan has succeeded, or when nothing ever failed", async () => {
    statusMock.mockResolvedValue(status({ last_scan_at: "2026-12-20T00:00:00Z" }));
    renderBanner();
    await waitFor(() => expect(statusMock).toHaveBeenCalled());
    expect(screen.queryByRole("status")).toBeNull();

    cleanup();
    statusMock.mockResolvedValue(status({ last_failure_at: null, last_failure_reason: null, state: "scheduled" }));
    renderBanner();
    await waitFor(() => expect(statusMock).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("says nothing when the status cannot be read", async () => {
    statusMock.mockRejectedValue(new Error("403"));
    renderBanner();
    await waitFor(() => expect(statusMock).toHaveBeenCalled());
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("omits the reason and retry time when the status has none, and disables Scan now while scanning", async () => {
    statusMock.mockResolvedValue(status({ last_scan_at: null, last_failure_reason: null, next_due_at: null }));
    renderBanner(vi.fn(), true);

    expect(await screen.findByRole("status")).not.toHaveTextContent(/\(|retried/);
    expect(screen.getByRole("button", { name: "Scanning…" })).toBeDisabled();
  });
});

describe("ScheduledScanFailureBanner refresh (#1598)", () => {
  it("hides the failure once a later read of the status fails", async () => {
    statusMock.mockResolvedValueOnce(status({}));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <ScheduledScanFailureBanner orgLogin="Acme" onScanNow={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("status")).toBeInTheDocument();

    statusMock.mockRejectedValueOnce(new Error("503"));
    await client.invalidateQueries({ queryKey: ["analytics.scheduled-scan-status", "acme"] });

    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });
});
