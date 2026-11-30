# Putting InfraSight online (free): website in the cloud, AI on the laptop

```
 Phones and browsers ──https──►  Render (free web service)          Neon (free PostgreSQL, 1 GB)
 (managers, engineers)           website + API, no AI       ◄──────►  all data, uploads and photos
                                       ▲
                                       │ https, every few seconds: "any work for me?"
                                       │
                                 The laptop: worker.cmd (the AI reader)
                                 Ollama + Qwen models, OCR, activity matching
```

- **The link works all the time.** People can upload DPRs and day reports, add photos and hindrances, review, approve, and print at any time.
- **The AI reads on the laptop.** An upload made while the laptop is off waits ("Waiting for the AI reader") and is read as soon as the laptop is on.
- **The laptop only connects out**, so it works from home or campus Wi-Fi without any router setup.
- **A job is never lost.** If the laptop sleeps in the middle of a job, the server puts the job back in the queue after 15 minutes (three tries at most).

## What it costs, and the limits of the free plans (checked November 2026)

| Part | Free plan | What it means here |
|---|---|---|
| Render web service | 512 MB RAM, 0.1 CPU, 750 hours a month. It sleeps after 15 min without visits and wakes on the next visit, which takes about a minute. | While the AI reader runs, it keeps the server awake. 750 hours is enough for one service that is always on. |
| Neon PostgreSQL | 1 GB of storage. The database suspends after 5 min idle and wakes in about a second. | Uploads and photos are stored in the database. Photos are shrunk to 2048 px. A 25 MB DPR PDF uses 25 MB. |
| PDFs | The free server has no room for a browser to make PDFs. | *Day sheet (PDF)* and the other PDF buttons open your browser's print dialog. Choose **Save as PDF**. The page looks the same. |

Free plans change. Check [render.com/docs/free](https://render.com/docs/free) and [neon.com/docs/introduction/plans](https://neon.com/docs/introduction/plans) before relying on them.

## Steps (about 30 minutes, once)

### 1. Create the database (Neon)
1. Sign up at [neon.com](https://neon.com) and create a project named `infrasight`. Pick the region closest to you, for example *AWS Asia Pacific (Singapore)*.
2. Copy the **connection string**. It looks like `postgresql://USER:PASSWORD@HOST/neondb?sslmode=require`. Keep it secret: it gives full access to the data.

### 2. Copy this laptop's data into it
In PowerShell, from the project folder:
```powershell
cd backend
..\.venv\Scripts\python.exe -m app.move_to_server --to "postgresql://USER:PASSWORD@HOST/neondb?sslmode=require"
```
This copies the following into the database: the projects, plans, reports, users, uploaded files and photos. It prints a row count for each table.

If it cannot connect, the network may block database connections (port 5432). Use a phone hotspot for this one step.

### 3. Put the code on GitHub
Render builds the server from the GitHub repository. The repository is public, so passwords and keys go only into the Render dashboard and the laptop's `.env`, never into the code.

### 4. Create the website (Render)
1. Sign up at [render.com](https://render.com) with your GitHub account.
2. Choose **New → Blueprint** and pick the repository. Render reads `render.yaml`.
3. Fill in the two values it asks for:
   - `DATABASE_URL`: the Neon connection string from step 1.
   - `ADMIN_PASSWORD`: a new, long password for the `admin` account. It replaces `admin123` on the first start.
4. Click **Apply**. The first build takes about 10 minutes. The site is then at `https://infrasight-XXXX.onrender.com`.
5. Open **Environment** for the service and copy the generated **WORKER_KEY**.

### 5. Start the AI reader on the laptop
1. Add these lines to the `.env` file in the project folder:
   ```
   INFRASIGHT_SERVER=https://infrasight-XXXX.onrender.com
   WORKER_KEY=the value copied from Render
   WORKER_NAME=Lab laptop
   ```
2. Make sure the Ollama app is running, then double-click **`worker.cmd`**. The site's Overview now says *AI reader online*.
3. To start the reader automatically when you sign in to Windows:
   `powershell -ExecutionPolicy Bypass -File .\install-worker-startup.ps1`
   Use `-Remove` to undo it.

### 6. Sign in and secure the accounts
1. Sign in as `admin` with the `ADMIN_PASSWORD`.
2. The demo passwords (`manager123` and the others) are refused on the public server. Open **Users** and set a real password for every account.
3. Share the link. Engineers can install the app on their phones: open the link in Chrome, then choose **Add to Home screen**.

## Day to day

- **Nothing to start for the website.** The first visit after a quiet period takes about a minute while the server wakes.
- **Keep the laptop on and plugged in** while reports should be read. On battery, Windows slows the CPU and reading takes about 3× longer.
- **Uploads sent while the laptop is off** show *Waiting for the AI reader* and are read when it comes back.
- **Updating the site:** push to GitHub and Render rebuilds automatically. The laptop's reader keeps working with the new server.
- **Backups:** Neon keeps a short restore history on the free plan. For your own copy, run `pg_dump` with the connection string now and then.

## Security notes

- **On the public server**, the demo accounts are hidden, demo passwords are refused, and five wrong passwords lock that account from that address for 5 minutes. The link is served over https.
- **`WORKER_KEY` lets a computer take and read uploaded files.** Keep it only in Render and the laptop's `.env`. To change it, set a new value in Render and in the laptop's `.env`.
- **`JWT_SECRET` is generated by Render.** Changing it signs everyone out.
- **The repository is public.** Never commit `.env`, the database file or anything in `backend/backups/`.

## Running everything on one computer still works

`start.cmd` is unchanged. Without `AI_WORKER=remote`, the server reads uploads itself, exactly as before.
