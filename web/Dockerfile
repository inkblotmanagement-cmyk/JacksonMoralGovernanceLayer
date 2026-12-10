# syntax=docker/dockerfile:1
# JMGL dashboard: build static files with Node, serve them with unprivileged nginx (non-root, port 8080).
FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
ARG VITE_API_BASE_URL=
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.30-alpine AS runtime
# Security patches for the base image (CI Trivy scan, CRITICAL). The upstream image pins nginx and its
# optional dynamic modules (geoip, image-filter, njs, xslt) to 1.30.6-r1, and those modules require
# nginx ~1.30.6, so a plain `apk upgrade` cannot move nginx to a fixed version. The dashboard never
# loads these modules (no load_module directive), so remove them, apply all Alpine security updates
# (incl. brotli-libs 1.2.1-r0), and upgrade nginx to the patched Alpine build (>= 1.30.7-r0).
USER root
RUN apk del --no-cache nginx-module-geoip nginx-module-image-filter nginx-module-njs nginx-module-xslt \
 && apk upgrade --no-cache \
 && apk add --no-cache --upgrade "nginx>=1.30.7-r0" \
 && nginx -v
USER 101
LABEL org.opencontainers.image.title="jmgl-web" \
      org.opencontainers.image.description="JMGL dashboard (static React app)" \
      org.opencontainers.image.licenses="MIT"
# API upstream for same-origin proxying (/v1, /healthz, /readyz) and the browser-visible API base URL.
ENV JMGL_API_UPSTREAM=http://api:8000 \
    JMGL_PUBLIC_API_BASE_URL= \
    NGINX_ENVSUBST_FILTER=^JMGL_ \
    NGINX_ENVSUBST_OUTPUT_DIR=/tmp/conf.d
COPY nginx.conf /etc/nginx/nginx.conf
COPY --chmod=755 05-jmgl-tmpdirs.sh /docker-entrypoint.d/05-jmgl-tmpdirs.sh
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
# /config.js is served by nginx from env (exact-match location wins over the static copy).
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s CMD wget -qO- http://127.0.0.1:8080/nginx-health >/dev/null || exit 1
