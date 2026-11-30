# CoinStats for Securo

Sync each connected CoinStats portfolio into Securo as one USD asset.
The plugin sums each priced coin's balance times its USD quote.
Securo records the asset's value and handles currency conversion.

The plugin uses the Python standard library and targets Securo 0.23.0 or later.
It syncs on a 12-hour interval and supports **Sync now**.

## Install with a local catalog

You need a Securo instance that can run code plugins and a CoinStats
[API key](https://openapi.coinstats.app). Use one of these connection fields.

- **CoinStats portfolio ID** for a portfolio you own. Get the ID from
  [Get Portfolio List](https://coinstats.app/api-docs/openapi/get-portfolio-list)
  using the same API key. A saved portfolio ID selects private access.
- **CoinStats share token** for a shared portfolio. The share link needs to grant
  access to balances. [Share token authentication](https://coinstats.app/api-docs/sharetoken)

From this plugin folder, build and serve a local catalog.

```sh
coinstats_catalog_dir=$(mktemp -d -t securo-coinstats)
git clone --depth 1 https://github.com/securo-finance/plugins "$coinstats_catalog_dir/indexer"
python3 "$coinstats_catalog_dir/indexer/build_index.py" local "$PWD" --out "$coinstats_catalog_dir/site"
python3 -m http.server 8787 --bind 127.0.0.1 --directory "$coinstats_catalog_dir/site"
```

Keep the catalog server running and add these settings to Securo's `.env` for
Docker on macOS. Generate two separate random values with
`openssl rand -hex 32` and use them for the runner token and egress secret.

```dotenv
PLUGINS_ENABLED=true
PLUGINS_INDEX_URL=http://host.docker.internal:8787/v1/index.json
PLUGINS_RUNNER_URL=http://plugins-runner:8090
PLUGINS_RUNNER_TOKEN=<first-random-value>
PLUGINS_EGRESS_SECRET=<second-random-value>
```

From the Securo folder, run `docker compose --profile plugins up -d`.
Install **CoinStats** from the catalog as a workspace owner or manager.
Open **Connections**, add your API key and portfolio ID or share token, then
click **Sync now**. Check **Assets** (**Patrimônio** in Portuguese) for the
portfolio. To see several brokers separately, add a connection for each ID
and enter a **Portfolio display name** for each one. Securo uses that name for
the holding and its wallet.
Keep the credentials in Securo's connection form. The catalog packages the
contents of the plugin folder.

After changing the plugin, rebuild the catalog and update the plugin in
Securo. To remove it, open **Workspace Settings → Plugins**. Restore the
previous `PLUGINS_INDEX_URL` to return to your usual catalog.

See the [Securo code plugin guide](https://docs.usesecuro.com/docs/features/plugins/code)
for the runner setup and logs.

## Sync behavior

- Every sync reads the full paginated portfolio. A confirmed empty portfolio
  records a zero value for the same asset.
- A sync includes balances with usable USD quotes. If a nonempty portfolio
  has no usable quotes, or a page fails, Securo keeps the previous value.
- If CoinStats denies access, update the credentials in the connection form.
  If CoinStats rate limits the request, Securo retries on its normal schedule.

## Run the tests

```sh
python3 -m unittest discover -s tests -v
```
