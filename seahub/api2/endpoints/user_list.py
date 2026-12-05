# -*- coding: utf-8 -*-
import logging

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.authentication import SessionAuthentication

from seahub.api2.utils import api_error, get_user_common_info
from seahub.api2.throttling import UserRateThrottle
from seahub.api2.authentication import TokenAuthentication
from seahub.avatar.util import get_default_avatar_url
from seahub.group.models import GroupUser
from seahub.portal.models import ProjectExternalUser
from seahub.project.models import Projects
from seahub.project.utils import check_project_permission

logger = logging.getLogger(__name__)


class UserListView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, )
    throttle_classes = (UserRateThrottle, )

    def post(self, request):
        """return user_list by user_id_list
        """
        # argument check
        user_id_list = request.data.get('user_id_list')
        if not isinstance(user_id_list, list):
            error_msg = 'user_id_list invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        project_uuid = request.data.get('project_uuid')
        if not project_uuid:
            return api_error(status.HTTP_400_BAD_REQUEST, 'project_uuid is required.')

        project = Projects.objects.get_project_by_uuid(project_uuid, include_deleted=False)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        workspace_owner = project.workspace.owner
        if not check_project_permission(request.user.username, workspace_owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        candidate_usernames = {user_id for user_id in user_id_list if isinstance(user_id, str)}
        if '@seafile_group' in workspace_owner:
            try:
                group_id = int(workspace_owner.split('@', 1)[0])
            except ValueError:
                return Response({'user_list': []})
            project_usernames = set(GroupUser.objects.filter(
                group_id=group_id,
                user_name__in=candidate_usernames,
            ).values_list('user_name', flat=True))
        else:
            project_usernames = candidate_usernames.intersection({workspace_owner})
        project_external_users = {
            external_user.username: external_user
            for external_user in ProjectExternalUser.objects.filter(
                project_uuid=project.uuid,
                username__in=candidate_usernames,
            )
        }
        project_usernames.update(project_external_users)

        user_list = list()
        for user_id in user_id_list:
            if not isinstance(user_id, str):
                continue
            external_user = project_external_users.get(user_id)
            if external_user:
                user_info = {
                    'email': user_id,
                    'name': external_user.name or external_user.email.split('@', 1)[0],
                    'avatar_url': get_default_avatar_url(),
                    'contact_email': external_user.email,
                }
            elif user_id in project_usernames:
                user_info = get_user_common_info(user_id)
            else:
                user_info = {
                    'email': user_id,
                    'name': user_id.split('@', 1)[0],
                    'avatar_url': get_default_avatar_url(),
                    'contact_email': None,
                }
            user_list.append(user_info)

        return Response({'user_list': user_list})
