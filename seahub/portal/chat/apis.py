import logging
import time
import mimetypes
import json
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone

from dateutil.relativedelta import relativedelta
from django.core.cache import cache
from django.http import StreamingHttpResponse
from django.db import transaction
from django.db.models import Count, Sum, CharField, F, Func, Q, Value, OuterRef, Subquery
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.authentication import SessionAuthentication
from seahub.portal.permissions import PortalChatPermission, PortalAdminPermission
from seahub.portal.utils import portal_endpoint
from rest_framework import status
from rest_framework.response import Response

from seahub.api2.authentication import TokenAuthentication
from seahub.api2.throttling import UserRateThrottle
from seahub.api2.utils import api_error
from seahub.utils import uuid_str_to_32_chars
from seahub.utils.storage import upload_portal_files
from seahub.project.models import AIUsageStatistics
from seahub.project.constants import AIScenario
from seahub.project.utils import check_ai_limit, check_project_admin_permission, delete_portal_sessions, convert_cost_to_credit
from seahub.utils.ip import get_remote_ip
from seahub.portal.chat.utils import (
    build_portal_chat_error_response,
    build_portal_message_result,
    check_anonymous_chat_rate_limit,
    check_external_chat_rate_limit,
    decode_portal_chat_image_token,
    extract_portal_chat_image_urls,
    gen_portal_chat_task_id,
    gen_portal_message_id,
    get_portal_chat_settings,
    get_portal_chat_utc_date,
    get_project_portal_chat_credit_used,
    is_portal_chat_proxy_image_file_path,
    mark_anonymous_chat_rate_limit,
    mark_external_chat_rate_limit,
    normalize_portal_chat_image_file_path,
    process_portal_stream_ai_reply,
    rewrite_portal_chat_image_urls,
    rewrite_portal_chat_admin_image_urls,
)
from seahub.portal.permissions import get_portal_tmp_upload_owner_id
from seahub.portal.chat.constants import PORTAL_CHAT_ADMIN_IMAGE_TOKEN_TYPE
from seahub.portal.models import PortalChatSessions, PortalChatMessages, PortalChatAnalysis
from seahub.chats.utils import (
    build_ai_images_payload,
    build_image_attachments,
    get_ai_reply,
    ImageProcessingError,
    generate_portal_session_title,
)
from seahub.chats.constants import AI_REPLY_TIMEOUT
from seahub.utils.ai_client import validate_chat_input
from seahub.utils.storage import FileNotFound, get_project_file, get_project_file_metadata, get_attachment_file_response

logger = logging.getLogger(__name__)


def _get_session_or_error(project_uuid, session_uuid, username):
    session = PortalChatSessions.objects.get_session_by_uuid(session_uuid)
    if not session or str(session.project_uuid) != str(project_uuid):
        return None, api_error(status.HTTP_404_NOT_FOUND, 'Session not found.')
    if session.username != username:
        return None, api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
    return session, None


def _reject_portal_chat_usage_limit(status_code, message, project_uuid, session_uuid, query, username):
    logger.warning(
        'Portal chat rejected: project=%s session=%s reason=%s',
        project_uuid, session_uuid, message,
    )
    try:
        message_id = gen_portal_message_id(session_uuid)
    except Exception as e:
        logger.exception(f'Failure to generate message id: {e}')
        return api_error(status_code, message)

    build_portal_message_result(
        {'ai_reply': message, 'sources': []},
        project_uuid, session_uuid, message_id, query, username,
    )
    return api_error(status_code, message)


def _get_portal_chat_usage(project_uuid, start_date, end_date):
    """Return Portal Chat usage and users for an inclusive UTC date range."""
    usage = AIUsageStatistics.objects.filter(
        project_uuid=uuid_str_to_32_chars(project_uuid),
        scenario=AIScenario.PORTAL_CHAT.value,
        date__range=(start_date, end_date),
    ).aggregate(
        input_tokens=Sum('input_tokens', default=0),
        cached_tokens=Sum('cached_tokens', default=0),
        output_tokens=Sum('output_tokens', default=0),
        total_cost=Sum('cost', default=0),
    )
    start_time = datetime.combine(start_date, datetime.min.time(), tzinfo=datetime_timezone.utc)
    end_time = datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=datetime_timezone.utc)
    user_count = PortalChatSessions.objects.filter(
        project_uuid=project_uuid,
        created_at__gte=start_time,
        created_at__lt=end_time,
    ).aggregate(
        user_count=Count('username', distinct=True),
    )['user_count'] or 0

    return {
        'users': user_count,
        'input_tokens': usage['input_tokens'] or 0,
        'cached_tokens': usage['cached_tokens'] or 0,
        'output_tokens': usage['output_tokens'] or 0,
        'credit_used': convert_cost_to_credit(usage['total_cost'] or 0),
    }


def _get_percentage_change(current, previous):
    if not previous:
        return None if not current else 100
    return round((current - previous) * 100 / previous, 2)


class PortalChatSessionsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalChatPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid):
        try:
            sessions = PortalChatSessions.objects.get_sessions_by_project(project_uuid, request.identity['username'])
            sessions_data = [session.to_dict() for session in sessions]
            return Response({'sessions': sessions_data})
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

    @portal_endpoint
    def post(self, request, project_uuid):
        """Create a new portal chat session"""
        session_name = request.data.get('session_name', '')
        if not session_name:
            return api_error(status.HTTP_400_BAD_REQUEST, 'session_name parameter is required.')

        try:
            session = PortalChatSessions.objects.create_session(
                project_uuid=project_uuid,
                session_name=session_name,
                username=request.identity['username'],
            )
            return Response({'session': session.to_dict()}, status=status.HTTP_201_CREATED)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalChatSessionView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalChatPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def put(self, request, project_uuid, session_uuid):
        """Modify portal chat session"""
        session_name = request.data.get('session_name', '')
        if not session_name:
            return api_error(status.HTTP_400_BAD_REQUEST, 'session_name parameter is required.')

        session, error = _get_session_or_error(project_uuid, session_uuid, request.identity['username'])
        if error:
            return error

        try:
            session.session_name = session_name
            session.save()
            return Response({'success': True})
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

    @portal_endpoint
    def delete(self, request, project_uuid, session_uuid):
        """Delete portal chat session"""
        _, error = _get_session_or_error(project_uuid, session_uuid, request.identity['username'])
        if error:
            return error

        try:
            delete_portal_sessions([session_uuid])
            return Response({'success': True})
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalChatSessionTitleView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalChatPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def post(self, request, project_uuid, session_uuid):
        if 'query' not in request.data:
            return api_error(status.HTTP_400_BAD_REQUEST, 'query parameter is required.')
        query = request.data.get('query')

        if 'ai_reply' not in request.data:
            return api_error(status.HTTP_400_BAD_REQUEST, 'ai_reply parameter is required.')
        ai_reply = request.data.get('ai_reply', '')

        _, error = _get_session_or_error(project_uuid, session_uuid, request.identity['username'])
        if error:
            return error

        org_id = getattr(getattr(request.project, 'workspace', None), 'org_id', -1) or -1
        session_name = generate_portal_session_title(
            session_uuid=session_uuid,
            project_uuid=project_uuid,
            org_id=org_id,
            query=query,
            ai_reply=ai_reply,
        )
        return Response({
            'success': True,
            'session_name': session_name,
        })


class PortalChatMessagesView(APIView):
    """Portal Chat Messages API - Get message history"""
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalChatPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid, session_uuid):
        """Retrieve the message list of the portal chat session"""
        _, error = _get_session_or_error(project_uuid, session_uuid, request.identity['username'])
        if error:
            return error

        try:
            messages = PortalChatMessages.objects.get_messages_by_session(session_uuid)
            messages_data = []
            for message in messages:
                message_data = message.to_dict()
                if message_data.get('role') == 'assistant':
                    message_data['content'] = rewrite_portal_chat_image_urls(
                        project_uuid,
                        message_data.get('content'),
                        session_uuid,
                        message_data.get('message_id'),
                        request.identity['username'],
                    )
                messages_data.append(message_data)
            chat_task_info = cache.get(gen_portal_chat_task_id(session_uuid))
            results = {
                'messages': messages_data,
                'running_task': chat_task_info is not None,
            }
            if results['running_task']:
                results['user_input'] = chat_task_info['user_input']
            return Response(results)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalAdminChatMessagesView(APIView):
    """Return a portal chat session and its messages for an administrator."""

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAdminPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid, session_uuid):
        session = PortalChatSessions.objects.filter(
            project_uuid=project_uuid,
            session_uuid=session_uuid,
        ).first()
        if not session:
            return api_error(status.HTTP_404_NOT_FOUND, 'Session not found.')

        try:
            messages_data = []
            for message in PortalChatMessages.objects.get_messages_by_session(session_uuid):
                message_data = message.to_dict()
                if message_data.get('role') == 'assistant':
                    message_data['content'] = rewrite_portal_chat_admin_image_urls(
                        project_uuid,
                        message_data.get('content'),
                        session_uuid,
                        message_data.get('message_id'),
                        request.user.username,
                        session.username,
                    )
                messages_data.append(message_data)
            return Response({
                'session': session.to_dict(),
                'messages': messages_data,
            })
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalAdminChatSessionsView(APIView):
    """List all portal chat sessions for a project in read-only admin mode."""

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAdminPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def post(self, request, project_uuid):
        try:
            try:
                start = int(request.POST.get('start', 0))
                limit = int(request.POST.get('limit', 1000))
                view_config = request.POST.get('config', '{}')
                view_config = json.loads(view_config)
            except (TypeError, ValueError):
                return api_error(status.HTTP_400_BAD_REQUEST, 'per_page or page invalid')
            end = start + limit

            sorts = view_config.get('sorts', [])
            if not sorts:
                sorts = [ { 'column_key': 'updated_at', 'sort_type': 'down' } ]

            sorts = [
                f'-{s["column_key"]}' if s['sort_type'] == 'down' else s['column_key']
                for s in sorts
            ]

            sessions = PortalChatSessions.objects.filter(
                project_uuid=project_uuid,
            ).order_by(*sorts)[start:end]
            return Response({
                'sessions': [session.to_dict() for session in sessions],
            })
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalAdminChatStatisticsView(APIView):
    """Portal Chat statistics grouped by UTC dates and months."""

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAdminPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid):
        try:

            today = get_portal_chat_utc_date()
            start_date = today - relativedelta(months=1) + timedelta(days=1)
            start_time = datetime.combine(start_date, datetime.min.time(), tzinfo=datetime_timezone.utc)
            end_time = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=datetime_timezone.utc)
            session_created_times = PortalChatSessions.objects.filter(
                project_uuid=project_uuid,
                created_at__gte=start_time,
                created_at__lt=end_time,
            ).values_list('created_at', flat=True)
            session_counts_by_date = {}
            for created_at in session_created_times:
                date = created_at.astimezone(datetime_timezone.utc).date()
                session_counts_by_date[date] = session_counts_by_date.get(date, 0) + 1
            daily_session_counts = [
                {
                    'date': (start_date + timedelta(days=offset)).isoformat(),
                    'count': session_counts_by_date.get(start_date + timedelta(days=offset), 0),
                }
                for offset in range((today - start_date).days + 1)
            ]

            daily_costs = AIUsageStatistics.objects.filter(
                project_uuid=uuid_str_to_32_chars(project_uuid),
                scenario=AIScenario.PORTAL_CHAT.value,
                date__range=(start_date, today),
            ).values('date').annotate(total_cost=Sum('cost'))
            credits_by_date = {
                usage['date']: convert_cost_to_credit(usage['total_cost'] or 0)
                for usage in daily_costs
            }
            daily_credit_used = [
                {
                    'date': (start_date + timedelta(days=offset)).isoformat(),
                    'credit_used': round(credits_by_date.get(start_date + timedelta(days=offset), 0), 0),
                }
                for offset in range((today - start_date).days + 1)
            ]

            current_month_start = today.replace(day=1)
            previous_month_end = today - relativedelta(months=1)
            previous_month_start = previous_month_end.replace(day=1)

            current_month = _get_portal_chat_usage(
                project_uuid, current_month_start, today
            )
            previous_same_period = _get_portal_chat_usage(
                project_uuid, previous_month_start, previous_month_end
            )
            change_percent = {
                metric: _get_percentage_change(
                    current_month[metric], previous_same_period[metric]
                )
                for metric in ('users', 'input_tokens', 'cached_tokens', 'output_tokens', 'credit_used')
            }

            return Response({
                'daily_session_counts': daily_session_counts,
                'daily_credit_used': daily_credit_used,
                'current': current_month,
                'change_percent': change_percent,
            })
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalAdminChatUserUsageView(APIView):
    """Per-user usage of sessions created in the current and previous two UTC months."""

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAdminPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def post(self, request, project_uuid):
        try:
            try:
                start = int(request.POST.get('start', 0))
                limit = int(request.POST.get('limit', 1000))
                view_config = json.loads(request.POST.get('config', '{}'))
            except (TypeError, ValueError):
                return api_error(status.HTTP_400_BAD_REQUEST, 'start, limit or config invalid')
            end = start + limit
            sorts = view_config.get('sorts', [])
            if not sorts:
                sorts = [
                    {'column_key': 'month', 'sort_type': 'down'},
                    {'column_key': 'credit_used', 'sort_type': 'down'},
                ]
            sorts = [
                f'-{s["column_key"]}' if s['sort_type'] == 'down' else s['column_key']
                for s in sorts
            ]

            today = get_portal_chat_utc_date()
            month_start = today.replace(day=1) - relativedelta(months=2)
            next_month_start = today.replace(day=1) + relativedelta(months=1)
            start_time = datetime.combine(month_start, datetime.min.time(), tzinfo=datetime_timezone.utc)
            end_time = datetime.combine(next_month_start, datetime.min.time(), tzinfo=datetime_timezone.utc)

            users = (
                PortalChatSessions.objects
                .filter(
                    project_uuid=project_uuid,
                    created_at__gte=start_time,
                    created_at__lt=end_time,
                )
                .annotate(month=Func(
                    F('created_at'),
                    Value('%Y-%m'),
                    function='DATE_FORMAT',
                    output_field=CharField(),
                ))
                .values('month', 'username')
                .annotate(
                    sessions=Count('id'),
                    input_tokens=Sum('input_tokens'),
                    cached_tokens=Sum('cached_tokens'),
                    output_tokens=Sum('output_tokens'),
                    credit_used=Sum('credit_used'),
                )
                .order_by(*sorts)[start:end]
            )
            return Response({'users': list(users)})
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalChatView(APIView):
    """Portal Chat API - Send message and get AI reply"""
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalChatPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid):
        session_uuid = request.GET.get('session_uuid')
        if not session_uuid:
            return api_error(status.HTTP_400_BAD_REQUEST, 'session_uuid parameter is required.')

        try:
            _, error = _get_session_or_error(project_uuid, session_uuid, request.identity['username'])
            if error:
                return error

            chat_task_id_info = gen_portal_chat_task_id(session_uuid)
            while cache.get(chat_task_id_info) is not None:
                time.sleep(0.1)

            last_message = PortalChatMessages.objects.filter(
                session_uuid=session_uuid,
                role='assistant',
            ).order_by('-created_at').first()
            if not last_message:
                return api_error(status.HTTP_404_NOT_FOUND, 'No messages found.')

            result = {
                'ai_reply': rewrite_portal_chat_image_urls(
                    project_uuid,
                    last_message.content,
                    session_uuid,
                    last_message.message_id,
                    request.identity['username'],
                ),
                'ai_reply_message_id': last_message.id,
                'session_uuid': session_uuid,
            }

            return Response(result)

        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

    @portal_endpoint
    def post(self, request, project_uuid):
        """Send message and get AI reply"""
        query = request.data.get('query')
        if not query:
            return api_error(status.HTTP_400_BAD_REQUEST, 'query invalid.')

        session_uuid = request.data.get('session_uuid')
        if not session_uuid:
            return api_error(status.HTTP_400_BAD_REQUEST, 'session_uuid parameter is required.')

        clear_context = request.data.get('clear_context', False)
        if isinstance(clear_context, str):
            clear_context = clear_context.lower() == 'true'
        if not isinstance(clear_context, bool):
            return api_error(status.HTTP_400_BAD_REQUEST, 'clear_context invalid.')

        stream = request.project.get_settings().get('streaming_response', True)
        stream_from_request = request.data.get('stream')
        if stream_from_request is not None:
            if isinstance(stream_from_request, str):
                stream_from_request = stream_from_request.lower() == 'true'
            if not isinstance(stream_from_request, bool):
                return api_error(status.HTTP_400_BAD_REQUEST, 'Invalid stream')
            stream = stream_from_request

        portal_settings = get_portal_chat_settings(request.project)
        username = request.identity['username']

        session, error = _get_session_or_error(project_uuid, session_uuid, username)
        if error:
            return error

        current_session_uuid = session.session_uuid

        if request.identity['is_external_user']:
            rate_limit_message = check_external_chat_rate_limit(project_uuid, username, portal_settings)
            if rate_limit_message:
                return _reject_portal_chat_usage_limit(
                    status.HTTP_429_TOO_MANY_REQUESTS, rate_limit_message,
                    project_uuid, current_session_uuid, query, username,
                )

        visitor_uuid = request.identity.get('visitor_uuid', '')
        ip = ''
        if request.identity['is_anonymous']:
            ip = get_remote_ip(request)
            rate_limit_message = check_anonymous_chat_rate_limit(visitor_uuid, ip, portal_settings)
            if rate_limit_message:
                return _reject_portal_chat_usage_limit(
                    status.HTTP_429_TOO_MANY_REQUESTS, rate_limit_message,
                    project_uuid, current_session_uuid, query, username,
                )

        project_credit_used = get_project_portal_chat_credit_used(project_uuid)
        if project_credit_used >= portal_settings['daily_chat_credit_limit']:
            return _reject_portal_chat_usage_limit(
                status.HTTP_429_TOO_MANY_REQUESTS, 'Portal chat daily quota exceeded.',
                project_uuid, current_session_uuid, query, username,
            )

        # Check AI quota of org
        org_id = getattr(getattr(request.project, 'workspace', None), 'org_id', -1) or -1
        if check_ai_limit(org_id):
            return _reject_portal_chat_usage_limit(
                status.HTTP_402_PAYMENT_REQUIRED, 'AI credit not enough.',
                project_uuid, current_session_uuid, query, username,
            )

        project_prompt = ''
        if request.project.settings:
            try:
                project_settings = json.loads(request.project.settings)
                project_prompt = project_settings.get('prompt', '')
            except json.JSONDecodeError:
                pass

        try:
            message_id = gen_portal_message_id(current_session_uuid)
        except Exception as e:
            logger.exception(f'Failure to generate message id: {e}')
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal server error')

        raw_attachments = request.data.get('attachments', [])
        temp_image_urls = extract_portal_chat_image_urls(project_uuid, raw_attachments)

        attachments = []
        ai_attachments = []
        if temp_image_urls:
            image_names = [u.rsplit('/', 1)[-1] for u in temp_image_urls if isinstance(u, str)]
            if len(image_names) != len(set(image_names)):
                return build_portal_chat_error_response(stream, {
                    'ai_reply': 'Images with the same name are not allowed.',
                    'sources': [],
                }, project_uuid, current_session_uuid, message_id, query, username, attachments)

            try:
                record_id = f'{current_session_uuid}/{message_id}'
                new_url_map = upload_portal_files(
                    project_uuid, temp_image_urls, username, 'portal-chat', record_id,
                    owner_id=get_portal_tmp_upload_owner_id(request, project_uuid),
                )
                permanent_image_paths = list(new_url_map.keys())
            except Exception as e:
                logger.exception(f'Failed to upload images to S3: {e}')
                return build_portal_chat_error_response(stream, {
                    'ai_reply': 'Failed to upload image. Please try again.',
                    'sources': [],
                }, project_uuid, current_session_uuid, message_id, query, username, attachments)

            if len(permanent_image_paths) != len(temp_image_urls):
                logger.warning(
                    f'Image upload incomplete: requested={len(temp_image_urls)} succeeded={len(permanent_image_paths)}'
                )
                return build_portal_chat_error_response(stream, {
                    'ai_reply': 'Failed to upload image. Please try again.',
                    'sources': [],
                }, project_uuid, current_session_uuid, message_id, query, username, attachments)

            attachments = build_image_attachments(permanent_image_paths)

            # build_ai_images_payload validates against /file/project/ before
            # reading from S3. The S3 object is the same; only the URL wrapper
            # differs. Rewrite locally so we don't have to teach the shared
            # helper about portal URLs.
            portal_file_prefix = f'/file/portal/{project_uuid}/'
            project_file_prefix = f'/file/project/{project_uuid}/'
            ai_payload_paths = [
                project_file_prefix + p[len(portal_file_prefix):]
                for p in permanent_image_paths
            ]
            try:
                ai_images_payload = build_ai_images_payload(project_uuid, ai_payload_paths)
            except ImageProcessingError as e:
                logger.warning(f'Image processing failed: {e}')
                return build_portal_chat_error_response(stream, {
                    'ai_reply': str(e),
                    'sources': [],
                }, project_uuid, current_session_uuid, message_id, query, username, attachments)

            image_data_by_name = {img['name']: img for img in ai_images_payload}
            ai_attachments = [{**a, **image_data_by_name.get(a['name'], {})} for a in attachments]

        try:
            validation = validate_chat_input({
                'project_uuid': uuid_str_to_32_chars(project_uuid),
                'session_uuid': current_session_uuid,
                'query': query,
                'attachments': ai_attachments,
                'org_id': org_id,
                'project_prompt': project_prompt,
                'portal_chat_prompt': portal_settings['chat_prompt'],
                'is_external_portal': True,
                'scenario': AIScenario.PORTAL_CHAT.value,
            })
        except Exception as e:
            logger.exception(f'Portal chat input validation failed: {e}')
            return build_portal_chat_error_response(stream, {
                'ai_reply': 'Input validation service is temporarily unavailable, please try again later.',
                'sources': [],
            }, project_uuid, current_session_uuid, message_id, query, username, attachments)
        if not validation['valid']:
            return build_portal_chat_error_response(stream, {
                'ai_reply': validation['reason'],
                'sources': [],
            }, project_uuid, current_session_uuid, message_id, query, username, attachments, user_evaluation='off_topic')
        if clear_context:
            PortalChatMessages.objects.clear_context(current_session_uuid)

        chat_sources = portal_settings['chat_allowed_sources']

        chat_task_id_info = gen_portal_chat_task_id(current_session_uuid)
        if cache.get(chat_task_id_info) is not None:
            return api_error(status.HTTP_409_CONFLICT, 'There are unfinished tasks in the current session, please try again later.')

        params = {
            'project_uuid': uuid_str_to_32_chars(project_uuid),
            'session_uuid': current_session_uuid,
            'message_id': message_id,
            'query': query,
            'attachments': ai_attachments,
            'org_id': org_id,
            'connection_ids': chat_sources['connection_ids'],
            'extra_sources': chat_sources['extra_sources'],
            'is_external_portal': True,
            'project_prompt': project_prompt,
            'portal_chat_prompt': portal_settings['chat_prompt'],
            'stream': stream,
            'scenario': AIScenario.PORTAL_CHAT.value,
        }

        if request.identity['is_external_user']:
            mark_external_chat_rate_limit(project_uuid, request.identity['username'])
        elif request.identity['is_anonymous']:
            mark_anonymous_chat_rate_limit(visitor_uuid, ip)

        task_info = {
            'user_input': {
                'message': query,
                'attachments': attachments,
            }
        }
        cache.set(chat_task_id_info, task_info, AI_REPLY_TIMEOUT)

        if stream:
            try:
                return StreamingHttpResponse(
                    process_portal_stream_ai_reply(
                        chat_task_id_info,
                        get_ai_reply(params),
                        project_uuid,
                        current_session_uuid,
                        message_id,
                        query,
                        username,
                        attachments,
                    ),
                    content_type='text/event-stream',
                    headers={
                        'Cache-Control': 'no-cache',
                        'X-Accel-Buffering': 'no'
                    }
                )
            except Exception as e:
                logger.exception(f'Failure to make portal stream: {e}')
                cache.delete(chat_task_id_info)
                return build_portal_chat_error_response(stream, {
                    'ai_reply': 'AI service is temporarily unavailable, please try again later.',
                    'sources': [],
                }, project_uuid, current_session_uuid, message_id, query, username, attachments)

        try:
            ai_response = get_ai_reply(params)
        except Exception as e:
            logger.warning(f'AI service error: {e}')
            ai_response = {
                'ai_reply': 'Sorry, the AI service is temporarily unavailable, please try again later.',
            }

        cache.delete(chat_task_id_info)

        return Response(build_portal_message_result(ai_response, project_uuid, current_session_uuid, message_id, query, username, attachments))


class PortalChatImageView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalChatPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid):
        token = request.GET.get('token')
        if not token:
            return api_error(status.HTTP_400_BAD_REQUEST, 'token is required.')

        try:
            payload = decode_portal_chat_image_token(token)
        except Exception as e:
            logger.warning(f'Invalid portal chat image token: {e}')
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        if payload.get('project_uuid') != str(project_uuid):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        session_uuid = payload.get('session_uuid')
        token_type = payload.get('token_type')
        username = request.identity['username']
        if token_type == PORTAL_CHAT_ADMIN_IMAGE_TOKEN_TYPE:
            if not request.user.is_authenticated or not check_project_admin_permission(
                    request.user.username, request.project.workspace.owner):
                return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
            if payload.get('username') != request.user.username:
                return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
            
            session, error = _get_session_or_error(project_uuid, session_uuid, payload.get('session_username'))
            if error:
                return error
        else:
            if payload.get('username') != username:
                return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
            session, error = _get_session_or_error(project_uuid, session_uuid, username)
            if error:
                return error
        if str(session.project_uuid) != str(project_uuid):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        file_path = normalize_portal_chat_image_file_path(payload.get('file_path'))
        if not file_path or not is_portal_chat_proxy_image_file_path(file_path):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        try:
            get_project_file_metadata(project_uuid, file_path)
        except FileNotFound:
            return api_error(status.HTTP_404_NOT_FOUND, 'File not exist.')
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        is_download = request.query_params.get('download') == '1'
        try:
            file = get_project_file(project_uuid, file_path)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        response = get_attachment_file_response(
            file,
            file_path,
            force_download=is_download,
            download_filename=request.query_params.get('filename') if is_download else None,
        )
        response['Cache-Control'] = 'private, max-age=300'
        return response


KNOWLEDGE_GAP_STATUSES = ('open', 'resolved', 'dismissed')
KNOWLEDGE_GAP_SORT_COLUMNS = {
    'normalized_question',
    'gap_status',
    'gap_suggestion',
    'created_at',
    'username',
}
KNOWLEDGE_GAP_TEXT_FILTER_COLUMNS = {'normalized_question', 'gap_suggestion', 'username'}
KNOWLEDGE_GAP_SELECT_FILTER_COLUMNS = {'gap_status'}
KNOWLEDGE_GAP_DATE_FILTER_COLUMNS = {'created_at'}
KNOWLEDGE_GAP_TEXT_FILTER_PREDICATES = {
    'contains', 'does_not_contain', 'is', 'is_not', 'is_empty', 'is_not_empty',
}
KNOWLEDGE_GAP_SELECT_FILTER_PREDICATES = {
    'is', 'is_not', 'is_any_of', 'is_none_of', 'is_empty', 'is_not_empty',
}
KNOWLEDGE_GAP_DATE_FILTER_PREDICATES = {
    'is_within', 'is_not_within', 'is_before', 'is_after', 'is_empty', 'is_not_empty',
}


def _knowledge_gap_empty_q(field):
    return Q(**{f'{field}__isnull': True}) | Q(**{field: ''})


def _knowledge_gap_not_empty_q(field):
    return ~Q(**{f'{field}__isnull': True}) & ~Q(**{field: ''})


def _parse_filter_datetime(value):
    if not isinstance(value, str) or not value:
        raise ValueError('invalid datetime')
    try:
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('invalid datetime')
    if timezone.is_naive(value):
        value = timezone.make_aware(value, datetime_timezone.utc)
    return value


def _knowledge_gap_text_filter_q(field, predicate, term):
    if predicate not in KNOWLEDGE_GAP_TEXT_FILTER_PREDICATES:
        raise ValueError('invalid text filter')
    if predicate == 'is_empty':
        return _knowledge_gap_empty_q(field)
    if predicate == 'is_not_empty':
        return _knowledge_gap_not_empty_q(field)
    if term is None or term == '':
        return None
    if not isinstance(term, str):
        raise ValueError('invalid text filter')
    if predicate == 'contains':
        return Q(**{f'{field}__icontains': term})
    if predicate == 'does_not_contain':
        return _knowledge_gap_empty_q(field) | ~Q(**{f'{field}__icontains': term})
    if predicate == 'is':
        return Q(**{f'{field}__iexact': term})
    return _knowledge_gap_empty_q(field) | ~Q(**{f'{field}__iexact': term})


def _knowledge_gap_select_filter_q(field, predicate, term):
    if predicate not in KNOWLEDGE_GAP_SELECT_FILTER_PREDICATES:
        raise ValueError('invalid select filter')
    if predicate == 'is_empty':
        return _knowledge_gap_empty_q(field)
    if predicate == 'is_not_empty':
        return _knowledge_gap_not_empty_q(field)
    if predicate in ('is', 'is_not'):
        if term is None or term == '':
            return None
        if not isinstance(term, str):
            raise ValueError('invalid select filter')
        q = Q(**{field: term})
    else:
        if not isinstance(term, list) or not term:
            if term is None or term == []:
                return None
            raise ValueError('invalid select filter')
        if not all(isinstance(item, str) for item in term):
            raise ValueError('invalid select filter')
        q = Q(**{f'{field}__in': term})
    if predicate in ('is', 'is_any_of'):
        return q
    return _knowledge_gap_empty_q(field) | ~q


def _knowledge_gap_date_filter_q(field, predicate, term):
    if predicate not in KNOWLEDGE_GAP_DATE_FILTER_PREDICATES:
        raise ValueError('invalid date filter')
    if predicate in ('is_empty', 'is_not_empty'):
        return Q(**{f'{field}__isnull': predicate == 'is_empty'})
    if predicate in ('is_within', 'is_not_within'):
        if not isinstance(term, dict):
            raise ValueError('invalid date filter')
        start = _parse_filter_datetime(term.get('start'))
        end = _parse_filter_datetime(term.get('end'))
        if start >= end:
            raise ValueError('invalid date filter')
        q = Q(**{f'{field}__gte': start, f'{field}__lt': end})
        return ~q if predicate == 'is_not_within' else q
    point = _parse_filter_datetime(term)
    if predicate == 'is_before':
        return Q(**{f'{field}__lt': point})
    return Q(**{f'{field}__gte': point})


def _knowledge_gap_filters_q(filters, conjunction):
    if filters is None:
        return None
    if not isinstance(filters, list) or len(filters) > 50:
        raise ValueError('invalid filters')
    if not isinstance(conjunction, str) or conjunction.lower() not in ('and', 'or'):
        raise ValueError('invalid filter conjunction')
    conjunction = 'And' if conjunction.lower() == 'and' else 'Or'

    conditions = []
    for item in filters:
        if not isinstance(item, dict):
            raise ValueError('invalid filter')
        column_key = item.get('column_key')
        predicate = item.get('filter_predicate')
        term = item.get('filter_term')
        if not isinstance(column_key, str) or not isinstance(predicate, str):
            raise ValueError('invalid filter column or predicate')
        if column_key in KNOWLEDGE_GAP_TEXT_FILTER_COLUMNS:
            condition = _knowledge_gap_text_filter_q(column_key, predicate, term)
        elif column_key in KNOWLEDGE_GAP_SELECT_FILTER_COLUMNS:
            condition = _knowledge_gap_select_filter_q(column_key, predicate, term)
        elif column_key in KNOWLEDGE_GAP_DATE_FILTER_COLUMNS:
            condition = _knowledge_gap_date_filter_q(column_key, predicate, term)
        else:
            raise ValueError('invalid filter column')
        if condition is not None:
            conditions.append(condition)

    if not conditions:
        return None
    combined = conditions[0]
    for condition in conditions[1:]:
        combined = combined & condition if conjunction == 'And' else combined | condition
    return combined


class PortalAdminKnowledgeGapsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAdminPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid):
        try:
            try:
                start = int(request.GET.get('start', 0))
                limit = int(request.GET.get('limit', 1000))
                view_config = json.loads(request.GET.get('config', '{}'))
            except (TypeError, ValueError):
                return api_error(status.HTTP_400_BAD_REQUEST, 'start, limit or config invalid')
            if not isinstance(view_config, dict):
                return api_error(status.HTTP_400_BAD_REQUEST, 'config invalid')
            if start < 0 or limit < 1:
                return api_error(status.HTTP_400_BAD_REQUEST, 'start or limit invalid')

            sorts = view_config.get('sorts') or [{'column_key': 'created_at', 'sort_type': 'down'}]
            order_by = []
            for item in sorts:
                column_key = item.get('column_key')
                if column_key not in KNOWLEDGE_GAP_SORT_COLUMNS:
                    continue
                prefix = '-' if item.get('sort_type') == 'down' else ''
                order_by.append(f'{prefix}{column_key}')
            if not order_by:
                order_by = ['-created_at']

            try:
                filter_q = _knowledge_gap_filters_q(
                    view_config.get('filters'),
                    view_config.get('filter_conjunction', 'And'),
                )
            except ValueError:
                return api_error(status.HTTP_400_BAD_REQUEST, 'filters invalid')

            session_uuids = PortalChatSessions.objects.filter(
                project_uuid=project_uuid,
            ).values('session_uuid')
            username_query = PortalChatSessions.objects.filter(
                session_uuid=OuterRef('session_uuid'),
            ).values('username')[:1]
            gaps = PortalChatAnalysis.objects.filter(
                evaluation='knowledge_gap',
                session_uuid__in=session_uuids,
            ).annotate(
                username=Subquery(username_query),
            )
            if filter_q is not None:
                gaps = gaps.filter(filter_q)
            gaps = gaps.order_by(*order_by)[start:start + limit]
            return Response({'gaps': _serialize_knowledge_gaps(request, project_uuid, gaps)})
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

    @portal_endpoint
    def put(self, request, project_uuid):
        statuses = request.data.get('statuses') if isinstance(request.data, dict) else None
        if not isinstance(statuses, dict) or not statuses:
            return api_error(status.HTTP_400_BAD_REQUEST, 'statuses invalid.')

        for gap_id, gap_status in statuses.items():
            if not (gap_id.isascii() and gap_id.isdecimal() and len(gap_id) <= 19
                    and gap_id[0] != '0' and int(gap_id) <= 2**63 - 1):
                return api_error(status.HTTP_400_BAD_REQUEST, 'gap_id invalid.')
            if gap_status not in KNOWLEDGE_GAP_STATUSES:
                return api_error(status.HTTP_400_BAD_REQUEST, 'gap_status invalid.')

        session_uuids = PortalChatSessions.objects.filter(project_uuid=project_uuid).values('session_uuid')
        with transaction.atomic():
            gaps = list(PortalChatAnalysis.objects.select_for_update().filter(
                pk__in=statuses.keys(), evaluation='knowledge_gap', session_uuid__in=session_uuids,
            ).only('pk', 'gap_status').order_by('pk'))
            if len(gaps) != len(statuses):
                return api_error(status.HTTP_404_NOT_FOUND, 'Knowledge gap not found.')

            updated_at = timezone.now()
            changed = []
            for gap in gaps:
                gap_status = statuses[str(gap.pk)]
                if gap.gap_status != gap_status:
                    gap.gap_status = gap_status
                    gap.updated_at = updated_at
                    changed.append(gap)
            PortalChatAnalysis.objects.bulk_update(changed, ['gap_status', 'updated_at'])

        return Response({'success': True})


class PortalAdminKnowledgeGapView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAdminPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def put(self, request, project_uuid, gap_id):
        gap_status = request.data.get('gap_status')
        if gap_status not in KNOWLEDGE_GAP_STATUSES:
            return api_error(status.HTTP_400_BAD_REQUEST, 'gap_status invalid.')

        analysis = PortalChatAnalysis.objects.filter(
            id=gap_id,
            evaluation='knowledge_gap',
        ).first()
        if not analysis:
            return api_error(status.HTTP_404_NOT_FOUND, 'Knowledge gap not found.')
        session = PortalChatSessions.objects.filter(
            project_uuid=project_uuid,
            session_uuid=analysis.session_uuid,
        ).first()
        if not session:
            return api_error(status.HTTP_404_NOT_FOUND, 'Knowledge gap not found.')

        analysis.gap_status = gap_status
        analysis.save(update_fields=['gap_status', 'updated_at'])
        return Response({'success': True})


def _serialize_knowledge_gaps(request, project_uuid, gaps):
    gaps = list(gaps)
    if not gaps:
        return []

    session_uuids = {gap.session_uuid for gap in gaps}
    sessions = {
        session.session_uuid: session
        for session in PortalChatSessions.objects.filter(session_uuid__in=session_uuids)
    }
    message_ids = {gap.message_id for gap in gaps if gap.message_id}
    users = {}
    assistants = {}
    if message_ids:
        for message in PortalChatMessages.objects.filter(
            session_uuid__in=session_uuids,
            message_id__in=message_ids,
            role__in=('user', 'assistant'),
        ):
            key = (message.session_uuid, message.message_id)
            if message.role == 'user':
                users[key] = message
            else:
                assistants[key] = message

    admin_username = request.user.username
    results = []
    for gap in gaps:
        session = sessions.get(gap.session_uuid)
        key = (gap.session_uuid, gap.message_id)
        user_message = users.get(key)
        assistant = assistants.get(key)
        answer = assistant.content if assistant else ''
        if answer and session:
            answer = rewrite_portal_chat_admin_image_urls(
                project_uuid, answer, gap.session_uuid, gap.message_id,
                admin_username, session.username,
            )
        results.append({
            'id': gap.id,
            'normalized_question': gap.normalized_question,
            'gap_suggestion': gap.gap_suggestion,
            'evaluation_reason': gap.evaluation_reason,
            'gap_status': gap.gap_status,
            'created_at': gap.created_at.isoformat() if gap.created_at else None,
            'username': session.username if session else '',
            'session_uuid': gap.session_uuid,
            'session_name': session.session_name if session else '',
            'question': user_message.content if user_message else '',
            'answer': answer,
        })
    return results
