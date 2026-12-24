import { useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/client"

export const ME_QUERY_KEY = ["auth", "me"] as const

export function useMe(options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: ME_QUERY_KEY,
    queryFn: () => api.auth.me(),
    enabled: options?.enabled,
    retry: options?.retry,
    staleTime: 60_000,
  })
}