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
  const { projectUuid, isOrgStaff } = window.app?.pageOptions || {};

  const onExportTicketsToEval = useCallback((singleTicketId = null) => {
    if (isExportingEval || !projectUuid) return;
    const defaultCorpus = window.localStorage.getItem(EVAL_CORPUS_STORAGE_KEY) || 'seafile_v1';
    const corpusId = window.prompt('Target Corpus ID (under corpora/):', defaultCorpus);
    if (!corpusId || !corpusId.trim()) return;
    const cleanCorpus = corpusId.trim();
    window.localStorage.setItem(EVAL_CORPUS_STORAGE_KEY, cleanCorpus);

    const payload = { corpusId: cleanCorpus, sourceType: 'ticket' };
    if (singleTicketId !== null) {
      payload.recordIds = [Number(singleTicketId)];
    } else {
      const limitRaw = window.prompt('Max tickets to export (1-200):', '20');
      payload.limit = parseInt(limitRaw || '20', 10) || 20;
    }

    setIsExportingEval(true);
    const runExport = (cursorPk = null) => {
      return evalExportAPI.exportRecords(projectUuid, { ...payload, cursorPk }).then((res) => {
        const data = res?.data || {};
        const count = data.exported_records_count || 0;
        const skipped = data.skipped_existing_count || 0;
        const detail = skipped > 0 ? `${count} new (${skipped} already existed)` : `${count} records`;
        toaster.success(`Exported ${detail} to corpus ${cleanCorpus}`);
        if (data.scan_limit_reached && data.next_cursor_pk) {
          if (window.confirm('Reached 2000-record scan limit and older records remain. Continue scanning older records?')) {
            return runExport(data.next_cursor_pk);
          }
        }
      });
    };
    runExport().catch((error) => {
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
