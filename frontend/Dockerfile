FROM node:22-bookworm-slim AS dependencies
WORKDIR /app

COPY package*.json ./
RUN npm ci

FROM dependencies AS development
COPY . .

FROM development AS build
RUN npm run build

FROM nginx:stable-alpine AS servora

COPY docker/servora.nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080

FROM nginx:1.27-alpine

COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
COPY docker/entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh

EXPOSE 80
ENTRYPOINT ["/entrypoint.sh"]
