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
});
