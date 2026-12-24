import type { JobOut } from "@/lib/api/types"

/** "retry 2 of 5, next attempt 14:02" for a requeued job, "gave up after 5 retries" for a failed one, else null.
 * A job that has not failed yet (retry_count 0) has nothing to say. */
export function jobAttemptLabel(job: Pick<JobOut, "status" | "retry_count" | "max_retries" | "next_attempt_at">): string | null {
  const done = job.retry_count ?? 0
  if (done <= 0) return null
  const max = job.max_retries ?? done
  if (job.status === "failed") {
    // The worker bumps retry_count past the cap when it gives up, so show at most the retries that really ran.
    const ran = Math.min(done, max)
    return `gave up after ${ran} ${ran === 1 ? "retry" : "retries"}`
  }
  if (job.status !== "queued") return `retry ${Math.min(done, max)} of ${max}`
  const at = job.next_attempt_at ? new Date(job.next_attempt_at) : null
  const when = at && !Number.isNaN(at.getTime()) ? `, next attempt ${at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : ""
  return `retry ${Math.min(done, max)} of ${max}${when}`
}
