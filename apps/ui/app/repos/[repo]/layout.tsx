import type { Metadata } from "next"
import { parseOwnerRepo } from "@/lib/repo-segment"

export const dynamic = "force-dynamic"

export async function generateMetadata({ params }: { params: Promise<{ repo: string }> }): Promise<Metadata> {
  const { repo } = await params
  const parsed = parseOwnerRepo(repo)
  // A malformed segment keeps the generic title; the page itself reports the bad address.
  return { title: parsed ? `${parsed.owner}/${parsed.repo} · clevis` : "Repository · clevis" }
}

export default function Layout({ children }: { children: React.ReactNode }) {
  return <>{children}</>
}
