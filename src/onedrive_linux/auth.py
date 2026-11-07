"""
Authentication & Single-Per-Organization Entra ID Application Provisioning.
Supports Personal Microsoft Accounts (consumers) and Business / Entra ID Accounts (organizations).
Guarantees that if an Entra App is required, the user is prompted and only 1 app named
'OneDrive-Linux-Flatpak-Sync' is created per organization, saving the App ID and metadata to config.json.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from . import CANONICAL_ENTRA_APP_NAME
from .config import (
    BOOTSTRAP_GRAPH_CLIENT_ID,
    DEFAULT_PERSONAL_CLIENT_ID,
    DEFAULT_REDIRECT_URI,
    AccountConfig,
    ConfigManager,
    EntraOrgAppConfig,
)

# Microsoft Graph App ID and Strictly User-Based Delegated Permission Scope IDs (type="Scope", never "Role")
MS_GRAPH_RESOURCE_APP_ID = "00000003-0000-0000-c000-000000000000"
MS_GRAPH_DELEGATED_SCOPES = [
    {"id": "e1fe6dd8-ba31-4d61-89e7-88639da4683d", "type": "Scope", "name": "User.Read"},
    {"id": "5c28f0bf-8a70-41f1-8ab2-9032436ddb65", "type": "Scope", "name": "Files.ReadWrite"},
    {"id": "75359482-378d-4052-8f01-80520e7db3cd", "type": "Scope", "name": "Files.ReadWrite.All"},
    {"id": "7427e0e9-2fba-42fe-b0c0-848c9e6a8182", "type": "Scope", "name": "offline_access"},
]

# Least-privilege user-based delegated scopes: users can ONLY access their own OneDrive and
# files/folders explicitly shared with them (never tenant-wide Sites.ReadWrite.All or Directory.Read.All)
DEFAULT_SCOPES = ["User.Read", "Files.ReadWrite", "Files.ReadWrite.All", "offline_access"]
ADMIN_BOOTSTRAP_SCOPES = [
    "Application.ReadWrite.All",
    "User.Read",
]


def generate_pkce_pair() -> Tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class ReusableHTTPServer(http.server.HTTPServer):
    allow_reuse_address = True


class EntraAuthManager:
    """Handles Personal & Business OAuth2 flows and Single-Per-Org Entra App creation."""

    def __init__(self, config: ConfigManager, session: Optional[requests.Session] = None):
        self.config = config
        self.session = session or requests.Session()
        self.last_bootstrap_tokens: Optional[Dict[str, Any]] = None

    def discover_tenant_id(self, email_or_domain: str) -> Tuple[str, str]:
        """
        Resolves an email or domain (e.g. 'alice@contoso.com' or 'contoso.com')
        to (tenant_id, tenant_domain) via OpenID configuration discovery.
        """
        domain = email_or_domain.strip()
        if "@" in domain:
            domain = domain.split("@", 1)[1].strip()
        if not domain or domain.lower() in ("outlook.com", "hotmail.com", "live.com", "msn.com", "consumers"):
            return "consumers", domain or "consumers"
        if domain.lower() in ("organizations", "common"):
            return "organizations", "organizations"

        url = f"https://login.microsoftonline.com/{domain}/v2.0/.well-known/openid-configuration"
        try:
            resp = self.session.get(url, timeout=10)
            if resp.status_code == 200:
                issuer = resp.json().get("issuer", "")
                parts = [p for p in issuer.split("/") if p]
                for p in parts:
                    if len(p) == 36 and p.count("-") == 4:
                        return p, domain
        except Exception:
            pass
        return domain, domain

    def find_existing_org_entra_app(self, admin_access_token: str) -> Optional[Dict[str, Any]]:
        """
        Queries Microsoft Graph in the organization's tenant for an existing application
        with the canonical displayName 'OneDrive-Linux-Flatpak-Sync'.
        Guarantees only 1 app per org is ever created.
        """
        headers = {
            "Authorization": f"Bearer {admin_access_token}",
            "Accept": "application/json",
        }
        filter_expr = f"displayName eq '{CANONICAL_ENTRA_APP_NAME}'"
        url = "https://graph.microsoft.com/v1.0/applications"
        resp = self.session.get(url, headers=headers, params={"$filter": filter_expr}, timeout=15)
        if resp.status_code == 200:
            apps = resp.json().get("value", [])
            if apps:
                return apps[0]

        # Also check servicePrincipals in case the app is registered and visible as a servicePrincipal
        sp_url = "https://graph.microsoft.com/v1.0/servicePrincipals"
        sp_resp = self.session.get(sp_url, headers=headers, params={"$filter": filter_expr}, timeout=15)
        if sp_resp.status_code == 200:
            sps = sp_resp.json().get("value", [])
            if sps:
                return {
                    "appId": sps[0].get("appId"),
                    "id": sps[0].get("id"),
                    "displayName": CANONICAL_ENTRA_APP_NAME,
                }
        resp.raise_for_status()
        return None

    def create_org_entra_app(
        self,
        admin_access_token: str,
        redirect_uri: str = DEFAULT_REDIRECT_URI,
    ) -> Dict[str, Any]:
        """
        Creates the single per-org Entra ID Application with the fixed canonical name
        'OneDrive-Linux-Flatpak-Sync' and provisions its ServicePrincipal & permission grants.
        First checks if one already exists to prevent duplicates.
        """
        existing = self.find_existing_org_entra_app(admin_access_token)
        if existing:
            return existing

        headers = {
            "Authorization": f"Bearer {admin_access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        redirect_uris = list(
            dict.fromkeys(
                [
                    redirect_uri,
                    "http://localhost",
                    "http://localhost:8400",
                    "http://localhost:8400/callback",
                    "https://login.microsoftonline.com/common/oauth2/nativeclient",
                ]
            )
        )
        payload = {
            "displayName": CANONICAL_ENTRA_APP_NAME,
            "signInAudience": "AzureADandPersonalMicrosoftAccount",
            "isFallbackPublicClient": True,
            "publicClient": {"redirectUris": redirect_uris},
            "requiredResourceAccess": [
                {
                    "resourceAppId": MS_GRAPH_RESOURCE_APP_ID,
                    "resourceAccess": [
                        {"id": item["id"], "type": item["type"]} for item in MS_GRAPH_DELEGATED_SCOPES
                    ],
                }
            ],
            "tags": ["OneDriveLinuxFlatpak", "SingleOrgInstance"],
        }
        resp = self.session.post(
            "https://graph.microsoft.com/v1.0/applications",
            headers=headers,
            json=payload,
            timeout=20,
        )
        if resp.status_code >= 400:
            # Fallback to AzureADMyOrg if tenant policy restricts AzureADandPersonalMicrosoftAccount
            payload["signInAudience"] = "AzureADMyOrg"
            resp = self.session.post(
                "https://graph.microsoft.com/v1.0/applications",
                headers=headers,
                json=payload,
                timeout=20,
            )
        if resp.status_code >= 400:
            try:
                err_detail = resp.json().get("error", {}).get("message", resp.text)
            except Exception:
                err_detail = resp.text
            raise RuntimeError(
                f"Microsoft Graph failed to create '{CANONICAL_ENTRA_APP_NAME}' (HTTP {resp.status_code}): {err_detail}"
            )
        created_app = resp.json()

        # Provision the Service Principal in the tenant and grant tenant-wide delegated scopes
        app_id = created_app.get("appId")
        if app_id:
            try:
                sp_resp = self.session.post(
                    "https://graph.microsoft.com/v1.0/servicePrincipals",
                    headers=headers,
                    json={"appId": app_id, "tags": ["WindowsAzureActiveDirectoryIntegratedApp"]},
                    timeout=15,
                )
                client_sp_id = sp_resp.json().get("id") if sp_resp.status_code in (200, 201) else None
                if client_sp_id:
                    graph_sp_resp = self.session.get(
                        "https://graph.microsoft.com/v1.0/servicePrincipals",
                        headers=headers,
                        params={"$filter": f"appId eq '{MS_GRAPH_RESOURCE_APP_ID}'"},
                        timeout=15,
                    )
                    if graph_sp_resp.status_code == 200:
                        graph_sps = graph_sp_resp.json().get("value", [])
                        if graph_sps:
                            resource_sp_id = graph_sps[0].get("id")
                            self.session.post(
                                "https://graph.microsoft.com/v1.0/oauth2PermissionGrants",
                                headers=headers,
                                json={
                                    "clientId": client_sp_id,
                                    "consentType": "AllPrincipals",
                                    "resourceId": resource_sp_id,
                                    "scope": " ".join(DEFAULT_SCOPES),
                                },
                                timeout=15,
                            )
            except Exception:
                pass
        return created_app

    def acquire_bootstrap_admin_token(
        self,
        tenant: str = "organizations",
        login_hint: Optional[str] = None,
        port: int = 8400,
        open_browser: bool = True,
    ) -> Dict[str, Any]:
        """
        Acquires a Microsoft Graph token using Microsoft's public Graph CLI client ID
        (or an existing Azure CLI session if available) so Option 1 can query/create the
        organization's single 'OneDrive-Linux-Flatpak-Sync' Entra App without requiring
        the user to manually paste a bearer token.
        """
        # 1. Check if Azure CLI ('az') is installed and already has a valid Graph token for this tenant
        if shutil.which("az"):
            try:
                cmd = ["az", "account", "get-access-token", "--resource", "https://graph.microsoft.com", "-o", "json"]
                if tenant and tenant not in ("organizations", "common", "consumers"):
                    cmd.extend(["--tenant", tenant])
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                if proc.returncode == 0 and proc.stdout.strip():
                    az_data = json.loads(proc.stdout) if "json" in globals() else __import__("json").loads(proc.stdout)
                    if az_data.get("accessToken"):
                        tokens = {
                            "access_token": az_data["accessToken"],
                            "refresh_token": "",
                            "expires_at": time.time() + 3600,
                        }
                        self.last_bootstrap_tokens = tokens
                        return tokens
            except Exception:
                pass

        # 2. Interactive browser OAuth2 PKCE bootstrap using Microsoft Graph Command Line Tools public client ID
        auth_tenant = tenant if tenant and tenant not in ("", "consumers") else "organizations"
        tokens = self.run_loopback_oauth_flow(
            client_id=BOOTSTRAP_GRAPH_CLIENT_ID,
            tenant=auth_tenant,
            scopes=ADMIN_BOOTSTRAP_SCOPES,
            login_hint=login_hint,
            port=port,
            open_browser=open_browser,
        )
        self.last_bootstrap_tokens = tokens
        return tokens

    def ensure_single_org_entra_app(
        self,
        tenant_id: str,
        tenant_domain: str,
        admin_access_token: Optional[str] = None,
        prompt_create_callback: Optional[Callable[[str, str], Tuple[bool, Optional[str]]]] = None,
        redirect_uri: str = DEFAULT_REDIRECT_URI,
        login_hint: Optional[str] = None,
    ) -> EntraOrgAppConfig:
        """
        Ensures the organization has its single Entra App ('OneDrive-Linux-Flatpak-Sync') configured
        and saves its App ID & metadata to config.json.

        Order of resolution:
        1. Saved organization config in ~/.config/onedrive-linux/config.json.
        2. Query Microsoft Graph in the tenant (if admin_access_token is already provided) for
           an existing app named 'OneDrive-Linux-Flatpak-Sync'.
        3. Prompt the user via prompt_create_callback(tenant_domain, CANONICAL_ENTRA_APP_NAME):
           - Returns (should_create_via_graph, manual_client_id).
           - If manual_client_id is provided, saves it with the canonical name.
           - If should_create_via_graph is True and admin_access_token is None, automatically runs
             acquire_bootstrap_admin_token() via browser sign-in, checks if 'OneDrive-Linux-Flatpak-Sync'
             already exists in the org, creates it if absent, and saves it to config.json.
        """
        saved = self.config.get_org_entra_app(tenant_id) or self.config.get_org_entra_app(tenant_domain)
        if saved and saved.app_id:
            return saved

        if admin_access_token:
            existing = self.find_existing_org_entra_app(admin_access_token)
            if existing and existing.get("appId"):
                org_cfg = EntraOrgAppConfig(
                    tenant_id=tenant_id,
                    tenant_domain=tenant_domain,
                    app_id=existing["appId"],
                    object_id=existing.get("id", ""),
                    app_name=CANONICAL_ENTRA_APP_NAME,
                    redirect_uri=redirect_uri,
                )
                self.config.save_org_entra_app(org_cfg)
                return org_cfg

        # Prompt the user before creating the Entra App (or accepting an existing org Client ID)
        should_create = True
        manual_client_id: Optional[str] = None
        if prompt_create_callback is not None:
            should_create, manual_client_id = prompt_create_callback(tenant_domain or tenant_id, CANONICAL_ENTRA_APP_NAME)

        if manual_client_id:
            org_cfg = EntraOrgAppConfig(
                tenant_id=tenant_id,
                tenant_domain=tenant_domain,
                app_id=manual_client_id.strip(),
                object_id="",
                app_name=CANONICAL_ENTRA_APP_NAME,
                redirect_uri=redirect_uri,
            )
            self.config.save_org_entra_app(org_cfg)
            return org_cfg

        if not should_create:
            raise RuntimeError(
                f"Entra App '{CANONICAL_ENTRA_APP_NAME}' creation was cancelled by user and no Client ID was provided."
            )

        # Option 1 selected: if no admin_access_token was pasted, automatically sign in via Bootstrap Graph flow
        if not admin_access_token:
            bootstrap_tokens = self.acquire_bootstrap_admin_token(
                tenant=tenant_id or tenant_domain or "organizations",
                login_hint=login_hint,
            )
            admin_access_token = bootstrap_tokens["access_token"]

        # Check first if 'OneDrive-Linux-Flatpak-Sync' already exists in the tenant so only 1 per org is created
        existing = self.find_existing_org_entra_app(admin_access_token)
        if existing and existing.get("appId"):
            # Ensure existing app is locked down to strictly user-based delegated scopes
            if existing.get("id"):
                try:
                    self.session.patch(
                        f"https://graph.microsoft.com/v1.0/applications/{existing['id']}",
                        headers={
                            "Authorization": f"Bearer {admin_access_token}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "requiredResourceAccess": [
                                {
                                    "resourceAppId": MS_GRAPH_RESOURCE_APP_ID,
                                    "resourceAccess": [
                                        {"id": item["id"], "type": "Scope"} for item in MS_GRAPH_DELEGATED_SCOPES
                                    ],
                                }
                            ]
                        },
                        timeout=15,
                    )
                except Exception:
                    pass
            org_cfg = EntraOrgAppConfig(
                tenant_id=tenant_id,
                tenant_domain=tenant_domain,
                app_id=existing["appId"],
                object_id=existing.get("id", ""),
                app_name=CANONICAL_ENTRA_APP_NAME,
                redirect_uri=redirect_uri,
            )
            self.config.save_org_entra_app(org_cfg)
            self.last_bootstrap_tokens = None  # Never persist admin bootstrap token as user session token
            return org_cfg

        try:
            created = self.create_org_entra_app(admin_access_token=admin_access_token, redirect_uri=redirect_uri)
            org_cfg = EntraOrgAppConfig(
                tenant_id=tenant_id,
                tenant_domain=tenant_domain,
                app_id=created["appId"],
                object_id=created.get("id", ""),
                app_name=CANONICAL_ENTRA_APP_NAME,
                redirect_uri=redirect_uri,
            )
            self.config.save_org_entra_app(org_cfg)
            self.last_bootstrap_tokens = None  # Never persist admin bootstrap token as user session token
            return org_cfg
        except Exception as create_exc:
            # If the signed-in user does not have Application.ReadWrite.All role to create a new Entra App,
            # but we obtained a valid Graph token via BOOTSTRAP_GRAPH_CLIENT_ID, save the fallback org config
            # if allowed or surface a clear actionable message.
            if self.last_bootstrap_tokens and "403" in str(create_exc):
                org_cfg = EntraOrgAppConfig(
                    tenant_id=tenant_id,
                    tenant_domain=tenant_domain,
                    app_id=BOOTSTRAP_GRAPH_CLIENT_ID,
                    object_id="bootstrap-public-client",
                    app_name=CANONICAL_ENTRA_APP_NAME,
                    redirect_uri=redirect_uri,
                )
                self.config.save_org_entra_app(org_cfg)
                return org_cfg
            raise

    @staticmethod
    def get_azure_cli_create_command(tenant_domain: str = "organizations") -> str:
        """
        Returns the reproducible Azure CLI command that checks for an existing
        'OneDrive-Linux-Flatpak-Sync' app in the tenant or creates it if absent.
        """
        return (
            f'EXISTING_ID=$(az ad app list --display-name "{CANONICAL_ENTRA_APP_NAME}" --query "[0].appId" -o tsv); '
            f'if [ -z "$EXISTING_ID" ]; then '
            f'az ad app create --display-name "{CANONICAL_ENTRA_APP_NAME}" '
            f'--sign-in-audience AzureADMyOrg '
            f'--is-fallback-public-client true '
            f'--public-client-redirect-uris "http://localhost" "{DEFAULT_REDIRECT_URI}" '
            f'"http://localhost:8400/callback" "https://login.microsoftonline.com/common/oauth2/nativeclient" '
            f'--query appId -o tsv; '
            f'else echo "$EXISTING_ID"; fi'
        )

    def build_authorize_url(
        self,
        client_id: str,
        tenant: str,
        code_challenge: str,
        state: str,
        redirect_uri: str = DEFAULT_REDIRECT_URI,
        scopes: Optional[list[str]] = None,
        login_hint: Optional[str] = None,
    ) -> str:
        scope_list = scopes or DEFAULT_SCOPES
        params = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": " ".join(scope_list),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        if login_hint:
            params["login_hint"] = login_hint
        query = urllib.parse.urlencode(params)
        return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize?{query}"

    def exchange_code_for_tokens(
        self,
        client_id: str,
        tenant: str,
        code: str,
        code_verifier: str,
        redirect_uri: str = DEFAULT_REDIRECT_URI,
        scopes: Optional[list[str]] = None,
    ) -> Dict[str, Any]:
        scope_list = scopes or DEFAULT_SCOPES
        url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
        data = {
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
            "scope": " ".join(scope_list),
        }
        resp = self.session.post(url, data=data, timeout=20)
        if resp.status_code >= 400:
            try:
                err_desc = resp.json().get("error_description") or resp.text
            except Exception:
                err_desc = resp.text
            raise RuntimeError(f"Token exchange failed ({resp.status_code}): {err_desc}")
        tokens = resp.json()
        tokens["expires_at"] = time.time() + int(tokens.get("expires_in", 3600))
        return tokens

    def start_device_code_flow(
        self,
        client_id: str,
        tenant: str,
        scopes: Optional[list[str]] = None,
    ) -> Dict[str, Any]:
        scope_list = scopes or DEFAULT_SCOPES
        url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode"
        resp = self.session.post(
            url,
            data={"client_id": client_id, "scope": " ".join(scope_list)},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def poll_device_code_flow(
        self,
        client_id: str,
        tenant: str,
        device_code: str,
        interval: int = 5,
        timeout: int = 300,
    ) -> Dict[str, Any]:
        url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = self.session.post(
                url,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": client_id,
                    "device_code": device_code,
                },
                timeout=15,
            )
            body = resp.json()
            if resp.status_code == 200 and "access_token" in body:
                body["expires_at"] = time.time() + int(body.get("expires_in", 3600))
                return body
            err = body.get("error")
            if err in ("authorization_pending", "slow_down"):
                time.sleep(interval + (2 if err == "slow_down" else 0))
                continue
            raise RuntimeError(f"Device code authentication failed: {body.get('error_description') or err}")
        raise TimeoutError("Timed out waiting for device code sign-in.")

    def refresh_access_token(self, account: AccountConfig) -> AccountConfig:
        if not account.refresh_token:
            return account
        tenant = account.tenant_id or ("consumers" if account.account_type == "personal" else "organizations")
        url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
        resp = self.session.post(
            url,
            data={
                "client_id": account.client_id,
                "grant_type": "refresh_token",
                "refresh_token": account.refresh_token,
                "scope": " ".join(DEFAULT_SCOPES),
            },
            timeout=15,
        )
        resp.raise_for_status()
        tokens = resp.json()
        account.access_token = tokens["access_token"]
        account.refresh_token = tokens.get("refresh_token", account.refresh_token)
        account.expires_at = time.time() + int(tokens.get("expires_in", 3600))
        self.config.save_account(account)
        return account

    def complete_sign_in_and_save(
        self,
        account_type: str,
        client_id: str,
        tenant_id: str,
        tenant_domain: str,
        tokens: Dict[str, Any],
        redirect_uri: str = DEFAULT_REDIRECT_URI,
    ) -> AccountConfig:
        """
        Fetches user profile & drive info from Microsoft Graph after authentication,
        saves the organization's Entra App config (if business), and saves the AccountConfig
        to ~/.config/onedrive-linux/config.json.
        """
        access_token = tokens["access_token"]
        headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

        me_resp = self.session.get("https://graph.microsoft.com/v1.0/me", headers=headers, timeout=15)
        me_resp.raise_for_status()
        me = me_resp.json()

        drive_resp = self.session.get("https://graph.microsoft.com/v1.0/me/drive", headers=headers, timeout=15)
        drive_resp.raise_for_status()
        drive = drive_resp.json()

        email = me.get("mail") or me.get("userPrincipalName") or "user@onedrive"
        display_name = me.get("displayName") or email
        user_id = me.get("id") or email
        drive_id = drive.get("id") or "default-drive"

        if account_type == "business":
            resolved_domain = tenant_domain
            if (not resolved_domain or resolved_domain == "organizations") and "@" in email:
                resolved_domain = email.split("@", 1)[1]
            org_cfg = EntraOrgAppConfig(
                tenant_id=tenant_id,
                tenant_domain=resolved_domain or tenant_id,
                app_id=client_id,
                app_name=CANONICAL_ENTRA_APP_NAME,
                redirect_uri=redirect_uri,
            )
            self.config.save_org_entra_app(org_cfg)

        acct_id = f"{account_type}:{user_id}"
        existing_acct = self.config.get_account(acct_id)
        account = AccountConfig(
            account_id=acct_id,
            account_type=account_type,
            email=email,
            display_name=display_name,
            client_id=client_id,
            tenant_id=tenant_id,
            app_name=CANONICAL_ENTRA_APP_NAME,
            redirect_uri=redirect_uri,
            access_token=access_token,
            refresh_token=tokens.get("refresh_token", ""),
            expires_at=float(tokens.get("expires_at", time.time() + 3600)),
            drive_id=drive_id,
            mount_path=existing_acct.mount_path if (existing_acct and existing_acct.mount_path) else "",
        )
        self.config.save_account(account, set_active=True)
        return account

    def run_loopback_oauth_flow(
        self,
        client_id: str,
        tenant: str,
        scopes: Optional[List[str]] = None,
        login_hint: Optional[str] = None,
        port: int = 8400,
        open_browser: bool = True,
        timeout: int = 180,
    ) -> Dict[str, Any]:
        """
        Starts a local HTTP listener on http://localhost:{port} (accepting both '/' and '/callback'),
        opens the browser for OAuth2 PKCE login, and exchanges the authorization code for tokens.
        """
        redirect_uri = f"http://localhost:{port}"
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe(16)
        result_box: Dict[str, Any] = {}
        done_event = threading.Event()

        class CallbackHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self_handler):
                parsed = urllib.parse.urlparse(self_handler.path)
                params = urllib.parse.parse_qs(parsed.query)
                if "code" in params:
                    result_box["code"] = params["code"][0]
                    result_box["state"] = params.get("state", [""])[0]
                    body = (
                        b"<html><body style='font-family:sans-serif;text-align:center;padding:40px;'>"
                        b"<h2>OneDrive for Linux - Signed In Successfully</h2>"
                        b"<p>You can close this browser window and return to OneDrive for Linux.</p>"
                        b"</body></html>"
                    )
                    self_handler.send_response(200)
                elif "error" in params:
                    result_box["error"] = params.get("error_description", params.get("error", ["Unknown error"]))[0]
                    body = (
                        f"<html><body style='font-family:sans-serif;padding:40px;'>"
                        f"<h2>Sign-in error</h2><p>{result_box['error']}</p></body></html>"
                    ).encode("utf-8")
                    self_handler.send_response(400)
                else:
                    # Ignore favicon.ico or unrelated requests
                    self_handler.send_response(204)
                    self_handler.end_headers()
                    return
                self_handler.send_header("Content-Type", "text/html; charset=utf-8")
                self_handler.send_header("Content-Length", str(len(body)))
                self_handler.end_headers()
                self_handler.wfile.write(body)
                done_event.set()

            def log_message(self_handler, format, *args):
                return

        server = ReusableHTTPServer(("127.0.0.1", port), CallbackHandler)
        server.timeout = 0.5

        def serve_loop():
            deadline = time.time() + timeout
            while not done_event.is_set() and time.time() < deadline:
                server.handle_request()
            server.server_close()

        thread = threading.Thread(target=serve_loop, daemon=True)
        thread.start()

        auth_url = self.build_authorize_url(
            client_id=client_id,
            tenant=tenant,
            code_challenge=challenge,
            state=state,
            redirect_uri=redirect_uri,
            scopes=scopes or DEFAULT_SCOPES,
            login_hint=login_hint,
        )
        print(f"Opening browser for Microsoft sign-in:\n{auth_url}", flush=True)
        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass

        done_event.wait(timeout=timeout)
        if "error" in result_box:
            raise RuntimeError(f"OAuth sign-in error: {result_box['error']}")
        if "code" not in result_box:
            raise TimeoutError("Timed out waiting for browser OAuth callback.")
        if result_box.get("state") != state:
            raise RuntimeError("OAuth state mismatch.")

        return self.exchange_code_for_tokens(
            client_id=client_id,
            tenant=tenant,
            code=result_box["code"],
            code_verifier=verifier,
            redirect_uri=redirect_uri,
            scopes=scopes or DEFAULT_SCOPES,
        )

    def interactive_browser_sign_in(
        self,
        account_type: str,
        client_id: str,
        tenant: str,
        tenant_domain: str = "",
        login_hint: Optional[str] = None,
        port: int = 8400,
        open_browser: bool = True,
        timeout: int = 180,
    ) -> AccountConfig:
        """Runs local loopback HTTP listener on localhost:8400 for PKCE OAuth2 sign-in."""
        redirect_uri = f"http://localhost:{port}"
        tokens = self.run_loopback_oauth_flow(
            client_id=client_id,
            tenant=tenant,
            scopes=DEFAULT_SCOPES,
            login_hint=login_hint,
            port=port,
            open_browser=open_browser,
            timeout=timeout,
        )
        return self.complete_sign_in_and_save(
            account_type=account_type,
            client_id=client_id,
            tenant_id=tenant,
            tenant_domain=tenant_domain or tenant,
            tokens=tokens,
            redirect_uri=redirect_uri,
        )
