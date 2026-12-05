import axios from 'axios';
import Cookies from 'js-cookie';
import { siteRoot } from '../../constants';

class EvalExportAPI {
  initForUsage({ siteRoot, xcsrfHeaders }) {
    if (siteRoot && siteRoot.charAt(siteRoot.length - 1) === '/') {
      this.server = siteRoot.substring(0, siteRoot.length - 1);
    } else {
      this.server = siteRoot;
    }
    this.req = axios.create({
      headers: {
        'X-CSRFToken': xcsrfHeaders,
      },
    });
    return this;
  }

  exportChatMessage(projectUuid, { sessionUuid, messageId, dbMessageId, aiReply, corpusId, datasetId, searchScope = 'all', exportType = 'retrieval' }) {
    const url = `${this.server}/api/v1/project/${projectUuid}/eval/export-chat/`;
    return this.req.post(url, {
      session_uuid: sessionUuid,
      message_id: messageId,
      db_message_id: dbMessageId,
      ai_reply: aiReply,
      corpus_id: corpusId,
      dataset_id: datasetId,
      search_scope: searchScope,
      export_type: exportType,
    });
  }

  exportAgentRun(projectUuid, { runId, corpusId, datasetId }) {
    const url = `${this.server}/api/v1/project/${projectUuid}/eval/export-agent-run/`;
    return this.req.post(url, {
      run_id: runId,
      corpus_id: corpusId,
      dataset_id: datasetId,
    });
  }

  exportRecords(projectUuid, { corpusId, sourceType, connectionId, recordIds, limit = 20 }) {
    const url = `${this.server}/api/v1/project/${projectUuid}/eval/export-records/`;
    return this.req.post(url, {
      corpus_id: corpusId,
      source_type: sourceType,
      connection_id: connectionId,
      record_ids: recordIds,
      limit,
    });
  }
}

const evalExportAPI = new EvalExportAPI();
const xcsrfHeaders = Cookies.get('seaqa_csrftoken');
evalExportAPI.initForUsage({ siteRoot, xcsrfHeaders });

export { evalExportAPI };
