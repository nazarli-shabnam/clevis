import type { Metadata } from "next"

export const metadata: Metadata = { title: "SLA burn-down · clevis" }

export default function Layout({ children }: { children: React.ReactNode }) {
  return <>{children}</>
}
