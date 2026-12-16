# Access control

## Roles

| Capability | owner | admin | accountant | client |
|---|:-:|:-:|:-:|:-:|
| See every client workspace of the firm | ✓ | ✓ | only assigned | only assigned (normally one) |
| Upload, view, retry, export, ask inside a visible workspace | ✓ | ✓ | ✓ | ✓ |
| Create workspaces, assign members, invite accountants or clients | ✓ | ✓ | – | – |
| Invite admins | ✓ | – | – | – |
| Anything in another firm | – | – | – | – |

## The single check

Every route under `/api/workspaces/{ws}/…` starts with `require_workspace(conn, user, ws)` (`app/auth.py`):

```sql
SELECT w.*, f.name AS firm_name, m.role
FROM workspaces w JOIN firms f ON f.id = w.firm_id
JOIN memberships m ON m.firm_id = w.firm_id AND m.user_id = :user
WHERE w.id = :ws
  AND (m.role IN ('owner','admin')
       OR EXISTS (SELECT 1 FROM assignments a WHERE a.workspace_id = w.id AND a.user_id = :user))
```

No row means **404 "Client workspace not found"**, whether the workspace does not exist, belongs to another firm, or exists but is
not assigned to you. The returned row (with `firm_id`) then scopes every later query. A document lookup is
`WHERE id = :doc AND workspace_id = :ws AND firm_id = :firm`, so a valid document id pasted into another workspace's URL is also 404.

This covers **files** (`/file`, `/pages/{n}.png`), **status** (`/documents`, `/documents/{id}`), **extracted data** (`/extraction`),
**chat history** (`/chat`, keyed by workspace and user), **search** (`/search`, `/ask`; the SQL also requires `status='ready'`),
**exports** (`/export.json`) and **citation links** (the UI route `#/w/{ws}/doc/{doc}?page&hl` only calls the endpoints above).

Firm administration routes use `require_firm_role(conn, user, firm, roles)`. That returns 404 if you are not in the firm, or 403 if you are but your
role is not allowed.

## Sessions, sign-up, invites, CSRF

- **Sessions:** a random 32-byte token in an HttpOnly, SameSite=Lax cookie (Secure when `PD_SECURE_COOKIES=1`). Only its SHA-256 is stored server-side.
  Logout deletes the row. Sessions expire after 7 days.
- **Sign-up never grants access to an existing firm.** Without an invite it creates a new firm with the caller as owner. The firm name is not an identifier,
  so a second "Ledgerline Associates" is a separate tenant (evaluation check A4).
- **Invites:** issued by an owner or admin. They bind the email, role and (for clients) workspace, expire after 7 days, and are single-use.
  Only the token hash is stored.
- **CSRF:** state-changing API calls must carry `X-Requested-With: practice-desk`. A cross-site form cannot set it, and a cross-site `fetch` with it
  triggers a CORS preflight, which this server does not allow.
- **Content safety:** extracted text is untrusted data. The UI inserts it only as text nodes (never `innerHTML`). The CSP is `script-src 'self'`,
  and responses send `nosniff`. Original files are served with their sniffed MIME type.
- **Brute force:** 10 login or sign-up attempts per email per 5 minutes.

## Client switching

The UI keeps no chat context across workspaces. Each workspace's Ask page loads `/workspaces/{ws}/chat` (this user's history for that workspace
only), and every `/ask` request is stateless on the server: no conversation memory is carried between requests or workspaces. The active firm and
client are shown in the top bar and in each page heading (`Firm › Client`).
