import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { StaleScanBanner, scanAgeDays } from "@/components/stale-scan-banner";

const NOW = Date.parse("2026-12-20T12:00:00Z");
const daysAgo = (n: number) => new Date(NOW - n * 86_400_000).toISOString();

afterEach(cleanup);

describe("scanAgeDays", () => {
  it("counts whole days and ignores a missing or unparseable time", () => {
    expect(scanAgeDays(daysAgo(3.9), NOW)).toBe(3);
    expect(scanAgeDays(null, NOW)).toBeNull();
    expect(scanAgeDays("not a date", NOW)).toBeNull();
    expect(scanAgeDays(new Date(NOW + 1000).toISOString(), NOW)).toBe(0);
  });
});

describe("StaleScanBanner", () => {
  it("says nothing while the scan is newer than the threshold, or there is none", () => {
    const { container, rerender } = render(<StaleScanBanner scannedAt={daysAgo(6)} now={NOW} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<StaleScanBanner scannedAt={undefined} now={NOW} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("warns from the threshold on, using the server's threshold, with a Scan now button", () => {
    const scan = vi.fn();
    render(<StaleScanBanner scannedAt={daysAgo(3)} staleAfterDays={3} onScanNow={scan} now={NOW} />);
    expect(screen.getByRole("status")).toHaveTextContent("Last scanned 3 days ago");
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    expect(scan).toHaveBeenCalledTimes(1);
  });

  it("disables the button while scanning, and links to the Security page when it cannot scan itself", () => {
    const { rerender } = render(<StaleScanBanner scannedAt={daysAgo(30)} onScanNow={() => {}} scanning now={NOW} />);
    expect(screen.getByRole("button", { name: "Scanning…" })).toBeDisabled();
    rerender(<StaleScanBanner scannedAt={daysAgo(30)} scanHref="/security" now={NOW} />);
    expect(screen.getByRole("link", { name: /Scan now on the Security page/ })).toHaveAttribute("href", "/security");
  });
});

describe("StaleScanBanner while the page stays open (#1413)", () => {
  it("appears by itself when the scan crosses the threshold", () => {
    vi.useFakeTimers({ now: NOW });
    try {
      render(<StaleScanBanner scannedAt={new Date(NOW - 7 * 86_400_000 + 5_000).toISOString()} />);
      expect(screen.queryByRole("status")).toBeNull();
      act(() => {
        vi.advanceTimersByTime(6_000);
      });
      expect(screen.getByRole("status")).toHaveTextContent("Last scanned 7 days ago");
    } finally {
      vi.useRealTimers();
    }
  });
});

