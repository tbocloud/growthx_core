# GrowthX API: integration guide for the web app

**For:** Mubashir T (Web) · **From:** Niranjana C (Frappe) · **Date:** 12 Oct 2026
**Contract:** [`openapi.yaml`](../openapi.yaml) (OpenAPI v1, draft 2). If this guide and `openapi.yaml` disagree, `openapi.yaml` wins.
**Why things look the way they do:** [`api-decisions.md`](api-decisions.md).

This guide answers your Phase 0 request: base URL and route format, authentication and CSRF, every endpoint with real example responses, the four tenant capabilities, and test access. Examples were captured from the running API, with tokens removed. Two can't happen locally yet and are written from the schema instead: an invoice item (§5.6) and a successful checkout (§5.7).

> **Status:** every endpoint below is implemented and running on my **local bench**, not on staging. Staging depends on DevOps (Arun). Please review `openapi.yaml` in the PR and approve it, or comment, by **Fri 16 Oct**.

---

## 1. Base URL and route format

| Environment | Base URL (`GROWTHX_API_URL`) |
|---|---|
| Local (my laptop, office network only) | `http://192.168.1.13:8002/api/method/growthx_core.api.v1` |
| Staging | Pending DevOps. It will be `https://<core-staging-host>/api/method/growthx_core.api.v1` |
| Production | Pending DevOps |

Each endpoint is **base URL + `.` + `<module>.<function>`**. The joiner is a **dot**, not a slash, because the whole thing is one Frappe method name:

```
GET  {GROWTHX_API_URL}.catalogue.products
POST {GROWTHX_API_URL}.auth.login
GET  {GROWTHX_API_URL}.customer.site?id=GXT-00004
```

A slash (`{GROWTHX_API_URL}/catalogue.products`) is not a Frappe method and returns an error. In `openapi.yaml` the server URL ends at `/api/method` and each path is the full method name (`/growthx_core.api.v1.catalogue.products`), so generated clients build the right URL.

- These are Frappe whitelisted methods, so the paths aren't REST-style. REST paths like `/api/v1/...` would clash with Frappe's own `/api/v1` namespace.
- **GET** takes query parameters. **POST** takes a JSON body (`Content-Type: application/json`).
- **Ids are never in the path.** Use `?id=` on GET and `{"id": "..."}` in the body on POST.
- Quick check: `GET {GROWTHX_API_URL}.health.ping` → `{"status":"ok","version":"0.0.1"}`.

## 2. Conventions

| Topic | Rule |
|---|---|
| Response body | The body **is** the resource. There is **no** Frappe `{"message": …}` wrapper. |
| Errors | Any non-2xx returns `{"error": {"code", "message", "fields"?, "reference"?}}`. Branch on `code`; show `message`. `fields` maps form fields to messages. `reference` (on 5xx only) is a support id. Tracebacks are never returned. |
| Money | `{"amount": 149900, "currency": "INR"}`: integer **paise**. Prices also carry `gstIncluded`. |
| Dates | ISO 8601 UTC with `Z`, e.g. `2026-10-26T11:37:47Z`. Show them in IST. Months are `YYYY-MM`. |
| Lists | `?page=1&pageSize=20` (max 100) → `{items, page, pageSize, total}`. Admin lists also take `q`, `status` and `sort` (e.g. `sort=-createdAt`). |
| Ids | Opaque strings (e.g. `GXT-00004`, `solar-growth-month`). Don't parse them. |
| Idempotency | `auth.signup`, `billing.create_checkout` and `admin.retry_provisioning` accept an `Idempotency-Key: <uuid>` header. Same key + same body within 24 h → the original response. Same key + different body → `409 idempotency_conflict`. |
| Rate limits | Exceeding one → `429 rate_limited` with a `Retry-After` header (seconds). Login: 5 per account and 20 per IP per 15 min. An account counts every spelling of its email (a letter typed with an accent or in fullwidth finds the same account); an email no account has counts on its own. Content editor code step (`auth.login_code`): 20 per IP per 15 min, and 10 wrong codes per account in 24 hours, across tickets (then `429` "Too many wrong codes for this account. Please try again tomorrow." from `auth.login_code` and from `auth.login` with the right password, §5.1). Sign-up: 10 per IP per hour. Forgot password: 3 per account (or unknown email) per 15 min. Contact form: 5 per IP per hour. |
| Caching | Every response sends `Cache-Control: no-store`. Don't cache them in the Next.js data cache. |

## 3. Authentication and sessions (OI-4)

**Chosen: option C from your §2.0.1. `growthx_core` issues its own bearer tokens.**

| | |
|---|---|
| Log in | `POST auth.login` → `accessToken`, `expiresAt`, `refreshToken`, `refreshExpiresAt`, `user` |
| Content editors (/content) | Two steps, always: `POST auth.login` → `202 {codeRequired, ticket, enrolled, expiresAt}` and no tokens, then `POST auth.login_code {ticket, code, client}` with the code from their authenticator app → the same body as a login (§5.1). Anyone who also has the admin, partner or customer role logs in with the password alone. They can't sign in to Core desk at all (§5.1). |
| Send | `Authorization: Bearer <accessToken>`, from the **Next.js server only**. Keep both tokens inside your encrypted `gx_session` cookie. |
| Access token | Valid for **1 hour** |
| Refresh token | Valid for **30 days**. `POST auth.refresh` returns a **new pair**, and the old refresh token **and** its access token stop working at once, so store the new pair straight away. If two requests refresh at the same moment, the second gets `401 invalid_token`. Do the refresh in one place on your server. |
| Expired or revoked access token | `401 unauthenticated` → refresh once → if that returns `401 invalid_token`, send the user to log in |
| Log out | `POST auth.logout` revokes the current access token and its refresh token |
| Password reset | Revokes **all** of the user's tokens |
| Disabled user | Their tokens stop working at once |
| `client` | Send `"client": "web"` on login and sign-up (Flutter sends `"mobile"`) |

**CSRF (your §2.0.4, Next.js → core leg):**
- **No Frappe CSRF token is needed.** Every v1 endpoint authenticates with the bearer token only.
- Frappe cookie sessions (`sid`) are **not accepted**. A request with only a cookie gets `401`.
- Browser CSRF doesn't apply to this leg, because the token never reaches the browser.
- `growthx_core` sends **no CORS headers**, so browsers can't call it directly. Only your server and the Flutter app call it.
- The browser → Next.js leg (OI-6: CSRF token or custom header) is still yours and the Lead's decision.

**Roles:** `user.role` is `customer`, `partner`, `admin` or `content_editor` (the /content portal, §5.17). Calling an endpoint for another role → `403 forbidden`. Asking for a resource that isn't yours (e.g. someone else's site) → `404 not_found`, never `403`.

## 4. Endpoints

**Phase** is when the endpoint must work on staging (1 Foundation, 2 Self sign-up, 3 Money). All of them already run locally.

| Method | Path (after base URL) | Auth | Phase | Replaces in your 02 contract |
|---|---|---|---|---|
| GET | `health.ping` | none | 0 | — |
| GET | `catalogue.products` | none | 1 | `GET /products` |
| GET | `catalogue.plans?product=solar` | none (price only when signed in) | 1 | `GET /plans` |
| POST | `contact.submit` | none | 2 | `POST /contact` |
| GET | `appointments.slots?days=28` | none | 2 | `GET /appointments/slots` |
| POST | `appointments.book` | none | 2 | `POST /appointments` |
| GET | `appointments.manage?token=` | none (token) | 2 | *new* |
| POST | `appointments.cancel` | none (token) | 2 | *new* |
| POST | `appointments.reschedule` | none (token) | 2 | *new* |
| GET | `partner.referrer?code=` | none | 2 | *new* (welcome page) |
| GET | `admin.appointments?status&expert&from&to&q&sort` | admin | 2 | *new* |
| GET | `admin.appointment?id=` | admin | 2 | *new* |
| POST | `admin.update_appointment` | admin | 2 | *new* |
| GET | `admin.appointment_experts` | admin | 2 | *new* |
| GET | `admin.staff` | admin | 2 | *new* (Team: Admin and Content Editor users, with their sign-in methods) |
| POST | `admin.add_staff` | admin | 2 | *new* (`{email, name, role}`: new person gets an invite email to set a password) |
| POST | `admin.update_staff` | admin | 2 | *new* (`{id, role?, enabled?}`: disabling or demoting revokes tokens) |
| POST | `admin.remove_staff` | admin | 2 | *new* (`{id}`: team roles off, tokens revoked) |
| POST | `auth.login` | none | 1 | `POST /auth/login` |
| POST | `auth.login_code` | none | 4 | *new* (content editors' second step, §5.1) |
| POST | `auth.signup` | none | 2 | `POST /auth/signup` |
| POST | `auth.google` | none | 2 | *new* (§5.12) |
| POST | `auth.microsoft` | none | 2 | *new* (§5.12b) |
| POST | `auth.github` | none | 2 | *new* (§5.12c) |
| POST | `auth.apple` | none | 2 | *new* (§5.12d) |
| POST | `auth.link_provider` | any | 2 | *new* (§5.13) |
| POST | `auth.unlink_provider` | any | 2 | *new* (§5.13) |
| POST | `auth.send_signup_code` | none | 2 | *new* (§5.4) |
| POST | `auth.change_password` | any | 2 | *new* (§5.13) |
| POST | `auth.logout_others` | any | 2 | *new* (§5.13) |
| POST | `referral.record_click` | web key | 2 | *new* (§5.14) |
| POST | `auth.refresh` | none | 1 | *new* |
| POST | `auth.logout` | any | 1 | `POST /auth/logout` |
| GET | `auth.me` | any | 1 | `GET /me` |
| POST | `auth.forgot_password` | none | 1 | *new* |
| POST | `auth.reset_password` | none | 1 | *new* |
| GET | `customer.sites` | customer | 2 | `GET /customer/sites` |
| GET | `customer.site?id=` | customer | 2 | `GET /customer/sites/{id}` |
| POST | `customer.open_site` | customer | 2 | `POST /customer/sites/{id}/open` |
| GET | `customer.subscriptions` | customer | 3 | `GET /customer/subscriptions` |
| GET | `customer.invoices?status=` | customer | 3 | `GET /customer/invoices` |
| POST | `billing.create_checkout` | customer | 3 | `POST /customer/checkout` |
| GET | `billing.checkout_status?txnid=` | customer | 3 | `GET /customer/checkout/status` |
| GET | `partner.summary` | partner | 2 | `GET /partner/summary` |
| GET | `partner.commission_history` | partner | 3 | `GET /partner/commission-history` |
| GET | `admin.summary` | admin | 3 | `GET /admin/summary` |
| GET | `admin.customers?q&status&sort` | admin | 2 | `GET /admin/customers` |
| GET | `admin.contact_requests?q&source&from&to` | admin | 2 | *new* (Admin → Messages) |
| POST | `support.create`, `support.reply`, `support.close` | customer | 2 | *new* (§5.18) |
| GET | `support.tickets`, `support.ticket?id=` | customer | 2 | *new* (§5.18) |
| GET/POST | `admin.support_*` | admin | 2 | *new* (§5.18, Admin → Support) |
| GET | `admin.tenants?q&status&sort` | admin | 2 | `GET /admin/tenants` |
| GET | `admin.tenant?id=` | admin | 2 | `GET /admin/tenants/{id}` |
| POST | `admin.retry_provisioning` | admin | 2 | `POST /admin/tenants/{id}/retry` |

The other §2.4 gaps (payments list, invoice PDF, change plan, cancel, billing profile, partner commissions and payouts, admin billing, and so on) are **not in v1 yet**. Each will be added through a `contract` card in its phase; see `api-decisions.md` §4.

### The four tenant capabilities from your Web task

| Capability | Your proposed path | Final endpoint | Response |
|---|---|---|---|
| Customer's tenant list and status | `GET /customer/sites` | `GET customer.sites` | Paginated `Site` (§5.4) |
| Provisioning status for one tenant | `GET /customer/sites/{id}` | `GET customer.site?id={id}` | `SiteDetail`, with a `steps` list (§5.4) |
| Secure open-app link | `POST /customer/sites/{id}/open` | `POST customer.open_site` with body `{"id"}` | `{url, expiresAt}` (§5.5) |
| Admin provisioning retry | `POST /admin/tenants/{id}/retry` | `POST admin.retry_provisioning` with body `{"id"}` | `202` + `AdminTenantDetail` (§5.9) |

## 5. Examples

### 5.1 Log in, refresh, me, log out

```http
POST {GROWTHX_API_URL}.auth.login
{"email": "customer@growthx.test", "password": "…", "client": "web"}
```
```json
200
{
  "accessToken": "gxa_…",
  "expiresAt": "2026-10-12T12:54:09Z",
  "refreshToken": "gxr_…",
  "refreshExpiresAt": "2026-11-11T11:54:09Z",
  "user": {
    "id": "customer@growthx.test",
    "name": "Amina Noor",
    "email": "customer@growthx.test",
    "role": "customer",
    "company": "Noor Solar",
    "partnerStatus": null
  }
}
```
Wrong email or password, or a disabled account → `401 {"error": {"code": "invalid_credentials", "message": "The email or password is incorrect."}}`.

**Content editors: the code step.** A user whose only GrowthX role is `content_editor` always gets a second step, whatever the desk two-factor settings. The right password returns no tokens:
```json
202
{"codeRequired": true, "ticket": "…", "enrolled": false, "expiresAt": "2026-12-16T10:10:00Z"}
```
Keep `ticket` on your server (it lasts 10 minutes and works once), ask for the 6-digit code from their authenticator app, then:
```http
POST {GROWTHX_API_URL}.auth.login_code
{"ticket": "…", "code": "123456", "client": "web"}
```
→ `200`, the same body as a login, with `"role": "content_editor"`.
- The code comes from the same authenticator secret as Core desk's two-factor login, so an app they set up for desk before still works. A code from 30 seconds before or after is accepted.
- `enrolled: false`: they haven't set up the app yet. Core has emailed them the setup link (Frappe's "One Time Password (OTP) Registration Code" email). The QR code comes **by email only**: no response from Core contains the secret, a setup URI or a QR link, so the portal never shows one. Their first right code completes the setup.
- `401 invalid_code` "That code isn't right. Check your authenticator app and try again.": stay on the code step. The ticket survives four wrong codes; the fifth ends it.
- `401 code_expired` "Your sign-in timed out. Please log in again.": the ticket is unknown, expired, used or ended by five wrong codes, or the account was disabled or portal sign-in switched off since the password step. Go back to the password step.
- `422` with `fields.code`: the code isn't 6 digits (0-9). It doesn't count as a wrong code. With `fields.ticket`: the ticket is missing, isn't a string or is over 100 characters.
- `429 rate_limited` "Too many wrong codes for this account. Please try again tomorrow.": the account has had 10 wrong codes in 24 hours, across tickets, counted from the first (a right code starts the count again). The code wasn't checked and the ticket has ended; until the 24 hours end, `auth.login` with the right password answers the same, with no ticket and no setup email. Show the message. `Retry-After` gives the seconds left. (Other `429`s are the usual request limits, §2.)
- `503 email_unavailable` from `auth.login` "We couldn't send the setup email just now. Please try again in a few minutes.": an editor who hasn't set up the app, and Core couldn't queue the setup email (Frappe sends queued email after the request, so a mail server failure doesn't show here). There is no ticket; they log in again later.
- **Never Core desk.** An account whose only GrowthX role is `content_editor` can't sign in to Core desk: the desk login answers it exactly as a wrong password, and a login link, a desk password-reset link or social login there is refused. They use this portal, and reset their password with `auth.forgot_password` and `auth.reset_password` (the emailed link goes to the account's own address, never to the one typed). Admins, System Managers and anyone with another GrowthX role sign in to desk as before.

```http
POST {GROWTHX_API_URL}.auth.refresh
{"refreshToken": "gxr_…"}
```
→ `200`, same shape as login (a new pair). A spent or expired refresh token → `401 invalid_token`.

`GET {GROWTHX_API_URL}.auth.me` → the `user` object above. With no token or a bad token → `401 {"error": {"code": "unauthenticated", …}}`.

`POST {GROWTHX_API_URL}.auth.logout` with body `{}` → `200 {"ok": true}`.

**Partner** users have `"role": "partner"` and `"partnerStatus": "pending_approval" | "active" | "suspended"`. **Admins** have `"role": "admin"` and `"company": null`.

### 5.2 Forgot and reset password

```http
POST {GROWTHX_API_URL}.auth.forgot_password      {"email": "customer@growthx.test"}
```
→ always `202 {"ok": true}`, whether or not the email exists. The email links to **`{growthx_web_url}/reset-password?key=…`**, so the web app needs that page.

```http
POST {GROWTHX_API_URL}.auth.reset_password       {"key": "<key from the link>", "newPassword": "…"}
```
→ `200 {"ok": true}`. An unknown, used or expired key (24 h) → `400 invalid_reset_key`. A weak password → `422` with `fields.newPassword`.

### 5.3 Catalogue

`GET {GROWTHX_API_URL}.catalogue.products`
```json
{
  "items": [
    {"id": "solar", "slug": "solar", "name": "GrowthX Solar", "category": "Solar installers & distributors",
     "summary": "Site surveys, projects, installation and service for solar businesses.", "availability": "available"},
    {"id": "salon", "slug": "salon", "name": "GrowthX Salon", "category": "Salons & spas",
     "summary": "Bookings, stylists and client history in one calendar.", "availability": "coming_soon"}
  ]
}
```
`laundry` and `tailoring` follow, also `coming_soon`.

`GET {GROWTHX_API_URL}.catalogue.plans?product=solar` (an unknown product → `422`)

Prices are not public: for guests every plan has `"price": null`. Signed-in pages call the same endpoint
with the user's bearer token and get the price, as below. (The site_config flag `growthx_public_prices`
makes them public again.) Show "Talk to us" or nothing where the price would be.
```json
{
  "items": [
    {
      "id": "solar-growth-month",
      "productSlug": "solar",
      "name": "Growth",
      "description": "For busy businesses ready to grow.",
      "price": {"amount": 149900, "currency": "INR", "gstIncluded": false},
      "interval": "month",
      "trialDays": 14,
      "features": ["Up to 10 staff logins", "Up to 3 locations", "Customer reminders by SMS", "Priority support & onboarding"],
      "highlighted": true
    }
  ]
}
```
Six plans in total: `solar-{starter,growth,scale}-{month,year}`.

**Each plan has one interval.** Group plans by `name` to show the monthly/yearly toggle, and send the matching plan `id`. At launch (D6) each product has a single `one_time` plan, Lifetime: ₹1,50,000 including GST (`price.gstIncluded: true`); the monthly and yearly plans above are retired and not returned.

### 5.4 Sign-up, then poll provisioning

**First, verify the email** (not needed for a Google sign-up, §5.12):

```http
POST {GROWTHX_API_URL}.auth.send_signup_code     {"email": "customer@growthx.test", "client": "web"}
```
→ `202 {"expiresAt", "resendAfter"}`. The 6-digit code lasts 10 minutes; show the resend countdown until
`resendAfter` (60 s). Asking sooner → `429` with `Retry-After`. `409 email_taken` (with `fields.email`),
`503 email_unavailable` (couldn't send; try again). Then send the code as `emailCode` with the sign-up below.
A wrong code → `422` with `fields.emailCode` (it says how many tries are left); expired or 5 wrong tries →
`400 email_code_expired` (ask for a new code). Other form errors don't use the code up.

```http
POST {GROWTHX_API_URL}.auth.signup
Idempotency-Key: 6f1c2a8e-…
{
  "accountType": "customer",
  "name": "Ravi Menon",
  "company": "Menon Solar Works",
  "email": "ravi@example.com",
  "phone": "+919812345678",
  "password": "…",
  "productSlug": "solar",
  "planId": "solar-growth-month",
  "billingInterval": "month",
  "referralCode": "OKAFOR-7GB",
  "client": "web"
}
```
```json
201
{
  "accessToken": "gxa_…",
  "expiresAt": "2026-10-12T12:54:11Z",
  "refreshToken": "gxr_…",
  "refreshExpiresAt": "2026-11-11T11:54:11Z",
  "user": {"id": "ravi@example.com", "name": "Ravi Menon", "email": "ravi@example.com",
           "role": "customer", "company": "Menon Solar Works", "partnerStatus": null},
  "site": {"id": "GXT-00024", "status": "requested"}
}
```

**Required fields:**
- `accountType`, `name`, `email` and `password` (at least 8 characters, and it must pass the site's strength policy).
- `company`, for customers.
- `productSlug`, `planId` and `billingInterval` are optional. With only `productSlug`, the product's highlighted plan is used.

**Behaviour:**
- **Sign-up returns straight away; it doesn't wait for the site.** `site` is only present for a customer who picked a product.
- A **partner** sign-up returns no `site`, and the user has `partnerStatus: "pending_approval"` until an admin approves them.
- An unknown or self-referral code is **ignored silently**; sign-up never fails because of it.

**Errors:**
- `409 email_taken` with `fields.email`.
- `422 validation_failed` with `fields`. For example, a weak password gives `{"fields": {"password": "This is a very common password."}}`.
- `422` if the product is `coming_soon`.

**Then poll** `GET {GROWTHX_API_URL}.customer.site?id=GXT-00024` every 5 s while the status is `requested` or `provisioning`. Stop at `ready` or `failed`, or after 15 min.

```json
{
  "id": "GXT-00004",
  "productSlug": "solar",
  "displayName": "Noor Solar",
  "status": "ready",
  "statusMessage": null,
  "subscriptionId": "GXS-00003",
  "createdAt": "2026-10-12T11:37:47Z",
  "readyAt": "2026-10-12T11:37:48Z",
  "steps": [
    {"key": "create_site",   "label": "Creating your site",        "state": "done", "startedAt": "2026-10-12T11:37:48Z", "finishedAt": "2026-10-12T11:37:48Z"},
    {"key": "wait_for_site", "label": "Setting up the server",     "state": "done", "startedAt": "…", "finishedAt": "…"},
    {"key": "install_apps",  "label": "Installing apps",           "state": "done", "startedAt": "…", "finishedAt": "…"},
    {"key": "configure",     "label": "Configuring your business", "state": "done", "startedAt": "…", "finishedAt": "…"},
    {"key": "health_check",  "label": "Final checks",              "state": "done", "startedAt": "…", "finishedAt": "…"}
  ]
}
```

| `status` | Meaning | `statusMessage` |
|---|---|---|
| `requested` | Queued after sign-up | `"Preparing your site."` |
| `provisioning` | Steps are running; each step's `state` is `pending`, `running`, `done` or `failed` | `"Preparing your site."` |
| `ready` | The site can be opened | `null` |
| `failed` | Admins are alerted and will retry. **Don't** ask the customer to sign up again. | `"We hit a problem while preparing your site. Our team has been alerted and will fix it shortly."` |
| `suspended`, `archived` | Phase 3 (non-payment, cancellation) | — |

`statusMessage` is always safe to show the customer. Internal error detail only appears in the admin endpoints. A site that isn't the caller's returns `404`.

`GET {GROWTHX_API_URL}.customer.sites?page=1&pageSize=20` returns the same fields as above without `steps`, as `{items, page, pageSize, total}`. Use it when the customer comes back to the dashboard.

> Locally, provisioning uses a **fake Press** and finishes in about a second. On real Press it will take minutes; DevOps will measure it on staging.

### 5.5 Open-app link

```http
POST {GROWTHX_API_URL}.customer.open_site        {"id": "GXT-00004"}
```
```json
200   (Cache-Control: no-store)
{"url": "https://noor-solar.<tenant-domain>/api/method/growthx_theme.sso.login?token=…", "expiresAt": "2026-10-12T11:55:10Z"}
```

**Rules:**
- The link is **single-use and valid for 60 s**. Request it only when the user clicks "Open my app", then navigate to it straight away. Never store, log or prefetch it.
- If the site isn't `ready` → `409 site_not_ready`.
- Someone else's site → `404`.
- **Theme-less sites get a plain login URL instead of a token**: for a site whose plan's product has `install_theme = 0` (e.g. laundry) and for every imported site (ERPNext Direct), the response is `{"url": "<site>/login", "expiresAt": …}` — that site has no `growthx_theme`, so there is no single sign-on; its own login page (with "Login with Email Link") is the way in. The web app just navigates to `url` in both cases.

**What happens when the browser opens the link** (nothing for the web app to do beyond navigating):
- The tenant site (`growthx_theme`) redeems the token with Core, server to server, logs the customer in **as their own user** and redirects to the desk (`/desk`; in Frappe v16 `/app` redirects there too). The token doesn't stay in the address bar.
- The customer never sees the tenant's login page and has no tenant password.
- An expired (over 60 s), reused or wrong-site link ends on the tenant's `/login` page with "This link has expired. Open your app again from GrowthX." The fix for the user is to click "Open my app" again.
- If GrowthX is down, the customer can still get in with **"Login with Email Link"** on the tenant's login page. That mail goes out through the tenant's own outgoing `Email Account`, which `configure` copies from Core's (`runner.mail_account()`) for every product, theme or not.

### 5.6 Subscriptions and invoices

`GET {GROWTHX_API_URL}.customer.subscriptions`
```json
{
  "items": [
    {
      "id": "GXS-00003",
      "productName": "GrowthX Solar",
      "planName": "Growth",
      "status": "trialing",
      "price": {"amount": 149900, "currency": "INR", "gstIncluded": false},
      "interval": "month",
      "trialEndsAt": "2026-10-26T11:37:47Z",
      "currentPeriodEnd": null,
      "cancelAtPeriodEnd": false,
      "siteId": "GXT-00004"
    }
  ],
  "page": 1, "pageSize": 20, "total": 1
}
```
`status` is one of `trialing`, `active`, `past_due`, `suspended` or `canceled`.

`GET {GROWTHX_API_URL}.customer.invoices?page=1&pageSize=10&status=paid` returns `{items, page, pageSize, total}`. **It's empty until Phase 3** creates ERPNext Sales Invoices. Each item looks like this:
```json
{"id": "ACC-SINV-2026-00001", "number": "ACC-SINV-2026-00001", "status": "paid",
 "subtotal": {"amount": 149900, "currency": "INR"}, "tax": {"amount": 26982, "currency": "INR"},
 "total": {"amount": 176882, "currency": "INR"}, "issuedAt": "2026-10-31T18:30:00Z", "dueAt": "2026-11-07T18:30:00Z"}
```
Invoice `status` is one of `draft`, `open`, `overdue`, `paid` or `void`. There is no `uncollectible`.

### 5.7 Checkout (PayU)

The customer pays on PayU's own page; the website never handles card details or an amount it could change.

```http
POST {GROWTHX_API_URL}.billing.create_checkout
Idempotency-Key: …
{"planId": "solar-lifetime"}
```
→ `201`:
```json
{
  "provider": "payu",
  "reference": "GXO-00001",
  "plan": {"id": "solar-lifetime", "name": "Lifetime", "interval": "one_time"},
  "amount": {"amount": 15000000, "currency": "INR", "gstIncluded": true},
  "invoice": Invoice,
  "description": "GrowthX Solar Lifetime",
  "prefill": {"name": "Amina Noor", "email": "customer@growthx.test", "phone": "+919876543210"},
  "redirect": {"url": "https://test.payu.in/_payment", "method": "POST", "fields": {"key": "…", "txnid": "PAYU…", "amount": "150000.00", "hash": "…", "…": "…"}}
}
```
Build a `<form method="POST" action="{redirect.url}">` with one hidden input per entry in `redirect.fields`
(exactly as given; the hash covers them) and submit it in the same tab. `billingInterval` is optional; if
sent it must match the plan. Calling again before paying reuses the same invoice with a new PayU attempt.

PayU sends the customer back to `{growthx_web_url}/customer/billing?payu_txnid=PAYU…` (set in Core's PayU
Settings). Core has already checked the payment with PayU's API by then. Ask for the result:

```http
GET {GROWTHX_API_URL}.billing.checkout_status?txnid=PAYU…
```
→ `200 {"reference": "GXO-00001", "status": "paid", "plan": {...}, "invoice": Invoice, "subscription": Subscription}`

| `status` | Show |
|---|---|
| `pending` | "Confirming your payment…"; ask again every few seconds for a minute, then "We'll email you when it's confirmed" |
| `paid` | Success; `subscription` is the now-active plan |
| `failed` | "The payment didn't go through" and a button to try again (`billing.create_checkout` again) |
| `attention` | "We've received your payment; our team is activating your plan" |

**Errors:**
- `create_checkout`: `409 invalid_transition` (already paid for lifetime access), `422 invalid_plan`,
  `422 validation_failed` (no subscription for the plan's product), `429`.
- `checkout_status`: `404` for someone else's or an unknown `txnid`/`reference`.
- **`503 payment_unavailable`**: online payment is off (Core has no PayU gateway account configured, e.g.
  production until PayU approves the domains). Show "Online payment isn't open yet" with the support address
  (website PR #97). Never offer bank transfer: it is paused (Arun, 28 Nov 2026), customers pay online only.

**ERPNext Direct customers** (their own ERPNext site, added by an admin with `admin.add_direct_site`): their
subscription starts `past_due` (or `trialing` until a later billing start) and `customer.sites` lists the site
with `origin: "imported"` (`customer.open_site` returns `<site>/login`). They pay with the same
`billing.create_checkout`, but only the plan the team assigned: another plan of the product is
`422 invalid_plan`, and after the team terminated their billing it is `409 invalid_transition`. See
`docs/payments-go-live.md` for turning PayU on in production.

### 5.8 Partner

`GET {GROWTHX_API_URL}.partner.summary`
```json
{
  "referralCode": "OKAFOR-7GB",
  "referralUrl": "{growthx_web_url}/r/OKAFOR-7GB",
  "activeCustomers": 0,
  "referredSignups": 1,
  "openLeads": null,
  "monthlyRecurringCommission": {"amount": 0, "currency": "INR"},
  "pendingPayout": {"amount": 0, "currency": "INR"}
}
```
- Use `referralUrl` for the share link and the QR code. **Your sign-up page should read `?ref=` and send it as `referralCode`.**
- `openLeads` is `null` until leads are agreed.

`GET {GROWTHX_API_URL}.partner.commission_history` → `{"items": [{"month": "2025-11", "amount": {"amount": 0, "currency": "INR"}}, …]}`: always 12 months, oldest first. Figures come from the commission ledger (void commissions excluded), by the month the customer paid.

### 5.9 Admin

`GET {GROWTHX_API_URL}.admin.summary` → `{"mrr": {"amount": 0, "currency": "INR"}, "activeCustomers": 0, "trialCustomers": 3, "suspendedCustomers": 0, "activePartners": 1}`. MRR excludes GST.

`GET {GROWTHX_API_URL}.admin.customers?q=noor&status=trial&page=1&pageSize=20&sort=-createdAt`
- `sort` is `createdAt` or `company`, with `-` for descending.
- `q` searches the company and the contact email.
```json
{"items": [{"id": "GXA-00002", "company": "Noor Solar", "contactEmail": "customer@growthx.test", "status": "trial",
            "plan": "Growth", "partnerName": "Chidi Okafor", "mrr": {"amount": 0, "currency": "INR"},
            "createdAt": "2026-10-12T11:37:47Z"}],
 "page": 1, "pageSize": 20, "total": 1}
```
Customer `status` is one of `trial`, `active`, `suspended` or `churned`.

`GET {GROWTHX_API_URL}.admin.tenants?status=failed&q=&sort=-updatedAt`
- `sort` is `createdAt` or `updatedAt`.
- `q` searches the customer, site URL and app.
```json
{"items": [{"id": "GXT-00004", "customerId": "GXA-00002", "customerName": "Noor Solar", "productSlug": "solar",
            "siteUrl": "https://noor-solar.growthx.local", "status": "ready", "lastError": null, "attempts": 1,
            "createdAt": "2026-10-12T11:37:47Z", "updatedAt": "2026-10-12T11:37:48Z"}],
 "page": 1, "pageSize": 20, "total": 1}
```

`GET {GROWTHX_API_URL}.admin.tenant?id=GXT-00004` returns the same fields plus the provisioning log in `steps`. Each step adds `attempt` and `error`:
```json
"steps": [{"key": "create_site", "label": "Creating your site", "state": "done", "startedAt": "…", "finishedAt": "…", "attempt": 1, "error": null}, …]
```
For a failed tenant, `lastError` is something like `"configure: <detail>"`, and the failed step has `state: "failed"` and an `error`. This detail is for admins only.

```http
POST {GROWTHX_API_URL}.admin.retry_provisioning
Idempotency-Key: …
{"id": "GXT-00004"}
```
- **`202`** + the tenant detail (as `admin.tenant`). The retry resumes **from the failed step**.
- If a job is already running, you get `202` with its current state, and no new job starts.
- If the tenant isn't `failed` → `409 {"error": {"code": "not_retryable", "message": "Only a failed site can be retried."}}`.

**Partners** (`/admin/partners`):
- `GET admin.partners?q=&status=&page=&pageSize=&sort=` → every partner (not only those with referrals): `id`, `name`,
  `email`, `company`, `referralCode`, `status` (`pending_approval` / `active` / `suspended`), `tier`, `joinedAt`,
  `referredCustomers`, `payingCustomers`, `mrr`. `q` searches name, company, referral code and email.
- `GET admin.partner?id=` → the same plus `phone`, `city`, `gstin`, `customers` (each referred customer with status,
  plan and MRR) and `history` (who approved or suspended them, when, and why).
- `POST admin.update_partner_status {id, action, reason?}`: `approve` (pending → active; creates their commission
  record in ERPNext and emails them), `suspend` (`reason` required; pending or active → suspended; their code stops
  working for new sign-ups; use it to reject an application too), `reactivate` (suspended → active). Returns the
  partner's details. Wrong state → `409 not_changeable`.

**Customers** (`/admin/customers/<id>`):
- `GET admin.customer?id=` → the list row plus `contactName`, `country`, `trialEndsAt`, `sites[]`, `subscriptions[]` and
  `history[]`.
- `POST admin.update_customer_status {id, action, days?, reason?}`: `extend_trial` (`days` 1–30, trial only),
  `suspend` (`reason` required; their sites go offline), `reactivate` (back to trial if it hasn't ended, else active;
  sites come back). Wrong state → `409 invalid_transition`. Returns the detail. A new Idempotency-Key per action.
- `POST admin.record_payment {id, plan, amount, reference, paidOn}`: a payment made by bank transfer while there's no
  payment gateway, the first one or a renewal. `amount` is in paise, `paidOn` is `YYYY-MM-DD`. The customer's
  subscription moves to `plan` and is active for one more billing period, from `paidOn` or, if paid early, from the
  current period end. A `one_time` (lifetime) plan has no end: `currentPeriodEnd` is `null` and nothing expires,
  renews or suspends it (show "Paid, lifetime, never expires"). The customer becomes active (a suspended customer's
  sites come back). Churned, or already on lifetime → `409 invalid_transition`; a reference already recorded → `409
  duplicate_payment`. The payment shows in `history` as
  `record_payment`, with the plan's price next to the amount. No email to the customer. Returns the detail. A new
  Idempotency-Key per payment.

**Audit log:** `GET admin.audit_log?entityType=&entityId=&actor=&from=&to=&page=&pageSize=` → newest first:
`{id, at, actor, action, entityType, entityId, entityLabel, details}`.

### 5.10 Contact form

`POST {GROWTHX_API_URL}.contact.submit` with body `{"name", "email", "company"?, "message"}` → `202 {"ok": true}`. A bad email gives `422` with `fields.email`. The website's Contact form and the customer Support form both use it. The Support form sends `"source": "support"` with the customer's bearer token; Core takes the customer from the token (never from the body). Admins read the messages with `admin.contact_requests` (newest first, `q` over name/email/company/message, `source`, `from`/`to`); it's read-only, replies and "handled" stay in the mailbox. Core saves a **GX Contact Request** and emails it to `support@tbogrowthx.com` (site_config `growthx_support_email` changes the address), with the sender as Reply-To. If the email fails, the request is still saved and `202` is returned.

### 5.11 Talk to an expert (appointments)

`GET {GROWTHX_API_URL}.appointments.slots?days=28` (1 to 60, default 28) → `{"timezone": "Asia/Kolkata", "durationMinutes": 30, "slots": ["2026-10-14T04:30:00Z", …]}`. Only free start times at least 2 hours away. Show them in `timezone`. Don't cache.

`POST {GROWTHX_API_URL}.appointments.book` with `{"start", "name", "email", "phone", "company"?, "app"?, "notes"?}` → `201 {"id", "status": "confirmed", "start", "end"}`.
- `start` must be one of the slots, in UTC. `phone` is a 10-digit Indian mobile, optionally with `+91`; spaces and hyphens are ignored.
- `409 slot_taken` if someone booked it first: reload the slots and ask the visitor to choose again.
- Accepts `Idempotency-Key`. Rate limit: 5 bookings per IP per hour.
- The API assigns an expert, adds the video link, records a Lead and an Event in ERPNext and emails the confirmation with a calendar invite. Opening hours, holidays, experts and the link template are in **GX Appointment Settings** on the core site.

**Workflow after booking** (instant confirmation; the team can change it afterwards):

| Status | Meaning |
|---|---|
| `confirmed` | Booked. The only status that can be rescheduled, reassigned or cancelled |
| `completed` | The call happened (set by the team once it has started) |
| `no_show` | The visitor didn't join (set by the team once it has started) |
| `cancelled` | By the visitor (manage link) or the team. Frees the slot |

- **Visitor:** the confirmation email links to `{growthx_web_url}/appointments/manage?token=…`. `appointments.manage` returns the booking and `canChange`; `appointments.cancel {token, reason?}` and `appointments.reschedule {token, start}` change it. The token is stored only as a hash and is only in the first email.
- **Team:** `admin.appointments` lists and filters; `admin.appointment?id=` adds `adminNotes`, `cancelledBy`, `cancelReason` and `history` (from GX Audit Log); `admin.update_appointment {id, action, …}` with `action` = `reschedule` {start} · `reassign` {expert} · `cancel` {reason?} · `complete` · `no_show` · `note` {note}. Conflicts: `409 slot_taken`, `expert_busy`, `not_changeable`, `not_started`.
- **Emails:** every change emails the visitor (copy to the expert) with an updated calendar invite (`.ics` with the same UID, so calendars move or cancel the event). Reminders go out 24 h and 1 h before the call (scheduler, every 5 minutes; a call booked less than 24 h ahead gets only the 1-hour one).
- **ERPNext:** the Event moves or is cancelled with the booking.

### 5.12 Sign in with Google (web)

The website runs the Google redirect; Core does the code exchange (it holds the client secret).

1. **"Continue with Google"** → redirect to `https://accounts.google.com/o/oauth2/v2/auth` with `client_id`,
   `redirect_uri={website}/api/auth/google/callback`, `response_type=code`, `scope=openid email profile`, a random
   `state` (keep it in a short-lived httpOnly cookie) and, recommended, PKCE (`code_challenge`, `S256`).
   - Client ID: production `942801595002-v2nb2bdu6vl3t4dfun707sqkco3f7je9.apps.googleusercontent.com`; core-test
     (your local site on port 3000) `942801595002-he8h4q519jkgesln920aq39d14pinu5p.apps.googleusercontent.com`.
     The client ID is public; the secret is only on Core.
2. **`GET /api/auth/google/callback`** (Next.js route): check `state`, then server-to-server:

```http
POST {GROWTHX_API_URL}.auth.google     {"code": "<code>", "codeVerifier": "<if PKCE>"}
```

- `200` → the same session as `auth.login`: store it and go to the dashboard.
- `202 {"signupRequired": true, "signupToken": "gxg_…", "expiresAt", "email", "name"}` → no account yet. Show the
  sign-up form with name and email filled in (email read-only, no password fields), then send
  `auth.signup` with `"googleSignupToken": "<signupToken>"` instead of `email` and `password` (everything else as
  usual: `accountType`, `company`, plan, site choices). The token lasts 30 minutes; after a 422 or 409 it still
  works, so the user can fix the form. `400 google_signup_expired` → start again from step 1.
- `400 google_failed` (code used, expired, or redirect URI mismatch), `403 email_not_verified`,
  `403 account_unavailable` (disabled or staff account), `503 google_unavailable` → back to the login page with a
  message.

Core sends Google the redirect URI from its config, so it must be exactly the one in step 1. An existing
email-and-password account can also sign in with Google (same email); a Google-only account can set a password
later with "Forgot password".

### 5.12b Sign in with Microsoft (web)

One multi-tenant Entra app ("accounts in any organizational directory and personal Microsoft accounts", authority
`common`). Setup: [`sso-setup.md`](sso-setup.md). Who the person is decides what happens:

1. **"Continue with Microsoft"** → redirect to `https://login.microsoftonline.com/common/oauth2/v2.0/authorize` with
   `client_id`, `redirect_uri={website}/api/auth/microsoft/callback`, `response_type=code`,
   `scope=openid profile email`, a random `state` (short-lived httpOnly cookie) and PKCE (`code_challenge`, `S256`).
2. **`GET /api/auth/microsoft/callback`** (Next.js route): check `state`, then server-to-server:

```http
POST {GROWTHX_API_URL}.auth.microsoft     {"code": "<code>", "codeVerifier": "<if PKCE>"}
```

- **Staff** (the token's `tid` is the teambackoffice.com directory, `microsoft_oauth_staff_tenant_id`): `200`, logged in
  as `admin`. A new email gets a GrowthX user (no password) with `GrowthX Admin` (audit `staff.auto_provision`); an
  existing user gets the role if missing. A user disabled in GrowthX stays blocked (`403 account_unavailable`). Guests of
  that directory (`#EXT#`) are not staff.
- **Customers** (any other directory, and personal Microsoft accounts) behave like Google and can **never** be admin,
  even with an `@teambackoffice.com` email:
  - the Microsoft account (`tid.oid`) is already linked → `200`;
  - else an existing user is matched by email **only when the email is verified**: a personal account, or a work
    account with the optional claim `xms_edov` true. An unverified email that already has an account →
    `409 email_unverified` ("sign in another way, then link Microsoft from Account settings");
  - a new email → `202 {"signupRequired": true, "signupToken": "gxs_…", "email", "name", "provider", "emailVerified"}`
    → sign-up form, then `auth.signup` with `"socialToken": "<signupToken>"`. If `emailVerified` is `false` the form also
    needs the emailed code (`auth.send_signup_code`, `emailCode`). `signInOnly: true` → `404 no_account`.
- `400 microsoft_failed`, `403 account_unavailable`, `503 microsoft_unavailable` → back to the login page with a message.

### 5.12c Sign in or sign up with GitHub (web)

Like Google. **"Continue with GitHub"** → `https://github.com/login/oauth/authorize` with `client_id`,
`redirect_uri={website}/api/auth/github/callback`, `scope=read:user user:email`, `state` (httpOnly cookie) and PKCE.
The callback posts `POST {GROWTHX_API_URL}.auth.github {"code", "codeVerifier"}`. Core uses only the **primary verified**
email (`403 email_not_verified` if there is none) and the numeric GitHub id as the stable id. Responses are as for Google:
`200` session, `202` with a `signupToken` (→ `auth.signup` `socialToken`), `404 no_account` with `signInOnly`,
`403 account_unavailable` (disabled, staff, or an admin account: GitHub never opens admin), `400 github_failed`,
`503 github_unavailable`, `429`.

### 5.12d Sign in or sign up with Apple (web)

Like Google, with three differences. **"Continue with Apple"** → `https://appleid.apple.com/auth/authorize` with
`client_id` (the Services ID), `redirect_uri={website}/api/auth/apple/callback`, `response_type=code`,
`response_mode=form_post` (required with `scope=name email`), `state` and `nonce` (no PKCE). Apple then sends the
visitor back with a **cross-site form POST** (`code`, `state`, and a `user` JSON with the name on the *first*
authorization only), so the website's flow cookie must be `SameSite=None; Secure`. The callback posts
`POST {GROWTHX_API_URL}.auth.apple {"code", "nonce", "name"?}`. Core checks `iss`, `aud`, `exp` and the nonce and uses
`sub` as the stable id; the email must be verified and may be a private-relay address (`@privaterelay.appleid.com`),
which only matches an existing account when identical. Responses are as for Google: `200` session, `202` with a
`signupToken`, `404 no_account` with `signInOnly`, `403 email_not_verified`/`account_unavailable` (Apple never opens
admin), `400 apple_failed`, `503 apple_unavailable`, `429`. Setup: `docs/apple-signin-setup.md`.

**Signup tokens** are provider-agnostic (`gxs_…`, 30 minutes, one account). `auth.signup` takes `socialToken`;
`googleSignupToken` still works as the same field.

### 5.13 Account settings (any role)

- `user.hasPassword` (in `auth.me` and every session) is `false` for a Google sign-up that never set a password: show
  "Set a password" (Forgot password) instead of "Change password".
- `POST auth.change_password {currentPassword, newPassword}` → `200` with a new session for this device; **replace the
  stored tokens**, because every other session (this one's old tokens included) is revoked. `newPassword`: 10–128
  characters, a letter and a number. Errors: `422 wrong_password` (`fields.currentPassword`), `422` with
  `fields.newPassword`, `409 no_password`, `429` after 5 tries in 15 minutes.
- `user.socialLogins` (`["google","microsoft","github","apple"]` subset) lists the linked sign-in providers. Link one:
  start the provider's redirect in link mode, then `POST auth.link_provider {provider, code, codeVerifier}` (Apple: `nonce` instead of `codeVerifier`) with the
  user's token (`409 already_linked`, `provider_linked`, `not_linkable`). Unlink: `POST auth.unlink_provider {provider}`
  (`404 not_linked`; `409 last_sign_in_method` when it is the last way in and there is no password). Both return the user.
- `POST auth.logout_others {}` → `{ok: true, revoked: <n>}`; this session stays.

### 5.14 Referral link clicks

From the `/r/CODE` page's server code, after skipping link previews, bots and prefetches:
`POST referral.record_click {code, landingPath?}` with `X-GrowthX-Web-Key` and the visitor's IP in
`X-GrowthX-Client-IP` → always `202 {counted}`. One click per code and visitor IP every 30 minutes. Fire-and-forget,
short timeout. `partner.referral_stats` then returns `clicks`.

### 5.15 Custom domains (customer)

One domain the customer owns per site, on paid plans (`403 plan_required` for a trial). A subdomain
(`app.noorsolar.com`) can use a CNAME (`recommended`) or an A record to the proxy IP; a root domain (`noorsolar.com`)
an A record only. The A record and root domains need `growthx_custom_domain_ip` in Core's site_config. The shape is the website's proposal from PR #42, adopted:

- `GET customer.custom_domain?id=` → `{customDomain}` (null when none).
- `POST customer.add_custom_domain {id, domain}` → `201 CustomDomain` at `pending_dns`, with the record options in
  `records` (`host` as most providers want it, `@` for a root domain; `value` the site's address or the IP; add one).
  Errors: `422` (`fields.domain`: not a domain, ours, or a root domain without the IP), `409 domain_exists` / `domain_taken` / `site_not_ready`, `403 plan_required`.
- `POST customer.check_custom_domain {id}` ("Check now", 6 a minute per site) → `CustomDomain`. `pending_dns` with
  `dnsProblem` + `message` until the record is right → `verifying` (HTTPS certificate) → `active`. Core also checks
  every 10 minutes. `failed` (no `dnsProblem`, see `message`): certificate failed, or another Press site has the domain.
- `POST customer.remove_custom_domain {id}` → `{ok: true}`; `404` if none, `503 hosting_unavailable` if Press is down.
- Once `active`, "Open my app" goes to the custom domain.

### 5.16 "Sign in with GrowthX" on a site (sign-in only)

The button on a site's login page (growthx_theme) goes to `<website>/login?site=<host>`; `host` may be the site's
`<sub>.tbogrowthx.com` address or its active custom domain.

- `GET auth.site_info?site=` (public, 60 a minute per IP) → `{siteName, siteUrl, loginUrl}`; `404 site_not_found`.
  Show "Sign in to <siteName>" without "Start a free trial".
- `auth.google {..., signInOnly: true}` → `404 no_account` for an email with no account (no sign-up token).
- Signed in: show "Continue to <siteName> as <email>"; on press, `POST auth.site_login {site}` → `{redirectUrl}`.
  Send the browser there and nowhere else. Never call it on page load.
- Errors: `403 not_linked` (`message` + `loginUrl`, the site's own login, for staff), `409 site_unavailable`
  (suspended), `404 site_not_found`.

### 5.17 Website content: blog and SEO (phase 1 built)

**Phase 1 is built; phase 2 is proposed.** The full contract is the `content` tag in `openapi.yaml`. In short:

**Phases.** Phase 1 is `content.posts`, `content.post` and `content.sitemap` only. Editors write posts in
the /content portal (they can't sign in to Core desk, §5.1); admins can also write them in Core desk (GX
Website Post). Posts are text-only (image fields are `null`), and
every site keeps its built-in SEO defaults. Everything else below is phase 2. Phase 2 keeps the phase 1
response shapes.

- **Sites' servers:** `content.site` (phase 2), `content.posts`, `content.post` and `content.sitemap` (`?site=growthx|printagx|willpex|billax|phoebix|stayvex`). These return live content only. Send `X-GrowthX-Web-Key` to skip the per-IP limit (all six sites share one server address). Cache for 5 minutes and keep the last copy if Core is down.
- **/admin → Website content:** the `admin.*content*` endpoints, for the `admin` and new `content_editor` roles. A `content_editor` gets `403` on every other admin endpoint, so show them only this section.
- **Editor sign-in:** a `content_editor` signs in with their password and then a code from their authenticator app (`auth.login` → `202`, then `auth.login_code`, §5.1). The app is set up from Core's email only. Admins sign in as before.
- **Page text (built), product sites only:** `content.page_texts?site=printagx|willpex|billax|phoebix|stayvex` returns `{site, pages, version}`: the published values of every page (and of `_shared`, text on every page). A page not in `pages` shows the site's built-in text. `growthx` or any other site is `404 site_not_found`. Cache it like the calls above.
- **Page-text drafts (built), for preview mode:** `content.page_texts_draft?site=` has the same shape, built from the drafts; a page without a draft is left out. Only the product server's key opens it: no key, the website's key or a wrong key is `403 forbidden`.
- **The product server's key:** Core's `growthx_product_web_key` (`GROWTHX_WEB_KEY` on the product server), sent in the same `X-GrowthX-Web-Key` header. Core accepts it for `content.*` only: it skips the per-IP limit and opens `content.page_texts_draft`. It is never the website's key: with it Core ignores `X-GrowthX-Client-IP`, and `referral.record_click` answers `403 forbidden`.
- **Page text in /admin (built):** `admin.page_texts?site=` (one summary per saved page), `admin.page_text?site&path`, `POST admin.save_page_text_draft {site, path, values, expectedDraftUpdatedAt}`, `POST admin.publish_page_text {site, path, expectedDraftUpdatedAt, note?}`, `admin.page_text_versions?site&path`, `POST admin.restore_page_text_version {site, path, version, expectedDraftUpdatedAt}` and `POST admin.discard_page_text_draft {site, path, expectedDraftUpdatedAt}`. Send back the `draftUpdatedAt` you loaded as `expectedDraftUpdatedAt` (leave it out only when it was `null`); `409 edit_conflict` means someone else changed the draft, so reload. Only publish changes the live page. `growthx` or any other site is `422 fields.site`.
- **Images:** `admin.upload_content_image` (multipart). Core checks and re-encodes the image, stores it in S3 behind the media CDN, and returns the URL. Posts store only that URL.
- **Markdown:** render with raw HTML switched off. Core refuses link/image targets other than `http(s)`, `mailto:` and relative paths.
- **Redirects:** same-site paths, or `https://` on tbogrowthx.com, printagx.in, willpex.in, billax.in, phoebix.in, stayvex.in (and `www.`). Core rejects loops and chains.
- **Revalidate (built):** after a page SEO save or delete, a site settings change, a page-text publish, or a save or delete of a live post, Core POSTs a signed `/api/revalidate` to that site with body `{site, paths}` (signature in the `content` tag). A scheduled post going live gets the same call within a minute. It is sent from a background job once the change is saved: one try, 5-second timeout, never failing the save. A site with no secret in Core gets no call. Only changes made through the /content portal API send it, plus scheduled posts going live; edits in Core desk (GX Content Page, GX Content Site, GX Website Post) send no call of their own and wait for the site's normal cache. The 5-minute cache is the fallback: without a secret, after a desk edit, or when a call fails, changes show within 5 minutes.
- **Analytics:** `analyticsId` stays `null` in `content.site` until management approves tracking.
- **Page-text preview (Core side built; the sites' `/api/preview` route is not built yet):** when an editor clicks Preview, the portal calls `admin.page_text_preview_link?site=…&path=…` and opens the returned `url` in a new tab. The link works for 10 minutes. `409 preview_unavailable` means Core has no refresh secret for that site. `422 fields.path` means `_shared` or a path that isn't a plain page path: Core previews only `/`, or segments that each start with a letter or digit and use only letters, digits, `.`, `_` and `-`. The `url` is `<baseUrl>/api/preview?path=…&exp=…&sig=…`, and the site's route, `GET /api/preview?path&exp&sig`, must check these in order and refuse the request at the first that fails:
  1. `exp` must match `^\d{1,12}$`.
  2. `sig` must match `^[0-9a-f]{64}$`.
  3. `path` must fully match `^\/$|^(\/[A-Za-z0-9][A-Za-z0-9._-]*)+$`, the same rule as Core's.
  4. Compare `sig` in constant time with the hex HMAC-SHA256 of `preview:<exp>:<path>`. Use the site's `GROWTHX_REVALIDATE_SECRET` (the same secret as revalidate), with `exp` and `path` exactly as they arrived in the query.
  5. Refuse if `exp < now` or `exp > now + 660` (Unix seconds: the 600-second link plus 60 seconds of clock difference).
  6. Then call `draftMode().enable()` and redirect to `path`, exactly as given, on the site's own configured origin (for example `new URL(path, <configured origin>)`). Never use a host taken from the request.

  A revalidate message always starts with a digit and a preview message starts with `preview:`, so neither signature can be used as the other.

### 5.18 Support tickets

The customer Support page opens tickets instead of Contact requests; the public website Contact form still uses `contact.submit`.

Customer (role `customer`, own account only; another account's ticket is `404`, internal notes are never returned): `POST support.create {subject, message, category? billing|technical|site|other, priority? low|normal|high, tenantId?}` -> `201` ticket with `messages`; `GET support.tickets?status&page&pageSize`; `GET support.ticket?id=`; `POST support.reply {id, message}` (a resolved or pending ticket becomes `open`; closed gives `409 ticket_closed`); `POST support.close {id}`. Messages are plain text (max 5000 characters), so render them as text. There are no attachments.

Admin (role `admin`, changes are audit-logged): `GET admin.support_summary` (counts, unassigned, urgent, and `staff` to assign to), `GET admin.support_tickets?status&priority&category&assignee(me|unassigned|user id)&q&sort`, `GET admin.support_ticket?id=` (with internal notes), `POST admin.support_reply {id, message}` (sets `pending_customer`, first-response time, assigns the replier if nobody is), `POST admin.support_note {id, note}`, `POST admin.support_update {id, status?, priority?, assigneeId?}`. Status flow: open -> pending_customer/resolved/closed; pending_customer -> open/resolved/closed; resolved -> open/pending_customer/closed; closed -> open (`409 invalid_transition` otherwise).

Emails (best effort, text escaped, subject `[TKT-00001] ...`): new ticket -> support inbox; staff reply -> the customer; customer reply -> the assignee, else the support inbox. Internal notes are never emailed.

## 6. Error codes

| HTTP | `code` | When |
|---|---|---|
| 400 | `bad_request` | Body isn't a JSON object |
| 400 | `invalid_reset_key` | Reset key unknown, used or expired |
| 400 | `google_failed`, `google_signup_expired` | Google sign-in (§5.12) |
| 400 | `microsoft_failed`, `github_failed`, `apple_failed` | Microsoft sign-in (§5.12b); GitHub sign-in (§5.12c); Apple sign-in (§5.12d) |
| 400 | `email_code_expired` | Sign-up email code expired, never sent, or 5 wrong tries (§5.4) |
| 403 | `email_not_verified`, `account_unavailable` | Google sign-in (§5.12); Microsoft sign-in (§5.12b) |
| 409 | `domain_exists`, `domain_taken` | Custom domains (§5.15) |
| 403 | `not_linked` | "Sign in with GrowthX": not this site's owner; has `loginUrl` (§5.16) |
| 404 | `site_not_found`, `no_account` | "Sign in with GrowthX" (§5.16); Microsoft sign-in with no account (§5.12b) |
| 409 | `site_unavailable` | "Sign in with GrowthX": the site is suspended (§5.16) |
| 403 | `plan_required` | Custom domains on a trial (§5.15) |
| 409 | `email_unverified` | Microsoft sign-in: the email has an account but isn't verified (§5.12b) |
| 409 | `already_linked`, `provider_linked`, `not_linkable`, `last_sign_in_method` | Link / unlink a sign-in provider (§5.13) |
| 404 | `not_linked` | Unlink a provider that isn't linked (§5.13) |
| 409 | `already_staff`, `user_disabled`, `self_lockout`, `last_admin`, `shared_account` | Admin team: disabling someone who also has a customer/partner role; already on the team; account disabled; you can't disable/demote/remove yourself; the last enabled admin can't be disabled/demoted/removed |
| 409 | `no_password`, `invalid_transition` | Account settings (§5.13); admin customer actions (§5.9) |
| 422 | `wrong_password` | Change password: current password wrong (§5.13) |
| 400 | `payment_verification_failed` | Gateway signature doesn't match |
| 401 | `unauthenticated` | No token, or the token expired or was revoked → refresh once, then log in |
| 401 | `invalid_credentials` | Wrong email or password |
| 401 | `invalid_token` | Refresh token unusable → log in |
| 401 | `invalid_code`, `code_expired` | Content editor code step: wrong code (try again); ticket unusable → back to the password step (§5.1) |
| 403 | `forbidden` | Wrong role for this endpoint |
| 404 | `not_found` | Doesn't exist, or isn't yours |
| 405 | `method_not_allowed` | e.g. POST to a GET endpoint |
| 409 | `email_taken`, `site_not_ready`, `not_retryable`, `idempotency_conflict`, `slot_taken` | See the endpoints above |
| 422 | `validation_failed`, `invalid_plan` | See `fields` |
| 429 | `rate_limited` | Wait `Retry-After` seconds. A content editor's account with 10 wrong codes in 24 hours gets it from `auth.login_code` and `auth.login` (§5.1) |
| 500 | `internal_error` | Show a friendly message with `reference` |
| 503 | `payment_unavailable` | Gateway not configured or unreachable |
| 503 | `google_unavailable` | Google sign-in not configured or Google unreachable |
| 503 | `microsoft_unavailable` | Microsoft sign-in not configured or Microsoft unreachable |
| 503 | `github_unavailable` | GitHub sign-in not configured or GitHub unreachable |
| 503 | `apple_unavailable` | Apple sign-in not configured or Apple unreachable |
| 503 | `email_unavailable` | The sign-up code email couldn't be sent (§5.4), or a content editor's authenticator setup email couldn't be queued (§5.1) |
| 503 | `hosting_unavailable` | Press couldn't be reached to remove a custom domain (§5.15) |

## 7. What the web app needs to add

1. **Unwrap nothing.** Read the body directly, and map errors from `error.code`.
2. **Session:**
   - store `refreshToken` and `refreshExpiresAt` next to `accessToken` in `gx_session`,
   - refresh on the server before `expiresAt` (or on a 401), in a single place,
   - replace both tokens after every refresh.
3. **Routes:** switch the paths to the table in §4 (ids go in `?id=` or the body).
4. **Plans:** use per-interval plan ids. Group by `name` for the toggle.
5. **Changed shapes:**
   - Invoice has `subtotal`, `tax` and `total`, with statuses `draft | open | overdue | paid | void`.
   - Subscription adds `suspended`, `trialEndsAt`, `cancelAtPeriodEnd` and `siteId`.
   - Plan adds `productSlug`. Price adds `gstIncluded`.
   - Product adds `availability`.
   - PartnerSummary adds `referralUrl`, and `openLeads` can be `null`.
6. **Checkout:** use the neutral shape (OI-3), and handle `503 payment_unavailable`.
7. **New pages:**
   - `/reset-password?key=…` (from the reset email),
   - `/r/CODE` (referral welcome page: "<partner> invited you"; also accepts `/signup?ref=CODE`),
   - `/login` and `/forgot-password` (linked from the welcome email when a site is ready; it then says to click
     "Open app").

   Tell me if your paths differ; they're one setting (`growthx_web_url`) plus these paths.
8. **Mock:** regenerate it from `openapi.yaml`.

## 8. Test access

| | |
|---|---|
| Local API | `http://192.168.1.13:8002/api/method/growthx_core.api.v1`. Works only while my laptop is serving and you're on the office network. Ping me if it's down. |
| Demo users | `customer@growthx.test` (has a ready Solar site), `partner@growthx.test` (active partner, code `OKAFOR-7GB`), `admin@growthx.test` |
| Password | Sent to you separately. It is **not** in this file or in Git. |
| Make your own | `auth.signup` with any email. Provisioning finishes in about 1 s locally. |
| Staging | Pending DevOps. I'll send the URL and test accounts the same way once it exists. |

## 9. Open items affecting the web app

| ID | Item | State |
|---|---|---|
| OI-2 | Trial starts at sign-up or when the site is ready? Account kept if provisioning fails? | **Implemented for now:** the trial starts at sign-up, and the account is always kept. Waiting on the Lead. |
| OI-3 | Payment contract shape | Your neutral shape is in `openapi.yaml`. Please confirm. |
| OI-4 | Auth option | Option C, as above. Please confirm. |
| OI-5 | Base URL, route format, envelope | As above. Please confirm. |
| OI-6 | Browser → Next.js CSRF | Yours and the Lead's |
| — | Open-app token exchange on the tenant | **Done** (`growthx_theme.sso.login` + `tenant.redeem_login`). Works locally end to end; staging needs Press to write the tenant's site config (DevOps). |
| — | Appointments: video provider and the expert list | Endpoints are live. Which video service to use (the link template) and who the experts are: the Lead. Until set, the confirmation says the link follows separately. |
| — | Caching `catalogue.products` / `catalogue.plans` for 5 minutes on the website | Web's proposal. **To confirm:** can a price change take up to 5 minutes to show? `appointments.slots` must never be cached. |
| — | Real Press provisioning | DevOps (Press API), then me |
| — | Business rules (prices, GST, trial, commission) | Price and GST decided (D6): Lifetime ₹1,50,000 including GST. Trial 7 days. Commission (D8) is still with the Lead. |
