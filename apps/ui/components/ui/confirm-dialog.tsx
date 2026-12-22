"use client"

import { useId, useState } from "react"
import { AlertDialog as AlertDialogPrimitive } from "@base-ui/react/alert-dialog"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"

interface ConfirmDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: string
  description: string
  confirmLabel?: string
  cancelLabel?: string
  onConfirm: () => void
  /** Disables both buttons and shows a busy confirm label while a mutation is in flight.
   * The caller is responsible for calling onOpenChange(false) once it settles. */
  pending?: boolean
  variant?: "destructive" | "default"
  /** For an action that cannot be undone: the exact text (an email, a token name) the person must type before the
   * confirm button works. Never satisfied by an empty box, compared without regard to case and surrounding spaces. */
  typeToConfirm?: string
}

// A real, accessible (focus-trapped, Escape-to-cancel) confirmation modal -- replaces the
// bespoke "click again within N seconds to confirm" pattern that used to be duplicated
// inline in cache-panel.tsx and settings/page.tsx.
export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  onConfirm,
  pending = false,
  variant = "destructive",
  typeToConfirm,
}: ConfirmDialogProps) {
  return (
    <AlertDialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <AlertDialogPrimitive.Portal>
        <AlertDialogPrimitive.Backdrop className="fixed inset-0 z-50 bg-black/40 transition-opacity duration-150 ease-(--ease-out) data-ending-style:opacity-0 data-starting-style:opacity-0" />
        <AlertDialogPrimitive.Popup className="fixed top-1/2 left-1/2 z-50 w-[calc(100%-2rem)] max-w-sm -translate-x-1/2 -translate-y-1/2 rounded-lg border border-border bg-popover bg-clip-padding p-5 text-popover-foreground shadow-lg transition-[transform,opacity] duration-150 ease-(--ease-out) data-ending-style:scale-95 data-ending-style:opacity-0 data-starting-style:scale-95 data-starting-style:opacity-0">
          <AlertDialogPrimitive.Title className="font-heading text-base font-medium text-foreground">
            {title}
          </AlertDialogPrimitive.Title>
          <AlertDialogPrimitive.Description className="mt-1.5 text-sm text-muted-foreground">
            {description}
          </AlertDialogPrimitive.Description>
          <ConfirmActions
            confirmLabel={confirmLabel}
            cancelLabel={cancelLabel}
            onConfirm={onConfirm}
            pending={pending}
            variant={variant}
            typeToConfirm={typeToConfirm}
          />
        </AlertDialogPrimitive.Popup>
      </AlertDialogPrimitive.Portal>
    </AlertDialogPrimitive.Root>
  )
}

// Its own component so the typed text lives inside the popup and is gone each time the dialog closes.
function ConfirmActions({
  confirmLabel,
  cancelLabel,
  onConfirm,
  pending,
  variant,
  typeToConfirm,
}: Required<Pick<ConfirmDialogProps, "confirmLabel" | "cancelLabel" | "onConfirm" | "pending" | "variant">> &
  Pick<ConfirmDialogProps, "typeToConfirm">) {
  const [typed, setTyped] = useState("")
  const inputId = useId()
  const expected = typeToConfirm?.trim().toLowerCase() ?? ""
  const confirmed = typeToConfirm === undefined || (expected !== "" && typed.trim().toLowerCase() === expected)
  return (
    <>
      {typeToConfirm !== undefined && (
        <div className="mt-3">
          <label htmlFor={inputId} className="text-xs font-medium block mb-1.5">
            Type <span className="font-mono">{typeToConfirm}</span> to confirm
          </label>
          <Input id={inputId} autoComplete="off" value={typed} onChange={(e) => setTyped(e.target.value)} />
        </div>
      )}
      <div className="mt-4 flex justify-end gap-2">
        <AlertDialogPrimitive.Close render={<Button variant="outline" size="sm" disabled={pending} />}>
          {cancelLabel}
        </AlertDialogPrimitive.Close>
        <Button variant={variant} size="sm" disabled={pending || !confirmed} onClick={onConfirm}>
          {pending ? "Working…" : confirmLabel}
        </Button>
      </div>
    </>
  )
}
