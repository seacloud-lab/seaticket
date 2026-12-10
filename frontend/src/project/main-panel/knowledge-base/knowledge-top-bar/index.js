import React, { useCallback, useState } from 'react';
import { Button } from 'reactstrap';
import { Icon, IconButton, SecondaryBtn, toaster } from '@/components';
import { gettext, PERMISSION_TYPES } from '@/constants';
import { evalExportAPI } from '@/project/api';
import { RefreshBtn } from '@/project/components';
import { Utils } from '@/utils/utils';
import TopBar from '../../top-bar';
import { KNOWLEDGE_PAGE_SLUG_ID } from '../constants';
import { useKnowledgePage } from '../hooks/knowledge-page';

import './index.css';

const EVAL_CORPUS_STORAGE_KEY = 'seaticket_eval_last_corpus_id';

const KnowledgeTopBar = ({ title, permission }) => {
  const { pageSlugId, isKBRecordPreview, toggleKBRecordPreview, togglePageSlugId, onRefresh } = useKnowledgePage();
  const [isExportingEval, setIsExportingEval] = useState(false);
  const { projectUuid, isOrgStaff: rawIsOrgStaff, evalExportEnabled } = window.app?.pageOptions || {};
  const isOrgStaff = Boolean(rawIsOrgStaff && evalExportEnabled);

  const onExportKnowledgeToEval = useCallback((singleRecordId = null) => {
    if (isExportingEval || !projectUuid) return;
    const defaultCorpus = window.localStorage.getItem(EVAL_CORPUS_STORAGE_KEY) || 'seafile_v1';
    const corpusId = window.prompt('Target Corpus ID (under corpora/):', defaultCorpus);
    if (!corpusId || !corpusId.trim()) return;
    const cleanCorpus = corpusId.trim();
    window.localStorage.setItem(EVAL_CORPUS_STORAGE_KEY, cleanCorpus);

    const payload = { corpusId: cleanCorpus, sourceType: 'knowledge_base' };
    let targetLimit = null;
    if (singleRecordId !== null) {
      payload.recordIds = [Number(singleRecordId)];
    } else {
      const limitRaw = window.prompt('Max records to export (positive integer):', '20');
      if (limitRaw === null) return;
      const trimmedLimit = limitRaw.trim();
      const parsedLimit = /^\d+$/.test(trimmedLimit) ? parseInt(trimmedLimit, 10) : NaN;
      if (!Number.isInteger(parsedLimit) || parsedLimit < 1) {
        toaster.danger('Max records must be a positive integer.');
        return;
      }
      targetLimit = parsedLimit;
    }

    setIsExportingEval(true);
    const runExport = (remaining, cursorPk = null, totalExported = 0, totalSkipped = 0) => {
      const batchPayload = singleRecordId !== null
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
    if (pageSlugId === KNOWLEDGE_PAGE_SLUG_ID.ALL) {
      return (
        <>
          <div className="text-truncate">{title}</div>
          <RefreshBtn onClick={onRefresh} />
        </>
      );
    }

    if (pageSlugId === KNOWLEDGE_PAGE_SLUG_ID.NEW) {
      return (
        <>
          <IconButton
            icon="arrow-down"
            className="rotate-icon-90 seaqa-project-toggle-knowledge-btn"
            onClick={() => togglePageSlugId(KNOWLEDGE_PAGE_SLUG_ID.ALL)}
          />
          <span className="text-truncate" title={gettext('New record')}>{gettext('New record')}</span>
        </>
      );
    }

    if (pageSlugId === KNOWLEDGE_PAGE_SLUG_ID.TRASH) {
      return (
        <>
          <IconButton
            icon="arrow-down"
            className="rotate-icon-90 seaqa-project-toggle-knowledge-btn"
            onClick={() => togglePageSlugId(KNOWLEDGE_PAGE_SLUG_ID.ALL)}
          />
          <span className="text-truncate" title={gettext('Deleted records')}>{gettext('Deleted records')}</span>
          <RefreshBtn onClick={onRefresh} />
        </>
      );
    }

    const editTitle = gettext('Knowledge') + ' / #' + pageSlugId;
    return (
      <>
        <IconButton
          icon="arrow-down"
          className="rotate-icon-90 seaqa-project-toggle-knowledge-btn"
          onClick={() => isKBRecordPreview ? togglePageSlugId(KNOWLEDGE_PAGE_SLUG_ID.ALL) : toggleKBRecordPreview(true)}
        />
        <span className="text-truncate" title={editTitle}>{editTitle}</span>
      </>
    );
  }, [pageSlugId, title, togglePageSlugId, isKBRecordPreview, toggleKBRecordPreview, onRefresh]);

  const renderRightChildren = useCallback(() => {
    if (pageSlugId === KNOWLEDGE_PAGE_SLUG_ID.ALL) {
      return (
        <>
          {isOrgStaff && (
            <Button
              color="secondary"
              size="xs"
              className="mr-2"
              disabled={isExportingEval}
              onClick={() => onExportKnowledgeToEval(null)}
            >
              {isExportingEval ? 'Exporting...' : 'Export to Eval'}
            </Button>
          )}
          <Button color="primary" size="xs" onClick={() => togglePageSlugId(KNOWLEDGE_PAGE_SLUG_ID.NEW)}>
            <Icon symbol="knowledge-base" aria-hidden="true" />
            {gettext('New record')}
          </Button>
        </>
      );
    }

    if (pageSlugId === KNOWLEDGE_PAGE_SLUG_ID.NEW || pageSlugId === KNOWLEDGE_PAGE_SLUG_ID.TRASH) {
      return null;
    }

    const showEdit = permission === PERMISSION_TYPES.READ_WRITE && isKBRecordPreview;
    if (!showEdit && !isOrgStaff) return null;

    return (
      <>
        {isOrgStaff && (
          <Button
            color="secondary"
            size="xs"
            className={showEdit ? 'mr-2' : ''}
            disabled={isExportingEval}
            onClick={() => onExportKnowledgeToEval(pageSlugId)}
          >
            {isExportingEval ? 'Exporting...' : 'Export to Eval'}
          </Button>
        )}
        {showEdit && (
          <SecondaryBtn
            icon="revise"
            isSmall={true}
            text={gettext('Edit')}
            onClick={() => toggleKBRecordPreview(false)}
          />
        )}
      </>
    );
  }, [pageSlugId, togglePageSlugId, permission, isKBRecordPreview, toggleKBRecordPreview, isOrgStaff, isExportingEval, onExportKnowledgeToEval]);

  return (
    <TopBar>
      {renderLeftChildren()}
      {renderRightChildren()}
    </TopBar>
  );
};

export default KnowledgeTopBar;
