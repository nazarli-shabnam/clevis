import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useParams: () => ({ login: "acme" }),
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

const listMock = vi.fn();
const createMock = vi.fn();
const createManyMock = vi.fn();
const regenerateMock = vi.fn();
const resendMock = vi.fn();
const revokeMock = vi.fn();
const digestMock = vi.fn();
const digest = (smtp_configured: boolean) => ({
  enabled: null,
  effective: false,
  cadence: null,
  instance_cadence: "off",
  recipients: null,
  resolved_recipients: [],
  available_recipients: [],
  smtp_configured,
});

vi.mock("@/lib/api/client", () => ({
  api: {
    invitations: {
      list: (...args: unknown[]) => listMock(...args),
      create: (...args: unknown[]) => createMock(...args),
      createMany: (...args: unknown[]) => createManyMock(...args),
      regenerate: (...args: unknown[]) => regenerateMock(...args),
      resend: (...args: unknown[]) => resendMock(...args),
      revoke: (...args: unknown[]) => revokeMock(...args),
    },
    collab: {
      members: vi.fn().mockResolvedValue({ org: "acme", members: [], two_factor_overlay_available: false }),
      outsideCollaborators: vi.fn(),
      invitations: vi.fn().mockResolvedValue({ org: "acme", invitations: [] }),
      permissionAudit: vi.fn(),
      inactiveMembers: vi.fn(),
      membership: vi.fn(),
    },
    waivers: { list: vi.fn().mockResolvedValue([]), checks: vi.fn().mockResolvedValue([]) },
    tokens: { resolve: vi.fn().mockRejectedValue(new Error("no saved token")) },
    orgs: {
      mine: vi.fn().mockResolvedValue([{ org_login: "acme", role: "admin" }]),
      digest: (...args: unknown[]) => digestMock(...args),
    },
  },
}));

import OrgMembersPage from "@/app/settings/org/[login]/members/page";

const HOUR = 60 * 60 * 1000;
const DAY = 24 * HOUR;
const inFuture = (ms: number) => new Date(Date.now() + ms).toISOString();

function invitation(id: number, email: string, status: string, expires_at: string) {
  return { id, org_id: 1, email, status, created_at: "2026-09-01T00:00:00Z", accepted_at: null, expires_at };
}

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <OrgMembersPage />
    </QueryClientProvider>,
  );
}

// Regenerate and revoke ask for confirmation first (#1596).
const confirmDialog = async (name: string) =>
  fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name }));

describe("OrgMembersPage invitations", () => {
  beforeEach(() => {
    listMock.mockReset();
    createMock.mockReset();
    createManyMock.mockReset();
    regenerateMock.mockReset();
    resendMock.mockReset();
    revokeMock.mockReset();
    digestMock.mockReset();
    digestMock.mockResolvedValue(digest(false));
  });
  afterEach(() => cleanup());

  it("shows when each invitation expires, with a warning for soon and for already expired", async () => {
    listMock.mockResolvedValue([
      // fixtures sit in the middle of their bucket so a slow run can't tip them over a boundary
      invitation(1, "week@example.com", "pending", inFuture(6 * DAY + 12 * HOUR)),
      invitation(2, "soon@example.com", "pending", inFuture(5 * HOUR + 30 * 60_000)),
      invitation(3, "late@example.com", "expired", inFuture(-3 * DAY)),
      invitation(4, "done@example.com", "accepted", inFuture(-DAY)),
      invitation(5, "stale@example.com", "pending", inFuture(-2 * HOUR)),
    ]);
    renderPage();

    const rowOf = async (email: string) => (await screen.findByText(email)).closest("tr")!;
    expect(await screen.findByRole("columnheader", { name: "Expires" })).toBeInTheDocument();

    expect(within(await rowOf("week@example.com")).getByText("in 7 days")).toBeInTheDocument();
    const soonRow = await rowOf("soon@example.com");
    const soon = within(soonRow).getByText(/in 6 hours/);
    expect(soon.closest("td")).toHaveClass("text-yellow-400");
    expect(within(soonRow).getByText("(expiring soon)")).toBeInTheDocument(); // not colour alone
    const late = within(await rowOf("late@example.com")).getByText(/^expired 3 days ago$/);
    expect(late).toHaveClass("text-destructive");
    expect(within(await rowOf("done@example.com")).getByText("—")).toBeInTheDocument();

    // A pending invitation whose time has passed must not read "pending" next to "expired",
    // nor offer to revoke it.
    const stale = await rowOf("stale@example.com");
    expect(within(stale).getByText("expired")).toBeInTheDocument();
    expect(within(stale).getByText(/^expired 2 hours ago$/)).toBeInTheDocument();
    expect(within(stale).queryByRole("button", { name: /revoke/i })).toBeNull();
    expect(within(await rowOf("week@example.com")).getByRole("button", { name: /revoke/i })).toBeInTheDocument();
  });

  it("lets the admin copy the one-time invite link after creating an invitation", async () => {
    listMock.mockResolvedValue([]);
    createMock.mockResolvedValue({
      invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
      invite_link: "https://clevis.example/invite/tok_abc",
    });
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    renderPage();

    fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), { target: { value: "new@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: /send invite/i }));

    expect(await screen.findByText("https://clevis.example/invite/tok_abc")).toBeInTheDocument();
    expect(screen.getByText(/shown only now/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Copy invitation link" }));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith("https://clevis.example/invite/tok_abc"));
    expect(await screen.findByText("Copied")).toBeInTheDocument();

    // a second invitation brings a new link and a fresh button: it must not still say "Copied"
    createMock.mockResolvedValue({
      invitation: invitation(10, "next@example.com", "pending", inFuture(7 * DAY)),
      invite_link: "https://clevis.example/invite/tok_def",
    });
    fireEvent.change(screen.getByPlaceholderText("teammate@example.com"), { target: { value: "next@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: /send invite/i }));

    expect(await screen.findByText("https://clevis.example/invite/tok_def")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy invitation link" })).toHaveTextContent(/^Copy$/);
  });

  it("regenerates a link and shows the new one for copying", async () => {
    listMock.mockResolvedValue([invitation(1, "bob@example.com", "pending", inFuture(2 * DAY))]);
    regenerateMock.mockResolvedValue({
      invitation: invitation(1, "bob@example.com", "pending", inFuture(7 * DAY)),
      invite_link: "https://clevis.example/invite/tok_new",
    });
    renderPage();

    const row = (await screen.findByText("bob@example.com")).closest("tr")!;
    fireEvent.click(within(row).getByRole("button", { name: /regenerate link/i }));
    expect(regenerateMock).not.toHaveBeenCalled();
    await confirmDialog("Regenerate");

    expect(await screen.findByText("https://clevis.example/invite/tok_new")).toBeInTheDocument();
    expect(regenerateMock).toHaveBeenCalledWith("acme", 1);
    expect(await within(row).findByText(/old one no longer works/i)).toBeInTheDocument();
  });

  it("does nothing when the regenerate confirmation is cancelled", async () => {
    listMock.mockResolvedValue([invitation(1, "bob@example.com", "pending", inFuture(2 * DAY))]);
    renderPage();

    const row = (await screen.findByText("bob@example.com")).closest("tr")!;
    fireEvent.click(within(row).getByRole("button", { name: /regenerate link/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByRole("button", { name: "Regenerate" })).toBeNull());
    expect(regenerateMock).not.toHaveBeenCalled();
  });

  it("drops a row's regenerate note once that invitation is revoked", async () => {
    listMock.mockResolvedValue([invitation(1, "bob@example.com", "pending", inFuture(2 * DAY))]);
    regenerateMock.mockResolvedValue({
      invitation: invitation(1, "bob@example.com", "pending", inFuture(7 * DAY)),
      invite_link: "https://clevis.example/invite/tok_new",
    });
    revokeMock.mockResolvedValue(invitation(1, "bob@example.com", "revoked", inFuture(7 * DAY)));
    renderPage();

    const row = (await screen.findByText("bob@example.com")).closest("tr")!;
    fireEvent.click(within(row).getByRole("button", { name: /regenerate link/i }));
    await confirmDialog("Regenerate");
    expect(await within(row).findByText(/old one no longer works/i)).toBeInTheDocument();

    fireEvent.click(within(row).getByRole("button", { name: /revoke/i }));
    await confirmDialog("Revoke");

    await waitFor(() => expect(within(row).queryByText(/old one no longer works/i)).toBeNull());
  });

  it("shows an invitation that its invitee turned down as declined (#2639)", async () => {
    listMock.mockResolvedValue([
      { ...invitation(1, "bob@example.com", "revoked", inFuture(2 * DAY)), declined: true },
      invitation(2, "eve@example.com", "revoked", inFuture(2 * DAY)),
    ]);
    renderPage();

    const row = (await screen.findByText("bob@example.com")).closest("tr")!;
    expect(within(row).getByText("declined")).toBeInTheDocument();
    expect(within(row).queryByText("revoked")).toBeNull();
    expect(within(screen.getByText("eve@example.com").closest("tr")!).getByText("revoked")).toBeInTheDocument();
  });

  it("filters invitations by expiry and revokes the selected pending ones after one confirm (#1126)", async () => {
    listMock.mockResolvedValue([
      invitation(1, "soon@example.com", "pending", inFuture(2 * DAY)),
      invitation(2, "later@example.com", "pending", inFuture(20 * DAY)),
      invitation(3, "lapsed@example.com", "pending", inFuture(-2 * DAY)),
      invitation(4, "done@example.com", "accepted", inFuture(5 * DAY)),
    ]);
    revokeMock.mockResolvedValue(invitation(1, "soon@example.com", "revoked", inFuture(2 * DAY)));
    renderPage();
    await screen.findByText("soon@example.com");
    // Only a pending invitation can be revoked, so only it is selectable.
    expect(screen.queryByLabelText("Select invitation for lapsed@example.com")).toBeNull();
    expect(screen.queryByLabelText("Select invitation for done@example.com")).toBeNull();

    fireEvent.change(screen.getByLabelText("Filter invitations by expiry"), { target: { value: "7" } });
    expect(screen.queryByText("later@example.com")).toBeNull();
    expect(screen.queryByText("lapsed@example.com")).toBeNull();

    fireEvent.click(screen.getByLabelText("Select all shown pending invitations"));
    fireEvent.click(screen.getByRole("button", { name: "Revoke selected (1)" }));
    expect(revokeMock).not.toHaveBeenCalled();
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Revoke" }));

    await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("acme", 1));
    expect(revokeMock).toHaveBeenCalledTimes(1);
  });

  it("offers regenerate and resend on an expired invitation, but not revoke", async () => {
    listMock.mockResolvedValue([invitation(2, "late@example.com", "expired", inFuture(-DAY))]);
    renderPage();

    const row = (await screen.findByText("late@example.com")).closest("tr")!;
    expect(within(row).getByRole("button", { name: /regenerate link/i })).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: /resend/i })).toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: /revoke/i })).toBeNull();
  });

  it("confirms a resend, and shows the server's reason when email is not set up", async () => {
    listMock.mockResolvedValue([
      invitation(1, "ok@example.com", "pending", inFuture(2 * DAY)),
      invitation(2, "nosmtp@example.com", "pending", inFuture(2 * DAY)),
    ]);
    resendMock.mockImplementation((_org: string, id: number) =>
      id === 1 ? Promise.resolve(invitation(1, "ok@example.com", "pending", inFuture(7 * DAY))) : Promise.reject(new Error("Email isn't set up on this instance")),
    );
    renderPage();

    const okRow = (await screen.findByText("ok@example.com")).closest("tr")!;
    const failRow = (await screen.findByText("nosmtp@example.com")).closest("tr")!;
    fireEvent.click(within(okRow).getByRole("button", { name: /resend/i }));
    fireEvent.click(within(failRow).getByRole("button", { name: /resend/i }));

    expect(await within(okRow).findByText(/email sent/i)).toBeInTheDocument();
    expect(await within(failRow).findByRole("alert")).toHaveTextContent("Email isn't set up on this instance");
  });

  it("invites several pasted addresses at once and reports each one", async () => {
    listMock.mockResolvedValue([]);
    createManyMock.mockResolvedValue({
      results: [
        {
          email: "a@example.com",
          status: "created",
          invitation: invitation(5, "a@example.com", "pending", inFuture(7 * DAY)),
          invite_link: "https://clevis.example/invite/tok_a",
        },
        { email: "b@example.com", status: "already_pending", invitation: null, invite_link: null },
        { email: "nope", status: "invalid", invitation: null, invite_link: null },
      ],
    });
    renderPage();

    fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), {
      target: { value: "a@example.com, b@example.com\nnope" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send 3 invites" }));

    await waitFor(() => expect(createManyMock).toHaveBeenCalledWith("acme", ["a@example.com", "b@example.com", "nope"], false, "member"));
    expect(createMock).not.toHaveBeenCalled();
    expect(await screen.findByText("already has a pending invitation")).toBeInTheDocument();
    expect(screen.getByText("not a valid email address")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy invitation link for a@example.com" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /copy invitation link for b@/i })).toBeNull();
  });

  it("sends the chosen role and says when an address is already a member (#1417)", async () => {
    listMock.mockResolvedValue([]);
    createManyMock.mockResolvedValue({
      results: [
        { email: "a@example.com", status: "already_member", detail: "already a member, role admin, access via GitHub", invitation: null, invite_link: null },
        { email: "b@example.com", status: "created", invitation: invitation(6, "b@example.com", "pending", inFuture(7 * DAY)), invite_link: "https://clevis.example/invite/tok_b" },
      ],
    });
    renderPage();

    fireEvent.change(await screen.findByLabelText("Role"), { target: { value: "admin" } });
    expect(screen.getByText(/Admins manage members/)).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("teammate@example.com"), { target: { value: "a@example.com, b@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Send 2 invites" }));

    await waitFor(() => expect(createManyMock).toHaveBeenCalledWith("acme", ["a@example.com", "b@example.com"], false, "admin"));
    expect(await screen.findByText(/is already a member \(already a member, role admin, access via GitHub\)/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /copy invitation link for a@/i })).toBeNull();
  });

  it("marks a pending admin invitation in the list (#1417)", async () => {
    listMock.mockResolvedValue([{ ...invitation(7, "boss@example.com", "pending", inFuture(7 * DAY)), role: "admin" }]);
    renderPage();
    expect(await screen.findByText(/as admin/)).toBeInTheDocument();
  });

  it("shows the pending label while an invitation is being sent", async () => {
    listMock.mockResolvedValue([]);
    let finish!: (value: unknown) => void;
    createMock.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    renderPage();

    fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), { target: { value: "new@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: /send invite/i }));

    expect(await screen.findByRole("button", { name: /inviting/i })).toBeDisabled();
    finish({ invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)), invite_link: "https://clevis.example/invite/tok_x" });
    expect(await screen.findByText("https://clevis.example/invite/tok_x")).toBeInTheDocument();
  });

  it("counts a repeated address once, whatever its case", async () => {
    listMock.mockResolvedValue([]);
    renderPage();

    fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), {
      target: { value: "A@example.com, a@EXAMPLE.com\nb@example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send 2 invites" }));

    await waitFor(() => expect(createManyMock).toHaveBeenCalledWith("acme", ["A@example.com", "b@example.com"], false, "member"));
  });

  it("sends one address on Enter, but with several only on Ctrl+Enter", async () => {
    listMock.mockResolvedValue([]);
    createMock.mockResolvedValue({
      invitation: invitation(9, "one@example.com", "pending", inFuture(7 * DAY)),
      invite_link: "https://clevis.example/invite/tok_one",
    });
    createManyMock.mockResolvedValue({ results: [] });
    renderPage();
    const field = await screen.findByPlaceholderText("teammate@example.com");

    fireEvent.change(field, { target: { value: "one@example.com" } });
    fireEvent.keyDown(field, { key: "a" });
    expect(createMock).not.toHaveBeenCalled();
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(createMock).toHaveBeenCalledWith("acme", "one@example.com", false, "member"));

    fireEvent.change(field, { target: { value: "a@example.com\nb@example.com" } });
    fireEvent.keyDown(field, { key: "Enter" }); // plain Enter just adds a line
    expect(createManyMock).not.toHaveBeenCalled();
    fireEvent.keyDown(field, { key: "Enter", ctrlKey: true });
    await waitFor(() => expect(createManyMock).toHaveBeenCalledWith("acme", ["a@example.com", "b@example.com"], false, "member"));
  });

  it("does not send more than 50 addresses on Ctrl+Enter", async () => {
    listMock.mockResolvedValue([]);
    renderPage();
    const field = await screen.findByPlaceholderText("teammate@example.com");

    fireEvent.change(field, { target: { value: Array.from({ length: 51 }, (_, i) => `u${i}@example.com`).join("\n") } });
    fireEvent.keyDown(field, { key: "Enter", ctrlKey: true });

    expect(createManyMock).not.toHaveBeenCalled();
  });

  it("refuses more than 50 addresses before sending, and says why", async () => {
    listMock.mockResolvedValue([]);
    const emails = (n: number) => Array.from({ length: n }, (_, i) => `u${i}@example.com`).join("\n");
    renderPage();
    const field = await screen.findByPlaceholderText("teammate@example.com");

    fireEvent.change(field, { target: { value: emails(51) } });
    expect(screen.getByText("Invite up to 50 addresses at a time (51 entered).")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Send 51 invites" })).toBeDisabled();

    fireEvent.change(field, { target: { value: emails(50) } });
    expect(screen.queryByText(/Invite up to 50 addresses/)).toBeNull();
    expect(screen.getByRole("button", { name: "Send 50 invites" })).toBeEnabled();
  });

  it("says when an address could not be invited", async () => {
    listMock.mockResolvedValue([]);
    createManyMock.mockResolvedValue({
      results: [
        { email: "a@example.com", status: "failed", invitation: null, invite_link: null },
        { email: "b@example.com", status: "already_pending", invitation: null, invite_link: null },
      ],
    });
    renderPage();

    fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), { target: { value: "a@example.com b@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Send 2 invites" }));

    expect(await screen.findByText("couldn't be invited, try again")).toBeInTheDocument();
    // Only the failed address stays in the box, ready to resubmit.
    expect(screen.getByPlaceholderText("teammate@example.com")).toHaveValue("a@example.com");
  });

  describe("links on screen that an action kills", () => {
    const LINK = "https://clevis.example/invite/tok_one";
    const rowOf = (email: string) =>
      waitFor(() => {
        const row = screen.getAllByText(email).map((el) => el.closest("tr")).find(Boolean);
        expect(row).toBeTruthy();
        return row!;
      });

    async function inviteOne() {
      listMock.mockResolvedValue([invitation(9, "one@example.com", "pending", inFuture(7 * DAY))]);
      createMock.mockResolvedValue({ invitation: invitation(9, "one@example.com", "pending", inFuture(7 * DAY)), invite_link: LINK });
      renderPage();
      fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), { target: { value: "one@example.com" } });
      fireEvent.click(screen.getByRole("button", { name: /send invite/i }));
      expect(await screen.findByText(LINK)).toBeInTheDocument();
      return rowOf("one@example.com");
    }

    async function inviteTwoInBulk() {
      listMock.mockResolvedValue([
        invitation(5, "a@example.com", "pending", inFuture(7 * DAY)),
        invitation(6, "c@example.com", "pending", inFuture(7 * DAY)),
      ]);
      createManyMock.mockResolvedValue({
        results: ["a", "c"].map((name, i) => ({
          email: `${name}@example.com`,
          status: "created",
          invitation: invitation(5 + i, `${name}@example.com`, "pending", inFuture(7 * DAY)),
          invite_link: `https://clevis.example/invite/tok_${name}`,
        })),
      });
      renderPage();
      fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), { target: { value: "a@example.com c@example.com" } });
      fireEvent.click(screen.getByRole("button", { name: "Send 2 invites" }));
      expect(await screen.findByRole("button", { name: "Copy invitation link for a@example.com" })).toBeInTheDocument();
      return rowOf("a@example.com");
    }

    it("drops the displayed link once a resend has rotated it", async () => {
      resendMock.mockResolvedValue(invitation(9, "one@example.com", "pending", inFuture(7 * DAY)));
      const row = await inviteOne();

      fireEvent.click(within(row).getByRole("button", { name: /resend/i }));

      await waitFor(() => expect(screen.queryByText(LINK)).toBeNull());
    });

    it("keeps the link when the resend is refused before rotating, drops it when the send fails after", async () => {
      const row = await inviteOne();

      resendMock.mockRejectedValueOnce(Object.assign(new Error("Email isn't set up on this instance"), { status: 409 }));
      fireEvent.click(within(row).getByRole("button", { name: /resend/i }));
      expect(await within(row).findByRole("alert")).toHaveTextContent("Email isn't set up");
      expect(screen.getByText(LINK)).toBeInTheDocument();

      resendMock.mockRejectedValueOnce(Object.assign(new Error("The email couldn't be sent."), { status: 502 }));
      fireEvent.click(within(row).getByRole("button", { name: /resend/i }));
      await waitFor(() => expect(screen.queryByText(LINK)).toBeNull());
      expect(await within(row).findByRole("alert")).toHaveTextContent("The email couldn't be sent.");
    });

    it("regenerating one invitation replaces only its own link, not the rest of a bulk result", async () => {
      regenerateMock.mockResolvedValue({
        invitation: invitation(5, "a@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_a2",
      });
      const row = await inviteTwoInBulk();

      fireEvent.click(within(row).getByRole("button", { name: /regenerate link/i }));
      await confirmDialog("Regenerate");

      expect(await screen.findByText("https://clevis.example/invite/tok_a2")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Copy invitation link for a@example.com" })).toBeNull();
      expect(screen.getByRole("button", { name: "Copy invitation link for c@example.com" })).toBeInTheDocument();
    });

    it("drops a revoked invitation's copy button from the bulk result", async () => {
      revokeMock.mockResolvedValue(invitation(5, "a@example.com", "revoked", inFuture(7 * DAY)));
      const row = await inviteTwoInBulk();

      fireEvent.click(within(row).getByRole("button", { name: /revoke/i }));
      await confirmDialog("Revoke");

      await waitFor(() => expect(screen.queryByRole("button", { name: "Copy invitation link for a@example.com" })).toBeNull());
      expect(screen.getByRole("button", { name: "Copy invitation link for c@example.com" })).toBeInTheDocument();
    });
  });

  describe("emailing the invitation on create (#953)", () => {
    const smtpOn = () => digestMock.mockResolvedValue(digest(true));
    const typeAddresses = async (text: string) =>
      fireEvent.change(await screen.findByPlaceholderText("teammate@example.com"), { target: { value: text } });

    it("offers no email option when the server has no SMTP, and sends without it", async () => {
      listMock.mockResolvedValue([]);
      createMock.mockResolvedValue({
        invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_abc",
      });
      renderPage();
      await typeAddresses("new@example.com");
      expect(screen.queryByLabelText(/Email the invitation link/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: /send invite/i }));
      await waitFor(() => expect(createMock).toHaveBeenCalledWith("acme", "new@example.com", false, "member"));
      expect(await screen.findByText(/no email is sent automatically/i)).toBeInTheDocument();
    });

    it("emails the link by default when SMTP is configured, and says so", async () => {
      smtpOn();
      listMock.mockResolvedValue([]);
      createMock.mockResolvedValue({
        invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_abc",
        email_status: "sent",
      });
      renderPage();
      await typeAddresses("new@example.com");
      expect(await screen.findByLabelText("Email the invitation link to the invitee")).toBeChecked();
      fireEvent.click(screen.getByRole("button", { name: /send invite/i }));
      await waitFor(() => expect(createMock).toHaveBeenCalledWith("acme", "new@example.com", true, "member"));
      expect(await screen.findByText(/The invitation was emailed/)).toBeInTheDocument();
      // The link is still there to copy.
      expect(screen.getByText("https://clevis.example/invite/tok_abc")).toBeInTheDocument();
    });

    it("lets the admin untick emailing and sends only the link", async () => {
      smtpOn();
      listMock.mockResolvedValue([]);
      createMock.mockResolvedValue({
        invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_abc",
      });
      renderPage();
      await typeAddresses("new@example.com");
      fireEvent.click(await screen.findByLabelText("Email the invitation link to the invitee"));
      fireEvent.click(screen.getByRole("button", { name: /send invite/i }));
      await waitFor(() => expect(createMock).toHaveBeenCalledWith("acme", "new@example.com", false, "member"));
    });

    it("tells the admin to share the link themselves when the email could not be sent", async () => {
      smtpOn();
      listMock.mockResolvedValue([]);
      createMock.mockResolvedValue({
        invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_abc",
        email_status: "failed",
      });
      renderPage();
      await typeAddresses("new@example.com");
      await screen.findByLabelText("Email the invitation link to the invitee");
      fireEvent.click(screen.getByRole("button", { name: /send invite/i }));
      expect(await screen.findByText(/couldn't be sent, so share this link yourself/)).toBeInTheDocument();
    });

    it("waits for the SMTP lookup before submitting, then falls back to copy-only if it fails (#953)", async () => {
      let resolveDigest!: (value: unknown) => void
      digestMock.mockReturnValue(new Promise((resolve) => (resolveDigest = resolve)))
      listMock.mockResolvedValue([])
      createMock.mockResolvedValue({
        invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_abc",
      })
      renderPage()
      await typeAddresses("new@example.com")
      const send = screen.getByRole("button", { name: /send invite/i })
      expect(send).toBeDisabled()
      // Enter must not slip past the disabled button either.
      fireEvent.keyDown(screen.getByPlaceholderText("teammate@example.com"), { key: "Enter" })
      expect(createMock).not.toHaveBeenCalled()

      resolveDigest(digest(true))
      await waitFor(() => expect(screen.getByRole("button", { name: /send invite/i })).toBeEnabled())
      expect(await screen.findByLabelText("Email the invitation link to the invitee")).toBeChecked()
      expect(createMock).not.toHaveBeenCalled()
    })

    it("sends copy-only when the SMTP lookup itself fails", async () => {
      digestMock.mockRejectedValue(new Error("down"))
      listMock.mockResolvedValue([])
      createMock.mockResolvedValue({
        invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_abc",
      })
      renderPage()
      await typeAddresses("new@example.com")
      await waitFor(() => expect(screen.getByRole("button", { name: /send invite/i })).toBeEnabled())
      fireEvent.click(screen.getByRole("button", { name: /send invite/i }))
      await waitFor(() => expect(createMock).toHaveBeenCalledWith("acme", "new@example.com", false, "member"))
    })

    it("explains that the hourly email limit was reached and the link must be shared by hand", async () => {
      smtpOn();
      listMock.mockResolvedValue([]);
      createMock.mockResolvedValue({
        invitation: invitation(9, "new@example.com", "pending", inFuture(7 * DAY)),
        invite_link: "https://clevis.example/invite/tok_abc",
        email_status: "limited",
      });
      renderPage();
      await typeAddresses("new@example.com");
      await screen.findByLabelText("Email the invitation link to the invitee");
      fireEvent.click(screen.getByRole("button", { name: /send invite/i }));
      expect(await screen.findByText(/reached its hourly limit on invitation emails/)).toBeInTheDocument();
      expect(screen.getByText("https://clevis.example/invite/tok_abc")).toBeInTheDocument();
    });

    it("reports delivery per address for a bulk invite", async () => {
      smtpOn();
      listMock.mockResolvedValue([]);
      createManyMock.mockResolvedValue({
        results: [
          { email: "a@example.com", status: "created", invitation: invitation(1, "a@example.com", "pending", inFuture(DAY)), invite_link: "https://clevis.example/invite/a", email_status: "sent" },
          { email: "b@example.com", status: "created", invitation: invitation(2, "b@example.com", "pending", inFuture(DAY)), invite_link: "https://clevis.example/invite/b", email_status: "failed" },
          { email: "c@example.com", status: "created", invitation: invitation(3, "c@example.com", "pending", inFuture(DAY)), invite_link: "https://clevis.example/invite/c", email_status: "limited" },
          { email: "d@example.com", status: "created", invitation: invitation(4, "d@example.com", "pending", inFuture(DAY)), invite_link: "https://clevis.example/invite/d", email_status: "unconfirmed" },
        ],
      });
      renderPage();
      await typeAddresses("a@example.com, b@example.com, c@example.com, d@example.com");
      expect(await screen.findByLabelText("Email the invitation link to the invitees")).toBeChecked();
      fireEvent.click(screen.getByRole("button", { name: /send 4 invites/i }));
      await waitFor(() =>
        expect(createManyMock).toHaveBeenCalledWith(
          "acme",
          ["a@example.com", "b@example.com", "c@example.com", "d@example.com"],
          true,
          "member",
        ),
      );
      expect(await screen.findByText(/invited · emailed/)).toBeInTheDocument();
      expect(screen.getByText(/invited · email failed, share the link/)).toBeInTheDocument();
      expect(screen.getByText(/invited · not emailed \(limit or time reached\), share the link/)).toBeInTheDocument();
      expect(screen.getByText(/invited · email may not have gone out, share the link/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Copy invitation link for b@example.com" })).toBeInTheDocument();
    });
  });

  it("constrains the invitations layout to a single 1fr column below lg so wide rows scroll inside their card (#2401)", async () => {
    const longEmail = "very.long.invitee.address.for.organization.onboarding@subdomain.example.org";
    listMock.mockResolvedValue([invitation(1, longEmail, "pending", inFuture(7 * DAY))]);
    renderPage();

    const cell = await screen.findByText(longEmail);
    const table = cell.closest("table")!;
    expect(table.parentElement).toHaveClass("overflow-x-auto");

    const inviteCard = screen.getByText("Invite a member").closest(".card")!;
    const invitationsCard = screen.getByText("Clevis workspace invitations").closest(".card")!;
    expect(inviteCard.parentElement).toBe(invitationsCard.parentElement);
    expect(invitationsCard.parentElement).toHaveClass("grid", "grid-cols-1", "lg:grid-cols-3");
  });
});
