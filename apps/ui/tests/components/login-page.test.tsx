import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const replace = vi.fn();
let searchParams = new URLSearchParams();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace }),
  useSearchParams: () => searchParams,
}));

import LoginPage from "@/app/login/page";
import { AuthProvider } from "@/lib/auth-context";

function renderPage() {
  return render(
    <AuthProvider>
      <LoginPage />
    </AuthProvider>,
  );
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("LoginPage GitHub OAuth button", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    searchParams = new URLSearchParams();

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        if (url.endsWith("/auth/setup-required")) return Promise.resolve(jsonResponse({ setup_required: false }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    // jsdom throws "Not implemented: navigation" on a real href assignment; make it a plain writable object.
    Object.defineProperty(window, "location", {
      writable: true,
      value: { href: "" },
    });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("renders inside a main landmark (public routes get no shell <main>)", async () => {
    renderPage();

    await screen.findByRole("button", { name: /sign in with github/i });
    expect(screen.getByRole("main")).toBeInTheDocument();
  });

  it("explains why the user was sent here after a 401, then drops the reason from the URL (#1095)", async () => {
    searchParams = new URLSearchParams("next=%2Frepos&reason=expired");
    renderPage();

    expect(await screen.findByText(/Your session expired or was signed out elsewhere/)).toBeInTheDocument();
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/login?next=%2Frepos"));
  });

  it("shows no session-ended notice on a plain visit", async () => {
    renderPage();
    await screen.findByPlaceholderText("you@example.com");
    expect(screen.queryByText(/session expired/)).not.toBeInTheDocument();
  });

  it("appends the current next param to the GitHub OAuth login URL", async () => {
    searchParams = new URLSearchParams({ next: "/invite/abc123" });
    renderPage();

    const button = await screen.findByRole("button", { name: /sign in with github/i });
    fireEvent.click(button);

    await waitFor(() =>
      expect(window.location.href).toBe("http://localhost:8080/auth/github/login?next=%2Finvite%2Fabc123"),
    );
  });

  it("passes the next param on to the Sign up link so an invitee keeps their destination (#661)", async () => {
    searchParams = new URLSearchParams({ next: "/invite/abc123" });
    renderPage();

    expect(await screen.findByRole("link", { name: "Sign up" })).toHaveAttribute("href", "/register?next=%2Finvite%2Fabc123");
  });

  it("hides Sign up and the GitHub button when the server says neither is available (#902)", async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
      if (url.endsWith("/auth/setup-required"))
        return Promise.resolve(
          jsonResponse({ setup_required: false, registration_enabled: false, github_oauth_enabled: false }),
        );
      return Promise.reject(new Error(`Unexpected fetch: ${url}`));
    });
    renderPage();

    expect(await screen.findByText(/New sign-ups are turned off/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Sign up" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /sign in with github/i })).not.toBeInTheDocument();
  });

  it("offers an invitee the way in when sign-ups are closed, instead of telling them to ask for an invitation (#1011)", async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
      if (url.endsWith("/auth/setup-required"))
        return Promise.resolve(jsonResponse({ setup_required: false, registration_enabled: false, github_oauth_enabled: true }));
      return Promise.reject(new Error(`Unexpected fetch: ${url}`));
    });
    searchParams = new URLSearchParams({ next: "/invite/abc123" });
    renderPage();

    expect(await screen.findByText(/New sign-ups are turned off, but you were invited/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Create your account" })).toHaveAttribute("href", "/register?next=%2Finvite%2Fabc123");
  });

  it("explains a lost first-run setup race instead of a GitHub error (#1013)", async () => {
    searchParams = new URLSearchParams("error=setup_complete");
    renderPage();
    expect(await screen.findByText(/Setup was already completed by someone else/i)).toBeInTheDocument();
    expect(screen.queryByText(/GitHub sign-in failed/i)).not.toBeInTheDocument();
  });

  it("omits the next param when there is none (default '/')", async () => {
    renderPage();

    const button = await screen.findByRole("button", { name: /sign in with github/i });
    fireEvent.click(button);

    await waitFor(() => expect(window.location.href).toBe("http://localhost:8080/auth/github/login"));
  });
});

describe("LoginPage two-factor step (#1509)", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    searchParams = new URLSearchParams();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("asks for the code after the password, then signs in with it", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        if (url.endsWith("/auth/setup-required")) return Promise.resolve(jsonResponse({ setup_required: false }));
        if (url.endsWith("/auth/login")) {
          const body = JSON.parse(String(init?.body));
          bodies.push(body);
          return Promise.resolve(
            body.code
              ? jsonResponse({ access_token: "tok", user: { id: 1, email: "a@b.c", name: null, is_workspace_admin: false } })
              : jsonResponse({ detail: "mfa_required" }, 403),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    renderPage();

    fireEvent.change(await screen.findByPlaceholderText("you@example.com"), { target: { value: "a@b.c" } });
    fireEvent.change(screen.getByPlaceholderText("Password"), { target: { value: "pw-123456789" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    const codeField = await screen.findByPlaceholderText("123456 or a recovery code");
    expect(screen.queryByRole("alert")).toBeNull(); // asking for the code is not an error
    fireEvent.change(codeField, { target: { value: "123456" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    await waitFor(() => expect(replace).toHaveBeenCalled());
    expect(bodies).toEqual([
      { email: "a@b.c", password: "pw-123456789" },
      { email: "a@b.c", password: "pw-123456789", code: "123456" },
    ]);
  });
  it("shows the server's message when the second-factor code is wrong", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (url.endsWith("/auth/login")) {
          const body = JSON.parse(String(init?.body));
          return Promise.resolve(
            body.code ? jsonResponse({ detail: "Invalid authentication code" }, 401) : jsonResponse({ detail: "mfa_required" }, 403),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    renderPage();
    fireEvent.change(await screen.findByPlaceholderText("you@example.com"), { target: { value: "a@b.c" } });
    fireEvent.change(screen.getByPlaceholderText("Password"), { target: { value: "pw-123456789" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    fireEvent.change(await screen.findByPlaceholderText("123456 or a recovery code"), { target: { value: "000000" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid authentication code");
  });
});

