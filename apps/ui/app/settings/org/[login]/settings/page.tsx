"use client"

import Link from "next/link"
import { useParams } from "next/navigation"
import { useEffect, useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { CaretDown, CaretRight, CircleNotch } from "@phosphor-icons/react"
import { PageHeader } from "@/components/page-header"
import { api } from "@/lib/api/client"
import { orgRoleFor } from "@/lib/members-href"
import { useOrgSectionSummaries } from "@/lib/use-org-section-summaries"
import { HygieneScoringCard } from "@/components/hygiene-scoring-card"
import { ScoringExclusionsCard } from "@/components/scoring-exclusions-card"
import { ScoringPreviewCard } from "@/components/scoring-preview-card"
import { TargetScoreCard } from "@/components/target-score-card"
import { SectionNav } from "@/components/section-nav"
import { ScheduledScansCard } from "@/components/scheduled-scans-card"
import { DigestCard } from "@/components/digest-card"
import { AutomationSchedulesCard } from "@/components/automation-schedules-card"
import { WaiverRequestsCard } from "@/components/waiver-requests-card"
import { WaiversCard } from "@/components/waivers-card"
import { ClevisMembersCard } from "@/components/clevis-members-card"
import { IngestionHealthCard } from "@/components/ingestion-health-card"
import { EvidenceExportCard } from "@/components/evidence-export-card"
import { NotificationDestinationsCard } from "@/components/notification-destinations-card"
import { BadgeSettingsCard } from "@/components/badge-settings-card"
import { ApiTokensCard } from "@/components/api-tokens-card"
import type { MyOrgMembership } from "@/lib/api/types"

// The org's configuration, grouped so a setting can be found without scrolling past unrelated ones.
// The ids are the in-page anchors (/settings/org/<login>/settings#scanning).
const SECTIONS = [
  { id: "access", label: "Members and access" },
  { id: "scanning", label: "Scanning" },
  { id: "notifications", label: "Notifications and digest" },
  { id: "automation", label: "Automation" },
  { id: "waivers", label: "Waivers" },
  { id: "health", label: "Health and evidence" },
] as const

function Section({ id, label, summary, children }: { id: string; label: string; summary?: string | null; children: React.ReactNode }) {
  const [open, setOpen] = useState(true)
  // A nav link or deep link to a section the person had collapsed opens it, so the anchor never lands on a closed card.
  useEffect(() => {
    const onHash = () => {
      if (decodeURIComponent(window.location.hash.slice(1)) === id) setOpen(true)
    }
    window.addEventListener("hashchange", onHash)
    return () => window.removeEventListener("hashchange", onHash)
  }, [id])
  const Caret = open ? CaretDown : CaretRight
  return (
    <section id={id} aria-labelledby={`${id}-heading`} className="scroll-mt-20 mb-6">
      <h2 id={`${id}-heading`} className="text-sm font-semibold text-foreground mb-2">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-controls={`${id}-body`}
          className="flex w-full items-baseline gap-2 text-left"
        >
          <Caret className="size-3 shrink-0 self-center text-muted-foreground" aria-hidden="true" />
          <span>{label}</span>
          {summary && <span className="text-xs font-normal text-muted-foreground truncate">{summary}</span>}
        </button>
      </h2>
      {/* Hidden, not unmounted: a half-edited form in a collapsed card keeps its text. */}
      <div id={`${id}-body`} hidden={!open}>
        {children}
      </div>
    </section>
  )
}

export default function OrgSettingsPage() {
  const params = useParams<{ login: string }>()
  const orgLogin = params.login

  // Every card here is org-admin only on the API. Look up the role so a plain member gets an explanation instead of
  // cards that can only 403; if the lookup itself fails, show the cards and let the API's verdict surface.
  const membershipsQuery = useQuery<MyOrgMembership[]>({ queryKey: ["my-orgs"], queryFn: () => api.orgs.mine() })
  const role = membershipsQuery.data ? orgRoleFor(membershipsQuery.data, orgLogin) : undefined
  const notAdmin = role !== undefined && role !== "admin"
  const summaries = useOrgSectionSummaries(orgLogin, role === "admin")

  return (
    <>
      <PageHeader title="Organization settings" description={`Scanning, alerts, automation and access settings for ${orgLogin}.`} />

      {membershipsQuery.isLoading ? (
        <div className="card px-4 py-6 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Checking your access…
        </div>
      ) : notAdmin ? (
        <>
        <div className="card px-4 py-4">
          <span className="section-title">Organization settings</span>
          <p className="text-xs text-muted-foreground mt-1">
            {role === "member"
              ? `Changing ${orgLogin}'s settings is limited to organization admins. You're a member, not an admin.`
              : `Changing ${orgLogin}'s settings needs an admin membership, and you don't have one for this organization.`}
          </p>
        </div>
        {role === "member" && (
            <div className="mt-4">
              <WaiverRequestsCard orgLogin={orgLogin} isAdmin={false} />
            </div>
          )}
        </>
      ) : (
        <>
          <SectionNav sections={SECTIONS} />
          <Section id="access" summary={summaries.access} label="Members and access">
            <ClevisMembersCard orgLogin={orgLogin} />
            <ApiTokensCard orgLogin={orgLogin} />
            <p className="text-xs text-muted-foreground">
              Inviting people and reviewing the GitHub roster is on the{" "}
              <Link href={`/settings/org/${encodeURIComponent(orgLogin)}/members`} className="text-primary hover:underline">
                Members page
              </Link>
              .
            </p>
          </Section>
          <Section id="scanning" summary={summaries.scanning} label="Scanning">
            <HygieneScoringCard orgLogin={orgLogin} />
            <ScoringExclusionsCard orgLogin={orgLogin} />
            <ScoringPreviewCard orgLogin={orgLogin} />
            <TargetScoreCard orgLogin={orgLogin} />
            <ScheduledScansCard orgLogin={orgLogin} />
            <BadgeSettingsCard orgLogin={orgLogin} />
          </Section>
          <Section id="notifications" summary={summaries.notifications} label="Notifications and digest">
            <DigestCard orgLogin={orgLogin} />
            <NotificationDestinationsCard orgLogin={orgLogin} />
          </Section>
          <Section id="automation" summary={summaries.automation} label="Automation">
            <AutomationSchedulesCard orgLogin={orgLogin} />
          </Section>
          <Section id="waivers" summary={summaries.waivers} label="Waivers">
            <WaiverRequestsCard orgLogin={orgLogin} isAdmin />
            <WaiversCard orgLogin={orgLogin} />
          </Section>
          <Section id="health" summary={summaries.health} label="Health and evidence">
            <IngestionHealthCard orgLogin={orgLogin} />
            <EvidenceExportCard orgLogin={orgLogin} />
          </Section>
        </>
      )}
    </>
  )
}
