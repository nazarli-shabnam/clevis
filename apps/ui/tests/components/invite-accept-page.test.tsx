import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const push = vi.fn();

vi.mock("next/navigation", () => ({
  useParams: () => ({ token: "abc123" }),
  useRouter: () => ({ push }),
}));

const previewMock = vi.fn();
const acceptMock = vi.fn();
const declineMock = vi.fn();
const resendVerificationMock = vi.fn();
const unverifiedError = () =>
  Object.assign(new Error("Verify your email before accepting this invitation"), { code: "email_unverified" });

vi.mock("@/lib/api/client", () => ({
  api: {
    invitations: {
      preview: (...args: unknown[]) => previewMock(...args),
      accept: (...args: unknown[]) => acceptMock(...args),
      decline: (...args: unknown[]) => declineMock(...args),
    },
    auth: {
      resendVerification: (...args: unknown[]) => resendVerificationMock(...args),
    },
  },
}));

import InviteAcceptPage from "@/app/invite/[token]/page";
import { AuthProvider, useAuth } from "@/lib/auth-context";

const TOKEN_KEY = "clevis:token";

function b64url(value: object): string {
  return btoa(JSON.stringify(value))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function makeJwt(): string {
  const header = b64url({ alg: "none", typ: "JWT" });
  const payload = b64url({
    sub: "1",
    email: "user@example.com",
    name: null,
    is_workspace_admin: false,
    exp: Math.floor(Date.now() / 1000) + 3600,
  });
  return `${header}.${payload}.sig`;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function PendingProbe() {
  const { pendingInvitations, setSession } = useAuth();
  return (
    <>
      <span data-testid="pending-orgs">{pendingInvitations.map((i) => i.org_login).join(",")}</span>
      <button
        onClick={() =>
          setSession(makeJwt(), { id: 1, email: "user@example.com", name: null, is_workspace_admin: false } as never, [
            { org_login: "acme" } as never,
            { org_login: "globex" } as never,
          ])
        }
      >
        seed
      </button>
    </>
  );
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <InviteAcceptPage />
      </AuthProvider>
    </QueryClientProvider>,
  );
}

describe("InviteAcceptPage", () => {
  beforeEach(() => {
    localStorage.clear();
    push.mockClear();
    previewMock.mockReset();
    acceptMock.mockReset();
    resendVerificationMock.mockReset();
    localStorage.setItem(TOKEN_KEY, makeJwt());

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: null, is_workspace_admin: false }),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it.each([
    ["expired", /expired.*resend/i],
    ["revoked", /withdrawn/i],
    ["accepted", /already been accepted/i],
  ] as const)("shows status-specific copy for a %s invitation (#906)", async (status, copy) => {
    previewMock.mockResolvedValue({ org_login: "acme", status });

    renderPage();

    expect(await screen.findByText(copy)).toBeInTheDocument();
    expect(screen.queryByText(/no longer valid/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /accept invitation/i })).not.toBeInTheDocument();
  });

  it("shows who is signed in and lets them switch accounts, returning to this invite afterwards (#1012)", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) return Promise.resolve(jsonResponse({ id: 1, email: "user@example.com", name: null, is_workspace_admin: false }));
      if (url.endsWith("/auth/logout")) return Promise.resolve(new Response(null, { status: 204 }));
      return Promise.reject(new Error(`Unexpected fetch: ${url}`));
    });
    renderPage();

    expect(await screen.findByText("user@example.com")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Use another account" }));

    expect(push).toHaveBeenCalledWith("/login?next=%2Finvite%2Fabc123");
    await waitFor(() => expect(localStorage.getItem(TOKEN_KEY)).toBeNull());
  });

  it("shows the masked invited address and warns when the signed-in account isn't it", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending", email: "j***@acme.com" });
    renderPage();

    expect(await screen.findByText("j***@acme.com")).toBeInTheDocument();
    expect(screen.getByText(/invitation for/i)).toBeInTheDocument();
    expect(await screen.findByText(/isn.t for the account you.re signed in with/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Use another account" })).toBeInTheDocument();
  });

  it("shows the masked invited address without a warning when it matches the signed-in account", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending", email: "u***@example.com" });
    renderPage();

    expect(await screen.findByText("u***@example.com")).toBeInTheDocument();
    expect(await screen.findByText("user@example.com")).toBeInTheDocument();
    expect(screen.queryByText(/isn.t for the account you.re signed in with/i)).not.toBeInTheDocument();
  });

  it("sends a signed-out visitor with an already-accepted invitation to sign in, and a signed-in one to the app (#906)", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "accepted" });
    renderPage();
    expect(await screen.findByRole("link", { name: "Open Clevis" })).toHaveAttribute("href", "/");
    cleanup();

    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((input: RequestInfo | URL) => {
      if (String(input).endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
      return Promise.reject(new Error(`Unexpected fetch: ${String(input)}`));
    });
    renderPage();
    expect(await screen.findByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login");
  });

  it("owns a main landmark, including for an invalid invitation (public routes render outside the shell)", async () => {
    previewMock.mockRejectedValue(new Error("Invitation not found"));

    renderPage();

    expect(await screen.findByText("Invitation not found")).toBeInTheDocument();
    expect(screen.getByRole("main")).toBeInTheDocument();
  });

  it("shows a resend-verification button when accept fails because the email isn't verified", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockRejectedValue(unverifiedError());

    renderPage();

    const acceptButton = await screen.findByRole("button", { name: /accept invitation/i });
    fireEvent.click(acceptButton);

    const resendButton = await screen.findByRole("button", { name: /resend verification email/i });
    resendVerificationMock.mockResolvedValue({ ok: true, already_verified: false });
    fireEvent.click(resendButton);

    await waitFor(() => expect(resendVerificationMock).toHaveBeenCalled());
    await screen.findByText(/verification email sent/i);
  });

  it("shows an error message when resending the verification email fails", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockRejectedValue(unverifiedError());

    renderPage();

    const acceptButton = await screen.findByRole("button", { name: /accept invitation/i });
    fireEvent.click(acceptButton);

    const resendButton = await screen.findByRole("button", { name: /resend verification email/i });
    resendVerificationMock.mockRejectedValue(new Error("network error"));
    fireEvent.click(resendButton);

    await waitFor(() => expect(resendVerificationMock).toHaveBeenCalled());
    await screen.findByText(/couldn.t resend the verification email/i);
  });

  it("does not offer resend for an account mismatch whose message happens to contain 'verify' (#1236)", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockRejectedValue(new Error("This invitation was sent to d***@acme.com, but you are signed in as verify@corp.example."));

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /accept invitation/i }));
    await screen.findByText(/signed in as verify@corp\.example/);
    expect(screen.queryByRole("button", { name: /resend verification email/i })).not.toBeInTheDocument();
  });

  it("shows the server's reason when resend is refused (e.g. no SMTP configured)", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockRejectedValue(unverifiedError());

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /accept invitation/i }));
    const resendButton = await screen.findByRole("button", { name: /resend verification email/i });
    resendVerificationMock.mockRejectedValue(new Error("Email isn't configured on this server"));
    fireEvent.click(resendButton);

    await screen.findByText(/email isn.t configured on this server/i);
  });

  it("does not show a resend button for an unrelated accept failure", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockRejectedValue(new Error("Invitation has expired"));

    renderPage();

    const acceptButton = await screen.findByRole("button", { name: /accept invitation/i });
    fireEvent.click(acceptButton);

    await screen.findByText(/invitation has expired/i);
    expect(screen.queryByRole("button", { name: /resend verification email/i })).not.toBeInTheDocument();
  });

  it("redirects home after a successful accept", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockResolvedValue({ org_login: "acme", role: "member" });

    renderPage();

    const acceptButton = await screen.findByRole("button", { name: /accept invitation/i });
    fireEvent.click(acceptButton);

    await screen.findByText(/joined acme/i);
    await waitFor(() => expect(push).toHaveBeenCalledWith("/"));
  });

  it("switches the active scope to the joined org, replacing the one the user had (#1169)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "user" }));
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockResolvedValue({ org_login: "acme", role: "member" });

    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /accept invitation/i }));

    await waitFor(() => expect(push).toHaveBeenCalledWith("/"));
    expect(JSON.parse(localStorage.getItem("active_scope")!)).toEqual({ kind: "org", login: "acme" });
  });

  it("keeps the current scope when accepting fails", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "user" }));
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockRejectedValue(new Error("nope"));

    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /accept invitation/i }));

    await screen.findByText("nope");
    expect(JSON.parse(localStorage.getItem("active_scope")!)).toEqual({ kind: "personal", login: "user" });
  });

  it("invalidates the cached org memberships on accept so the new org shows up immediately (#591)", async () => {
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockResolvedValue({ org_login: "acme", role: "member" });

    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /accept invitation/i }));

    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["my-orgs"] }));
    invalidate.mockRestore();
  });

  it("drops only the accepted org from the pending-invite banner state", async () => {
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    acceptMock.mockResolvedValue({ org_login: "acme", role: "member" });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <AuthProvider>
          <PendingProbe />
          <InviteAcceptPage />
        </AuthProvider>
      </QueryClientProvider>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "seed" }));
    await waitFor(() => expect(screen.getByTestId("pending-orgs")).toHaveTextContent("acme,globex"));

    fireEvent.click(await screen.findByRole("button", { name: /accept invitation/i }));

    await waitFor(() => expect(screen.getByTestId("pending-orgs")).toHaveTextContent(/^globex$/));
  });
});

describe("InviteAcceptPage decline (#2138)", () => {
  beforeEach(() => {
    localStorage.clear();
    previewMock.mockReset();
    declineMock.mockReset();
    previewMock.mockResolvedValue({ org_login: "acme", status: "pending" });
    localStorage.setItem(TOKEN_KEY, makeJwt());
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonResponse({ id: 1, email: "user@example.com", name: null, is_workspace_admin: false }))),
    );
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("asks first, then says the invitation was declined", async () => {
    declineMock.mockResolvedValue(undefined);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Decline" }));
    expect(declineMock).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Decline invitation" }));
    expect(await screen.findByText(/You declined the invitation to join acme/)).toBeInTheDocument();
    expect(declineMock).toHaveBeenCalledWith("abc123");
    expect(screen.queryByRole("button", { name: /accept invitation/i })).not.toBeInTheDocument();
  });

  it("shows why declining failed", async () => {
    declineMock.mockRejectedValue(new Error("Invitation is no longer pending"));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Decline" }));
    fireEvent.click(await screen.findByRole("button", { name: "Decline invitation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Invitation is no longer pending");
  });

  it("offers to resend the verification email when declining needs a verified address", async () => {
    declineMock.mockRejectedValue(Object.assign(new Error("Verify your email first"), { code: "email_unverified" }));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Decline" }));
    fireEvent.click(await screen.findByRole("button", { name: "Decline invitation" }));
    expect(await screen.findByRole("button", { name: "Resend verification email" })).toBeInTheDocument();
  });
});
