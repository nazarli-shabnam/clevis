import { ME_QUERY_KEY } from "@/hooks/use-me"
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const orgsMineMock = vi.fn();
const leaveOrgMock = vi.fn();
const installationsListMock = vi.fn();
const installationsListForOrgMock = vi.fn();
const installationsRemoveMock = vi.fn();
const tokensListMock = vi.fn();
const tokensUpsertMock = vi.fn();
const tokensDeleteMock = vi.fn();
const configGetAllMock = vi.fn();
const patchMeMock = vi.fn();
const revokeSessionsMock = vi.fn();
const revokeOthersMock = vi.fn();
const sessionsMock = vi.fn();
const configUpdateMock = vi.fn();
const githubAppStatusMock = vi.fn();
const routerReplace = vi.fn();
const meMock = vi.fn();
let searchParams = new URLSearchParams();

// AuthProvider calls the real global `fetch` for /auth/me; unmocked, each failure waits a real
// 2s before retrying, making `waitFor` timing-dependent. Stub it to resolve immediately.
const fetchMock = vi.fn();
const requestPasswordSetupMock = vi.fn();
const setupRequiredMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: routerReplace }),
  useSearchParams: () => searchParams,
}));

vi.mock("@/lib/api/client", () => ({
  api: {
    orgs: { mine: (...args: unknown[]) => orgsMineMock(...args) },
    orgMemberships: { leave: (...args: unknown[]) => leaveOrgMock(...args) },
    installations: {
      list: (...args: unknown[]) => installationsListMock(...args),
      listForOrg: (...args: unknown[]) => installationsListForOrgMock(...args),
      remove: (...args: unknown[]) => installationsRemoveMock(...args),
      pending: vi.fn().mockResolvedValue([]),
    },
    tokens: {
      list: (...args: unknown[]) => tokensListMock(...args),
      upsert: (...args: unknown[]) => tokensUpsertMock(...args),
      delete: (...args: unknown[]) => tokensDeleteMock(...args),
    },
    githubApp: { status: (...args: unknown[]) => githubAppStatusMock(...args) },
    adminUsers: { list: () => Promise.resolve([]) },
    diagnostics: { get: () => Promise.resolve([]) },
    instanceStatus: { get: () => Promise.resolve({ checked_at: 1, rows: [], recent_failures: [] }) },
    config: {
      getAll: (...args: unknown[]) => configGetAllMock(...args),
      update: (...args: unknown[]) => configUpdateMock(...args),
    },
    auth: {
      setupRequired: () => setupRequiredMock(),
      patchMe: (...args: unknown[]) => patchMeMock(...args),
      revokeSessions: (...args: unknown[]) => revokeSessionsMock(...args),
      revokeOtherSessions: (...args: unknown[]) => revokeOthersMock(...args),
      sessions: (...args: unknown[]) => sessionsMock(...args),
      activity: () => Promise.resolve([]),
      mfaStatus: () => Promise.resolve({ enabled: false, recovery_codes_remaining: 0 }),
      me: (...args: unknown[]) => meMock(...args),
      linkGithub: vi.fn(),
      requestPasswordSetup: (...args: unknown[]) => requestPasswordSetupMock(...args),
    },
  },
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

import { AuthProvider } from "@/lib/auth-context";
import { settingsCommands } from "@/lib/settings-palette";
import SettingsPage from "@/app/settings/page";

const TOKEN_KEY = "clevis:token";

function b64url(value: object): string {
  return btoa(JSON.stringify(value))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function makeAdminJwt(): string {
  const header = b64url({ alg: "none", typ: "JWT" });
  const payload = b64url({
    sub: "1",
    email: "admin@example.com",
    name: "Admin",
    is_workspace_admin: true,
    exp: Math.floor(Date.now() / 1000) + 3600,
  });
  return `${header}.${payload}.`;
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <SettingsPage />
      </AuthProvider>
    </QueryClientProvider>,
  );
}

// Timing and retention settings sit behind each group's "Show advanced" fold (#2048); open them all.
async function showAdvanced() {
  for (const button of await screen.findAllByRole("button", { name: /^Show advanced/ })) fireEvent.click(button);
}

describe("SettingsPage", () => {
  beforeEach(() => {
    setupRequiredMock.mockReset().mockResolvedValue({});
    orgsMineMock.mockReset();
    installationsListMock.mockReset();
    installationsListForOrgMock.mockReset();
    installationsRemoveMock.mockReset();
    tokensListMock.mockReset();
    tokensUpsertMock.mockReset();
    tokensDeleteMock.mockReset();
    configGetAllMock.mockReset();
    patchMeMock.mockReset();
    revokeSessionsMock.mockReset();
    revokeOthersMock.mockReset();
    sessionsMock.mockReset();
    sessionsMock.mockResolvedValue([]);
    meMock.mockReset();
    meMock.mockResolvedValue({ id: 1, email: "admin@example.com", name: "Admin", github_login: null });
    configUpdateMock.mockReset();
    githubAppStatusMock.mockReset();
    githubAppStatusMock.mockResolvedValue({
      source: "none", configured: false, app_id: null, slug: null, permissions: {}, read_only_permissions: {}, events: [],
    });
    routerReplace.mockClear();
    searchParams = new URLSearchParams();
    localStorage.clear();
    localStorage.setItem(TOKEN_KEY, makeAdminJwt());
    fetchMock.mockReset();
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ id: 1, email: "admin@example.com", name: "Admin", is_workspace_admin: true }),
        { status: 200 },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("renders the profile section and surfaces a retry when a section errors, and shows instance config for admins", async () => {
    orgsMineMock.mockRejectedValue(new Error("Failed to load organizations."));
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();
    await showAdvanced();

    expect(screen.getByRole("button", { name: "Save profile" })).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText("Failed to load organizations.")).toBeInTheDocument();
    });
    // Two cards read the same failed "my-orgs" query, so each surfaces its own retry.
    expect(screen.getAllByRole("button", { name: "Retry" }).length).toBeGreaterThanOrEqual(1);

    await waitFor(() => {
      expect(screen.getByText("Instance configuration", { selector: "span.section-label" })).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Save Worker Poll Interval" })).toBeInTheDocument();
    // There is no owner role; the API gates the config on the workspace admin (#2046).
    expect(screen.getByText("Workspace admins only.")).toBeInTheDocument();
    expect(screen.queryByText(/instance owner/i)).not.toBeInTheDocument();
  });

  it("keeps an unsaved display-name edit when the session user is re-set with the same name (#1233)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({});
    // The slow first /auth/me check lands after the person has started typing and replaces the user object.
    const meGate = deferred<Response>();
    fetchMock.mockReturnValue(meGate.promise);

    renderPage();

    const nameInput = await screen.findByPlaceholderText("Your name");
    fireEvent.change(nameInput, { target: { value: "Typed but unsaved" } });
    await act(async () => {
      meGate.resolve(
        new Response(JSON.stringify({ id: 1, email: "admin@example.com", name: "Admin", is_workspace_admin: true }), {
          status: 200,
        }),
      );
    });

    expect(screen.getByPlaceholderText("Your name")).toHaveValue("Typed but unsaved");
  });

  it("hides the saved tokens section from a non-admin, who would only see a permanent 403 (#660)", async () => {
    // A member: confirmed by /auth/me and by the stored JWT.
    const payload = b64url({ sub: "2", email: "member@example.com", name: "Member", is_workspace_admin: false, exp: Math.floor(Date.now() / 1000) + 3600 });
    localStorage.setItem(TOKEN_KEY, `${b64url({ alg: "none", typ: "JWT" })}.${payload}.`);
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ id: 2, email: "member@example.com", name: "Member", is_workspace_admin: false }), { status: 200 }),
    );
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockRejectedValue(new Error("Workspace admin access required"));

    renderPage();

    await screen.findByRole("button", { name: "Save profile" });
    expect(screen.queryByText("Personal access tokens (legacy)")).not.toBeInTheDocument();
    expect(screen.queryByText("Workspace admin access required")).not.toBeInTheDocument();
    expect(tokensListMock).not.toHaveBeenCalled();
    expect(screen.queryByText("Instance configuration")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Instance configuration" })).not.toBeInTheDocument();
  });

  it("shows the password and email forms to an account with a password, and a note instead to a GitHub-only one (#1163)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({});
    const me = (extra: object) =>
      new Response(JSON.stringify({ id: 1, email: "admin@example.com", name: "Admin", is_workspace_admin: true, ...extra }), { status: 200 });

    fetchMock.mockResolvedValue(me({ has_password: true }));
    renderPage();
    expect(await screen.findByRole("button", { name: "Change password" })).toBeInTheDocument();
    expect(screen.queryByText(/managed there/)).not.toBeInTheDocument();
    cleanup();

    fetchMock.mockResolvedValue(me({ has_password: false }));
    renderPage();
    expect(await screen.findByText(/You sign in with GitHub\. Add a password/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Email me a link to set a password" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Change password" })).not.toBeInTheDocument();
  });

  it("emails a GitHub-only account a link to set its first password, or shows why it could not (#1403)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({});
    fetchMock.mockImplementation(() =>
      Promise.resolve(new Response(JSON.stringify({ id: 1, email: "admin@example.com", name: "Admin", is_workspace_admin: true, has_password: false }), { status: 200 })),
    );
    requestPasswordSetupMock.mockResolvedValueOnce({ ok: true });

    renderPage();
    await screen.findByText(/You sign in with GitHub\. Add a password/);
    fireEvent.click(screen.getByRole("button", { name: "Email me a link to set a password" }));
    expect(await screen.findByText(/Check your email for the link/)).toBeInTheDocument();
    cleanup();

    requestPasswordSetupMock.mockRejectedValueOnce(new Error("Email is not configured"));
    renderPage();
    await screen.findByText(/You sign in with GitHub\. Add a password/);
    fireEvent.click(screen.getByRole("button", { name: "Email me a link to set a password" }));
    expect(await screen.findByText("Email is not configured")).toBeInTheDocument();
  });

  it("lets a plain member open the roster from their org row ('View members'), admins get 'Manage members' (#663)", async () => {
    orgsMineMock.mockResolvedValue([
      { org_login: "acme", role: "admin" },
      { org_login: "widgets", role: "member" },
    ]);
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    expect(await screen.findByRole("link", { name: "Manage members" })).toHaveAttribute("href", "/settings/org/acme/members");
    expect(screen.getByRole("link", { name: "View members" })).toHaveAttribute("href", "/settings/org/widgets/members");
  });

  it("offers Leave only on invite-sourced memberships, asks first, then leaves and refreshes (#1006)", async () => {
    orgsMineMock
      .mockResolvedValueOnce([
        { org_login: "acme", role: "admin", source: "github" },
        { org_login: "widgets", role: "member", source: "invite" },
      ])
      .mockResolvedValue([{ org_login: "acme", role: "admin", source: "github" }]);
    leaveOrgMock.mockResolvedValue(undefined);
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    const leaveButtons = await screen.findAllByRole("button", { name: "Leave" });
    expect(leaveButtons).toHaveLength(1); // not on the GitHub-sourced org
    fireEvent.click(leaveButtons[0]);
    expect(leaveOrgMock).not.toHaveBeenCalled();
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Leave" }));

    await waitFor(() => expect(leaveOrgMock).toHaveBeenCalledWith("widgets"));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Leave" })).not.toBeInTheDocument());
  });

  it("shows a saving spinner then a saved confirmation when the profile is updated", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    const patchGate = deferred<{ id: number; email: string; name: string | null; is_workspace_admin: boolean }>();
    patchMeMock.mockReturnValue(patchGate.promise);

    renderPage();

    const nameInput = screen.getByPlaceholderText("Your name");
    fireEvent.change(nameInput, { target: { value: "New Name" } });
    fireEvent.click(screen.getByRole("button", { name: "Save profile" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Saving…/ })).toBeInTheDocument();
    });

    await act(async () => {
      patchGate.resolve({ id: 1, email: "admin@example.com", name: "New Name", is_workspace_admin: true });
      await patchGate.promise;
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Saved/ })).toBeInTheDocument();
    });
  });

  it("shows a saving spinner on the instance config field being saved", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    const updateGate = deferred<Record<string, string>>();
    configUpdateMock.mockReturnValue(updateGate.promise);

    renderPage();
    await showAdvanced();

    await waitFor(() => {
      expect(screen.getByText("Instance configuration", { selector: "span.section-label" })).toBeInTheDocument();
    });

    fireEvent.change(await screen.findByLabelText("Worker Poll Interval"), { target: { value: "7" } });
    const saveButton = screen.getByRole("button", { name: "Save Worker Poll Interval" });
    fireEvent.click(saveButton);

    await waitFor(() => {
      expect(saveButton).toBeDisabled();
    });

    await act(async () => {
      updateGate.resolve({ worker_poll_seconds: "5", registration_enabled: "true" });
      await updateGate.promise;
    });
  });

  it("names each config Save button, disables it until the value differs, and confirms a save (#1235)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    configUpdateMock.mockResolvedValueOnce({ worker_poll_seconds: "9", registration_enabled: "true" });

    renderPage();
    await showAdvanced();

    const input = await screen.findByLabelText("Worker Poll Interval");
    const save = screen.getByRole("button", { name: "Save Worker Poll Interval" });
    expect(save).toBeDisabled(); // value equals what the server holds

    fireEvent.change(input, { target: { value: "9" } });
    expect(save).toBeEnabled();
    fireEvent.click(save);

    expect(await screen.findByText("Saved")).toBeInTheDocument();
    expect(save).toBeDisabled();
    fireEvent.change(input, { target: { value: "10" } });
    expect(screen.queryByText("Saved")).not.toBeInTheDocument();

    // A failure is announced and tied to the field.
    configUpdateMock.mockRejectedValueOnce(new Error("Must be between 1 and 30"));
    fireEvent.click(screen.getByRole("button", { name: "Save Worker Poll Interval" }));
    const alert = await screen.findByText("Must be between 1 and 30");
    expect(alert).toHaveAttribute("role", "alert");
    expect(input.getAttribute("aria-describedby")!.split(" ")).toContain(alert.id);
  });

  it("shows every setting's default and resets an edited one to it without saving (#2047)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "9", registration_enabled: "false" });

    renderPage();
    await showAdvanced();

    const input = await screen.findByLabelText("Worker Poll Interval");
    expect(screen.getByText(/Default: 5\./)).toBeInTheDocument();
    // A switch announces its state, and a click flips it; the stored value is untouched until Save.
    const registration = screen.getByLabelText("Self-Registration");
    expect(registration).toHaveAttribute("aria-checked", "false");
    fireEvent.click(registration);
    expect(registration).toHaveAttribute("aria-checked", "true");
    expect(configUpdateMock).not.toHaveBeenCalled();

    // Reset only appears when the value differs from the default, and fills the form without saving.
    const reset = screen.getByRole("button", { name: "Reset Worker Poll Interval to its default" });
    fireEvent.click(reset);
    expect((input as HTMLInputElement).value).toBe("5");
    expect(screen.queryByRole("button", { name: "Reset Worker Poll Interval to its default" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save Worker Poll Interval" })).toBeEnabled();
    expect(configUpdateMock).not.toHaveBeenCalled();
  });

  describe("instance configuration filter and advanced fold (#2048)", () => {
    function arrange() {
      orgsMineMock.mockResolvedValue([]);
      installationsListMock.mockResolvedValue([]);
      tokensListMock.mockResolvedValue([]);
      configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
      renderPage();
    }

    it("keeps timing and retention settings behind a Show advanced fold, closed by default", async () => {
      arrange();
      expect(await screen.findByLabelText("Self-Registration")).toBeInTheDocument();
      expect(screen.queryByLabelText("Worker Poll Interval")).not.toBeInTheDocument();
      const toggles = screen.getAllByRole("button", { name: /^Show advanced/ });
      expect(toggles.length).toBeGreaterThan(0);
      expect(toggles[0]).toHaveAttribute("aria-expanded", "false");
    });

    it("opens the fold and shows the field on demand", async () => {
      arrange();
      await showAdvanced();
      expect(await screen.findByLabelText("Worker Poll Interval")).toBeInTheDocument();
      expect(screen.getAllByRole("button", { name: /^Hide advanced/ })[0]).toHaveAttribute("aria-expanded", "true");
    });

    it("filters by label, key or description, reveals matching advanced fields, and reports the count", async () => {
      arrange();
      const box = await screen.findByLabelText("Filter settings");
      fireEvent.change(box, { target: { value: "retention" } });

      expect(await screen.findByLabelText("Keep Finished Jobs (days)")).toBeInTheDocument();
      expect(screen.queryByLabelText("Self-Registration")).not.toBeInTheDocument();
      expect(screen.getByText(/settings? match\./)).toBeInTheDocument();

      fireEvent.change(box, { target: { value: "zzz-no-such-setting" } });
      expect(screen.getByText("No settings match.")).toBeInTheDocument();
    });

    it("never hides a field with an unsaved edit, and keeps the edit when the filter changes", async () => {
      arrange();
      await showAdvanced();
      const input = await screen.findByLabelText("Worker Poll Interval");
      fireEvent.change(input, { target: { value: "9" } });

      const box = screen.getByLabelText("Filter settings");
      fireEvent.change(box, { target: { value: "registration" } });
      expect(screen.queryByLabelText("Worker Poll Interval")).not.toBeInTheDocument();
      fireEvent.change(box, { target: { value: "" } });

      expect((await screen.findByLabelText("Worker Poll Interval")) as HTMLInputElement).toHaveValue(9);
      // The edited field's group fold cannot be closed while the edit is unsaved.
      expect(document.querySelector('[aria-controls="cfg-advanced-sync"]')).toBeDisabled();
    });
  });

  describe("instance configuration Save all and Discard (#2049)", () => {
    function arrange() {
      orgsMineMock.mockResolvedValue([]);
      installationsListMock.mockResolvedValue([]);
      tokensListMock.mockResolvedValue([]);
      configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true", stale_scan_days: "7" });
      renderPage();
    }

    it("shows a bar counting unsaved edits, and none before anything is edited", async () => {
      arrange();
      const stale = await screen.findByLabelText("Stale Scan After (days)");
      expect(screen.queryByRole("button", { name: "Save all" })).not.toBeInTheDocument();
      fireEvent.change(stale, { target: { value: "10" } });
      fireEvent.click(screen.getByLabelText("Self-Registration"));
      expect(screen.getByText("2 unsaved changes")).toBeInTheDocument();
    });

    it("saves every edited field, and keeps a rejected one with its message", async () => {
      arrange();
      configUpdateMock.mockImplementation(async (key: string, value: string) => {
        if (key === "stale_scan_days") throw new Error("Rejected by the server");
        return { worker_poll_seconds: "5", registration_enabled: value, stale_scan_days: "7" };
      });
      const stale = await screen.findByLabelText("Stale Scan After (days)");
      fireEvent.change(stale, { target: { value: "10" } });
      fireEvent.click(screen.getByLabelText("Self-Registration"));

      fireEvent.click(screen.getByRole("button", { name: "Save all" }));

      expect(await screen.findByText("Rejected by the server")).toBeInTheDocument();
      expect(configUpdateMock).toHaveBeenCalledWith("registration_enabled", "false");
      expect(configUpdateMock).toHaveBeenCalledWith("stale_scan_days", "10");
      // Only the rejected edit remains unsaved.
      expect(await screen.findByText(/1 unsaved change/)).toBeInTheDocument();
      expect(screen.getByText(/1 saved, 1 could not be saved/)).toBeInTheDocument();
    });

    it("does not send a value the form already refuses, and counts it as not saved", async () => {
      arrange();
      const stale = await screen.findByLabelText("Stale Scan After (days)");
      fireEvent.change(stale, { target: { value: "9999" } });
      fireEvent.click(screen.getByRole("button", { name: "Save all" }));
      expect(await screen.findByText(/0 saved, 1 could not be saved/)).toBeInTheDocument();
      expect(configUpdateMock).not.toHaveBeenCalled();
    });

    it("Discard restores the server values and removes the bar", async () => {
      arrange();
      const stale = (await screen.findByLabelText("Stale Scan After (days)")) as HTMLInputElement;
      fireEvent.change(stale, { target: { value: "10" } });
      fireEvent.click(screen.getByRole("button", { name: "Discard" }));
      expect(stale.value).toBe("7");
      expect(screen.queryByRole("button", { name: "Save all" })).not.toBeInTheDocument();
      expect(configUpdateMock).not.toHaveBeenCalled();
    });
  });

  it("links straight to each org settings section for every org the caller administers (#2050)", async () => {
    orgsMineMock.mockResolvedValue([
      { org_login: "acme", role: "admin", source: "github" },
      { org_login: "globex", role: "member", source: "github" },
    ]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    const scanning = await screen.findByRole("link", { name: "Scanning for acme" });
    expect(scanning).toHaveAttribute("href", "/settings/org/acme/settings#scanning");
    expect(screen.getByRole("link", { name: "Notifications and digest for acme" })).toHaveAttribute(
      "href",
      "/settings/org/acme/settings#notifications",
    );
    // A plain member has nothing to change there, so no shortcut for that org.
    expect(screen.queryByRole("link", { name: "Scanning for globex" })).not.toBeInTheDocument();
  });

  describe("instance configuration form (#1282)", () => {
    function arrange(config: Record<string, string> = { worker_poll_seconds: "5", registration_enabled: "true" }) {
      orgsMineMock.mockResolvedValue([]);
      installationsListMock.mockResolvedValue([]);
      tokensListMock.mockResolvedValue([]);
      configGetAllMock.mockResolvedValue(config);
      renderPage();
    }

    it("groups the fields under headings", async () => {
      arrange();
      await showAdvanced();

      await screen.findByLabelText("Worker Poll Interval");
      const headings = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
      expect(headings).toEqual(["Access and scoring", "Alert SLAs", "Schedules", "Automation", "Background sync", "Retention"]);
      const retention = screen.getByRole("region", { name: "Retention" });
      expect(within(retention).getByLabelText("Keep Finished Jobs (days)")).toBeInTheDocument();
      expect(within(retention).queryByLabelText("Worker Poll Interval")).not.toBeInTheDocument();
    });

    it("marks an edited field as an unsaved change until it is saved or put back", async () => {
      arrange();
      await showAdvanced();
      const input = await screen.findByLabelText("Worker Poll Interval");
      expect(screen.queryByText("Unsaved change")).not.toBeInTheDocument();

      fireEvent.change(input, { target: { value: "9" } });
      expect(screen.getByText("Unsaved change")).toBeInTheDocument();

      fireEvent.change(input, { target: { value: "5" } });
      expect(screen.queryByText("Unsaved change")).not.toBeInTheDocument();
    });

    it("keeps a Saved note on each row that was saved, not just the last one", async () => {
      arrange({ worker_poll_seconds: "5", registration_enabled: "true", pr_nudge_stale_days: "3" });
      await showAdvanced();
      configUpdateMock
        .mockResolvedValueOnce({ worker_poll_seconds: "9", registration_enabled: "true", pr_nudge_stale_days: "3" })
        .mockResolvedValueOnce({ worker_poll_seconds: "9", registration_enabled: "true", pr_nudge_stale_days: "7" });

      fireEvent.change(await screen.findByLabelText("Worker Poll Interval"), { target: { value: "9" } });
      fireEvent.click(screen.getByRole("button", { name: "Save Worker Poll Interval" }));
      await waitFor(() => expect(screen.getAllByText("Saved")).toHaveLength(1));
      fireEvent.change(screen.getByLabelText("Stale-PR Threshold"), { target: { value: "7" } });
      fireEvent.click(screen.getByRole("button", { name: "Save Stale-PR Threshold" }));

      await waitFor(() => expect(screen.getAllByText("Saved")).toHaveLength(2));
    });

    it.each([
      ["retention_jobs_days", "Keep Finished Jobs (days)", "7", /0 \(keep forever\) or 8 to 3650/],
      ["retention_webhook_deliveries_days", "Keep Webhook Deliveries (days)", "29", /0 \(keep forever\) or 30 to 3650/],
      ["retention_repo_events_days", "Keep Activity Events (days)", "99", /0 \(keep forever\) or 100 to 3650/],
      ["worker_poll_seconds", "Worker Poll Interval", "31", /Use 1 to 30/],
      ["gap_heal_poll_seconds", "Activity Gap-Heal Interval", "59", /Use 60 to 3600/],
      ["automation_poll_seconds", "Scheduled Automation Check Interval", "299", /Use 300 to 86400/],
      ["pr_nudge_stale_days", "Stale-PR Threshold", "400", /Use 1 to 365/],
    ])("refuses a %s value the server would silently change", async (_key, label, value, message) => {
      arrange({ worker_poll_seconds: "5", registration_enabled: "true" });
      await showAdvanced();
      const input = await screen.findByLabelText(label);

      fireEvent.change(input, { target: { value } });

      expect(screen.getByText(message, { selector: "p.text-destructive" })).toBeInTheDocument();
      expect(input).toHaveAttribute("aria-invalid", "true");
      expect(screen.getByRole("button", { name: `Save ${label}` })).toBeDisabled();
      expect(configUpdateMock).not.toHaveBeenCalled();
    });

    it("accepts 0 (keep forever) and the minimum for a retention window, and shows the allowed range", async () => {
      arrange();
      await showAdvanced();
      configUpdateMock.mockResolvedValue({ retention_jobs_days: "0" });
      const input = await screen.findByLabelText("Keep Finished Jobs (days)");
      expect(screen.getByText(/Allowed: 0 \(keep forever\) or 8 to 3650\./)).toBeInTheDocument();

      fireEvent.change(input, { target: { value: "8" } });
      expect(screen.getByRole("button", { name: "Save Keep Finished Jobs (days)" })).toBeEnabled();
      fireEvent.change(input, { target: { value: "0" } });
      expect(screen.getByRole("button", { name: "Save Keep Finished Jobs (days)" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "Save Keep Finished Jobs (days)" }));

      await waitFor(() => expect(configUpdateMock).toHaveBeenCalledWith("retention_jobs_days", "0"));
    });

    it("asks for a whole number when the field is empty or not an integer", async () => {
      arrange();
      await showAdvanced();
      const input = await screen.findByLabelText("Worker Poll Interval");

      fireEvent.change(input, { target: { value: "" } });
      expect(screen.getByText("Enter a whole number.")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Save Worker Poll Interval" })).toBeDisabled();
    });

    it("ties the field's description, with its allowed range, to the input for screen readers", async () => {
      arrange();
      await showAdvanced();
      const input = await screen.findByLabelText("Keep Finished Jobs (days)");

      const descId = input.getAttribute("aria-describedby")!.split(" ").pop()!;
      expect(document.getElementById(descId)).toHaveTextContent(/Allowed: 0 \(keep forever\) or 8 to 3650/);
    });

    it("does not complain about a number field nobody has touched that the server has never stored", async () => {
      arrange(); // gap_heal_poll_seconds is not in the stored config, so it shows the server's default (#2047)
      await showAdvanced();
      const input = await screen.findByLabelText("Activity Gap-Heal Interval");

      expect(input).toHaveValue(900);
      expect(input).not.toHaveAttribute("aria-invalid");
      expect(screen.queryByText("Enter a whole number.")).not.toBeInTheDocument();
      expect(screen.queryByText("Unsaved change")).not.toBeInTheDocument();
      // Nothing to reset: the shown value already is the default. Save stays available to pin it.
      expect(screen.queryByRole("button", { name: "Reset Activity Gap-Heal Interval to its default" })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Save Activity Gap-Heal Interval" })).toBeEnabled();
    });
  });

  it("has an anchor on the page for every Settings entry the command palette offers (#2055)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    tokensListMock.mockResolvedValue([]);
    renderPage();
    await screen.findByLabelText("Self-Registration");
    for (const cmd of settingsCommands({ isWorkspaceAdmin: true, org: null })) {
      expect(document.getElementById(String(cmd.href).split("#")[1]), String(cmd.href)).not.toBeNull();
    }
  });

  describe("section navigation (#1283)", () => {
    function arrange(admin: boolean) {
      orgsMineMock.mockResolvedValue([]);
      installationsListMock.mockResolvedValue([]);
      configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
      tokensListMock.mockResolvedValue([]);
      if (!admin) {
        const payload = b64url({ sub: "2", email: "member@example.com", name: "Member", is_workspace_admin: false, exp: Math.floor(Date.now() / 1000) + 3600 });
        localStorage.setItem(TOKEN_KEY, `${b64url({ alg: "none", typ: "JWT" })}.${payload}.`);
        fetchMock.mockResolvedValue(
          new Response(JSON.stringify({ id: 2, email: "member@example.com", name: "Member", is_workspace_admin: false }), { status: 200 }),
        );
      }
      renderPage();
    }

    const navLinks = () => within(screen.getByRole("navigation", { name: "Settings sections" })).getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")]);

    it("links to every section of an admin's page, each anchor present", async () => {
      arrange(true);
      await showAdvanced();

      await screen.findByLabelText("Worker Poll Interval");
      expect(navLinks()).toEqual([
        ["Profile", "#profile"],
        ["Password and email", "#password-email"],
        ["Sessions", "#sessions"],
        ["Appearance", "#appearance"],
        ["Delete account", "#delete-account"],
        ["Organizations", "#organizations"],
        ["Connected accounts", "#connected"],
        ["GitHub App", "#github-app"],
        ["System status", "#system-status"],
        ["Users", "#users"],
        ["Saved tokens", "#tokens"],
        ["Instance configuration", "#instance"],
        ["Diagnostics", "#diagnostics"],
      ]);
      // The nav is grouped by audience (#2051).
      const nav = screen.getByRole("navigation", { name: "Settings sections" });
      expect(within(nav).getByRole("group", { name: "You" })).toBeInTheDocument();
      expect(within(nav).getByRole("group", { name: "Your organizations" })).toBeInTheDocument();
      expect(within(nav).getByRole("group", { name: "Instance (admin only)" })).toBeInTheDocument();
      for (const [, href] of navLinks()) expect(document.getElementById(String(href).slice(1))).not.toBeNull();
      expect(document.getElementById("instance")).toContainElement(screen.getByLabelText("Worker Poll Interval"));
    });

    it("leaves out the admin-only sections, links and anchors for anyone else", async () => {
      arrange(false);

      await screen.findByRole("button", { name: "Save profile" });
      const names = navLinks().map(([name]) => name);
      expect(names).toEqual(["Profile", "Password and email", "Sessions", "Appearance", "Delete account", "Organizations", "Connected accounts"]);
      // No admin heading for someone who has none of those sections.
      const nav = screen.getByRole("navigation", { name: "Settings sections" });
      expect(within(nav).queryByRole("group", { name: "Instance (admin only)" })).not.toBeInTheDocument();
      for (const id of ["github-app", "tokens", "instance"]) expect(document.getElementById(id)).toBeNull();
    });

    describe("deep links", () => {
      const originalScroll = Element.prototype.scrollIntoView
      let scrollIntoView: ReturnType<typeof vi.fn>
      beforeEach(() => {
        scrollIntoView = vi.fn()
        Element.prototype.scrollIntoView = scrollIntoView as unknown as typeof Element.prototype.scrollIntoView
      })
      afterEach(() => {
        Element.prototype.scrollIntoView = originalScroll
        window.location.hash = ""
      })

      it("scrolls to the section named in the address once the page is up", async () => {
        window.location.hash = "#sessions"
        arrange(true)

        await screen.findByRole("button", { name: "Save profile" })
        expect(scrollIntoView).toHaveBeenCalled()
        expect(scrollIntoView.mock.contexts[0]).toBe(document.getElementById("sessions"))
      })

      it("ignores a malformed or unknown fragment instead of crashing", async () => {
        for (const hash of ["#%E0%A4%A", "#%", "#nope"]) {
          window.location.hash = hash
          arrange(true)
          await screen.findByRole("button", { name: "Save profile" })
          cleanup()
        }
        expect(scrollIntoView).not.toHaveBeenCalled()
      })

      it("keeps the section in view while the page grows, until the person scrolls", async () => {
        let resize: () => void = () => {}
        const observed: unknown[] = []
        vi.stubGlobal(
          "ResizeObserver",
          class {
            constructor(cb: () => void) {
              resize = cb
            }
            observe(el: unknown) {
              observed.push(el)
            }
            disconnect() {}
          },
        )
        window.location.hash = "#sessions"
        arrange(true)
        await screen.findByRole("button", { name: "Save profile" })
        expect(observed.length).toBeGreaterThan(0)
        expect(observed.every((el) => el === document.body)).toBe(true)

        const before = scrollIntoView.mock.calls.length
        resize() // a card above finished loading and grew
        expect(scrollIntoView.mock.calls.length).toBe(before + 1)

        fireEvent.wheel(window) // the person takes over: stop following
        resize()
        expect(scrollIntoView.mock.calls.length).toBe(before + 1)
        vi.unstubAllGlobals()
      })
    })
  });

  it("saves a chosen leadership-digest cadence", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({
      worker_poll_seconds: "5",
      registration_enabled: "true",
      digest_cadence: "off",
    });
    configUpdateMock.mockResolvedValue({ digest_cadence: "weekly" });

    renderPage();

    const cadence = await screen.findByLabelText("Leadership Digest");
    fireEvent.change(cadence, { target: { value: "weekly" } });

    const row = cadence.closest("div")!.parentElement!;
    fireEvent.click(within(row).getByRole("button", { name: /^Save / }));

    await waitFor(() => expect(configUpdateMock).toHaveBeenCalledWith("digest_cadence", "weekly"));
  });

  it("keeps the saved value shown from the PUT response, not a cached pre-save config (#1081)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    // GET keeps answering with the old map (as the within-staleTime cache would); only PUT knows the new one.
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true", digest_cadence: "off" });
    configUpdateMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true", digest_cadence: "weekly" });

    renderPage();

    const cadence = (await screen.findByLabelText("Leadership Digest")) as HTMLSelectElement;
    fireEvent.change(cadence, { target: { value: "weekly" } });
    const row = cadence.closest("div")!.parentElement!;
    fireEvent.click(within(row).getByRole("button", { name: /^Save / }));

    await waitFor(() => expect(configUpdateMock).toHaveBeenCalledWith("digest_cadence", "weekly"));
    await waitFor(() => expect(within(row).queryByRole("button", { name: "Saving..." })).not.toBeInTheDocument());
    expect(cadence.value).toBe("weekly");
    expect(configGetAllMock).toHaveBeenCalledTimes(1);
  });

  it("saves the visible cadence value even when it was never in the server config", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    // digest_cadence absent from read_all() -> select shows "Off" but has no state entry.
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    configUpdateMock.mockResolvedValue({ digest_cadence: "off" });

    renderPage();

    const cadence = await screen.findByLabelText("Leadership Digest");
    const row = cadence.closest("div")!.parentElement!;
    fireEvent.click(within(row).getByRole("button", { name: /^Save / }));

    // Must send "off", not "" (which _ENUM_KEYS would 422).
    await waitFor(() => expect(configUpdateMock).toHaveBeenCalledWith("digest_cadence", "off"));
  });

  it("renders a persisted non-default cadence and associates the label with the select", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({
      worker_poll_seconds: "5",
      registration_enabled: "true",
      digest_cadence: "monthly",
    });

    renderPage();

    // Label is tied to the control (htmlFor/id), so getByLabelText resolves it.
    const cadence = (await screen.findByLabelText("Leadership Digest")) as HTMLSelectElement;
    expect(cadence.tagName).toBe("SELECT");
    expect(cadence.value).toBe("monthly");
    expect(screen.getByDisplayValue("Monthly")).toBe(cadence);
  });

  it("renders no config fields when the config fails to load, and shows the real values after Retry", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock
      .mockRejectedValueOnce(new Error("config unavailable"))
      .mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "false" });

    renderPage();

    expect(await screen.findByText("config unavailable")).toBeInTheDocument();
    // No invented "Enabled" default to look at, and nothing for Save to overwrite the server with.
    expect(screen.queryByLabelText("Self-Registration")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save Worker Poll Interval" })).not.toBeInTheDocument();
    expect(configUpdateMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    const registration = await screen.findByLabelText("Self-Registration");
    expect(registration).toHaveAttribute("role", "switch");
    expect(registration).toHaveAttribute("aria-checked", "false");
  });

  it("shows and saves the documented default for boolean keys that were never persisted", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    // Both booleans are absent from the (successfully loaded) config.
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5" });
    configUpdateMock.mockResolvedValue({});

    renderPage();

    const registration = await screen.findByLabelText("Self-Registration");
    const hygiene = screen.getByLabelText("Score Hygiene Checks (default)");
    expect(registration).toHaveAttribute("aria-checked", "true");
    expect(hygiene).toHaveAttribute("aria-checked", "false");

    fireEvent.click(within(registration.closest("div")!.parentElement!).getByRole("button", { name: /^Save / }));
    // Must send the visible value, not "" (which the API rejects for a boolean key).
    await waitFor(() => expect(configUpdateMock).toHaveBeenCalledWith("registration_enabled", "true"));

    fireEvent.click(within(hygiene.closest("div")!.parentElement!).getByRole("button", { name: /^Save / }));
    await waitFor(() => expect(configUpdateMock).toHaveBeenCalledWith("score_hygiene_checks", "false"));
  });

  it("shows a success banner and strips the query param when landing with ?installed=1", async () => {
    searchParams = new URLSearchParams({ installed: "1" });
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("GitHub App installation connected.")).toBeInTheDocument();
    });
    expect(routerReplace).toHaveBeenCalledWith("/settings");
  });

  it("refreshes the org list as well as the profile after a GitHub account is linked (#1690)", async () => {
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    try {
      searchParams = new URLSearchParams({ github: "linked" });
      orgsMineMock.mockResolvedValue([]);
      installationsListMock.mockResolvedValue([]);
      tokensListMock.mockResolvedValue([]);
      configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
      renderPage();
      expect(await screen.findByText("GitHub account linked.")).toBeInTheDocument();
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ME_QUERY_KEY });
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["my-orgs"] });
    } finally {
      invalidate.mockRestore();
    }
  });

  it("reports the outcome of linking a GitHub account once and strips it from the URL (#1007)", async () => {
    searchParams = new URLSearchParams({ github: "linked" });
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    renderPage();
    expect(await screen.findByText("GitHub account linked.")).toBeInTheDocument();
    expect(routerReplace).toHaveBeenCalledWith("/settings");
    cleanup();

    routerReplace.mockClear();
    searchParams = new URLSearchParams({ github_link_error: "taken" });
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("already linked to another Clevis account");
    expect(routerReplace).toHaveBeenCalledWith("/settings");
    cleanup();

    searchParams = new URLSearchParams({ github_link_error: "something-new" });
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Linking your GitHub account failed");
  });

  it("asks in a dialog before revoking all sessions, can be cancelled with Escape, then calls the endpoint (#2054)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    revokeSessionsMock.mockResolvedValue({ ok: true });

    renderPage();

    const revokeButton = await screen.findByRole("button", { name: /sign out of all devices/i });
    revokeButton.focus();
    fireEvent.click(revokeButton);
    expect(revokeSessionsMock).not.toHaveBeenCalled();
    expect(await screen.findByText("Sign out of all devices?")).toBeInTheDocument();

    // Escape cancels without calling the endpoint, and focus goes back to the button that opened it.
    fireEvent.keyDown(screen.getByRole("alertdialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByText("Sign out of all devices?")).not.toBeInTheDocument());
    expect(revokeSessionsMock).not.toHaveBeenCalled();
    await waitFor(() => expect(revokeButton).toHaveFocus());

    fireEvent.click(revokeButton);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out everywhere" }));

    await waitFor(() => expect(revokeSessionsMock).toHaveBeenCalledTimes(1));
    // logout() clears the token, which removes the authenticated Settings page entirely.
    await waitFor(() => expect(localStorage.getItem(TOKEN_KEY)).toBeNull());
  });

  it("signs out other devices after a second click and keeps this one signed in with the fresh token (#1603)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    revokeOthersMock.mockResolvedValue({
      access_token: "fresh.token.value",
      user: { id: 1, email: "owner@example.com", name: null, is_workspace_admin: true },
      pending_invitations: [],
      signed_out: 2,
    });

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Sign out of all other devices" }));
    expect(revokeOthersMock).not.toHaveBeenCalled(); // asks first
    fireEvent.click(await screen.findByRole("button", { name: /click again to confirm/i }));

    await waitFor(() => expect(revokeOthersMock).toHaveBeenCalledTimes(1));
    expect(await screen.findByText("Signed out 2 other devices.")).toBeInTheDocument();
    expect(localStorage.getItem(TOKEN_KEY)).toBe("fresh.token.value"); // still signed in, on the new token
    expect(revokeSessionsMock).not.toHaveBeenCalled();
  });

  it("says the other sessions were not revoked when the request fails, and stays signed in (#1603)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    revokeOthersMock.mockRejectedValue(new Error("Server unavailable"));

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Sign out of all other devices" }));
    fireEvent.click(await screen.findByRole("button", { name: /click again to confirm/i }));

    expect(await screen.findByText(/Could not confirm that your other sessions were revoked/)).toBeInTheDocument();
    expect(localStorage.getItem(TOKEN_KEY)).not.toBeNull();
  });

  it("shows progress, then the none-recorded wording, and a generic retry hint for a non-Error failure (#1603)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    let finish: (v: unknown) => void = () => {};
    revokeOthersMock.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Sign out of all other devices" }));
    fireEvent.click(await screen.findByRole("button", { name: /click again to confirm/i }));
    expect(await screen.findByRole("button", { name: /signing out/i })).toBeDisabled();
    finish({ access_token: "fresh.token.value", user: { id: 1, email: "owner@example.com", name: null, is_workspace_admin: true }, pending_invitations: [], signed_out: 0 });
    expect(await screen.findByText(/No other recorded device was signed in/)).toBeInTheDocument();

    revokeOthersMock.mockRejectedValueOnce("nope");
    fireEvent.click(screen.getByRole("button", { name: "Sign out of all other devices" }));
    fireEvent.click(await screen.findByRole("button", { name: /click again to confirm/i }));
    expect(await screen.findByText(/Please try again\./)).toBeInTheDocument();
  });

  it("shows an unconfigured message instead of the install button when the App slug isn't set", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/GitHub App integration isn.t set up on this instance yet/i)).toBeInTheDocument();
    });
    expect(screen.queryByRole("button", { name: /install github app/i })).not.toBeInTheDocument();
  });

  it("explains a rejected App instead of offering to install it", async () => {
    setupRequiredMock.mockResolvedValue({ github_app_configured: true, github_app_slug: null, github_app_rejected: true });
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    expect(await screen.findByText(/GitHub no longer accepts this instance/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /install github app/i })).not.toBeInTheDocument();
  });

  it("shows an empty state when nothing is connected", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/No accounts connected yet/i)).toBeInTheDocument();
    });
  });

  it("shows a member their organization's connection, read-only (#2287)", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-01-02T00:00:00Z", permissions_synced_at: "2026-09-01T00:00:00Z", blocked_features: [] },
    ]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    // list_org_installations needs only `member`, so the org's connection is read here too (#2287).
    await waitFor(() => expect(installationsListForOrgMock).toHaveBeenCalledWith("acme"));
    expect(await screen.findByText(/Managed by the organization's admins/)).toBeInTheDocument();
    expect(screen.queryByText(/No accounts connected yet/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Disconnect acme" })).not.toBeInTheDocument();
  });

  it("still lets an org admin disconnect the organization's connection", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-01-02T00:00:00Z", permissions_synced_at: "2026-09-01T00:00:00Z", blocked_features: [] },
    ]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    expect(await screen.findByRole("button", { name: "Disconnect acme" })).toBeInTheDocument();
  });

  it("shows a permission-drift notice for a connected account that's missing scopes", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockResolvedValue([
      {
        id: 2,
        account_login: "acme",
        account_type: "Organization",
        installation_id: 42,
        created_at: "2026-01-02T00:00:00Z",
        permissions_synced_at: "2026-09-01T00:00:00Z",
        blocked_features: [
          { feature: "stale_pr_nudges", label: "Stale pull-request nudges", missing: { pull_requests: "write" } },
        ],
      },
    ]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/needs extra GitHub access/i)).toBeInTheDocument();
      expect(screen.getByText("Stale pull-request nudges")).toBeInTheDocument();
    });
  });

  it("relabels the install button once an account is already connected", async () => {
    vi.stubEnv("NEXT_PUBLIC_GITHUB_APP_SLUG", "clevis");
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "shabnam", account_type: "User", installation_id: 7, created_at: "2026-01-01T00:00:00Z" },
    ]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    expect(await screen.findByRole("button", { name: /install on another account or org/i })).toBeInTheDocument();
    vi.unstubAllEnvs();
  });

  it("lists both personal and admin-org installations, and disconnects one after a confirm click", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "shabnam", account_type: "User", installation_id: 7, created_at: "2026-01-01T00:00:00Z" },
    ]);
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-01-02T00:00:00Z" },
    ]);
    installationsRemoveMock.mockResolvedValue(undefined);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    // "acme" also appears in the membership card, which resolves earlier; wait on the two
    // Disconnect buttons so the org-scoped installation row has settled.
    await waitFor(() => {
      expect(screen.getAllByRole("button", { name: /disconnect/i })).toHaveLength(2);
    });
    expect(installationsListForOrgMock).toHaveBeenCalledWith("acme");

    const disconnectButtons = screen.getAllByRole("button", { name: /disconnect/i });
    // Each button names its account, so a screen reader can tell them apart.
    expect(disconnectButtons.map((b) => b.getAttribute("aria-label"))).toEqual(["Disconnect shabnam", "Disconnect acme"]);

    fireEvent.click(disconnectButtons[0]);
    expect(installationsRemoveMock).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).getByText(/shabnam/)).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: /^disconnect$/i }));

    await waitFor(() => {
      expect(installationsRemoveMock).toHaveBeenCalledWith({ scope: "me" }, 7);
    });
  });

  it("disconnects an org-scoped installation with the org scope, not the personal one", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-01-02T00:00:00Z" },
    ]);
    installationsRemoveMock.mockResolvedValue(undefined);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    const disconnectButton = await screen.findByRole("button", { name: /disconnect/i });
    fireEvent.click(disconnectButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^disconnect$/i }));

    await waitFor(() => {
      expect(installationsRemoveMock).toHaveBeenCalledWith({ scope: "org", orgLogin: "acme" }, 42);
    });
  });


  it("retries all three connected-accounts queries when Retry is clicked", async () => {
    orgsMineMock.mockRejectedValue(new Error("boom"));
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("Failed to load connected accounts.")).toBeInTheDocument();
    });

    orgsMineMock.mockClear();
    installationsListMock.mockClear();
    const retryButtons = screen.getAllByRole("button", { name: "Retry" });
    fireEvent.click(retryButtons[retryButtons.length - 1]);

    await waitFor(() => {
      expect(orgsMineMock).toHaveBeenCalled();
      expect(installationsListMock).toHaveBeenCalled();
    });
  });

  it("shows a spinner on the row being disconnected while the request is in flight", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "shabnam", account_type: "User", installation_id: 7, created_at: "2026-01-01T00:00:00Z" },
    ]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    const removeGate = deferred<void>();
    installationsRemoveMock.mockReturnValue(removeGate.promise);

    renderPage();

    const disconnectButton = await screen.findByRole("button", { name: /disconnect/i });
    fireEvent.click(disconnectButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^disconnect$/i }));

    await waitFor(() => {
      expect(installationsRemoveMock).toHaveBeenCalled();
    });
    // Row button reverts to "Disconnect" while the dialog shows the busy state.
    expect(screen.queryByRole("button", { name: "Disconnect shabnam" })).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: /working/i })).toBeDisabled();

    await act(async () => {
      removeGate.resolve();
      await removeGate.promise;
    });
  });

  it("shows an error message and lets the user try again when disconnect fails", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "shabnam", account_type: "User", installation_id: 7, created_at: "2026-01-01T00:00:00Z" },
    ]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    installationsRemoveMock.mockRejectedValue(new Error("GitHub API unreachable"));

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /disconnect/i }));
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^disconnect$/i }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent("GitHub API unreachable");
    });
    // Row is still there and retryable; the dialog closed on error rather than sticking open.
    expect(screen.getByText("shabnam")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Disconnect shabnam" })).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("closes the disconnect confirm dialog without disconnecting when Cancel is clicked", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "shabnam", account_type: "User", installation_id: 7, created_at: "2026-01-01T00:00:00Z" },
    ]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /disconnect/i }));
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^cancel$/i }));

    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
    expect(installationsRemoveMock).not.toHaveBeenCalled();
    expect(screen.getByText("shabnam")).toBeInTheDocument();
  });

  it("adds a saved token via the Add token form", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    tokensUpsertMock.mockResolvedValue({ org: "acme", label: "ci", created_at: "", updated_at: "" });

    renderPage();

    await waitFor(() => expect(tokensListMock).toHaveBeenCalled());

    fireEvent.change(screen.getByPlaceholderText("Org or owner"), { target: { value: " acme " } });
    fireEvent.change(screen.getByPlaceholderText("ghp_… token"), { target: { value: " ghp_manual_token " } });
    fireEvent.change(screen.getByPlaceholderText("Label (optional)"), { target: { value: " ci " } });
    fireEvent.click(screen.getByRole("button", { name: /save token/i }));

    await waitFor(() =>
      expect(tokensUpsertMock).toHaveBeenCalledWith("acme", "ghp_manual_token", "ci"),
    );
  });

  it("shows the error and lets the user retry when saving the profile fails", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    patchMeMock
      .mockRejectedValueOnce(new Error("Name is too long"))
      .mockResolvedValue({ id: 1, email: "admin@example.com", name: "New Name", is_workspace_admin: true });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("Your name"), { target: { value: "New Name" } });
    fireEvent.click(screen.getByRole("button", { name: "Save profile" }));

    expect(await screen.findByText("Name is too long")).toBeInTheDocument();
    // No "Saved" confirmation for a failed save, and the button is usable again.
    expect(screen.queryByRole("button", { name: /Saved/ })).not.toBeInTheDocument();
    const retry = screen.getByRole("button", { name: "Save profile" });
    expect(retry).toBeEnabled();

    fireEvent.click(retry);
    expect(await screen.findByRole("button", { name: /Saved/ })).toBeInTheDocument();
    expect(screen.queryByText("Name is too long")).not.toBeInTheDocument();
  });

  it("clears a previous \"Saved\" as soon as the next profile save starts, so a failure isn't shown as saved", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    patchMeMock
      .mockResolvedValueOnce({ id: 1, email: "admin@example.com", name: "First", is_workspace_admin: true })
      .mockRejectedValueOnce(new Error("Second save failed"));

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("Your name"), { target: { value: "First" } });
    fireEvent.click(screen.getByRole("button", { name: "Save profile" }));
    expect(await screen.findByRole("button", { name: /Saved/ })).toBeInTheDocument();

    // Save again inside the 2s "Saved" window and fail.
    fireEvent.change(screen.getByPlaceholderText("Your name"), { target: { value: "Second" } });
    fireEvent.click(screen.getByRole("button", { name: /Saved/ }));

    expect(await screen.findByText("Second save failed")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Saved/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save profile" })).toBeEnabled();
  });

  it("says the sessions were not revoked, and keeps the user signed in, when sign-out-everywhere fails", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    revokeSessionsMock.mockRejectedValue(new Error("Server unavailable"));

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /sign out of all devices/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Sign out everywhere" }));

    const alert = await screen.findByText(/Your sessions were not revoked/);
    expect(alert).toHaveTextContent("Server unavailable");
    // Not logged out locally, and the button is usable again so it can be retried.
    expect(localStorage.getItem(TOKEN_KEY)).not.toBeNull();
    expect(screen.getByRole("button", { name: /sign out of all devices/i })).toBeEnabled();
  });

  it("asks for confirmation, naming the org, before deleting a saved token (#1088)", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([
      { org: "acme", label: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
    ]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    tokensDeleteMock.mockResolvedValue(undefined);

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Delete token for acme" }));
    expect(await screen.findByText(/saved token for acme is removed and cannot be recovered/i)).toBeInTheDocument();
    expect(tokensDeleteMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText(/cannot be recovered/i)).not.toBeInTheDocument());
    expect(tokensDeleteMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Delete token for acme" }));
    // Irreversible, so the org name has to be typed: an empty or wrong box leaves the button off (#2054).
    const confirmButton = await screen.findByRole("button", { name: "Delete token" });
    expect(confirmButton).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/Type acme to confirm/), { target: { value: "acm" } });
    expect(confirmButton).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/Type acme to confirm/), { target: { value: " ACME " } });
    expect(confirmButton).toBeEnabled();
    fireEvent.click(confirmButton);
    await waitFor(() => expect(tokensDeleteMock).toHaveBeenCalledWith("acme"));
  });

  it("reports a failed saved-token delete on its own row without locking the other rows", async () => {
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockResolvedValue([]);
    tokensListMock.mockResolvedValue([
      { org: "acme", label: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
      { org: "beta", label: null, created_at: "2026-01-02T00:00:00Z", updated_at: "2026-01-02T00:00:00Z" },
    ]);
    configGetAllMock.mockResolvedValue({ worker_poll_seconds: "5", registration_enabled: "true" });
    const acmeGate = deferred<void>();
    const betaGate = deferred<void>();
    tokensDeleteMock.mockImplementation((org: string) => (org === "acme" ? acmeGate.promise : betaGate.promise));

    renderPage();

    const deleteAcme = await screen.findByRole("button", { name: "Delete token for acme" });
    const deleteBeta = screen.getByRole("button", { name: "Delete token for beta" });
    fireEvent.click(deleteAcme);
    fireEvent.change(await screen.findByLabelText(/Type acme to confirm/), { target: { value: "acme" } });
    fireEvent.click(await screen.findByRole("button", { name: "Delete token" }));
    await waitFor(() => expect(deleteAcme).toBeDisabled());
    await waitFor(() => expect(screen.queryByRole("button", { name: "Delete token" })).not.toBeInTheDocument());
    fireEvent.click(deleteBeta);
    fireEvent.change(await screen.findByLabelText(/Type beta to confirm/), { target: { value: "beta" } });
    fireEvent.click(await screen.findByRole("button", { name: "Delete token" }));
    await waitFor(() => expect(deleteAcme).toBeDisabled());
    expect(deleteBeta).toBeDisabled();

    // The first delete fails after the second has started: its error must land on its own row.
    await act(async () => {
      acmeGate.reject(new Error("Token is in use"));
      await acmeGate.promise.catch(() => {});
    });

    const acmeRow = deleteAcme.closest("tr")!;
    const betaRow = deleteBeta.closest("tr")!;
    await waitFor(() => expect(within(acmeRow).getByRole("alert")).toHaveTextContent("Token is in use"));
    expect(deleteAcme).toBeEnabled();
    expect(deleteBeta).toBeDisabled();
    expect(within(betaRow).queryByRole("alert")).not.toBeInTheDocument();

    // A successful delete refreshes the list.
    const listCalls = tokensListMock.mock.calls.length;
    await act(async () => {
      betaGate.resolve();
      await betaGate.promise;
    });
    await waitFor(() => expect(tokensListMock.mock.calls.length).toBeGreaterThan(listCalls));
    await waitFor(() => expect(deleteBeta).toBeEnabled());
  });

});
