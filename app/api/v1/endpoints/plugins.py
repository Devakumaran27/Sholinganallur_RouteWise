"""
Module: app.api.v1.endpoints.plugins
Purpose: REST API endpoints for ChatGPT-style Plugins system and GitHub integration.
         Handles plugin listing, GitHub OAuth connection, callback, status, disconnection,
         and repository/file/branch/issue inspection for the authenticated RouteWise user.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse

from app.core.auth import get_current_user
from app.core.config import settings
from app.core.user_context import authenticated_user_scope
from app.schemas.plugins import (
    GitHubConnectResponse,
    GitHubConnectionStatus,
    PluginItem,
    PluginsListResponse,
)
from app.services.github_service import github_service, validate_oauth_state

logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/plugins", tags=["Plugins & Integrations"])


def _build_github_plugin_item(is_installed: bool, metadata: Optional[Dict[str, Any]] = None) -> PluginItem:
    """Constructs the standard GitHub plugin metadata card."""
    capabilities = [
        "List Repositories",
        "Read File Contents",
        "Inspect Branches",
        "Track Issues",
        "Review Pull Requests",
    ]
    return PluginItem(
        id="github",
        name="GitHub",
        description=(
            "Connect your GitHub repositories to inspect source code, browse branches, "
            "read files, and track issues directly through AI workflows."
        ),
        icon="github",
        category="Developer Tools",
        version="1.0.0",
        installed=is_installed,
        status="connected" if is_installed else "available",
        capabilities=capabilities,
        metadata=metadata,
    )


# ==============================================================================
# 1. Plugins Directory (Available & Installed)
# ==============================================================================

@router.get(
    "",
    response_model=PluginsListResponse,
    summary="List available and installed plugins",
    status_code=status.HTTP_200_OK,
)
async def list_plugins(user: Dict[str, Any] = Depends(get_current_user)):
    """
    Returns ChatGPT-style available and installed plugins directory
    tailored to the currently authenticated RouteWise user.
    """
    user_id = user["id"]
    status_data = await github_service.get_connection_status(user_id)
    is_github_connected = status_data.get("connected", False)

    github_card = _build_github_plugin_item(
        is_installed=is_github_connected,
        metadata=status_data if is_github_connected else None,
    )

    installed: List[PluginItem] = []
    available: List[PluginItem] = []

    if is_github_connected:
        installed.append(github_card)
    else:
        available.append(github_card)

    return PluginsListResponse(available=available, installed=installed)


# ==============================================================================
# 2. GitHub OAuth Connection
# ==============================================================================

@router.get(
    "/github/connect",
    response_model=GitHubConnectResponse,
    summary="Initiate GitHub OAuth connection flow",
    status_code=status.HTTP_200_OK,
)
async def connect_github(user: Dict[str, Any] = Depends(get_current_user)):
    """
    Generates a secure anti-CSRF state token bound to the authenticated user's ID
    and returns the GitHub authorization URL.
    """
    user_id = user["id"]
    auth_url, state = github_service.get_authorization_url(user_id)
    return GitHubConnectResponse(authorization_url=auth_url, state=state)


# ==============================================================================
# 3. GitHub OAuth Callback
# ==============================================================================

@router.get(
    "/github/callback",
    summary="GitHub OAuth authorization callback",
    status_code=status.HTTP_307_TEMPORARY_REDIRECT,
)
async def github_callback(
    code: Optional[str] = Query(None, description="GitHub authorization code"),
    state: Optional[str] = Query(None, description="Anti-CSRF state token"),
    error: Optional[str] = Query(None, description="Error code from GitHub"),
    error_description: Optional[str] = Query(None, description="Detailed error description"),
    installation_id: Optional[int] = Query(None, description="GitHub App installation ID"),
):
    """
    Handles redirection callback from GitHub after user authorization.
    Validates state token, exchanges code for credentials, saves encrypted connection,
    and redirects the browser to the frontend Plugins page.
    """
    frontend_base = settings.FRONTEND_URL.rstrip("/")
    plugins_page = f"{frontend_base}/plugins"

    # 1. Handle user cancellation or denial
    if error:
        logger.info("[GitHub Callback] Authorization was cancelled or denied: %s", error)
        reason = urllib.parse.quote_plus(error_description or error)
        return RedirectResponse(
            url=f"{plugins_page}?status=cancelled&reason={reason}",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    # 2. Validate state token
    if not state:
        logger.warning("[GitHub Callback] Missing state parameter in callback.")
        return RedirectResponse(
            url=f"{plugins_page}?status=error&message=Missing+OAuth+state+parameter",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    user_id = await validate_oauth_state(state)
    if not user_id:
        logger.warning("[GitHub Callback] Invalid or expired state parameter.")
        return RedirectResponse(
            url=f"{plugins_page}?status=error&message=Invalid+or+expired+OAuth+state",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    # 3. Validate code parameter
    if not code:
        logger.warning("[GitHub Callback] Missing authorization code.")
        return RedirectResponse(
            url=f"{plugins_page}?status=error&message=Missing+authorization+code",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    # 4. Exchange code for token & verify profile
    try:
        token_data = await github_service.exchange_code_for_token(code)
        access_token = token_data.get("access_token")
        if not access_token:
            return RedirectResponse(
                url=f"{plugins_page}?status=error&message=GitHub+did+not+return+access+token",
                status_code=status.HTTP_307_TEMPORARY_REDIRECT,
            )

        user_profile = await github_service.get_github_user_profile(access_token)
        await github_service.save_connection(
            user_id=user_id,
            token_data=token_data,
            user_profile=user_profile,
            installation_id=installation_id,
        )

        logger.info("[GitHub Callback] Successfully connected GitHub for user %s (%s)", user_id, user_profile.get("login"))
        return RedirectResponse(
            url=f"{plugins_page}?status=success&plugin=github&username={urllib.parse.quote_plus(user_profile.get('login', ''))}",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    except HTTPException as http_exc:
        logger.error("[GitHub Callback] HTTPException: %s", http_exc.detail)
        encoded_err = urllib.parse.quote_plus(str(http_exc.detail))
        return RedirectResponse(
            url=f"{plugins_page}?status=error&message={encoded_err}",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )
    except Exception as exc:
        logger.error("[GitHub Callback] Unexpected error: %s", exc)
        return RedirectResponse(
            url=f"{plugins_page}?status=error&message=Unexpected+error+connecting+GitHub",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )


# ==============================================================================
# 4. GitHub Connection Status & Disconnect
# ==============================================================================

@router.get(
    "/github/status",
    response_model=GitHubConnectionStatus,
    summary="Get GitHub integration status for authenticated user",
    status_code=status.HTTP_200_OK,
)
async def get_github_status(user: Dict[str, Any] = Depends(get_current_user)):
    """
    Returns the public connection status of the user's GitHub integration.
    """
    user_id = user["id"]
    return await github_service.get_connection_status(user_id)


@router.delete(
    "/github/disconnect",
    summary="Disconnect GitHub integration",
    status_code=status.HTTP_200_OK,
)
async def disconnect_github(user: Dict[str, Any] = Depends(get_current_user)):
    """
    Revokes and deletes the stored GitHub credentials for the authenticated user.
    """
    user_id = user["id"]
    await github_service.disconnect(user_id)
    return {
        "status": "success",
        "message": "GitHub integration disconnected successfully.",
    }


# ==============================================================================
# 5. Repository & Code Operations
# ==============================================================================

@router.get(
    "/github/repositories",
    summary="List user's authorized repositories",
    status_code=status.HTTP_200_OK,
)
async def get_repositories(user: Dict[str, Any] = Depends(get_current_user)):
    """Lists repositories accessible to the user's connected GitHub account."""
    user_id = user["id"]
    async with authenticated_user_scope(user_id):
        return await github_service.list_repositories(user_id)


@router.get(
    "/github/repositories/{owner}/{repo}",
    summary="Get repository details",
    status_code=status.HTTP_200_OK,
)
async def get_repository_details(
    owner: str,
    repo: str,
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Retrieves metadata for a specific repository."""
    user_id = user["id"]
    async with authenticated_user_scope(user_id):
        return await github_service.get_repository_details(user_id, owner, repo)


@router.get(
    "/github/repositories/{owner}/{repo}/files",
    summary="List files at path in repository",
    status_code=status.HTTP_200_OK,
)
async def list_files(
    owner: str,
    repo: str,
    path: str = Query("", description="Folder path within repository"),
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Lists files and folders at the specified path."""
    user_id = user["id"]
    async with authenticated_user_scope(user_id):
        return await github_service.list_repository_files(user_id, owner, repo, path)


@router.get(
    "/github/repositories/{owner}/{repo}/file",
    summary="Read repository file contents",
    status_code=status.HTTP_200_OK,
)
async def read_file(
    owner: str,
    repo: str,
    path: str = Query(..., description="File path within repository"),
    ref: Optional[str] = Query(None, description="Git commit, branch, or tag reference"),
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Retrieves and decodes the contents of a file in the repository."""
    user_id = user["id"]
    async with authenticated_user_scope(user_id):
        return await github_service.read_file_contents(user_id, owner, repo, path, ref)


@router.get(
    "/github/repositories/{owner}/{repo}/branches",
    summary="List repository branches",
    status_code=status.HTTP_200_OK,
)
async def list_branches(
    owner: str,
    repo: str,
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Lists branches for the repository."""
    user_id = user["id"]
    async with authenticated_user_scope(user_id):
        return await github_service.list_branches(user_id, owner, repo)


@router.get(
    "/github/repositories/{owner}/{repo}/issues",
    summary="List repository issues",
    status_code=status.HTTP_200_OK,
)
async def list_issues(
    owner: str,
    repo: str,
    state: str = Query("open", description="Issue state: 'open', 'closed', 'all'"),
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Lists issues for the repository."""
    user_id = user["id"]
    async with authenticated_user_scope(user_id):
        return await github_service.list_issues(user_id, owner, repo, state)


@router.get(
    "/github/repositories/{owner}/{repo}/pulls",
    summary="List repository pull requests",
    status_code=status.HTTP_200_OK,
)
async def list_pulls(
    owner: str,
    repo: str,
    state: str = Query("open", description="PR state: 'open', 'closed', 'all'"),
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Lists pull requests for the repository."""
    user_id = user["id"]
    async with authenticated_user_scope(user_id):
        return await github_service.list_pull_requests(user_id, owner, repo, state)
