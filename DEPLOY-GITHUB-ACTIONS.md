# Auto-deploy with GitHub Actions

Workflow file: `.github/workflows/deploy.yml`

- **Pull request to main** -> build check only (Python syntax, React build, Docker builds).
- **Push to main** -> same checks, then deploy to EC2, then a health check on `https://<your domain>/api/health`.

The deploy uses **AWS SSM Run Command + GitHub OIDC**. That means:
no SSH key in GitHub, no AWS access keys in GitHub, and port 22 can stay closed (GitHub runners have
changing IPs, so SSH deploys would force you to open port 22 to the world).

Your Razorpay keys and DB password stay only in `/opt/app/.env` on the server. GitHub never sees them.

## One-time setup

### 1. Push the project to a GitHub repo
`.env` is already in `.gitignore`. Make sure `.github/workflows/deploy.yml` is committed.

### 2. Let the EC2 box use SSM
1. IAM -> Roles -> Create role -> EC2 -> attach policy **AmazonSSMManagedInstanceCore**, name it `reveal-ec2-ssm`.
2. EC2 -> your instance -> Actions -> Security -> **Modify IAM role** -> choose `reveal-ec2-ssm`.
3. Ubuntu AWS AMIs already include the SSM agent. After a minute the instance appears in
   Systems Manager -> Fleet Manager as "Online". (It needs outbound internet, which it already has.)

### 3. Prepare the server folder (once)
Connect with SSM Session Manager or SSH, become root (`sudo -i`; SSM commands also run as root) and:
```bash
apt install -y git
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ""
cat ~/.ssh/id_ed25519.pub
```
In GitHub: repo -> Settings -> **Deploy keys** -> Add key, paste it (read-only is enough). Then:
```bash
ssh-keyscan github.com >> ~/.ssh/known_hosts
git clone git@github.com:OWNER/REPO.git /opt/app
cd /opt/app
cp .env.example .env && nano .env      # real keys, DATABASE_URL, DOMAIN
docker compose -f docker-compose.prod.yml up -d --build   # first run by hand
```

### 4. GitHub -> AWS trust (OIDC)
1. IAM -> Identity providers -> Add provider -> **OpenID Connect**
   - URL: `https://token.actions.githubusercontent.com`
   - Audience: `sts.amazonaws.com`
2. IAM -> Roles -> Create role -> Web identity -> that provider. Name it `reveal-github-deploy`.
   Use this **trust policy** (replace ACCOUNT_ID, OWNER/REPO):
```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": { "Federated": "arn:aws:iam::ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com" },
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {
      "StringEquals": {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": "repo:OWNER/REPO:environment:production"
      }
    }
  }]
}
```
3. Attach this **permissions policy** (replace ACCOUNT_ID and INSTANCE_ID):
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "ssm:SendCommand",
      "Resource": [
        "arn:aws:ssm:ap-south-1::document/AWS-RunShellScript",
        "arn:aws:ec2:ap-south-1:ACCOUNT_ID:instance/INSTANCE_ID"
      ]
    },
    {
      "Effect": "Allow",
      "Action": ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations"],
      "Resource": "*"
    }
  ]
}
```
The trust policy only allows jobs from your repo that run in the `production` environment, so no other
repo or branch can assume this role.

### 5. GitHub repo settings
Settings -> **Environments** -> New environment -> `production`.
(Optional but recommended for a money app: add yourself under **Required reviewers**, so each deploy waits for your click.)

Inside that environment (or in repo Secrets/Variables):
| Type | Name | Value |
|---|---|---|
| Secret | `AWS_ROLE_ARN` | ARN of `reveal-github-deploy` |
| Variable | `EC2_INSTANCE_ID` | e.g. `i-0abc123...` |
| Variable | `APP_DOMAIN` | e.g. `reveal.yourdomain.com` |

## Daily use
```bash
git checkout -b my-change     # work, commit
git push                      # open PR -> checks run
# merge PR to main -> deploy runs automatically
```
Watch it in the repo's **Actions** tab. A failed build or failed health check turns the run red.

## Rollback
Re-run an older successful workflow run from the Actions tab (it deploys that commit), or `git revert` the bad commit and push.

## Common problems
- **"InvalidInstanceId" / instance not found**: instance isn't "Online" in Fleet Manager; check the IAM role from step 2.
- **"Not authorized to perform sts:AssumeRoleWithWebIdentity"**: the `sub` in the trust policy must match exactly, e.g. `repo:myname/reveal-app:environment:production`.
- **git fetch fails on server**: the deploy key is missing for root, or `known_hosts` has no github.com entry (step 3).
- **Deploy succeeds but health check fails**: look at `docker compose -f docker-compose.prod.yml logs backend` on the server.

## If you prefer SSH instead
Works too (e.g. `appleboy/ssh-action`), but you must open port 22 to the internet or run a self-hosted runner. SSM avoids that.
