# Local development

## Run with your real data (Neon PostgreSQL, as configured in `.env`)

> Caution: this connects to whatever `DATABASE_URL` the repository `.env`
> holds. If that is the production database, every action you take locally
> changes live data. Prefer the SQLite mode below or a Neon branch for
> development.

```bash
cd backend
python run_local.py
```

`run_local.py` loads the repository `.env` (`DATABASE_URL`, `SECRET_KEY`, ...)
before importing the app, which is what makes your existing users, question
bank, attempts and passports visible. Then start the UI:

```bash
cd frontend
npm run dev      # http://localhost:5173
```

## Run with a throwaway local SQLite database

```bash
cd backend
python run_local.py --sqlite      # backend/data/skillbridge.db
```

Demo accounts (only in SQLite mode): `demo@skillbridge.test`,
`recruiter@skillbridge.test`, `admin@skillbridge.test` with the password set by
`SEED_DEMO_PASSWORD`.

> Note: `uvicorn --env-file` does not reliably pass variables to the reloader
> worker on Windows, so use `run_local.py` instead. Without it uvicorn falls back
> to SQLite and your PostgreSQL data appears to be missing.

## Quality gates (same as CI)

Tests never need a real database: they use throwaway SQLite. Unset
`DATABASE_URL` in your shell before running them.

```bash
# Backend: full suite + coverage gate (pip install pytest pytest-cov first)
cd backend && python -m pytest -q tests --cov=. --cov-fail-under=72

# Frontend
cd frontend
npm ci
npm run lint
npm test                      # node unit tests
npm run build
npx playwright install chromium
npx playwright test           # starts its own Vite server; API is mocked
PW_PORT=5180 npx playwright test   # if port 5174 is taken
```

## Docker

```bash
docker compose -f docker-compose.sqlite.yml up -d --build # SQLite + local files
```

The UI is on the port configured by `WEB_PORT` in `.env` (for example,
http://localhost:8090); nginx proxies `/api`. Both services have healthchecks;
`docker compose -f docker-compose.sqlite.yml ps` shows `healthy` once the API is ready.
Operations, headers/CSP and backups: `docs/OPERATIONS.md`.

## Google Sign-In (local testing)

1. In Google Cloud Console, create an OAuth client ID with application type
   **Web application**. Add `http://localhost:8090` to **Authorized JavaScript
   origins**. This ID-token flow does not use a redirect URI.
2. Put the same client ID in the project-root `.env`:

   ```dotenv
   GOOGLE_CLIENT_ID=your-web-client-id
   VITE_GOOGLE_CLIENT_ID=your-web-client-id
   WEB_PORT=8090
   ```

   `GOOGLE_CLIENT_ID` is used only by FastAPI to verify the token audience.
   `VITE_GOOGLE_CLIENT_ID` is a public browser client ID and is embedded in the
   frontend build. Keep any client secret out of both variables and out of git.
   For direct Vite development instead of Docker, put `VITE_GOOGLE_CLIENT_ID`
   in `frontend/.env.local` and keep `GOOGLE_CLIENT_ID` in the project-root
   `.env`.
3. Rebuild and start the local SQLite stack:

   ```bash
   docker compose -f docker-compose.sqlite.yml up -d --build
   ```

4. Open http://localhost:8090, choose **Create account** or **Sign in**, and use
   the Google button. New Google users are created as the selected role. An
   existing email account is not silently merged: sign in with its password,
   then link Google from **Settings → Google sign-in** using the same verified
   email.

If `WEB_PORT` changes, add that exact origin (including the port) in Google
Cloud Console and open the matching localhost URL. The frontend client ID is a
Vite build-time setting, so rebuild after changing it. The `.env` file is local
configuration and must not be committed.
