# ML Progress public site

A read-only web page that shows your ML Progress dashboard to people who are not at your computer. You deploy
your own copy; there is no shared service.

**It is optional and off by default.** The coordinator publishes nothing until you set a site address and a
publish token, and even then only when you press Publish (or send `POST /publish`). While a cloud job is
running and a site is set up, the site also passes pause and stop requests to the notebook and buffers its
progress.

## What becomes public

Anyone who knows the address can read the latest snapshot. There is no login.

- **Included:** session names and tasks, experiment tabs (idea, plan, health, facts, recap, decisions,
  baselines), job names, explanations, states and progress, metric curves, charts and tables, recent events and
  flags, versions, and the computer's CPU, RAM and GPU use.
- **Not included:** settings and caps, folders and file paths, commands, process ids, tokens, private notes, fan
  and throttle data.
- **Private records** (`private: true`), and everything owned by a private session, tab or job, are left out.
- Text is scrubbed of things that look like paths, email addresses, IP addresses, secrets, host names and user
  names. Scrubbing is a safety net, not a guarantee: do not put anything confidential in names or explanations.

Check exactly what would be sent with `GET /publish/preview` before the first publish
(`http://127.0.0.1:7777/publish/preview`).

## Deploy your own copy to Vercel

You need Node 20 or newer and a [Vercel](https://vercel.com) account.

1. Build the read-only page (it goes to `public-site/dist`):

   ```sh
   cd web
   npm ci
   npm run build:public
   npm run check:public   # fails if the public build contains control texts
   ```

2. Create the Vercel project:

   ```sh
   cd ../public-site
   npx vercel login
   npx vercel link
   ```

3. Add storage: in the Vercel dashboard, open the project, go to **Storage**, add **Upstash for Redis** from the
   Marketplace and connect it to the project. This sets the Redis variables for you.

4. Make a long random publish token and save it for step 6:

   ```sh
   node -e "console.log(require('crypto').randomBytes(32).toString('hex'))"
   npx vercel env add PUBLISH_TOKEN production   # paste the token when asked
   ```

5. Deploy, from the `public-site` folder:

   ```sh
   npx vercel deploy --prod
   ```

   Use the command line. `dist/` is not committed, so a deployment triggered from Git would have no page.

6. Give your coordinator the same token:

   - **macOS:** store it in the Keychain (the command asks for it):

     ```sh
     security add-generic-password -s mlprogress-publish -a mlprogress -w
     ```

   - **Windows and Linux:** put it in the file `mlprogress-publish.token` in the data folder
     (`~/.ml-progress`, or `MLP_HOME`), readable by your user only.

   Setting `MLP_PUBLISH_TOKEN` in the coordinator's environment works on every system.

7. In the dashboard, open Settings and enter your site's address (`https://...`) as the public site URL, then
   press **Share**, then **Publish to public site**. Without the dashboard: `PUT /settings {"public_site_url": "https://..."}`, then
   `POST /publish`.

To update the site after updating ML Progress, repeat steps 1 and 5.

To turn publishing off, clear the public site URL. What was already published stays on the site until you delete
the Vercel project or its Redis database.

## Environment variables (on Vercel)

| Variable | Set by | Purpose |
|---|---|---|
| `PUBLISH_TOKEN` | you | only the holder can publish and read buffered job progress |
| `KV_REST_API_URL`, `KV_REST_API_TOKEN` | the Redis integration | storage |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | you, if you connect Upstash yourself | used instead of the two above |

## Endpoints

| Path | Who | Purpose |
|---|---|---|
| `GET /api/snapshot` | anyone | the latest published snapshot (cached for up to 60 seconds) |
| `POST /api/snapshot` | publish token | publish a snapshot and job control documents |
| `POST /api/progress-drain` | publish token | the coordinator collects buffered job progress |
| `GET /api/job/control` | job token | a cloud job reads what it should do |
| `POST /api/job/progress` | job token | a cloud job reports progress |

Job tokens are created by the coordinator for each cloud job and sent in the `Authorization: Bearer` header. The
site stores only their hashes. The older `/api/control/...` and `/api/progress/...` paths answer 410.
