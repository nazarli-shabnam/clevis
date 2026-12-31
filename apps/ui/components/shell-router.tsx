"use client"

import { Suspense } from "react"
import { usePathname } from "next/navigation"
import { SidebarProvider, SidebarInset, SidebarTrigger } from "@/components/ui/sidebar"
import { AppSidebar } from "@/components/app-sidebar"
import { Breadcrumb } from "@/components/breadcrumb"
import { NotificationBell } from "@/components/notification-bell"
import { CommandPalette } from "@/components/command-palette"
import { KeyboardShortcuts } from "@/components/keyboard-shortcuts"
import { EmailVerificationBanner } from "@/components/email-verification-banner"
import { RunningJobsBanner } from "@/components/running-jobs-banner"
import { AppSuspendedBanner } from "@/components/app-suspended-banner"
import { NonMemberNotice } from "@/components/non-member-notice"
import { ScopeDeepLink } from "@/components/scope-deep-link"
import { isPublicRoute } from "@/lib/public-routes"

export function ShellRouter({ children }: { children: React.ReactNode }) {
  const pathname = usePathname()

  if (isPublicRoute(pathname)) {
    return <>{children}</>
  }

  return (
    <SidebarProvider>
      <AppSidebar />
      <SidebarInset>
        <header className="flex h-10 shrink-0 items-center justify-between border-b border-border/60 px-4">
          <div className="flex min-w-0 items-center gap-3">
            <SidebarTrigger className="size-6 shrink-0 text-muted-foreground hover:text-foreground" />
            <Breadcrumb />
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <NotificationBell />
            <CommandPalette />
            <KeyboardShortcuts />
          </div>
        </header>
        {/* SidebarInset already renders the page's <main>; a second one would nest landmarks. */}
        <div className="flex-1 p-5">
          <EmailVerificationBanner />
          <RunningJobsBanner />
          {/* useSearchParams needs a Suspense boundary so static pages still prerender. */}
          <Suspense fallback={null}>
            <ScopeDeepLink />
          </Suspense>
          <NonMemberNotice />
          <AppSuspendedBanner />
          {children}
        </div>
      </SidebarInset>
    </SidebarProvider>
  )
}
