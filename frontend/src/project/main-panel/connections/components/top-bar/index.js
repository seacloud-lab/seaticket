import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button } from 'reactstrap';
import { Icon, IconButton, toaster, CenteredLoading } from '@/components';
import { gettext } from '@/constants';
import { AddButton, RefreshBtn } from '@/project/components';
import { EVENT_BUS_TYPE } from '@/project/constants';
import { useMetadataController } from '@/sea-metadata';
import { EVENT_BUS_TYPE as SEA_METADATA_EVENT_BUS_TYPE } from '@/sea-metadata/constants';
import dayjs from '@/utils/dayjs';
import eventBus from '@/utils/event-bus';
import { Utils } from '@/utils/utils';
import { connectionsAPI, evalExportAPI } from '../../../../api';
import { BAR_TYPE } from '../../../../constants';
import BasicTopBar from '../../../top-bar';
import { CONNECTION_PAGE_SLUG_ID, CONNECTION_SYNC_STATUS } from '../../constants';
import { useConnectionsPage, useConnections } from '../../hooks';
import { initConnectionStatus, isConnectionRecordsView } from '../../utils';

import './index.css';

const { projectUuid, isProjectAdmin, isOrgStaff, evalExportEnabled } = window.app.pageOptions;

const EVAL_CORPUS_STORAGE_KEY = 'seaticket_eval_last_corpus_id';
const SUPPORTED_EVAL_CONNECTION_TYPES = new Set([
  'site',
  'github_issue',
  'discourse_forum',
  'seafile',
  'email',
  'general_task',
]);

const TopBar = ({ title, modifyLocalBar }) => {
  const controller = useMetadataController();
  const { pageSlugId, childrenPageSlugId, togglePageSlugId, toggleChildrenPageSlugId, onRefresh } = useConnectionsPage();
  const { modifyLocalConnectionsSyncStatus, connections } = useConnections();
  const timer = useRef(null);
  const [isSyncing, setIsSyncing] = useState(false);
  const [exportingConnIds, setExportingConnIds] = useState({});

  const onExportConnectionToEval = useCallback((connectionID) => {
    if (exportingConnIds[connectionID]) return;
    const defaultCorpus = window.localStorage.getItem(EVAL_CORPUS_STORAGE_KEY) || 'seafile_v1';
    const corpusId = window.prompt('Target Corpus ID (under corpora/):', defaultCorpus);
    if (!corpusId || !corpusId.trim()) return;
    const limitRaw = window.prompt('Max records to export (positive integer):', '20');
    if (limitRaw === null) return;
    const trimmedLimit = limitRaw.trim();
    const targetLimit = /^\d+$/.test(trimmedLimit) ? parseInt(trimmedLimit, 10) : NaN;
    if (!Number.isInteger(targetLimit) || targetLimit < 1) {
      toaster.danger('Max records must be a positive integer.');
      return;
    }
    const cleanCorpus = corpusId.trim();
    window.localStorage.setItem(EVAL_CORPUS_STORAGE_KEY, cleanCorpus);

    setExportingConnIds((prev) => ({ ...prev, [connectionID]: true }));
    const runExport = (remaining, cursorPk = null, totalExported = 0, totalSkipped = 0) => {
      return evalExportAPI.exportRecords(projectUuid, {
        corpusId: cleanCorpus,
        connectionId: connectionID,
        limit: Math.min(remaining, 200),
        cursorPk,
      }).then((res) => {
        const data = res?.data || {};
        const count = data.exported_records_count || 0;
        const skipped = data.skipped_existing_count || 0;
        const nextExported = totalExported + count;
        const nextSkipped = totalSkipped + skipped;
        const nextRemaining = remaining - count;

        if (nextRemaining > 0 && data.has_more && data.next_cursor_pk) {
          if (!data.scan_limit_reached || window.confirm('Reached 2000-record scan limit and older records remain. Continue scanning older records?')) {
            return runExport(nextRemaining, data.next_cursor_pk, nextExported, nextSkipped);
          }
        }
        const detail = nextSkipped > 0 ? `${nextExported} new (${nextSkipped} already existed)` : `${nextExported} records`;
        toaster.success(`Exported ${detail} to corpus ${cleanCorpus}`);
      });
    };
    runExport(targetLimit).catch((error) => {
      toaster.danger(Utils.getErrorMsg(error));
    }).finally(() => {
      setExportingConnIds((prev) => {
        const next = { ...prev };
        delete next[connectionID];
        return next;
      });
    });
  }, [exportingConnIds]);

  const connectionName = useMemo(() => {
    const connection = connections.find(c => c.id === pageSlugId);
    return connection?.name || '';
  }, [connections, pageSlugId]);

  const handleNewConnection = useCallback(() => {
    eventBus.dispatch(EVENT_BUS_TYPE.NEW_CONNECTION);
  }, []);

  const handleReturnConnectionsHome = useCallback(() => {
    togglePageSlugId(CONNECTION_PAGE_SLUG_ID.ALL);
    modifyLocalBar([BAR_TYPE.CONNECTION]);
  }, [togglePageSlugId, modifyLocalBar]);

  const renderLeftChildren = useCallback(() => {
    if (pageSlugId === CONNECTION_PAGE_SLUG_ID.ALL) {
      return (
        <div className="w-100 text-truncate">{title}</div>
      );
    }
    let connectionTitle = gettext('Connections') + ' / ' + connectionName;
    if (childrenPageSlugId) {
      connectionTitle = connectionTitle + ' / #' + childrenPageSlugId;
      return (
        <>
          <IconButton
            icon="arrow-down"
            className="rotate-icon-90 seaqa-project-toggle-connections-btn"
            onClick={() => toggleChildrenPageSlugId('')}
          />
          <span className="text-truncate" title={connectionTitle}>{connectionTitle}</span>
        </>
      );
    }
    return (
      <>
        <IconButton
          icon="arrow-down"
          className="rotate-icon-90 seaqa-project-toggle-connections-btn"
          onClick={handleReturnConnectionsHome}
        />
        <span className="text-truncate" title={connectionTitle}>{connectionTitle}</span>
        <RefreshBtn onClick={onRefresh} />
      </>
    );
  }, [pageSlugId, childrenPageSlugId, title, connectionName, handleReturnConnectionsHome, toggleChildrenPageSlugId, onRefresh]);

  const onManualSync = useCallback((connectionID) => {
    connectionsAPI.triggerSync(projectUuid, connectionID).then(() => {
      setIsSyncing(true);
      const onQueryConnectionStatus = (connectionID) => {
        timer.current = setTimeout(() => {
          connectionsAPI.queryConnectionsStatus(projectUuid, [connectionID]).then((res) => {
            const { status } = res.data[connectionID];
            const { last_sync_status, last_sync_count } = initConnectionStatus(status);
            let callback = null;
            if (last_sync_status === CONNECTION_SYNC_STATUS.COMPLETED && last_sync_count > 0) {
              callback = () => {
                const eventBus = controller.events;
                eventBus.dispatch(SEA_METADATA_EVENT_BUS_TYPE.RELOAD_DATA, false);
              };
            }
            modifyLocalConnectionsSyncStatus(res.data, callback);
            if (last_sync_status === CONNECTION_SYNC_STATUS.COMPLETED) {
              clearTimeout(timer.current);
              timer.current = null;
              if (last_sync_count > 0) {
                const msg = gettext('%s records synced').replace('%s', last_sync_count);
                toaster.success(msg);
              } else {
                toaster.success(gettext('No new records'));
              }
              setIsSyncing(false);
            } else if (last_sync_status === CONNECTION_SYNC_STATUS.FAILED) {
              clearTimeout(timer.current);
              timer.current = null;
              toaster.danger(gettext('Sync failed'));
              setIsSyncing(false);
            } else {
              onQueryConnectionStatus(connectionID);
            }
          }).catch((error) => {
            setIsSyncing(false);
            const errorMessage = Utils.getErrorMsg(error);
            toaster.danger(errorMessage);
            modifyLocalConnectionsSyncStatus({
              [connectionID]: { status: { last_sync_status: CONNECTION_SYNC_STATUS.FAILED }, last_sync_time: null }
            });
          });
        }, 3000);
      };
      modifyLocalConnectionsSyncStatus({
        [connectionID]: { status: { last_sync_status: CONNECTION_SYNC_STATUS.PENDING }, last_sync_time: Date.now() }
      });
      onQueryConnectionStatus(connectionID);
    }).catch((error) => {
      const errorMessage = Utils.getErrorMsg(error);
      let error_msg = '';
      if (errorMessage.message_type === 'Manual sync too frequent') {
        const next_time = errorMessage.next_time ? dayjs(errorMessage.next_time).format('YYYY-MM-DD HH:mm:ss') : '--';
        error_msg = errorMessage.message_type + '. Next time:' + next_time;
      } else {
        error_msg = errorMessage;
      }
      setIsSyncing(false);
      toaster.danger(error_msg);
    });
  }, [modifyLocalConnectionsSyncStatus, controller]);

  const renderRightChildren = useCallback(() => {
    if (pageSlugId === CONNECTION_PAGE_SLUG_ID.ALL) {
      if (!isProjectAdmin) return null;
      return (
        <Button color="primary" size="xs" onClick={handleNewConnection}>
          <Icon symbol="connection" aria-hidden="true" />
          {gettext('New connection')}
        </Button>
      );
    }
    if (isConnectionRecordsView(pageSlugId) && childrenPageSlugId) return null;
    const isCurrentExporting = Boolean(exportingConnIds[pageSlugId]);
    const currentConn = (connections || []).find((c) => String(c.id) === String(pageSlugId));
    const canExportEval = isOrgStaff && evalExportEnabled && Boolean(currentConn && SUPPORTED_EVAL_CONNECTION_TYPES.has(currentConn.type));
    return (
      <>
        {canExportEval && (
          <Button
            color="secondary"
            size="xs"
            className="mr-2"
            disabled={isCurrentExporting}
            onClick={() => onExportConnectionToEval(pageSlugId)}
          >
            {isCurrentExporting ? 'Exporting...' : 'Export to Eval'}
          </Button>
        )}
        {isSyncing ?
          <Button className='seaqa-project-syncing-connections-btn' disabled={true} color="primary">
            <CenteredLoading className='mr-2' />
            <span className="flex-shrink-0">{gettext('Syncing')}</span>
          </Button>
          : <AddButton onClick={() => onManualSync(pageSlugId)} text={gettext('Sync now')} icon="sync" />}
      </>
    );
  }, [pageSlugId, childrenPageSlugId, isSyncing, exportingConnIds, connections, handleNewConnection, onManualSync, onExportConnectionToEval]);

  useEffect(() => {
    return () => {
      timer.current && clearTimeout(timer.current);
      timer.current = null;
    };
  }, []);

  useEffect(() => {
    timer.current && clearTimeout(timer.current);
    timer.current = null;
    setIsSyncing(false);
  }, [pageSlugId]);

  return (
    <BasicTopBar>
      {renderLeftChildren()}
      {renderRightChildren()}
    </BasicTopBar>
  );
};

export default TopBar;
