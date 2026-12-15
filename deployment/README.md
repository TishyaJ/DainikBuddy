# PocketBuddy deployment

## Current deployment plan

Use [TEAMMATE_DEPLOYMENT_PLAN.md](TEAMMATE_DEPLOYMENT_PLAN.md) as the canonical plan for a fresh AWS deployment and architecture refactor. It is based on the code in this repository and calls out migration risks, service choices, ownership, and cost controls.

## Legacy deployment files

The remaining files in this directory describe the original EC2/S3 deployment and are historical references, not safe instructions for a fresh deployment:

- `STEP_BY_STEP.md` and `WORKFLOW.md` contain old public IPs, old Windows paths, and outdated operational assumptions.
- `ec2-setup.sh` contains placeholder GitHub and secret values, and installs development dependencies with the backend requirements.
- `deploy-frontend.ps1` publishes a public S3 website and uses a placeholder HTTP API URL. It does not create a secure CloudFront origin setup.
- `nginx.conf` only proxies requests to FastAPI; it does not serve the React build.

Do not copy credentials, private keys, `.env` files, or real user data into Git, build artifacts, screenshots, or the teammate's AWS account. The teammate should use their own account credentials and grant collaborators scoped access.
