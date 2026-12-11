# -*- coding: utf-8 -*-
from django.urls import re_path

from .views import project_view, github_install, github_installation_setup, github_oauth_callback, linear_oauth, linear_oauth_callback, \
    confluence_oauth, confluence_oauth_callback, discord_oauth, discord_oauth_callback, jira_oauth, jira_oauth_callback, \
    email_oauth, email_oauth_callback, notion_oauth, notion_oauth_callback

from .apis import ProjectRelatedUsersView, ProjectItemsSearchView, ProjectGithubRepositories, ProjectLinearTeams, ProjectConfluenceWorkspaces, \
    ProjectConfluenceSpaces, ProjectDiscordChannels,ProjectJiraSites, ProjectJiraProjects
from .connections import ProjectConnectionsView, ProjectConnectionView, ProjectConnectionSyncView, \
    ProjectConnectionDetailsView, ProjectConnectionMetaView, GithubWebhookView, DiscourseWebhookView, \
    ProjectConnectionsStatusView, ProjectConnectionLogView, ProjectConnectionStatisticsView, ProjectConnectionRecordView, ProjectConnectionRecordsView, \
    ProjectConnectionReplyEmailView, ProjectConnectionDeleteEmailView, ProjectConnectionReplyDiscourseView, \
    ConnectionFileView, GithubIssueView, \
    ProjectEmailOAuthQueryView, \
    DownloadEmailAttachments, ZipEmailAttachments, QueryIOStatus, ProjectLinearOauthStatusView, ProjectConfluenceOauthStatusView, ProjectConnectionUnreadEmailView, ProjectJiraOauthStatusView, ProjectNotionOauthStatusView
from .files import ProjectUploadFileAPIView, GetProjectUploadFileView, \
    ProjectFileAPIView, GetProjectFileView
from .connections_views import ConnectionViewsAPI, ConnectionViewAPI, \
    ConnectionViewsMoveView, ConnectionViewsDuplicateView
from .ai import ConvertRecordToTicket, ConvertTicketToKnowledgeBaseRecord, EmbeddingAnalysisView, EmbeddingAnalysisTaskStatusView, \
    RelatedRecordsView, ConvertPortalIssueToTicket
from .api_tokens import ProjectAPITokensView, ProjectAPITokenView, ProjectNotificationJwtTokenView
from .token_connections import ProjectConnectionListByTokenView, ProjectConnectionDetailByTokenView, \
    ProjectConnectionRowDetailByTokenView
from .search import SearchTicketsView, SearchTicketsAndDocumentsView
from .tags import TagsAPIView, TagAPIView
from .agent import (
    AgentLogsView, AgentLogRunsView, AgentLogCancelAllActionsView, AgentRunDetailView,
    AgentActionConfirmView, AgentActionCancelView, AgentActionUpdateView,
    AgentRunRegenerateView, AgentRunMaterializeView,
    AgentActionAutoExecuteView, GithubIssueTypesView,
)
from .eval_exporter import EvalExportChatView, EvalExportRecordsView, EvalExportAgentRunView


urlpatterns = [
    # project page
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/knowledge-base/trash/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/chat/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/chat/(?P<children_id>[-0-9a-zA-Z]{36})/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/search/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/connections/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/connections/(?P<children_id>\d+)/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/connections/(?P<children_id>\d+)/records/(?P<record_id>\d+)/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/agent/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/settings/$', project_view, name='project_settings_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/analyze/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/support-portal/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/portal-settings/$', project_view, name='project_portal_settings_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/knowledge-base/new/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/knowledge-base/(?P<children_id>\d+)/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/knowledge-base/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/skills/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/skills/new/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/skills/(?P<children_id>[a-z0-9-]+)/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/tags/$', project_view, name='project_view'),
    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/tags/(?P<children_id>[-0-9a-zA-Z]{4})/$', project_view, name='project_view'),

    re_path(r'^github/install/$', github_install, name='project_github_install'),
    re_path(r'^github/installation-setup/$', github_installation_setup, name='project_github_installation_setup'),
    re_path(r'^github/oauth/callback/$', github_oauth_callback, name='project_github_oauth_callback'),
    re_path(r'^linear/oauth/$', linear_oauth, name='project_linear_oauth'),
    re_path(r'^linear/oauth/callback/$', linear_oauth_callback, name='project_linear_oauth_callback'),
    re_path(r'^confluence/oauth/$', confluence_oauth, name='project_confluence_oauth'),
    re_path(r'^confluence/oauth/callback/$', confluence_oauth_callback, name='project_confluence_oauth_callback'),
    re_path(r'^jira/oauth/$', jira_oauth, name='project_jira_oauth'),
    re_path(r'^jira/oauth/callback/$', jira_oauth_callback, name='project_jira_oauth_callback'),
    re_path(r'^notion/oauth/$', notion_oauth, name='project_notion_oauth'),
    re_path(r'^notion/oauth/callback/$', notion_oauth_callback, name='project_notion_oauth_callback'),

    re_path(r'^workspace/(?P<workspace_id>\d+)/project/(?P<project_name>.*)/$', project_view, name='project_view'),

    # user: related users
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/related-users/$', ProjectRelatedUsersView.as_view(), name='api-v1-project-related-users'),

    # project: items search
    re_path(r'^api/v1/project/items-search/$', ProjectItemsSearchView.as_view(), name='api-v1-project-items-search'),

    # API tokens
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/api-tokens/$', ProjectAPITokensView.as_view(), name='api-v1-project-api-tokens'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/api-tokens/(?P<token_id>\d+)/$', ProjectAPITokenView.as_view(), name='api-v1-project-api-token'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/project-notification-jwt-token/$', ProjectNotificationJwtTokenView.as_view(), name='api-v1-project-notification-jwt-token'),
    re_path(r'^api/v1/project/connection-list/$', ProjectConnectionListByTokenView.as_view(), name='api-v1-connection-list-by-token'),
    re_path(r'^api/v1/project/connection-details/$', ProjectConnectionDetailByTokenView.as_view(), name='api-v1-connection-details-by-token'),
    re_path(r'^api/v1/project/connection-row-details/$', ProjectConnectionRowDetailByTokenView.as_view(), name='api-v1-connection-row-details-by-token'),

    # connection webhook
    re_path(r'^webhook/github/$', GithubWebhookView.as_view(), name='github_webhook'),
    re_path(r'^webhook/discourse/$', DiscourseWebhookView.as_view(), name='discourse_webhook'),

    # new connection dialog info
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/repositories/$', ProjectGithubRepositories.as_view(), name='api-v1-project-github-repositories'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/linear/teams/$', ProjectLinearTeams.as_view(), name='api-v1-project-linear-teams'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/linear-oauth/$', ProjectLinearOauthStatusView.as_view(), name='api-v1-linear-oauth-status'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/confluence/workspaces/$', ProjectConfluenceWorkspaces.as_view(), name='api-v1-project-confluence-workspaces'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/confluence/spaces/$', ProjectConfluenceSpaces.as_view(), name='api-v1-project-confluence-spaces'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/confluence-oauth/$', ProjectConfluenceOauthStatusView.as_view(), name='api-v1-project-confluence-oauth-status'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/discord-channels/$', ProjectDiscordChannels.as_view(), name='api-v1-project-discord-channels'),
    re_path(r'^discord/oauth/$', discord_oauth, name='project_discord_oauth'),
    re_path(r'^discord/oauth/callback/$', discord_oauth_callback, name='project_discord_oauth_callback'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/jira/sites/$', ProjectJiraSites.as_view(), name='api-v1-project-jira-sites'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/jira/projects/$', ProjectJiraProjects.as_view(), name='api-v1-project-jira-projects'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/jira-oauth/$', ProjectJiraOauthStatusView.as_view(), name='api-v1-project-jira-oauth-status'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/notion-oauth/$', ProjectNotionOauthStatusView.as_view(), name='api-v1-project-notion-oauth-status'),

    # connections
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/$', ProjectConnectionsView.as_view(), name='api-v1-connections'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/email/oauth/login/$', email_oauth, name='api-v1-connection-email-oauth-login'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/email/oauth/query/$', ProjectEmailOAuthQueryView.as_view(), name='api-v1-connection-email-oauth-query'),
    re_path(r'^api/v1/connections/email/oauth/callback/$', email_oauth_callback, name='api-v1-connection-email-oauth-callback'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/$', ProjectConnectionView.as_view(), name='api-v1-connection'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/sync/$', ProjectConnectionSyncView.as_view(), name='api-v1-connection-sync'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/details/$', ProjectConnectionDetailsView.as_view(), name='api-v1-connection-details'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/meta/$', ProjectConnectionMetaView.as_view(), name='api-v1-connection-meta'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/query-status/$', ProjectConnectionsStatusView.as_view(), name='api-v1-connection-status'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/logs/$', ProjectConnectionLogView.as_view(), name='api-v1-connection-logs'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/statistics/$', ProjectConnectionStatisticsView.as_view(), name='api-v1-connection-statistics'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/records/$', ProjectConnectionRecordsView.as_view(), name='api-v1-connection-records'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/records/(?P<record_id>\d+)/$', ProjectConnectionRecordView.as_view(), name='api-v1-connection-record'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/reply-email/$', ProjectConnectionReplyEmailView.as_view(), name='api-v1-connection-reply-email'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/unread-email/$', ProjectConnectionUnreadEmailView.as_view(), name='api-v1-connection-unread-email'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/delete-email/$', ProjectConnectionDeleteEmailView.as_view(), name='api-v1-connection-delete-email'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/github-issue/$', GithubIssueView.as_view(), name='api-v1-connection-github-issue'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/reply-discourse/$', ProjectConnectionReplyDiscourseView.as_view(), name='api-v1-connection-reply-discourse'),

    # connection views
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/views/$', ConnectionViewsAPI.as_view(), name='api-v1-connection-views'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/views/(?P<view_id>.+)/$', ConnectionViewAPI.as_view(), name='api-v1-connection-view'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/move-views/$', ConnectionViewsMoveView.as_view(), name='api-v1-connection-views-move'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/duplicate-view/$', ConnectionViewsDuplicateView.as_view(), name='api-v1-connection-view-duplicate'),

    # search
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/search-tickets/$', SearchTicketsView.as_view(), name='api-v1-search-tickets'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/search-tickets-and-documents/$', SearchTicketsAndDocumentsView.as_view(), name='api-v1-search-tickets-and-documents'),

    re_path(r'^api/v1/ai/convert-record-to-ticket/$', ConvertRecordToTicket.as_view(), name='api-v1-ai-create-ticket'),
    re_path(r'^api/v1/ai/convert-ticket-to-knowledge-base/$', ConvertTicketToKnowledgeBaseRecord.as_view(), name='api-v1-ai-convert-ticket-to-kb-record'),
    re_path(r'^api/v1/ai/convert-portal-issue-to-ticket/$', ConvertPortalIssueToTicket.as_view(), name='api-v1-ai-convert-portal-issue-to-ticket'),
    re_path(r'^api/v1/ai/embedding-analysis/$', EmbeddingAnalysisView.as_view(), name='api-v1-ai-embedding-analysis'),
    re_path(r'^api/v1/ai/embedding-analysis-task-status/(?P<task_id>[-0-9a-zA-Z]+)/$', EmbeddingAnalysisTaskStatusView.as_view(), name='api-v1-ai-embedding-analysis-task-status'),
    re_path(r'^api/v1/ai/related-records/$', RelatedRecordsView.as_view(), name='api-v1-ai-related-records'),

    # tag
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/tags/$', TagsAPIView.as_view(), name='api-v1-project-tags'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/tags/(?P<tag_id>\d+)/$', TagAPIView.as_view(), name='api-v1-project-tag'),

    # agent
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/logs/$', AgentLogsView.as_view(), name='api-v1-project-agent-logs'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/log/runs/$', AgentLogRunsView.as_view(), name='api-v1-project-agent-log-runs'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/logs/(?P<owner_source_type>[-0-9a-zA-Z_]+)/(?P<owner_source_id>[^/]+)/cancel-all-actions$', AgentLogCancelAllActionsView.as_view(), name='api-v1-project-agent-log-cancel-all-actions'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/runs/(?P<run_id>\d+)/$', AgentRunDetailView.as_view(), name='api-v1-project-agent-run-detail'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/runs/(?P<run_id>\d+)/regenerate/$', AgentRunRegenerateView.as_view(), name='api-v1-project-agent-run-regenerate'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/runs/(?P<run_id>\d+)/materialize/$', AgentRunMaterializeView.as_view(), name='api-v1-project-agent-run-materialize'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/runs/(?P<run_id>\d+)/actions/(?P<action_id>\d+)/confirm/$', AgentActionConfirmView.as_view(), name='api-v1-project-agent-action-confirm'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/runs/(?P<run_id>\d+)/actions/(?P<action_id>\d+)/cancel/$', AgentActionCancelView.as_view(), name='api-v1-project-agent-action-cancel'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/agent/runs/(?P<run_id>\d+)/actions/(?P<action_id>\d+)/$', AgentActionUpdateView.as_view(), name='api-v1-project-agent-action-update'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/github/issue-types/$', GithubIssueTypesView.as_view(), name='api-v1-project-github-issue-types'),

    # internal agent auto-action (for seaqa-ai to call)
    re_path(r'^api/v1/internal/agent/auto-action/execute/$', AgentActionAutoExecuteView.as_view(), name='api-v1-internal-agent-auto-action-execute'),

    # evaluation corpus/dataset export (Org Admin only)
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/eval/export-chat/$', EvalExportChatView.as_view(), name='api-v1-project-eval-export-chat'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/eval/export-records/$', EvalExportRecordsView.as_view(), name='api-v1-project-eval-export-records'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/eval/export-agent-run/$', EvalExportAgentRunView.as_view(), name='api-v1-project-eval-export-agent-run'),
]

# files, must at last
urlpatterns += [
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/email/(?P<email_id>\d+)/zip-attachments/$', ZipEmailAttachments.as_view(), name='api-v1-zip-attachments'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/email/(?P<email_id>\d+)/download-attachments/$', DownloadEmailAttachments.as_view(), name='api-v1-download-attachments'),
    re_path(r'^api/v1/query-io-status/$', QueryIOStatus.as_view(), name='api-v1-query-io-status'),
    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/upload-file/$', ProjectUploadFileAPIView.as_view(), name='api-v1-project-upload-file'),
    re_path(r'^upload-file/project/(?P<project_uuid>[-0-9a-f]{36})/(?P<file_path>.*)$', GetProjectUploadFileView.as_view(), name='api-v1-get-project-upload-file'),

    re_path(r'^api/v1/project/(?P<project_uuid>[-0-9a-f]{36})/(?P<file_path>.*)$', ProjectFileAPIView.as_view(), name='api-v1-project-file'),
    re_path(r'^file/project/(?P<project_uuid>[-0-9a-f]{36})/connections/(?P<connection_id>\d+)/path/(?P<file_path>.*)$', ConnectionFileView.as_view(), name='api-v1-connection-file'),
    re_path(r'^file/project/(?P<project_uuid>[-0-9a-f]{36})/(?P<file_path>.*)$', GetProjectFileView.as_view(), name='api-v1-get-project-file'),
]
