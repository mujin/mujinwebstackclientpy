# Changelog

## 1.3.4 (2026-12-24)

- A request retried after its JSON web token was rejected now sends the whole body again. File
  objects were already read to their end by the first attempt, so `UploadFile` and `UploadFiles`
  could upload empty files. Files are now rewound before the retry, and a body that can only be read
  once, such as a generator, is not retried: the 401 is returned and the next request uses basic auth.
- A token rejected for several threads at once no longer fails some of their calls. `Request` retried
  only while a token was still cached, so a thread whose 401 arrived after another thread cleared it
  got the 401 back. Both `Request` and `CallGraphAPI` now decide from the credentials the rejected
  request sent, including the `jwttoken` cookie, and retry once.
- Dropping a rejected token is now done under a lock, so two threads can no longer raise `KeyError`
  by removing the same cookie, and the token is read once when building the `Authorization` header, so
  a concurrent clear can no longer send `Bearer None`.

## 1.3.3 (2026-12-09)

- Build with the setuptools helpers from `mujinbuildcommon` instead of importing them through
  `mujincommon`, which is often not installed yet when this package builds. The build then fell back
  to plain setuptools and left out the compiled translations. Under jhbuild a missing
  `mujinbuildcommon` is now a build error; other builds still fall back to plain setuptools.

## 1.3.2 (2026-11-26)

- A cached JSON web token that the controller no longer accepts is now renewed for graph queries and
  subscriptions. The token is rejected once a different controller answers at the same URL, for
  example after a cluster failover. `Request` already renewed it on a 401, but the graph API reports
  the rejection as an `unauthorized` error in a 200 response, and the subscription websocket closes
  with code 4401, so neither path renewed it. Every later graph query and subscription then failed
  until the process restarted, even though the username and password were still valid.
  `CallGraphAPI` now drops the rejected token and retries once with basic auth, and a 4401 close drops
  it before subscribers are notified, so they resubscribe with basic auth.
- Renewing a rejected token also drops it from the session's `jwttoken` cookie. Webstack reads that
  cookie when no bearer token is sent, and rejects a request carrying an invalid token without trying
  basic auth, so a retry that still carried the cookie failed the same way.

## 1.3.1 (2026-11-16)

- A failed GraphQL endpoint probe when opening the subscription websocket no longer leaves reference
  cycles behind. The tracebacks of the `requests`/`urllib3` exception chain kept their frames alive,
  and those frames held the session, its adapters and the exceptions themselves, so every failed
  probe (for example while the webstack is still starting up) produced garbage that only the cyclic
  GC could reclaim. The frames of the whole chain are now cleared once the failure has been logged.

## 1.3.0 (2026-11-12)

- Regenerated `webstackgraphclient.py` against the current webstack schema. It adds
  `LockEnvironment` and `UnlockEnvironment`, which lock an environment against modification and
  deletion until it is unlocked, along with the other queries and mutations webstack gained since
  the client was last generated against 3.4.1.
- Removed the schedule event methods (`CreateScheduleEvent`, `DeleteAllScheduleEvents`,
  `DeleteScheduleEvent`, `GetScheduleEvent`, `ListScheduleEventsWithInstances`,
  `ModifyScheduleEvent`) and `SubscribeCloudAgentState`. Webstack replaced schedules with calendar
  events and dropped cloud agent support, so these already failed against a current controller.

## 1.2.1 (2026-09-23)

- The `CreateLogEntries` annotation now says what the method accepts. The attachments of a log entry
  are optional, which the method already checks for. The log entries are only iterated over, never
  written to, so they are a `Sequence` rather than a `List`. A `List` would let the method put an
  element of its own into the caller's list, so a type checker only accepts one whose element type is
  the declared one, and turned away callers holding a list of perfectly good log entries.

## 1.2.0 (2026-09-10)

- Added `GetCertificate` and `UploadCertificate` for the webstack certificate API. `GetCertificate`
  returns the stored PEM chain and raises `APIServerError` when nothing is stored under that id; the
  private key is write only and never comes back. `UploadCertificate` creates or replaces a
  certificate from a PEM bundle of the chain and, optionally, its matching private key.
- `APICall` accepts `parseJsonResponse`, which returns the response body as `bytes` instead of
  decoding it as JSON. Endpoints that serve another content type on success, such as the certificate
  download, can now go through `APICall` and get its error handling; error responses are still
  decoded as JSON either way.

## 1.1.2 (2026-09-01)

- `LazyGraphQuery` no longer requests `meta.totalCount` on every graph list query. The count is
  fetched on demand by `len()`, `totalCount` and out-of-page indexing. A limit that fits one page
  is complete after the first call, truthiness and in-page indexing answer from the fetched page,
  and iteration stops on a short page. Return type unchanged. The v1 `LazyQuery` is untouched.

## 1.1.1 (2026-09-01)

- Encode `multipart/form-data` request bodies directly when every field holds in-memory data
  (`bytes`, `bytearray` or `str`), instead of letting `requests` build the body up in a `BytesIO`.
  Joining the parts sizes the body once and copies each field a single time, which noticeably
  reduces both time and peak memory when uploading large fields. Requests carrying file objects,
  an explicit `Content-Type`, or a separate `data` payload keep using `requests` as before.
- Request headers set by the client are now normalized to lower case. HTTP header names are
  case-insensitive, so servers see the same request, but callers that passed a header in a
  different case previously got it sent twice alongside the client default.

## 1.1.0 (2026-08-12)

- `CreateLogEntries` now accepts a payload that is already encoded as JSON `bytes` and sends those bytes
  as the request body unchanged. Callers that serialize an entry for their own reasons, such as validating
  it before upload, can pass the result through instead of encoding the same payload twice.

## 1.0.0 (2026-07-31)

- Use `msgspec` for all JSON encoding and decoding, with a `ujson` fallback for types `msgspec` cannot serialize natively (such as `numpy` scalars and arrays).
- Removed the `json` re-export from the `mujinwebstackclient` package. Import `msgspec` directly instead.

### Breaking changes

`msgspec` serializes several types differently from `ujson`, so request bodies containing any
of the following now go out on the wire in a different form. Callers that send these types
must check that the server side accepts the new encoding.

| Value | Previously (`ujson`) | Now (`msgspec`) |
| --- | --- | --- |
| `float('nan')`, `float('inf')`, `float('-inf')` | raised `OverflowError` | encoded as `null` |
| `datetime.datetime`, `datetime.date` | integer Unix timestamp, e.g. `1767323045` | RFC 3339 string, e.g. `"2026-01-02T03:04:05Z"` |
| `datetime.time`, `datetime.timedelta` | raised `OverflowError` | ISO 8601 string, e.g. `"01:02:03"`, `"PT90S"` |
| `bytes` | string of escaped code points, e.g. `"\u0000\u0001abc"` | base64 string, e.g. `"AAFhYmM="` |
| `bytearray` | array of integers, e.g. `[97,98,99]` | base64 string, e.g. `"YWJj"` |
| `uuid.UUID` | object of every attribute, e.g. `{"bytes":..., "hex":..., "int":1, ...}` | canonical string, e.g. `"00000000-0000-0000-0000-000000000001"` |
| `decimal.Decimal` | JSON number, e.g. `1.5` | string, e.g. `"1.5"` |
| `enum.Enum` | object, e.g. `{"name":"RED","value":"red"}` | the member value, e.g. `"red"` |
| `str` with non-ASCII characters | escaped code points, e.g. `"\u65e5\u672c"` | raw UTF-8 bytes, e.g. `"日本"` |

Both forms are valid JSON, but `Content-Type: application/json` carries no charset, so servers
must decode the body as UTF-8 (the RFC 8259 default).

The non-finite floats are the most dangerous of these: a `NaN` that used to fail loudly at
encode time is now silently sent as `null`.

Types `msgspec` cannot serialize natively (arbitrary objects, `numpy` values) still go through
`ujson`, so the old encoding continues to apply to anything nested inside them — a `datetime`
held as an attribute of a plain object is still encoded as an integer timestamp.

On the decoding side, a JSON number too large for a 64-bit float (e.g. `1e400`) now raises
`APIServerError` instead of decoding to `float('inf')`.

## 0.9.37 (2026-07-07)

- Support backup and restore accounts (users, groups, roles, permissions).

## 0.9.36 (2026-07-03)

- Support backup and restore grafana monitoring resources.

## 0.9.35 (2026-06-26)

- Do not send request body on GET/HEAD requests.

## 0.9.34 (2026-05-12)

- Support backup calendar, logs and stats.

## 0.9.33 (2026-05-11)

- Removed a deadlock that occurred when unsubscribing from an active subscription while a background thread attempted to acquire a subscription lock already held by the main subscribing thread.

## 0.9.32 (2026-04-02)

- Re-generate graph api.

## 0.9.31 (2026-03-05)

- Support zip backup file archive format.

## 0.9.30 (2026-02-03)

- Support backup and restore schedules.

## 0.9.29 (2026-01-27)

- Remove the payload limit in controller subscription client.

## 0.9.28 (2026-01-19)

- Re-generate graph api.

## 0.9.27 (2026-01-14)

### Changes

- When a request response is 401 Unauthorized and a JSON Web Token was used for the request, clear the token and retry the request to fetch a new token via basic auth.

## 0.9.26 (2025-12-11)

### Changes

- Re-generate graph api.

## 0.9.25 (2025-12-05)

### Changes

- Re-generate graph api.

## 0.9.24 (2025-10-24)

### Bug fixes

- Add the missing `tlsSkipVerify` argument to `_CreateWebstackClient` in `mujin_webstackclientpy_downloaddata.py`.

## 0.9.23 (2025-10-24)

### Changes

- Handle TLS verification checks for the websocket connection based on the `tlsSkipVerify` option.
- Handle HTTP to HTTPS upgrades in websocket initialization.

## 0.9.22 (2025-10-23)

### Changes

- Add an option for skipping TLS verification.
- Allow redirects for HEAD and POST requests.

## 0.9.21 (2025-10-16)

### Changes

- Warn callers when they use the webstack client from different threads.

## 0.9.20 (2025-10-10)

### Changes

- Re-generate graph api.

## 0.9.19 (2025-09-25)

### Changes

- Add `backupSceneFormat` option to the backup API.

## 0.9.18 (2025-09-11)

### Changes

- Re-generate graph api.

## 0.9.17 (2025-08-29)

### Changes

- Add support for string default values in GraphQL APIs.
- Re-generate GraphQL APIs.

## 0.9.16 (2025-08-18)

### Changes

- Re-generate graph api.

## 0.9.15 (2025-08-04)

### Changes

- Re-generate graph api.

## 0.9.14 (2025-07-28)

### Changes

- Re-generate graph api.

## 0.9.13 (2025-07-24)

### Changes

- Re-generate graph api.

## 0.9.12 (2025-07-07)

### Changes

- Support an optional bodyId parameter when downloading environment.

## 0.9.11 (2025-07-04)

### Changes

- Re-generate graph client.
- Don't add trailing whitespace in generated client.
- Support default values parsed from the GraphQL schema.
- Support deprecation warnings parsed from the GraphQL schema.

## 0.9.10 (2025-06-26)

### Changes

- Raise WebStack client errors with a copy of the response content instead of the implicit iterator to allow caller to deserialize the content as many times as needed.

## 0.9.9 (2025-06-19)

### Changes

- Add startedAt and endedAt parameters to debug resource APIs.

## 0.9.8 (2025-06-17)

### Changes

- Allow choose queries/mutation/subscription explicitly.

## 0.9.7 (2025-06-05)

### Changes

- Generate GraphQL subscription methods based on WebStack GraphQL schema.

## 0.9.6 (2025-06-04)

### Changes

- Re-generate graph api.

## 0.9.5 (2025-05-27)

### Changes

- Initialize the event loop inside the dedicated thread to avoid clashing with other event loop in the main thread.

## 0.9.4 (2025-05-24)

### Changes

- Add optional parameter to download resolved environments through file download.

## 0.9.3 (2025-05-13)

### Changes

- Regenerate the graph client.
- Rename "application" to "webapp".

## 0.9.2 (2025-04-04)

### Changes

- Regenerate the graph client.

## 0.9.1 (2025-04-04)

### Changes

- Fix typing annotation.

## 0.9.0 (2025-03-28)

### Changes

- Add support for GraphQL subscriptions.

## 0.8.7 (2025-03-27)

### Changes

- Remove suffixes from archive file correctly

## 0.8.6 (2025-02-06)

### Changes

- Regenerate the graph client.

## 0.8.5 (2024-12-23)

### Changes

- Regenerate the graph client.

## 0.8.4 (2024-12-06)

### Changes

- Login through json web token automatically when a token is available.

## 0.8.3 (2024-11-08)

### Changes

- Added options to backup/restore iodd

## 0.8.2 (2024-07-05)

### Changes

- Added downloadSizeLimit parameter to the DownloadDebugResource function.

## 0.8.1 (2024-07-04)

### Changes

- Regenerate the graph client.

## 0.8.0 (2024-06-21)

### Changes

- Support `GetWebStackState`.

## 0.7.11 (2024-06-14)

### Changes

- Allow customizing headers in `CallGraphAPI` calls.

## 0.7.10 (2024-04-11)

### Changes

- Remove `CreateCycleLogs`.

## 0.7.9 (2024-04-10)

### Changes

- Add `HeadConfig` API.

## 0.7.8 (2024-03-19)

### Changes

- Regenerate the graph client.

## 0.7.7 (2024-02-29)

### Changes

- Regenerate the graph client.

## 0.7.6 (2023-11-05)

### Changes

- Add a decorator to break large query into a few small queries.
- Update graph client generation algorithm and regenerate the graph client.
- Introduce iterator for large queries.

## 0.7.5 (2023-10-09)

### Changes

- Handle PrimaryKey as str on Python3

## 0.7.4 (2023-09-19)

### Changes

- Add `CreateLogEntries` API and update GraphQL client.
- Fix readme file references to the old repository.

## 0.7.3 (2023-09-02)

### Changes

- Support updating the author header after the client is initialized.

## 0.7.2 (2023-08-13)

### Changes

- Add DownloadSignalLog

## 0.7.1 (2023-07-27)

### Changes

- Handle new webstack semantic version format.

## 0.7.0 (2023-06-28)

### Changes

- Regenerate graph client for new module library APIs.
- Add streaming API to download blobs.
- Set the default pool size to 10 for `UnixSocketConnectionPool`.

## 0.6.1 (2023-06-28)

### Changes

- Print download directory when downloading scene files.

## 0.6.0 (2023-06-28)

### Changes

- Support backup encrypted system information for debugging purpose.

## 0.5.0 (2023-04-18)

### Changes

- Support HTTP over Unix domain socket via optional `unixEndpoint` argument.

## 0.4.1 (2023-03-13)

### Changes

- Regenerate graph client for new module library APIs.

## 0.4.0 (2023-03-12)

### Changes

- Add `GetSchema` API.
- Generate graph client for `ListModules` API.

## 0.3.0 (2023-02-15)

### Changes

- Remove automatic query field generation for graphql api. These fields can be
  changed frequently causing the webstack client to be unusable. Users of
  graph api now need to explicitly specify fields and subfields they are
  interested in.

## 0.2.0 (2023-02-15)

### Changes

- Regenerate graph client for sensorLinkName.

## 0.1.3 (2023-01-18)

### Changes

- Update GraphQL client.

## 0.1.2 (2023-01-13)

### Changes

- Bugfix: Require `scenepk` argument in `GetSceneSensorMapping` and `SetSceneSensorMapping`

## 0.1.1 (2023-01-11)

### Changes

- Update GraphQL client.

## 0.1.0 (2022-11-17)

### Changes

- Port from mujincontrollerclientpy.
