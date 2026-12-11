import { EMAIL_PROCESSING_STATUS_COLUMN } from '@/features/email-processing-status';
import { EMAIL_COLUMNS, EMAIL_VIEW_DATA } from './constants';

export const TEAM_EMAIL_COLUMNS = [EMAIL_PROCESSING_STATUS_COLUMN, ...EMAIL_COLUMNS];

export const TEAM_EMAIL_COLUMN_ORDER = Object.fromEntries(TEAM_EMAIL_COLUMNS.map(({ name }, index) => [name, index + 1]));

export const TEAM_EMAIL_VIEW_DATA = {
  ...EMAIL_VIEW_DATA,
  columns_keys: TEAM_EMAIL_COLUMNS.map(column => column.key),
};
