import { PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH } from '@/constants/portal-external-link';

const SCHEME_REGEX = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;

export const getPortalExternalLinkUrlLength = (value) => {
  return typeof value === 'string' ? Array.from(value).length : 0;
};

export const normalizePortalExternalLinkUrl = (url) => {
  if (typeof url !== 'string') return '';
  let normalizedUrl = url.trim();
  if (!normalizedUrl) return '';
  if (normalizedUrl.startsWith('/') && !normalizedUrl.startsWith('//')) return '';
  if (normalizedUrl.startsWith('//')) {
    normalizedUrl = `https:${normalizedUrl}`;
  } else if (!SCHEME_REGEX.test(normalizedUrl)) {
    normalizedUrl = `https://${normalizedUrl}`;
  }
  if (getPortalExternalLinkUrlLength(normalizedUrl) > PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH) return '';
  if (/\s/.test(normalizedUrl)) return '';
  try {
    const parsedUrl = new URL(normalizedUrl);
    if (!['http:', 'https:'].includes(parsedUrl.protocol) || !parsedUrl.hostname) return '';
    return normalizedUrl;
  } catch (error) {
    return '';
  }
};
