# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Build stage: bundle the UI (single HTML file) and compile the server.
FROM node:22-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build \
  && npx esbuild server.ts --bundle --platform=node --format=esm \
     --packages=external --outfile=dist/server.mjs

# Runtime stage: production dependencies only, non-root user.
FROM node:22-slim
WORKDIR /app
ENV NODE_ENV=production
ENV BQAA_HOST=0.0.0.0
COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force
COPY --from=build /app/dist ./dist
USER node
# Cloud Run injects PORT; server reads it (defaults to 3001 locally)
CMD ["node", "dist/server.mjs"]
