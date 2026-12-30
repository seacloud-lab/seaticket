import { FILTER_TERM_MODIFIER_TYPE, otherDate } from '@/sea-metadata';

const DATE_COLUMN_KEY = 'created_at';
const DATE_OFFSET_MODIFIERS = new Set([
  FILTER_TERM_MODIFIER_TYPE.NUMBER_OF_DAYS_AGO,
  FILTER_TERM_MODIFIER_TYPE.NUMBER_OF_DAYS_FROM_NOW,
  FILTER_TERM_MODIFIER_TYPE.THE_PAST_NUMBERS_OF_DAYS,
  FILTER_TERM_MODIFIER_TYPE.THE_NEXT_NUMBERS_OF_DAYS,
]);

const startOfLocalDay = (date) => {
  const start = new Date(date);
  start.setHours(0, 0, 0, 0);
  return start;
};

const addDays = (date, days) => {
  const result = new Date(date);
  result.setDate(result.getDate() + days);
  return result;
};

const parseExactDate = (term) => {
  const match = typeof term === 'string' && /^(\d{4})-(\d{2})-(\d{2})$/.exec(term);
  if (!match) return null;
  const [, year, month, day] = match.map(Number);
  const date = new Date(0);
  date.setFullYear(year, month - 1, day);
  if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) return null;
  return date;
};

const isValidDayCount = (term) => {
  if (typeof term !== 'number' && (typeof term !== 'string' || !term.trim())) return false;
  const days = Number(term);
  return Number.isSafeInteger(days) && days >= 0;
};

const isApiDate = (date) => {
  const year = date.getUTCFullYear();
  return year >= 1 && year <= 9999;
};

const resolveDateRange = (filter) => {
  const { filter_term_modifier, filter_term } = filter;
  if (DATE_OFFSET_MODIFIERS.has(filter_term_modifier) && !isValidDayCount(filter_term)) return null;
  const value = filter_term_modifier === FILTER_TERM_MODIFIER_TYPE.EXACT_DATE
    ? parseExactDate(filter_term)
    : otherDate(filter_term_modifier, filter_term);
  const { startDate, endDate } = value instanceof Date ? { startDate: value, endDate: value } : (value || {});
  if (!(startDate instanceof Date) || !(endDate instanceof Date)) return null;

  const start = startOfLocalDay(startDate);
  const endExclusive = addDays(startOfLocalDay(endDate), 1);
  if (!isApiDate(start) || !isApiDate(endExclusive) || start >= endExclusive) return null;
  return { start, endExclusive };
};

const normalizeDateFilter = (filter) => {
  const { column_key, filter_predicate } = filter;
  if (filter_predicate === 'is_empty' || filter_predicate === 'is_not_empty') {
    return { column_key, filter_predicate };
  }
  const range = resolveDateRange(filter);
  if (!range) return null;

  const { start, endExclusive } = range;
  switch (filter_predicate) {
    case 'is':
      return { column_key, filter_predicate: 'is_within', filter_term: { start: start.toISOString(), end: endExclusive.toISOString() } };
    case 'is_not':
      return { column_key, filter_predicate: 'is_not_within', filter_term: { start: start.toISOString(), end: endExclusive.toISOString() } };
    case 'is_within':
      return { column_key, filter_predicate: 'is_within', filter_term: { start: start.toISOString(), end: endExclusive.toISOString() } };
    case 'is_before':
      return { column_key, filter_predicate: 'is_before', filter_term: start.toISOString() };
    case 'is_after':
      return { column_key, filter_predicate: 'is_after', filter_term: endExclusive.toISOString() };
    case 'is_on_or_before':
      return { column_key, filter_predicate: 'is_before', filter_term: endExclusive.toISOString() };
    case 'is_on_or_after':
      return { column_key, filter_predicate: 'is_after', filter_term: start.toISOString() };
    default:
      return null;
  }
};

const normalizeFilter = (filter) => {
  if (!filter || typeof filter !== 'object' || !filter.column_key || !filter.filter_predicate) {
    return null;
  }
  if (filter.column_key === DATE_COLUMN_KEY) {
    return normalizeDateFilter(filter);
  }
  const { column_key, filter_predicate, filter_term, filter_term_modifier } = filter;
  const normalized = { column_key, filter_predicate, filter_term };
  if (filter_term_modifier !== undefined) {
    normalized.filter_term_modifier = filter_term_modifier;
  }
  return normalized;
};

const buildKnowledgeGapFilters = (filters) => {
  if (!Array.isArray(filters)) return [];
  return filters.map(normalizeFilter).filter(Boolean);
};

const hasInvalidKnowledgeGapDateFilters = (filters) => (
  Array.isArray(filters) && filters.some(
    filter => filter && filter.column_key === DATE_COLUMN_KEY && !normalizeDateFilter(filter)
  )
);

export {
  buildKnowledgeGapFilters,
  hasInvalidKnowledgeGapDateFilters,
};
