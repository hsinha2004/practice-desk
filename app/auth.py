"""Passwords, sessions and the two access checks every tenant-scoped endpoint goes through.

  require_firm_role(user, firm_id, roles)  -> the caller is a member of the firm with one of the roles
  require_workspace(user, workspace_id)    -> the caller may open this client workspace:
        owner/admin of the workspace's firm, or an accountant/client user explicitly assigned to it.

Anything else is answered with 404 "not found", whether the workspace exists in another firm, exists
in the same firm but is unassigned, or does not exist: callers cannot probe for other tenants' ids.
"""
import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request

from app import config, db

COOKIE = "pd_session"
ROLES = ("owner", "admin", "accountant", "client")
MANAGER_ROLES = ("owner", "admin")


def hash_password(pw):
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def verify_password(pw, stored):
    try:
        _, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(conn, user_id):
    token = secrets.token_urlsafe(32)
    t = db.now()
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (t,))  # housekeeping: expired sessions do not pile up
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?)", (_token_hash(token), user_id, t, t + config.SESSION_DAYS * 86400))
    return token


def drop_session(conn, token):
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))


def current_user(request: Request):
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Sign in required")
    conn = db.connect()
    u = db.row(conn, """SELECT u.id, u.email, u.name FROM sessions s JOIN users u ON u.id = s.user_id
                        WHERE s.token_hash=? AND s.expires_at > ?""", _token_hash(token), db.now())
    if not u:
        raise HTTPException(401, "Session expired; sign in again")
    return u


def require_firm_role(conn, user, firm_id, roles=ROLES):
    m = db.row(conn, "SELECT role FROM memberships WHERE firm_id=? AND user_id=?", firm_id, user["id"])
    if not m:
        raise HTTPException(404, "Firm not found")
    if m["role"] not in roles:
        raise HTTPException(403, f"This action needs one of the roles: {', '.join(roles)}")
    return m["role"]


def require_workspace(conn, user, workspace_id):
    ws = db.row(conn, """SELECT w.id, w.firm_id, w.name, w.index_version, f.name AS firm_name, m.role
                         FROM workspaces w JOIN firms f ON f.id = w.firm_id
                         JOIN memberships m ON m.firm_id = w.firm_id AND m.user_id = ?
                         WHERE w.id = ?""", user["id"], workspace_id)
    if not ws:
        raise HTTPException(404, "Client workspace not found")
    if ws["role"] not in MANAGER_ROLES and not db.row(
            conn, "SELECT 1 AS ok FROM assignments WHERE workspace_id=? AND user_id=?", workspace_id, user["id"]):
        raise HTTPException(404, "Client workspace not found")
    return ws


def accessible_workspaces(conn, user):
    return db.rows(conn, """
        SELECT w.id, w.name, w.firm_id, f.name AS firm_name, m.role FROM workspaces w
        JOIN firms f ON f.id = w.firm_id
        JOIN memberships m ON m.firm_id = w.firm_id AND m.user_id = ?
        WHERE m.role IN ('owner','admin')
           OR EXISTS (SELECT 1 FROM assignments a WHERE a.workspace_id = w.id AND a.user_id = ?)
        ORDER BY f.name, w.name""", user["id"], user["id"])


def new_invite_token():
    token = secrets.token_urlsafe(24)
    return token, _token_hash(token)


invite_hash = _token_hash
