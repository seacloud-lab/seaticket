import React, { useCallback, useState } from 'react';
import copy from 'copy-to-clipboard';
import { IconButton, toaster } from '@/components';
import { gettext } from '@/constants';
import { evalExportAPI } from '@/project/api';
import { Utils } from '@/utils/utils';

import './index.css';

const EVAL_CORPUS_STORAGE_KEY = 'seaticket_eval_last_corpus_id';
const EVAL_DATASET_STORAGE_KEY = 'seaticket_eval_last_dataset_id';
const EVAL_CHAT_EXPORT_TYPE_KEY = 'seaticket_eval_last_chat_export_type';

const MessageOperations = ({ getAIReply, projectUuid, sessionId, messageId, dbMessageId, usePublicSourceLinks = false }) => {
  const [isExporting, setIsExporting] = useState(false);
  const isOrgStaff = Boolean(window.app?.pageOptions?.isOrgStaff);
  const evalExportEnabled = Boolean(window.app?.pageOptions?.evalExportEnabled);
  const canExportEval = isOrgStaff && evalExportEnabled && !usePublicSourceLinks && Boolean(projectUuid) && Boolean(sessionId) && sessionId !== 'new';

  const onCopy = useCallback(() => {
    const AIReply = getAIReply();
    copy(AIReply);
    toaster.success(gettext('The content has been copied'));
  }, [getAIReply]);

  const onExportEval = useCallback(() => {
    if (isExporting) return;
    const defaultType = window.localStorage.getItem(EVAL_CHAT_EXPORT_TYPE_KEY) || 'chat';
    const rawType = window.prompt('Export type ("chat" or "retrieval"):', defaultType);
    if (!rawType || !rawType.trim()) return;
    const cleanType = rawType.trim().toLowerCase();
    if (cleanType !== 'chat' && cleanType !== 'retrieval') {
      toaster.danger('Export type must be "chat" or "retrieval".');
      return;
    }

    const defaultCorpus = window.localStorage.getItem(EVAL_CORPUS_STORAGE_KEY) || 'seafile_v1';
    const datasetStorageKey = `${EVAL_DATASET_STORAGE_KEY}_${cleanType}`;
    const defaultDataset = window.localStorage.getItem(datasetStorageKey) || (cleanType === 'chat' ? 'chat_v1' : 'retrieval_v1');
    const corpusId = window.prompt('Target Corpus ID (under corpora/):', defaultCorpus);
    if (!corpusId || !corpusId.trim()) return;
    const datasetId = window.prompt('Target Dataset ID (under datasets/):', defaultDataset);
    if (!datasetId || !datasetId.trim()) return;

    const cleanCorpus = corpusId.trim();
    const cleanDataset = datasetId.trim();
    window.localStorage.setItem(EVAL_CHAT_EXPORT_TYPE_KEY, cleanType);
    window.localStorage.setItem(EVAL_CORPUS_STORAGE_KEY, cleanCorpus);
    window.localStorage.setItem(datasetStorageKey, cleanDataset);

    let aiReply = '';
    try {
      aiReply = getAIReply() || '';
    } catch (e) {
      aiReply = '';
    }

    setIsExporting(true);
    evalExportAPI.exportChatMessage(projectUuid, {
      sessionUuid: sessionId,
      messageId: messageId || '',
      dbMessageId: dbMessageId || null,
      aiReply,
      corpusId: cleanCorpus,
      datasetId: cleanDataset,
      exportType: cleanType,
    }).then((res) => {
      const data = res?.data || {};
      const exported = data.exported_records_count || 0;
      const skipped = data.skipped_existing_count || 0;
      const detail = skipped > 0 ? `${exported} new, ${skipped} skipped` : `${exported} records`;
      toaster.success(`Exported ${data.case_id || 'case'} (${detail})`);
    }).catch((error) => {
      toaster.danger(Utils.getErrorMsg(error));
    }).finally(() => {
      setIsExporting(false);
    });
  }, [isExporting, projectUuid, sessionId, messageId, dbMessageId, getAIReply]);

  return (
    <div className="seaqa-ai-answer-operations">
      <IconButton icon="copy" onClick={onCopy} title={gettext('Copy')} aria-label={gettext('Copy')} size={{ icon: 14 }} />
      {canExportEval && (
        <IconButton
          icon="download"
          onClick={onExportEval}
          disabled={isExporting}
          title="Export to Eval Corpus/Dataset"
          aria-label="Export to Eval Corpus/Dataset"
          size={{ icon: 14 }}
        />
      )}
    </div>
  );
};

export default MessageOperations;
