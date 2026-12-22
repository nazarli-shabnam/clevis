import { Skeleton } from "@/components/ui/skeleton"

/** A card's loading state: rows about the height of the content that replaces them, so the page does not jump when the
 * data arrives. Announced as one "Loading" status; the pulse is off for people who ask for reduced motion. */
export function CardSkeleton({ rows = 3 }: { rows?: number }) {
  return (
    <div role="status" className="px-4 py-4 flex flex-col gap-2">
      <span className="sr-only">Loading…</span>
      {Array.from({ length: rows }, (_, i) => (
        <Skeleton key={i} className="h-9 w-full motion-reduce:animate-none" />
      ))}
    </div>
  )
}
