# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

ArcGIS Custom Data Feed (CDF) provider that connects Databricks tables to ArcGIS Server as Feature Services. It's a Node.js plugin that runs inside ArcGIS Server's CDF runtime — not a standalone server.

Two backends: **Lakehouse** (Databricks SQL Warehouse, read-only, large-scale) and **Lakebase** (Databricks managed PostgreSQL + PostGIS, read+write, low-latency).

## Commands

```bash
# Install dependencies
cd nodejs-provider && npm install

# Run all tests (649 tests, ~11s)
cd nodejs-provider && npm test

# Run a single test file
cd nodejs-provider && npx mocha test/sql.test.js --timeout 5000

# Run tests matching a pattern
cd nodejs-provider && npx mocha test/model.test.js --timeout 5000 --grep "editData"
```

No build step — plain Node.js, no transpilation. No linter configured.

## Architecture

### Entry point and routing

`src/index.js` registers the provider with ArcGIS CDF runtime. `src/model.js` is the core — it implements the CDF interface methods: `getData`, `editData`, `authorize`, `getMetadata`.

**Backend routing in model.js:** if `req.params.lakebaseHost` is set, route to Lakebase (PostgreSQL); otherwise route to Lakehouse (Databricks SQL). Editing always goes through Lakebase.

### Module organization (`src/modules/`)

Modules split by backend. Import from `modules/index.js` (the barrel export), not individual files.

**Lakehouse (Databricks SQL):**
| Module | Purpose |
|--------|---------|
| `sql.js` | Builds SELECT queries from ArcGIS query params (where, objectIds, geometry, outFields, pagination, time, orderBy, distinct) |
| `geometry.js` | Spatial filter construction; DE-9IM compound expressions for ST_Overlaps and ST_Crosses (Databricks lacks these natively) |
| `geometryFormat.js` | Handles 4 geometry storage formats (WKT, WKB, GeoJSON, native GEOMETRY); auto-detects from column name or explicit config |
| `connectionPool.js` | Databricks SQL connection pool with min/max sizing, idle cleanup, wait queue with timeout |

**Lakebase (PostgreSQL + PostGIS):**
| Module | Purpose |
|--------|---------|
| `lakebaseQuery.js` | Builds PostGIS SELECT queries with parameterized `$1, $2` placeholders; all 6 spatial predicates native |
| `lakebasePool.js` | pg connection pool; mints OAuth tokens via `/api/2.0/database/credentials` (Provisioned) or `/api/2.0/postgres/credentials` (Autoscaling); 5-min refresh buffer before expiry |
| `editSql.js` | INSERT/UPDATE/DELETE SQL builders for applyEdits; parameterized; geometry converted Esri→GeoJSON→PostGIS |

**Shared:**
| Module | Purpose |
|--------|---------|
| `translate.js` | Row data → GeoJSON FeatureCollection; parses geometry JSON, casts BIGINT IDs via `Number()`; optionally drops 0/NULL ids |
| `runtimeIdCheck.js` | Detects whether this server's CDF runtime rejects responses containing a 0/NULL id (12.1 does, 12.0 doesn't) |
| `sanitize.js` | SQL injection prevention: `validateFieldName`, `validateIdentifier`, `escapeSqlString`, `checkWhereClauseSafety`, `validateInteger` |
| `filters.js` | Generates `filtersApplied` metadata object for CDF runtime |
| `auditLog.js` | Optional JSON-lines audit logging (enabled via `ENABLE_AUDIT_LOG=true`) |
| `oauthToken.js` | Service principal tokens from `/oidc/v1/token` limited to one scope (`sql` for the warehouse, `postgres` for Lakebase APIs); cached per scope, 5-min refresh buffer |

### Critical behavioral contracts

**SQL injection — two different strategies:**
- **Lakehouse** uses string interpolation. All user inputs MUST go through `sanitize.js` before interpolation. `checkWhereClauseSafety()` blocks DDL/DML keywords (DROP, DELETE, CREATE, INSERT, UPDATE, ALTER, TRUNCATE, GRANT, REVOKE, EXEC, EXECUTE, MERGE, UNION, SELECT, INTO), semicolons, subqueries `(SELECT`, and SQL comments (`--`, `/* */`). Word-boundary matching prevents false positives on column names like `updated_at`.
- **Lakebase** uses parameterized queries (`$1, $2`). Identifiers are validated but not parameterized (correct per SQL spec). WHERE clause from user still goes through `checkWhereClauseSafety()` since it's interpolated as raw text.

**Geometry type names:** `inferGeometryType()` must return GeoJSON type names (`LineString`, `Polygon`), NOT Esri type names (`Polyline`). The CDF FeatureServer handles Esri mapping. This was a bug that was fixed.

**ID field handling:**
- Databricks BIGINT returns as string — `translate.js` casts via `Number()`. Max valid OBJECTID is 2,147,483,647 (32-bit signed int).
- Above 2^53 − 1 `Number()` rounds, so neighbouring ids collapse (verified live). Guards: objectIds lookups drop unsafe ids (empty match, not a wrong one); edits refuse them per row (1019/1018) before any SQL; `translate.js` logs one error per table+field. Drawing is unaffected. Ids between 2^31 and 2^53 work (only a harmless warning).
- Ids of 0, NULL or non-numbers: ArcGIS **12.1**'s runtime (winnow `transform-to-esri-properties.js`) checks `!properties[idField]` and 500s the WHOLE response ("idField is set to … but it does not exist as a property on all features"), so one id-0 row blanked every page/tile containing it. 12.0 has no such check and serves them. `translateToGeoJSON(…, { dropFalsyIds })` drops them (one error per table+field) only when `model.js` passes `!isMetadataRequest && runtimeRejectsFalsyIds()` (`runtimeIdCheck.js` looks for that file + the falsy test next to the provider; `CDF_DROP_FALSY_IDS=true|false` overrides). **Never drop on layer info:** the runtime (`extract-dataset-metadata.js`) picks the layer's id field from `features[0]` of the 1-row layer-info response and falls back to a generated `OBJECTID` the table doesn't have when it's missing — 1.2.2 dropped unconditionally and broke a live layer that way. Negative ids are kept (truthy; range warning only).
- `idField` is always included in SELECT even if not in `outFields` (CDF runtime needs it for OBJECTID).
- In edits: INSERT skips idField (auto-generated by DB), UPDATE requires it in attributes (for WHERE clause), DELETE takes array of IDs.

**Pagination:** Both backends fetch `resultRecordCount + 1` rows to detect `exceededTransferLimit`, then pop the extra row before returning.

**CDF runtime compatibility:** `authorize()` and `editData()` support both calling conventions — 11.4 callback pattern `(req, callback)` and 12.0 async pattern (return/throw). `getData()` uses callback pattern (both versions).

**Config layering** (2 config surfaces for users):
- `.databrickscfg` — the one credentials file users author (auto-found at `~/.databrickscfg`, then `/home/arcgis/.databrickscfg`); profiles = workspaces. Profiles can also be `[NAME]` sections in the provider's own `.env` (packaged in the `.cdpk`, so every machine gets them; same INI format; `.databrickscfg` wins on a name clash). Only the lines above the `.env`'s first section are loaded as env vars (`envVarsPart`); section keys never reach `process.env`. Optional env/tuning (pool sizes, timeouts, `DATABRICKS_CONFIG_FILE` override) go in ArcGIS's `init_user_param.sh`.
- A bad line fails only the profiles it can affect (`parseIni` marks them; they throw a 400 when resolved), not every service: inside a section that profile, above the first section every profile in that file (the `.env`'s env-var part ends there). An indented line without `=` continues the previous value (configparser style, e.g. `scopes = sql,` + `  postgres`).
- `req.params` (per-service) — Table name, geometry column, idField, maxRecordCount, srid, lakebase settings. Set during `createService`. Overrides env var defaults.

### Spatial filter handling differences

**Lakehouse** (`geometry.js`):
- Converts Esri geometry formats (envelope, point, polygon, polyline) → GeoJSON → `ST_GeomFromGeoJSON()`
- ST_Intersects, ST_Contains, ST_Within, ST_Touches are native
- ST_Overlaps uses 5-condition DE-9IM compound: `ST_Dimension(A) = ST_Dimension(B) AND ST_Intersects AND NOT ST_Covers(A,B) AND NOT ST_Covers(B,A) AND NOT ST_Touches`
- ST_Crosses uses 5-condition DE-9IM compound with `ST_Intersection` dimension check (computationally heavy)
- CRS transformation: if `inSR` differs from `dbSR`, applies `ST_SetSRID()` then `ST_Transform()`

**Lakebase** (`lakebaseQuery.js`):
- All 6 spatial predicates are native PostGIS functions (no DE-9IM workarounds needed)
- Geometry filter is parameterized (`$N` placeholder with JSON string value)
- Same CRS transformation logic via `ST_Transform()`

### Geometry format handling (Lakehouse only)

`geometryFormat.js` has two-tier detection:
1. **Explicit config** (preferred): `geometryFormat` service parameter set to WKT/WKB/GEOJSON/GEOMETRY
2. **Name-based fallback**: column name containing `wkt`→WKT, `wkb`→WKB, `geojson`→GeoJSON, else→native GEOMETRY

Each format wraps differently:
- WKT: `ST_GeomFromText(col, srid)`
- WKB: `ST_GeomFromWKB(col, srid)`
- GeoJSON: `ST_GeomFromGeoJSON(col)` — does NOT accept SRID parameter (hardcodes 4326)
- GEOMETRY: uses column directly

### OAuth token lifecycle (Lakebase)

`lakebasePool.js` manages auto-refreshing tokens:
1. If `LAKEBASE_PASSWORD` env var is set, uses it as static credential (no refresh)
2. Otherwise: looks the host up as a Provisioned instance (`/api/2.0/database/instances` → `/api/2.0/database/credentials`); if absent, scans Autoscaling `/api/2.0/postgres/projects` → `/api/2.0/postgres/{project}/branches` → `/api/2.0/postgres/{branch}/endpoints` (paginated, cached per workspace+host) and mints via `POST /api/2.0/postgres/credentials {"endpoint": name}` (`expire_time`). Both tiers use `ep-*` hostnames, so the host alone can't pick the tier. `LAKEBASE_ENDPOINT_NAME` skips the scan only if that endpoint serves the host; `LAKEBASE_INSTANCE_NAME` is the last fallback.
   - pg user: per-service user → `LAKEBASE_USER` when `LAKEBASE_PASSWORD` is set (a native password role is any name, not the workspace identity) → SP client id (OAuth M2M) → `LAKEBASE_USER` → PAT owner from SCIM `/Me` (PAT profiles) → `'databricks'`.
3. Tokens refresh proactively 5 minutes before expiry
4. On auth errors from idle pool clients, pool is destroyed and recreated on next request
5. Pool keyed by `"host:port/database"` — one pool per unique connection string

### Edit flow (Lakebase only)

`model.js editData()`:
- Processes adds, updates, deletes sequentially
- `deletes` is normalized by `normalizeDeleteIds`: the runtime passes it as the REST parameter arrives (a number, `"1,2"`, `"[1,2]"`) — not only an array. Treating it as an array silently dropped every delete from Pro/Field Maps/JS SDK.
- `rollbackOnFailure=true`: wraps all ops in BEGIN/COMMIT with ROLLBACK on any failure (uses `pool.connect()` for dedicated client)
- Error codes follow Esri convention: 1003=rolled back, 1017=insert failure, 1018=delete failure, 1019=update failure
- DELETE uses `RETURNING idField` to identify which rows were actually deleted vs not found

## Testing

Tests use mocha + chai + proxyquire. **proxyquire stubs `connectionPool` and `lakebasePool`** so tests never make real database connections.

**649 tests across 23 files:**
| File | Count | Tests |
|------|-------|-------|
| `model.test.js` | 135 | Auth, getData routing, editData (CRUD + transactions, date columns), field extraction (nullable), connection release |
| `sanitize.test.js` | 79 | Field/identifier validation, SQL escaping, WHERE safety, injection vectors |
| `lakebaseQuery.test.js` | 59 | PostGIS SQL building, parameterized queries, spatial predicates, CRS transform |
| `sql.test.js` | 43 | Databricks SQL building, pagination, filtering, injection protection, returnIds ceiling SQL |
| `geometryFormat.test.js` | 40 | Format detection, WKT/WKB/GeoJSON/GEOMETRY expressions |
| `editSql.test.js` | 38 | INSERT/UPDATE/DELETE SQL, geometry conversion, parameterization, epoch-ms dates → timestamps |
| `geometry.test.js` | 27 | Spatial relations, DE-9IM, Esri format conversion, CRS handling |
| `workspaceResolver.test.js` | 45 | `.databrickscfg` and `.env` [PROFILE] resolution → workspace + auth config |
| `translate.test.js` | 23 | Row→GeoJSON, invalid geometry handling, ID casting, opt-in drop of 0/NULL ids, antimeridian |
| `runtimeIdCheck.test.js` | 6 | 12.1 strict-id-check detection, relaxed/unreadable file, env override |
| `cloudFetch.test.js` | 13 | CloudFetch-off statement options, crash repro regression |
| `extent.test.js` | 21 | Spatial extent cache/TTLs, de-dupe, own-connection, budget-bounded borrow, detached cleanup, world-extent fallback, token on layer info |
| `filters.test.js` | 15 | filtersApplied flags, distinct bypass, combined filters |
| `clientGone.test.js` | 8 | Client-abort cancel, tile timeout, single-response guarantee |
| `esriGeometry.test.js` | 9 | Esri geometry → GeoJSON conversion |
| `timeExtent.test.js` | 11 | Time extent cache, parallel extents, background continuation |
| `version.test.js` | 10 | Provider version reporting |
| `connectionPool.test.js` | 22 | Databricks SQL pool sizing, idle cleanup, wait queue, creation cap, warm-up serves waiters, sql-scoped SP auth, 403 cause from REST (single-flight) |
| `scale.test.js` | 4 | minScale parameter parsing/advertising |
| `lakebaseCredentials.test.js` | 31 | Provisioned vs Autoscaling minting, pagination, caching, fallbacks, endpoint override, pg user, postgres scope |
| `oauthToken.test.js` | 7 | SP token per scope, cache/refresh/single-flight, invalid_scope fallback, no retry on access_denied |
| `lakebasePool.test.js` | 2 | Pool keying basics |
| `cdconfig.test.js` | 1 | Publish-form line length (Server Manager renders each parameter on one nowrap line) |

Test file → source file mapping is 1:1 (e.g., `test/sql.test.js` tests `src/modules/sql.js`). Exceptions: `model.test.js` tests the full `model.js` including getData/editData integration; `cdconfig.test.js` checks the manifest.

### model.test.js setup pattern

Copy this when adding model tests. model.js validates env vars on `require()`, so they must be set in `before()`:

```js
const proxyquire = require("proxyquire").noCallThru();

// Stubs prevent real DB connections
const connectionPoolStub = {
  initializePool: () => {},
  getPool: () => ({
    acquire: async () => ({
      id: "test-conn",
      session: {
        executeStatement: async () => ({
          fetchAll: async () => [],
          close: async () => {},
        }),
      },
    }),
    release: () => {},
  }),
  shutdownPool: async () => {},
};

// Lakebase stub supports configurable results + query logging
let lakebaseQueryResult = { rows: [] };
let lakebaseQueryLog = [];
const queryFn = async (sql, params) => {
  lakebaseQueryLog.push({ sql, params });
  let raw;
  if (Array.isArray(lakebaseQueryResult)) {
    raw = lakebaseQueryResult.shift() || { rows: [] }; // queue pattern for multi-step tests
  } else {
    raw = lakebaseQueryResult;
  }
  return { ...raw, rowCount: raw.rowCount ?? (raw.rows?.length || 0) };
};
const lakebasePoolStub = {
  getLakebasePool: async () => ({
    query: queryFn,
    connect: async () => ({ query: queryFn, release: () => {} }),
  }),
  shutdownLakebasePools: async () => {},
};

before(() => {
  process.env.DATABRICKS_SERVER_HOSTNAME = "test-host.databricks.com";
  process.env.DATABRICKS_HTTP_PATH = "/sql/1.0/endpoints/test";
  process.env.DATABRICKS_ACCESS_TOKEN = "test-token";
  process.env.LAKEBASE_PASSWORD = "test-lakebase-password";

  Model = proxyquire("../src/model", {
    "./modules/connectionPool": connectionPoolStub,
    "./modules/lakebasePool": lakebasePoolStub,
    dotenv: { config: () => {} },
  });
});
```

**Key testing patterns:**
- Lakebase result queue: set `lakebaseQueryResult = [result1, result2, ...]` and each `queryFn` call consumes one via `.shift()`
- `lakebaseQueryLog` captures all executed SQL+params for assertions
- Module-level tests use `build()` helper functions with spread-override defaults to reduce boilerplate
- No shared test utilities — helpers are defined inline per test file

### Test assertion patterns

```js
// SQL output checks
expect(sql).to.include("ST_Intersects(");
expect(sql).to.include("LIMIT 2001");            // fetchSize + 1
expect(sql).to.not.include("ST_Transform");       // same SRID, no transform

// Parameterized query checks
expect(params).to.deep.equal([1, 2, 3]);
expect(params).to.have.lengthOf(3);

// Sanitization checks — valid returns value, invalid throws
expect(validateFieldName("name")).to.equal("name");
expect(() => validateIdentifier("name;DROP")).to.throw(/Invalid/);
expect(() => checkWhereClauseSafety("1=1; DROP TABLE x")).to.throw();
```

## Service parameters

**Keep each `label (description)` under 115 characters** (`test/cdconfig.test.js`). Server Manager's publish form renders every parameter as one `nowrap` line with the input after it: the long descriptions written for Portal's ⓘ tooltips widened the dialog to ~4,200 px and pushed every input off-screen. Detailed guidance lives in the README.

Defined in `cdconfig.json` (16 parameters, including optional `minScale`). When creating a service via Admin REST API, all must be included — use empty strings for unused ones. The presence of `lakebaseHost` determines backend routing. `maxRecordCount` and `srid` can be set per-service (fallback: env var, then 2000/4326 defaults).

## Files to know about

- `cdconfig.json` — Provider manifest registered with ArcGIS Server. `editingEnabled: true` enables the `editData()` interface at the provider level. `arcgisVersion: "12.0.0"` targets the 12.0 manifest format, but CDF itself works on 11.4+ (11.4 added `applyEdits` editing, 12.0 added the `editingEnabled` property).
- `.databrickscfg` — the credentials file the provider reads (auto-found at `~` or `/home/arcgis`); profiles are workspaces. Env/tuning overrides go in `init_user_param.sh`.

## Gotchas discovered during audit

- **Client WHERE is parenthesized** before the time/geometry/objectId filters are ANDed on (both backends). Unwrapped, `a OR b` let those filters apply to `b` only — on a 28B-row table that was a near-full scan per request, which filled the connection pool and made every service on the box hang.
- **Metadata extents run in PARALLEL on borrowed connections (v1.1.7)** (`model.js` `getLayerExtent`/`getLayerTimeExtent`): the spatial (`ST_Envelope_Agg`) and time extents used to run sequentially on the request's own connection — two stacked 10 s budgets plus awaited cancel/close round-trips made cold-cache metadata take 15–21 s live. Now each extent borrows its own pooled connection and both run via `Promise.all`, and the ENTIRE path (borrow → statement open → fetch) races `CDF_EXTENT_WAIT_MS` — a queued borrow can't stall the response past the budget (pool-saturation hold-and-wait was the round-1 review's main catch). Cleanup (cancel/close/release) is fire-and-forget (`_releaseExtentConnection`); a failed `close()` releases with `{destroy: true}` so a session in unknown state is never recycled. A spatial-extent timeout negatively caches for `CDF_EXTENT_RETRY_MS` (1 h) and, if the borrow was still queued, the late-granted connection skips opening the statement (`abandoned` flag) and just returns to the pool. Success caches 24 h (`CDF_EXTENT_CACHE_MS`); non-timeout errors 1 min (`CDF_EXTENT_ERROR_RETRY_MS`). Concurrent cold-cache requests share one in-flight query per cache key (so a burst costs at most one extra connection per extent per table). Cache keys include the pool identity (workspace|warehouse). Cancelled ops' `fetchAll()` rejections are sunk (`.catch`) to avoid unhandled rejections.
- **World-extent fallback** (v1.1.8): when the spatial extent timed out or failed (cache entry `unknown: true`), metadata advertises the whole world in the table's WKID (4326: ±180/±90; 3857/102100/102113/900913: ±20037508.34) instead of omitting `extent`. Omitted, the runtime derives the extent from the response's few rows (seen live: a global 28B-row table advertised one point in Hawaii, so "Zoom to layer" landed there). Applied only at metadata assembly, never cached, so the hourly retry still replaces it with the real extent. Not used for other WKIDs (no meaningful world box), for a table whose aggregate answered NULL (known-empty), or on query responses.
- **Metadata vs data requests** (v1.2.0, `NON_QUERY_PARAMS` in `model.js`): a request is metadata when every query parameter is `f`, `token`, `callback`, `_`, `_ts`, `returnUpdates` or `returnAdvancedSymbols` (the runtime passes the same params for layer info and `/query`, so there is no route to key on). Before 1.2.0 any second parameter made it a data request, so on a secured or federated server (`?f=json&token=...` from Map Viewer/JS SDK) layer info fetched a full page (15,000 rows from the 28B-row table), computed no extent, and the runtime advertised a box derived from those rows. Seen live on 34.x; anonymous clients and header tokens (`X-Esri-Authorization`) were unaffected, which is why earlier checks passed.
- **Extra GEOMETRY/GEOGRAPHY/VARIANT/complex columns** (verified live 2026-10-14, @databricks/sql 1.12.0, arclake `atrivedi.cdf_demo.cdf_edge_types`, `testimages/edge/edge_types.js`): `SELECT * EXCEPT (geom)` returns them raw and nothing errors. Second GEOMETRY and GEOGRAPHY → EWKT strings (`SRID=4326;...`); VARIANT → JSON string; STRUCT/MAP → objects, ARRAY → arrays, BINARY → Buffer (all typed `esriFieldTypeString`, so clients see `[object Object]`/JSON); DECIMAL → number; TIMESTAMP_NTZ → Date read as UTC. New ST_ functions need no driver change (they run on the warehouse). Fix for messy columns = publish a view that drops/converts them. Re-run the script after any driver upgrade.
- **Scopes and entitlements, no `all-apis`** (v1.2.1, `oauthToken.js`; verified live 2026-10-15 on arclake with throwaway SPs, `testimages/scope/`): @databricks/sql 1.12.0's own M2M flow always requests `all-apis` (`OAuthManager.getScopes`), so an SP secret limited to `sql` failed (`Scopes 'all-apis' are not assigned`). The pool now authenticates SPs with `authType: 'custom'` and our own `scope=sql` token (the driver calls `authenticate()` before every request, so refresh is ours), and Lakebase REST calls use `scope=postgres` (covers `/api/2.0/database/*` and `/postgres/*`). An `invalid_scope` reply falls back to `all-apis`; `access_denied` doesn't. Needed: scopes `sql` (+ `postgres` for Lakebase), for PATs and SP secrets alike; entitlements **Databricks SQL access** (+ **Workspace access** for Lakebase). Without Databricks SQL access every scope fails with the driver's opaque `bad HTTP status code: 403` (only the REST API names the entitlement), so on a 403 `connectionPool` asks `/api/2.0/sql/warehouses/<id>` with the same token (once a minute) and appends Databricks' message, e.g. `Source IP address: … is blocked by Databricks IP ACL` (verified live on a new box), else a generic hint. `offline_access` is not a valid SP scope. The Databricks CLI (helper scripts) also defaults to `all-apis` and can't log in with a limited secret unless the profile has `scopes = sql, postgres` (verified live; the provider ignores the key, `configure-databricks.sh` writes it). This also bypasses the driver's OAuth host allowlist for SPs (the GovCloud `.mil`/`.us` patch is still applied but no longer on the SP path).
- **PBF always on** (v1.1.5): `supportedQueryFormats` is never set, so the runtime advertises `JSON,geojson,PBF`. Verified on 12.1.0 (correct quantization transform, same features as JSON). The old `enablePbf` parameter was removed from `cdconfig.json` — verified live that services which had it stored still load (ArcGIS ignores the now-undeclared value), so nothing in `model.js` reads it.
- **Time extent** (v1.1.5, reworked v1.1.7): `timeInfo.timeExtent` = min/max of `timeColumn`, cached/de-duped/time-boxed. When it exceeds `CDF_EXTENT_WAIT_MS` the SAME query keeps running in the background on its dedicated borrowed connection (up to `CDF_TIME_EXTENT_BG_MS` = 120 s) — it is NOT cancelled and re-run; only a query that also blows the background cap is cancelled and negatively cached for 1 h. Without a `timeColumn`, Map Viewer requests all dates per tile — the wizard pushes publishers to set one; the provider logs a one-time warning.
- **CloudFetch off** (`statementOptions()` in `model.js`): every `executeStatement` passes `useCloudFetch: false` unless `DATABRICKS_USE_CLOUDFETCH=true`. With it on, a host that can't reach the workspace's storage gets a 403 per download, and @databricks/sql 1.12.0's `CloudFetchResultHandler.fetchNext()` awaits only the first of up to 10 concurrent downloads; the rest reject unhandled and Node exits the whole CDF process (seen 2026-10-07; `testing/repro-cloudfetch-unhandled.js`). Per statement on purpose: the 1.12.0 `DBSQLClient` constructor ignores a config argument. Driver pinned to exactly 1.12.0. Measured from a laptop: CDF-sized pages (≤50K rows) never used CloudFetch; inline was as fast at 300K–1M rows (`testing/live-cloudfetch-check.js`).
- **Tile timeout + single response** (`model.js` Lakehouse path): `resultType=tile` statements are cancelled after `DATABRICKS_TILE_QUERY_TIMEOUT` (ms, default 30000) by a provider timer, through the same cancel used when the client goes away (`req.res` `close`). ArcGIS Server was verified live NOT to pass browser aborts to the CDF, so the timer is what frees connections. Our cancel is awaited before the session is closed/reused, and a failed cancel destroys the session. `respond()` guarantees one callback even if the callback throws.
- **`minScale`** (`modules/scale.js`): optional service parameter, a scale or `zoom N`; advertised in layer metadata (the runtime's `FeatureLayerMetadata` copies `metadata.minScale`). Malformed values are logged once and ignored.
- **Pool connections are created checked out** (`createConnection({ inUse: true })`) so a connection that joins `this.pool` before its caller's `await` resumes can't be taken by another `acquire()`. A failed `openSession` closes the client in the `catch` so a connected-but-sessionless socket isn't leaked.
- **`returnIdsOnly` ceiling** (`DATABRICKS_MAX_RETURN_IDS`, default 500000; `0` disables): `returnIdsOnly` has no page LIMIT (clients want every id), so `buildSqlQuery` bounds it to `maxReturnIds + 1` and `model.js` errors (actionable message) if the set exceeds the ceiling instead of returning a truncated id set. Protects box memory now that CloudFetch is off (an unbounded ids-only query returned 1.95M ids / ~559 MB on the box).
- **Antimeridian** (v1.1.5): `translate.js` `normalizeAntimeridian` unwraps 4326 lines/polygons whose longitude span > 180° (not poleward of ±85°), per polygon (holes follow the outer ring).
- **Lakebase identifiers are lowercased** (`model.js` Lakebase paths + `getMetadata`): SQL uses unquoted identifiers, which Postgres folds to lowercase, so result rows are keyed lowercase. An idField configured as `OBJECTID` used to break reads, adds (`objectId: NaN`) and deletes ("not found").
- **Editing is opt-in (`editingEnabled=true` only)** (`editingAllowed` in `model.js`): `editData` refuses (400) and metadata advertises no templates/editable fields unless the service's `editingEnabled` is `true`. cdconfig's provider-level `editingEnabled: true` turns `editData` on for every service, and the publish form says "Enter - for read-only", which `normalizeServiceParams` turns into unset; up to v1.2.4 unset counted as editable, so a Lakebase service published with `-` accepted edits. Services meant to be editable must have `true`.
- **WHERE parentheses must balance** (`sanitize.js`, outside quoted spans): `1=1) OR (1=1` would close the `(where)` wrapper and drop the ANDed filters. Backslash escapes count only on the Lakehouse path (`backslashEscapes: true`); Postgres treats `\` as a literal. String forms the scanner can't follow are rejected: Databricks raw strings `r'…'`, Postgres `E'…'` and `$$…$$`/`$tag$`, and an unterminated quote (verified live: `r'\' = r'\' ) OR (1=1 AND b = r'\'` returned 10 of 10 rows with `AND id < 0` appended).
- **Lakebase edits from ArcGIS Pro (v1.2.4)** (`editSql.js` `toPgValue`, `model.js` `lakebaseDateColumns` + `extractFields`): Esri clients send dates as epoch ms, and Pro sends a value for every field. A bare number into a `timestamptz` parameter fails ("time zone displacement out of range"), so editData looks up the table's date/timestamp columns (information_schema, cached 10 min; a failed lookup leaves edits unchanged) and converts numeric values for them to ISO timestamps. Fields without a `nullable` flag were reported as required, so Pro filled an empty date with 1899-12-30 (-2209161600000); non-id fields are now `nullable: true`. Seen live 2026-11-24 with Pro 3.8 on 34.x `contacts_of_interest`. Map Viewer never hit it (its form leaves unset fields out).
- **WHERE safety ignores quoted text (v1.2.4)** (`sanitize.js` `checkWhereClauseSafety`): the keyword, subquery, `;` and comment checks run on the clause with string literals and quoted identifiers blanked out, using the same quote scanner as the parenthesis check (backslash escapes only on Databricks, never Postgres). Before, `contact_name = 'X (delete me)'` was rejected as keyword "delete". When the scan stops early (r'...', E'...', $$, a closing `)` past the wrapper), the rest counts as code.
- **Lakebase hardening**: one response per request (`respond` guard, as Lakehouse), `SET statement_timeout` on each new client (not the startup parameter, which poolers can reject), REST socket timeouts, token refresh doesn't await the old pool's `end()`, Esri Web Mercator codes (102100/102113/900913) mapped to 3857 before `ST_Transform`, and the filter geometry's own SR (or the Mercator heuristic) used when there is no `inSR`.
- **`resultRecordCount` is capped** to `maxRecordCountPerPage` (default 2000) in both Lakehouse and Lakebase paths. Users cannot request unbounded result sets.
- **Lakebase SSL**: `LAKEBASE_SSL_VERIFY` defaults to `false` (accepts any cert). The Databricks API helper also skips cert verification (`rejectUnauthorized: false`). Fine for Databricks-issued certs, but be aware in custom PKI environments.
- **Operation cleanup in model.js**: the main query operation is closed in getData's finally (destroying the connection if the query failed); extent operations are cleaned up detached by `_releaseExtentConnection` (never on the response path — see the v1.1.7 parallel-extents entry). Each failure path cleans up independently so one failure doesn't prevent the other from being cleaned up.
- **`lakebasePool.js` token refresh**: Two concurrent requests can both see expired token and both refresh. This is benign in Node.js (single-threaded) — worst case is one wasted API call. NOT a race condition.
- **connectionPool.js concurrency**: `acquire()` marking an idle connection `inUse` is atomic within a tick, but *creating* one is not — `createConnection()` awaits connect/openSession before pushing to `this.pool`, so concurrent acquires all saw room and opened more than `max` (seen live: `active: 12/10`). `this.creating` counts in-flight opens against `max` (test: 15 concurrent acquires → exactly 10 opened).
- **Statement timeout on SQL warehouses**: the driver's per-statement `queryTimeout` only applies to compute clusters; warehouses ignored it (tile queries ran 6–7 min). Every session is opened with `STATEMENT_TIMEOUT` (seconds) derived from `DATABRICKS_QUERY_TIMEOUT` (ms, default 120000). Verified live: `Statement has timed out after 5 seconds.`
- **No ORDER BY on feature tiles**: `resultType=tile` without `resultOffset` skips `orderByFields` in both SQL builders. Map Viewer sends `orderByFields=<objectId> ASC` on every tile; the sort cost 33.1 s vs 2.2 s per ten-year US tile on the 28B-row table.
