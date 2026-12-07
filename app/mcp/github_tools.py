"""
Module: app.mcp.github_tools
Purpose: GitHub MCP Tool Definitions for RouteWise.
         Exposes 7 read-only GitHub inspection tools through the Model Context Protocol (MCP).
         Security Hardened:
         - Never trusts an unverified user_id argument.
         - Resolves and enforces the authenticated user context via app.core.user_context.
         - Rejects cross-tenant IDOR access attempts immediately.
         - Scoped to the user's encrypted credentials.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, ValidationError

from mcp.server.mcpserver import MCPServer
from app.core.user_context import get_trusted_user_id
from app.services.github_service import github_service

logger = logging.getLogger("uvicorn.error")


# ==============================================================================
# Pydantic Input Schemas for GitHub MCP Tools
# ==============================================================================

class GitHubUserOptionalInput(BaseModel):
    user_id: Optional[str] = Field(
        default=None,
        description="Optional RouteWise user ID; if provided, must strictly match authenticated context",
    )


class GitHubRepoInput(GitHubUserOptionalInput):
    owner: str = Field(..., description="GitHub repository owner/organization")
    repo: str = Field(..., description="GitHub repository name")


class GitHubFilesInput(GitHubRepoInput):
    path: Optional[str] = Field(default="", description="Subdirectory path within the repository")


class GitHubFileContentInput(GitHubRepoInput):
    path: str = Field(..., description="Path to the file to inspect")
    ref: Optional[str] = Field(default=None, description="Optional branch, commit SHA, or tag")


class GitHubIssuesInput(GitHubRepoInput):
    state: Optional[str] = Field(default="open", description="State filter: 'open', 'closed', 'all'")


class GitHubPullsInput(GitHubRepoInput):
    state: Optional[str] = Field(default="open", description="State filter: 'open', 'closed', 'all'")


# ==============================================================================
# Tool Registration Function
# ==============================================================================

def register_github_mcp_tools(server: MCPServer) -> None:
    """
    Registers the 7 user-scoped GitHub inspection tools on the given MCP server.
    Enforces trusted user context on every invocation.
    """

    @server.tool(
        name="github_list_repositories",
        description="List repositories accessible to the currently authenticated RouteWise user's authorized GitHub account.",
    )
    async def github_list_repositories(user_id: Optional[str] = None) -> Dict[str, Any]:
        try:
            trusted_user_id = get_trusted_user_id(user_id)
        except PermissionError as perm_err:
            return {"status": "error", "message": str(perm_err), "repositories": []}

        try:
            repos = await github_service.list_repositories(trusted_user_id)
            simplified = [
                {
                    "id": r.get("id"),
                    "name": r.get("name"),
                    "full_name": r.get("full_name"),
                    "private": r.get("private"),
                    "html_url": r.get("html_url"),
                    "default_branch": r.get("default_branch"),
                    "description": r.get("description"),
                }
                for r in repos
            ]
            return {"status": "success", "repositories": simplified, "count": len(simplified)}
        except Exception as exc:
            logger.error("[MCP:github_list_repositories] Failure for user %s: %s", trusted_user_id, exc)
            return {"status": "error", "message": str(exc), "repositories": []}

    @server.tool(
        name="github_get_repository_details",
        description="Retrieve metadata, description, stats, and default branch for a specific repository under the authenticated user.",
    )
    async def github_get_repository_details(owner: str, repo: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        try:
            trusted_user_id = get_trusted_user_id(user_id)
            validated = GitHubRepoInput(user_id=user_id, owner=owner, repo=repo)
        except (PermissionError, ValidationError) as err:
            return {"status": "error", "message": str(err), "repository": None}

        try:
            details = await github_service.get_repository_details(
                user_id=trusted_user_id, owner=validated.owner, repo=validated.repo
            )
            return {"status": "success", "repository": details}
        except Exception as exc:
            logger.error("[MCP:github_get_repository_details] Failure: %s", exc)
            return {"status": "error", "message": str(exc), "repository": None}

    @server.tool(
        name="github_read_repository_files",
        description="Browse files and folders at a specified repository directory path under the authenticated user.",
    )
    async def github_read_repository_files(
        owner: str, repo: str, path: Optional[str] = "", user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        try:
            trusted_user_id = get_trusted_user_id(user_id)
            validated = GitHubFilesInput(user_id=user_id, owner=owner, repo=repo, path=path)
        except (PermissionError, ValidationError) as err:
            return {"status": "error", "message": str(err), "files": []}

        try:
            files = await github_service.list_repository_files(
                user_id=trusted_user_id,
                owner=validated.owner,
                repo=validated.repo,
                path=validated.path or "",
            )
            return {"status": "success", "files": files, "count": len(files)}
        except Exception as exc:
            logger.error("[MCP:github_read_repository_files] Failure: %s", exc)
            return {"status": "error", "message": str(exc), "files": []}

    @server.tool(
        name="github_read_file_contents",
        description="Read and decode the text content of a specific file in a GitHub repository under the authenticated user.",
    )
    async def github_read_file_contents(
        owner: str, repo: str, path: str, ref: Optional[str] = None, user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        try:
            trusted_user_id = get_trusted_user_id(user_id)
            validated = GitHubFileContentInput(user_id=user_id, owner=owner, repo=repo, path=path, ref=ref)
        except (PermissionError, ValidationError) as err:
            return {"status": "error", "message": str(err), "file": None}

        try:
            file_data = await github_service.read_file_contents(
                user_id=trusted_user_id,
                owner=validated.owner,
                repo=validated.repo,
                path=validated.path,
                ref=validated.ref,
            )
            return {
                "status": "success",
                "path": validated.path,
                "decoded_text": file_data.get("decoded_text"),
                "size": file_data.get("size"),
                "sha": file_data.get("sha"),
            }
        except Exception as exc:
            logger.error("[MCP:github_read_file_contents] Failure: %s", exc)
            return {"status": "error", "message": str(exc), "file": None}

    @server.tool(
        name="github_list_branches",
        description="List branches and their latest commit SHAs for a GitHub repository under the authenticated user.",
    )
    async def github_list_branches(owner: str, repo: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        try:
            trusted_user_id = get_trusted_user_id(user_id)
            validated = GitHubRepoInput(user_id=user_id, owner=owner, repo=repo)
        except (PermissionError, ValidationError) as err:
            return {"status": "error", "message": str(err), "branches": []}

        try:
            branches = await github_service.list_branches(
                user_id=trusted_user_id, owner=validated.owner, repo=validated.repo
            )
            return {"status": "success", "branches": branches, "count": len(branches)}
        except Exception as exc:
            logger.error("[MCP:github_list_branches] Failure: %s", exc)
            return {"status": "error", "message": str(exc), "branches": []}

    @server.tool(
        name="github_list_issues",
        description="List issues for a GitHub repository, filtered by state ('open', 'closed', 'all'), under the authenticated user.",
    )
    async def github_list_issues(
        owner: str, repo: str, state: Optional[str] = "open", user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        try:
            trusted_user_id = get_trusted_user_id(user_id)
            validated = GitHubIssuesInput(user_id=user_id, owner=owner, repo=repo, state=state)
        except (PermissionError, ValidationError) as err:
            return {"status": "error", "message": str(err), "issues": []}

        try:
            issues = await github_service.list_issues(
                user_id=trusted_user_id,
                owner=validated.owner,
                repo=validated.repo,
                state=validated.state or "open",
            )
            simplified = [
                {
                    "number": issue.get("number"),
                    "title": issue.get("title"),
                    "state": issue.get("state"),
                    "html_url": issue.get("html_url"),
                    "created_at": issue.get("created_at"),
                    "user": issue.get("user", {}).get("login"),
                }
                for issue in issues
            ]
            return {"status": "success", "issues": simplified, "count": len(simplified)}
        except Exception as exc:
            logger.error("[MCP:github_list_issues] Failure: %s", exc)
            return {"status": "error", "message": str(exc), "issues": []}

    @server.tool(
        name="github_list_pull_requests",
        description="List pull requests for a GitHub repository, filtered by state ('open', 'closed', 'all'), under the authenticated user.",
    )
    async def github_list_pull_requests(
        owner: str, repo: str, state: Optional[str] = "open", user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        try:
            trusted_user_id = get_trusted_user_id(user_id)
            validated = GitHubPullsInput(user_id=user_id, owner=owner, repo=repo, state=state)
        except (PermissionError, ValidationError) as err:
            return {"status": "error", "message": str(err), "pull_requests": []}

        try:
            pulls = await github_service.list_pull_requests(
                user_id=trusted_user_id,
                owner=validated.owner,
                repo=validated.repo,
                state=validated.state or "open",
            )
            simplified = [
                {
                    "number": pr.get("number"),
                    "title": pr.get("title"),
                    "state": pr.get("state"),
                    "html_url": pr.get("html_url"),
                    "created_at": pr.get("created_at"),
                    "user": pr.get("user", {}).get("login"),
                    "head": pr.get("head", {}).get("ref"),
                    "base": pr.get("base", {}).get("ref"),
                }
                for pr in pulls
            ]
            return {"status": "success", "pull_requests": simplified, "count": len(simplified)}
        except Exception as exc:
            logger.error("[MCP:github_list_pull_requests] Failure: %s", exc)
            return {"status": "error", "message": str(exc), "pull_requests": []}
