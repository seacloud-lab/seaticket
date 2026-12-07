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
  const { projectUuid, isOrgStaff } = window.app?.pageOptions || {};

  const onExportKnowledgeToEval = useCallback((singleRecordId = null) => {
    if (isExportingEval || !projectUuid) return;
    const defaultCorpus = window.localStorage.getItem(EVAL_CORPUS_STORAGE_KEY) || 'seafile_v1';
    const corpusId = window.prompt('Target Corpus ID (under corpora/):', defaultCorpus);
    if (!corpusId || !corpusId.trim()) return;
    const cleanCorpus = corpusId.trim();
    window.localStorage.setItem(EVAL_CORPUS_STORAGE_KEY, cleanCorpus);

    const payload = { corpusId: cleanCorpus, sourceType: 'knowledge_base' };
    if (singleRecordId !== null) {
      payload.recordIds = [Number(singleRecordId)];
    } else {
      const limitRaw = window.prompt('Max records to export (1-200):', '20');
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
