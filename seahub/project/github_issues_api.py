import requests
import time
import jwt

from seahub.settings import GITHUB_APP_ID, GITHUB_PRIVATE_KEY


class GitHubAPIException(Exception):
    pass


class GitHubIssueUpdateAPIError(GitHubAPIException):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


class GitHubAppNotInstalled(Exception):
    pass


class GitHubRepoNotFound(Exception):
    pass


def validate_github_connection_config(project_uuid, config):
    from seahub.project.models import ProjectGithubAppInstallation

    installation_id = str(config.get('installation_id') or '')
    if not ProjectGithubAppInstallation.objects.get_project_installation(str(project_uuid), installation_id):
        raise ValueError('GitHub installation authorization is required for this project.')
    repositories = GitHubAPI(installation_id).get_installation_repositories()
    repository = next((item for item in repositories if item.get('html_url') == config.get('repository')), None)
    if not repository:
        raise ValueError('Repository is not accessible to this GitHub installation.')
    return {**config, 'installation_id': installation_id, 'repository': repository['html_url']}


class GitHubAPI:
    def __init__(self, installation_id, timeout=60):
        self.installation_id = installation_id
        self.app_id = str(GITHUB_APP_ID)
        self.app_private_key = GITHUB_PRIVATE_KEY
        self.timeout = timeout
        self.base_url = "https://api.github.com"
        self.headers = self._gen_headers()

    def generate_github_app_jwt(self):
        now = int(time.time())
        payload = {
            "iat": now,
            "exp": now + (5 * 60),
            "iss": self.app_id
        }
        encoded_jwt = jwt.encode(payload, self.app_private_key, algorithm="RS256")
        return encoded_jwt

    def get_installation_access_token(self, installation_id):
        jwt_token = self.generate_github_app_jwt()

        headers = {
            "Authorization": f"Bearer {jwt_token}",
            "Accept": "application/vnd.github.v3+json"
        }

        url = f"https://api.github.com/app/installations/{installation_id}/access_tokens"

        try:
            response = requests.post(url, headers=headers)
        except requests.exceptions.RequestException as e:
            raise GitHubAPIException(f'Failed to obtain installation token: {response.status_code}: {response.text}')
        except Exception as e:
            raise GitHubAPIException(f'An exception occurred while obtaining the installation token.: {e}')
        if response.status_code == 404:
            raise GitHubAppNotInstalled('App is deleted or installation_id is incorrect.')
        response.raise_for_status()
        access_token_data = response.json()
        return access_token_data["token"]

    def _gen_headers(self):
        access_token = self.get_installation_access_token(self.installation_id)
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github.v3+json"
        }
        return headers

    def get_installation_repositories(self, per_page=30, page=1):
        if not (1 <= per_page <= 100):
            raise ValueError("The value of per_page must be less than 100")

        url = f"{self.base_url}/installation/repositories"
        repositories = []
        while True:
            params = {
                'per_page': per_page,
                'page': page
            }

            response = requests.get(url, headers=self.headers, params=params, timeout=self.timeout)
            response.raise_for_status()
            resp = response.json()
            page_repositories = resp.get('repositories', [])
            if len(page_repositories) <= 0:
                break
            repositories.extend(page_repositories)

            page += 1
        return repositories

    def update_issue(self, owner, repo, issue_number, title=None, labels=None, content=None, issue_type=None, state=None, state_reason=None):
        url = f"{self.base_url}/repos/{owner}/{repo}/issues/{issue_number}"
        payload = {}
        if title is not None:
            payload['title'] = title
        if labels is not None:
            payload['labels'] = labels
        if issue_type is not None:
            if issue_type:
                payload['type'] = issue_type
            else:
                payload['type'] = None
        if state is not None:
            payload['state'] = state
        if state_reason is not None:
            payload['state_reason'] = state_reason
        if not payload:
            return {}

        response = requests.patch(url, headers=self.headers, json=payload, timeout=self.timeout)
        try:
            response.raise_for_status()
        except requests.HTTPError:
            status_code = response.status_code
            if status_code == 403:
                try:
                    error_data = response.json()
                except ValueError:
                    error_data = {}
                message = error_data.get('message', '') if isinstance(error_data, dict) else ''
                is_rate_limited = (
                    response.headers.get('X-RateLimit-Remaining') == '0' or
                    'Retry-After' in response.headers or
                    (isinstance(message, str) and 'rate limit' in message.lower())
                )
                if is_rate_limited:
                    raise GitHubIssueUpdateAPIError(
                        'GitHub is temporarily rate limiting requests. Please try again later.', 429,
                    )
                raise GitHubIssueUpdateAPIError(
                    'GitHub permission denied. Please check that the GitHub App has access to this repository.',
                    403,
                )
            if status_code == 410:
                raise GitHubIssueUpdateAPIError(
                    'This GitHub issue has been deleted or is no longer available.', 410,
                )
            if status_code == 404:
                raise GitHubIssueUpdateAPIError(
                    'GitHub issue or repository was not found, or the GitHub App does not have access to it.',
                    404,
                )
            if status_code == 429:
                raise GitHubIssueUpdateAPIError(
                    'Too many requests. Please try again later.', 429,
                )
            raise
        issue_data = response.json()
        return {
            'title': issue_data.get('title', ''),
            'labels': [item.get('name') for item in issue_data.get('labels', [])],
            'issue_type': (issue_data.get('type') or {}).get('name', ''),
            'state': issue_data.get('state', ''),
            'state_reason': issue_data.get('state_reason', ''),
            'updated_time': issue_data.get('updated_at', ''),
        }

    def add_issue_labels(self, owner, repo, issue_number, labels):
        """Add labels without replacing labels already on the issue."""
        url = f"{self.base_url}/repos/{owner}/{repo}/issues/{issue_number}/labels"
        response = requests.post(
            url,
            headers=self.headers,
            json={'labels': labels},
            timeout=self.timeout,
        )
        response.raise_for_status()
        return [item.get('name') for item in response.json() if item.get('name')]

    def add_comment(self, owner, repo, issue_number, body):
        url = f"{self.base_url}/repos/{owner}/{repo}/issues/{issue_number}/comments"
        payload = {'body': body}
        response = requests.post(url, headers=self.headers, json=payload, timeout=self.timeout)
        response.raise_for_status()
        comment_data = response.json()
        return {
            'id': comment_data.get('id'),
            'author': comment_data.get('user', {}).get('login', ''),
            'body': comment_data.get('body', ''),
            'created_at': comment_data.get('created_at', ''),
        }

    def get_all_issue_types(self, repo_owner, repo_name):
        """Copy from seaqa-indexer/seaqa_indexer/utils/github_issues_api.py
        
        Returns a list of ``{id, name, color}`` dicts. For personal repos
        (no issueTypes) an empty list is returned.
        """
        url = f"{self.base_url}/graphql"
        query = """
        query($owner: String!, $repo: String!) {
          repository(owner: $owner, name: $repo) {
            issueTypes(first: 100) {
              nodes {
                id
                name
                color
              }
            }
          }
        }
        """
        variables = {'owner': repo_owner, 'repo': repo_name}
        response = requests.post(
            url,
            headers=self.headers,
            json={'query': query, 'variables': variables},
            timeout=self.timeout,
        )
        response.raise_for_status()
        result = response.json()
        repository = (result.get('data') or {}).get('repository') or {}
        issue_types_obj = repository.get('issueTypes')
        if not issue_types_obj:
            return []
        return issue_types_obj.get('nodes') or []
