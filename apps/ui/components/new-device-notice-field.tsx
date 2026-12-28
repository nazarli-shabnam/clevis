"use client"

import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Field, FieldDescription } from "@/components/ui/field"
import { ME_QUERY_KEY, useMe } from "@/hooks/use-me"
import { api } from "@/lib/api/client"

/** Opt-out of the email sent when this account signs in from a device it has not used before. Password changes,
 * resets, signing out everywhere and linking GitHub are always announced and have no switch. */
export function NewDeviceNoticeField() {
  const queryClient = useQueryClient()
  const me = useMe({ retry: false })
  const save = useMutation({
    mutationFn: (on: boolean) => api.auth.setNewDeviceNotice(on),
    onSuccess: (saved) => {
      // Show the saved value now: a failed refetch of /auth/me must not leave the old one on screen.
      queryClient.setQueryData(ME_QUERY_KEY, (old: typeof me.data) => (old ? { ...old, notify_new_device: saved.notify_new_device } : old))
      queryClient.invalidateQueries({ queryKey: ME_QUERY_KEY })
    },
  })

  // Older servers do not send the field: show nothing rather than a switch that cannot work.
  if (me.data?.notify_new_device === undefined) return null

  return (
    <Field>
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={me.data.notify_new_device}
          disabled={save.isPending}
          onChange={(e) => save.mutate(e.target.checked)}
        />
        Email me when a new device signs in
      </label>
      <FieldDescription>
        Needs email set up on this server. Password changes and resets are always announced.
      </FieldDescription>
      {save.isError && (
        <p role="alert" className="text-xs text-destructive">
          {save.error.message}
        </p>
      )}
    </Field>
  )
}