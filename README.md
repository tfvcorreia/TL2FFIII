# TrueLayer to Firefly III Integration

A self-hosted web application that automatically syncs transactions from TrueLayer (connected to your UK banks: Lloyds, AmEx, Revolut, etc.) to Firefly III personal finance manager.

## Features

- 🌐 **Web UI** - Simple interface to manage all your bank connections
- 🔄 **Auto-sync** - Scheduled background syncing (configurable interval)
- 🏦 **Multi-provider** - Support for multiple banks and credit cards
- 👥 **Multi-account** - Add your partner's accounts easily
- 🔐 **Token management** - Automatic token refresh, never expires
- 📊 **Direct API integration** - No CSV files, direct to Firefly III
- 🐳 **Docker ready** - Deploy on TrueNAS Scale via Dockge
- 💾 **SQLite database** - Lightweight, no external DB needed (PostgreSQL optional)

## Quick Start

### Prerequisites

1. **TrueLayer Account** - Sign up at [TrueLayer Console](https://console.truelayer.com/)
   - Create an application
   - Note your Client ID and Client Secret
   - Generate access tokens for each bank (see below)

2. **Firefly III** - Running instance with a Personal Access Token
   - Generate token in Firefly III under Profile → OAuth → Personal Access Tokens

3. **Docker & Dockge** - For deployment on TrueNAS Scale

### Getting TrueLayer Access Tokens

You need to authorize each bank connection and obtain tokens:

1. Go to TrueLayer Console
2. Use the "Auth Flow" tool or create your own OAuth flow
3. Authorize each provider (Lloyds, AmEx, Revolut)
4. Save the `access_token` and `refresh_token` for each

**Important:** You only need to do this once per provider. The app will automatically refresh tokens.

### Deployment on TrueNAS Scale (Dockge)

1. **Clone or download this repository**

2. **Create a `.env` file** in the project root:

```env
# TrueLayer API Configuration
TRUELAYER_CLIENT_ID=your-client-id-here
TRUELAYER_CLIENT_SECRET=your-client-secret-here

# Firefly III Configuration
FIREFLY_URL=http://your-firefly-url:8080
FIREFLY_TOKEN=your-firefly-personal-access-token

# Sync interval (in minutes)
SYNC_INTERVAL_MINUTES=60

# Security: the password you log in with, at least 12 characters and without $
APP_PASSWORD=choose-a-long-password
# Encrypts the saved tokens. Make one with: openssl rand -hex 32
SECRET_KEY=generate-a-random-secret-key-here

# Timezone
TIMEZONE=Europe/London
```

3. **Deploy with Dockge:**

   - In Dockge, create a new stack
   - Copy the contents of `docker-compose.yml`
   - Paste your `.env` variables
   - Click "Start"

4. **Access the Web UI:**

   Navigate to `http://your-server-ip:8000`

5. **Add Your Providers:**

   - Click "Add Provider"
   - Enter provider name (e.g., "Lloyds", "AmEx", "Revolut")
   - Select type (Bank Accounts or Credit Cards)
   - Paste your access token and refresh token
   - Click "Add Provider"

6. **Initial Sync:**

   - Click "Sync All Now" to run your first sync
   - Check "Recent Sync Logs" for results

## Usage

### Adding Providers

Use the Web UI to add each of your bank connections:

1. **Name:** Friendly name (e.g., "Lloyds Joint Account", "AmEx Platinum")
2. **Type:** 
   - "Bank Accounts" for current accounts, savings, etc.
   - "Credit Cards" for credit card accounts
3. **Access Token:** Paste from TrueLayer authorization
4. **Refresh Token:** Paste from TrueLayer authorization

### Managing Providers

- **Enable/Disable:** Toggle providers on/off without deleting
- **Sync Individual:** Sync a specific provider manually
- **Sync All:** Sync all enabled providers at once
- **Delete:** Remove a provider completely

### Automatic Syncing

The app runs automatic syncs in the background based on `SYNC_INTERVAL_MINUTES` (default: 60 minutes).

- Incremental syncs import one fetched batch per account and advance the cursor only after Firefly accepts it
- Persistent duplicate prevention uses the TrueLayer transaction ID, scoped to provider and account
- Transactions without a stable TrueLayer ID cannot be persistently deduplicated
- Failed syncs are logged and don't stop future syncs

### Checking What Was Sent

- **Sent page:** Lists every transaction sent to Firefly III and whether it was added, was already there, or was deleted by a Firefly rule. **Compare** shows what was sent beside what Firefly III holds now. Imports from before this page existed have fewer details.
- **Quiet accounts:** The dashboard warns when an account has had no transactions for twice its longest usual gap, but never before 7 days and always after 45. Accounts of paused providers are left out.

### Adding Your Partner's Accounts

Simply authorize their bank accounts through TrueLayer (with their permission) and add them as separate providers in the UI. Each provider can have a different name to distinguish accounts.

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `TRUELAYER_CLIENT_ID` | *required* | Your TrueLayer Client ID |
| `TRUELAYER_CLIENT_SECRET` | *required* | Your TrueLayer Client Secret |
| `FIREFLY_URL` | *required* | URL to your Firefly III instance |
| `FIREFLY_TOKEN` | *required* | Firefly III Personal Access Token |
| `DATABASE_URL` | `sqlite:////app/data/truelayer_firefly.db` | Database connection string |
| `SYNC_INTERVAL_MINUTES` | `60` | How often to sync (in minutes) |
| `APP_PASSWORD` | *required* | Password for the login page, at least 12 characters. Until it is set, only the login page opens |
| `SECRET_KEY` | *required* | Your own random text, at least 16 characters. Encrypts the saved tokens, so keep a copy: if it changes, they cannot be read. Changing it also logs out every browser |
| `DEBUG` | `false` | Enable debug mode |
| `TIMEZONE` | `Europe/London` | Timezone for timestamps |

### Using PostgreSQL (Optional)

To use PostgreSQL instead of SQLite:

1. Update `DATABASE_URL` in `.env`:
```env
DATABASE_URL=postgresql://user:password@postgres:5432/truelayer_firefly
```

2. Add PostgreSQL to `docker-compose.yml`:
```yaml
services:
  postgres:
    image: postgres:15
    environment:
      POSTGRES_DB: truelayer_firefly
      POSTGRES_USER: user
      POSTGRES_PASSWORD: password
    volumes:
      - postgres_data:/var/lib/postgresql/data

volumes:
  postgres_data:
```

## Architecture

```
┌─────────────────┐
│   TrueLayer     │
│   (Banks API)   │
└────────┬────────┘
         │
         │ OAuth2 + Refresh
         │
    ┌────▼─────────────┐
    │  This App        │
    │  ┌────────────┐  │
    │  │ Web UI     │  │
    │  ├────────────┤  │
    │  │ Scheduler  │  │
    │  ├────────────┤  │
    │  │ SQLite DB  │  │
    │  └────────────┘  │
    └────┬─────────────┘
         │
         │ Firefly III API
         │
    ┌────▼─────────────┐
    │  Firefly III     │
    │  (Your Finance   │
    │   Manager)       │
    └──────────────────┘
```

## Data Flow

1. **Provider Setup:** You add providers via Web UI with initial tokens
2. **Scheduled Sync:** Background job runs every X minutes
3. **Token Refresh:** App automatically refreshes expired tokens
4. **Fetch Transactions:** Incremental fetch from last sync point
5. **Transform:** Convert TrueLayer format to Firefly III format
6. **Import:** Direct API call to Firefly III
7. **Deduplication:** The integration records successfully handled TrueLayer IDs in its database; Firefly's duplicate-hash check remains a fallback
8. **Update State:** Advance the per-account timestamp only after the Firefly import succeeds

## Troubleshooting

### Connection Issues

**Firefly III not connected:**
- Check `FIREFLY_URL` is correct and accessible from container
- Verify `FIREFLY_TOKEN` is valid
- Test: `curl -H "Authorization: Bearer YOUR_TOKEN" http://firefly:8080/api/v1/about`

**TrueLayer token refresh fails:**
- Check `TRUELAYER_CLIENT_ID` and `TRUELAYER_CLIENT_SECRET`
- Verify refresh tokens are still valid (they can expire after 90 days of inactivity)
- Re-authorize the provider through TrueLayer Console

**"This request came from another website, so it was blocked":**
- The app only accepts changes made from its own pages. If you see this there, a reverse proxy is probably changing the address the app receives
- Use HTTPS, or have the proxy pass on the original `Host` header, including the port

**The login page asks you to set a password:**
- Add `APP_PASSWORD` with at least 12 characters to the environment, then redeploy
- Avoid `$` in it, because Docker Compose treats `$` as the start of a variable

### Sync Issues

**No transactions syncing:**
- Check "Recent Sync Logs" for errors
- Verify provider is enabled
- Check account has transactions in the time period
- Look at container logs: `docker logs truelayer-firefly`

**Duplicates in Firefly:**
- New imports are deduplicated by provider, account, and TrueLayer transaction ID
- Transactions without a stable TrueLayer ID rely on Firefly's duplicate-hash check
- Existing duplicates are not removed automatically
- An interrupted import may be reported as unresolved and is not retried automatically, to avoid creating another duplicate. Use the dashboard's Unresolved Imports section to mark it already imported only after confirming it exists in Firefly, or allow a retry only after confirming it is absent
- The unresolved-import table shows the transaction date, description, direction, amount, and currency to help match it against bank activity. Older unresolved records may not have these details until TrueLayer returns them in a later sync.

**Payments in another currency:**
- Firefly saves amounts in the account's own currency and does not convert them. If a bank account shares its name with a Firefly account in a different currency, its transactions go to a separate account, such as `Joint (EUR)`, which is created when first needed
- Transactions saved in the wrong currency by earlier versions are not moved automatically

**Transfers between your own accounts:**
- The Transfers page suggests a withdrawal and a deposit from the last 90 days when the amount and currency match, the accounts differ and the dates are at most 3 days apart
- Nothing changes until you choose Join. That turns the withdrawal into a transfer and deletes the deposit, which Firefly cannot undo
- Descriptions that name the other account are paired first, so money passing through a middle account keeps every step
- Purchases, interest, fees and cash are never suggested, so a top-up paid by card is not found
- Not a transfer hides a suggestion. Hidden suggestions can be brought back from the same page

**Categories for payments your rules missed:**
- The Categories page lists withdrawals from the last 90 days that have no category, with a suggestion for each. A payment type such as `PURCHASE`, which earlier versions saved as the category, counts as none
- Nothing changes until you choose Save. That sets the category in Firefly, and the budget too if one has the same name and the payment has none
- "Seen before" is the category you last used for that merchant. "Guess" compares the words in the name with your other payments and is often wrong, so check it
- Suggestions learn from two years of categories in Firefly. Categories older than 90 days are read once a day, so the first visit is slower
- To learn from older spending too, import a CSV file with `description` and `category` columns. Only names that match a Firefly category are used. Importing again replaces the earlier file
- Everything runs inside this app; no payment details go to an outside service

### Performance

**Slow syncs:**
- Reduce `SYNC_INTERVAL_MINUTES` to avoid large backlogs
- Consider PostgreSQL for better performance with many transactions

## API Endpoints

The app provides a REST API. Everything except `/health` needs a login:

- `GET /` - Web UI dashboard
- `GET /sent` - Transactions sent to Firefly III
- `GET /health` - Health check
- `GET /api/providers` - List providers
- `POST /api/providers` - Add provider
- `DELETE /api/providers/{id}` - Delete provider
- `PUT /api/providers/{id}/toggle` - Enable/disable provider
- `POST /api/sync` - Sync all providers
- `POST /api/sync/{id}` - Sync specific provider
- `GET /api/sync/status` - Get sync status
- `GET /api/imported-transactions/{id}/compare` - Compare a sent transaction with Firefly III
- `GET /api/firefly/test` - Test Firefly connection
- `GET /api/firefly/accounts` - List Firefly accounts

## Security Considerations

- **Access Tokens:** The bank tokens, TrueLayer secret and Firefly III token are encrypted in the database with `SECRET_KEY`. Transactions and names are not encrypted
- **Container:** The app runs as user 568, not root. At startup the container makes that user the owner of `/app/data`
- **Network:** Run on internal network, use reverse proxy (Nginx/Traefik) for HTTPS
- **Firewall:** Only expose port 8000 if needed externally
- **Other websites:** Changes sent from other websites' pages are blocked
- **Login:** One password, `APP_PASSWORD`, protects every page. A login lasts 30 days. Use HTTPS, because over plain HTTP the password can be read on the network
- **Backups:** The SQLite database is copied to `/app/data/backups` once a day, and the newest 7 copies are kept. They are on the same disk, so copy that folder somewhere else too, and keep `SECRET_KEY` in another place. PostgreSQL is not backed up; use `pg_dump`

### Restoring a Backup

1. Stop the container
2. In your data folder, rename `truelayer_firefly.db` to keep it
3. Copy the file you want from `backups/` into the data folder, and name it `truelayer_firefly.db`
4. Start the container with the same `SECRET_KEY` that the backup was made with

Transactions imported after the backup are not in it. The next sync looks for them in Firefly III, but check for repeats afterwards.

## Comparison to truelayer2firefly

This implementation improves upon [erwindouna/truelayer2firefly](https://github.com/erwindouna/truelayer2firefly):

| Feature | This App | truelayer2firefly |
|---------|----------|-------------------|
| Multiple Providers | ✅ Unlimited | ❌ One account only |
| Web UI | ✅ Full UI | ❌ CLI only |
| Token Management | ✅ Automatic refresh | ⚠️ Manual |
| Multiple Accounts | ✅ Yes | ❌ Limited |
| Background Sync | ✅ Scheduled | ❌ Manual cron |
| Direct API | ✅ Firefly API | ⚠️ CSV import |
| Partner Accounts | ✅ Easy to add | ❌ Not supported |
| Docker Deployment | ✅ Ready | ⚠️ Requires setup |

## Contributing

Contributions welcome! Please:

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Test thoroughly
5. Submit a pull request

## Support

For issues, questions, or feature requests:

1. Check existing GitHub issues
2. Review troubleshooting section
3. Create a new issue with details

## License

MIT License - See LICENSE file

## Acknowledgments

- [TrueLayer](https://truelayer.com/) - Banking API
- [Firefly III](https://www.firefly-iii.org/) - Personal finance manager
- [FastAPI](https://fastapi.tiangolo.com/) - Web framework

---

**Made with ❤️ for better personal finance tracking**
