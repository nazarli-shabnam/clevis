import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

let mockPathname = "/";
vi.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
}));

import { Breadcrumb } from "@/components/breadcrumb";

afterEach(cleanup);

describe("Breadcrumb", () => {
  it("marks only the last segment as the current page", () => {
    mockPathname = "/repos/acme~api/cache";
    render(<Breadcrumb />);
    expect(screen.getByText("repositories").className).toContain("text-subtle-foreground");
    expect(screen.getByText("acme/api").className).toContain("text-subtle-foreground");
    expect(screen.getByText("cache").className).toContain("text-foreground");
    expect(screen.getByText("cache").className).not.toContain("text-subtle-foreground");
  });

  it("uses the sidebar label for the Actions Cache page (#2696)", () => {
    mockPathname = "/caches";
    render(<Breadcrumb />);
    expect(screen.getByText("actions cache").className).toContain("text-foreground");
    expect(screen.queryByText("caches")).not.toBeInTheDocument();
  });

  it("truncates a long segment and keeps the full value accessible (#2400)", () => {
    const login = "abcdefghijklmnopqrstuvwxyzabcdefghijklm";
    mockPathname = `/settings/org/${login}/activity`;
    render(<Breadcrumb />);

    const nav = screen.getByRole("navigation", { name: "breadcrumb" });
    expect(nav).toHaveClass("min-w-0");
    expect(nav.querySelector("ol")).toHaveClass("min-w-0");

    const segment = screen.getByText(login);
    expect(segment).toHaveClass("truncate");
    expect(segment).toHaveAttribute("title", login);
    expect(screen.getByText("activity")).toBeInTheDocument();
    expect(screen.getByText("clevis")).toHaveClass("shrink-0");
    for (const separator of screen.getAllByText("/")) {
      expect(separator).toHaveClass("shrink-0");
    }
  });
});
