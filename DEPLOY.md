# Deploying "Reveal the Total" on AWS

Simple, cheap setup: **one EC2 box** (Docker + Caddy for automatic HTTPS) + **RDS PostgreSQL**.
Region suggestion: `ap-south-1` (Mumbai).

## 0. Test locally first

```bash
cp .env.example .env          # fill Razorpay TEST keys + webhook secret
docker compose up --build     # open http://localhost:8080
```
Razorpay webhooks need a public URL. For local tests expose port 8080 with a tunnel
(ngrok / cloudflared) and use that URL as the webhook URL in test mode.

## 1. Domain
Buy/choose a domain (e.g. `reveal.yourdomain.com`). You will point an A record at the server in step 4.

## 2. Database (RDS)
1. RDS -> Create database -> **PostgreSQL 16**, template *Free tier / Dev*, `db.t4g.micro`.
2. DB name `reveal`, set a master username/password. Turn **Public access = No**.
3. Enable automated backups (7+ days). This is your money record, so keep backups on.
4. Create a security group for EC2 (`sg-app`). On the RDS security group allow inbound **5432 from `sg-app` only**.

## 3. Server (EC2)
1. Launch **Ubuntu 22.04/24.04**, `t3.small`, attach `sg-app`.
2. Security group inbound: **80, 443 from anywhere**, **22 from your IP only**.
3. Allocate an **Elastic IP** and attach it (so the IP never changes).
4. Install Docker:
   ```bash
   sudo apt update && sudo apt install -y docker.io docker-compose-v2 git
   sudo usermod -aG docker $USER && newgrp docker
   ```

## 4. DNS
Create an **A record**: `reveal.yourdomain.com -> <Elastic IP>`. Wait until it resolves.

## 5. Deploy
```bash
git clone <your-repo> app && cd app      # or scp the project folder
cp .env.example .env
nano .env
#  RAZORPAY_KEY_ID / KEY_SECRET  -> LIVE keys when ready
#  RAZORPAY_WEBHOOK_SECRET       -> long random string
#  DATABASE_URL                  -> postgresql://USER:PASS@<rds-endpoint>:5432/reveal
#  DOMAIN                        -> reveal.yourdomain.com
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml logs -f backend
```
Caddy gets a free HTTPS certificate automatically on first request. Check `https://reveal.yourdomain.com/api/health`.

Passwords containing `@ : / #` must be URL-encoded inside `DATABASE_URL`.

## 6. Razorpay setup
1. Finish KYC, enable **UPI QR Codes** for your account.
2. Settings -> Webhooks -> Add:
   - URL: `https://reveal.yourdomain.com/api/webhook/razorpay`
   - Secret: same as `RAZORPAY_WEBHOOK_SECRET`
   - Event: **`qr_code.credited`**
3. Test mode: create a QR, pay with the test flow, confirm the total appears.
4. Switch `.env` to live keys, set the live webhook, then
   `docker compose -f docker-compose.prod.yml up -d` to restart.

## 7. Refunds (wrong / late payments)
The backend records any payment that did not unlock the total:
```sql
SELECT payment_id, order_id, amount_paise/100 AS rupees, reason, created_at
FROM unmatched_payments WHERE NOT refunded ORDER BY created_at;
```
Reasons: `order_expired` (paid after QR expired), `amount_mismatch`, `order_paid` (second payment on same order), `unknown_order`.
Refund each in the Razorpay dashboard, then:
```sql
UPDATE unmatched_payments SET refunded = true WHERE payment_id = 'pay_xxx';
```
Connect with: `docker compose -f docker-compose.prod.yml exec backend python -c "..."`, or use `psql` from the EC2 box:
`sudo apt install -y postgresql-client && psql "$DATABASE_URL"`.
Also search logs for `UNMATCHED PAYMENT` to catch these quickly.

## 8. Operating checklist
- **Rate limits** (per IP): create-order 5/min and 30/hour, everything else 120/min. Edit in `backend/main.py`.
- **Expiry job** runs every 60 s, marks unpaid orders older than 6 min as `expired`.
- **Reveal window**: 5 min, enforced by the server (`reveal_until`); the UI countdown is cosmetic.
- **Updates**: `git pull && docker compose -f docker-compose.prod.yml up -d --build`.
- **Alarms**: CloudWatch alarm on EC2 status check + RDS CPU/storage; billing alarm.
- **Secrets**: for extra safety move the keys to SSM Parameter Store / Secrets Manager and write `.env` at deploy time.
- Keep `.env` out of git (already in `.gitignore`).

## 9. When you outgrow one box
Run the backend as 2+ containers on **ECS Fargate behind an ALB** (HTTPS via ACM), keep RDS, and serve the built
React app from **S3 + CloudFront** with `/api/*` forwarded to the ALB. The code needs no change: rate limiting is
per container (move it to Redis or AWS WAF rate rules if you run several), and the DB logic is already safe for
multiple instances.
