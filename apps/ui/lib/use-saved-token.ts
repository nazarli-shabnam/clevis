import { useQuery } from "@tanstack/react-query"

import { api } from "@/lib/api/client"
import { useAuth } from "@/lib/auth-context"

/** Whether a token is saved in Settings for `owner`. Only the fact: the secret never comes to the browser, the API
 * uses it itself when a request carries none. Saved tokens are workspace-admin only, so anyone else gets false. */
export function useSavedToken(owner: string): boolean {
  const { user } = useAuth()
  const { data } = useQuery({
    queryKey: ["tokens"],
    queryFn: () => api.tokens.list(),
    enabled: !!user?.is_workspace_admin,
    retry: false,
  })
  const org = owner.trim().toLowerCase()
  return !!org && (data ?? []).some((t) => t.org.toLowerCase() === org)
}
