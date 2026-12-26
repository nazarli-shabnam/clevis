# Keep the Bun version in sync with `bun-version` in .github/workflows/ci.yml.
# Pinned by digest (the tag stays for readability); Dependabot's docker ecosystem bumps both.
FROM oven/bun:1.4.5-alpine@sha256:da816670775f4c2b4e990b6b1847cf5540dcdc721a42033dd331ce7a88ba6a3b AS builder
WORKDIR /app

COPY package.json bun.lock ./
RUN bun install --frozen-lockfile

COPY . .

# NEXT_PUBLIC_* vars are baked at build time — must be passed as build args
ARG NEXT_PUBLIC_API_BASE
ARG NEXT_PUBLIC_GITHUB_APP_SLUG
ARG NEXT_PUBLIC_GITHUB_WEB_BASE=https://github.com
ENV NEXT_PUBLIC_API_BASE=$NEXT_PUBLIC_API_BASE
ENV NEXT_PUBLIC_GITHUB_APP_SLUG=$NEXT_PUBLIC_GITHUB_APP_SLUG
ENV NEXT_PUBLIC_GITHUB_WEB_BASE=$NEXT_PUBLIC_GITHUB_WEB_BASE

# next/font fetches Google Fonts here; Google occasionally answers with something the loader cannot parse (a rerun passes), so retry.
RUN bun run build || (sleep 10 && bun run build) || (sleep 30 && bun run build)

# Pinned by digest (the tag stays for readability); Dependabot's docker ecosystem bumps both.
FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS runner
WORKDIR /app
ENV NODE_ENV=production
# Bind to all interfaces so Traefik can reach the server via the Docker network --
# Next.js standalone otherwise defaults to localhost (127.0.0.1), unreachable from other containers.
ENV HOSTNAME=0.0.0.0

# The pinned base still ships a busybox with CVE-2026-124747; drop this once a newer digest carries the fix.
RUN apk add --no-cache --upgrade 'busybox>=1.38.0-r12' 'busybox-binsh>=1.38.0-r12' 'ssl_client>=1.38.0-r12'

# The server runs with plain `node`, so drop the bundled npm and the vulnerable packages it carries.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx

# outputFileTracingRoot resolves to "/" in Docker, so Next.js nests standalone output
# under app/ (server.js is at standalone/app/server.js, not standalone/server.js).
# Root-owned (COPY's default), so the server process cannot rewrite its own bundle. Next.js only writes to
# .next/cache (image optimization, fetch cache), which is the one directory handed to the node user.
COPY --from=builder /app/.next/standalone/app ./
COPY --from=builder /app/.next/static         ./.next/static
RUN mkdir -p .next/cache && chown node:node .next/cache

USER node
EXPOSE 3000
CMD ["node", "server.js"]
