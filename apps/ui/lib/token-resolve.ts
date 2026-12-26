// Any non-empty login can be looked up: GitHub org logins can be a single character, so a
// length floor (> 2) would leave short orgs permanently without their data.
export const hasOrgLogin = (org: string): boolean => org.trim().length > 0
