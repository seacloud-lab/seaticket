import React from 'react';
import { gettext } from '@/constants';
import { CellType } from '@/sea-metadata';
import { EMAIL_COLUMNS, EMAIL_VIEW_DATA } from './constants';
import ProcessingStatusFormatter from './processing-status-formatter';

export const PROCESSING_STATUS_COLUMN_WIDTH = 32;

export const TEAM_EMAIL_COLUMNS = [
  {
    key: 'processing_status',
    name: 'processing_status',
    display_name: gettext('Processing status'),
    type: CellType.SINGLE_SELECT,
    header_icon_only: 'processing-status',
    width: PROCESSING_STATUS_COLUMN_WIDTH,
    is_width_fixed: true,
    frozen: true,
    editable: false,
    data: {
      options: [
        { id: 'unprocessed', name: gettext('Processing'), color: '#6c757d', text_color: '#FFF' },
        { id: 'processed', name: gettext('Processed'), color: '#1a7f37', text_color: '#FFF' },
        { id: 'unavailable', name: gettext('Status temporarily unavailable'), color: '#e9ecef', text_color: '#495057' },
      ],
    },
    formatter: <ProcessingStatusFormatter />,
  },
  ...EMAIL_COLUMNS,
];

export const TEAM_EMAIL_COLUMN_ORDER = Object.fromEntries(TEAM_EMAIL_COLUMNS.map(({ name }, index) => [name, index + 1]));

export const TEAM_EMAIL_VIEW_DATA = {
  ...EMAIL_VIEW_DATA,
  columns_keys: TEAM_EMAIL_COLUMNS.map(column => column.key),
};
