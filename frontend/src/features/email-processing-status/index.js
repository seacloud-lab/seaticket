import React from 'react';
import { gettext } from '@/constants';
import { CellType } from '@/sea-metadata';
import ProcessingStatusFormatter from './components/processing-status-formatter';

export const PROCESSING_STATUS_COLUMN_WIDTH = 32;

export const EMAIL_PROCESSING_STATUS_COLUMN = {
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
};

export const INTERNAL_EMAIL_PROCESSING_STATUS_COLUMN = {
  ...EMAIL_PROCESSING_STATUS_COLUMN,
  formatter: <ProcessingStatusFormatter isInternal />,
};
