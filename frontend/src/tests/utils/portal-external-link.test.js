import { PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH } from '../../constants/portal-external-link';
import { normalizePortalExternalLinkUrl } from '../../utils/portal-external-link';

describe('normalizePortalExternalLinkUrl', () => {
  test('accepts http and https URLs and trims whitespace', () => {
    expect(normalizePortalExternalLinkUrl(' https://example.com/help ')).toBe('https://example.com/help');
    expect(normalizePortalExternalLinkUrl('http://example.com')).toBe('http://example.com');
  });

  test('adds https when the scheme is omitted', () => {
    expect(normalizePortalExternalLinkUrl('example.com')).toBe('https://example.com');
    expect(normalizePortalExternalLinkUrl('www.example.com/help')).toBe('https://www.example.com/help');
    expect(normalizePortalExternalLinkUrl('//example.com')).toBe('https://example.com');
  });

  test('rejects unsupported schemes and relative paths', () => {
    expect(normalizePortalExternalLinkUrl(['javascript', 'alert(1)'].join(':'))).toBe('');
    expect(normalizePortalExternalLinkUrl('ftp://example.com')).toBe('');
    expect(normalizePortalExternalLinkUrl('/relative')).toBe('');
    expect(normalizePortalExternalLinkUrl('https://')).toBe('');
  });

  test('rejects empty, whitespace, non-string, and overlong URLs', () => {
    expect(normalizePortalExternalLinkUrl('')).toBe('');
    expect(normalizePortalExternalLinkUrl('   ')).toBe('');
    expect(normalizePortalExternalLinkUrl('https://example.com/a b')).toBe('');
    expect(normalizePortalExternalLinkUrl(null)).toBe('');
    expect(normalizePortalExternalLinkUrl('https://example.com/' + 'a'.repeat(PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH))).toBe('');
  });
});
