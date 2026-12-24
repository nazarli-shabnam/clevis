import { fileURLToPath } from "node:url";

/** @type {import('next').NextConfig} */
// Response headers every UI page carries even with no proxy in front: no framing (clickjacking on admin
// actions), no MIME sniffing, a trimmed Referer, and HSTS (ignored by browsers over plain HTTP, so the
// local trial is unaffected; no includeSubDomains, which would reach beyond this host).

// Where the page may load from and talk to, so injected markup cannot pull in a script from elsewhere or send the
// session token away with fetch or an image. Inline scripts stay allowed (Next's own and the theme script; a nonce
// would force every page to render per request). Built at build time, like the NEXT_PUBLIC_* values it uses.
const apiOrigin = new URL(process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8080").origin;
const githubWeb = new URL(process.env.NEXT_PUBLIC_GITHUB_WEB_BASE || "https://github.com").origin;
const dev = process.env.NODE_ENV === "development";
const contentSecurityPolicy = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  `img-src 'self' data: blob: ${apiOrigin} ${githubWeb} https://*.githubusercontent.com`,
  "font-src 'self' data:",
  `connect-src 'self' ${apiOrigin}${dev ? " ws:" : ""}`,
  "object-src 'none'",
  "base-uri 'none'",
  // The App manifest form posts to GitHub.
  `form-action 'self' ${githubWeb}`,
  "frame-ancestors 'none'",
].join("; ");
const securityHeaders = [
  { key: "X-Frame-Options", value: "DENY" },
  { key: "Content-Security-Policy", value: contentSecurityPolicy },
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  { key: "Strict-Transport-Security", value: "max-age=15552000" },
];

const nextConfig = {
  output: "standalone",
  // Pin file tracing to the monorepo root; avoids workspace-root inference issues with multiple lockfiles.
  outputFileTracingRoot: fileURLToPath(new URL("..", import.meta.url)),
  async headers() {
    return [{ source: "/:path*", headers: securityHeaders }];
  },
  experimental: {
    optimizePackageImports: ["@phosphor-icons/react"],
  },
};

export default nextConfig;
