import React, { useCallback, useEffect, useMemo, useRef } from 'react';
import { toaster } from '@/components';
import { gettext, PERMISSION_TYPES } from '@/constants';
import { chatAPI } from '@/portal/api/chat-api';
import { knowledgeBaseAPI } from '@/project/api';
import { useData } from '@/project/hooks';
import SidePanelChat from '@/project/main-panel/ask/side-panel-chat';
import { generatorKnowledgeBaseURL } from '@/project/main-panel/knowledge-base/utils';
import SeaMetadata, { CellType, VIEW_TOOL, EVENT_BUS_TYPE, useMetadataController } from '@/sea-metadata';
import { VIEW_TYPE, STATISTIC_TYPE } from '@/sea-metadata/constants';
import { getRowsByIds } from '@/sea-metadata/utils/row';
import { Utils } from '@/utils/utils';
import {
  PORTAL_CHAT_TABLE_NAME,
  PORTAL_CHAT_STATISTICS_TABLE_NAME,
  PORTAL_CHAT_USER_USAGE_TABLE_NAME,
  PORTAL_CHAT_KNOWLEDGE_GAPS_TABLE_NAME,
} from '../../constants';
import SidePanelKnowledgeGap from './side-panel-knowledge-gap';
import { buildKnowledgeGapFilters, hasInvalidKnowledgeGapDateFilters } from './utils/knowledge-gap-filters';

const KNOWLEDGE_GAPS_VIEW_ID = 'knowledge_gaps';

const KNOWLEDGE_GAP_STATUS_OPTIONS = [
  { id: 'open', name: gettext('Open'), text_color: '#FFF', color: '#1a7f37', border_color: '#1a7f37' },
  { id: 'resolved', name: gettext('Resolved'), text_color: '#FFF', color: '#0969da', border_color: '#0969da' },
  { id: 'dismissed', name: gettext('Dismissed'), text_color: '#FFF', color: '#6e7781', border_color: '#6e7781' },
];

const viewTools = [
  VIEW_TOOL.ROWS_TOOLS, VIEW_TOOL.VIEWS,
  VIEW_TOOL.SEARCH, VIEW_TOOL.FILTERS, VIEW_TOOL.SORTS,
];

const settings = {
  canClearCells: false,
  canPasteCells: false,
  canDragFillCells: false,
  isFilterComputedOnServer: true,
  isSortComputedOnServer: true,
  canManageView: false,
  validateViewFilters: (filters) => hasInvalidKnowledgeGapDateFilters(filters) ? gettext('Invalid filter') : null,
};

const formatTokenCount = (count) => Utils.formatSize({ bytes: count, precision: 0 }).replace('B', '');

const VIEW_SCOPED_KEYS = ['sorts', 'filters', 'filter_conjunction', 'basic_filters'];

const getViewStorageKey = (viewID, key) => {
  if (viewID === KNOWLEDGE_GAPS_VIEW_ID && VIEW_SCOPED_KEYS.includes(key)) return `knowledge_gaps_${key}`;
  if (viewID === 'user_usage' && key === 'sorts') return 'user_usage_sorts';
  return key;
};

const getTableName = (viewID) => {
  if (viewID === 'statistics') return PORTAL_CHAT_STATISTICS_TABLE_NAME;
  if (viewID === 'user_usage') return PORTAL_CHAT_USER_USAGE_TABLE_NAME;
  if (viewID === KNOWLEDGE_GAPS_VIEW_ID) return PORTAL_CHAT_KNOWLEDGE_GAPS_TABLE_NAME;
  return PORTAL_CHAT_TABLE_NAME;
};

const statusMenuOptions = (markAs) => [
  { key: 'dismissed', label: gettext('Mark as dismissed'), callback: () => markAs('dismissed') },
  { key: 'resolved', label: gettext('Mark as resolved'), callback: () => markAs('resolved') },
  { key: 'open', label: gettext('Mark as open'), callback: () => markAs('open') },
];

const bulkStatusOptions = (rows, modifyRows) => {
  if (!rows.length || !rows.every(row => row._panel === 'knowledge_gap')) return [];
  return statusMenuOptions(status => {
    const updates = {};
    const previous = {};
    for (const row of rows) {
      if (row.gap_status === status) continue;
      updates[row._id] = { gap_status: status };
      previous[row._id] = { gap_status: row.gap_status };
    }
    const ids = Object.keys(updates);
    if (ids.length) modifyRows(ids, updates, previous);
  });
};

const createRowsTools = ({ rows, modifyRows }) => {
  const children = bulkStatusOptions(rows, modifyRows);
  return children.length ? [{ key: 'more', children }] : [];
};

const AnalysisSidePanel = ({ row, ...props }) => {
  if (row?._panel === 'knowledge_gap') {
    return <SidePanelKnowledgeGap row={row} {...props} />;
  }
  return <SidePanelChat row={row} {...props} />;
};

const formatComparison = (changePercent) => {
  if (changePercent === null || changePercent === undefined || Number.isNaN(Number(changePercent))) {
    return { value: '--', status: 'neutral' };
  }

  const value = Number(changePercent);
  if (value > 0) {
    return { value: `↑ ${value.toFixed(2)}%`, status: 'increase' };
  }
  if (value < 0) {
    return { value: `↓ ${Math.abs(value).toFixed(2)}%`, status: 'decrease' };
  }
  return { value: '0%', status: 'neutral' };
};

const ChatAnalysis = ({
  projectUuid,
  projectName,
  workspaceID,
  isAdmin: isProjectAdmin,
}) => {
  const controller = useMetadataController();
  const {
    getMetadata, invalidateMetadataReads, modifyLocalRow, modifyLocalRows,
  } = useData();

  const pendingGapIds = useRef(new Set());
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const createKnowledgeRecord = useCallback(async (row) => {
    if (pendingGapIds.current.has(row._id)) return;
    const title = row.normalized_question?.trim() || row.question?.trim();
    if (!title) {
      toaster.danger(gettext('Title is required'));
      return;
    }
    const suggestion = row.gap_suggestion?.trim();
    const content = suggestion
      ? `**${gettext('Knowledge to add')}**\n\n${suggestion}`
      : `${gettext('Please add an answer to the following question.')}\n\n${title}`;

    pendingGapIds.current.add(row._id);
    try {
      const { data } = await knowledgeBaseAPI.createRecord(projectUuid, { title, content });
      const recordUrl = generatorKnowledgeBaseURL({ kb: { _id: data.row._pk }, workspaceID, projectName });
      if (isMountedRef.current) {
        window.location.assign(recordUrl);
      } else {
        toaster.success(
          <>
            {gettext('Knowledge base record created')}
            <a href={recordUrl} className="ml-2">{gettext('View')}</a>
          </>
        );
      }
    } catch (error) {
      toaster.danger(Utils.getErrorMsg(error));
    } finally {
      pendingGapIds.current.delete(row._id);
    }
  }, [projectUuid, workspaceID, projectName]);

  const refreshKnowledgeGaps = useCallback(() => {
    invalidateMetadataReads([PORTAL_CHAT_KNOWLEDGE_GAPS_TABLE_NAME]);
    controller.reload(true, { viewId: KNOWLEDGE_GAPS_VIEW_ID, preserveSearch: true });
  }, [controller, invalidateMetadataReads]);

  const statusChangeNeedsRefresh = useCallback(() => {
    const { storage } = controller;
    const filterLists = ['filters', 'basic_filters'].map(
      key => storage.getItem(getViewStorageKey(KNOWLEDGE_GAPS_VIEW_ID, key))
    );
    if (filterLists.some(filters => Array.isArray(filters)
      && filters.some(filter => filter?.column_key === 'gap_status'))) {
      return true;
    }
    const sorts = storage.getItem(getViewStorageKey(KNOWLEDGE_GAPS_VIEW_ID, 'sorts'));
    return Array.isArray(sorts) && sorts.some(sort => sort?.column_key === 'gap_status');
  }, [controller]);

  const createContextMenuOptions = useCallback(({
    selectedColumn, selectedPosition, rowGetterByIndex, isGroupView, updateRow, rowMetrics, table, modifyRows,
  }) => {
    if (selectedColumn?.key !== 'normalized_question') return [];
    const { rowIdx, groupRowIndex } = selectedPosition;
    const row = rowGetterByIndex({ isGroupView, groupRowIndex, rowIndex: rowIdx });
    if (row?._panel !== 'knowledge_gap') return [];

    const selection = rowMetrics.idSelectedRowMap;
    const selectedIds = Object.keys(selection);
    if (selection[row._id] && selectedIds.length > 1) {
      return bulkStatusOptions(getRowsByIds(table, selectedIds), modifyRows);
    }

    const markAs = (status) => {
      if (row.gap_status === status) return;
      updateRow({
        rowId: row._id,
        rowUpdate: { gap_status: status },
        oldRowData: { gap_status: row.gap_status },
      });
    };
    return [
      { key: 'create_kb_record', label: gettext('Create a knowledge base record'), callback: () => createKnowledgeRecord(row) },
      'Divider',
      ...statusMenuOptions(markAs),
    ];
  }, [createKnowledgeRecord]);

  const viewsData = useMemo(() => ({
    navigation: [
      { _id: 'all_chat', type: 'view' },
      { _id: 'statistics', type: 'view' },
      { _id: 'user_usage', type: 'view' },
      { _id: KNOWLEDGE_GAPS_VIEW_ID, type: 'view' },
    ],
    views: [
      {
        _id: 'all_chat',
        name: gettext('All chat'),
      }, {
        _id: 'statistics',
        name: gettext('Statistics'),
        type: VIEW_TYPE.STATISTIC,
      }, {
        _id: 'user_usage',
        name: gettext('User usage'),
      }, {
        _id: KNOWLEDGE_GAPS_VIEW_ID,
        name: gettext('Knowledge gaps'),
      }
    ]
  }), []);

  const columns = useMemo(() => {
    return [
      {
        name: gettext('Title'),
        key: 'session_name',
        type: CellType.TEXT,
        editable: false,
        is_name_column: true,
        frozen: true,
        click: (row) => {
          controller.events.dispatch(EVENT_BUS_TYPE.EXPAND_ROW, row);
        },
      }, {
        name: gettext('User'),
        key: 'username',
        type: CellType.CREATOR,
      }, {
        name: gettext('Input tokens'),
        key: 'input_tokens',
        type: CellType.NUMBER,
      }, {
        name: gettext('Cached tokens'),
        key: 'cached_tokens',
        type: CellType.NUMBER,
      }, {
        name: gettext('Output tokens'),
        key: 'output_tokens',
        type: CellType.NUMBER,
      }, {
        name: gettext('Credit used'),
        key: 'credit_used',
        type: CellType.NUMBER,
      }, {
        name: gettext('Time'),
        key: 'created_at',
        type: CellType.CTIME,
      },
    ];
  }, [controller]);

  const userUsageColumns = useMemo(() => {
    return [
      {
        name: gettext('User'),
        key: 'username',
        type: CellType.CREATOR,
        editable: false,
        is_name_column: true,
        frozen: true,
      }, {
        name: gettext('Month'),
        key: 'month',
        type: CellType.TEXT,
      }, {
        name: gettext('Sessions'),
        key: 'sessions',
        type: CellType.NUMBER,
      }, {
        name: gettext('Input tokens'),
        key: 'input_tokens',
        type: CellType.NUMBER,
      }, {
        name: gettext('Cached tokens'),
        key: 'cached_tokens',
        type: CellType.NUMBER,
      }, {
        name: gettext('Output tokens'),
        key: 'output_tokens',
        type: CellType.NUMBER,
      }, {
        name: gettext('Credit used'),
        key: 'credit_used',
        type: CellType.NUMBER,
      },
    ];
  }, []);

  const knowledgeGapColumns = useMemo(() => {
    return [
      {
        name: gettext('Question'),
        key: 'normalized_question',
        type: CellType.TEXT,
        editable: false,
        is_name_column: true,
        frozen: true,
        width: 320,
        click: (row) => {
          controller.events.dispatch(EVENT_BUS_TYPE.EXPAND_ROW, row);
        },
      }, {
        name: gettext('Suggested knowledge'),
        key: 'gap_suggestion',
        type: CellType.TEXT,
        editable: false,
        width: 320,
      }, {
        name: gettext('Status'),
        key: 'gap_status',
        type: CellType.SINGLE_SELECT,
        editable: false,
        width: 140,
        data: {
          options: KNOWLEDGE_GAP_STATUS_OPTIONS,
        },
      }, {
        name: gettext('User'),
        key: 'username',
        type: CellType.TEXT,
        editable: false,
        width: 180,
      }, {
        name: gettext('Time'),
        key: 'created_at',
        type: CellType.CTIME,
        editable: false,
        width: 180,
      },
    ];
  }, [controller]);

  const getColumns = useCallback((viewID) => {
    if (viewID === 'user_usage') return userUsageColumns;
    if (viewID === KNOWLEDGE_GAPS_VIEW_ID) return knowledgeGapColumns;
    return columns;
  }, [columns, userUsageColumns, knowledgeGapColumns]);

  const getAnalysisMetadata = useCallback((params) => {
    const { view_id = 'open', start = 0, limit = 1000 } = params;
    const isKnowledgeGaps = view_id === KNOWLEDGE_GAPS_VIEW_ID;
    const { storage } = controller;
    const hasFilters = isKnowledgeGaps && ['filters', 'basic_filters'].some(
      key => (storage.getItem(getViewStorageKey(view_id, key)) || []).length > 0
    );
    // Filtered results, including relative dates, cannot reuse a cache keyed only by view ID.
    const cacheParams = hasFilters ? { ...params, use_cache: false } : params;
    return getMetadata(getTableName(view_id), cacheParams, () => {
      if (view_id === 'all_chat') {
        const sorts = storage.getItem(getViewStorageKey(view_id, 'sorts')) || [];
        return chatAPI.listAdminChatSessions(projectUuid, { start, limit, sorts }).then(res => {
          const sessions = res?.data?.sessions || [];
          const records = sessions.map(session => ({ ...session, _pk: session.id }));
          return {
            data: { records }
          };
        });
      }
      if (view_id === 'user_usage') {
        const sorts = storage.getItem(getViewStorageKey(view_id, 'sorts')) || [];
        return chatAPI.getAdminChatUserUsage(projectUuid, { start, limit, sorts }).then(res => {
          const users = res?.data?.users || [];
          const records = users.map(user => ({ ...user, _pk: `${user.month}-${user.username}` }));
          return {
            data: { records }
          };
        });
      }
      if (isKnowledgeGaps) {
        const sorts = storage.getItem(getViewStorageKey(view_id, 'sorts')) || [];
        const filters = storage.getItem(getViewStorageKey(view_id, 'filters')) || [];
        const filterConjunction = storage.getItem(getViewStorageKey(view_id, 'filter_conjunction')) || 'And';
        return chatAPI.listAdminKnowledgeGaps(projectUuid, {
          start,
          limit,
          sorts,
          filters: buildKnowledgeGapFilters(filters),
          filter_conjunction: filterConjunction,
        }).then(res => {
          const gaps = res?.data?.gaps || [];
          const records = gaps.map(gap => ({
            ...gap,
            _pk: gap.id,
            _panel: 'knowledge_gap',
            gap_reason: gap.evaluation_reason,
          }));
          return {
            data: { records }
          };
        });
      }
      return chatAPI.getAdminChatStatistics(projectUuid).then(res => {
        const {
          daily_session_counts,
          daily_credit_used,
          current = {},
          change_percent: changePercent = {},
        } = res.data;
        const comparisonLabel = gettext('vs. past month');
        return {
          data: {
            records: [
              {
                _pk: 1,
                name: gettext('Users'),
                column_key: 'user',
                summary_type: 'count',
                value: current.users || 0,
                comparison: { ...formatComparison(changePercent.users), label: comparisonLabel },
                type: STATISTIC_TYPE.CARD,
              },
              {
                _pk: 2,
                name: gettext('Input tokens'),
                column_key: 'input_tokens',
                summary_type: 'count',
                value: formatTokenCount(current.input_tokens || 0),
                comparison: { ...formatComparison(changePercent.input_tokens), label: comparisonLabel },
                type: STATISTIC_TYPE.CARD,
              },
              {
                _pk: 3,
                name: gettext('Cached tokens'),
                column_key: 'cached_tokens',
                summary_type: 'count',
                value: formatTokenCount(current.cached_tokens || 0),
                comparison: { ...formatComparison(changePercent.cached_tokens), label: comparisonLabel },
                type: STATISTIC_TYPE.CARD,
              },
              {
                _pk: 4,
                name: gettext('Output tokens'),
                column_key: 'output_tokens',
                summary_type: 'count',
                value: formatTokenCount(current.output_tokens || 0),
                comparison: { ...formatComparison(changePercent.output_tokens), label: comparisonLabel },
                type: STATISTIC_TYPE.CARD,
              },
              {
                _pk: 5,
                name: gettext('Credit used'),
                column_key: 'credit_used',
                summary_type: 'count',
                value: current.credit_used ? current.credit_used.toFixed(0) : current.credit_used ?? 0,
                comparison: { ...formatComparison(changePercent.credit_used), label: comparisonLabel },
                type: STATISTIC_TYPE.CARD,
              },
              {
                _pk: 6,
                name: gettext('Daily conversations in the past month'),
                column_key: 'date',
                summary_type: 'count',
                summary_column_key: 'count',
                value: daily_session_counts || [],
                type: STATISTIC_TYPE.LINE,
              },
              {
                _pk: 7,
                name: gettext('Daily credit used in the past month'),
                column_key: 'date',
                summary_type: 'count',
                summary_column_key: 'credit_used',
                value: daily_credit_used || [],
                type: STATISTIC_TYPE.LINE,
              }
            ],
          },
        };
      });
    }, true).then(res => {
      return {
        data: {
          rows: res?.data.records || [],
          columns: getColumns(view_id),
          ...(isKnowledgeGaps && { has_more: res?.data?.has_more }),
        }
      };
    });
  }, [controller, getColumns, getMetadata, projectUuid]);

  const api = useMemo(() => ({
    getMetadata: getAnalysisMetadata,

    getViews: () => new Promise((resolve, reject) => resolve({ data: viewsData })),

    // view
    getView: (viewID) => {
      return new Promise((resolve, reject) => {
        const view = viewsData.views.find(v => v._id === viewID);
        const isKnowledgeGaps = viewID === KNOWLEDGE_GAPS_VIEW_ID;
        const viewData = {
          ...view,
          sorts: controller.storage.getItem(getViewStorageKey(viewID, 'sorts')) || [],
          filters_enabled: isKnowledgeGaps,
        };
        if (isKnowledgeGaps) {
          viewData.filters = controller.storage.getItem(getViewStorageKey(viewID, 'filters')) || [];
          viewData.filter_conjunction = controller.storage.getItem(getViewStorageKey(viewID, 'filter_conjunction')) || 'And';
          viewData.basic_filters = controller.storage.getItem(getViewStorageKey(viewID, 'basic_filters')) || [];
        }
        resolve({ data: { view: viewData } });
      });
    },

    modifyRow: (rowId, rowUpdate) => {
      const gapStatus = rowUpdate && rowUpdate.gap_status;
      const isValidStatus = KNOWLEDGE_GAP_STATUS_OPTIONS.some(option => option.id === gapStatus);
      if (!isValidStatus) {
        return Promise.reject(new Error('gap_status invalid.'));
      }
      return chatAPI.updateAdminKnowledgeGapStatus(projectUuid, rowId, gapStatus).then(() => {
        if (statusChangeNeedsRefresh()) {
          refreshKnowledgeGaps();
        } else {
          modifyLocalRow(PORTAL_CHAT_KNOWLEDGE_GAPS_TABLE_NAME, rowId, rowUpdate);
        }
        return { data: { row: rowUpdate } };
      });
    },

    modifyRows: async (rowsData) => {
      const statuses = Object.fromEntries(rowsData.map(({ row_id, row }) => [row_id, row.gap_status]));
      const response = await chatAPI.updateAdminKnowledgeGapStatuses(projectUuid, statuses);
      if (statusChangeNeedsRefresh()) {
        refreshKnowledgeGaps();
      } else {
        modifyLocalRows(PORTAL_CHAT_KNOWLEDGE_GAPS_TABLE_NAME, rowsData);
      }
      return response;
    },

    modifyView: (viewID, viewData) => new Promise((resolve, reject) => {
      Object.keys(viewData).forEach(key => {
        const storageKey = getViewStorageKey(viewID, key);
        controller.storage.setItem(storageKey, viewData[key]);
      });
      resolve({ data: { success: true } });
    }),
  }), [
    projectUuid, viewsData, getAnalysisMetadata, refreshKnowledgeGaps, statusChangeNeedsRefresh,
    modifyLocalRow, modifyLocalRows, controller,
  ]);

  const t = useMemo(() => {
    return {
      row: gettext('chat'),
      rows: gettext('chats'),
      Row: gettext('Chat'),
      Rows: gettext('Chats'),
    };
  }, []);

  return (
    <SeaMetadata
      controller={controller}
      storageNamespace="primary"
      className="seaqa-issues-analysis-metadata"
      isShowViewInURL={true}
      api={api}
      t={t}
      fixedColumnCount={1}
      localStorageNamePrefix={`seaqa-${projectUuid}-issues-analysis`}
      permission={PERMISSION_TYPES.READ_WRITE}
      viewTools={viewTools}
      createRowsTools={createRowsTools}
      createContextMenuOptions={createContextMenuOptions}
      settings={settings}
    >
      <AnalysisSidePanel
        projectUuid={projectUuid}
        projectName={projectName}
        workspaceID={workspaceID}
        getMessages={(...params) => chatAPI.getAdminChatMessages(...params)}
      />
    </SeaMetadata>
  );
};

export default ChatAnalysis;
