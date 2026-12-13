FROM node:24-bookworm-slim AS pi
WORKDIR /app
COPY package*.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit

FROM python:3.12-slim-bookworm
ENV NODE_ENV=production PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 HOST=0.0.0.0 PORT=3100
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY --from=pi /usr/local/bin/node /usr/local/bin/node
COPY --from=pi /app/node_modules ./node_modules
COPY bridge ./bridge
COPY hospital_agent ./hospital_agent
USER nobody
EXPOSE 3100
HEALTHCHECK --interval=30s --timeout=5s CMD ["python","-c","import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ['PORT']+'/healthz', timeout=3).close()"]
CMD ["python","-m","hospital_agent","serve"]
