import { getHttpUrl } from '@/utils/validate/url';

export function resolveWidgetImage(src, imageEndpoint, token, pageUrl) {
  const url = getHttpUrl(src, pageUrl);
  const endpoint = getHttpUrl(imageEndpoint, pageUrl);
  if (!url) return undefined;
  if (!token || endpoint?.origin !== new URL(pageUrl).origin ||
      url.origin !== endpoint.origin || url.pathname !== endpoint.pathname || !url.searchParams.get('token')) {
    return url.href;
  }

  return async signal => {
    const response = await fetch(url.href, {
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
      signal,
      headers: { Authorization: `Widget ${token}` },
    });
    return response.ok ? response.blob() : null;
  };
}
