import React, { useCallback, useState } from 'react';
import { Button } from 'reactstrap';
import { Icon, IconButton, toaster } from '@/components';
import { gettext, PERMISSION_TYPES } from '@/constants';
import { evalExportAPI } from '@/project/api';
import { RefreshBtn } from '@/project/components';
import { BAR_TYPE } from '@/project/constants';
import { EVENT_BUS_TYPE } from '@/project/constants/event-bus-type';
import { getRowById } from '@/sea-metadata/utils/row';
import eventBus from '@/utils/event-bus';
import { Utils } from '@/utils/utils';
import TopBar from '../../../top-bar';
import { TICKET_CHILDREN_PAGE_SLUG_ID, TICKET_PAGE_SLUG_ID } from '../../constants';
import { useTicketsPage, useMetadata } from '../../hooks';

import './index.css';

const EVAL_CORPUS_STORAGE_KEY = 'seaticket_eval_last_corpus_id';

const TicketTopBar = ({ title, type, permission, toggleBar }) => {
  const { pageSlugId, togglePageSlugId, onRefresh, childrenPageSlugId } = useTicketsPage();
  const { typesData, substatesData } = useMetadata();
  const [isExportingEval, setIsExportingEval] = useState(false);
  const { projectUuid, isOrgStaff: rawIsOrgStaff, evalExportEnabled } = window.app?.pageOptions || {};
  const isOrgStaff = Boolean(rawIsOrgStaff && evalExportEnabled);

  const onExportTicketsToEval = useCallback((singleTicketId = null) => {
    if (isExportingEval || !projectUuid) return;
    const defaultCorpus = window.localStorage.getItem(EVAL_CORPUS_STORAGE_KEY) || 'seafile_v1';
    const corpusId = window.prompt('Target Corpus ID (under corpora/):', defaultCorpus);
    if (!corpusId || !corpusId.trim()) return;
    const cleanCorpus = corpusId.trim();
    window.localStorage.setItem(EVAL_CORPUS_STORAGE_KEY, cleanCorpus);

    const payload = { corpusId: cleanCorpus, sourceType: 'ticket' };
    let targetLimit = null;
    if (singleTicketId !== null) {
      payload.recordIds = [Number(singleTicketId)];
    } else {
      const limitRaw = window.prompt('Max tickets to export (positive integer):', '20');
      if (limitRaw === null) return;
      const trimmedLimit = limitRaw.trim();
      const parsedLimit = /^\d+$/.test(trimmedLimit) ? parseInt(trimmedLimit, 10) : NaN;
      if (!Number.isInteger(parsedLimit) || parsedLimit < 1) {
        toaster.danger('Max tickets must be a positive integer.');
        return;
      }
      targetLimit = parsedLimit;
    }

    setIsExportingEval(true);
    const runExport = (remaining, cursorPk = null, totalExported = 0, totalSkipped = 0) => {
      const batchPayload = singleTicketId !== null
        ? { ...payload, cursorPk }
        : { ...payload, limit: Math.min(remaining, 200), cursorPk };
      return evalExportAPI.exportRecords(projectUuid, batchPayload).then((res) => {
        const data = res?.data || {};
        const count = data.exported_records_count || 0;
        const skipped = data.skipped_existing_count || 0;
        const nextExported = totalExported + count;
        const nextSkipped = totalSkipped + skipped;
        const nextRemaining = targetLimit !== null ? remaining - count : 0;

        if (nextRemaining > 0 && data.has_more && data.next_cursor_pk) {
          if (!data.scan_limit_reached || window.confirm('Reached 2000-record scan limit and older records remain. Continue scanning older records?')) {
            return runExport(nextRemaining, data.next_cursor_pk, nextExported, nextSkipped);
          }
        }
        const detail = nextSkipped > 0 ? `${nextExported} new (${nextSkipped} already existed)` : `${nextExported} records`;
        toaster.success(`Exported ${detail} to corpus ${cleanCorpus}`);
      });
    };
    runExport(targetLimit || 1).catch((error) => {
      toaster.danger(Utils.getErrorMsg(error));
    }).finally(() => {
      setIsExportingEval(false);
    });
  }, [isExportingEval, projectUuid]);

  const renderLeftChildren = useCallback(() => {
    if (type === BAR_TYPE.NEW_TICKET) return <div className="text-truncate" title={title}>{title}</div>;
    if (pageSlugId === TICKET_PAGE_SLUG_ID.ALL) {
      return (
        <>
          <div className="text-truncate" title={title}>{title}</div>
          <RefreshBtn onClick={onRefresh} />
        </>
      );
    }

    const toggleBtn = (
      <IconButton
        icon="arrow-down"
        className="rotate-icon-90 seaqa-project-toggle-tickets-btn"
        title={gettext('Back to All tickets')}
        aria-label={gettext('Back to All tickets')}
        onClick={() => type === BAR_TYPE.TICKET
          ? toggleBar([BAR_TYPE.TICKET])
          : togglePageSlugId(TICKET_PAGE_SLUG_ID.ALL)
        }
      />
    );
    if (pageSlugId === TICKET_PAGE_SLUG_ID.TYPES) {
      if (childrenPageSlugId === TICKET_CHILDREN_PAGE_SLUG_ID.ALL) {
        return (<span className="text-truncate" title={gettext('Types')}>{gettext('Types')}</span>);
      }
      const type = getRowById(typesData, childrenPageSlugId);
      const customTitle = gettext('Types') + ' / ' + (type?.name || '');
      return (
        <>
          <IconButton
            icon="arrow-down"
            className="rotate-icon-90 seaqa-project-toggle-tickets-btn"
            onClick={() => togglePageSlugId(pageSlugId, TICKET_CHILDREN_PAGE_SLUG_ID.ALL)}
          />
          <span className="text-truncate" title={customTitle}>{customTitle}</span>
        </>
      );
    }
    if (pageSlugId === TICKET_PAGE_SLUG_ID.NEW) {
      return (
        <>
          {toggleBtn}
          <span className="text-truncate" title={gettext('New ticket')}>{gettext('New ticket')}</span>
        </>
      );
    }
    if (pageSlugId === TICKET_PAGE_SLUG_ID.SUBSTATES) {
      if (childrenPageSlugId === TICKET_CHILDREN_PAGE_SLUG_ID.ALL) {
        return (<span className="text-truncate" title={gettext('Substates')}>{gettext('Substates')}</span>);
      }
      const substate = getRowById(substatesData, childrenPageSlugId);
      const customTitle = gettext('Substates') + ' / ' + (substate?.name || '');
      return (
        <>
          <IconButton
            icon="arrow-down"
            className="rotate-icon-90 seaqa-project-toggle-tickets-btn"
            onClick={() => togglePageSlugId(pageSlugId, TICKET_CHILDREN_PAGE_SLUG_ID.ALL)}
          />
          <span className="text-truncate" title={customTitle}>{customTitle}</span>
        </>
      );
    }
    const ticketTitle = gettext('Tickets') + ' / #' + pageSlugId;
    return (
      <>
        {toggleBtn}
        <span className="text-truncate" title={ticketTitle}>{ticketTitle}</span>
      </>
    );
  }, [pageSlugId, childrenPageSlugId, type, title, typesData, substatesData, toggleBar, togglePageSlugId, onRefresh]);

  const renderRightChildren = useCallback(() => {
    const isRW = permission === PERMISSION_TYPES.READ_WRITE;
    if (pageSlugId === TICKET_PAGE_SLUG_ID.TYPES && childrenPageSlugId === TICKET_CHILDREN_PAGE_SLUG_ID.ALL) {
      if (!isRW) return null;
      return (
        <Button color="primary" size="xs" onClick={() => eventBus.dispatch(EVENT_BUS_TYPE.NEW_TYPE)}>
          <Icon symbol="plus" aria-hidden="true" />
          {gettext('New type')}
        </Button>
      );
    }
    if (pageSlugId === TICKET_PAGE_SLUG_ID.SUBSTATES && childrenPageSlugId === TICKET_CHILDREN_PAGE_SLUG_ID.ALL) {
      if (!isRW) return null;
      return (
        <Button color="primary" size="xs" onClick={() => eventBus.dispatch(EVENT_BUS_TYPE.NEW_SUBSTATE)}>
          <Icon symbol="plus" aria-hidden="true" />
          {gettext('New substate')}
        </Button>
      );
    }
    if (
      pageSlugId === TICKET_PAGE_SLUG_ID.TYPES ||
      pageSlugId === TICKET_PAGE_SLUG_ID.SUBSTATES ||
      pageSlugId === TICKET_PAGE_SLUG_ID.NEW
    ) return null;

    if (type === BAR_TYPE.MY_TICKET || type === BAR_TYPE.MY_CREATED_TICKET) return null;
    if (type === BAR_TYPE.NEW_TICKET) return null;
    if (type === BAR_TYPE.TRASH) return null;

    const singleTicketId = pageSlugId !== TICKET_PAGE_SLUG_ID.ALL ? pageSlugId : null;
    return (
      <>
        {isOrgStaff && (
          <Button
            color="secondary"
            size="xs"
            className="mr-2"
            disabled={isExportingEval}
            onClick={() => onExportTicketsToEval(singleTicketId)}
          >
            {isExportingEval ? 'Exporting...' : 'Export to Eval'}
          </Button>
        )}
        <Button color="primary" size="xs" onClick={() => togglePageSlugId(TICKET_PAGE_SLUG_ID.NEW)}>
          <Icon symbol="all-tickets" aria-hidden="true" />
          {gettext('New ticket')}
        </Button>
      </>
    );
  }, [type, permission, pageSlugId, childrenPageSlugId, togglePageSlugId, isOrgStaff, isExportingEval, onExportTicketsToEval]);

  return (
    <TopBar>
      {renderLeftChildren()}
      {renderRightChildren()}
    </TopBar>
  );
};

export default TicketTopBar;
