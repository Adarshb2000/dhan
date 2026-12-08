# Build context is the REPO ROOT (see docker-compose.yml) so nginx.conf,
# which lives at the root, can be copied into the image.

# --- dev: Vite dev server with HMR (used by docker-compose.dev.yml) ----------
# Runs on the build machine: the output is static files, the same for every platform.
FROM --platform=$BUILDPLATFORM node:20-alpine AS dev
WORKDIR /app
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ .
EXPOSE 3000
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "3000"]

# --- build: static production bundle -----------------------------------------
FROM dev AS build
RUN npm run build

# --- production (default target): nginx serves dist/ and proxies /api -------
FROM nginx:alpine AS production

# Links the GHCR package to the repository.
LABEL org.opencontainers.image.source="https://github.com/Adarshb2000/dhan"
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY nginx-security-headers.conf /etc/nginx/snippets/security-headers.conf
# Generates /etc/nginx/snippets/real-ip.conf from the environment at container start.
COPY nginx-real-ip.sh /docker-entrypoint.d/15-paisa-real-ip.sh
RUN chmod 755 /docker-entrypoint.d/15-paisa-real-ip.sh \
    && : > /etc/nginx/snippets/real-ip.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 3000
