"use client"

/** "Human activity only": leaves pushes by bot accounts (Dependabot, Renovate, GitHub Actions) out of a heatmap, so a
 * repository that only receives automated pushes does not look busy. */
export function HumanOnlyToggle({
  checked,
  onChange,
  id,
}: {
  checked: boolean
  onChange: (checked: boolean) => void
  id: string
}) {
  return (
    <label htmlFor={id} className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer">
      <input id={id} type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} />
      Human activity only
    </label>
  )
}
