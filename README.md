# TrueLayer to Firefly III

A self-hosted web app that copies transactions from your UK banks and cards into [Firefly III](https://www.firefly-iii.org/), through [TrueLayer](https://truelayer.com/).

- Syncs any number of banks and cards on a schedule, and renews their tokens
- Never sends the same TrueLayer transaction twice
- Shows what was sent, and warns when an account goes quiet
- Can send alerts to your phone when a bank stops syncing or an account goes quiet
- Suggests transfers between your own accounts, and categories for payments your Firefly rules missed
- Runs in one container with a SQLite database

## Setup

You need Docker, Firefly III, and an application in the [TrueLayer console](https://console.truelayer.com/). These steps also work in Dockge on TrueNAS.

### 1. Start the App

1. Create a stack from [`docker-compose.yml`](docker-compose.yml).
2. Add these values to the stack's `.env` file:

```env
# The password you log in with: at least 12 characters, without $
APP_PASSWORD=choose-a-long-password
# Encrypts the saved tokens. Make one with: openssl rand -hex 32
SECRET_KEY=generate-a-random-secret-key-here
TRUELAYER_CLIENT_ID=your-client-id
TRUELAYER_CLIENT_SECRET=your-client-secret
# An address the container can reach, so not localhost
FIREFLY_URL=http://your-firefly-address:8080
# In Firefly III: Options, Profile, OAuth, Personal Access Tokens
FIREFLY_TOKEN=your-firefly-token
```

3. Keep a copy of `SECRET_KEY` somewhere else. Without it, the saved tokens cannot be read.
4. Start the stack, open `http://your-server:8000` and log in.

The dashboard says if Firefly III is not connected.

### 2. Get Tokens for Each Bank

On your own computer, with Python installed:

1. In the TrueLayer console, add `http://localhost:8080/callback` as a redirect URI.
2. Download [`get_tokens.py`](get_tokens.py), then run:

```bash
pip install requests
python get_tokens.py
```

3. Choose your bank in the browser and approve access. The script prints an access token and a refresh token.

Someone else's accounts work the same way: they approve access, and you add their bank under its own name.

### 3. Add the Banks

1. On the dashboard, choose **Add provider**. Enter a name, choose bank accounts or credit cards, and paste both tokens.
2. Choose **Sync now**. The result appears under **Recent syncs**.

## Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `APP_PASSWORD` | *required* | Password for the login page, at least 12 characters. Until it is set, only the login page opens |
| `SECRET_KEY` | *required* | Your own random text, at least 16 characters. Encrypts the saved tokens, so if it changes, they cannot be read. Changing it also logs out every browser |
| `TRUELAYER_CLIENT_ID` | | From your TrueLayer application |
| `TRUELAYER_CLIENT_SECRET` | | From your TrueLayer application |
| `FIREFLY_URL` | | Address of Firefly III, with `http://` or `https://` |
| `FIREFLY_TOKEN` | | Firefly III personal access token |
| `SYNC_INTERVAL_MINUTES` | `60` | Minutes between syncs |
| `TIMEZONE` | `Europe/London` | Time zone for the times shown |
| `DATABASE_URL` | `sqlite:////app/data/truelayer_firefly.db` | Where the database is. Keep it inside `/app/data` |

The TrueLayer, Firefly III, sync interval and time zone values can also be changed on the Settings page. What is saved there is used instead of the variable.

## Using the App

### Syncing

- Each sync asks for transactions since the last one, and moves on only after Firefly III accepts them
- **Pause** leaves a bank out of syncs without deleting it
- A failed sync is listed under **Recent syncs** and does not stop later ones

### Checking What Was Sent

- **Sent page:** Lists every transaction sent to Firefly III and whether it was added, was already there, or was deleted by a Firefly rule. **Compare** shows what was sent beside what Firefly III holds now. Imports from before this page existed have fewer details.
- **Quiet accounts:** The dashboard warns when an account has had no transactions for twice its longest usual gap, but never before 7 days and always after 45. Accounts of paused providers are left out.

### Alerts

Alerts use [ntfy](https://ntfy.sh/), a free app for phones and browsers. You can use ntfy.sh or run your own server.

1. In the ntfy app, subscribe to a topic with a long random name. On ntfy.sh, anyone who knows the name can read the topic
2. In Settings, under **Alerts**, enter its address, such as `https://ntfy.sh/your-long-random-topic`, and choose **Send test alert**
3. Choose **Save**. An empty address turns alerts off

- After each scheduled sync or **Sync now**, you get one alert when a bank did not fully sync or an account went quiet. The same problem is sent again only if it ends and comes back
- Alerts contain only the name you gave the bank and the number of quiet accounts
- If an alert cannot be sent, it is tried again after the next sync
- For a topic that needs a login, use `https://user:password@your-server/topic`
- There is no alert if the app itself is not running

### Transfers Between Your Own Accounts

- The Transfers page suggests a withdrawal and a deposit from the last 90 days when the amount and currency match, the accounts differ and the dates are at most 3 days apart
- Nothing changes until you choose Join. That turns the withdrawal into a transfer and deletes the deposit, which Firefly cannot undo
- Descriptions that name the other account are paired first, so money passing through a middle account keeps every step
- Purchases, interest, fees and cash are never suggested, so a top-up paid by card is not found
- Not a transfer hides a suggestion. Hidden suggestions can be brought back from the same page

### Categories for Payments Your Rules Missed

- The Categories page lists withdrawals from the last 90 days that have no category, with a suggestion for each. A payment type such as `PURCHASE`, which earlier versions saved as the category, counts as none
- Nothing changes until you choose Save. That sets the category in Firefly, and the budget too if one has the same name and the payment has none
- "Seen before" is the category you last used for that merchant. "Guess" compares the words in the name with your other payments and is often wrong, so check it
- Suggestions learn from two years of categories in Firefly. Categories older than 90 days are read once a day, so the first visit is slower
- To learn from older spending too, import a CSV file with `description` and `category` columns. Only names that match a Firefly category are used. Importing again replaces the earlier file
- Everything runs inside this app; no payment details go to an outside service

### Payments in Another Currency

- Firefly saves amounts in the account's own currency and does not convert them. If a bank account shares its name with a Firefly account in a different currency, its transactions go to a separate account, such as `Joint (EUR)`, which is created when first needed
- Transactions saved in the wrong currency by earlier versions are not moved automatically

### Duplicates

- New imports are deduplicated by provider, account, and TrueLayer transaction ID
- Transactions without a stable TrueLayer ID rely on Firefly's duplicate-hash check
- Existing duplicates are not removed automatically
- An interrupted import may be reported as unresolved and is not retried automatically, to avoid creating another duplicate. Under **Imports to review** on the dashboard, choose **Already in Firefly** only after confirming it is there, or **Allow retry** only after confirming it is not
- Imports to review shows the transaction date, description, direction, amount, and currency to help match it against bank activity. Older unresolved records may not have these details until TrueLayer returns them in a later sync.

## Security

- **Access Tokens:** The bank tokens, TrueLayer secret, Firefly III token and alert address are encrypted in the database with `SECRET_KEY`. Transactions and names are not encrypted
- **Container:** The app runs as user 568, not root. At startup the container makes that user the owner of `/app/data`
- **Network:** Keep the app on your own network or a VPN, behind a reverse proxy with HTTPS. Do not forward its port on your router
- **Other websites:** Changes sent from other websites' pages are blocked
- **Login:** One password, `APP_PASSWORD`, protects every page. A login lasts 30 days. Use HTTPS, because over plain HTTP the password can be read on the network
- **Backups:** The SQLite database is copied to `/app/data/backups` once a day, and the newest 7 copies are kept. They are on the same disk, so copy that folder somewhere else too, and keep `SECRET_KEY` in another place

### Restoring a Backup

1. Stop the container
2. In your data folder, rename `truelayer_firefly.db` to keep it
3. Copy the file you want from `backups/` into the data folder, and name it `truelayer_firefly.db`
4. Start the container with the same `SECRET_KEY` that the backup was made with

Transactions imported after the backup are not in it. The next sync looks for them in Firefly III, but check for repeats afterwards.

### Updating

Read the pull request for the new version, copy the data folder, then pull the new image and restart. An older version may not be able to read a newer database.

## Troubleshooting

**Firefly III is not connected:**
- Use **Test connection** on the Settings page
- Check that the address works from inside the container. `localhost` means the container itself

**A bank's token cannot be renewed:**
- Check the TrueLayer client ID and secret
- Refresh tokens can expire after 90 days without use. Get a new one with `get_tokens.py`, then choose **Renew token** beside the bank

**No transactions arrive:**
- Check that the bank is on, and look at **Recent syncs**
- Look at the log: `docker logs truelayer-firefly`

**The container does not start:**
- It must be allowed to change the owner of the data folder to user 568. The log says which file it could not change

**"This request came from another website, so it was blocked":**
- The app only accepts changes made from its own pages. If you see this there, a reverse proxy is probably changing the address the app receives
- Use HTTPS, or have the proxy pass on the original `Host` header, including the port

**The login page asks you to set a password:**
- Add `APP_PASSWORD` with at least 12 characters to the environment, then redeploy
- Avoid `$` in it, because Docker Compose treats `$` as the start of a variable

## Development

Needs Python 3.11 or newer.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests
DATABASE_URL=sqlite:///dev.db APP_PASSWORD=only-for-development uvicorn app.main:app --reload
```

| Path | What it does |
|------|--------------|
| `app/main.py` | Pages, API and schedule |
| `app/login.py` | Password and sessions |
| `app/secret_store.py` | Encrypts saved tokens |
| `app/database.py`, `app/models.py` | Database, upgrades and backups |
| `app/services/truelayer.py` | Reads from TrueLayer |
| `app/services/firefly.py` | Writes to Firefly III |
| `app/services/transfers.py`, `app/services/categories.py` | Suggestions |

Once logged in, `/docs` lists the API. Merging to `main` publishes `ghcr.io/tfvcorreia/tl2ffiii:latest`.

## License

MIT
