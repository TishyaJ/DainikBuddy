# PocketBuddy: fresh AWS deployment plan for teammate

This plan assumes the teammate is doing the refactor in an AWS account they own and are responsible for. AWS Free Tier eligibility and credits belong to that account and are subject to AWS's current offer terms. Do not assume the project will remain free after the Free plan or credits end; the owner should review the current spend controls and set a shutdown/continuity decision before launch.

## 1. Repository findings

The project is not a static-only website. The current application has these runtime pieces:

| Area | Current implementation | Deployment consequence |
|---|---|---|
| Frontend | React 19, Create React App through CRACO, PWA/service worker | Build with `npm run build`. `REACT_APP_BACKEND_URL` is embedded at build time. A changed API URL requires a rebuild and redeploy. |
| API | FastAPI in `backend/server.py`, plus auth, analytics, social, notification, and gamification routers | The full application API must be deployed, not just the React files. |
| Database | MongoDB Atlas through Motor; `MONGO_URL` and `DB_NAME` are required | Keep the existing Atlas database for the first deployment if preserving users/data matters. Back it up before any schema or hosting changes. |
| Login | Custom bcrypt password hashes and HS256 access/refresh JWTs; `JWT_SECRET` signs tokens | Changing the JWT secret invalidates existing sessions. Replacing this with Cognito requires a deliberate user/password migration plan. |
| AI chat | Several provider SDKs; streaming chat returns Server-Sent Events (`text/event-stream`) | Validate streaming through the chosen serverless gateway before committing to it. A basic request/response smoke test is insufficient. Provider API use can incur costs outside AWS credits. |
| Runtime config | `MONGO_URL`, `DB_NAME`, `JWT_SECRET`, `CORS_ORIGINS`, and optional LLM keys in `backend/.env`; frontend API URL in `frontend/.env` | Provide these through the hosting platform's secret/config store. Never commit actual values. Set CORS to the exact production frontend origin. |
| Infrastructure | No Dockerfile, IaC template, or CI workflow found | Add reproducible infrastructure and deployment automation as part of the refactor; avoid console-only steps as the sole source of truth. |

The existing deployment notes are stale. They contain old EC2 IPs, Windows-specific paths, placeholder credentials/repository URLs, and conflicting frontend hosting descriptions. The checked-in Nginx config proxies to FastAPI but does not serve the React build. Treat those files as historical; use this plan instead.

## 2. Recommended direction

Refactor in stages. Preserve the product and data first; use service changes as a later, independently reviewable migration.

### Stage A — ownership, recovery, and baseline

1. Confirm the teammate is the AWS account owner and cost owner. Agree who owns the code, domain, account resources, and handoff/exit process. Do not share root credentials; use scoped collaborator access.
2. Confirm the repo branch/commit to deploy and make a verified backup/export of MongoDB Atlas. Record collection counts and a restore procedure. Do not copy production user data into a test environment without permission and a protection plan.
3. Inventory required environment variables and provider keys. Rotate any key that was ever committed or exposed. Generate a production `JWT_SECRET`; preserve the current one only if existing sessions must survive, and transfer it securely.
4. Write down the account's Free Tier credit expiry, spend limit, and post-credit plan. Alerts alone are not a hard cap. Decide what should happen at the limit and at six months (pause, migrate, or pay).

### Stage B — first working deployment (keep Atlas and custom auth)

Preferred proof-of-concept shape:

```text
Browser/PWA
   ├── HTTPS static hosting (Amplify Hosting Basic or private S3 origin + CloudFront)
   └── HTTPS API endpoint
          └── FastAPI service
                 ├── MongoDB Atlas (existing database)
                 └── external LLM providers (optional keys)
```

For the API, compare two options before choosing:

- **Lambda + API Gateway:** potentially low idle cost and good AWS learning value, but only proceed after a small deployment spike proves FastAPI startup, MongoDB connectivity, package size/cold start, request timeouts, and especially streamed chat responses. Decide how Atlas network access will be secured; do not leave an unrestricted public database allowlist as an undocumented permanent setting.
- **Container/VM API:** closer to the current FastAPI/Nginx design and more predictable for SSE, but incurs compute costs while running. Use this only if its monthly estimate fits the owner's agreed limit; a stopped VM does not serve the app.

Do not select DynamoDB or Cognito just to match a generic serverless diagram. Keeping Atlas and the current JWT flow avoids an immediate data and account migration while the deployment path is being stabilized.

### Stage C — make deploys repeatable and safer

- Add IaC (AWS SAM/CDK or Terraform) for the selected hosting, API, IAM roles, logs, and alarms/spend controls. Keep the infrastructure small and reviewable.
- Add CI/CD from the agreed Git repository. Prefer short-lived GitHub Actions OIDC credentials scoped to this project's deployment role; do not save long-lived AWS access keys in GitHub secrets unless OIDC is not feasible.
- Keep backend secrets out of the frontend build. Store runtime secrets only in an approved backend secret/config mechanism and restrict which role can read them.
- Use HTTPS end to end, exact CORS origins, least-privilege IAM, and no public write access to the frontend bucket. Avoid putting the API key or database URI into React environment variables.
- Configure health checks, structured logs, a small retention period, and an alert for errors/cost. Add an explicit stop/pause procedure for a demo deployment.
- Resolve PWA cache behavior during releases: verify that service-worker precaching doesn't leave users on an old frontend pointing at a retired API URL.

### Stage D — optional data/auth modernization

Do this only after Stage B works and after documenting the reason for each change.

1. **DynamoDB:** introduce a repository/data-access boundary, model each collection's access patterns, create a migration/export/import tool, reconcile record counts and ownership, then cut over with a rollback plan. MongoDB documents and DynamoDB keys/indexes are not interchangeable.
2. **Cognito:** update registration, login, password reset, token refresh, and API JWT validation. Existing bcrypt password hashes and current reset flows need a user migration strategy; otherwise users may need a password reset/re-registration. Keep a tested rollback path.
3. **Streaming AI:** retain a demonstrated SSE-compatible path or intentionally redesign the client/API interaction. Test slow provider responses, disconnects, auth expiry, and usage limits.

## 3. Deployment acceptance checklist

The teammate should call the first release complete only when all are true:

- A clean checkout builds without machine-specific files or committed secrets.
- Frontend is HTTPS and `REACT_APP_BACKEND_URL` points to the HTTPS API.
- Backend health endpoint responds; production CORS permits the actual frontend origin only.
- Register, login, token refresh, logout/session expiry, profile/data read-write, and account export/delete paths behave as intended against the selected database.
- AI features degrade clearly when no provider key is configured; with a key, chat streams through the deployed path and provider costs are understood.
- Existing Atlas data is preserved or a written migration and rollback is accepted by the data owner.
- PWA install/offline behavior and frontend update after a deployment are checked on a phone and desktop.
- Teammate records the live URL, AWS region, resource inventory, monthly estimate, alert/spend limit, shutdown procedure, and account owner in the handoff README.

## 4. Handoff notes

The repository already contains `.env.example` files for local development. Use them as a variable checklist, not as production values. The frontend deploy URL is set at build time; the backend reads its configuration at runtime. At minimum, hand off:

- chosen architecture and why (including streaming and Atlas networking decision)
- infrastructure-as-code location and deploy/rollback commands
- resource ownership and billing owner
- secret names/rotation process (never the secret values in this document)
- backup/restore steps and data retention decision
- live frontend/API URLs and operational contact

