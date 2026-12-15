# Talus & Arch inquiry service

This is the separately deployable, inquiry-only FastAPI microservice. It stores submissions in PostgreSQL (including Supabase PostgreSQL), creates short-lived Backblaze B2 upload URLs for private documents, and sends the business notification and client confirmation through Resend.

## Local setup

Use Python 3.10 or later. From this directory:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Set the values in `.env`, then run:

```powershell
alembic upgrade head
uvicorn main:app --reload --env-file .env
```

Use a `postgresql+psycopg://` connection string for `DATABASE_URL`. The sender configured in `RESEND_FROM_EMAIL` must be verified by Resend. `INQUIRY_NOTIFICATION_EMAIL` defaults to the contact address present in the supplied prototype.

## Backblaze B2

Create a private bucket and an application key restricted to that bucket. Set `B2_ENDPOINT_URL` to the bucket's S3 endpoint (`https://s3.<region>.backblazeb2.com`), and set `B2_REGION`, `B2_KEY_ID`, `B2_APPLICATION_KEY`, and `B2_BUCKET_NAME`. Configure the bucket's CORS policy to allow the exact frontend origins, `PUT`, and the `Content-Type` request header. The API signs uploads for five minutes; each file is limited to 25 MB and the document types listed on the form. The service verifies the uploaded object's size and type before storing its key with an inquiry. It does not expose a public bucket URL.

## Frontend connection

Set `FRONTEND_ORIGINS` to a comma-separated list of exact frontend origins, with no trailing slash or wildcard. Set the frontend's `NEXT_PUBLIC_INQUIRY_API_URL` to this service's public base URL. `GET /health` checks the database connection.

## Deployment and operations

Run `alembic upgrade head` as a release step before starting the service with `uvicorn main:app --host 0.0.0.0 --port $PORT`. Keep database, B2, and Resend credentials in the hosting provider's secret environment, never in source control. Configure HTTPS and provider-level request limits for the API.

The inquiry is committed before email is sent. If Resend cannot confirm both messages, the API responds with an explicit error containing `stored: true` and the inquiry reference; the frontend reports that state rather than showing a false confirmation. Retrying the same idempotency key retries email delivery without inserting another inquiry. Configure operational alerts and a retention policy for inquiry records and abandoned uploads before production.

## Readiness checklist

- Apply the migration to the intended Supabase database and verify the service health endpoint.
- Verify the private B2 bucket CORS policy and test both a valid upload and rejected file types/oversized files.
- Verify the sender domain in Resend and test both the business notification and client confirmation.
- Submit an inquiry from the deployed frontend and confirm the database row, attachment keys, and both emails.

Until these environment-specific checks have passed, the service is implemented but the integrations are not represented as production-verified.
