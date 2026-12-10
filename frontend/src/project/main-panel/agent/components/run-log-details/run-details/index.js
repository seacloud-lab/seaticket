import React, { useState, useCallback, useMemo } from 'react';
import { Dropdown, DropdownToggle, DropdownMenu, DropdownItem } from 'reactstrap';
import classnames from 'classnames';
import { Icon, IconTooltip, toaster } from '@/components';
import { gettext } from '@/constants';
import { evalExportAPI } from '@/project/api';
import DateFormatter from '@/project/main-panel/connections/components/cell-formatter/date-formatter';
import { FROM_NOW } from '@/sea-metadata/constants';
import { Utils } from '@/utils/utils';
import { RUN_STATUS, RUN_EVENT_NAME, SUGGESTIONS_STATUS } from '../../../constants';
import { getDisplayActions, getEventSourceResource, getTriggerInfoFromRun } from '../../../utils';
import Action from './action';
import RunStatisticsDialog from './run-statistics-dialog';
import ThoughtProcessDialog from './thought-process-dialog';

import './index.css';

const thoughtProcessEnabled = window.app.pageOptions.thoughtProcessEnabled;
const isOrgStaff = Boolean(window.app?.pageOptions?.isOrgStaff);
const evalExportEnabled = Boolean(window.app?.pageOptions?.evalExportEnabled);
const evalProjectUuid = window.app?.pageOptions?.projectUuid;
const EVAL_CORPUS_STORAGE_KEY = 'seaticket_eval_last_corpus_id';
const EVAL_AGENT_DATASET_STORAGE_KEY = 'seaticket_eval_last_agent_dataset_id';

const RunStatusTag = ({ icon = '', className, text }) => (
  <span className={classnames('seaqa-agent-run-status px-2 d-flex align-items-center justify-content-center', className)}>
    {icon && <Icon symbol={icon} />}
    <span>{text}</span>
  </span>
);

const RunDetail = ({
  run,
  index,
  isExpanded: initIsExpanded,
  onConfirmAction,
  onCancelAction,
  onViewContent,
  onChatToRefine,
}) => {
  const [isExpanded, setIsExpanded] = useState(Boolean(initIsExpanded));
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [showStatisticsDialog, setShowStatisticsDialog] = useState(false);
  const [showThoughtProcessDialog, setShowThoughtProcessDialog] = useState(false);

  const statusTip = useMemo(() => {
    if (run.status === RUN_STATUS.COMPLETED) {
      const suggestionsStatus = (run.suggestions_status || '').trim();
      if (suggestionsStatus === SUGGESTIONS_STATUS.RESOLVED) {
        return {
          status: RUN_STATUS.COMPLETED,
          label: <RunStatusTag icon="check-circle" className="run-done" text={gettext('Done')} />
        };
      }
      if (suggestionsStatus === SUGGESTIONS_STATUS.NONE) {
        return {
          status: RUN_STATUS.COMPLETED,
          label: <RunStatusTag icon="info-filled" className="run-no-action-needed" text={gettext('No action needed')} />
        };
      }
    }
    if (run.status === RUN_STATUS.RUNNING) return {
      status: RUN_STATUS.RUNNING,
      label: <RunStatusTag icon="spinner" className="run-running font-weight-500 mr-4" text={gettext('Running')} />
    };
    if (run.status === RUN_STATUS.FAILED) return {
      status: RUN_STATUS.FAILED,
      label: <RunStatusTag className="run-failed font-weight-500 mr-4 text-danger" text={gettext('Failed')} />
    };
    return null;
  }, [run]);

  const resource = useMemo(() => getEventSourceResource(run), [run]);
  const trigger = useMemo(() => getTriggerInfoFromRun(run), [run]);

  const toggleExpanded = useCallback((event) => {
    event.stopPropagation();
    event.nativeEvent.stopImmediatePropagation();
    setIsExpanded(pre => !pre);
  }, []);

  const toggleDropdown = useCallback((e) => {
    if (e) e.stopPropagation();
    setDropdownOpen(prev => !prev);
  }, []);

  const handleShowStatistics = useCallback((e) => {
    setShowStatisticsDialog(true);
  }, []);

  const handleCloseStatistics = useCallback(() => {
    setShowStatisticsDialog(false);
  }, []);

  const handleShowThoughtProcess = useCallback((e) => {
    setShowThoughtProcessDialog(true);
  }, []);

  const handleCloseThoughtProcess = useCallback(() => {
    setShowThoughtProcessDialog(false);
  }, []);

  const handleChatToRefine = useCallback((e) => {
    onChatToRefine && onChatToRefine(run);
  }, [onChatToRefine, run]);

  const handleExportToEval = useCallback(() => {
    if (!evalProjectUuid || !run?.id) return;
    const defaultCorpus = window.localStorage.getItem(EVAL_CORPUS_STORAGE_KEY) || 'seafile_v1';
    const defaultDataset = window.localStorage.getItem(EVAL_AGENT_DATASET_STORAGE_KEY) || 'agent_v1';
    const corpusId = window.prompt('Target Corpus ID (under corpora/):', defaultCorpus);
    if (!corpusId || !corpusId.trim()) return;
    const datasetId = window.prompt('Target Agent Dataset ID (under datasets/):', defaultDataset);
    if (!datasetId || !datasetId.trim()) return;

    const cleanCorpus = corpusId.trim();
    const cleanDataset = datasetId.trim();
    window.localStorage.setItem(EVAL_CORPUS_STORAGE_KEY, cleanCorpus);
    window.localStorage.setItem(EVAL_AGENT_DATASET_STORAGE_KEY, cleanDataset);

    evalExportAPI.exportAgentRun(evalProjectUuid, {
      runId: run.id,
      corpusId: cleanCorpus,
      datasetId: cleanDataset,
    }).then((res) => {
      const data = res?.data || {};
      const exported = data.exported_records_count || 0;
      const truncated = data.truncated_comments_count || 0;
      toaster.success(
        `Exported ${data.case_id || 'agent case'} (${exported} refs, ${truncated} post-run comments truncated)`
      );
    }).catch((error) => {
      toaster.danger(Utils.getErrorMsg(error));
    });
  }, [run]);

  const { id, started_at, actions = [], event } = run;
  const displayActions = getDisplayActions(actions);

  return (
    <>
      <div className={classnames('seaqa-agent-run-detail', { 'expanded': isExpanded, 'collapsed': !isExpanded })}>
        <div className="seaqa-agent-run-detail-header" onClick={toggleExpanded}>
          <div className="seaqa-agent-run-detail-header-left d-flex align-items-center flex-1 o-hidden">
            <DateFormatter className="seaqa-agent-run-time flex-shrink-0 font-weight-500" value={started_at} column={{ data: { format: FROM_NOW } }} />
            <div className="seaqa-agent-run-order text-secondary flex-shrink-0">{`${gettext('Run')} #${index + 1}`}</div>
            {event?.type && (
              <div
                className="seaqa-agent-run-event-type font-size-14 font-weight-500 text-truncate"
                title={RUN_EVENT_NAME[event.type]}
              >
                {RUN_EVENT_NAME[event.type]}
              </div>
            )}
            {statusTip && statusTip.status === RUN_STATUS.COMPLETED && statusTip.label}
          </div>
          <div className="d-flex align-items-center">
            {statusTip && statusTip.status !== RUN_STATUS.COMPLETED && statusTip.label}
            <Dropdown isOpen={dropdownOpen} toggle={toggleDropdown} className="d-flex">
              <DropdownToggle tag="span">
                <IconTooltip
                  icon="more"
                  tip={gettext('More options')}
                  className="mx-0"
                  placement="bottom"
                  hoverBackground={true}
                  size={{ btn: 24, icon: 16 }}
                />
              </DropdownToggle>
              <DropdownMenu end className="seaqa-agent-run-detail-dropdown-menu">
                <DropdownItem onClick={handleShowStatistics}>
                  {gettext('Running log details')}
                </DropdownItem>
                {thoughtProcessEnabled && (
                  <DropdownItem onClick={handleShowThoughtProcess}>
                    {gettext('Thought process')}
                  </DropdownItem>
                )}
                {run.status !== RUN_STATUS.RUNNING && (
                  <DropdownItem onClick={handleChatToRefine}>
                    {gettext('Chat to regenerate')}
                  </DropdownItem>
                )}
                {isOrgStaff && evalExportEnabled && run.status !== RUN_STATUS.RUNNING && (
                  <DropdownItem onClick={handleExportToEval}>
                    Export to Eval
                  </DropdownItem>
                )}
              </DropdownMenu>
            </Dropdown>
          </div>
        </div>
        {isExpanded && (
          <div className="seaqa-agent-run-detail-body">
            {displayActions.length > 0 && (
              <div className="seaqa-agent-run-actions-direct d-flex flex-column">
                {displayActions.map((action, actionIndex) => (
                  <Action
                    key={action.id || actionIndex}
                    action={action}
                    runId={id}
                    resource={resource}
                    trigger={trigger}
                    eventType={event?.type}
                    event={event}
                    onConfirm={onConfirmAction}
                    onCancel={onCancelAction}
                    onViewContent={onViewContent}
                  />
                ))}
              </div>
            )}
          </div>
        )}
      </div>
      {showStatisticsDialog && (
        <RunStatisticsDialog run={run} runId={id} onToggle={handleCloseStatistics} />
      )}
      {showThoughtProcessDialog && (
        <ThoughtProcessDialog runId={id} onToggle={handleCloseThoughtProcess} />
      )}
    </>
  );
};

export default RunDetail;
