// A URL the API hands back for the browser to navigate or post to must be plain http(s): anything else
// (javascript:, data:, a relative path) is refused rather than followed.
export function isHttpUrl(value: unknown): value is string {
  if (typeof value !== "string") return false
  try {
    const { protocol } = new URL(value)
    return protocol === "https:" || protocol === "http:"
  } catch {
    return false
  }
}
