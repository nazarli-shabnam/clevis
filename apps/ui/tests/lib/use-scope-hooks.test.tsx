import { renderHook, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import type { ReactNode } from "react"
import { beforeEach, describe, expect, it, vi } from "vitest"

const { tokensListMock, orgsMineMock, useAuthMock, useActiveScopeMock } = vi.hoisted(() => ({
  tokensListMock: vi.fn(),
  orgsMineMock: vi.fn(),
  useAuthMock: vi.fn(),
  useActiveScopeMock: vi.fn(),
}))

vi.mock("@/lib/api/client", () => ({
  api: {
    tokens: { list: () => tokensListMock() },
    orgs: { mine: () => orgsMineMock() },
  },
}))

vi.mock("@/lib/auth-context", () => ({
  useAuth: () => useAuthMock(),
}))

vi.mock("@/lib/active-scope", () => ({
  useActiveScope: () => useActiveScopeMock(),
}))

import { usePersonalOnly } from "@/lib/use-personal-only"
import { useSavedToken } from "@/lib/use-saved-token"
import { useNonMemberOrg } from "@/lib/use-scope-membership"
import type { MyOrgMembership, SavedTokenMeta } from "@/lib/api/types"

const tokenMeta = (org: string): SavedTokenMeta => ({
  org,
  label: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
})

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } })
}

function makeWrapper(qc: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  }
}

beforeEach(() => {
  tokensListMock.mockReset()
  orgsMineMock.mockReset()
  useAuthMock.mockReset()
  useActiveScopeMock.mockReset()
  useAuthMock.mockReturnValue({ user: { is_workspace_admin: false } })
  useActiveScopeMock.mockReturnValue({ scope: null })
})

describe("useSavedToken", () => {
  it("returns false for a non-admin even when ['tokens'] has cached data", async () => {
    const qc = makeClient()
    qc.setQueryData<SavedTokenMeta[]>(["tokens"], [tokenMeta("acme")])
    useAuthMock.mockReturnValue({ user: { is_workspace_admin: true } })
    tokensListMock.mockResolvedValue([tokenMeta("acme")])

    const { result, rerender } = renderHook(({ owner }) => useSavedToken(owner), {
      wrapper: makeWrapper(qc),
      initialProps: { owner: "acme" },
    })

    await waitFor(() => expect(result.current).toBe(true))

    // Role drops to non-admin while the cached ["tokens"] entry remains in the query client.
    useAuthMock.mockReturnValue({ user: { is_workspace_admin: false } })
    rerender({ owner: "acme" })
    expect(result.current).toBe(false)
  })

  it("matches org logins case-insensitively and trims whitespace", async () => {
    const qc = makeClient()
    useAuthMock.mockReturnValue({ user: { is_workspace_admin: true } })
    tokensListMock.mockResolvedValue([tokenMeta("Acme-Org")])

    const { result, rerender } = renderHook(({ owner }) => useSavedToken(owner), {
      wrapper: makeWrapper(qc),
      initialProps: { owner: "  acme-org  " },
    })

    await waitFor(() => expect(result.current).toBe(true))

    rerender({ owner: "OTHER-ORG" })
    expect(result.current).toBe(false)

    rerender({ owner: "   " })
    expect(result.current).toBe(false)
  })

  it("returns false for a blank owner even when ['tokens'] contains an empty org entry", async () => {
    const qc = makeClient()
    useAuthMock.mockReturnValue({ user: { is_workspace_admin: true } })
    tokensListMock.mockResolvedValue([tokenMeta("")])

    const { result } = renderHook(({ owner }) => useSavedToken(owner), {
      wrapper: makeWrapper(qc),
      initialProps: { owner: "   " },
    })

    await waitFor(() => expect(qc.getQueryState(["tokens"])?.status).toBe("success"))
    expect(result.current).toBe(false)
  })
})

describe("useNonMemberOrg", () => {
  it("matches org membership logins case-insensitively", async () => {
    const qc = makeClient()
    useActiveScopeMock.mockReturnValue({ scope: { kind: "org", login: "acmecorp" } })
    orgsMineMock.mockResolvedValue([{ org_login: "AcmeCorp", role: "member" }] satisfies MyOrgMembership[])

    const { result } = renderHook(() => useNonMemberOrg(), { wrapper: makeWrapper(qc) })

    await waitFor(() => expect(orgsMineMock).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(qc.getQueryState(["my-orgs"])?.status).toBe("success"))
    expect(result.current).toBeNull()
  })

  it("returns the active org login when the caller is not a member", async () => {
    const qc = makeClient()
    useActiveScopeMock.mockReturnValue({ scope: { kind: "org", login: "OutsiderOrg" } })
    orgsMineMock.mockResolvedValue([{ org_login: "AcmeCorp", role: "admin" }] satisfies MyOrgMembership[])

    const { result } = renderHook(() => useNonMemberOrg(), { wrapper: makeWrapper(qc) })

    await waitFor(() => expect(result.current).toBe("OutsiderOrg"))
  })

  it("returns null on a personal scope or while memberships are loading", () => {
    const qc = makeClient()
    useActiveScopeMock.mockReturnValue({ scope: { kind: "personal", login: "alice" } })
    const personal = renderHook(() => useNonMemberOrg(), { wrapper: makeWrapper(qc) })
    expect(personal.result.current).toBeNull()
    expect(orgsMineMock).not.toHaveBeenCalled()

    orgsMineMock.mockReturnValue(new Promise(() => {}))
    useActiveScopeMock.mockReturnValue({ scope: { kind: "org", login: "acme" } })
    const pending = renderHook(() => useNonMemberOrg(), { wrapper: makeWrapper(qc) })
    expect(pending.result.current).toBeNull()
  })
})

describe("usePersonalOnly", () => {
  it("is false while memberships are loading or after the request fails", async () => {
    const qcPending = makeClient()
    useActiveScopeMock.mockReturnValue({ scope: { kind: "personal", login: "alice" } })
    orgsMineMock.mockReturnValueOnce(new Promise(() => {}))

    const loading = renderHook(() => usePersonalOnly(), { wrapper: makeWrapper(qcPending) })
    expect(loading.result.current).toBe(false)

    const qcError = makeClient()
    orgsMineMock.mockRejectedValueOnce(new Error("network down"))
    const failed = renderHook(() => usePersonalOnly(), { wrapper: makeWrapper(qcError) })
    await waitFor(() => expect(qcError.getQueryState(["my-orgs"])?.status).toBe("error"))
    expect(failed.result.current).toBe(false)
  })

  it("is true only once memberships load empty on a personal scope", async () => {
    const qcEmpty = makeClient()
    useActiveScopeMock.mockReturnValue({ scope: { kind: "personal", login: "alice" } })
    orgsMineMock.mockResolvedValueOnce([])

    const empty = renderHook(() => usePersonalOnly(), { wrapper: makeWrapper(qcEmpty) })
    await waitFor(() => expect(empty.result.current).toBe(true))

    const qcMember = makeClient()
    orgsMineMock.mockResolvedValueOnce([{ org_login: "acme", role: "member" }] satisfies MyOrgMembership[])
    const member = renderHook(() => usePersonalOnly(), { wrapper: makeWrapper(qcMember) })
    await waitFor(() => expect(qcMember.getQueryState(["my-orgs"])?.status).toBe("success"))
    expect(member.result.current).toBe(false)
  })

  it("is false on an org scope even when cached memberships are empty", () => {
    const qc = makeClient()
    qc.setQueryData<MyOrgMembership[]>(["my-orgs"], [])
    useActiveScopeMock.mockReturnValue({ scope: { kind: "org", login: "acme" } })

    const { result } = renderHook(() => usePersonalOnly(), { wrapper: makeWrapper(qc) })
    expect(result.current).toBe(false)
    expect(orgsMineMock).not.toHaveBeenCalled()
  })
})
