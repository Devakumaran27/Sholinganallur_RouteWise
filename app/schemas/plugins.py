"""
Module: app.schemas.plugins
Purpose: Pydantic schemas for the ChatGPT-style Plugins system and GitHub integration.
         Enforces strict validation, prevents credential leakage, and formats responses.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class PluginItem(BaseModel):
    """Metadata representing an available or installed plugin."""

    id: str = Field(..., description="Unique plugin identifier (e.g. 'github')")
    name: str = Field(..., description="Display title of the plugin")
    description: str = Field(..., description="Overview of plugin capabilities")
    icon: str = Field(..., description="Icon identifier or SVG source")
    category: str = Field(default="Developer Tools", description="Plugin category")
    version: str = Field(default="1.0.0", description="Plugin version string")
    installed: bool = Field(default=False, description="Whether plugin is authorized for user")
    status: str = Field(default="available", description="Status ('available', 'connected', 'error')")
    capabilities: List[str] = Field(default_factory=list, description="List of supported operations")
    metadata: Optional[Dict[str, Any]] = Field(default=None, description="Dynamic plugin metadata")


class PluginsListResponse(BaseModel):
    """Response model for the plugins directory listing."""

    available: List[PluginItem] = Field(default_factory=list, description="Uninstalled/available plugins")
    installed: List[PluginItem] = Field(default_factory=list, description="Installed and active plugins")


class GitHubConnectResponse(BaseModel):
    """Response model for initiating GitHub OAuth connection."""

    authorization_url: str = Field(..., description="GitHub OAuth / App authorization URL")
    state: str = Field(..., description="CSRF protection state token bound to user session")


class GitHubConnectionStatus(BaseModel):
    """Public status representation of a user's GitHub integration."""

    connected: bool = Field(..., description="Whether user currently has an active GitHub integration")
    username: Optional[str] = Field(default=None, description="GitHub handle of connected account")
    avatar_url: Optional[str] = Field(default=None, description="Avatar image URL of GitHub profile")
    github_user_id: Optional[int] = Field(default=None, description="GitHub user ID")
    connected_at: Optional[str] = Field(default=None, description="ISO timestamp of authorization")
    scope: Optional[str] = Field(default=None, description="Granted OAuth scopes")
    repository_count: Optional[int] = Field(default=None, description="Count of accessible repositories")


class GitHubRepositoryItem(BaseModel):
    """Model representing an accessible GitHub repository."""

    id: int
    name: str
    full_name: str
    private: bool
    description: Optional[str] = None
    html_url: str
    default_branch: str = "main"
    updated_at: Optional[str] = None
    stargazers_count: int = 0
    forks_count: int = 0
    open_issues_count: int = 0


class GitHubBranchItem(BaseModel):
    """Model representing a repository branch."""

    name: str
    commit_sha: str
    protected: bool = False


class GitHubFileItem(BaseModel):
    """Model representing a file or directory in a repository tree."""

    name: str
    path: str
    type: str = Field(..., description="'file' or 'dir'")
    size: Optional[int] = None
    sha: str
    download_url: Optional[str] = None


class GitHubFileContentResponse(BaseModel):
    """Model representing repository file contents."""

    name: str
    path: str
    sha: str
    size: int
    encoding: str
    content: Optional[str] = None
    decoded_text: Optional[str] = None


class GitHubIssueItem(BaseModel):
    """Model representing a repository issue."""

    id: int
    number: int
    title: str
    state: str
    html_url: str
    created_at: str
    user: Dict[str, Any]
    comments_count: int = 0


class GitHubPullRequestItem(BaseModel):
    """Model representing a repository pull request."""

    id: int
    number: int
    title: str
    state: str
    html_url: str
    created_at: str
    user: Dict[str, Any]
    head_branch: Optional[str] = None
    base_branch: Optional[str] = None
