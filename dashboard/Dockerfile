# The Pulse dashboard and the reverse proxy in front of the API, as one
# container image (OPS-07). Build from the repo root:
#   docker build -t pulse-dashboard dashboard
# It serves the built dashboard and forwards /api/* to the API (see
# Caddyfile for PULSE_SITE_ADDRESS and PULSE_API_UPSTREAM).

FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
# The browser calls the API at /api on the dashboard's own origin, so there
# is no CORS and the session cookie is first-party.
ARG VITE_API_BASE_URL=/api
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
RUN npm run build

FROM caddy:2-alpine
COPY Caddyfile /etc/caddy/Caddyfile
COPY --from=build /app/dist /srv
RUN caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
EXPOSE 80 443
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
  CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8081/healthz"]
