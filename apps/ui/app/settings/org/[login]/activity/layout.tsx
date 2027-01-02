import type { Metadata } from "next"

export async function generateMetadata({ params }: { params: Promise<{ login: string }> }): Promise<Metadata> {
  const { login } = await params
  return { title: `Org activity · ${login} · clevis` }
}

export default function Layout({ children }: { children: React.ReactNode }) {
  return <>{children}</>
}
